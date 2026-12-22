"""The guarded Docker socket (ordo/control/docker_guard.py) in front of a fake engine on a real socket."""
from __future__ import annotations

import asyncio
import json
import sys
import threading

import pytest

from ordo.control.audit import AuditLog
from ordo.control.docker_guard import DockerGuard

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="asyncio has no Unix sockets on Windows")

CONTAINERS = {
    "web": {"Id": "id-web", "Name": "/web", "Config": {"Labels": {}}, "HostConfig": {}, "Mounts": []},
    "ops": {"Id": "id-ops", "Name": "/ops", "HostConfig": {}, "Mounts": [], "Config": {"Labels": {
        "com.docker.compose.project": "ordo", "com.docker.compose.service": "ops-controller"}}},
    "root": {"Id": "id-root", "Name": "/root", "Config": {"Labels": {}}, "HostConfig": {"Privileged": True}},
    "gpu": {"Id": "id-gpu", "Name": "/gpu", "Config": {"Labels": {}}, "HostConfig": {"DeviceRequests": [{}]}},
}
VOLUMES = {
    "mine": {"Labels": {"ordo.docker-guard": "1"}}, "data": {"Labels": None},
    "nfs": {"Options": {"type": "nfs", "o": "addr=nas,rw", "device": ":/x"}},
    "host": {"Options": {"type": "tmpfs", "o": "ro,bind", "device": "/"}},   # made before the guard was there
}
IMAGES = {"sha256:stack": {"RepoTags": ["mine:1", "ordo/agent-hermes:1"]}, "mine:1": {"RepoTags": ["mine:1"]},
          "mine": {"RepoTags": ["mine:latest", "ordo/agent-hermes:1"]}}   # `docker tag ordo/agent-hermes:1 mine`


class Engine:
    """Answers like dockerd and keeps every request it read, however many one connection carried."""

    def __init__(self):
        self.seen: list[tuple[str, str, bytes]] = []

    def answer(self, method: str, path: str) -> tuple[int, object]:
        parts = path.split("?")[0].removeprefix("/v1.45").strip("/").split("/")
        if method == "GET" and parts[0] == "containers" and parts[-1] == "json" and len(parts) == 3:
            return (200, CONTAINERS[parts[1]]) if parts[1] in CONTAINERS else (404, {"message": "No such container"})
        if method == "GET" and parts[0] == "volumes":
            return (200, VOLUMES[parts[1]]) if parts[1] in VOLUMES else (404, {"message": "no such volume"})
        if method == "GET" and parts[0] == "images" and parts[-1] == "json":
            name = "/".join(parts[1:-1])
            return (200, IMAGES[name]) if name in IMAGES else (404, {"message": "No such image"})
        if parts[0] == "exec" and parts[1] == "missing":
            return 404, {"message": "No such exec"}
        return 200, {}

    async def serve(self, reader, writer):
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode()
                method, path, _ = head.split("\r\n")[0].split(" ")
                headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in head.split("\r\n")[1:])}
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                self.seen.append((method, path, body))
                if path.endswith("/exec/ok/start"):
                    writer.write(b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
                    writer.write(b"output after input: " + await reader.read(-1))
                    break
                status, payload = self.answer(method, path)
                raw = json.dumps(payload).encode()
                writer.write(f"HTTP/1.1 {status} X\r\nContent-Length: {len(raw)}\r\n\r\n".encode() + raw)
                await writer.drain()
                if head.split("\r\n")[0].endswith("1.0") or headers.get("connection", "").lower() == "close":
                    break
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    def changes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.seen if method != "GET"]


def run(tmp_path, *requests: bytes, gpu_refusal=lambda raw: "the leased card"):
    """Send each request on its own connection; return (answers, engine, audit records)."""
    engine, audit = Engine(), AuditLog(tmp_path / "audit.log")

    async def scenario() -> list[bytes]:
        guard = DockerGuard(project="ordo", code_folder="/srv/dev", running_leases=lambda: ["job-1"],
                            gpu_refusal=gpu_refusal, audit=lambda: audit, engine_socket=str(tmp_path / "engine"))
        async with await asyncio.start_unix_server(engine.serve, path=str(tmp_path / "engine")):
            serving = asyncio.create_task(guard.run(tmp_path / "guard"))
            while not (tmp_path / "guard").exists():
                await asyncio.sleep(0.01)
            answers = []
            for request in requests:
                reader, writer = await asyncio.open_unix_connection(str(tmp_path / "guard"))
                writer.write(request)
                writer.write_eof()
                answers.append(await asyncio.wait_for(reader.read(-1), 10))
                writer.close()
            serving.cancel()
        return answers

    return asyncio.run(scenario()), engine, audit.tail(50)


