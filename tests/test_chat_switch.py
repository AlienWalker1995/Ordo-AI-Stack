"""chat-switch against the real scheduler and broker and two stub engines (real HTTP, real proxying).

ops-controller is the real ordo.control Scheduler and Broker behind the three routes the switch calls
(POST /residents/swap, POST /residents/hold, GET /status), with a container backend that turns the
stub engines on and off. So what is tested is the contract between the switch and the scheduler, not
a hand-written copy of one side.

The properties under test are the swap's requirements (docs/design/heavy-model-window.md):

  1. both chat models are residents of one slot: a swap takes no lease and evicts nothing;
  2. a swap never cuts an answer off: the model on the card finishes what it is running first;
  3. neither side waits forever: the waiting side gets the GPU once the holder's minimum hold is over,
     and the smart model gives the GPU back when idle;
  4. other GPU work comes first, after the smart answers in progress; resident requests fail over;
  5. a swap that cannot be had is an honest 503 for the smart request, and the resident model keeps serving.
"""
from __future__ import annotations

import asyncio
import importlib
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")
import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from ordo.control.broker import Broker, MockBackend  # noqa: E402
from ordo.control.gpus import LeaseJobs  # noqa: E402
from ordo.control.responses import as_response  # noqa: E402
from ordo.control.scheduler import Job, Scheduler  # noqa: E402

GATE_DIR = Path(__file__).resolve().parents[1] / "services" / "gpu-gate"
# chat_switch imports its siblings (gate, secret_env) by name, as it does from /app in the image.
sys.path.insert(0, str(GATE_DIR))
chat_switch = importlib.import_module("chat_switch")

OPS_TOKEN = "switch-test-token"
FAST, SMART = "inference-engine-gpu", "inference-engine-smart"
RENDER = "gate-comfyui"


class StubEngine:
    """A chat engine: /health while up, and /v1/chat/completions taking `seconds` to answer."""

    def __init__(self, name: str, up: bool):
        self.name, self.up = name, up
        # When set past now, /health answers 503 until then: an engine still loading its model.
        self.loading_until = 0.0
        self.answered: list[str] = []
        self.started: list[float] = []
        self.seconds = 0.0

    def app(self):
        app = web.Application()

        async def health(_request):
            ok = self.up and time.monotonic() >= self.loading_until
            return web.json_response({"ok": ok}, status=200 if ok else 503)

        async def chat(request):
            if not self.up:
                return web.json_response({"error": "engine stopped"}, status=503)
            body = await request.json()
            self.started.append(time.monotonic())
            await asyncio.sleep(body.get("seconds", self.seconds))
            if not self.up:  # stopped mid-answer: the cut the switch must never cause
                return web.json_response({"error": "cut off"}, status=500)
            self.answered.append(body["id"])
            return web.json_response({"model": self.name, "id": body["id"]})

        async def models(_request):
            if not self.up:
                return web.json_response({"error": "engine stopped"}, status=503)
            return web.json_response({"data": [{"id": self.name}]})

        app.router.add_get("/health", health)
        app.router.add_post("/v1/chat/completions", chat)
        app.router.add_get("/v1/models", models)
        return app


class EngineBackend(MockBackend):
    """The broker's container backend: starting or stopping an engine's service turns its stub on or off."""

    def __init__(self, engines: dict[str, StubEngine]):
        super().__init__({"services": {
            FAST: {"image": "ordo/ninfer"},
            SMART: {"image": "ordo/ninfer-all", "restart": "no", "profiles": ["smart-chat"],
                    "labels": {"ordo.on-demand": "true"}},
        }})
        self.engines = engines

    def start(self, service: str) -> None:
        super().start(service)
        if service in self.engines:
            self.engines[service].up = True

    def compose_up(self, service: str | None = None) -> None:
        super().compose_up(service)
        if service in self.engines:
            self.engines[service].up = True

    def stop(self, service: str) -> None:
        super().stop(service)
        if service in self.engines:
            self.engines[service].up = False


