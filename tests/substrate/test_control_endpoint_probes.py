"""The operator's endpoint probes: the source's `probes:` list, the background prober, the series.

Incident 2026-12-04: a leftover Docker network took the route to a storage host inside the Docker
VM. Every network mount hung for hours while each service's own health endpoint answered 200, and
no alert existed that looked at anything outside the stack.
"""
from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from ordo.control import endpoint_probes, metrics
from ordo.control.endpoint_probes import EndpointProbes
from ordo.render.config import Source
from ordo.render.probes import ProbeSpec, parse_probes

URL_PROBE = {"name": "media-server", "url": "https://media.example.com/health"}
TCP_PROBE = {"name": "storage-nfs", "tcp": "192.0.2.10:2049"}


# --- the source's list ----------------------------------------------------------------------------

def test_a_source_without_probes_has_none():
    assert Source.from_dict({}).probes == []


def test_probes_parse_in_order():
    assert parse_probes([URL_PROBE, TCP_PROBE]) == [
        ProbeSpec("media-server", "url", "https://media.example.com/health"),
        ProbeSpec("storage-nfs", "tcp", "192.0.2.10:2049"),
    ]


def test_a_tcp_probe_splits_into_host_and_port():
    assert ProbeSpec("a", "tcp", "192.0.2.10:2049").tcp_address() == ("192.0.2.10", 2049)
    assert ProbeSpec("a", "tcp", "[2001:db8::1]:2049").tcp_address() == ("2001:db8::1", 2049)


@pytest.mark.parametrize(("probes", "message"), [
    ("media", "must be a list"),
    (["media"], "must be a mapping"),
    ([{"name": "Media Server", "url": "http://a"}], "must match"),
    ([{"url": "http://a"}], "must match"),
    ([{"name": "a"}], "exactly one of"),
    ([{"name": "a", "url": "http://a", "tcp": "a:1"}], "exactly one of"),
    ([{"name": "a", "url": "ftp://a"}], "http:// or https://"),
    ([{"name": "a", "url": ""}], "empty url"),
    ([{"name": "a", "tcp": "hostonly"}], "host:port"),
    ([{"name": "a", "tcp": "host:0"}], "host:port"),
    ([{"name": "a", "tcp": "host:70000"}], "host:port"),
    ([{"name": "a", "tcp": "a:1", "interval": 5}], "unknown key 'interval'"),
    ([URL_PROBE, dict(TCP_PROBE, name="media-server")], "listed twice"),
])
def test_a_malformed_probe_fails_the_source_load(probes, message):
    with pytest.raises(ValueError, match=message):
        Source.from_dict({"probes": probes})


# --- one probe ------------------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - the http.server method name
        # /named answers like a CDN bot filter: 403 unless the probe names itself.
        named = self.headers.get("User-Agent") == endpoint_probes.USER_AGENT
        status = {"/ok": 200, "/moved": 302, "/missing": 404, "/broken": 503,
                  "/named": 200 if named else 403}[self.path]
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/ok")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def http_port():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize(("path", "up"), [("/ok", True), ("/moved", True), ("/named", True),
                                          ("/missing", False), ("/broken", False)])
def test_a_url_probe_is_up_on_a_status_under_400(http_port, path, up):
    spec = ProbeSpec("a", "url", f"http://127.0.0.1:{http_port}{path}")
    assert endpoint_probes.check(spec, 5.0) is up


def test_a_url_probe_of_a_closed_port_is_down():
    assert endpoint_probes.check(ProbeSpec("a", "url", f"http://127.0.0.1:{_closed_port()}/"), 2.0) is False


def test_a_tcp_probe_is_up_when_the_connection_is_accepted(http_port):
    assert endpoint_probes.check(ProbeSpec("a", "tcp", f"127.0.0.1:{http_port}"), 5.0) is True
    assert endpoint_probes.check(ProbeSpec("a", "tcp", f"127.0.0.1:{_closed_port()}"), 2.0) is False


def test_a_check_that_overruns_its_budget_reads_down_at_the_deadline(monkeypatch):
    # The socket-level timeouts are per operation, not per check: create_connection applies the
    # timeout to EVERY resolved address (a name with two black-holed A records took 2.0x on
    # 2026-12-05), urlopen's to every socket operation, and stdlib DNS resolution has none. Left
    # unbounded, five such endpoints stretch a round past the margin staleness_allowance leaves
    # it, blanking every series mid-outage. The hard deadline keeps one slow check within its
    # budget: overrun reads as down, the same as a timeout.
    def slow(_address, _timeout):
        time.sleep(2.5 * _timeout)
        return True
    monkeypatch.setattr(endpoint_probes, "_tcp_accepts", slow)
    started = time.monotonic()
    assert endpoint_probes.check(ProbeSpec("a", "tcp", "192.0.2.10:2049"), 0.4) is False
    assert time.monotonic() - started < 2 * 0.4


# --- the background prober ------------------------------------------------------------------------

class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _prober(specs, answers, clock=None, load=None):
    return EndpointProbes(load or (lambda: specs), interval=30.0,
                          check=lambda spec, _timeout: answers[spec.name], clock=clock or _Clock())


def test_no_readings_before_the_first_round():
    assert _prober(parse_probes([URL_PROBE]), {"media-server": True}).readings() is None


def test_a_round_records_every_probe():
    probes = _prober(parse_probes([URL_PROBE, TCP_PROBE]), {"media-server": True, "storage-nfs": False})
    probes.refresh()
    assert probes.readings() == {"media-server": True, "storage-nfs": False}


def test_an_empty_list_is_a_usable_round_with_no_series():
    probes = _prober([], {})
    probes.refresh()
    assert probes.readings() == {}