def request(method: str, path: str, body: object = None, extra: str = "") -> bytes:
    raw = json.dumps(body).encode() if body is not None else b""
    return f"{method} {path} HTTP/1.1\r\nHost: d\r\nContent-Length: {len(raw)}\r\n{extra}\r\n".encode() + raw


UPGRADE = "Connection: Upgrade\r\nUpgrade: tcp\r\n"


def test_a_created_container_is_labelled_and_its_new_volume_can_be_removed_later(tmp_path):
    body = {"Image": "x", "Labels": {"a": "b"}, "HostConfig": {"Binds": ["fresh:/v"]}}
    _, engine, audit = run(tmp_path, request("POST", "/v1.45/containers/create?name=n", body))
    sent = {path: json.loads(raw) for method, path, raw in engine.seen if method == "POST"}
    assert sent["/volumes/create"] == {"Name": "fresh", "Labels": {"ordo.docker-guard": "1"}}
    assert sent["/v1.45/containers/create?name=n"]["Labels"] == {"a": "b", "ordo.docker-guard": "1"}
    assert [(r["action"], r["result"]) for r in audit] == [("docker.container.create", "ok")]


@pytest.mark.parametrize("method, path, body", [
    ("POST", "/containers/create", {"HostConfig": {"Privileged": True}}),
    ("POST", "/containers/create", {"HostConfig": {"DeviceRequests": [{"Count": -1}]}}),
    ("POST", "/containers/create", {"Labels": {"ordo.lease": "job-1"}, "HostConfig": {
        "DeviceRequests": [{"Count": -1}], "RestartPolicy": {"Name": "always"}}}),
    ("POST", "/containers/gpu/update", {"RestartPolicy": {"Name": "always"}}),
    ("POST", "/containers/create", {"HostConfig": {"VolumesFrom": ["root"]}}),
    ("POST", "/containers/ops/exec", {"Cmd": ["id"]}),
    ("POST", "/containers/root/exec", {"Cmd": ["id"]}),
    ("POST", "/containers/web/exec", {"Cmd": ["id"], "Privileged": True}),
    ("GET", "/containers/ops/archive?path=/run/secrets", None),
    ("POST", "/containers/ops/stop", None),
    ("POST", "/containers/gpu/start", None),
    ("DELETE", "/containers/web?v=1", None),
    ("DELETE", "/volumes/data", None),
    ("POST", "/volumes/create", {"Name": "x", "DriverOpts": {"type": "none", "o": "bind", "device": "/"}}),
    ("POST", "/volumes/create", {"Name": "x", "DriverOpts": {"type": "tmpfs", "o": "bind", "device": "/"}}),
    ("POST", "/volumes/create", {"Name": "ordo_docker-guard-code"}),
    ("POST", "/containers/create", {"HostConfig": {"Binds": ["host:/h"]}}),
    ("POST", "/commit?container=ops&repo=mine", {}),
    ("POST", "/commit?container=root&repo=mine", {}),
    ("POST", "/commit?container=web&container=ops&repo=mine", {}),
    ("POST", "/commit?repo=mine", {}),
    ("POST", "/networks/n/disconnect", {"Container": "ops"}),
    ("POST", "/images/x/tag?repo=ordo/ops-controller&tag=1", None),
    ("POST", "/images/create?fromImage=docker.io/ordo/ops-controller", None),
    ("POST", "/build?t=ok&t=ordo/agent", None),
    ("DELETE", "/images/ordo/agent-hermes:1", None),
    ("DELETE", "/images/sha256:stack?force=1", None),   # by id, every tag goes with it
    ("POST", "/images/prune?filters=%7B%22dangling%22%3A%5B%22false%22%5D%7D", None),
    ("POST", "/networks/prune", None),
])
def test_a_refused_call_never_reaches_the_engine_and_is_audited(tmp_path, method, path, body):
    (answered,), engine, audit = run(tmp_path, request(method, path, body))
    assert answered.startswith(b"HTTP/1.1 403 ") and b"Ordo Docker guard" in answered
    assert engine.changes() == [] and not any("archive" in path for _, path, _ in engine.seen)
    assert [r["result"] for r in audit] == ["refused"]


