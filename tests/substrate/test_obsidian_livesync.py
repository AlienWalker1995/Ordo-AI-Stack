"""Obsidian cross-device sync plugin (obsidian-livesync): render wiring, secret generation and the
host folder sync (ordo/host/notes_sync.py).

Guards the pieces that make the CouchDB LiveSync feature work end-to-end: CouchDB is digest-pinned
published on no host port (every LiveSync device, the host's folder sync included, reaches it through the
edge's /couchdb route), the folder sync runs the official LiveSync CLI pinned by digest on the host, and the two
secrets are wizard-generated (not left blank)."""
import json
import re
import signal
import subprocess
import types
from pathlib import Path

import pytest
import yaml

from ordo.host import notes_resolve, notes_sync, owner_only, wizard
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render
from ordo.render.hardware import HardwareProfile
from ordo.render.plugins import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
HW = HardwareProfile.from_spec({"gpus": [{"name": "RTX 5090", "vram_gb": 32}], "ram_gb": 128})


def _render():
    return render(Source.from_dict({"hardware": {"gpus": [{"name": "RTX 5090", "vram_gb": 32}],
                                                 "ram_gb": 128},
                                    "model": "auto", "plugins": "auto"}), CATALOG, REGISTRY)


def test_notes_services_render_with_expected_wiring():
    c = _render().compose_dict()
    svcs = c["services"]
    assert "couchdb" in svcs
    assert "livesync-bridge" not in svcs, "the folder is synced by the host CLI, not by a container"

    couch = svcs["couchdb"]
    assert "@sha256:" in couch["image"], "couchdb must be digest-pinned"
    assert couch["profiles"] == ["notes"]
    assert "ports" not in couch, "Caddy is the only service that publishes a host port; the host sync goes through the edge"
    # the couchdb image has no file variant (docker-entrypoint.sh reads COUCHDB_PASSWORD only)
    assert couch["environment"]["COUCHDB_PASSWORD"] == "${COUCHDB_PASSWORD}"


def test_notes_secrets_are_required_and_wizard_generated():
    rc = _render()
    for key in ("COUCHDB_PASSWORD", "LIVESYNC_E2EE_PASSPHRASE"):
        assert key in rc.required_secrets, f"{key} must be a required secret"

    # the wizard mints both (never left blank) — and the E2EE passphrase must be JSON-safe for the
    # CLI's settings file (base64url has no quotes/backslashes).
    values, generated, _given, blank = wizard.resolve_secrets(rc.required_secrets, {})
    assert "COUCHDB_PASSWORD" in generated and "LIVESYNC_E2EE_PASSPHRASE" in generated
    assert "COUCHDB_PASSWORD" not in blank and "LIVESYNC_E2EE_PASSPHRASE" not in blank
    for key in ("COUCHDB_PASSWORD", "LIVESYNC_E2EE_PASSPHRASE"):
        assert values[key] and '"' not in values[key] and "\\" not in values[key]


def test_notes_capability_maps_to_the_plugin():
    assert "notes" in wizard.CAPABILITIES
    assert wizard.CAPABILITIES["notes"]["plugins"] == ["obsidian-livesync"]
    # disabling notes drops exactly the plugin, nothing else
    all_ids = [p.id for p in REGISTRY.plugins]
    kept = [c for c in wizard.CAPABILITIES if c != "notes"]
    result = wizard.plugins_from_capabilities(kept, all_ids)
    assert "obsidian-livesync" not in result


def test_couchdb_is_the_database_server_not_a_variant_image():
    """`couchdb:<version>-nouveau` is CouchDB's separate full-text search server: pinning it (an image
    bump, #418) ran no database at all and the vault's sync answered 502. Only a plain release tag
    is the server."""
    import re

    image = _render().compose_dict()["services"]["couchdb"]["image"]
    assert re.fullmatch(r"couchdb:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", image), image


def test_nothing_of_the_old_bridge_is_left():
    context = ROOT / "services" / "obsidian-livesync"
    for name in ("Dockerfile", "entrypoint.sh", "delete-guard.ts", "delete-guard.test.ts", "patch-storage-peer.ts",
                 "patch-watch-resilience.ts", "e2e-bulk.sh", "secret-env.sh"):
        assert not (context / name).exists(), f"{name} belonged to the bridge and must not come back"
    text = (context / "plugin.yaml").read_text(encoding="utf-8")
    assert "LSB_" not in text and "livesync-bridge" not in text.split("services:", 1)[1]


def test_the_cli_pin_is_a_digest_and_the_proof_uses_the_same_pin():
    pin = notes_sync.Pin.load()
    assert re.fullmatch(r"ghcr\.io/vrtmrz/livesync-cli:\d+\.\d+\.\d+-cli@sha256:[0-9a-f]{64}", pin.image), pin.image
    assert pin.tweaks["pathNormalizationVersion"] == 0 and pin.tweaks["usePathObfuscation"] is False
    assert pin.tweaks["encrypt"] is True and pin.tweaks["trashInsteadDelete"] is False
    proof = (ROOT / "services" / "obsidian-livesync" / "proof.sh").read_text(encoding="utf-8")
    assert "cli.json" in proof, "the proof must read the pin file, not carry its own copy of the image"


