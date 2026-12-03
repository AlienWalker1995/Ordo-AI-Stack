"""Obsidian cross-device sync plugin (obsidian-livesync): render wiring + secret generation.

Guards the pieces that make the CouchDB LiveSync + file-bridge feature work end-to-end:
CouchDB is digest-pinned and host-portless (reached only through the edge), the bridge mirrors the
vault's notes/ folder and waits on CouchDB, live-watch polling is on (Docker Desktop binds emit no
inotify events), and the two secrets are wizard-generated (not left blank)."""
from pathlib import Path

from ordo.host import wizard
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
    assert "couchdb" in svcs and "livesync-bridge" in svcs

    couch = svcs["couchdb"]
    assert "@sha256:" in couch["image"], "couchdb must be digest-pinned"
    assert "ports" not in couch, "couchdb must publish NO host port (reached via the edge /couchdb)"
    assert couch["profiles"] == ["notes"]

    bridge = svcs["livesync-bridge"]
    assert bridge["image"] == "ordo/livesync-bridge:current"
    # live-watch on Docker Desktop bind mounts needs polling (no inotify events)
    assert bridge["environment"]["CHOKIDAR_USEPOLLING"] == "1"
    # exactly its two secrets, as files its entrypoint exports (the passphrase must never silently
    # default to empty: a missing file fails the entrypoint)
    assert bridge["environment"]["COUCHDB_PASSWORD_FILE"] == "/run/secrets/couchdb_password"
    assert bridge["environment"]["LIVESYNC_E2EE_PASSPHRASE_FILE"] == "/run/secrets/livesync_e2ee_passphrase"
    assert "COUCHDB_PASSWORD" not in bridge["environment"]
    assert "LIVESYNC_E2EE_PASSPHRASE" not in bridge["environment"]
    # the couchdb image has no file variant (docker-entrypoint.sh reads COUCHDB_PASSWORD only)
    assert couch["environment"]["COUCHDB_PASSWORD"] == "${COUCHDB_PASSWORD}"
    # mirrors the vault's notes/ subfolder — the ONE shared vault the MCP + RAG use
    assert any("/memory-vault}/notes:/app/data/notes" in v or "/notes:/app/data/notes" in v
               for v in bridge["volumes"]), "bridge must bind the vault notes/ folder"
    # start-order only (plugin services don't carry health conditions); the bridge's own CouchDB
    # wait-loop is the real readiness gate
    assert "couchdb" in bridge["depends_on"]


def test_notes_secrets_are_required_and_wizard_generated():
    rc = _render()
    for key in ("COUCHDB_PASSWORD", "LIVESYNC_E2EE_PASSPHRASE"):
        assert key in rc.required_secrets, f"{key} must be a required secret"

    # the wizard mints both (never left blank) — and the E2EE passphrase must be JSON-safe for the
    # bridge's generated config (base64url has no quotes/backslashes).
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


def test_bridge_runs_the_delete_guard():
    """A file that vanishes from the notes/ mirror must not reach CouchDB as a deletion until it is
    proven real: a host shutdown made every file vanish at once and the bridge marked 5,434 notes
    deleted on every device (2026-11-29). The guard is configured in the manifest, wired into the
    pinned storage peer at build time, and its own tests gate the image build."""
    env = _render().compose_dict()["services"]["livesync-bridge"]["environment"]
    assert int(env["LSB_DELETE_HOLD_MS"]) >= 10_000, "a deletion must wait long enough to outlive a dying mount"
    assert 1 <= int(env["LSB_DELETE_BURST_LIMIT"]) <= 1000, "a vault-sized burst must be handled as a bulk"
    assert int(env["LSB_DELETE_BULK_HOLD_MS"]) >= 120_000, "a bulk must wait long enough for a mount to come back"
    assert 1 <= int(env["LSB_DELETE_CONCURRENCY"]) <= 32, "forwarding needs at least one worker; an unbounded fan-out would turn a database blip into dozens of parallel deletes"

    context = ROOT / "services" / "obsidian-livesync"
    dockerfile = (context / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY delete-guard.ts delete-guard.test.ts /app/" in dockerfile
    assert "RUN deno run --allow-read --allow-write /usr/local/lib/patch-storage-peer.ts" in dockerfile
    assert "RUN deno test " in dockerfile and "delete-guard.test.ts" in dockerfile
    patch = (context / "patch-storage-peer.ts").read_text(encoding="utf-8")
    assert "dispatchDeletedConfirmed" in patch and "Deno.exit(1)" in patch, "the patch must fail the build on drift"


def test_e2e_bulk_refusal_count_matches_the_guard_log_message():
    """e2e-bulk.sh counts the refused returning uploads by grepping the bridge logs for the
    guard's refusal line. If that message is renamed in patch-storage-peer.ts while the script
    keeps the old wording, the count silently prints 0 (#503 review): the one diagnostic that
    shows the guard actually refused the returning uploads dies while every check still passes."""
    import re

    context = ROOT / "services" / "obsidian-livesync"
    script = (context / "e2e-bulk.sh").read_text(encoding="utf-8")
    hits = re.findall(r"grep -c '([^']+)'\) returning versions were refused", script)
    assert len(hits) == 1, "e2e-bulk.sh must keep counting the refused returning versions"

    # The line the patched put() logs when it refuses a held deletion's own version
    # ("${lp} <message>"). The grep pattern must match it, or it counts nothing.
    patch = (context / "patch-storage-peer.ts").read_text(encoding="utf-8")
    m = re.search(r"\$\{lp\} (not restored:[^`\\]+)", patch)
    assert m, "the patched put() must log why it refuses to restore a held deletion's version"
    log_line = "data/notes/moved-from/note.md " + m.group(1)
    assert hits[0] in log_line, f"e2e-bulk.sh greps {hits[0]!r} but the guard logs {m.group(1)!r}"
