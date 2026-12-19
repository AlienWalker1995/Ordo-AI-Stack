"""Ordo chat switch: one GPU, two chat models, swapped on demand.

The resident chat model (inference-engine-gpu) and the smart one (inference-engine-smart) do not fit the
card together, so one holds it at a time. model-gateway sends every request for either through this
proxy, under a path prefix that names the model:

    /resident/<path>  ->  SWITCH_RESIDENT_URL/<path>
    /smart/<path>     ->  SWITCH_SMART_URL/<path>

The switch is the only component that sees both models' traffic, so it owns the swap:

  * A request for the model that holds the GPU is forwarded at once, unless a swap is pending.
  * A request for the other model waits. Once the model holding the GPU has had it for SWITCH_MIN_HOLD_S
    (or has no work: nothing in flight or waiting, and no request finished within SWITCH_BUSY_GRACE_S, so a
    sequential caller's next request is not mistaken for idleness), the switch stops admitting new requests to it, lets the ones in progress finish
    (an answer is never cut off; a request stuck past SWITCH_DRAIN_CAP_S is the exception), and swaps:
      - to smart: take the GPU lease named after inference-engine-smart from ops-controller. Admitting
        it evicts the resident engine and brings the smart engine up (ordo/control/broker.py); the switch
        then waits for the smart engine's /health and forwards the waiting requests.
      - to resident: release the lease. ops-controller stops the smart engine and restores the resident
        one; the switch waits for its /health.
  * The smart model gives the GPU back after SWITCH_SMART_IDLE_S without requests.
  * Other GPU work comes first: when ops-controller queues another job (a render) while the smart model
    holds the GPU, the switch stops admitting smart requests, lets the answers in progress finish, and
    releases the lease at once, without the minimum hold. The resident engine is not restored while that
    work runs, so resident requests fail over to the CPU model as during any render, and smart requests
    wait for the lease behind it.

So neither side waits forever: each gets the card for at least the minimum hold while it has work, then
the other side's waiting requests are served. Renders and other leases are unchanged: when something else
evicts the resident engine, a resident request fails at once (connection refused -> 502) and the gateway's
CPU failover serves it, exactly as without the switch.

`POST /_chat_switch/yield` asks for the card back: `ordo deploy` calls it, because a smart window lasts
as long as the model is used and a deploy cannot wait that out. An idle smart model (nothing in flight or
waiting, no request within the busy grace) gives the card back at once and the call answers
`{"yielded": true}` when the resident model serves again; a smart model in use keeps it (`false`).

The lease client is the gpu-gate's (gate.Residency: acquire with withdraw-on-timeout, heartbeats that
re-file a lost lease, stranded-lease cleanup at startup), so there is one lease client in the stack.

Configuration (env, all rendered by ordo/render/compose.py):
    SWITCH_RESIDENT_URL, SWITCH_SMART_URL     the two engines' base URLs
    SWITCH_LISTEN_PORT                        default 8080
    SWITCH_MIN_HOLD_S                         a model keeps the GPU this long while it has work (300)
    SWITCH_BUSY_GRACE_S                       a model counts as busy this long after its last request (30)
    SWITCH_SMART_IDLE_S                       the smart model gives the GPU back after this idle (600)
    SWITCH_DRAIN_CAP_S                        longest wait for answers in progress before a swap (1200)
    SWITCH_READY_TIMEOUT_S                    longest wait for an engine's /health after a swap (900)
    SWITCH_QUEUE_POLL_S                       how often the smart model's holder checks for queued GPU work (5)
    OPS_CONTROLLER_URL, OPS_CONTROLLER_TOKEN  the arbiter (token from OPS_CONTROLLER_TOKEN_FILE)
    ORDO_LEASE_JOB_ID                         inference-engine-smart: the lease that starts the engine
    ORDO_LEASE_VRAM_GB, ORDO_LEASE_KIND       the smart engine's footprint, "chat"
    ORDO_LEASE_ACQUIRE_TIMEOUT_S              longest wait for the lease (3600)
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time

import aiohttp
import gate
from aiohttp import web
from gate import HOP_BY_HOP, LeaseDenied, Residency

LOG = logging.getLogger("chat-switch")

RESIDENT = "resident"
SMART = "smart"
MODELS = (RESIDENT, SMART)
CONTROL_PREFIX = "/_chat_switch"


def _other(model: str) -> str:
    return SMART if model == RESIDENT else RESIDENT


class SwitchConfig(gate.Config):
    """The gate's lease settings (ORDO_LEASE_*, OPS_CONTROLLER_*) plus the switch's own."""

    def __init__(self) -> None:
        super().__init__()
        self.urls = {RESIDENT: gate._env("SWITCH_RESIDENT_URL").rstrip("/"),
                     SMART: gate._env("SWITCH_SMART_URL").rstrip("/")}
        # The gate's Residency names its upstream in log lines: the smart engine is what the lease is for.
        self.upstream = self.urls[SMART]
        self.listen_port = int(gate._env_f("SWITCH_LISTEN_PORT", 8080))
        self.min_hold_seconds = gate._env_f("SWITCH_MIN_HOLD_S", 300.0)
        self.busy_grace_seconds = gate._env_f("SWITCH_BUSY_GRACE_S", 30.0)
        self.smart_idle_seconds = gate._env_f("SWITCH_SMART_IDLE_S", 600.0)
        self.drain_cap_seconds = gate._env_f("SWITCH_DRAIN_CAP_S", 1200.0)
        self.ready_timeout_seconds = gate._env_f("SWITCH_READY_TIMEOUT_S", 900.0)
        self.kind = gate._env("ORDO_LEASE_KIND", "chat")
        self.acquire_timeout = gate._env_f("ORDO_LEASE_ACQUIRE_TIMEOUT_S", 3600.0)
        self.tick_seconds = gate._env_f("SWITCH_TICK_S", 1.0)
        self.queue_poll_seconds = gate._env_f("SWITCH_QUEUE_POLL_S", 5.0)

    def validate(self) -> list[str]:
        bad = []
        for model in MODELS:
            if not self.urls[model]:
                bad.append(f"SWITCH_{model.upper()}_URL is required")
        if not self.ops_url:
            bad.append("OPS_CONTROLLER_URL is required")
        if not self.ops_token:
            bad.append("OPS_CONTROLLER_TOKEN is required (ops-controller refuses unauthenticated calls)")
        if self.vram_gb <= 0:
            bad.append("ORDO_LEASE_VRAM_GB must be > 0")
        if not self.job_id:
            bad.append("ORDO_LEASE_JOB_ID is required: the smart engine's service, which its lease starts")
        return bad


class SmartLease(Residency):
    """The gate's Residency for the smart engine's lease. Only the switch's own loop decides when to hold
    it, so the gate's busy-upstream probe is not used: at startup a lease a previous switch left is always
    released, which stops the smart engine and restores the resident one (the switch starts on the
    resident model; requests that were in flight died with the previous process)."""

    queued = False   # the scheduler's last answer to this acquire: filed, not admitted (other work first)
    # A release ops-controller was not told about (it was unreachable): the switch retries it, so the smart
    # engine does not sit idle on the card until the lease's TTL.
    unreleased = False

    async def release(self, *, reason: str) -> bool:
        told = await super().release(reason=reason)
        if not told:
            self.unreleased = True
        return told

    async def retry_release(self) -> None:
        try:
            await self._ops("POST", "/jobs/complete", {"id": self.cfg.job_id})
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as e:
            LOG.warning("release retry failed: %s", e)
            return
        self.unreleased = False
        LOG.info("residency RELEASED on retry")

    async def upstream_busy(self) -> bool | None:
        return False

    def _is_running(self, status: dict) -> bool:
        running = super()._is_running(status)
        self.queued = not running and self.cfg.job_id not in (status.get("rejected") or [])
        return running


class Switch:
    """Which model holds the GPU, the requests in flight and waiting for each, and the swap policy."""

    def __init__(self, cfg: SwitchConfig, session: aiohttp.ClientSession, lease: SmartLease) -> None:
        self.cfg = cfg
        self.session = session
        self.lease = lease
        self.active = RESIDENT          # the model the GPU is (being) handed to
        self.ready = True               # the active model answers; False during a swap
        self.swapping = False
        # The scheduler queued the smart lease behind other work (a render, which has evicted the resident
        # engine). Resident requests are refused meanwhile: the gateway's CPU failover serves them, as during
        # any render, instead of their waiting out the render. An admission that is immediate (the usual
        # case) never sets it, so requests waiting for that swap keep waiting.
        self.lease_queued = False
        self.draining = False           # new requests for the active model wait: a swap is due
        self.drain_started = 0.0
        self.active_since = time.monotonic()
        self.last_smart_request = 0.0
        self.last_activity = dict.fromkeys(MODELS, 0.0)   # a request admitted or finished, per model
        self.last_queue_check = 0.0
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
        """Wait until `model` holds the GPU and accepts new requests, then count the request in flight.
        Raises LeaseDenied when a swap to it failed."""
        async with self.changed:
            self.waiting[model] += 1
            self.changed.notify_all()
            try:
                while not self._admissible(model):
                    if model == RESIDENT and self.lease_queued:
                        self.stats["refused"][model] += 1
                        raise LeaseDenied("the GPU is held by other work (a render) and is promised to "
                                          "the smart chat model next")
                    if model in self.failed:
                        reason = self.failed[model]
                        self.stats["refused"][model] += 1
                        raise LeaseDenied(reason)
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
    async def yield_card(self) -> bool:
        """Give the card back to the resident model if the smart model is idle. True when the resident
        model holds the card and serves; False when the smart model is in use and keeps it."""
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
        yielded = self.active == RESIDENT and self.ready and not self.lease.held
        requests, self.yield_requests = self.yield_requests, []
        for answer in requests:
            if not answer.done():
                answer.set_result(yielded)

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
        await self._heartbeat_if_due()
        if self.yield_requests:
            await self._answer_yield_requests(now)
            return
        if self.lease.unreleased and not self.lease.held and now - self.last_queue_check >= self.cfg.queue_poll_seconds:
            self.last_queue_check = now
            await self.lease.retry_release()
        if (self.active == SMART and self.lease.held and not self.draining
                and now - self.last_queue_check >= self.cfg.queue_poll_seconds):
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
        acquire = asyncio.create_task(self.lease.acquire(reason="requests waiting for the smart model"))
        try:
            while not acquire.done():
                await asyncio.wait({acquire}, timeout=self.cfg.tick_seconds)
                if self.lease.queued and not self.lease_queued:
                    LOG.info("the smart lease is queued behind other GPU work: resident requests fail over")
                    await self._set_lease_queued(True)
            acquire.result()
        except LeaseDenied as e:
            await self._fail(SMART, e.message)
            await self._resume_resident()
            return False
        finally:
            if not acquire.done():
                acquire.cancel()
            await self._set_lease_queued(False)
        if await self._wait_ready(SMART):
            await self._set_ready()
            return True
        await self.lease.release(reason="the smart engine never became ready")
        await self._fail(SMART, f"The smart chat engine did not become ready within "
                                f"{self.cfg.ready_timeout_seconds:.0f}s after it was given the GPU.")
        await self._resume_resident()
        return False

    async def _bring_back_resident(self) -> bool:
        told = await self.lease.release(reason="requests waiting for the resident model, or the smart model idle")
        if not told:
            # ops-controller is unreachable, so the resident engine will not be restored until it returns:
            # forward at once (requests fail over to the CPU model) and retry the release from the loop.
            async with self.changed:
                self.active = RESIDENT
                self.changed.notify_all()
            await self._set_ready()
            return False
        return await self._resume_resident()

    async def _resume_resident(self) -> bool:
        """Hand the switch to the resident model once its engine answers. True when it does in time.

        When it does not (a render holds the card), resident requests are forwarded anyway: they fail
        fast against the stopped engine and the gateway's CPU failover serves them, as during any render."""
        async with self.changed:
            self.active = RESIDENT
            self.changed.notify_all()
        ready = await self._wait_ready(RESIDENT)
        if not ready:
            LOG.warning("the resident engine is not ready; forwarding its requests, which fail over to the "
                        "CPU model until it returns")
        await self._set_ready()
        return ready

    async def _set_lease_queued(self, queued: bool) -> None:
        async with self.changed:
            self.lease_queued = queued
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

    async def _heartbeat_if_due(self) -> None:
        if self.lease.held and time.monotonic() - self.lease._last_heartbeat >= self.cfg.heartbeat_seconds:
            await self.lease.heartbeat()
            self.lease._last_heartbeat = time.monotonic()

    async def _other_gpu_work(self, *, include_running: bool) -> list[str] | None:
        """The ids of the jobs ops-controller has queued (and, with include_running, admitted), other than the
        smart lease; None when the scheduler state cannot be read."""
        try:
            status = self.lease._gpu(await self.lease._ops("GET", "/status"))
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as e:
            LOG.warning("could not read the scheduler state: %s", e)
            return None
        jobs = list(status.get("queued") or [])
        if include_running:
            jobs += list(status.get("running") or [])
        return [job.get("id", "?") for job in jobs if job.get("id") != self.cfg.job_id]

    async def _wait_ready(self, model: str) -> bool:
        deadline = time.monotonic() + self.cfg.ready_timeout_seconds
        url = self.cfg.urls[model] + "/health"
        while time.monotonic() < deadline:
            # The lease is renewed while the smart engine loads, whatever the two timeouts are.
            await self._heartbeat_if_due()
            if model == RESIDENT:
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
            await asyncio.sleep(2)
        return False

    def status(self) -> dict:
        return {"active": self.active, "ready": self.ready, "swapping": self.swapping, "lease_queued": self.lease_queued,
                "draining": self.draining, "in_flight": dict(self.in_flight), "waiting": dict(self.waiting),
                "lease_held": self.lease.held, "held_for_s": round(time.monotonic() - self.active_since, 1),
                **self.stats}