def test_an_edit_to_the_list_takes_effect_on_the_next_round():
    specs = parse_probes([URL_PROBE, TCP_PROBE])
    probes = _prober(specs, {"media-server": True, "storage-nfs": True}, load=lambda: list(specs))
    probes.refresh()
    del specs[0]
    probes.refresh()
    assert probes.readings() == {"storage-nfs": True}


def test_stale_answers_are_unknown_not_still_up():
    clock = _Clock()
    probes = _prober(parse_probes([URL_PROBE]), {"media-server": True}, clock=clock)
    probes.refresh()
    # One probe: past the missed-interval allowance plus what two rounds of its checks carry,
    # with no fresh round since.
    clock.now += endpoint_probes.staleness_allowance(30.0, endpoint_probes.PROBE_TIMEOUT_SECONDS, 2) + 1
    assert probes.readings() is None


def test_a_mass_outage_keeps_the_previous_round_readable():
    # Twelve endpoints all down at once (the storage host going away takes every probe aimed at it
    # with it): each check waits out ~the timeout, so a round takes ~2 minutes. Until the FOLLOWING
    # round has finished, the previous answers are still the freshest data there is; losing them
    # would blank every ordo_probe_up series and reset ProbeDown's `for: 5m` timer exactly during
    # the outage it pages for.
    clock = _Clock()
    names = [f"storage-{i}" for i in range(12)]
    specs = parse_probes([{"name": name, "tcp": f"192.0.2.{i + 1}:2049"} for i, name in enumerate(names)])

    def dead(_spec, _timeout):
        clock.now += 9.9    # the answer was stamped at the start of the check, like the real path
        return False

    probes = EndpointProbes(lambda: list(specs), interval=30.0, timeout=10.0, check=dead, clock=clock)
    probes.refresh()                     # round 0: stamps span 0 .. 108.9, published at 118.8
    clock.now += 30.0                    # the inter-round sleep; round 1 starts at 148.8
    for _ in range(11):                  # eleven of round 1's twelve checks have run ...
        dead(None, None)                 # ... the twelfth (and its publish) is still ahead
    # The oldest stored answer (t=0) is 257.7 s old here: far past four intervals, and past one
    # whole round of timeouts too.
    assert probes.readings() == {name: False for name in names}


def test_a_grown_list_stays_readable_while_the_longer_round_runs():
    # The operator grows the list mid-outage (digging into the incident): the in flight round is
    # far longer than the stored round's count predicts, and the stored answers are served until
    # it publishes. The prober learns the new length when the round LOADS the list — before its
    # slow checks run — and sizes the allowance on that newer list.
    clock = _Clock()
    grown = parse_probes([TCP_PROBE] + [
        {"name": f"extra-{i}", "tcp": f"198.51.100.{i + 1}:2049"} for i in range(11)])
    holder = {"specs": parse_probes([TCP_PROBE])}
    gate = threading.Event()
    calls = {"n": 0}

    def slow(_spec, _timeout):
        clock.now += 9.9    # stamped at the start of the check, like the real path
        calls["n"] += 1
        if calls["n"] == 12:
            gate.wait(timeout=5)    # hold the grown round open, just before it publishes
        return False

    probes = EndpointProbes(lambda: list(holder["specs"]), interval=30.0, timeout=10.0,
                            check=slow, clock=clock)
    probes.refresh()                     # one check: stamped at 0, published at 9.9
    clock.now += 30.0                    # the inter-round sleep; the operator grows the list now
    holder["specs"] = grown
    round_thread = threading.Thread(target=probes.refresh, daemon=True)     # the grown round
    round_thread.start()
    for _ in range(5000):                # until all twelve of its checks have run ...
        if calls["n"] >= 12:
            break                        # ... its publish (and the fresh answers) is still ahead
        time.sleep(0.001)
    # The stored answer is now at its survival peak, right before the grown round's publish
    # replaces it: past what the stored round's own count carries (140 s); only sizing on the
    # grown list keeps it readable.
    assert probes.readings() == {"storage-nfs": False}
    gate.set()
    round_thread.join(timeout=5)


def test_an_unreadable_source_leaves_no_readings_and_does_not_raise():
    def load():
        raise ValueError("probes: 'a' is listed twice")
    probes = _prober([], {}, load=load)
    probes.refresh()
    assert probes.readings() is None


# --- the series -----------------------------------------------------------------------------------

def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line and not line.startswith("#")]


def test_each_probe_is_one_series():
    text = metrics.render(metrics.Inputs(probes={"media-server": True, "storage-nfs": False}))
    assert 'ordo_probe_up{probe="media-server"} 1' in _lines(text)
    assert 'ordo_probe_up{probe="storage-nfs"} 0' in _lines(text)
    assert 'ordo_metrics_collector_ok{collector="probes"} 1' in _lines(text)


def test_no_usable_round_is_a_failed_collector_never_a_fake_zero():
    text = metrics.render(metrics.Inputs(probes=None, probes_failed=True))
    assert not [line for line in _lines(text) if line.startswith("ordo_probe_up")]
    assert 'ordo_metrics_collector_ok{collector="probes"} 0' in _lines(text)


def test_probes_not_wired_report_nothing():
    text = metrics.render(metrics.Inputs())
    assert "probe" not in text


def test_the_collector_reads_the_cached_answers():
    def text(readings):
        return metrics.MetricsCollector(None, None, {}, {}, probe_readings=readings).text()
    assert 'ordo_probe_up{probe="a"} 1' in _lines(text(lambda: {"a": True}))
    assert 'ordo_metrics_collector_ok{collector="probes"} 0' in _lines(text(lambda: None))
    assert "probe" not in text(None)
