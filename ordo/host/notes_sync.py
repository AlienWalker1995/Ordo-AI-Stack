"""`ordo notes-sync`: keep the host's notes folder in step with the notes database, through LiveSync.

The folder `<vault>/notes/` is a LiveSync device like the Obsidian apps: the official Self-hosted
LiveSync CLI (`livesync-cli`, pinned by digest in services/obsidian-livesync/cli.json) runs as a
native process on the host, reads the folder on NTFS directly and syncs it with CouchDB. Nothing sits
between the process and the folder (no bind mount, no polling), so the folder cannot report files as
gone that are not.

One scheduled task (`ordo notes-sync --install-schedule`, the same mechanism as `ordo deploy`) runs
this command every TICK_MINUTES. A pass holds an OS lock while it runs, so a second pass finds the
lock taken and ends at once; the pass that holds it supervises the CLI and starts it again when it
exits. After a reboot the next tick starts it.

Before each start, and every ROOT_CHECK_SECONDS while the CLI runs, the pass checks what the CLI cannot: that the folder is the vault. The CLI refuses a
folder that does not exist and ignores a folder that vanishes while it runs, but it treats a folder
that exists and is empty (a drive that did not mount, a folder swapped for a new one) as a folder
whose files were all deleted. The marker file MARKER, written when the folder is first adopted and
never synced (hidden files are not), is how the pass tells the vault from a stand-in.

The CLI daemon never settles a conflict (an edit against a move of the same file, or two edits). The
supervisor looks for conflicts every few minutes and settles them with the CLI's own `resolve` command,
keeping every edit (ordo/host/notes_resolve.py).

CouchDB is reached the way the Obsidian devices reach it: through the edge's /couchdb route, with
CouchDB's own login. CouchDB publishes no host port, so the host's native process needs the edge on.

The CLI cannot create the database or set CouchDB up, so every pass that starts the CLI first makes
CouchDB's settings and databases what LiveSync needs (idempotent). State, the CLI's own database and
its log live in <out>/notes-sync/.
"""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from . import deploy, notes_resolve, parity

TASK_NAME = "Ordo notes sync"
COMMAND = "notes-sync"
TICK_MINUTES = 5
MARKER = ".ordo-notes-root"
# Loaded into the CLI's node process (`node --require`), see notes_sync_stop.cjs.
STOP_REQUEST = Path(__file__).with_name("notes_sync_stop.cjs")
PIN_FILE = Path(__file__).resolve().parents[2] / "services" / "obsidian-livesync" / "cli.json"
# A CLI that exits sooner than this after its start has not been running, it has been failing.
FAST_EXIT_SECONDS = 60.0
FAST_EXITS_BEFORE_GIVING_UP = 5
MAX_BACKOFF_SECONDS = 300.0
COUCHDB_TIMEOUT_SECONDS = 30
# The values LiveSync's own "Fix" button applies, and the CORS the Obsidian apps need.
COUCHDB_SETTINGS: tuple[tuple[str, str, str], ...] = (
    ("chttpd", "max_http_request_size", "4294967296"),
    ("couchdb", "max_document_size", "50000000"),
    ("chttpd", "require_valid_user", "true"),
    ("chttpd", "require_valid_user_except_for_up", "true"),
    ("httpd", "enable_cors", "true"),
    ("chttpd", "enable_cors", "true"),
    ("cors", "origins", "app://obsidian.md,capacitor://localhost,http://localhost"),
    ("cors", "credentials", "true"),
    ("cors", "methods", "GET, PUT, POST, HEAD, DELETE"),
    ("cors", "headers", "accept, authorization, content-type, origin, referer"),
    ("httpd", "WWW-Authenticate", 'Basic realm="couchdb"'),
)
# The system databases and the notes database. What closes the server to anonymous requests is
# require_valid_user in the settings above, applied before these are created.
COUCHDB_DATABASES = ("_users", "_replicator", "_global_changes")


