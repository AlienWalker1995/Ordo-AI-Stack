"""The agent's Docker socket: a guarded copy of the engine's, served by ops-controller.

The agent mounts the folder this socket lives in, never the engine's own socket. Each connection
carries one request: it is read, judged (ordo/control/docker_policy.py), audited when it changes
something, sent to the engine as it was judged, and the answer is streamed back.

What keeps an unjudged request from reaching the engine:
- the path is matched whole, containers are sent on by their full id, and a judged body is re-encoded;
- exactly one request's bytes are forwarded: its length is counted, and the engine is told to close;
- a two-way stream (attach, exec, build session) opens only after the engine answered 101. Before
  that, bytes after the request could be read by the engine as another request.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import docker_policy as policy
from .audit import AuditLog
from .docker_policy import Call, Refused

ENGINE_SOCKET = "/var/run/docker.sock"
MAX_HEAD_BYTES = 64 * 1024
MAX_JUDGED_BODY_BYTES = 8 * 1024 * 1024
COPY_BYTES = 64 * 1024
CREATED = {policy.CREATED_LABEL: "1"}
# The query value that names the image each of these calls writes.
IMAGE_NAME_KEYS = {"image.build": "t", "image.tag": "repo", "image.commit": "repo", "image.pull": "fromImage"}
# Headers that decide how the request is framed; the guard writes these itself.
_FRAMING_HEADERS = frozenset({"connection", "upgrade", "content-length", "transfer-encoding", "expect", "keep-alive",
                              "host", "proxy-connection", "te", "trailer"})


class EngineError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Request:
    def __init__(self, method: str, path: str, query: str, headers: list[tuple[str, str]]):
        self.method, self.path, self.query, self.headers = method, path, query, headers

    def header(self, name: str) -> str:
        values = [value for key, value in self.headers if key == name]
        if len(values) > 1:
            raise Refused(f"the header {name} is sent twice")
        return values[0] if values else ""


class DockerGuard:
    """Judges and forwards. `running_leases` names the GPU leases that run now; `gpu_refusal` says why
    a GPU container could touch the leased card (ordo/control/managed.py), or None."""

    def __init__(self, *, project: str, code_folder: str, running_leases: Callable[[], list[str]],
                 gpu_refusal: Callable[[dict], str | None], audit: Callable[[], AuditLog],
                 engine_socket: str = ENGINE_SOCKET):
        self.project = project
        self.code_folder = code_folder
        self.code_volume = f"{project}_docker-guard-code"
        self.running_leases = running_leases
        self.gpu_refusal = gpu_refusal
        self.audit = audit
        self.engine_socket = engine_socket

    # ── one connection ──────────────────────────────────────────────────────────────────────────

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        method, path, action, name = "", "", "unknown", ""
        try:
            try:
                request = await read_request(reader)
                method, path = request.method, request.path
                call = policy.route(method, path)
                action, name = call.action, call.name
                path, body = await self.judge(call, request, reader)
            except Refused as e:
                self.record(method, action, name or path, 403, str(e))
                await answer(writer, 403, f"refused by the Ordo Docker guard: {e}")
                return
            except EngineError as e:
                self.record(method, action, name, e.status, str(e))
                await answer(writer, e.status, str(e))
                return
            status = await self.forward(request, path, body, reader, writer, stream=action in policy.STREAMS)
            self.record(method, action, name, status)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass   # the client or the engine went away
        except Exception as e:  # noqa: BLE001 - one bad connection must not end the guard, and must not pass
            print(f"[docker-guard] {method} {path[:200]}: {type(e).__name__}: {e}", flush=True)
            self.record(method, action, name or path, 500, type(e).__name__)
            await answer(writer, 500, "the Ordo Docker guard failed on this request; nothing was changed")
        finally:
            writer.close()

    def record(self, method: str, action: str, target: str, status: int, error: str | None = None) -> None:
        """One audit line for a call that changes something, and for every refusal."""
        if status != 403 and action in ("read", "exec.start", "exec.resize", "image.session", "auth"):
            return
        result = "ok" if status < 400 else "refused" if status < 500 else "error"
        extra = {"error": error[:300]} if error else {}
        try:
            self.audit().record(action=f"docker.{action}", target=target[:200], result=result, caller="hermes",
                                principal="hermes", method=method, status=status, **extra)
        except Exception as e:  # noqa: BLE001 - as in call_audit.py: a broken log must not stop the work
            print(f"[docker-guard] could not write the audit record: {e}", flush=True)

    # ── judging ─────────────────────────────────────────────────────────────────────────────────

    async def judge(self, call: Call, request: Request, reader: asyncio.StreamReader) -> tuple[str, bytes | None]:
        """The path to send on, and the body when it was judged (None: stream the client's own)."""
        if request.header("content-type").split(";")[0].strip().lower() in ("application/x-www-form-urlencoded",
                                                                           "multipart/form-data"):
            raise Refused("a form body can override what the address says")   # the engine merges the two
        body_framing(request)   # here, so a streamed body stated two ways is refused like any other
        path, action = request.path, call.action
        if call.name and action.startswith("container."):
            inspected = await self.inspect(call.name)
            path = path.replace(f"/containers/{call.name}", f"/containers/{inspected['Id']}", 1)
            await self.check_container(action, inspected, request.query)
        elif action == "image.commit":   # an image of a container holds its files
            committed = policy.query_values(request.query, "container")
            if len(committed) != 1:
                raise Refused("a commit names one container")
            await self.check_container("container.copy", await self.inspect(committed[0]), "")
        if action in ("container.create", "container.exec", "container.update", "volume.create", "network.create",
                      "network.connect"):
            body = policy.parse_body(await read_body(request, reader))
            await self.check_body(action, body)
            return path, json.dumps(body).encode()
        if action == "volume.remove":
            await self.check_volume_removal(call.name)
        elif action == "image.remove":
            await self.check_image_removal(call.name)
        elif action in IMAGE_NAME_KEYS:
            await self.check_image(action, request.query)
        return path, None

    async def check_container(self, action: str, inspected: dict, query: str) -> None:
        shown = str(inspected.get("Name") or "").lstrip("/")
        if policy.is_protected(inspected, self.project):
            raise Refused(f"{shown} is your own container or the control plane, which the operator changes from the "
                          "host. You may inspect it and read its logs; use the ops tools for the stack.")
        if action in ("container.exec", "container.attach", "container.copy", "container.update"):
            if why := policy.extra_rights(inspected, self.code_folder):
                raise Refused(f"{shown} can reach the host ({why}), so entering it is not available to you. "
                              "Use its own API, or ask the operator.")
        if action == "container.start" and policy.wants_gpu(inspected.get("HostConfig")):
            await self.check_gpu(inspected, (inspected.get("Config") or {}).get("Labels") or {})
        if action == "container.update" and policy.wants_gpu(inspected.get("HostConfig")):
            raise Refused(f"{shown} is on the GPU: remove it and create it again with the settings you want")
        if action == "container.remove" and policy.query_flag(query, "v") and not is_ours(inspected.get("Config")):
            raise Refused(f"{shown} was not created by you, and removing its volumes can delete data. "
                          "Remove it without --volumes.")

    async def check_gpu(self, inspected: dict, labels: dict) -> None:
        # gpu_refusal renders the config and runs nvidia-smi: off the loop, so other connections keep going.
        if labels.get(policy.LEASE_LABEL) or await asyncio.to_thread(self.gpu_refusal, inspected):
            policy.check_lease(labels, self.running_leases())

    async def check_body(self, action: str, body: dict[str, Any]) -> None:
        given = policy.fields(body)
        if action == "container.create":
            host = given.get("hostconfig")
            await self.check_options(host)
            labels = dict(given.get("labels") or {})
            if policy.wants_gpu(host):
                await self.check_gpu(policy.as_inspected(body), labels)
                if labels.get(policy.LEASE_LABEL):
                    policy.check_restart_policy(host)
            policy.set_field(body, "Labels", {**labels, **CREATED})
            for volume in policy.named_volumes(host):
                await self.create_missing_volume(volume)
            if host and policy.mount_from_code_volume(host, self.code_folder, self.code_volume):
                await self.ensure_code_volume()
        elif action == "container.update":
            await self.check_options(body)
            if policy.wants_gpu(body):
                raise Refused("a container cannot be given a GPU after it was created")
        elif action == "container.exec" and given.get("privileged"):
            raise Refused("a privileged exec has the host's rights")
        elif action == "volume.create":
            if unknown := {key for key, value in given.items() if value} - {"name", "driver", "driveropts", "labels"}:
                raise Refused(f"the volume option {sorted(unknown)[0][:60]!r} is not available to you")
            policy.check_volume_options(given.get("driver"), given.get("driveropts"))
            if given.get("name") == self.code_volume:
                raise Refused(f"the volume {self.code_volume} is the guard's own")
            policy.set_field(body, "Labels", {**dict(given.get("labels") or {}), **CREATED})
        elif action == "network.create" and str(given.get("driver") or "bridge") != "bridge":
            raise Refused("only bridge networks are available to you")
        elif action == "network.connect":
            inspected = await self.inspect(str(given.get("container") or ""))
            await self.check_container(action, inspected, "")
            policy.set_field(body, "Container", inspected["Id"])

    async def check_options(self, host_config: Any) -> None:
        """`check_host_config`, with the containers it names looked up first (it is not async)."""
        names: list[str] = []
        policy.check_host_config(host_config, code_folder=self.code_folder, ordinary=names.append)
        for name in names:
            inspected = await self.inspect(name)
            if policy.extra_rights(inspected, self.code_folder) or policy.is_protected(inspected, self.project):
                raise Refused(f"{name[:100]} can reach the host or is protected, so a container cannot share its "
                              "namespaces or volumes")

    async def check_volume_removal(self, name: str) -> None:
        volume = await self.engine_json("GET", f"/volumes/{name}")
        if not is_ours(volume):
            raise Refused(f"the volume {name} was not created by you, so it may hold data nobody can restore. "
                          "Tell the operator which volume you want removed and why.")

    async def check_image(self, action: str, query: str) -> None:
        """A stack service's image is found by name, so whoever can move that name decides what it runs."""
        if policy.query_values(query, "fromSrc"):
            raise Refused("an imported archive can replace the image of a stack service. Build or pull it instead.")
        for ref in policy.query_values(query, IMAGE_NAME_KEYS[action]):
            self.check_image_name(ref)
        if action == "image.build":
            for mode in policy.query_values(query, "networkmode"):
                await self.check_options({"NetworkMode": mode})
            if any(policy.query_values(query, "cgroupparent")):
                raise Refused("--cgroup-parent is not available to you")

    def check_image_name(self, ref: str) -> None:
        repository = ref.strip().casefold().removeprefix("docker.io/").removeprefix("index.docker.io/")
        if repository.startswith(f"{self.project}/".casefold()):
            raise Refused(f"images named {self.project}/... are the stack's own and are built by `ordo build` on "
                          "the host. Give yours another name.")

    async def check_image_removal(self, name: str) -> None:
        """Removing by a name drops that name; by an id or a digest, every name the image has."""
        self.check_image_name(name)
        try:
            image = await self.engine_json("GET", f"/images/{name}/json")
        except EngineError as e:
            if e.status == 404:
                return   # nothing to remove: the engine says so itself
            raise
        last = name.rsplit("/", 1)[-1]
        tagged = name if ":" in last or "@" in name else f"{name}:latest"   # stored as <name>:latest
        if tagged not in (image.get("RepoTags") or []):
            for tag in image.get("RepoTags") or []:
                self.check_image_name(tag)

    async def create_missing_volume(self, name: str) -> None:
        """The engine creates a missing volume without the label that lets the agent remove it again."""
        if name == self.code_volume:
            await self.ensure_code_volume()
            return
        try:
            if policy.binds_host_folder(await self.engine_json("GET", f"/volumes/{name}")):
                raise Refused(f"the volume {name} is a folder of the host. Ask the operator.")
        except EngineError as e:
            if e.status != 404:
                raise
            await self.engine_json("POST", "/volumes/create", {"Name": name, "Labels": CREATED})

    async def ensure_code_volume(self) -> None:
        """The code folder as a volume, so a mount from it can name a subpath."""
        device = policy.host_folder(self.code_folder)
        if (await self.engine_json("GET", "/info")).get("OperatingSystem") == "Docker Desktop":
            device = policy.DESKTOP_DRIVES + device
        options = {"type": "none", "o": "bind", "device": device}
        volume = await self.engine_json("POST", "/volumes/create",
                                        {"Name": self.code_volume, "Driver": "local", "DriverOpts": options})
        if volume.get("Options") != options:   # an existing volume is answered as it is
            raise Refused(f"the volume {self.code_volume} exists and is not the code folder: the operator has to "
                          "remove it")

    # ── the engine ──────────────────────────────────────────────────────────────────────────────

    async def inspect(self, name: str) -> dict:
        policy_name = policy.route("GET", f"/containers/{name}/json").name   # a plain name, or Refused
        return await self.engine_json("GET", f"/containers/{policy_name}/json")

    async def engine_json(self, method: str, path: str, body: dict | None = None) -> Any:
        """One small call of the guard's own."""
        payload = json.dumps(body).encode() if body is not None else b""
        engine_reader, engine_writer = await asyncio.open_unix_connection(self.engine_socket)
        try:
            # HTTP/1.0: the answer is not chunked and ends with the connection.
            engine_writer.write(f"{method} {path} HTTP/1.0\r\nHost: docker\r\nContent-Type: application/json\r\n"
                                f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
            head, _, raw = (await engine_reader.read(-1)).partition(b"\r\n\r\n")
        finally:
            engine_writer.close()
        status = int(head.split(b" ", 2)[1])
        answered = json.loads(raw) if raw.strip() else {}
        if status >= 400:
            raise EngineError(status, str(answered.get("message") or f"the engine answered {status}"))
        return answered

    async def forward(self, request: Request, path: str, body: bytes | None, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter, *, stream: bool) -> int:
        """Send one request on, stream the answer back, and return its status."""
        upgrade = request.header("upgrade") if stream else ""
        length, chunked = body_framing(request)
        head = [f"{request.method} {path}{'?' + request.query if request.query else ''} HTTP/1.1", "Host: docker"]
        head += [f"{key}: {value}" for key, value in request.headers if key not in _FRAMING_HEADERS]
        head += ["Connection: Upgrade", f"Upgrade: {upgrade}"] if upgrade else ["Connection: close"]
        if body is not None:
            head.append(f"Content-Length: {len(body)}")
        elif chunked:
            head.append("Transfer-Encoding: chunked")
        elif length or request.method in ("POST", "PUT"):
            head.append(f"Content-Length: {length}")
        engine_reader, engine_writer = await asyncio.open_unix_connection(self.engine_socket, limit=MAX_HEAD_BYTES)
        sending = None
        try:
            engine_writer.write("\r\n".join([*head, "", ""]).encode("latin-1") + (body or b""))
            await engine_writer.drain()
            if body is None:
                # At the same time as the answer: a build answers while its context is still being sent.
                sending = asyncio.create_task(copy_body(reader, engine_writer, length, chunked))
            answer_head = await engine_reader.readuntil(b"\r\n\r\n")
            status = int(answer_head.split(b" ", 2)[1])
            writer.write(answer_head)
            if status == 101:
                if sending is not None:
                    await sending
                await two_way(reader, writer, engine_reader, engine_writer)
            elif upgrade:
                # The engine did not switch and may keep its side open: pass on the answer it counted.
                await copy_answer(answer_head, engine_reader, writer)
            else:
                await answer_or_client_gone(copy_until_end(engine_reader, writer), reader, sending)
            return status
        finally:
            if sending is not None:
                sending.cancel()
            engine_writer.close()

    # ── the process ─────────────────────────────────────────────────────────────────────────────

    async def run(self, socket_path: Path) -> None:
        socket_path.unlink(missing_ok=True)   # left by the previous process
        serving: set[asyncio.Task] = set()

        def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            # Held here: asyncio keeps no reference to a connection's task, and may drop it half way.
            task = asyncio.create_task(self.serve(reader, writer))
            serving.add(task)
            task.add_done_callback(serving.discard)

        server = await asyncio.start_unix_server(connected, path=str(socket_path), limit=MAX_HEAD_BYTES)
        # Whoever mounts the folder may use it, and only the agent does: no shared group is needed.
        os.chmod(socket_path, 0o666)
        print(f"[docker-guard] serving the agent's Docker socket at {socket_path}", flush=True)
        async with server:
            await server.serve_forever()

    def start(self, socket_path: Path) -> None:
        threading.Thread(target=lambda: asyncio.run(self.run(socket_path)), daemon=True, name="docker-guard").start()


def is_ours(labelled: Any) -> bool:
    return policy.CREATED_LABEL in ((labelled or {}).get("Labels") or {})


# ── HTTP/1.1, one request per connection ────────────────────────────────────────────────────────


async def read_request(reader: asyncio.StreamReader) -> Request:
    head = await reader.readuntil(b"\r\n\r\n")
    try:
        lines = head[:-4].decode("ascii").split("\r\n")
        method, target, version = lines[0].split(" ")
    except ValueError as e:   # UnicodeDecodeError is one too
        raise Refused("the request is not plain HTTP") from e
    if version != "HTTP/1.1" or not method.isalpha() or not target.startswith("/"):
        raise Refused("the request is not plain HTTP/1.1")
    headers = []
    for line in lines[1:]:
        key, colon, value = line.partition(":")
        if not colon or not key or key != key.strip() or any(c in line for c in "\r\n\0"):
            raise Refused("a request header is malformed")
        headers.append((key.lower(), value.strip()))
    path, _, query = target.partition("?")
    return Request(method, path, query, headers)


def body_framing(request: Request) -> tuple[int, bool]:
    """(length, chunked). A request that states both could be read as two different ones."""
    length, encoding = request.header("content-length"), request.header("transfer-encoding").lower()
    if (length and encoding) or encoding not in ("", "chunked") or not (length or "0").isdigit():
        raise Refused("the request's length is not stated plainly")
    return int(length or 0), bool(encoding)


async def read_body(request: Request, reader: asyncio.StreamReader) -> bytes:
    length, chunked = body_framing(request)
    parts, total = [], 0
    async for part in body_parts(reader, length, chunked):
        total += len(part)
        if total > MAX_JUDGED_BODY_BYTES:
            raise Refused("the request body is too large to check")
        parts.append(part)
    return b"".join(parts)


async def body_parts(reader: asyncio.StreamReader, length: int, chunked: bool):
    """Exactly this request's body, piece by piece."""
    if not chunked:
        async for part in _exactly(reader, length):
            yield part
        return
    while True:
        size_line = (await reader.readuntil(b"\r\n")).split(b";", 1)[0].strip()
        if not size_line or size_line.strip(b"0123456789abcdefABCDEF"):
            raise Refused("the request body is malformed")
        size = int(size_line, 16)
        if size == 0:
            while await reader.readuntil(b"\r\n") != b"\r\n":
                pass   # trailers: dropped
            return
        async for part in _exactly(reader, size):
            yield part
        if await reader.readexactly(2) != b"\r\n":
            raise Refused("the request body is malformed")


async def _exactly(reader: asyncio.StreamReader, count: int):
    while count:
        part = await reader.read(min(count, COPY_BYTES))
        if not part:
            raise asyncio.IncompleteReadError(b"", count)
        count -= len(part)
        yield part


async def copy_body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, length: int, chunked: bool) -> None:
    async for part in body_parts(reader, length, chunked):
        writer.write(b"%x\r\n%b\r\n" % (len(part), part) if chunked else part)
        await writer.drain()
    if chunked:
        writer.write(b"0\r\n\r\n")
        await writer.drain()


async def copy_until_end(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while part := await reader.read(COPY_BYTES):
        writer.write(part)
        await writer.drain()


async def copy_answer(head: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    headers = dict(line.lower().split(b":", 1) for line in head.split(b"\r\n")[1:] if b":" in line)
    chunked = b"chunked" in headers.get(b"transfer-encoding", b"")
    await copy_body(reader, writer, int(headers.get(b"content-length", b"0")), chunked)


async def answer_or_client_gone(answering, reader: asyncio.StreamReader, sending: asyncio.Task | None) -> None:
    """Stream the answer until it ends, or until the client hangs up (Ctrl-C on `docker logs -f`)."""

    async def client_gone() -> None:
        if sending is not None:
            await sending
        while await reader.read(COPY_BYTES):
            pass   # one request per connection: anything more is not for the engine

    tasks = [asyncio.create_task(answering), asyncio.create_task(client_gone())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if tasks[0] in done:
            tasks[0].result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def two_way(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter,
                  engine_reader: asyncio.StreamReader, engine_writer: asyncio.StreamWriter) -> None:
    """Both directions until the engine's side ends. The end of the client's input is passed on alone:
    `docker exec -i` still wants the output after its input has ended."""

    async def client_to_engine() -> None:
        try:
            await copy_until_end(client_reader, engine_writer)
            engine_writer.write_eof()
        except OSError:
            pass   # the engine closed first: its output decides

    upstream = asyncio.create_task(client_to_engine())
    try:
        await copy_until_end(engine_reader, client_writer)
    finally:
        upstream.cancel()


async def answer(writer: asyncio.StreamWriter, status: int, message: str) -> None:
    body = json.dumps({"message": message}).encode()
    writer.write(f"HTTP/1.1 {status} Refused\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                 "Connection: close\r\n\r\n".encode() + body)
    await writer.drain()