class RealOps:
    """ops-controller's scheduler and broker (the real ones) behind the routes the switch calls, with the
    serve loop's tick and lease sweep on a timer."""

    def __init__(self, resident: StubEngine, smart: StubEngine):
        self.scheduler = Scheduler(31.8)
        self.scheduler.cache_idle(FAST, 27.5)
        self.scheduler.register_standby(SMART, 29.3)
        self.backend = EngineBackend({FAST: resident, SMART: smart})
        self.broker = Broker(self.scheduler, self.backend)
        self.routes = LeaseJobs(self.broker, self.scheduler)
        self.down = False              # ops-controller stopped or being recreated: every call fails
        self.swaps: list[tuple[float, str, str]] = []   # (when, the resident asked for, the answer)
        self.holds: list[float] = []
        self._ticker: asyncio.Task | None = None

    def submit_render(self) -> None:
        self.broker.request(Job(RENDER, 31.8, "media"))

    def end_render(self) -> None:
        self.broker.complete(RENDER)

    def swapped_to(self, service: str) -> list[float]:
        """When each swap that gave `service` the slot was answered."""
        return [when for when, activate, answer in self.swaps if activate == service and answer in ("swapped", "deferred")]

    async def _tick(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.02)
            now = time.monotonic()
            self.scheduler.tick(now - last)
            last = now
            self.broker.sweep_leases()

    def app(self):
        @web.middleware
        async def require_token(request, handler):
            if self.down:
                return web.json_response({"error": "ops-controller down"}, status=503)
            if request.headers.get("Authorization") != f"Bearer {OPS_TOKEN}":
                return web.json_response({"error": "bad token"}, status=401)
            return await handler(request)

        app = web.Application(middlewares=[require_token])

        async def swap(request):
            body = await request.json()
            result = self.routes.swap_residents(body)
            self.swaps.append((time.monotonic(), body.get("activate", ""), result.get("swap", "")))
            return _as_response(result)

        async def hold(request):
            self.holds.append(time.monotonic())
            return _as_response(self.routes.hold_resident(await request.json()))

        async def status(_request):
            return web.json_response({"gpu": self.scheduler.status()})

        async def start_ticker(_app):
            self._ticker = asyncio.create_task(self._tick())

        async def stop_ticker(_app):
            self._ticker.cancel()

        app.on_startup.append(start_ticker)
        app.on_cleanup.append(stop_ticker)
        app.router.add_post("/residents/swap", swap)
        app.router.add_post("/residents/hold", hold)
        app.router.add_get("/status", status)
        return app


def _as_response(result: dict):
    """The control plane's error() answers carry their HTTP status; anything else is a 200."""
    status, payload = as_response(dict(result))
    return web.json_response(payload, status=status)


async def _serve(app) -> tuple[str, web.AppRunner]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return f"http://127.0.0.1:{runner.addresses[0][1]}", runner


@pytest.fixture
async def harness(monkeypatch):
    """build(**env) -> (switch_url, app, resident, smart, ops)."""
    created = []

    async def build(**env):
        resident, smart = StubEngine("resident", up=True), StubEngine("smart", up=False)
        ops = RealOps(resident, smart)
        urls = []
        for app in (ops.app(), resident.app(), smart.app()):
            url, runner = await _serve(app)
            urls.append(url)
            created.append(runner)
        settings = {
            "SWITCH_RESIDENT_URL": urls[1], "SWITCH_SMART_URL": urls[2],
            "SWITCH_RESIDENT_SERVICE": FAST, "SWITCH_SMART_SERVICE": SMART,
            "SWITCH_MIN_HOLD_S": "0", "SWITCH_BUSY_GRACE_S": "0", "SWITCH_SMART_IDLE_S": "30", "SWITCH_DRAIN_CAP_S": "30",
            "SWITCH_READY_TIMEOUT_S": "5", "SWITCH_READY_POLL_S": "0.1", "SWITCH_GPU_WAIT_S": "10",
            "SWITCH_SWAP_RETRY_S": "0.5",
            "SWITCH_TICK_S": "0.05", "SWITCH_QUEUE_POLL_S": "0.05", "SWITCH_HOLD_TTL_S": "0.6",
            "OPS_CONTROLLER_URL": urls[0], "OPS_CONTROLLER_TOKEN": OPS_TOKEN,
            **env,
        }
        for key, value in settings.items():
            monkeypatch.setenv(key, str(value))
        cfg = chat_switch.SwitchConfig()
        assert cfg.validate() == []
        app = chat_switch.make_app(cfg)
        url, runner = await _serve(app)
        created.append(runner)
        return url, app, resident, smart, ops

    yield build
    for runner in reversed(created):
        await runner.cleanup()