@dataclasses.dataclass(frozen=True)
class Pin:
    image: str
    node: str
    tweaks: dict[str, object]

    @classmethod
    def load(cls, path: Path = PIN_FILE) -> Pin:
        doc = json.loads(path.read_text(encoding="utf-8"))
        image = str(doc["image"])
        if "@sha256:" not in image:
            raise ValueError(f"{path}: the CLI image must be pinned by digest, got {image!r}")
        return cls(image=image, node=str(doc["node"]), tweaks=dict(doc["tweaks"]))


@dataclasses.dataclass(frozen=True)
class Settings:
    notes_dir: Path
    couchdb_url: str
    user: str
    password: str = dataclasses.field(repr=False)
    passphrase: str = dataclasses.field(repr=False)
    database: str


def edge_couchdb_url(edge_hostname: str) -> str:
    """CouchDB as the Obsidian devices reach it: the edge's /couchdb route (Caddy strips the prefix and
    proxies to CouchDB, which enforces its own login). CouchDB publishes no host port."""
    return f"https://{edge_hostname}/couchdb"


def settings_from_env(env: Mapping[str, str], secret_env: Mapping[str, str]) -> Settings | None:
    """The sync's settings from the rendered .env and secrets.env, or None when notes sync is off.
    Raises ValueError naming the key when one is missing (a declared secret never reads as empty), or
    when the edge is off (CouchDB is reachable from the host only through it)."""
    if env.get("NOTES_ENABLED") != "1":
        return None
    data_path = env.get("DATA_PATH", "")
    if not data_path:
        raise ValueError("DATA_PATH is not set in the rendered .env: render first (ordo render)")
    if env.get("EDGE_ENABLED") != "1":
        raise ValueError("notes sync reaches CouchDB through the edge, like the Obsidian devices, and the edge is off: "
                         "enable it (`ordo remote enable`), then render")
    values = {}
    for key, source in (("COUCHDB_USER", env), ("LIVESYNC_DATABASE", env), ("CADDY_TAILNET_HOSTNAME", env),
                        ("COUCHDB_PASSWORD", secret_env), ("LIVESYNC_E2EE_PASSPHRASE", secret_env)):
        if not source.get(key):
            raise ValueError(f"{key} is not set: render the stack (ordo render)")
        values[key] = source[key]
    vault = Path(env.get("MEMORY_VAULT_PATH") or f"{data_path}/memory-vault")
    return Settings(notes_dir=vault / "notes", couchdb_url=edge_couchdb_url(values["CADDY_TAILNET_HOSTNAME"]),
                    user=values["COUCHDB_USER"], password=values["COUCHDB_PASSWORD"],
                    passphrase=values["LIVESYNC_E2EE_PASSPHRASE"], database=values["LIVESYNC_DATABASE"])


# --------------------------------------------------------------------------- #
# The folder: is it the vault?
# --------------------------------------------------------------------------- #


def check_root(notes_dir: Path, expected_id: str | None) -> str | None:
    """Why the folder must not be synced, or None when it is the vault.

    `expected_id` is the id recorded when the folder was adopted (None before the first adoption)."""
    if not notes_dir.is_dir():
        return f"the notes folder {notes_dir} does not exist"
    if expected_id is None:
        return None
    marker = notes_dir / MARKER
    try:
        found = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return (f"{marker} is missing: the folder is not the one this sync adopted (an unmounted drive, a swapped "
                f"folder?). Nothing is synced until it is back. If the folder is right, see docs/runbooks/notes-sync.md")
    if found != expected_id:
        return f"{marker} holds another id than the one recorded in the sync's state"
    return None


# --------------------------------------------------------------------------- #
# State on disk
# --------------------------------------------------------------------------- #


@dataclasses.dataclass
class State:
    root_id: str | None = None   # the id in the marker file; set when the folder is adopted

    @classmethod
    def load(cls, path: Path) -> State:
        try:
            return cls(root_id=json.loads(path.read_text(encoding="utf-8")).get("root_id"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as e:
            raise ValueError(f"{path} cannot be read ({type(e).__name__}): fix or remove it, a fresh state would "
                             "adopt the folder again") from None

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dataclasses.asdict(self)), encoding="utf-8")
        os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# CouchDB
