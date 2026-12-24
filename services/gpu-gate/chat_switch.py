"""Ordo chat switch: one GPU, two chat models, swapped on demand.

The fast chat model (inference-engine-gpu) and the smart one (inference-engine-smart) do not fit the
card together, so one holds it at a time. model-gateway sends every request for either through this
proxy, under a path prefix that names the model:

    /resident/<path>  ->  SWITCH_RESIDENT_URL/<path>
    /smart/<path>     ->  SWITCH_SMART_URL/<path>

Both models are residents of one slot on the card (ordo/control/scheduler.py): the scheduler holds one
of them loaded and the other standby, and a job (a render) evicts and restores whichever one has the
slot. A swap is ops-controller's POST /residents/swap, which stops one engine and starts the other. It
is not a lease: nothing is evicted or held, so nothing that reads the lease state (a deploy, an alert,
the dashboard) sees a smart window as GPU work.

The switch is the only component that sees both models' traffic, so it owns the swap policy:

  * A request for the model that has the slot is forwarded at once, unless a swap is pending.
  * A request for the other model waits. Once the model on the card has had it for SWITCH_MIN_HOLD_S
    (or has no work: nothing in flight or waiting, and no request finished within SWITCH_BUSY_GRACE_S,
    so a sequential caller's next request is not mistaken for idleness), the switch stops admitting new
    requests to it, lets the ones in progress finish (an answer is never cut off; a request stuck past
    SWITCH_DRAIN_CAP_S is the exception), swaps, waits for the other engine's /health and forwards the
    waiting requests.
  * The smart model gives the slot back after SWITCH_SMART_IDLE_S without requests.
  * Other GPU work comes first. The fast model has a CPU fallback, so a render evicts it at once and
    its requests fail over, as without the switch. The smart model has none, so while it has the slot
    the switch holds it against eviction (POST /residents/hold, renewed every few seconds; a hold ends
    on its own, so a dead switch cannot keep a render waiting). When ops-controller queues other work
    the switch stops admitting smart requests, lets the answers in progress finish and gives the slot
    back to the fast model at once, without the minimum hold: the render runs, the fast model returns
    after it, and waiting smart requests are served by the next swap.

`POST /_chat_switch/yield` asks for the slot back: `ordo deploy` calls it before it recreates anything,
because a deploy starts the fast engine and must not find the smart one on the card. An idle smart model
(nothing in flight or waiting, no request within the busy grace) gives the slot back at once and the
call answers `{"yielded": true}` when the resident model serves again; a smart model in use keeps it
(`false`).

So neither side waits forever: each gets the card for at least the minimum hold while it has work, then
the other side's waiting requests are served.

Configuration (env, all rendered by ordo/render/compose.py):
    SWITCH_RESIDENT_URL, SWITCH_SMART_URL          the two engines' base URLs
    SWITCH_RESIDENT_SERVICE, SWITCH_SMART_SERVICE  their compose services: the residents to swap
    SWITCH_LISTEN_PORT                        default 8080
    SWITCH_MIN_HOLD_S                         a model keeps the GPU this long while it has work (300)
    SWITCH_BUSY_GRACE_S                       a model counts as busy this long after its last request (120)
    SWITCH_SMART_IDLE_S                       the smart model gives the GPU back after this idle (600)
    SWITCH_DRAIN_CAP_S                        longest wait for answers in progress before a swap (1200)
    SWITCH_READY_TIMEOUT_S                    longest wait for an engine's /health after a swap (900)
    SWITCH_READY_POLL_S                       how often an engine's /health is asked during a swap (2)
    SWITCH_GPU_WAIT_S                         longest wait for the card while other GPU work has it (3600)
    SWITCH_SWAP_RETRY_S                       how long a swap ops-controller cannot do yet is asked again (60)
    SWITCH_QUEUE_POLL_S                       how often the switch reads the scheduler state (5)
    SWITCH_HOLD_TTL_S                         how long one hold of the smart model lasts (30)
    OPS_CONTROLLER_URL, OPS_CONTROLLER_TOKEN  the arbiter (token from OPS_CONTROLLER_TOKEN_FILE)
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time

import aiohttp
import gate
from aiohttp import web
from gate import HOP_BY_HOP

LOG = logging.getLogger("chat-switch")

RESIDENT = "resident"
SMART = "smart"
MODELS = (RESIDENT, SMART)
CONTROL_PREFIX = "/_chat_switch"
GAME_STREAM_KIND = "game-stream"  # the lease kind of a game streaming host (its stream lasts as long as the game)


def _other(model: str) -> str:
    return SMART if model == RESIDENT else RESIDENT


class SwitchConfig(gate.Config):
    """The gate's ops-controller settings (OPS_CONTROLLER_*) plus the switch's own."""

    def __init__(self) -> None:
        super().__init__()
        self.urls = {RESIDENT: gate._env("SWITCH_RESIDENT_URL").rstrip("/"),
                     SMART: gate._env("SWITCH_SMART_URL").rstrip("/")}
        # The compose services of the two engines: the residents ops-controller swaps.
        self.services = {RESIDENT: gate._env("SWITCH_RESIDENT_SERVICE"), SMART: gate._env("SWITCH_SMART_SERVICE")}
        self.listen_port = int(gate._env_f("SWITCH_LISTEN_PORT", 8080))
        self.min_hold_seconds = gate._env_f("SWITCH_MIN_HOLD_S", 300.0)
        self.busy_grace_seconds = gate._env_f("SWITCH_BUSY_GRACE_S", 120.0)
        self.smart_idle_seconds = gate._env_f("SWITCH_SMART_IDLE_S", 600.0)
        self.drain_cap_seconds = gate._env_f("SWITCH_DRAIN_CAP_S", 1200.0)
        self.ready_timeout_seconds = gate._env_f("SWITCH_READY_TIMEOUT_S", 900.0)
        self.ready_poll_seconds = gate._env_f("SWITCH_READY_POLL_S", 2.0)
        self.gpu_wait_seconds = gate._env_f("SWITCH_GPU_WAIT_S", 3600.0)
        self.swap_retry_seconds = gate._env_f("SWITCH_SWAP_RETRY_S", 60.0)
        self.tick_seconds = gate._env_f("SWITCH_TICK_S", 1.0)
        self.queue_poll_seconds = gate._env_f("SWITCH_QUEUE_POLL_S", 5.0)
        self.hold_ttl_seconds = gate._env_f("SWITCH_HOLD_TTL_S", 30.0)

    def validate(self) -> list[str]:
        bad = []
        for model in MODELS:
            if not self.urls[model]:
                bad.append(f"SWITCH_{model.upper()}_URL is required")
            if not self.services[model]:
                bad.append(f"SWITCH_{model.upper()}_SERVICE is required: the engine's compose service")
        if not self.ops_url:
            bad.append("OPS_CONTROLLER_URL is required")
        if not self.ops_token:
            bad.append("OPS_CONTROLLER_TOKEN is required (ops-controller refuses unauthenticated calls)")
        return bad


OPS_ERRORS = (TimeoutError, aiohttp.ClientError, OSError, ValueError)


class Arbiter:
    """ops-controller's calls for residents that share a slot: swap, hold, and the scheduler state."""

    def __init__(self, cfg: SwitchConfig, session: aiohttp.ClientSession) -> None:
        self.cfg = cfg
        self.session = session

    async def _ops(self, method: str, path: str, body: dict | None = None) -> dict:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.cfg.ops_token}",
                   "X-Actor": "chat-switch"}  # names the caller in ops-controller's audit log
        async with self.session.request(method, self.cfg.ops_url + path, json=body, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=30)) as r:
            text = await r.text()
            if r.status >= 400:
                raise aiohttp.ClientResponseError(r.request_info, r.history, status=r.status, message=text[:300])
            return json.loads(text) if text else {}

    async def swap(self, activate: str, replacing: str) -> str:
        """Give `replacing`'s slot to `activate`. Returns ops-controller's answer: swapped (one engine
        stopped, the other starting), deferred (other GPU work has the card: `activate` starts when it
        ends), already, no-room, or busy (ask again). Raises OPS_ERRORS when it cannot be asked."""
        answer = await self._ops("POST", "/residents/swap", {"activate": activate, "replacing": replacing})
        return str(answer.get("swap", ""))

    async def hold(self, resident: str, ttl_seconds: float) -> bool:
        """Keep `resident` on the card for `ttl_seconds`. False when it is not loaded or cannot be asked."""
        try:
            await self._ops("POST", "/residents/hold", {"id": resident, "ttl_s": ttl_seconds})
        except OPS_ERRORS as e:
            LOG.debug("hold of %s not renewed: %s", resident, e)
            return False
        return True

    async def gpu(self) -> dict:
        """The scheduler state (GET /status nests it under "gpu"). Raises OPS_ERRORS when unreadable."""
        payload = await self._ops("GET", "/status")
        return payload.get("gpu", payload)