def test_what_the_agent_needs_goes_through_with_the_containers_full_id(tmp_path):
    lease = {"Labels": {"ordo.lease": "job-1"}, "HostConfig": {"DeviceRequests": [{"Count": -1}]}}
    _, engine, _ = run(tmp_path, request("POST", "/v1.45/containers/web/exec", {"Cmd": ["ls"]}),
                       request("POST", "/containers/web/stop"), request("DELETE", "/volumes/mine"),
                       request("POST", "/containers/create", lease),
                       request("POST", "/commit?container=web&repo=mine", {}),
                       request("POST", "/containers/create", {"HostConfig": {"Binds": ["nfs:/v"]}}),
                       request("DELETE", "/images/mine:1"), request("DELETE", "/images/mine"),
                       request("POST", "/build/prune"))
    assert engine.changes() == [("POST", "/v1.45/containers/id-web/exec"), ("POST", "/containers/id-web/stop"),
                                ("DELETE", "/volumes/mine"), ("POST", "/containers/create"),
                                ("POST", "/commit?container=web&repo=mine"), ("POST", "/containers/create"),
                                ("DELETE", "/images/mine:1"), ("DELETE", "/images/mine"),
                                ("POST", "/build/prune")]


def test_a_gpu_container_pinned_to_another_card_needs_no_lease(tmp_path):
    seen = []
    body = {"env": ["CUDA_VISIBLE_DEVICES=GPU-2"], "hostconfig": {"devicerequests": [{"driver": "nvidia"}]}}
    (answered,), _, _ = run(tmp_path, request("POST", "/containers/create", body), gpu_refusal=seen.append)
    assert answered.startswith(b"HTTP/1.1 200 ")
    assert seen == [{"Config": {"Env": ["CUDA_VISIBLE_DEVICES=GPU-2"]},
                     "HostConfig": {"Runtime": None, "DeviceRequests": [{"Driver": "nvidia", "DeviceIDs": None}]}}]


@pytest.mark.parametrize("first", [
    request("GET", "/_ping"),
    request("GET", "/_ping", extra=UPGRADE),
    request("POST", "/exec/missing/start", {}, UPGRADE),   # an upgrade the engine turns down
])
def test_a_second_request_on_the_connection_never_reaches_the_engine(tmp_path, first):
    (answered,), engine, _ = run(tmp_path, first + request("POST", "/volumes/prune"))
    assert answered.count(b"HTTP/1.1 ") == 1
    assert len(engine.seen) == 1


def test_output_still_arrives_after_the_input_has_ended(tmp_path):
    (answered,), _, _ = run(tmp_path, request("POST", "/exec/ok/start", {}, UPGRADE) + b"typed")
    assert answered.endswith(b"output after input: typed")


@pytest.mark.parametrize("raw", [
    b"POST /containers/create HTTP/1.1\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
    b"POST /build HTTP/1.1\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",   # a streamed body
    b"POST /images/x/tag?repo=a HTTP/1.1\r\nContent-Type: application/x-www-form-urlencoded\r\nContent-Length: 11\r\n\r\n"
    b"repo=ordo/x",
    b"nonsense\r\n\r\n",
])
def test_a_request_that_can_be_read_two_ways_is_refused(tmp_path, raw):
    (answered,), engine, audit = run(tmp_path, raw)
    assert answered.startswith(b"HTTP/1.1 403 ") and engine.seen == []
    assert [r["result"] for r in audit] == ["refused"]


def test_the_gpu_check_runs_off_the_event_loop(tmp_path):
    """It renders the config and runs nvidia-smi: on the loop it stalled every other connection."""
    on_the_loop = []

    def refusal(raw):
        on_the_loop.append(threading.current_thread() is threading.main_thread())
        return None

    run(tmp_path, request("POST", "/containers/create", {"HostConfig": {"DeviceRequests": [{"Count": -1}]}}),
        request("POST", "/containers/gpu/start"), gpu_refusal=refusal)
    assert on_the_loop == [False, False]