# --- proxy ----------------------------------------------------------------------------------------

def _refused(model: str, e: LeaseDenied) -> web.Response:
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
        lease = SmartLease(cfg, session)
        await lease.clear_stranded()
        app[SWITCH] = Switch(cfg, session, lease)
        app[LOOP] = asyncio.create_task(app[SWITCH].run())

    async def on_cleanup(app: web.Application) -> None:
        app[LOOP].cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await app[LOOP]
        # Give the card back on a clean shutdown: the resident model is restored.
        await app[SWITCH].lease.release(reason="chat-switch shutting down")
        await app[SESSION].close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def status(request: web.Request) -> web.Response:
        return web.json_response(request.app[SWITCH].status())

    async def yield_card(request: web.Request) -> web.Response:
        return web.json_response({"yielded": await request.app[SWITCH].yield_card()})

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
        except LeaseDenied as e:
            return _refused(model, e)
        try:
            return await _forward(request, target, request.app[SESSION])
        finally:
            await switch.done(model)

    app.router.add_get(f"{CONTROL_PREFIX}/health", health)
    app.router.add_get(f"{CONTROL_PREFIX}/status", status)
    app.router.add_post(f"{CONTROL_PREFIX}/yield", yield_card)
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
    LOG.info("resident %s, smart %s (lease %r, %.1fGB); min hold %.0fs, smart idle %.0fs",
             cfg.urls[RESIDENT], cfg.urls[SMART], cfg.job_id, cfg.vram_gb, cfg.min_hold_seconds,
             cfg.smart_idle_seconds)
    web.run_app(make_app(cfg), port=cfg.listen_port, access_log=None, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