async def _chat(session, url: str, model: str, request_id: str, seconds: float = 0.0):
    async with session.post(f"{url}/{model}/v1/chat/completions",
                            json={"id": request_id, "seconds": seconds}) as r:
        return r.status, await r.json()


async def _until(predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.02)


# --- 1. two residents of one slot ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_resident_model_is_served_without_a_swap(harness):
    url, _, resident, _, ops = await harness()
    async with aiohttp.ClientSession() as s:
        assert await _chat(s, url, "resident", "r1") == (200, {"model": "resident", "id": "r1"})
    assert resident.answered == ["r1"] and ops.swapped_to(SMART) == []


@pytest.mark.asyncio
async def test_a_smart_request_swaps_the_slot_and_takes_no_lease(harness):
    url, app, resident, smart, ops = await harness()
    async with aiohttp.ClientSession() as s:
        assert await _chat(s, url, "smart", "s1") == (200, {"model": "smart", "id": "s1"})
    assert len(ops.swapped_to(SMART)) == 1 and smart.answered == ["s1"] and resident.up is False
    gpu = ops.scheduler.status()
    # The whole point: a smart window is not GPU work. Nothing is leased, running, queued or evicted.
    assert gpu["leased"] is False and gpu["running"] == [] and gpu["queued"] == [] and gpu["evicted_residents"] == {}
    assert gpu["idle_cached"] == {SMART: 29.3} and gpu["standby_residents"] == {FAST: 27.5}
    assert app[chat_switch.SWITCH].status()["active"] == "smart"


@pytest.mark.asyncio
async def test_a_new_switch_puts_the_resident_model_back(harness):
    """A switch that starts while the smart model has the slot (the previous one died mid-window)."""
    url, app, resident, smart, ops = await harness()
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s1")
        await app[chat_switch.SWITCH].settle()                      # what a starting switch does first
        assert resident.up is True and smart.up is False
        assert ops.scheduler.standby_residents == {SMART: 29.3}


@pytest.mark.asyncio
async def test_reads_never_move_the_gpu(harness):
    url, _, _, _, ops = await harness()
    async with aiohttp.ClientSession() as s, s.get(f"{url}/smart/v1/models") as r:
        assert r.status == 503  # the smart engine is down, and the read did not bring it up
    assert ops.swapped_to(SMART) == []


@pytest.mark.asyncio
async def test_an_unknown_prefix_is_a_404(harness):
    url, *_ = await harness()
    async with aiohttp.ClientSession() as s, s.post(f"{url}/v1/chat/completions", json={}) as r:
        assert r.status == 404


# --- 2. a swap never cuts an answer off -----------------------------------------------------------