class SwapRefused(Exception):
    """A request cannot be served on the GPU now; `message` says why, in words for the caller."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class Switch:
    """Which chat model has the slot, who is waiting, and when to swap."""

    def __init__(self, cfg: SwitchConfig, session: aiohttp.ClientSession, arbiter: Arbiter) -> None:
        self.cfg = cfg
        self.session = session
        self.arbiter = arbiter
        self.active = RESIDENT          # the model the slot is (being) handed to
        self.ready = True               # the active model answers; False during a swap
        self.swapping = False
        # A swap to the smart model is waiting for other GPU work (a render) to end. Resident requests are
        # refused meanwhile: the gateway's CPU failover serves them, as during any render, instead of
        # their waiting out the render. A swap that goes through at once (the usual case) never sets it.
        self.behind_gpu_work = False
        # ops-controller could not be told to put the resident model back (it was unreachable): the loop
        # asks again, so the smart engine does not stay on the card with nobody using it.
        self.unsettled = False
        self.draining = False           # new requests for the active model wait: a swap is due
        self.drain_started = 0.0
        self.active_since = time.monotonic()
        self.last_smart_request = 0.0
        self.last_activity = dict.fromkeys(MODELS, 0.0)   # a request admitted or finished, per model
        self.last_queue_check = 0.0
        self.last_hold = 0.0
        self.in_flight = dict.fromkeys(MODELS, 0)
        self.waiting = dict.fromkeys(MODELS, 0)
        self.failed: dict[str, str] = {}   # model -> why its waiting requests are refused (one swap)
        self.changed = asyncio.Condition()
        self.yield_requests: list[asyncio.Future[bool]] = []   # callers of /yield waiting for their answer
        self.stats = {"swaps": dict.fromkeys(MODELS, 0), "refused": dict.fromkeys(MODELS, 0),
                      "forced_drains": 0, "yielded_to_gpu_work": 0, "last_swap_seconds": None,
                      "last_error": ""}

    # --- admission ----------------------------------------------------------------------------
    async def admit(self, model: str) -> None:
        """Wait until `model` has the slot and accepts new requests, then count the request in flight.
        Raises SwapRefused when a swap to it failed."""
        async with self.changed:
            self.waiting[model] += 1
            self.changed.notify_all()
            try:
                while not self._admissible(model):
                    if model == RESIDENT and self.behind_gpu_work:
                        self.stats["refused"][model] += 1
                        raise SwapRefused("the GPU is held by other work (a render) and is promised to "
                                          "the smart chat model next")
                    if model in self.failed:
                        reason = self.failed[model]
                        self.stats["refused"][model] += 1
                        raise SwapRefused(reason)
                    await self.changed.wait()
            finally:
                self.waiting[model] -= 1
                if self.waiting[model] == 0:
                    self.failed.pop(model, None)
            self.in_flight[model] += 1
            self.last_activity[model] = time.monotonic()
            if model == SMART:
                self.last_smart_request = time.monotonic()

    def _admissible(self, model: str) -> bool:
        return self.active == model and self.ready and not self.swapping and not self.draining

    async def done(self, model: str) -> None:
        async with self.changed:
            self.in_flight[model] -= 1
            self.last_activity[model] = time.monotonic()
            if model == SMART:
                self.last_smart_request = time.monotonic()
            self.changed.notify_all()

    # --- the swap policy ----------------------------------------------------------------------
    async def yield_slot(self) -> bool:
        """Give the slot back to the resident model if the smart model is idle. True when the resident
        model has the slot and serves; False when the smart model is in use and keeps it."""
        answer: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        async with self.changed:
            self.yield_requests.append(answer)
            self.changed.notify_all()
        return await answer

    async def _answer_yield_requests(self, now: float) -> None:
        if self.active == SMART:
            in_use = (self.draining or self.in_flight[SMART] or self.waiting[SMART]
                      or now - self.last_activity[SMART] < self.cfg.busy_grace_seconds)
            if not in_use:
                LOG.info("asked for the GPU back and the smart model is idle: giving it back")
                await self._swap_to(RESIDENT)
        yielded = self.active == RESIDENT and self.ready and not self.unsettled
        requests, self.yield_requests = self.yield_requests, []
        for answer in requests:
            if not answer.done():
                answer.set_result(yielded)

    async def settle(self) -> None:
        """Startup: put the resident model on the card, whatever a previous switch left (requests that
        were in flight died with it). Retried from the loop when ops-controller cannot be asked yet."""
        self.unsettled = not await self._ask_for_resident()

    async def run(self) -> None:
        """The decision loop: woken by every admission change and once a tick."""
        while True:
            try:
                await self._step()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - the loop must never die silently
                LOG.exception("switch loop error: %s", e)
                self.stats["last_error"] = str(e)
            async with self.changed:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.changed.wait(), timeout=self.cfg.tick_seconds)

    async def _step(self) -> None:
        if self.swapping:
            return
        now = time.monotonic()
        other = _other(self.active)
        poll_due = now - self.last_queue_check >= self.cfg.queue_poll_seconds
        if self.unsettled and self.active == RESIDENT and poll_due:
            self.last_queue_check = now
            self.unsettled = not await self._ask_for_resident()
        if self.yield_requests:
            await self._answer_yield_requests(now)
            return
        if self.active == SMART:
            # The smart model has no fallback: hold it on the card while it has the slot, so a render
            # waits for the answers in progress instead of cutting them off.
            await self._hold_smart_if_due()
            if not self.draining and poll_due:
                self.last_queue_check = now
                # Unreadable (None): keep the GPU rather than guess, and check again at the next poll.
                queued = await self._other_gpu_work(include_running=False)
                if queued:
                    self.stats["yielded_to_gpu_work"] += 1
                    await self._start_drain(f"other GPU work is queued ({', '.join(queued)})")
        if self.waiting[other] and other not in self.failed and not self.draining:
            # A sequential caller (an agent loop, an eval) leaves a moment with nothing in flight between two
            # requests; a request finished within the grace still counts as work, or every request would swap.
            active_has_work = (self.in_flight[self.active] or self.waiting[self.active]
                               or now - self.last_activity[self.active] < self.cfg.busy_grace_seconds)
            if not active_has_work or now - self.active_since >= self.cfg.min_hold_seconds:
                await self._start_drain(f"{self.waiting[other]} request(s) waiting for the {other} model")
        if self.draining:
            stuck = now - self.drain_started >= self.cfg.drain_cap_seconds
            if self.in_flight[self.active] == 0 or stuck:
                if stuck:
                    self.stats["forced_drains"] += 1
                    LOG.error("%d %s request(s) still running after %.0fs: swapping anyway",
                              self.in_flight[self.active], self.active, self.cfg.drain_cap_seconds)
                await self._swap_to(other)
            return
        if (self.active == SMART and not self.in_flight[SMART] and not self.waiting[SMART]
                and now - self.last_smart_request >= self.cfg.smart_idle_seconds):
            LOG.info("smart model idle for %.0fs: giving the GPU back", self.cfg.smart_idle_seconds)
            await self._swap_to(RESIDENT)

    async def _start_drain(self, reason: str) -> None:
        async with self.changed:
            self.draining = True
            self.drain_started = time.monotonic()
            LOG.info("draining the %s model (%d in flight) for a swap: %s",
                     self.active, self.in_flight[self.active], reason)
            self.changed.notify_all()

    async def _swap_to(self, model: str) -> None:
        started = time.monotonic()
        async with self.changed:
            self.swapping = True
            self.ready = False
            self.active = model
            self.changed.notify_all()
        try:
            if model == SMART:
                ok = await self._bring_up_smart()
            else:
                ok = await self._bring_back_resident()
        finally:
            async with self.changed:
                self.swapping = False
                self.draining = False
                self.active_since = time.monotonic()
                self.changed.notify_all()
        self.stats["last_swap_seconds"] = round(time.monotonic() - started, 1)
        if ok:
            self.stats["swaps"][model] += 1
            LOG.info("the %s model holds the GPU (swap took %.1fs)", model, time.monotonic() - started)

    async def _bring_up_smart(self) -> bool:
        """Swap the slot to the smart model and wait for its engine. False when it could not be had:
        its waiting requests are refused and the resident model is put back."""
        deadline = time.monotonic() + self.cfg.swap_retry_seconds
        answer = ""
        try:
            while True:
                try:
                    answer = await self.arbiter.swap(self.cfg.services[SMART], self.cfg.services[RESIDENT])
                except OPS_ERRORS as e:
                    answer = f"unreachable ({e})"
                if answer in ("swapped", "already", "deferred"):
                    break
                # no-room (other work runs beside the resident model), busy (a recreate has the containers)
                # or ops-controller unreachable: asked again for a short while, during which requests for
                # both models wait. Then the smart requests are refused and the resident model, which
                # never left the card, serves again.
                if time.monotonic() >= deadline:
                    await self._fail(SMART, f"The GPU could not be handed to the smart chat model within "
                                            f"{self.cfg.swap_retry_seconds:.0f}s (ops-controller: {answer}).")
                    await self._resume_resident()
                    return False
                await asyncio.sleep(self.cfg.tick_seconds)
            if answer == "deferred":
                LOG.info("the smart model gets the GPU after other GPU work: resident requests fail over")
                await self._set_behind_gpu_work(True)
                await self._wait_out_game_streams()
            wait = self.cfg.gpu_wait_seconds if answer == "deferred" else self.cfg.ready_timeout_seconds
            if await self._wait_ready(SMART, wait):
                self.last_smart_request = time.monotonic()
                await self._set_ready()
                return True
        finally:
            await self._set_behind_gpu_work(False)
        await self._fail(SMART, f"The smart chat engine did not become ready within {wait:.0f}s after it "
                                f"was given the GPU.")
        await self._bring_back_resident()
        return False

    async def _ask_for_resident(self) -> bool:
        """Ask ops-controller to give the slot to the resident model. True when it was told (the engine
        is starting, running, or returns after the GPU work that has the card)."""
        try:
            answer = await self.arbiter.swap(self.cfg.services[RESIDENT], self.cfg.services[SMART])
        except OPS_ERRORS as e:
            LOG.warning("could not ask ops-controller for the resident model: %s", e)
            return False
        if answer in ("swapped", "already", "deferred"):
            return True
        LOG.warning("ops-controller did not put the resident model back (%s); asking again", answer)
        return False

    async def _bring_back_resident(self) -> bool:
        if not await self._ask_for_resident():
            # ops-controller is unreachable or busy, so the resident engine is not back yet: forward at
            # once (requests fail over to the CPU model) and ask again from the loop.
            self.unsettled = True
            async with self.changed:
                self.active = RESIDENT
                self.changed.notify_all()
            await self._set_ready()
            return False
        self.unsettled = False
        return await self._resume_resident()

    async def _resume_resident(self) -> bool:
        """Hand the switch to the resident model once its engine answers. True when it does in time.

        When it does not (a render holds the card), resident requests are forwarded anyway: they fail
        fast against the stopped engine and the gateway's CPU failover serves them, as during any render."""
        async with self.changed:
            self.active = RESIDENT
            self.changed.notify_all()
        ready = await self._wait_ready(RESIDENT, self.cfg.ready_timeout_seconds)
        if not ready:
            LOG.warning("the resident engine is not ready; forwarding its requests, which fail over to the "
                        "CPU model until it returns")
        await self._set_ready()
        return ready

    async def _set_behind_gpu_work(self, behind: bool) -> None:
        async with self.changed:
            self.behind_gpu_work = behind
            self.changed.notify_all()

    async def _set_ready(self) -> None:
        async with self.changed:
            self.ready = True
            self.changed.notify_all()

    async def _fail(self, model: str, reason: str) -> None:
        """Refuse the requests waiting for `model`: the ones waiting now, for this one failed swap."""
        LOG.warning("swap to the %s model failed: %s", model, reason)
        self.stats["last_error"] = reason
        async with self.changed:
            if self.waiting[model]:
                self.failed[model] = reason
            self.changed.notify_all()

    async def _hold_smart_if_due(self) -> None:
        """Renew the smart model's hold, well inside its TTL. Not while draining for other GPU work
        past the drain cap: then the hold is left to run out, and the work takes the card."""
        now = time.monotonic()
        if now - self.last_hold < self.cfg.hold_ttl_seconds / 3:
            return
        if self.draining and now - self.drain_started >= self.cfg.drain_cap_seconds:
            return
        self.last_hold = now
        await self.arbiter.hold(self.cfg.services[SMART], self.cfg.hold_ttl_seconds)

    async def _other_gpu_work(self, *, include_running: bool) -> list[str] | None:
        """The ids of the jobs ops-controller has queued (and, with include_running, admitted); None when
        the scheduler state cannot be read."""
        try:
            status = await self.arbiter.gpu()
        except OPS_ERRORS as e:
            LOG.warning("could not read the scheduler state: %s", e)
            return None
        jobs = list(status.get("queued") or [])
        if include_running:
            jobs += list(status.get("running") or [])
        return [job.get("id", "?") for job in jobs]

    async def _wait_out_game_streams(self) -> None:
        """A game stream holds the card for as long as someone plays (hours), so the smart requests wait it
        out uncapped; SWITCH_GPU_WAIT_S counts from its end. A dead stream's lease expires, so this ends."""
        while await self._game_stream_has_gpu():
            await asyncio.sleep(self.cfg.tick_seconds)

    async def _game_stream_has_gpu(self) -> bool:
        try:
            status = await self.arbiter.gpu()
        except OPS_ERRORS as e:
            LOG.warning("could not read the scheduler state: %s", e)
            return False
        jobs = list(status.get("running") or []) + list(status.get("queued") or [])
        return any(job.get("kind") == GAME_STREAM_KIND for job in jobs)

    async def _wait_ready(self, model: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        url = self.cfg.urls[model] + "/health"
        while time.monotonic() < deadline:
            if model == SMART:
                # Held while it loads too: a render queued now waits for the swap it would undo.
                await self._hold_smart_if_due()
            else:
                # Other GPU work queued or already admitted (a render that took the card the switch just gave
                # back): ops-controller restores the resident engine only once that work is done and the queue
                # is empty, and not at all while it is unreachable. Forward now, so resident requests fail
                # over to the CPU model meanwhile.
                other = await self._other_gpu_work(include_running=True)
                if other is None or other:
                    LOG.info("the resident engine returns only after %s: forwarding its requests now",
                             ", ".join(other) if other else "ops-controller is reachable again")
                    return False
            try:
                async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status == 200:
                        return True
            except (TimeoutError, aiohttp.ClientError, OSError):
                pass
            await asyncio.sleep(self.cfg.ready_poll_seconds)
        return False

    def status(self) -> dict:
        return {"active": self.active, "ready": self.ready, "swapping": self.swapping,
                "behind_gpu_work": self.behind_gpu_work, "unsettled": self.unsettled,
                "draining": self.draining, "in_flight": dict(self.in_flight), "waiting": dict(self.waiting),
                "held_for_s": round(time.monotonic() - self.active_since, 1),
                **self.stats}


# --- proxy ----------------------------------------------------------------------------------------

def _refused(model: str, e: SwapRefused) -> web.Response:
    """A refusal in the OpenAI error envelope, so the gateway relays it as the engine's own error."""
    return web.json_response(status=503, data={"error": {
        "type": "gpu_swap_refused", "code": 503,
        "message": f"The {model} chat model could not be given the GPU: {e.message}"}})


async def _forward(request: web.Request, target: str, session: aiohttp.ClientSession) -> web.StreamResponse:
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP and k.lower() != "host"}
    try:
        async with session.request(request.method, target, headers=headers,
                                   data=request.content if request.can_read_body else None,
                                   allow_redirects=False,
                                   timeout=aiohttp.ClientTimeout(total=None, sock_read=None)) as upstream:
            out = web.StreamResponse(status=upstream.status, headers={
                k: v for k, v in upstream.headers.items() if k.lower() not in HOP_BY_HOP})
            await out.prepare(request)
            async for chunk in upstream.content.iter_chunked(64 * 1024):
                await out.write(chunk)
            await out.write_eof()
            return out
    except (TimeoutError, aiohttp.ClientError, OSError) as e:
        LOG.warning("%s %s failed: %s", request.method, target, e)
        return web.json_response(status=502, data={"error": {
            "type": "upstream_unreachable", "code": 502, "message": f"{target} could not be reached: {e}"}})