def test_the_manifest_opens_no_host_port_for_couchdb():
    manifest = yaml.safe_load((ROOT / "services" / "obsidian-livesync" / "plugin.yaml").read_text(encoding="utf-8"))
    couch = next(x for x in manifest["services"] if x["name"] == "couchdb")
    assert not {"ports", "host_port", "local_port"} & set(couch)
    assert "COUCHDB_HOST_PORT" not in manifest["env"]


def test_the_edge_route_the_host_sync_uses_is_the_one_the_obsidian_devices_use():
    caddyfile = (ROOT / "auth" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "handle_path /couchdb/*" in caddyfile and "reverse_proxy couchdb:5984" in caddyfile
    assert notes_sync.edge_couchdb_url("host.example.test") == "https://host.example.test/couchdb"


# ---------------------------------------------------------------- ordo/host/notes_sync.py

ENV = {"NOTES_ENABLED": "1", "EDGE_ENABLED": "1", "DATA_PATH": "D:/data", "COUCHDB_USER": "u", "LIVESYNC_DATABASE": "db",
       "CADDY_TAILNET_HOSTNAME": "host.example.test"}
COUCHDB_URL = "https://host.example.test/couchdb"
SECRETS = {"COUCHDB_PASSWORD": "pw", "LIVESYNC_E2EE_PASSPHRASE": "phrase"}


def test_settings_need_every_value_and_name_the_missing_one():
    assert notes_sync.settings_from_env({"NOTES_ENABLED": "0"}, SECRETS) is None
    settings = notes_sync.settings_from_env(ENV, SECRETS)
    assert settings.notes_dir == Path("D:/data/memory-vault/notes")
    assert settings.couchdb_url == COUCHDB_URL
    assert "pw" not in repr(settings) and "phrase" not in repr(settings), "secrets must stay out of logs"
    with pytest.raises(ValueError, match="LIVESYNC_E2EE_PASSPHRASE"):
        notes_sync.settings_from_env(ENV, {"COUCHDB_PASSWORD": "pw"})
    with pytest.raises(ValueError, match="CADDY_TAILNET_HOSTNAME"):
        notes_sync.settings_from_env({**ENV, "CADDY_TAILNET_HOSTNAME": ""}, SECRETS)


def test_without_the_edge_the_sync_says_so_and_never_falls_back_to_a_host_port():
    with pytest.raises(ValueError, match="edge is off"):
        notes_sync.settings_from_env({k: v for k, v in ENV.items() if k != "EDGE_ENABLED"}, SECRETS)


def test_the_folder_is_the_vault_only_with_its_marker(tmp_path):
    missing = tmp_path / "notes"
    assert "does not exist" in notes_sync.check_root(missing, None)
    missing.mkdir()
    assert notes_sync.check_root(missing, None) is None, "before the first adoption any existing folder may be adopted"
    assert "is missing" in notes_sync.check_root(missing, "abc"), "an empty stand-in folder must not be synced"
    (missing / notes_sync.MARKER).write_text("other\n", encoding="utf-8")
    assert "another id" in notes_sync.check_root(missing, "abc")
    (missing / notes_sync.MARKER).write_text("abc\n", encoding="utf-8")
    assert notes_sync.check_root(missing, "abc") is None


def test_state_survives_a_round_trip_and_a_damaged_file_is_not_replaced(tmp_path):
    path = tmp_path / "state.json"
    assert notes_sync.State.load(path).root_id is None
    notes_sync.State(root_id="abc").save(path)
    assert notes_sync.State.load(path).root_id == "abc"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="adopt the folder again"):
        notes_sync.State.load(path)


def test_the_databases_are_created_and_every_failure_is_named_and_no_admin_api_is_used():
    calls = []

    def ok(method, path, body):
        calls.append((method, path))
        return 201

    settings = notes_sync.settings_from_env(ENV, SECRETS)
    notes_sync.configure_couchdb(settings, ok)
    paths = [p for _, p in calls]
    assert paths == ["/_users", "/_replicator", "/_global_changes", "/db"]
    assert not any(p.startswith(("/_node", "/_config")) for p in paths), "the edge refuses the admin API"
    with pytest.raises(RuntimeError, match="_replicator"):
        notes_sync.configure_couchdb(settings, lambda m, p, b: 500 if p == "/_replicator" else 201)
    notes_sync.configure_couchdb(settings, lambda m, p, b: 412)   # databases that already exist are fine