@pytest.mark.asyncio
async def test_the_resident_answer_in_progress_finishes_before_the_swap(harness):
    url, _, resident, smart, ops = await harness()
    async with aiohttp.ClientSession() as s:
        long_answer = asyncio.create_task(_chat(s, url, "resident", "r-long", seconds=0.6))
        await _until(lambda: resident.started)
        smart_request = asyncio.create_task(_chat(s, url, "smart", "s1"))
        assert await long_answer == (200, {"model": "resident", "id": "r-long"})
        assert await smart_request == (200, {"model": "smart", "id": "s1"})
    # The swap (which stops the resident engine) was asked for only after the long answer was done.
    assert ops.swapped_to(SMART)[0] >= resident.started[0] + 0.6 - 0.05
    assert resident.answered == ["r-long"] and smart.answered == ["s1"]


@pytest.mark.asyncio
async def test_new_resident_requests_wait_while_a_swap_is_due_and_are_served_after(harness):
    """While the resident model drains for a waiting smart request, a new resident request is not
    admitted (that could hold the swap off forever); it is served when the GPU comes back."""
    url, _, resident, smart, ops = await harness(SWITCH_SMART_IDLE_S="0.3")
    async with aiohttp.ClientSession() as s:
        first = asyncio.create_task(_chat(s, url, "resident", "r1", seconds=0.4))
        await _until(lambda: resident.started)
        smart_request = asyncio.create_task(_chat(s, url, "smart", "s1"))
        await asyncio.sleep(0.1)
        late = asyncio.create_task(_chat(s, url, "resident", "r2"))
        results = await asyncio.gather(first, smart_request, late)
    assert [status for status, _ in results] == [200, 200, 200]
    assert resident.answered == ["r1", "r2"] and smart.answered == ["s1"]
    assert len(ops.swapped_to(SMART)) == 1 and len(ops.swapped_to(FAST)) == 1


# --- 3. neither side waits forever ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_waiting_resident_request_takes_the_gpu_back_after_the_smart_answer(harness):
    url, app, resident, smart, ops = await harness()
    async with aiohttp.ClientSession() as s:
        smart_request = asyncio.create_task(_chat(s, url, "smart", "s1", seconds=0.3))
        await _until(lambda: smart.started)
        resident_request = asyncio.create_task(_chat(s, url, "resident", "r1"))
        assert await smart_request == (200, {"model": "smart", "id": "s1"})
        assert await resident_request == (200, {"model": "resident", "id": "r1"})
    assert len(ops.swapped_to(FAST)) == 1
    assert app[chat_switch.SWITCH].status()["active"] == "resident"


@pytest.mark.asyncio
async def test_the_minimum_hold_keeps_a_busy_model_on_the_gpu(harness):
    """With work still coming for the smart model, a resident request waits out the minimum hold."""
    url, _, resident, smart, ops = await harness(SWITCH_MIN_HOLD_S="0.8")
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s1")
        held_from = ops.swapped_to(SMART)[0]
        smart_stream = asyncio.create_task(_chat(s, url, "smart", "s2", seconds=0.4))
        await _until(lambda: len(smart.started) == 2)
        resident_request = asyncio.create_task(_chat(s, url, "resident", "r1"))
        await asyncio.sleep(0.2)
        assert resident.answered == []          # s2 is running and the hold is not over
        assert await resident_request == (200, {"model": "resident", "id": "r1"})
        await smart_stream
    assert ops.swapped_to(FAST)[0] >= held_from + 0.4   # not swapped back before s2 finished


@pytest.mark.asyncio
async def test_an_idle_smart_model_gives_the_gpu_back(harness):
    url, app, resident, _, ops = await harness(SWITCH_SMART_IDLE_S="0.3")
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s1")
    await _until(lambda: ops.swapped_to(FAST) and resident.up)
    await _until(lambda: app[chat_switch.SWITCH].status()["ready"])
    assert app[chat_switch.SWITCH].status()["active"] == "resident"
    assert ops.scheduler.idle_cached == {FAST: 27.5}