# --------------------------------------------------------------------------- #

Request = Callable[[str, str, bytes | None], int]


def _http(settings: Settings) -> Request:
    token = base64.b64encode(f"{settings.user}:{settings.password}".encode()).decode()

    def call(method: str, path: str, body: bytes | None) -> int:
        req = urllib.request.Request(settings.couchdb_url + path, data=body, method=method,
                                     headers={"Authorization": f"Basic {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=COUCHDB_TIMEOUT_SECONDS) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code
    return call


def configure_couchdb(settings: Settings, call: Request) -> None:
    """Make CouchDB what LiveSync needs: its settings, its system databases and the notes database.
    Safe to repeat. Raises RuntimeError naming what failed."""
    for section, key, value in COUCHDB_SETTINGS:
        status = call("PUT", f"/_node/_local/_config/{section}/{key}", json.dumps(value).encode())
        if status != 200:
            raise RuntimeError(f"CouchDB refused {section}/{key} (HTTP {status})")
    for database in (*COUCHDB_DATABASES, settings.database):
        status = call("PUT", f"/{database}", None)
        if status not in (201, 202, 412):   # created, accepted, or already there
            raise RuntimeError(f"CouchDB could not create {database} (HTTP {status})")


# --------------------------------------------------------------------------- #
# The CLI: bundle, settings, process
# --------------------------------------------------------------------------- #

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def node_version_ok(version: str, wanted: str) -> bool:
    """`version` is `node --version` output (v24.1.0); `wanted` is the pin's `>=MAJOR.MINOR`."""
    want = re.fullmatch(r">=(\d+)\.(\d+)", wanted)
    have = re.fullmatch(r"v(\d+)\.(\d+)\.\d+", version.strip())
    if not want or not have:
        raise ValueError(f"cannot compare node version {version!r} with {wanted!r}")
    return (int(have[1]), int(have[2])) >= (int(want[1]), int(want[2]))


def bundle_dir(state_dir: Path, image: str) -> Path:
    return state_dir / "cli" / image.split("@sha256:")[1][:16]


def ensure_bundle(state_dir: Path, image: str, *, run: Runner = subprocess.run) -> Path:
    """The CLI as the pinned image ships it (its bundle and node_modules, every platform's native
    modules included), copied out once per digest. The digest names the bytes that run."""
    target = bundle_dir(state_dir, image)
    if (target / "dist" / "index.cjs").is_file():
        return target
    name = f"ordo-notes-sync-extract-{os.getpid()}"
    staging = target.with_name(target.name + ".part")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        for argv in (["docker", "create", "--name", name, image], ["docker", "cp", f"{name}:/app/.", str(staging)]):
            proc = run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"`{' '.join(argv[:2])}` failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    finally:
        run(["docker", "rm", "-f", name], capture_output=True, check=False)
    if not (staging / "dist" / "index.cjs").is_file():
        raise RuntimeError(f"{image} does not hold /app/dist/index.cjs")
    os.replace(staging, target)
    return target


# What the CLI writes into its settings file after `fetch` and must keep: the suffix names its local
# database, so a settings file rendered without it opens another, empty database, which the remote then
# refuses ("not yet accepted").
CLI_OWNED_SETTINGS = ("additionalSuffixOfDatabaseName",)


def render_cli_settings(defaults: Mapping[str, object], pin: Pin, settings: Settings,
                        previous: Mapping[str, object] | None = None) -> dict[str, object]:
    """The CLI's settings file: its own defaults, the tweaks the database was created with (the pin
    file), what the CLI itself recorded in the file last time, and this stack's coordinates and secrets."""
    out = dict(defaults)
    out.update(pin.tweaks)
    out.update({key: previous[key] for key in CLI_OWNED_SETTINGS if previous and key in previous})
    out.update({"couchDB_URI": settings.couchdb_url, "couchDB_USER": settings.user,
                "couchDB_PASSWORD": settings.password, "couchDB_DBNAME": settings.database,
                "passphrase": settings.passphrase})
    return out


def cli_argv(node: str, bundle: Path, state_dir: Path, notes_dir: Path, *command: str) -> list[str]:
    return [node, str(bundle / "dist" / "index.cjs"), str(state_dir / "db"), "--settings",
            str(state_dir / "settings.json"), "--vault", str(notes_dir), *command]


def daemon_argv(node: str, bundle: Path, state_dir: Path, notes_dir: Path) -> list[str]:
    """The long-running CLI, with the stop request loaded into its node process."""
    return with_stop_request(cli_argv(node, bundle, state_dir, notes_dir, "daemon"))


def with_stop_request(argv: Sequence[str]) -> list[str]:
    """`argv` (node, bundle, ...) with the stop request loaded into the CLI's node process."""
    return [argv[0], "--require", str(STOP_REQUEST), *argv[1:]]


def write_settings(state_dir: Path, bundle: Path, node: str, pin: Pin, settings: Settings, *,
                   run: Runner = subprocess.run) -> None:
    """Write <state>/settings.json (owner-only where the OS has modes). The CLI refuses a database
    folder that does not exist, so this makes it."""
    (state_dir / "db").mkdir(parents=True, exist_ok=True)
    defaults = state_dir / "defaults.json"
    defaults.unlink(missing_ok=True)
    proc = run([node, str(bundle / "dist" / "index.cjs"), "init-settings", str(defaults)],
               capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if proc.returncode != 0 or not defaults.is_file():
        raise RuntimeError(f"the CLI could not write its default settings: {(proc.stderr or proc.stdout).strip()[:300]}")
    target = state_dir / "settings.json"
    previous = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else None
    rendered = render_cli_settings(json.loads(defaults.read_text(encoding="utf-8")), pin, settings, previous)
    defaults.unlink()
    tmp = target.with_suffix(".tmp")
    tmp.write_text("", encoding="utf-8")
    restrict_to_operator(tmp, run=run)   # before the secrets are written into it
    tmp.write_text(json.dumps(rendered, indent=1), encoding="utf-8")
    os.replace(tmp, target)


def restrict_to_operator(path: Path, *, run: Runner = subprocess.run) -> None:
    """Make `path` readable by the operator only: mode 0600, and on Windows an NTFS ACL that drops the
    inherited entries (chmod there changes nothing but the read-only flag). The settings file holds the
    CouchDB password and the E2EE passphrase in clear text, because the CLI reads them from it. A failure
    is printed, not raised: the file is a second copy of what out/secrets.env already holds."""
    try:
        path.chmod(0o600)
    except OSError:
        pass
    if os.name != "nt":
        return
    domain, user = os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME", "")
    account = domain + chr(92) + user if domain else user
    proc = run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{account}:(F)"],
               capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if proc.returncode != 0:
        print(f"ordo notes-sync: could not restrict {path} to {account}: {(proc.stdout or proc.stderr).strip()[:200]}",
              file=sys.stderr)


def is_adopted(state_dir: Path) -> bool:
    """Whether the CLI's own database exists, that is whether `fetch` has run for this folder."""
    return (state_dir / "db" / ".livesync").is_dir()


# --------------------------------------------------------------------------- #
# One pass
# --------------------------------------------------------------------------- #

Spawn = Callable[[Sequence[str], Path], "subprocess.Popen[bytes]"]


def _spawn(argv: Sequence[str], log: Path) -> subprocess.Popen[bytes]:
    log.parent.mkdir(parents=True, exist_ok=True)
    stream = log.open("ab")
    # Windows can ask only a process of its own group to stop gracefully (CTRL_BREAK_EVENT, see _stop)
    group = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    proc = subprocess.Popen(list(argv), stdout=stream, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            creationflags=group)
    _tie_to_this_process(proc)
    return proc


def supervise(argv: Sequence[str], log: Path, root_check: Callable[[], str | None], *,
              resolver: notes_resolve.Resolver | None = None, check_interval: float = notes_resolve.CHECK_INTERVAL_SECONDS,
              spawn: Spawn = _spawn, sleep: Callable[[float], None] = time.sleep,
              clock: Callable[[], float] = time.monotonic) -> int:
    """Run the CLI and start it again when it exits, until it keeps failing fast. The folder is
    checked before every start. Every `check_interval` the resolver looks for conflicts the daemon cannot
    settle; when there are some, the daemon is stopped for the length of the settle pass and started again.
    While the CLI runs the folder is checked every ROOT_CHECK_SECONDS: a folder that stops being the vault
    stops the CLI and ends the pass. A stop signal to this process (SIGTERM, Ctrl+Break) stops the CLI too.
    0 = stopped on purpose, 1 = gave up or the folder is not the vault."""
    fast_exits = 0
    backoff = 5.0
    while True:
        problem = root_check()
        if problem:
            print(f"ordo notes-sync: not starting the CLI: {problem}", file=sys.stderr)
            return 1
        started = clock()
        proc = spawn(argv, log)
        try:
            with _stop_on_signals():
                code = _wait_for_exit(proc, resolver, check_interval, root_check, clock=clock)
        except KeyboardInterrupt:
            _stop(proc)
            return 0
        except RootLost as lost:
            # not a graceful stop: the CLI would finish pushing the deletions it has queued
            proc.kill()
            proc.wait()
            print(f"ordo notes-sync: stopped the CLI, the folder is no longer the vault: {lost}", file=sys.stderr)
            return 1
        if code is None:   # stopped by the supervisor to settle conflicts: start again at once
            continue
        if clock() - started < FAST_EXIT_SECONDS:
            fast_exits += 1
            if fast_exits >= FAST_EXITS_BEFORE_GIVING_UP:
                print(f"ordo notes-sync: the CLI exited {fast_exits} times within {FAST_EXIT_SECONDS:.0f}s (last "
                      f"code {code}); giving up until the next scheduled pass. Log: {log}", file=sys.stderr)
                return 1
        else:
            fast_exits, backoff = 0, 5.0
        print(f"ordo notes-sync: the CLI exited with code {code}; starting it again in {backoff:.0f}s", file=sys.stderr)
        sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)


STOP_GRACE_SECONDS = 30
# How often the folder is checked against its marker while the CLI runs. The CLI treats an emptied folder as
# a folder whose files were all deleted and sends the deletions at once, so this is kept short.
ROOT_CHECK_SECONDS = 0.2


def _stop(proc: subprocess.Popen[bytes]) -> None:
    """Stop the CLI so it closes its own database: it handles SIGTERM and SIGINT by finishing its
    writes and unloading. Where that cannot be asked (see _ask_to_stop) or the CLI does not exit within
    the grace period, kill it: its database recovers from a kill, the next start replays from it."""
    if _ask_to_stop(proc):
        try:
            proc.wait(timeout=STOP_GRACE_SECONDS)
            return
        except subprocess.TimeoutExpired:
            print(f"ordo notes-sync: the CLI did not stop within {STOP_GRACE_SECONDS}s; killing it", file=sys.stderr)
    proc.kill()
    proc.wait()


def _ask_to_stop(proc: subprocess.Popen[bytes]) -> bool:
    """Ask the CLI to shut down cleanly; False when the request could not be sent. On Windows
    Popen.terminate() is TerminateProcess, a kill, and node there turns only Ctrl+C and Ctrl+Break into
    signals: CTRL_BREAK_EVENT reaches the CLI as SIGBREAK, which STOP_REQUEST maps to the SIGINT the CLI
    handles. Elsewhere SIGTERM is the CLI's own shutdown signal."""
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
    except OSError:
        return False
    return True


class RootLost(Exception):
    """The folder stopped being the vault while the CLI ran (the message says why)."""


def _wait_for_exit(proc: subprocess.Popen[bytes], resolver: notes_resolve.Resolver | None, check_interval: float,
                   root_check: Callable[[], str | None], *, clock: Callable[[], float] = time.monotonic) -> int | None:
    """The CLI's exit code, or None when this stopped it to settle conflicts (the pass ran or was skipped).
    Raises RootLost when the folder fails its check; the caller stops the CLI."""
    next_conflict_check = clock() + check_interval
    while True:
        try:
            return proc.wait(timeout=ROOT_CHECK_SECONDS)
        except subprocess.TimeoutExpired:
            problem = root_check()
            if problem:
                raise RootLost(problem) from None
            if resolver is None or clock() < next_conflict_check:
                continue
            next_conflict_check = clock() + check_interval
            pending = resolver.due()
            if not pending:
                continue
            _stop(proc)
            # the pass writes into the folder: never into a stand-in for the vault
            if root_check() is None:
                resolver.settle(pending)
            return None


@contextlib.contextmanager
def _stop_on_signals():
    """Turn a stop signal to this process into KeyboardInterrupt, so supervise() stops the CLI before it
    exits. SIGTERM on POSIX, and SIGBREAK (Ctrl+Break, which Python does not handle by default) on Windows.
    Only the main thread can install handlers; elsewhere this does nothing."""
    names = ("SIGTERM", "SIGBREAK")
    previous = {}

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    try:
        for name in names:
            number = getattr(signal, name, None)
            if number is not None:
                previous[number] = signal.signal(number, interrupt)
    except ValueError:   # not the main thread
        previous = {}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


_JOB = None   # Windows: the job object that ends the CLI with this process; kept open for the pass


def _tie_to_this_process(proc: subprocess.Popen[bytes]) -> None:
    """A hard stop of this process (taskkill /F, a crash) cannot be caught, and would leave the CLI running
    on its database with nobody supervising it, and the next pass would start a second one. On Windows the CLI
    is put in a job object that kills its members when the last handle to it closes, which happens when this
    process ends. Best effort: a failure is printed and the signal handlers remain."""
    if os.name != "nt":
        return
    global _JOB
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        if _JOB is None:
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            info = Extended()
            info.BasicLimitInformation.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):   # ExtendedLimitInformation
                raise ctypes.WinError(ctypes.get_last_error())
            _JOB = job
        if not kernel32.AssignProcessToJobObject(_JOB, int(proc._handle)):   # noqa: SLF001 - Popen's own handle
            raise ctypes.WinError(ctypes.get_last_error())
    except (OSError, AttributeError, ValueError) as e:
        print(f"ordo notes-sync: could not tie the CLI to this process ({e}); a hard stop of this process would leave it running",
              file=sys.stderr)


def run_once(out: Path, *, pin: Pin | None = None, run: Runner = subprocess.run,
             call_factory: Callable[[Settings], Request] = _http, supervise_fn=supervise, spawn: Spawn = _spawn,
             node: str | None = None, check_interval: float = notes_resolve.CHECK_INTERVAL_SECONDS) -> int:
    """One pass: adopt the folder if this is the first, then run the CLI until it stops for good.
    0 = nothing to do or stopped on purpose; 1 = something stops the sync (the reason is printed)."""
    env_file, secrets_file = out / ".env", out / "secrets.env"
    if not env_file.exists() or not secrets_file.exists():
        print(f"no rendered stack in {out}: run `ordo render` first", file=sys.stderr)
        return 1
    try:
        settings = settings_from_env(parity.load_env(env_file), parity.load_env(secrets_file))
        pin = pin or Pin.load()
    except (ValueError, KeyError, OSError) as e:
        print(f"ordo notes-sync: {e}", file=sys.stderr)
        return 1
    if settings is None:
        return 0
    node = node or shutil.which("node")
    if not node:
        print("ordo notes-sync: node is not installed (the CLI needs Node.js " + pin.node.lstrip(">=") + " or later)",
              file=sys.stderr)
        return 1
    version = run([node, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False).stdout
    if not node_version_ok(version, pin.node):
        print(f"ordo notes-sync: node {version.strip()} is older than the CLI needs ({pin.node})", file=sys.stderr)
        return 1

    state_dir = out / COMMAND
    try:
        state = State.load(state_dir / "state.json")
    except ValueError as e:
        print(f"ordo notes-sync: {e}", file=sys.stderr)
        return 1
    problem = check_root(settings.notes_dir, state.root_id)
    if problem:
        print(f"ordo notes-sync: {problem}", file=sys.stderr)
        return 1
    try:
        configure_couchdb(settings, call_factory(settings))
        bundle = ensure_bundle(state_dir, pin.image, run=run)
        write_settings(state_dir, bundle, node, pin, settings, run=run)
        if state.root_id is None:
            adopt(state_dir, bundle, node, settings, state, spawn=spawn)
    except (RuntimeError, OSError, urllib.error.URLError) as e:
        print(f"ordo notes-sync: {e}", file=sys.stderr)
        return 1
    argv = daemon_argv(node, bundle, state_dir, settings.notes_dir)
    expected = State.load(state_dir / "state.json").root_id
    resolver = notes_resolve.Resolver(
        notes_resolve.couchdb_get(settings.couchdb_url, settings.user, settings.password), settings.database,
        notes_resolve.cli_runner(), lambda *command: cli_argv(node, bundle, state_dir, settings.notes_dir, *command),
        log=lambda line: print(line, file=sys.stderr, flush=True))
    return supervise_fn(argv, state_dir / "daemon.log", lambda: check_root(settings.notes_dir, expected), resolver=resolver,
                        check_interval=check_interval)


def adopt(state_dir: Path, bundle: Path, node: str, settings: Settings, state: State, *,
          spawn: Spawn = _spawn) -> None:
    """First start for this folder: build the CLI's database from the remote (`fetch`), which writes
    what the database has into the folder and keeps what the folder has that differs, then write the
    marker. Never `rebuild`: that replaces the database from the folder.

    Safe to run again after an interruption. The marker is written only after `fetch` succeeded, so a
    database without a recorded root id means one of two things: a finished adoption whose state write
    was lost (the marker is in the folder: the id is taken from it, nothing is fetched), or a `fetch`
    that did not finish (a reboot in a multi-hour first fetch). `fetch --force` replaces the CLI's
    local database with the remote's, so running it again is the resume, and it deletes nothing.

    The fetch runs like the daemon does: spawned by `spawn` (its output goes to daemon.log, where its
    progress can be read), stopped when this pass is stopped, and tied to this process, so a hard stop of
    the pass cannot leave a fetch running on the database for the next pass to collide with."""
    marker = settings.notes_dir / MARKER
    if is_adopted(state_dir):
        if marker.is_file():
            state.root_id = marker.read_text(encoding="utf-8").strip()
            state.save(state_dir / "state.json")
            return
        print("ordo notes-sync: the first fetch did not finish; fetching again", file=sys.stderr, flush=True)
    log = state_dir / "daemon.log"
    seen = log.stat().st_size if log.exists() else 0
    proc = spawn(with_stop_request(cli_argv(node, bundle, state_dir, settings.notes_dir, "fetch", "--force")), log)
    try:
        with _stop_on_signals():
            code = proc.wait()
    except KeyboardInterrupt:
        _stop(proc)
        raise RuntimeError("the first fetch was interrupted; the next pass fetches again") from None
    if code != 0:
        raise RuntimeError(f"the first fetch failed (exit {code}): {_log_tail(log, seen)}")
    root_id = secrets.token_hex(16)
    marker.write_text(root_id + "\n", encoding="utf-8")
    state.root_id = root_id
    state.save(state_dir / "state.json")


def _log_tail(log: Path, since: int, limit: int = 400) -> str:
    """The end of what a command wrote to `log` after byte `since`."""
    try:
        return log.read_bytes()[since:].decode("utf-8", "replace").strip()[-limit:]
    except OSError:
        return "(no log)"


def install_schedule(*, out: Path, project: str) -> int:
    # No time limit: the pass that holds the lock is the supervisor and runs for as long as the sync does.
    return deploy.install_task(task_name=TASK_NAME, minutes=TICK_MINUTES, command=COMMAND, out=out, project=project,
                               time_limit_hours=0)
