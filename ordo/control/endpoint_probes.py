"""The operator's endpoint probes (the source's `probes:`), run in the background and read from memory.

GET /metrics reports `ordo_probe_up{probe="<name>"}` for every endpoint the operator listed
(ordo/render/probes.py), and the `ProbeDown` alert reads it. A probe waits out its timeout on a dead
endpoint, so a scrape never probes: `EndpointProbes` keeps the last answers, and its own thread
(ordo/control/serve.py) refreshes them, the same split as the GPU chat probe (chat_probe.py).

The list is read from the source on every round, so an edit to `probes:` takes effect without a
restart. The probes run from ops-controller, inside the stack's network: an endpoint the host can
reach but the containers cannot (a route lost inside the Docker VM) is reported down.
"""
from __future__ import annotations

import socket
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping

from ..render.probes import ProbeSpec

PROBE_INTERVAL_SECONDS = 30.0
PROBE_TIMEOUT_SECONDS = 10.0
# How many intervals without a fresh round mean the probe thread died or is stuck: the last
# answers are then unknown, not "still up". The series are left out and the `probes` collector is
# reported as failed. On top of these intervals a finished round stays readable while the FOLLOWING
# round is still running (see staleness_allowance): with many dead endpoints that takes minutes.
STALE_AFTER_INTERVALS = 4
# Sent with every URL probe. urllib's default ("Python-urllib/3.x") is refused with a 403 by CDN
# bot filters (observed on a Cloudflare-fronted endpoint, 2026-12-04), which would read as down.
USER_AGENT = "ordo-endpoint-probe"


def staleness_allowance(interval: float, timeout: float, checks: int) -> float:
    """Seconds a finished round may sit unreplaced before its answers read as stale.

    Beyond the missed-interval allowance (a dead or stuck probe thread), the survival time of the
    round's OLDEST answer: it is stamped at the start of the last FINISHED round and is only
    replaced when the FOLLOWING round has probed every endpoint. In the mass-outage case this
    feature exists for (every listed endpoint down, each check waiting out the timeout) that is two
    rounds of checks at the timeout apiece; less than that and a merely slow round reads as stale,
    blanking every `ordo_probe_up` series and resetting ProbeDown's `for:` timer exactly during
    the outage it pages for. Sized on `checks`: the stored answers' own count plus the newest
    list's length. That is two full rounds in steady state, and widens correctly while a longer
    round is in flight because a grown list was loaded (and its length recorded) when that round
    started.
    """
    return interval * STALE_AFTER_INTERVALS + checks * timeout


def _url_answers(url: str, timeout: float) -> bool:
    """True when a GET of `url` ends in a status under 400 within `timeout` (redirects followed)."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status < 400
    except Exception:  # noqa: BLE001 - refused, timed out, unresolvable, a 4xx or 5xx: all "not up"
        return False


def _tcp_accepts(address: tuple[str, int], timeout: float) -> bool:
    """True when `address` accepts a TCP connection within `timeout`."""
    try:
        with socket.create_connection(address, timeout=timeout):
            return True
    except OSError:
        return False


def check(spec: ProbeSpec, timeout: float) -> bool:
    """One probe of one endpoint, bounded by `timeout` plus the hand-off to a worker thread.

    The socket-level timeouts are per OPERATION, not per check: ``create_connection`` applies
    `timeout` to every resolved address of a name and ``urlopen`` to every socket operation (and
    stdlib DNS resolution is unbounded), so one check can take several times its budget - a name
    with two black-holed A records took 2.0x on 2026-12-05. Run the check in a worker thread with
    a hard deadline instead: overrun reads as down, the same as a timeout, instead of stretching
    the whole round past the margin staleness_allowance leaves it.
    """
    outcome: dict[str, bool] = {}

    def run() -> None:
        if spec.kind == "tcp":
            outcome["up"] = _tcp_accepts(spec.tcp_address(), timeout)
        else:
            outcome["up"] = _url_answers(spec.target, timeout)

    worker = threading.Thread(target=run, daemon=True, name=f"endpoint-probe-{spec.name}")
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        return False    # missed the deadline: down; the straggler finishes on its own
    return bool(outcome.get("up"))


class EndpointProbes:
    def __init__(self, load_specs: Callable[[], list[ProbeSpec]],
                 interval: float = PROBE_INTERVAL_SECONDS, timeout: float = PROBE_TIMEOUT_SECONDS,
                 check: Callable[[ProbeSpec, float], bool] = check,
                 clock: Callable[[], float] = time.monotonic):
        self._load_specs = load_specs
        self.interval = interval
        self.timeout = timeout
        self._check = check
        self._clock = clock
        self._lock = threading.Lock()
        # The last round: {probe name: (when probed, up)}. None until a round has read the source,
        # and again after a round that could not read it.
        self._answers: dict[str, tuple[float, bool]] | None = None
        # Length of the most recently LOADED list (set at load, before its checks run): the stored
        # answers are served until the next round publishes, so their staleness must be sized on
        # this newer length when the operator grew the list mid-round. 0 before the first load.
        self._list_size: int = 0

    def refresh(self) -> None:
        """One round: read the list, probe every endpoint, record the answers. Called by the probe
        thread. A source that cannot be read leaves no answers, so the collector reports failed."""
        try:
            specs = self._load_specs()
        except Exception as e:  # noqa: BLE001 - an unreadable source must not kill the probe thread
            print(f"[endpoint-probes] cannot read probes from the source: {e}", flush=True)
            with self._lock:
                self._answers = None
            return
        with self._lock:
            self._list_size = len(specs)    # known at load, before the slow checks: size staleness on it
        answers = {spec.name: (self._clock(), self._check(spec, self.timeout)) for spec in specs}
        with self._lock:
            self._answers = answers

    def readings(self) -> Mapping[str, bool] | None:
        """{probe name: up} from the last round. None when there is no usable round: none has run
        yet, the source could not be read, or an answer is stale."""
        with self._lock:
            answers, list_size = self._answers, self._list_size
        if answers is None:
            return None
        # Sized on this round's checks plus the newest loaded list length: while a longer in
        # flight round is still running, the stored answers are served until it publishes.
        allowance = staleness_allowance(self.interval, self.timeout, len(answers) + list_size)
        oldest_allowed = self._clock() - allowance
        if any(probed_at < oldest_allowed for probed_at, _up in answers.values()):
            return None
        return {name: up for name, (_probed_at, up) in answers.items()}

    def run_forever(self) -> None:
        """The probe thread's body."""
        while True:
            self.refresh()
            time.sleep(self.interval)