@pytest.mark.asyncio
async def test_back_to_back_requests_keep_the_card_for_the_minimum_hold(harness):
    """A sequential caller (an agent loop, an eval) leaves a moment with nothing in flight between two
    requests. That gap is not idleness: the model keeps the GPU for the minimum hold while its caller keeps
    coming back, instead of swapping on every request (seen live: a swap every ~50 s)."""
    url, _, resident, smart, ops = await harness(SWITCH_MIN_HOLD_S="1.5", SWITCH_BUSY_GRACE_S="0.5")
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s0")                           # the smart model takes the card

        async def sequential_caller():
            for i in range(8):                                       # about 1 s of back-to-back requests
                assert (await _chat(s, url, "smart", f"s{i + 1}", seconds=0.05))[0] == 200
                await asyncio.sleep(0.08)                            # the caller's own work between calls

        caller = asyncio.create_task(sequential_caller())
        await asyncio.sleep(0.1)
        resident_request = asyncio.create_task(_chat(s, url, "resident", "r1"))
        await caller
        assert len(ops.swapped_to(SMART)) == 1 and ops.swapped_to(FAST) == []   # one window, no swap mid-loop
        assert await resident_request == (200, {"model": "resident", "id": "r1"})
    assert len(ops.swapped_to(FAST)) == 1


async def _yield(session, url: str) -> dict:
    async with session.post(f"{url}{chat_switch.CONTROL_PREFIX}/yield") as r:
        assert r.status == 200
        return await r.json()


@pytest.mark.asyncio
async def test_an_idle_smart_model_gives_the_slot_back_when_asked(harness):
    """`ordo deploy` asks for the slot back before it recreates anything. An idle smart model (nothing in
    flight or waiting, no request within the busy grace) gives it back at once, without the idle
    timeout; the answer comes when the resident model is serving again."""
    url, _, resident, smart, ops = await harness(SWITCH_BUSY_GRACE_S="0.2")
    async with aiohttp.ClientSession() as s:
        assert (await _yield(s, url))["yielded"] is True              # the resident already has it
        assert ops.swapped_to(SMART) == []
        await _chat(s, url, "smart", "s1")
        refused = await _yield(s, url)                                 # a request just finished: in use
        assert refused["yielded"] is False and ops.swapped_to(FAST) == []
        await asyncio.sleep(0.3)
        assert (await _yield(s, url))["yielded"] is True
        assert len(ops.swapped_to(FAST)) == 1 and resident.up and not smart.up
        assert ops.scheduler.status()["displaced_residents"] == []
        assert await _chat(s, url, "resident", "r1") == (200, {"model": "resident", "id": "r1"})


@pytest.mark.asyncio
async def test_a_smart_model_with_a_request_in_flight_keeps_the_slot(harness):
    url, _, _, _, ops = await harness()
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s0")
        long_answer = asyncio.create_task(_chat(s, url, "smart", "s1", seconds=0.5))
        await asyncio.sleep(0.1)
        assert (await _yield(s, url))["yielded"] is False
        assert (await long_answer)[0] == 200 and ops.swapped_to(FAST) == []


# --- 4. other GPU work comes first, after the smart answers in progress ---------------------------------

@pytest.mark.asyncio
async def test_a_render_waits_for_the_smart_answer_then_takes_the_card(harness):
    """A render queued while the smart model answers: the answer finishes (the switch holds the smart
    model against eviction), then the slot goes back to the fast model at once (no minimum hold, no idle
    drain) and the render runs. Meanwhile resident requests fail over, and a new smart request waits."""
    url, app, resident, smart, ops = await harness(SWITCH_MIN_HOLD_S="60", SWITCH_SMART_IDLE_S="60")
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s0")
        running = asyncio.create_task(_chat(s, url, "smart", "s1", seconds=0.8))
        await _until(lambda: len(smart.started) == 2)
        ops.submit_render()
        await _until(lambda: app[chat_switch.SWITCH].status()["draining"])
        assert ops.scheduler.queued_ids == [RENDER] and smart.up is True     # held: the render waits
        later = asyncio.create_task(_chat(s, url, "smart", "s2"))
        assert await running == (200, {"model": "smart", "id": "s1"})        # not cut off
        await _until(lambda: ops.scheduler.running_ids == [RENDER])
        assert FAST not in ops.backend.started                               # not loaded just to be evicted
        assert smart.answered == ["s0", "s1"]                                # s2 was not admitted on the way out
        assert smart.up is False and resident.up is False                    # the render has the card alone
        # The fast model has the slot again and returns after the render: evicted, not standby.
        assert ops.scheduler.evicted_residents == {FAST: 27.5} and ops.scheduler.standby_residents == {SMART: 29.3}
        started = time.monotonic()
        status, _ = await _chat(s, url, "resident", "r1")
        assert status in (502, 503)
        assert time.monotonic() - started < 2.0                              # failed over at once
        ops.end_render()
        assert await later == (200, {"model": "smart", "id": "s2"})
    assert len(ops.swapped_to(SMART)) == 2