def test_cli_settings_carry_the_databases_tweaks_and_this_stacks_secrets():
    pin = notes_sync.Pin.load()
    settings = notes_sync.settings_from_env(ENV, SECRETS)
    rendered = notes_sync.render_cli_settings({"couchDB_URI": "", "unrelated": 1}, pin, settings)
    assert rendered["unrelated"] == 1, "the CLI's own defaults are kept"
    assert rendered["pathNormalizationVersion"] == 0 and rendered["syncMaxSizeInMB"] == 0
    assert rendered["couchDB_URI"] == COUCHDB_URL and rendered["passphrase"] == "phrase"


def test_the_proof_runs_the_edit_against_move_scenario_on_both_sides_and_for_files_and_folders():
    proof = (ROOT / "services" / "obsidian-livesync" / "proof.sh").read_text(encoding="utf-8")
    assert re.search(r"^ALL=.* edit_vs_move ", proof, re.M), "the proof's default run must include it"
    for variant in ('"folder a b"', '"folder b a"', '"file a b"', '"file b a"', '"both a b"'):
        assert variant in proof, f"edit_vs_move must cover {variant}"
    assert "notes_resolve" in proof, "the proof settles the conflict with the shipped module"


def test_a_second_pass_keeps_the_database_the_cli_chose_for_itself():
    """After `fetch` the CLI records which local database it uses (a suffix in its settings file). A pass
    that renders the file without it opens another, empty database and the remote refuses that device."""
    pin = notes_sync.Pin.load()
    settings = notes_sync.settings_from_env(ENV, SECRETS)
    first = notes_sync.render_cli_settings({"additionalSuffixOfDatabaseName": ""}, pin, settings)
    assert first["additionalSuffixOfDatabaseName"] == ""
    after_fetch = {**first, "additionalSuffixOfDatabaseName": "headless-app"}
    second = notes_sync.render_cli_settings({"additionalSuffixOfDatabaseName": ""}, pin, settings, after_fetch)
    assert second["additionalSuffixOfDatabaseName"] == "headless-app"
    assert second["couchDB_URI"] == COUCHDB_URL, "everything else is still rendered fresh"


@pytest.mark.parametrize("version, wanted, ok", [("v24.14.1", ">=22.22", True), ("v22.22.0", ">=22.22", True),
                                                 ("v22.21.9", ">=22.22", False), ("v20.11.0", ">=22.22", False)])
def test_node_version_gate(version, wanted, ok):
    assert notes_sync.node_version_ok(version, wanted) is ok