SESSION: web.AppKey[aiohttp.ClientSession] = web.AppKey("session")
SWITCH: web.AppKey[Switch] = web.AppKey("switch")
LOOP: web.AppKey[asyncio.Task[None]] = web.AppKey("loop")


def make_app(cfg: SwitchConfig) -> web.Application:
    app = web.Application(client_max_size=0)  # 0 = unlimited: long prompts and images

    async def on_startup(app: web.Application) -> None:
        session = aiohttp.ClientSession(auto_decompress=False)
        app[SESSION] = session
        app[SWITCH] = Switch(cfg, session, Arbiter(cfg, session))
        await app[SWITCH].settle()
        app[LOOP] = asyncio.create_task(app[SWITCH].run())

    async def on_cleanup(app: web.Application) -> None:
        app[LOOP].cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await app[LOOP]
        # Give the card back on a clean shutdown: the resident model is put back.
        await app[SWITCH]._ask_for_resident()
        await app[SESSION].close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def status(request: web.Request) -> web.Response:
        return web.json_response(request.app[SWITCH].status())

    async def yield_slot(request: web.Request) -> web.Response:
        return web.json_response({"yielded": await request.app[SWITCH].yield_slot()})

    async def handler(request: web.Request) -> web.StreamResponse:
        model, _, rest = request.match_info["tail"].partition("/")
        if model not in MODELS:
            return web.json_response(status=404, data={"error": {
                "type": "unknown_model_prefix", "code": 404,
                "message": f"chat-switch serves /{RESIDENT}/... and /{SMART}/..., not /{model}/"}})
        target = f"{cfg.urls[model]}/{rest}"
        if request.rel_url.raw_query_string:
            target += "?" + request.rel_url.raw_query_string
        switch = request.app[SWITCH]
        if request.method == "GET":
            # Reads (/v1/models, /health) never move the GPU: answered by whichever engine is up.
            return await _forward(request, target, request.app[SESSION])
        try:
            await switch.admit(model)
        except SwapRefused as e:
            return _refused(model, e)
        try:
            return await _forward(request, target, request.app[SESSION])
        finally:
            await switch.done(model)

    app.router.add_get(f"{CONTROL_PREFIX}/health", health)
    app.router.add_get(f"{CONTROL_PREFIX}/status", status)
    app.router.add_post(f"{CONTROL_PREFIX}/yield", yield_slot)
    app.router.add_route("*", "/{tail:.*}", handler)
    return app


def main() -> int:
    logging.basicConfig(level=os.environ.get("SWITCH_LOG_LEVEL", "INFO"),
                        format="[chat-switch] %(levelname)s %(message)s", stream=sys.stderr)
    cfg = SwitchConfig()
    problems = cfg.validate()
    if problems:
        for p in problems:
            LOG.error("config: %s", p)
        return 2
    LOG.info("resident %s (%s), smart %s (%s); min hold %.0fs, smart idle %.0fs",
             cfg.urls[RESIDENT], cfg.services[RESIDENT], cfg.urls[SMART], cfg.services[SMART],
             cfg.min_hold_seconds, cfg.smart_idle_seconds)
    web.run_app(make_app(cfg), port=cfg.listen_port, access_log=None, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
