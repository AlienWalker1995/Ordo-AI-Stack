"""chat-switch against a stub ops-controller and two stub engines (real HTTP, real proxying).

The properties under test are the swap's requirements (docs/design/heavy-model-window.md):

  1. the resident model is served with no lease, and the smart model only under its lease;
  2. a swap never cuts an answer off: the model holding the GPU finishes what it is running first;
  3. neither side waits forever: the waiting side gets the GPU once the holder's minimum hold is over,
     and the smart model gives the GPU back when idle;
  4. a refused lease is an honest 503 for the smart request, and the resident model keeps serving.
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

GATE_DIR = Path(__file__).resolve().parents[1] / "services" / "gpu-gate"
# chat_switch imports its siblings (gate, secret_env) by name, as it does from /app in the image.
sys.path.insert(0, str(GATE_DIR))
chat_switch = importlib.import_module("chat_switch")

OPS_TOKEN = "switch-test-token"
JOB = "inference-engine-smart"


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


class StubOps:
    """ops-controller's lease API, behaving as the broker does for the smart engine's lease: admitting it
    stops the resident engine and starts the smart one; completing it does the reverse."""

    def __init__(self, resident: StubEngine, smart: StubEngine, *, reject: bool = False, queued_polls: int = 0):
        # queued_polls: the lease waits behind other work (a render) for this many /status polls.
        self.resident, self.smart, self.reject, self.queued_polls = resident, smart, reject, queued_polls
        # Another job (a render) queued: the scheduler admits nothing else and restores no resident until
        # the test clears it.
        self.other_queued = False
        self.other_running = False   # that job admitted: it holds the card until the test ends it
        self.down = False   # ops-controller stopped or being recreated: every call fails
        self.filed: list[float] = []
        self.released: list[float] = []   # completions that ended an admitted lease (not startup cleanup)
        self.beats: list[float] = []      # heartbeats, so a test can prove the lease is renewed
        self.running = False

    def _admit(self):
        self.running = True
        self.resident.up = False
        self.smart.up = True

    def _sched(self):
        if self.reject:
            return {"running": [], "rejected": [JOB], "queued": []}
        queued = [{"id": "gate-comfyui"}] if self.other_queued else []
        if self.filed and not self.running and not self.released_all():
            queued.append({"id": JOB})
        running = [{"id": JOB}] if self.running else []
        if self.other_running:
            running.append({"id": "gate-comfyui"})
        return {"running": running, "rejected": [], "queued": queued}

    def released_all(self):
        return len(self.released) >= len(self.filed)

    def app(self):
        @web.middleware
        async def require_token(request, handler):
            if self.down:
                return web.json_response({"error": "ops-controller down"}, status=503)
            if request.headers.get("Authorization") != f"Bearer {OPS_TOKEN}":
                return web.json_response({"error": "bad token"}, status=401)
            return await handler(request)

        app = web.Application(middlewares=[require_token])

        async def jobs(request):
            body = await request.json()
            assert body["id"] == JOB and body["vram_gb"] == 29.3
            self.filed.append(time.monotonic())
            if not self.reject and self.queued_polls == 0 and not (self.other_queued or self.other_running):
                self._admit()
            return web.json_response(self._sched())

        async def complete(request):
            assert (await request.json())["id"] == JOB
            if self.running:
                self.released.append(time.monotonic())
                self.running = False
                self.smart.up = False
                if self.other_queued:                      # the render is admitted and takes the card
                    self.other_queued, self.other_running = False, True
                else:
                    self.resident.up = True
            return web.json_response({"running": [], "rejected": []})

        async def heartbeat(_request):
            self.beats.append(time.monotonic())
            return web.json_response(self._sched())

        async def status(_request):
            if self.filed and not self.running and not self.reject and not self.released_all():
                self.queued_polls -= 1
                if self.queued_polls <= 0 and not (self.other_queued or self.other_running):
                    self._admit()
            return web.json_response({"gpu": self._sched()})

        app.router.add_post("/jobs", jobs)
        app.router.add_post("/jobs/complete", complete)
        app.router.add_post("/jobs/heartbeat", heartbeat)
        app.router.add_get("/status", status)
        return app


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

    async def build(*, reject: bool = False, queued_polls: int = 0, **env):
        resident, smart = StubEngine("resident", up=True), StubEngine("smart", up=False)
        ops = StubOps(resident, smart, reject=reject, queued_polls=queued_polls)
        urls = []
        for app in (ops.app(), resident.app(), smart.app()):
            url, runner = await _serve(app)
            urls.append(url)
            created.append(runner)
        settings = {
            "SWITCH_RESIDENT_URL": urls[1], "SWITCH_SMART_URL": urls[2],
            "SWITCH_MIN_HOLD_S": "0", "SWITCH_BUSY_GRACE_S": "0", "SWITCH_SMART_IDLE_S": "30", "SWITCH_DRAIN_CAP_S": "30",
            "SWITCH_READY_TIMEOUT_S": "5", "SWITCH_TICK_S": "0.05", "SWITCH_QUEUE_POLL_S": "0.05",
            "OPS_CONTROLLER_URL": urls[0], "OPS_CONTROLLER_TOKEN": OPS_TOKEN,
            "ORDO_LEASE_JOB_ID": JOB, "ORDO_LEASE_VRAM_GB": "29.3",
            "ORDO_LEASE_ACQUIRE_TIMEOUT_S": "2", "ORDO_LEASE_POLL_S": "0.05", "ORDO_LEASE_HEARTBEAT_S": "60",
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


# --- 1. each model under its own terms ------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_resident_model_is_served_without_a_lease(harness):
    url, _, resident, _, ops = await harness()
    async with aiohttp.ClientSession() as s:
        assert await _chat(s, url, "resident", "r1") == (200, {"model": "resident", "id": "r1"})
    assert resident.answered == ["r1"] and ops.filed == []


@pytest.mark.asyncio
async def test_a_smart_request_takes_the_lease_and_is_answered_by_the_smart_engine(harness):
    url, app, _, smart, ops = await harness()
    async with aiohttp.ClientSession() as s:
        assert await _chat(s, url, "smart", "s1") == (200, {"model": "smart", "id": "s1"})
    assert len(ops.filed) == 1 and smart.answered == ["s1"]
    status = app[chat_switch.SWITCH].status()
    assert status["active"] == "smart" and status["lease_held"] is True


@pytest.mark.asyncio
async def test_reads_never_move_the_gpu(harness):
    url, _, _, _, ops = await harness()
    async with aiohttp.ClientSession() as s, s.get(f"{url}/smart/v1/models") as r:
        assert r.status == 503  # the smart engine is down, and the read did not bring it up
    assert ops.filed == []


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
    # The lease (which stops the resident engine) was filed only after the long answer was done.
    assert ops.filed[0] >= resident.started[0] + 0.6 - 0.05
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
    assert len(ops.filed) == 1 and len(ops.released) == 1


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
    assert len(ops.released) == 1
    assert app[chat_switch.SWITCH].status()["active"] == "resident"


@pytest.mark.asyncio
async def test_the_minimum_hold_keeps_a_busy_model_on_the_gpu(harness):
    """With work still coming for the smart model, a resident request waits out the minimum hold."""
    url, _, resident, smart, ops = await harness(SWITCH_MIN_HOLD_S="0.8")
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s1")
        held_from = ops.filed[0]
        smart_stream = asyncio.create_task(_chat(s, url, "smart", "s2", seconds=0.4))
        await _until(lambda: len(smart.started) == 2)
        resident_request = asyncio.create_task(_chat(s, url, "resident", "r1"))
        await asyncio.sleep(0.2)
        assert resident.answered == []          # s2 is running and the hold is not over
        assert await resident_request == (200, {"model": "resident", "id": "r1"})
        await smart_stream
    assert ops.released[0] >= held_from + 0.4   # not swapped back before s2 finished


@pytest.mark.asyncio
async def test_an_idle_smart_model_gives_the_gpu_back(harness):
    url, app, resident, _, ops = await harness(SWITCH_SMART_IDLE_S="0.3")
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s1")
    await _until(lambda: ops.released and resident.up)
    await _until(lambda: app[chat_switch.SWITCH].status()["ready"])
    assert app[chat_switch.SWITCH].status()["active"] == "resident"


# --- 4. a refused lease -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_refused_lease_is_a_503_and_the_resident_keeps_serving(harness):
    url, _, resident, _, _ = await harness(reject=True)
    async with aiohttp.ClientSession() as s:
        status, body = await _chat(s, url, "smart", "s1")
        assert status == 503 and body["error"]["type"] == "gpu_swap_refused"
        assert await _chat(s, url, "resident", "r1") == (200, {"model": "resident", "id": "r1"})
    assert resident.answered == ["r1"]


@pytest.mark.asyncio
async def test_resident_requests_fail_over_at_once_while_the_smart_lease_waits_behind_other_work(harness):
    """A render holds the GPU (the resident engine is evicted) and the smart lease is queued behind it: a
    resident request is refused at once, so the gateway's CPU failover serves it as during any render,
    instead of waiting out the render."""
    url, _, resident, smart, ops = await harness(queued_polls=20)   # ~1 s queued at 0.05 s polls
    resident.up = False                                            # evicted by the render
    async with aiohttp.ClientSession() as s:
        smart_request = asyncio.create_task(_chat(s, url, "smart", "s1"))
        await _until(lambda: ops.filed)
        started = time.monotonic()
        status, body = await _chat(s, url, "resident", "r1")
        assert status == 503 and body["error"]["type"] == "gpu_swap_refused"
        assert time.monotonic() - started < 0.5
        assert await smart_request == (200, {"model": "smart", "id": "s1"})
    assert smart.answered == ["s1"]


@pytest.mark.asyncio
async def test_queued_gpu_work_takes_the_card_after_the_smart_answer_in_progress(harness):
    """A render queued while the smart model holds the GPU: the running smart answer finishes, then the lease
    is released at once (no minimum hold, no idle drain). Meanwhile resident requests fail over, and a new
    smart request waits for the lease behind the render."""
    url, app, resident, smart, ops = await harness(SWITCH_MIN_HOLD_S="60", SWITCH_SMART_IDLE_S="60")
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s0")
        running = asyncio.create_task(_chat(s, url, "smart", "s1", seconds=0.5))
        await _until(lambda: len(smart.started) == 2)
        ops.other_queued = True                                    # a render is submitted
        await _until(lambda: app[chat_switch.SWITCH].status()["draining"])
        later = asyncio.create_task(_chat(s, url, "smart", "s2"))
        assert await running == (200, {"model": "smart", "id": "s1"})   # not cut off
        await _until(lambda: ops.released)
        assert ops.released[0] >= smart.started[1] + 0.5 - 0.05   # released only after s1 finished
        assert smart.answered == ["s0", "s1"]                     # s2 was not admitted on the way out
        started = time.monotonic()
        status, _ = await _chat(s, url, "resident", "r1")         # the render holds the card
        assert status in (502, 503)
        assert time.monotonic() - started < 2.0                   # failed over at once, not after the render
        ops.other_running = False                                  # the render ends
        resident.up = True                                         # ops-controller restores the resident
        assert await later == (200, {"model": "smart", "id": "s2"})
    assert len(ops.filed) == 2


@pytest.mark.asyncio
async def test_an_ops_controller_outage_does_not_hold_resident_requests(harness):
    """Canonically no chat request needs ops-controller to complete. With the smart model on the card and
    ops-controller down, a resident request is forwarded at once (it fails over to the CPU model, as with the
    engine stopped) instead of waiting out the ready timeout; the release is retried until it lands, and
    the resident model then serves again."""
    url, app, resident, smart, ops = await harness()
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s0")
        ops.down = True
        started = time.monotonic()
        status, _ = await _chat(s, url, "resident", "r1")
        assert status in (502, 503)                    # the stopped engine: the gateway fails over
        assert time.monotonic() - started < 2.0         # not the 5 s ready timeout
        assert ops.released == []
        ops.down = False
        await _until(lambda: ops.released)              # the release was retried
        await _until(lambda: resident.up)
        assert await _chat(s, url, "resident", "r2") == (200, {"model": "resident", "id": "r2"})


@pytest.mark.asyncio
async def test_the_lease_is_heartbeated_while_the_engine_loads(harness):
    """The step loop parks for the whole swap (_step returns early while swapping), so a slow engine
    load inside the readiness wait must renew the held lease itself: heartbeats land while the engine
    loads, instead of the lease running out unattended."""
    url, app, _, smart, ops = await harness(ORDO_LEASE_HEARTBEAT_S="0.2")
    smart.loading_until = time.monotonic() + 3.0   # /health answers 503 until then (the load runs long)
    async with aiohttp.ClientSession() as s:
        assert await _chat(s, url, "smart", "s1") == (200, {"model": "smart", "id": "s1"})
    assert ops.beats, "the lease was never renewed while the engine loaded"
    assert ops.beats[0] < smart.loading_until      # ... and not only after the engine answered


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
        assert len(ops.filed) == 1 and ops.released == []          # one window, no swap mid-loop
        assert await resident_request == (200, {"model": "resident", "id": "r1"})
    assert len(ops.released) == 1


async def _yield(session, url: str) -> dict:
    async with session.post(f"{url}{chat_switch.CONTROL_PREFIX}/yield") as r:
        assert r.status == 200
        return await r.json()


@pytest.mark.asyncio
async def test_an_idle_smart_model_gives_the_card_back_when_asked(harness):
    """`ordo deploy` asks for the card back instead of waiting out a window that can last all day. An
    idle smart model (nothing in flight or waiting, no request within the busy grace) gives it back at
    once, without the idle timeout; the answer comes when the resident model is serving again."""
    url, _, resident, smart, ops = await harness(SWITCH_BUSY_GRACE_S="0.2")
    async with aiohttp.ClientSession() as s:
        assert (await _yield(s, url))["yielded"] is True              # the resident already has it
        assert ops.filed == []
        await _chat(s, url, "smart", "s1")
        refused = await _yield(s, url)                                 # a request just finished: in use
        assert refused["yielded"] is False and ops.released == []
        await asyncio.sleep(0.3)
        assert (await _yield(s, url))["yielded"] is True
        assert len(ops.released) == 1 and resident.up and not smart.up
        assert await _chat(s, url, "resident", "r1") == (200, {"model": "resident", "id": "r1"})


@pytest.mark.asyncio
async def test_a_smart_model_with_a_request_in_flight_keeps_the_card(harness):
    url, _, _, _, ops = await harness()
    async with aiohttp.ClientSession() as s:
        await _chat(s, url, "smart", "s0")
        long_answer = asyncio.create_task(_chat(s, url, "smart", "s1", seconds=0.5))
        await asyncio.sleep(0.1)
        assert (await _yield(s, url))["yielded"] is False
        assert (await long_answer)[0] == 200 and ops.released == []


def test_config_refuses_to_start_incomplete(monkeypatch):
    for key in ("SWITCH_RESIDENT_URL", "SWITCH_SMART_URL", "OPS_CONTROLLER_URL", "OPS_CONTROLLER_TOKEN",
                "OPS_CONTROLLER_TOKEN_FILE", "ORDO_LEASE_JOB_ID", "ORDO_LEASE_VRAM_GB"):
        monkeypatch.delenv(key, raising=False)
    problems = chat_switch.SwitchConfig().validate()
    assert len(problems) == 6