@pytest.mark.asyncio
async def test_a_render_takes_the_card_from_an_idle_smart_model_at_once(harness):
    url, app, resident, smart, ops = await harness(SWITCH_MIN_HOLD_S="60", SWITCH_SMART_IDLE_S="60")
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s0")
        ops.submit_render()
        await _until(lambda: ops.scheduler.running_ids == [RENDER], timeout=3.0)
        assert smart.up is False
        ops.end_render()
        await _until(lambda: resident.up)                                    # the fast model is the one restored
        assert await _chat(s, url, "resident", "r1") == (200, {"model": "resident", "id": "r1"})


@pytest.mark.asyncio
async def test_a_dead_switch_cannot_keep_a_render_waiting(harness):
    """The hold is renewed by a live switch and ends on its own: with the switch gone, the render is
    admitted once the last hold runs out."""
    url, app, resident, smart, ops = await harness(SWITCH_MIN_HOLD_S="60", SWITCH_SMART_IDLE_S="60")
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s0")
    assert ops.holds, "the smart model was never held"
    app[chat_switch.LOOP].cancel()                                           # the switch stops renewing
    ops.submit_render()
    await _until(lambda: ops.scheduler.running_ids == [RENDER], timeout=3.0)


@pytest.mark.asyncio
async def test_resident_requests_fail_over_at_once_while_the_smart_model_waits_behind_a_render(harness):
    """A render has the GPU (the fast engine is evicted) and a smart request arrives: the smart model takes
    the slot and starts when the render ends. A resident request is refused at once meanwhile, so the
    gateway's CPU failover serves it as during any render, instead of waiting out the render."""
    url, _, resident, smart, ops = await harness()
    ops.submit_render()
    await _until(lambda: resident.up is False)
    async with aiohttp.ClientSession() as s:
        smart_request = asyncio.create_task(_chat(s, url, "smart", "s1"))
        await _until(lambda: ops.swapped_to(SMART))
        assert ops.swaps[-1][2] == "deferred" and smart.up is False
        started = time.monotonic()
        status, body = await _chat(s, url, "resident", "r1")
        assert status == 503 and body["error"]["type"] == "gpu_swap_refused"
        assert time.monotonic() - started < 0.5
        ops.end_render()
        assert await smart_request == (200, {"model": "smart", "id": "s1"})
    assert smart.answered == ["s1"]


@pytest.mark.asyncio
async def test_a_smart_request_waits_out_a_game_stream_past_the_gpu_wait(harness):
    """A game stream holds the card for as long as someone plays, so the smart request waits it out
    however long it runs, instead of being refused after SWITCH_GPU_WAIT_S as behind a render."""
    url, _, resident, smart, ops = await harness(SWITCH_GPU_WAIT_S="0.5")
    ops.broker.request(Job("game-stream-job", 31.8, "game-stream"))
    await _until(lambda: resident.up is False)
    async with aiohttp.ClientSession() as s:
        smart_request = asyncio.create_task(_chat(s, url, "smart", "s1"))
        await _until(lambda: ops.swapped_to(SMART))
        await asyncio.sleep(1.5)                                             # well past SWITCH_GPU_WAIT_S
        assert not smart_request.done()
        ops.broker.complete("game-stream-job")
        assert await smart_request == (200, {"model": "smart", "id": "s1"})