def test_the_bundle_comes_out_of_the_pinned_image_once(tmp_path):
    image = "ghcr.io/x/y:1-cli@sha256:" + "a" * 64
    seen = []

    def run(argv, **kw):
        seen.append(argv[:2])
        if argv[:2] == ["docker", "cp"]:
            staging = Path(argv[3])
            (staging / "dist").mkdir(parents=True)
            (staging / "dist" / "index.cjs").write_text("x", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    first = notes_sync.ensure_bundle(tmp_path, image, run=run)
    assert (first / "dist" / "index.cjs").is_file() and first.name == "a" * 16
    assert ["docker", "rm"] in seen, "the extraction container is always removed"
    seen.clear()
    assert notes_sync.ensure_bundle(tmp_path, image, run=run) == first and seen == [], "a second pass copies nothing"


def test_supervision_refuses_a_stand_in_folder_and_gives_up_on_a_cli_that_keeps_failing():
    class Dead:
        def wait(self, timeout=None):   # Popen.wait's real signature; the supervisor polls with a timeout
            return 1

    starts = []
    clock = iter(range(0, 10_000, 1))
    code = notes_sync.supervise(["cli"], Path("log"), lambda: None, spawn=lambda argv, log: starts.append(argv) or Dead(),
                                sleep=lambda s: None, clock=lambda: float(next(clock)))
    assert code == 1 and len(starts) == notes_sync.FAST_EXITS_BEFORE_GIVING_UP

    starts.clear()
    code = notes_sync.supervise(["cli"], Path("log"), lambda: "the folder is not the vault",
                                spawn=lambda argv, log: starts.append(argv) or Dead(), sleep=lambda s: None)
    assert code == 1 and starts == [], "the CLI is never started on a folder that fails the check"


class _LiveCli:
    """A CLI that runs until it is stopped; records how it was stopped."""

    def __init__(self):
        self.stopped_gracefully = False
        self.killed = False

    def wait(self, timeout=None):
        if self.stopped_gracefully:
            return 0
        if timeout is None:
            raise AssertionError("the supervisor waits with a timeout")
        raise subprocess.TimeoutExpired("cli", timeout)

    def terminate(self):
        self.stopped_gracefully = True

    def send_signal(self, sig):  # the graceful request: Windows CTRL_BREAK_EVENT
        self.stopped_gracefully = True

    def kill(self):
        self.killed = True


def test_a_platform_that_exposes_sigbreak_stops_the_pass_on_it_too(monkeypatch):
    """Where CPython exposes SIGBREAK (always on Windows), a Ctrl+Break to the pass must stop the CLI
    and exit 0 like a SIGTERM. Proven against the real signal machinery through a stand-in constant
    (29, Linux's otherwise-unused SIGIO slot; the code under test installs it and restores it, so no
    other test sees it), because this build of the interpreter lacks the name itself."""
    sig_break = getattr(signal, "SIGBREAK", 29)   # the real one on Windows

    class _Signaled(_LiveCli):
        def __init__(self):
            super().__init__()
            self.waits = 0
            self.break_handler = None

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits == 2:   # the hard stop arrives mid-wait
                self.break_handler = signal.getsignal(sig_break)
                signal.raise_signal(sig_break)
            return super().wait(timeout)

    shim = types.SimpleNamespace(**vars(signal))
    shim.SIGBREAK = sig_break
    monkeypatch.setattr(notes_sync, "signal", shim)
    cli = _Signaled()

    code = notes_sync.supervise(["cli"], Path("log"), lambda: None, spawn=lambda argv, log: cli,
                                check_interval=1, sleep=lambda s: None)
    assert code == 0, "a stop of the pass is a stop on purpose, not a failure"
    assert cli.stopped_gracefully and not cli.killed, "the CLI is asked to close its own database before we go"
    assert callable(cli.break_handler), "SIGBREAK was registered for the same stop path"
    assert signal.getsignal(sig_break) == signal.SIG_DFL, \
        "the previous handler is restored when the pass ends"


def test_stop_gives_windows_a_console_break_not_a_hard_kill(monkeypatch):
    """On Windows Popen.terminate() is TerminateProcess - a hard kill with no cleanup, so the grace
    period below it would never let the CLI close its own database mid-write. The supervisor sends a
    console break there (the runtime's signal path; the proof stops its daemons the same way) and
    keeps SIGTERM elsewhere. The signal constant is injected: CPython defines CTRL_BREAK_EVENT only
    on Windows, so the suite can name the event without importing a Windows-only attribute."""
    class FakeSignal:
        CTRL_BREAK_EVENT = 0xF00D

    class Proc:
        def __init__(self):
            self.events = []

        def send_signal(self, sig):
            self.events.append(("send_signal", sig))

        def terminate(self):
            self.events.append(("terminate",))

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(notes_sync, "signal", FakeSignal)
    monkeypatch.setattr(notes_sync.os, "name", "nt")
    proc = Proc()
    notes_sync._stop(proc)
    assert proc.events == [("send_signal", 0xF00D)], "Windows must not be a hard kill"

    monkeypatch.setattr(notes_sync.os, "name", "posix")
    proc = Proc()
    notes_sync._stop(proc)
    assert proc.events == [("terminate",)], "POSIX keeps SIGTERM"


class _Fetch:
    """A `fetch` child process: finishes at once with `code`, having written `output` to the log."""

    def __init__(self, code, interrupt=False):
        self.code, self.interrupt, self.stopped = code, interrupt, False

    def wait(self, timeout=None):
        if self.interrupt and not self.stopped:
            raise KeyboardInterrupt
        return self.code

    def send_signal(self, sig):
        self.stopped = True

    def terminate(self):
        self.stopped = True

    def kill(self):
        self.stopped = True


def _fetching(commands, code=0, output="", interrupt=False):
    """A spawn function for adopt(): records the command, writes `output` to the log like the CLI would."""
    made = []

    def spawn(argv, log):
        commands.append(argv)
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as stream:
            stream.write(output.encode())
        made.append(_Fetch(code, interrupt))
        return made[-1]

    spawn.made = made
    return spawn


def test_a_first_pass_adopts_the_folder_with_fetch_never_rebuild(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    state_dir = tmp_path / "out" / "notes-sync"
    commands = []
    settings = notes_sync.settings_from_env({**ENV, "MEMORY_VAULT_PATH": str(tmp_path)}, SECRETS)
    state = notes_sync.State()
    notes_sync.adopt(state_dir, tmp_path / "cli", "node", settings, state, spawn=_fetching(commands))
    assert commands[0][-2:] == ["fetch", "--force"]
    assert commands[0][1:3] == ["--require", str(notes_sync.STOP_REQUEST)], "stopped gracefully like the daemon"
    assert not any("rebuild" in c for c in commands), "rebuild replaces the database from the folder"
    marker = (notes / notes_sync.MARKER).read_text(encoding="utf-8").strip()
    assert marker and marker == notes_sync.State.load(state_dir / "state.json").root_id
    assert notes_sync.check_root(notes, marker) is None


def _adoption(tmp_path, *, database, marker):
    """A folder to adopt, with or without the CLI's database and the marker an earlier pass left."""
    notes = tmp_path / "notes"
    notes.mkdir()
    state_dir = tmp_path / "out" / "notes-sync"
    if database:
        (state_dir / "db" / ".livesync").mkdir(parents=True)
    if marker:
        (notes / notes_sync.MARKER).write_text("earlier-id\n", encoding="utf-8")
    commands = []
    settings = notes_sync.settings_from_env({**ENV, "MEMORY_VAULT_PATH": str(tmp_path)}, SECRETS)
    return notes, state_dir, commands, _fetching(commands), settings


def test_a_first_fetch_that_was_interrupted_is_fetched_again_not_left_stuck(tmp_path, capsys):
    """A reboot in the multi-hour first fetch leaves the CLI's database and no root id. The next pass
    fetches again (which replaces that database from the remote) and finishes the adoption."""
    notes, state_dir, commands, spawn, settings = _adoption(tmp_path, database=True, marker=False)
    state = notes_sync.State()
    notes_sync.adopt(state_dir, tmp_path / "cli", "node", settings, state, spawn=spawn)
    assert [c[-2:] for c in commands] == [["fetch", "--force"]]
    assert "did not finish" in capsys.readouterr().err
    marker = (notes / notes_sync.MARKER).read_text(encoding="utf-8").strip()
    assert state.root_id == marker == notes_sync.State.load(state_dir / "state.json").root_id


def test_an_adoption_that_finished_but_lost_its_state_takes_the_id_from_the_marker(tmp_path):
    notes, state_dir, commands, spawn, settings = _adoption(tmp_path, database=True, marker=True)
    state = notes_sync.State()
    notes_sync.adopt(state_dir, tmp_path / "cli", "node", settings, state, spawn=spawn)
    assert commands == [], "the marker is written only after fetch succeeded: nothing to fetch again"
    assert state.root_id == "earlier-id" == notes_sync.State.load(state_dir / "state.json").root_id


def test_a_failed_fetch_records_nothing_so_the_next_pass_tries_again(tmp_path):
    notes, state_dir, commands, _spawn, settings = _adoption(tmp_path, database=False, marker=False)
    failing = _fetching(commands, code=1, output="no route to host")
    with pytest.raises(RuntimeError, match="first fetch failed.*no route to host"):
        notes_sync.adopt(state_dir, tmp_path / "cli", "node", settings, notes_sync.State(), spawn=failing)
    assert not (notes / notes_sync.MARKER).exists() and not (state_dir / "state.json").exists()
    assert "no route to host" in (state_dir / "daemon.log").read_text(encoding="utf-8"), "its output is in the log"


def test_a_pass_stopped_during_the_first_fetch_stops_the_fetch_and_records_nothing(tmp_path):
    notes, state_dir, commands, _spawn, settings = _adoption(tmp_path, database=False, marker=False)
    spawn = _fetching(commands, interrupt=True)
    with pytest.raises(RuntimeError, match="interrupted"):
        notes_sync.adopt(state_dir, tmp_path / "cli", "node", settings, notes_sync.State(), spawn=spawn)
    assert spawn.made[0].stopped, "the fetch is asked to stop, not left running on the database"
    assert not (notes / notes_sync.MARKER).exists() and not (state_dir / "state.json").exists()


def _write_settings(tmp_path):
    state_dir, bundle = tmp_path / "out" / "notes-sync", tmp_path / "cli"
    settings = notes_sync.Settings(notes_dir=tmp_path / "notes", couchdb_url="https://host.example.test/couchdb",
                                   user="u", password="pw-value", passphrase="phrase-value", database="db")

    def run(argv, **kw):
        if "init-settings" in argv:
            Path(argv[-1]).write_text("{}", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    notes_sync.write_settings(state_dir, bundle, "node", notes_sync.Pin.load(), settings, run=run)
    return state_dir / "settings.json"


def test_the_settings_file_is_restricted_before_the_secrets_are_written(tmp_path, monkeypatch):
    seen = []
    real = owner_only._restrict

    def record(path):
        seen.append(path.read_bytes())
        return real(path)

    monkeypatch.setattr(owner_only, "_restrict", record)
    target = _write_settings(tmp_path)
    assert seen == [b""], "no secret yet when the file is limited to its owner"
    assert json.loads(target.read_text(encoding="utf-8"))["couchDB_PASSWORD"] == "pw-value"
    assert [p.name for p in target.parent.iterdir() if p.is_file()] == ["settings.json"], "no temp file left"


def test_the_settings_file_is_reachable_by_its_owner_only(tmp_path):
    """Through the helper every other secret file uses (ordo/host/owner_only.py): on Windows that also
    drops an entry set on the file itself, which removing the inherited entries alone leaves."""
    assert owner_only.others_with_access(_write_settings(tmp_path)) == []


def test_a_settings_file_that_cannot_be_restricted_is_a_warning_not_a_failed_sync(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(owner_only, "_restrict", lambda path: "Operation not permitted")
    target = _write_settings(tmp_path)
    assert json.loads(target.read_text(encoding="utf-8"))["passphrase"] == "phrase-value"
    warning = capsys.readouterr().err
    assert "WARNING: could not restrict" in warning and "pw-value" not in warning and "phrase-value" not in warning


def test_the_daemon_runs_with_the_stop_request_loaded_and_other_commands_do_not(tmp_path):
    daemon = notes_sync.daemon_argv("node", tmp_path / "cli", tmp_path / "state", tmp_path / "notes")
    assert daemon[:3] == ["node", "--require", str(notes_sync.STOP_REQUEST)] and daemon[-1] == "daemon"
    assert notes_sync.STOP_REQUEST.is_file()
    assert "SIGBREAK" in notes_sync.STOP_REQUEST.read_text(encoding="utf-8")
    one_shot = notes_sync.cli_argv("node", tmp_path / "cli", tmp_path / "state", tmp_path / "notes", "sync")
    assert "--require" not in one_shot


class _Proc:
    """A CLI process that exits when asked (`exits_when_asked`) or only when killed."""

    def __init__(self, exits_when_asked):
        self.exits_when_asked, self.asked, self.killed, self.alive = exits_when_asked, False, False, True

    def send_signal(self, sig):
        self.asked = True
        if self.exits_when_asked:
            self.alive = False

    def terminate(self):  # Popen.terminate() takes no argument (the graceful request on POSIX)
        self.send_signal("SIGTERM")

    def wait(self, timeout=None):
        if self.alive and timeout is not None:
            raise subprocess.TimeoutExpired("cli", timeout)
        self.alive = False
        return 0

    def kill(self):
        self.killed = True


def test_stopping_the_cli_asks_it_to_shut_down_and_kills_it_only_after_the_grace_period(capsys):
    polite = _Proc(exits_when_asked=True)
    notes_sync._stop(polite)
    assert polite.asked and not polite.killed, "a CLI that closes its database when asked is never killed"

    stuck = _Proc(exits_when_asked=False)
    notes_sync._stop(stuck)
    assert stuck.asked and stuck.killed, "a CLI that ignores the request is killed after the grace period"
    assert "killing it" in capsys.readouterr().err


def test_a_stop_request_that_cannot_be_sent_falls_back_to_the_kill():
    proc = _Proc(exits_when_asked=True)

    def refuse(sig=None):
        raise OSError("no console shared with the CLI")

    proc.send_signal = proc.terminate = refuse
    notes_sync._stop(proc)
    assert proc.killed


class _Running:
    """A CLI that runs until stopped; wait(timeout) times out while it runs."""

    def __init__(self):
        self.stopped = self.killed = False
        self.waits = 0

    def wait(self, timeout=None):
        if self.stopped:
            return 0
        self.waits += 1
        raise subprocess.TimeoutExpired("cli", timeout)

    def send_signal(self, sig):
        self.stopped = True

    def terminate(self):   # Popen.terminate() takes no argument: the POSIX request
        self.stopped = True

    def kill(self):
        self.killed = self.stopped = True


def test_a_folder_that_stops_being_the_vault_while_the_cli_runs_stops_it_and_ends_the_pass(capsys):
    """An emptied or swapped folder reads to the CLI as every file deleted: it is stopped on the tick that
    sees the marker gone, with no resolver needed, and the pass ends with 1 (not started again)."""
    proc, ticks, starts = _Running(), iter([None, None, "the marker is missing"]), []

    def spawn(argv, log):
        starts.append(argv)
        return proc

    code = notes_sync.supervise(["cli"], Path("log"), lambda: next(ticks), spawn=spawn, sleep=lambda s: None)
    assert code == 1 and len(starts) == 1, "the CLI is not started again on the stand-in"
    assert proc.killed, "killed at once: a graceful stop would let it finish pushing the deletions it has queued"
    assert "no longer the vault" in capsys.readouterr().err


def test_the_folder_is_checked_far_more_often_than_conflicts_are():
    assert notes_sync.ROOT_CHECK_SECONDS <= 5 < notes_resolve.CHECK_INTERVAL_SECONDS


def test_a_stop_signal_to_the_supervisor_stops_the_cli_first():
    import signal

    proc = _Running()
    real_wait = proc.wait

    def wait_then_get_signalled(timeout=None):
        if not proc.stopped:
            signal.raise_signal(signal.SIGTERM)   # what `kill <pid>` does to the supervisor, once
        return real_wait(timeout)

    proc.wait = wait_then_get_signalled
    before = signal.getsignal(signal.SIGTERM)
    code = notes_sync.supervise(["cli"], Path("log"), lambda: None, spawn=lambda argv, log: proc, sleep=lambda s: None)
    assert code == 0 and proc.stopped, "the CLI is stopped before the supervisor exits"
    assert signal.getsignal(signal.SIGTERM) == before, "the handler is put back"


def test_couchdb_writes_its_livesync_settings_at_start():
    """require_valid_user must hold from the first start, not from the first notes-sync pass (which cannot
    set it: the edge refuses the admin API): the rendered entrypoint writes it, with the rest of what
    LiveSync's own "Fix" button applies and the CORS the Obsidian apps need."""
    import configparser

    couch = _render().compose_dict()["services"]["couchdb"]
    assert couch["entrypoint"][:2] == ["sh", "-c"] and couch["command"] == ["/opt/couchdb/bin/couchdb"]
    script = couch["entrypoint"][2]
    assert "exec tini -- /docker-entrypoint.sh" in script, "the image's own entrypoint still runs"
    ini_text = script.split("<<'INI'" + chr(10), 1)[1].split(chr(10) + "INI" + chr(10), 1)[0]
    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str
    ini.read_string(ini_text)
    written = {(section, key): value for section in ini.sections() for key, value in ini[section].items()}
    assert written == {
        ("chttpd", "max_http_request_size"): "4294967296", ("chttpd", "require_valid_user"): "true",
        ("chttpd", "require_valid_user_except_for_up"): "true", ("chttpd", "enable_cors"): "true",
        ("couchdb", "max_document_size"): "50000000", ("httpd", "enable_cors"): "true",
        ("httpd", "WWW-Authenticate"): 'Basic realm="couchdb"',
        ("cors", "origins"): "app://obsidian.md,capacitor://localhost,http://localhost",
        ("cors", "credentials"): "true", ("cors", "methods"): "GET, PUT, POST, HEAD, DELETE",
        ("cors", "headers"): "accept, authorization, content-type, origin, referer"}


def test_the_edge_refuses_couchdbs_admin_api_but_not_the_paths_livesync_uses():
    caddyfile = (ROOT / "auth" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    line = next(text for text in caddyfile.splitlines() if text.strip().startswith("@couchdb_admin path"))
    refused = line.split()[2:]
    for admin in ("_node", "_config", "_all_dbs", "_membership", "_replicate", "_utils"):
        assert f"/couchdb/{admin}" in refused or f"/couchdb/{admin}/*" in refused, admin
    for used in ("_session", "_changes", "_local", "_bulk_docs", "_all_docs", "_up", "obsidian-notes"):
        assert not any(pattern.rstrip("*").rstrip("/") == f"/couchdb/{used}" for pattern in refused), used


@pytest.mark.parametrize("version", ["v24.0.0-nightly2026010112345678", "v22.22.0-rc.1", "v26.0.0-pre"])
def test_a_pre_release_node_is_compared_not_a_traceback(version):
    assert notes_sync.node_version_ok(version, ">=22.22") is True
    assert notes_sync.node_version_ok("v22.21.0-rc.1", ">=22.22") is False


def test_an_unreadable_node_version_is_a_clean_refusal_not_a_traceback(tmp_path, capsys):
    out = tmp_path / "out"
    out.mkdir()
    env_lines = ["NOTES_ENABLED=1", "EDGE_ENABLED=1", "DATA_PATH=D:/data", "COUCHDB_USER=u", "LIVESYNC_DATABASE=db",
                 "CADDY_TAILNET_HOSTNAME=host.example.test"]
    newline = chr(10)
    (out / ".env").write_text(newline.join(env_lines) + newline, encoding="utf-8")
    (out / "secrets.env").write_text(newline.join(["COUCHDB_PASSWORD=pw", "LIVESYNC_E2EE_PASSPHRASE=phrase"]) + newline,
                                     encoding="utf-8")

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, "not a version"+chr(10), "")

    assert notes_sync.run_once(out, run=run, node="node") == 1
    assert "cannot compare node version" in capsys.readouterr().err


def test_a_damaged_settings_file_is_a_clean_refusal_and_is_not_replaced(tmp_path, capsys):
    """The CLI's settings file holds the name of its local database. A damaged one stops the pass with
    the reason, like a damaged state file, and stays on disk for the operator to repair."""
    out, data = tmp_path / "out", tmp_path / "data"
    (data / "memory-vault" / "notes").mkdir(parents=True)
    out.mkdir()
    newline = chr(10)
    env_lines = ["NOTES_ENABLED=1", "EDGE_ENABLED=1", f"DATA_PATH={data.as_posix()}", "COUCHDB_USER=u",
                 "LIVESYNC_DATABASE=db", "CADDY_TAILNET_HOSTNAME=host.example.test"]
    (out / ".env").write_text(newline.join(env_lines) + newline, encoding="utf-8")
    (out / "secrets.env").write_text(newline.join(["COUCHDB_PASSWORD=pw", "LIVESYNC_E2EE_PASSPHRASE=phrase"]) + newline,
                                     encoding="utf-8")
    state_dir = out / notes_sync.COMMAND
    bundle = notes_sync.bundle_dir(state_dir, notes_sync.Pin.load().image)
    (bundle / "dist").mkdir(parents=True)
    (bundle / "dist" / "index.cjs").write_text("", encoding="utf-8")
    damaged = state_dir / "settings.json"
    damaged.write_text("{not json", encoding="utf-8")

    def run(argv, **kw):
        if "init-settings" in argv:
            Path(argv[-1]).write_text("{}", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "v24.0.0" + newline, "")

    def supervise_must_not_run(*args, **kw):
        raise AssertionError("the CLI must not start on a settings file that could not be read")

    code = notes_sync.run_once(out, run=run, node="node", call_factory=lambda settings: lambda m, p, b: 201,
                               supervise_fn=supervise_must_not_run)
    assert code == 1
    err = capsys.readouterr().err
    assert "settings.json cannot be read" in err and "additionalSuffixOfDatabaseName" in err
    assert damaged.read_text(encoding="utf-8") == "{not json", "the damaged file is left for the operator"


def test_the_edge_refuses_a_couchdb_request_with_no_credentials_before_couchdb_sees_it():
    caddyfile = (ROOT / "auth" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    block = caddyfile.split("@couchdb_anonymous {", 1)[1].split("}", 1)[0]
    assert "not header Authorization *" in block
    assert "not method OPTIONS" in block and "not path /couchdb/_up" in block, "preflight and the health probe stay open"
    assert caddyfile.index("handle @couchdb_anonymous") < caddyfile.index("handle_path /couchdb/*"),         "the gate must come before the proxy"


def test_on_posix_the_stop_request_is_terminate_with_no_argument_and_on_windows_a_ctrl_break(monkeypatch):
    """Popen.terminate() takes no argument and Popen.send_signal() takes one; each platform's request
    must call the right one (the fakes here refuse the wrong call, as the real Popen does)."""
    import os
    import types

    calls = []

    class Strict:
        def terminate(self):
            calls.append("terminate")

        def send_signal(self, sig):
            calls.append(("send_signal", sig))

    monkeypatch.setattr(notes_sync, "os", types.SimpleNamespace(**{**vars(os), "name": "posix"}))
    assert notes_sync._ask_to_stop(Strict()) is True and calls == ["terminate"]
    calls.clear()
    monkeypatch.setattr(notes_sync, "os", types.SimpleNamespace(**{**vars(os), "name": "nt"}))
    monkeypatch.setattr(notes_sync.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    assert notes_sync._ask_to_stop(Strict()) is True and calls == [("send_signal", 1)]


def test_the_host_never_syncs_obsidians_hidden_files_and_per_device_files_stay_out_if_it_ever_did():
    """The CLI selects no path that starts with a dot while syncInternalFiles is off, so the host never
    pushes .obsidian (workspace.json, an empty app.json, ...) over a laptop's. The pin states that setting
    instead of relying on the default, and keeps the per-device files in its ignore list as a second line."""
    import re as regex

    pin = notes_sync.Pin.load()
    assert pin.tweaks["syncInternalFiles"] is False
    patterns = [regex.compile(p.strip()) for p in pin.tweaks["syncInternalFilesIgnorePatterns"].split(", ")]
    for per_device in (".obsidian/workspace.json", ".obsidian/workspace-mobile.json", ".obsidian/workspace.json.bak",
                       ".obsidian/cache/x", ".trash/old.md"):
        assert any(p.search("/" + per_device) or p.search(per_device) for p in patterns), per_device
    for shared in (".obsidian/app.json", ".obsidian/appearance.json", ".obsidian/core-plugins.json",
                   ".obsidian/community-plugins.json", ".obsidian/plugins/p/data.json"):
        assert not any(p.search("/" + shared) or p.search(shared) for p in patterns), f"{shared} is not per-device"
    rendered = notes_sync.render_cli_settings({"syncInternalFiles": True}, pin, notes_sync.settings_from_env(ENV, SECRETS))
    assert rendered["syncInternalFiles"] is False, "a CLI default can never turn hidden-file sync on"


def test_the_edge_refuses_replication_jobs_but_lets_the_system_database_be_created():
    caddyfile = (ROOT / "auth" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    block = caddyfile.split("@couchdb_replication {", 1)[1].split("handle @couchdb_replication", 1)[0]
    assert "/couchdb/_replicator /couchdb/_replicator/*" in block
    assert "method PUT" in block and block.index("not {") < block.index("method PUT"), "only a PUT of the database itself passes"
    admin_line = next(text for text in caddyfile.splitlines() if text.strip().startswith("@couchdb_admin path"))
    assert "/couchdb/_revs_limit" in admin_line and "/couchdb/*/_revs_limit" in admin_line
    assert "_replicator" in notes_sync.COUCHDB_DATABASES, "the pass creates it, which the exception allows"