# --- 5. a swap that cannot be had ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_swap_that_cannot_be_had_is_a_503_and_the_resident_keeps_serving(harness):
    """Other work runs beside the fast model and the smart one does not fit with it."""
    url, _, resident, _, ops = await harness()
    ops.broker.request(Job("small-job", 4.0, "batch_item"))                 # fits beside the fast model
    async with aiohttp.ClientSession() as s:
        status, body = await _chat(s, url, "smart", "s1")
        assert status == 503 and body["error"]["type"] == "gpu_swap_refused"
        assert await _chat(s, url, "resident", "r1") == (200, {"model": "resident", "id": "r1"})
    assert resident.answered == ["r1"] and resident.up is True


@pytest.mark.asyncio
async def test_a_smart_engine_that_never_loads_gives_the_slot_back(harness):
    url, _, resident, smart, ops = await harness(SWITCH_READY_TIMEOUT_S="0.5")
    smart.loading_until = time.monotonic() + 60
    async with aiohttp.ClientSession() as s:
        status, body = await _chat(s, url, "smart", "s1")
        assert status == 503 and "did not become ready" in body["error"]["message"]
        await _until(lambda: resident.up)
        assert await _chat(s, url, "resident", "r1") == (200, {"model": "resident", "id": "r1"})
    assert ops.scheduler.idle_cached == {FAST: 27.5}


@pytest.mark.asyncio
async def test_an_ops_controller_outage_does_not_hold_resident_requests(harness):
    """Canonically no chat request needs ops-controller to complete. With the smart model on the card and
    ops-controller down, a resident request is forwarded at once (it fails over to the CPU model, as with the
    engine stopped) instead of waiting out the ready timeout; the swap back is asked again until it lands,
    and the resident model then serves again."""
    url, app, resident, smart, ops = await harness()
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s0")
        ops.down = True
        started = time.monotonic()
        status, _ = await _chat(s, url, "resident", "r1")
        assert status in (502, 503)                    # the stopped engine: the gateway fails over
        assert time.monotonic() - started < 2.0         # not the 5 s ready timeout
        assert ops.swapped_to(FAST) == []
        ops.down = False
        await _until(lambda: ops.swapped_to(FAST))      # the swap back was asked again
        await _until(lambda: resident.up)
        assert await _chat(s, url, "resident", "r2") == (200, {"model": "resident", "id": "r2"})


@pytest.mark.asyncio
async def test_the_smart_model_is_held_while_its_engine_loads(harness):
    """The step loop parks for the whole swap (_step returns early while swapping), so a slow engine
    load inside the readiness wait must renew the hold itself: a render queued during the load waits
    for the swap instead of undoing it."""
    url, app, _, smart, ops = await harness()
    smart.loading_until = time.monotonic() + 1.5   # /health answers 503 until then (the load runs long)
    async with aiohttp.ClientSession() as s:
        assert await _chat(s, url, "smart", "s1") == (200, {"model": "smart", "id": "s1"})
    during_load = [when for when in ops.holds if when < smart.loading_until]
    assert len(during_load) >= 2, "the hold was not renewed while the engine loaded"


def test_config_refuses_to_start_incomplete(monkeypatch):
    for key in ("SWITCH_RESIDENT_URL", "SWITCH_SMART_URL", "SWITCH_RESIDENT_SERVICE", "SWITCH_SMART_SERVICE",
                "OPS_CONTROLLER_URL", "OPS_CONTROLLER_TOKEN", "OPS_CONTROLLER_TOKEN_FILE"):
        monkeypatch.delenv(key, raising=False)
    problems = chat_switch.SwitchConfig().validate()
    assert len(problems) == 6
