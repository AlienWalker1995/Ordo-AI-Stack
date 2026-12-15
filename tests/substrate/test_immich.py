"""The `immich` plugin: an opt-in photo library that indexes the operator's photos read-only.

What is locked here, because none of it fails loudly at render time:

  * it never turns on by itself, and it refuses to render without a place to write,
  * the photo folders are mounted read-only and the upload location is always mounted (the image
    declares /data a volume, so a missing mount would silently write to an anonymous local volume),
  * the database stays on a volume of the stack, never on operator storage,
  * every image is pinned by tag and digest and the two Immich images are the same release,
  * no service reserves a GPU, and transcoding is software,
  * no secret is in a container's environment: the database password and the Google OAuth client
    are files, and the config file that carries the client secret is written inside the container,
  * the edge serves it without the SSO gate, and only because it has a sign-in of its own,
  * an address the operator serves it on (`site: IMMICH_PUBLIC_URL`) allows Google sign-in only,
    and never starts without the Google client.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from ordo.host import secret_store
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import IMMICH_TAILNET_LABEL, render
from ordo.render.plugins import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
SERVICE_DIR = ROOT / "services" / "immich"
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
PLUGIN = REGISTRY.get("immich")

P_5090 = {"gpus": [{"name": "RTX 5090", "vram_gb": 32}], "ram_gb": 128, "cpu_cores": 32}
IMMICH_SERVICES = ("immich-db", "immich-redis", "immich-machine-learning", "immich-server")
STORAGE = {"IMMICH_UPLOAD_LOCATION": "immich-upload",
           "IMMICH_LIBRARIES": "family=photos-family,scans=/srv/photos/scans"}
EDGE_SITE = {"CADDY_TAILNET_HOSTNAME": "host.example.ts.net", "CADDY_TAILNET_DOMAIN": "example.ts.net",
             "SSO_ALLOWED_EMAILS": "me@example.com", "CADDY_BIND": "0.0.0.0"}


def _render(plugins=("immich",), site=STORAGE):
    return render(Source.from_dict({"hardware": P_5090, "plugins": list(plugins), "site": site}), CATALOG, REGISTRY)


def _services(rc):
    return rc.compose_dict()["services"]


def _config_template() -> dict:
    return json.loads((SERVICE_DIR / "immich-config.json").read_text(encoding="utf-8"))


# ── opt-in, and the storage it requires ─────────────────────────────────────────

def test_immich_is_not_enabled_by_auto():
    rc = render(Source.from_dict({"hardware": P_5090, "plugins": "auto", "site": STORAGE}), CATALOG, REGISTRY)
    assert "immich" not in rc.plugins_enabled
    assert not any(name.startswith("immich") for name in _services(rc))
    assert "IMMICH_ENABLED" not in rc.env and "IMMICH_PUBLIC_URL" not in rc.env


def test_immich_renders_its_four_services_behind_the_profile():
    rc = _render()
    assert rc.plugins_enabled == ["immich"] and "immich" in rc.compose_profiles
    services = _services(rc)
    for name in IMMICH_SERVICES:
        assert services[name]["profiles"] == ["immich"], name
    assert sorted(name for name in services if name.startswith("immich")) == sorted(IMMICH_SERVICES)


def test_the_render_is_refused_without_an_upload_location():
    """No default: phone uploads must never land in a folder nobody chose."""
    with pytest.raises(ValueError, match="'immich' needs IMMICH_UPLOAD_LOCATION"):
        _render(site={"IMMICH_LIBRARIES": "family=/srv/photos"})
    assert PLUGIN.site_keys == ("IMMICH_UPLOAD_LOCATION",)


# ── storage ─────────────────────────────────────────────────────────────────────

def _server_mounts(site=STORAGE) -> list[str]:
    return _services(_render(site=site))["immich-server"]["volumes"]


def test_every_library_is_mounted_read_only():
    mounts = _server_mounts()
    libraries = [m for m in mounts if ":/libraries/" in m]
    assert libraries == ["photos-family:/libraries/family:ro,nocopy", "/srv/photos/scans:/libraries/scans:ro"]
    for mount in libraries:
        assert "ro" in mount.rsplit(":", 1)[1].split(","), mount
    declared = {m.key: m for m in next(s for s in PLUGIN.services if s.name == "immich-server").operator_mounts}
    assert declared["IMMICH_LIBRARIES"].read_only, "the read-only flag is the manifest's, not the operator's"


def test_the_upload_location_is_always_mounted_at_data():
    assert "immich-upload:/data:nocopy" in _server_mounts()
    assert "/srv/immich:/data" in _server_mounts({"IMMICH_UPLOAD_LOCATION": "/srv/immich"})


def test_generated_media_can_live_on_other_storage():
    mounts = _server_mounts({**STORAGE, "IMMICH_THUMBS_LOCATION": "immich-thumbs",
                             "IMMICH_ENCODED_VIDEO_LOCATION": "/srv/fast/encoded"})
    assert "immich-thumbs:/data/thumbs:nocopy" in mounts
    assert "/srv/fast/encoded:/data/encoded-video" in mounts
    assert not any(":/data/thumbs" in m or ":/data/encoded-video" in m for m in _server_mounts())


def test_no_library_is_a_valid_install():
    mounts = _server_mounts({"IMMICH_UPLOAD_LOCATION": "immich-upload"})
    assert not any(":/libraries" in m for m in mounts)


def test_the_database_lives_on_a_volume_of_the_stack_never_on_operator_storage():
    """Upstream supports no network share for Postgres. Its volume is a fixed project volume: no
    site key can move it."""
    rc = _render()
    db = next(s for s in PLUGIN.services if s.name == "immich-db")
    assert db.volumes == ["immich-db-data:/var/lib/postgresql/data"] and db.operator_mounts == ()
    assert rc.compose_dict()["volumes"]["immich-db-data"] is None
    assert rc.backup["immich-db-data"] == "stopped"
    assert rc.backup["immich-model-cache"] == "skip"


def test_only_the_server_mounts_operator_storage():
    for service in PLUGIN.services:
        if service.name != "immich-server":
            assert service.operator_mounts == (), service.name


# ── pins ────────────────────────────────────────────────────────────────────────

_PINNED = re.compile(r"^(?P<name>[^:@]+):(?P<tag>[^@]+)@sha256:[0-9a-f]{64}$")


def test_every_image_is_pinned_by_tag_and_digest():
    for service in PLUGIN.services:
        assert _PINNED.match(service.image), f"{service.name}: {service.image}"


def test_the_two_immich_images_are_one_release_and_the_cpu_build():
    tags = {s.name: _PINNED.match(s.image)["tag"] for s in PLUGIN.services}
    assert tags["immich-server"] == tags["immich-machine-learning"]
    assert re.fullmatch(r"v\d+\.\d+\.\d+", tags["immich-machine-learning"]), (
        "a hardware suffix (-cuda, -openvino) would be a GPU build")


# ── no GPU ──────────────────────────────────────────────────────────────────────

def test_no_service_reserves_or_sees_a_gpu():
    rc = _render()
    for name in IMMICH_SERVICES:
        spec = _services(rc)[name]
        assert "reservations" not in spec.get("deploy", {}).get("resources", {}), name
        assert "devices" not in spec and "runtime" not in spec, name
        environment = spec.get("environment", {})
        assert "CUDA_VISIBLE_DEVICES" not in environment and "NVIDIA_VISIBLE_DEVICES" not in environment, name
    assert not any(claim.service.startswith("immich") for claim in rc.gpu_inventory())
    for service in PLUGIN.services:
        assert not service.gpu and not service.gpu_pin and service.gpu_arbitration is None, service.name


def test_transcoding_is_software_and_job_concurrency_is_declared():
    config = _config_template()
    assert config["ffmpeg"]["accel"] == "disabled"
    for queue in ("thumbnailGeneration", "smartSearch", "faceDetection", "ocr", "videoConversion"):
        assert 1 <= config["job"][queue]["concurrency"] <= 2, queue


def test_every_service_has_cpu_and_memory_limits_and_a_healthcheck():
    rc = _render()
    for name in IMMICH_SERVICES:
        spec = _services(rc)[name]
        assert set(spec["deploy"]["resources"]["limits"]) == {"cpus", "memory"}, name
        assert spec["healthcheck"]["test"][0] == "CMD-SHELL", name
        assert spec["security_opt"] == ["no-new-privileges:true"], name
    server = _services(rc)["immich-server"]
    assert server["environment"]["CPU_CORES"] == server["deploy"]["resources"]["limits"]["cpus"], (
        "Immich sizes its worker pools from CPU_CORES; keep it equal to the CPU limit")


# ── secrets ─────────────────────────────────────────────────────────────────────

def test_no_secret_reaches_a_container_environment():
    rc = _render(plugins=("immich", "edge"), site={**STORAGE, **EDGE_SITE})
    secret_keys = ("IMMICH_DB_PASSWORD", "OAUTH2_PROXY_CLIENT_ID", "OAUTH2_PROXY_CLIENT_SECRET")
    for name in IMMICH_SERVICES:
        for variable, value in _services(rc)[name].get("environment", {}).items():
            assert not any(f"${{{key}" in str(value) for key in secret_keys), f"{name}: {variable}"
    server_env = _services(rc)["immich-server"]["environment"]
    assert server_env["DB_PASSWORD_FILE"] == "/run/secrets/immich_db_password"
    assert server_env["OAUTH2_PROXY_CLIENT_SECRET_FILE"] == "/run/secrets/oauth2_proxy_client_secret"
    assert "DB_PASSWORD" not in server_env and "DB_URL" not in server_env
    db_env = _services(rc)["immich-db"]["environment"]
    assert db_env["POSTGRES_PASSWORD_FILE"] == "/run/secrets/immich_db_password"
    assert "POSTGRES_PASSWORD" not in db_env


def test_the_file_secrets_are_materialized_for_the_services_that_read_them():
    files = {(entry["service"], entry["key"]) for entry in _render().manifest()["secret_files"]}
    assert {("immich-db", "IMMICH_DB_PASSWORD"), ("immich-server", "IMMICH_DB_PASSWORD"),
            ("immich-server", "OAUTH2_PROXY_CLIENT_ID"), ("immich-server", "OAUTH2_PROXY_CLIENT_SECRET")} <= files


def test_the_database_password_is_required_and_the_google_client_is_optional_without_the_edge():
    rc = _render()
    assert "IMMICH_DB_PASSWORD" in rc.required_secrets and "IMMICH_DB_PASSWORD" not in rc.optional_secrets
    assert {"OAUTH2_PROXY_CLIENT_ID", "OAUTH2_PROXY_CLIENT_SECRET"} <= set(rc.optional_secrets)
    with_edge = _render(plugins=("immich", "edge"), site={**STORAGE, **EDGE_SITE})
    assert not {"OAUTH2_PROXY_CLIENT_ID", "OAUTH2_PROXY_CLIENT_SECRET"} & set(with_edge.optional_secrets)


def test_the_database_password_is_generated_from_letters_and_digits():
    """Upstream asks for A-Za-z0-9 only in the database password."""
    value = secret_store.generator_for("IMMICH_DB_PASSWORD")()
    assert re.fullmatch(r"[0-9a-f]{64}", value)
    assert "IMMICH_DB_PASSWORD" in secret_store.INTERNAL_ROTATION
    assert "immich-db" in secret_store.ROTATION_STEPS["IMMICH_DB_PASSWORD"]


def test_the_config_file_is_written_inside_the_container_before_upstreams_start_script():
    """The config file carries the OAuth client secret, so it is neither tracked nor rendered: the
    command writes it at start and then runs upstream's own start.sh."""
    server = _services(_render())["immich-server"]
    assert server["command"] == ["node /ordo/write-config.mjs /ordo/immich-config.json && exec start.sh"]
    assert "entrypoint" not in server, "the image's `tini -- /bin/bash -c` entrypoint runs the command"
    config_file = server["environment"]["IMMICH_CONFIG_FILE"]
    assert not any(f":{config_file}" in mount for mount in server["volumes"]), "it must not be a host file"
    template = (SERVICE_DIR / "immich-config.json").read_text(encoding="utf-8")
    assert "clientSecret" not in template and "clientId" not in template


# ── sign-in ─────────────────────────────────────────────────────────────────────

def test_password_login_stays_on_and_google_registers_nobody_new():
    config = _config_template()
    assert config["passwordLogin"]["enabled"] is True
    assert config["oauth"]["autoRegister"] is False, (
        "with auto register on, any Google account that reaches the site would get an Immich account")
    assert config["oauth"]["issuerUrl"] == "https://accounts.google.com"
    assert config["oauth"]["enabled"] is False, "write-config.mjs turns it on, only with a client and a public URL"


def _run_write_config(tmp_path: Path, *, public_url: str, client_id: str, client_secret: str,
                      sso_only: bool = False) -> tuple[subprocess.CompletedProcess, Path]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    (tmp_path / "id").write_text(client_id, encoding="utf-8")
    (tmp_path / "secret").write_text(client_secret, encoding="utf-8")
    output = tmp_path / "config.json"
    env = {**os.environ, "IMMICH_CONFIG_FILE": str(output), "IMMICH_PUBLIC_URL": public_url,
           "OAUTH2_PROXY_CLIENT_ID_FILE": str(tmp_path / "id"),
           "OAUTH2_PROXY_CLIENT_SECRET_FILE": str(tmp_path / "secret")}
    env.pop("IMMICH_SSO_ONLY", None)
    if sso_only:
        env["IMMICH_SSO_ONLY"] = "1"
    done = subprocess.run(
        [node, str(SERVICE_DIR / "write-config.mjs"), str(SERVICE_DIR / "immich-config.json")],
        env=env, capture_output=True, text=True)
    return done, output


def _write_config(tmp_path: Path, *, public_url: str, client_id: str, client_secret: str,
                  sso_only: bool = False) -> tuple[dict, str]:
    done, output = _run_write_config(tmp_path, public_url=public_url, client_id=client_id,
                                     client_secret=client_secret, sso_only=sso_only)
    assert done.returncode == 0, done.stderr
    return json.loads(output.read_text(encoding="utf-8")), done.stdout


def test_write_config_turns_google_sign_in_on_with_a_client_and_a_public_url(tmp_path):
    config, log = _write_config(tmp_path, public_url="https://photos.example.ts.net/",
                                client_id="client-id\n", client_secret="client-secret\n")
    assert config["oauth"]["enabled"] is True
    assert config["oauth"]["clientId"] == "client-id" and config["oauth"]["clientSecret"] == "client-secret"
    assert config["oauth"]["autoRegister"] is False
    assert config["oauth"]["mobileOverrideEnabled"] is True
    assert config["oauth"]["mobileRedirectUri"] == "https://photos.example.ts.net/api/oauth/mobile-redirect"
    assert config["server"]["externalDomain"] == "https://photos.example.ts.net"
    assert config["passwordLogin"]["enabled"] is True and config["ffmpeg"]["accel"] == "disabled"
    assert "client-secret" not in log


@pytest.mark.parametrize("public_url, client_id, client_secret, missing", [
    ("", "client-id", "client-secret", "IMMICH_PUBLIC_URL"),
    ("https://photos.example.ts.net", "", "client-secret", "OAUTH2_PROXY_CLIENT_ID"),
    ("https://photos.example.ts.net", "client-id", "", "OAUTH2_PROXY_CLIENT_SECRET"),
])
def test_write_config_leaves_google_sign_in_off_when_a_part_is_missing(tmp_path, public_url, client_id,
                                                                        client_secret, missing):
    config, log = _write_config(tmp_path, public_url=public_url, client_id=client_id, client_secret=client_secret)
    assert config["oauth"]["enabled"] is False
    assert "clientSecret" not in config["oauth"]
    assert config["passwordLogin"]["enabled"] is True
    assert missing in log


# ── the edge ────────────────────────────────────────────────────────────────────

def test_public_url_uses_the_sidecar_name_with_tailnet_names():
    rc = _render(plugins=("immich", "edge", "tailnet-names"), site={**STORAGE, **EDGE_SITE})
    assert rc.env["IMMICH_PUBLIC_URL"] == f"https://{IMMICH_TAILNET_LABEL}.example.ts.net"


def test_public_url_is_the_edge_port_without_the_sidecars_and_empty_without_the_edge():
    rc = _render(plugins=("immich", "edge"), site={**STORAGE, **EDGE_SITE})
    assert rc.env["IMMICH_PUBLIC_URL"] == "https://host.example.ts.net:8451"
    assert _render().env["IMMICH_PUBLIC_URL"] == ""




def test_the_server_reads_the_public_url_and_publishes_only_through_the_edge():
    rc = _render(plugins=("immich", "edge"), site={**STORAGE, **EDGE_SITE})
    services = _services(rc)
    assert "IMMICH_PUBLIC_URL" in services["immich-server"]["environment"]
    for name in IMMICH_SERVICES:
        assert "ports" not in services[name], name
    assert any(port.endswith(":8451:8451") for port in services["caddy"]["ports"])


def test_without_the_edge_the_server_publishes_on_loopback_only():
    assert _services(_render())["immich-server"]["ports"] == ["127.0.0.1:8451:2283"]


def test_the_sidecar_registers_the_label_the_public_url_uses():
    manifest = yaml.safe_load((ROOT / "services" / "tailnet-names" / "plugin.yaml").read_text(encoding="utf-8"))
    sidecar = next(s for s in manifest["services"] if s["name"] == "tailnet-photos")
    assert sidecar["env"]["TS_HOSTNAME"] == IMMICH_TAILNET_LABEL
    serve = json.loads((ROOT / "assets" / "tailscale-serve" / f"{IMMICH_TAILNET_LABEL}.json").read_text("utf-8"))
    proxy = serve["Web"]["${TS_CERT_DOMAIN}:443"]["Handlers"]["/"]["Proxy"]
    assert proxy == f"https+insecure://caddy:{PLUGIN.edge_site.port}"


def test_the_database_and_redis_are_reachable_by_the_server_alone():
    """Neither has a password a neighbour would need (Valkey has none at all): a network private to
    the plugin, with no route out, is what keeps the rest of the stack away from them."""
    rc = _render()
    doc = rc.compose_dict()
    private = "ordo-immich-data"
    assert doc["networks"][private] == {"name": private, "internal": True}
    assert doc["services"]["immich-db"]["networks"] == [private]
    assert doc["services"]["immich-redis"]["networks"] == [private]
    assert doc["services"]["immich-server"]["networks"] == ["ordo-net", private]
    assert doc["services"]["immich-server"]["depends_on"] == {
        "immich-db": {"condition": "service_healthy"}, "immich-redis": {"condition": "service_healthy"}}


# ── an address the operator serves it on ────────────────────────────────────────

PUBLIC_URL = "https://photos.example.com"
GOOGLE_CLIENT = ("OAUTH2_PROXY_CLIENT_ID", "OAUTH2_PROXY_CLIENT_SECRET")
SSO_ONLY_KEYS = ("IMMICH_SSO_ONLY", "IMMICH_ALLOW_SETUP")


def _render_public(plugins=("immich",), **site):
    return _render(plugins=plugins, site={**STORAGE, "IMMICH_PUBLIC_URL": PUBLIC_URL, **site})


def test_without_an_operator_address_nothing_of_the_lock_is_rendered():
    for plugins, site in ((("immich",), STORAGE), (("immich", "edge", "tailnet-names"), {**STORAGE, **EDGE_SITE})):
        rc = _render(plugins=plugins, site=site)
        server_env = _services(rc)["immich-server"]["environment"]
        for key in (*SSO_ONLY_KEYS, "IMMICH_TRUSTED_PROXIES"):
            assert key not in rc.env and key not in server_env, key


def test_a_blank_operator_address_is_no_address():
    rc = _render(site={**STORAGE, "IMMICH_PUBLIC_URL": ""})
    assert rc.env["IMMICH_PUBLIC_URL"] == ""
    assert not set(SSO_ONLY_KEYS) & set(rc.env)


def test_an_operator_address_is_the_public_url_and_turns_the_lock_on():
    rc = _render_public()
    assert rc.env["IMMICH_PUBLIC_URL"] == PUBLIC_URL
    assert rc.env["IMMICH_SSO_ONLY"] == "1"
    assert rc.env["IMMICH_ALLOW_SETUP"] == "false", "no first-visitor admin sign-up on a public address"
    assert "IMMICH_TRUSTED_PROXIES" not in rc.env, "unset: Immich's own default (private-range peers)"
    server_env = _services(rc)["immich-server"]["environment"]
    for key in ("IMMICH_PUBLIC_URL", *SSO_ONLY_KEYS):
        assert server_env[key].startswith(f"${{{key}?"), key


def test_the_operator_address_wins_over_the_edge_and_the_private_name_stays():
    """The stack keeps serving the tailnet name; the operator's address is the one Immich is told."""
    rc = _render_public(plugins=("immich", "edge", "tailnet-names"), **EDGE_SITE)
    assert rc.env["IMMICH_PUBLIC_URL"] == PUBLIC_URL
    services = _services(rc)
    assert services["tailnet-photos"]["environment"]["TS_HOSTNAME"] == IMMICH_TAILNET_LABEL
    assert any(port.endswith(":8451:8451") for port in services["caddy"]["ports"])


def test_an_operator_address_publishes_no_port_and_adds_no_service():
    """The operator's own ingress reaches immich-server on the stack network; the stack opens nothing."""
    private = _render(plugins=("immich", "edge"), site={**STORAGE, **EDGE_SITE})
    public = _render_public(plugins=("immich", "edge"), **EDGE_SITE)
    assert sorted(_services(public)) == sorted(_services(private))
    assert _services(public)["caddy"]["ports"] == _services(private)["caddy"]["ports"]
    for name in IMMICH_SERVICES:
        assert "ports" not in _services(public)[name], name
    assert _services(public)["immich-server"]["networks"] == ["ordo-net", "ordo-immich-data"]
    assert _services(_render_public())["immich-server"]["ports"] == ["127.0.0.1:8451:2283"], (
        "without the edge, only the loopback port it already had")


def test_an_operator_address_makes_the_google_client_required():
    """Google sign-in is the only way in on that address, so a blank client must stop the bring-up
    (preflight blocks on a blank required secret) instead of being a note."""
    rc = _render_public()
    assert set(GOOGLE_CLIENT) <= set(rc.required_secrets)
    assert not set(GOOGLE_CLIENT) & set(rc.optional_secrets)
    assert not set(GOOGLE_CLIENT) & set(rc.manifest()["optional_secrets"])


def test_the_operator_can_name_the_proxies_immich_trusts():
    rc = _render_public(IMMICH_TRUSTED_PROXIES="192.0.2.10, 198.51.100.0/24,2001:db8::/32")
    server_env = _services(rc)["immich-server"]["environment"]
    assert server_env["IMMICH_TRUSTED_PROXIES"].startswith("${IMMICH_TRUSTED_PROXIES?")
    assert rc.env["IMMICH_TRUSTED_PROXIES"] == "192.0.2.10, 198.51.100.0/24,2001:db8::/32"


@pytest.mark.parametrize("value", ["uniquelocal", "192.0.2.10,ingress", "192.0.2.0/40"])
def test_trusted_proxies_that_immich_would_not_start_with_are_refused(value):
    """Immich accepts IP addresses and CIDR ranges only, and exits at start on anything else."""
    with pytest.raises(ValueError, match="IMMICH_TRUSTED_PROXIES must be comma-separated IP addresses"):
        _render_public(IMMICH_TRUSTED_PROXIES=value)


def test_admin_setup_stays_off_on_an_operator_address_whatever_the_site_says():
    assert _render_public(IMMICH_ALLOW_SETUP="true").env["IMMICH_ALLOW_SETUP"] == "false"


@pytest.mark.parametrize("value", [
    "http://photos.example.com",                 # not https
    "photos.example.com",                        # no scheme
    "https://photos.example.com/",               # a path
    "https://photos.example.com/photos",
    "https://photos.example.com?x=1",            # a query
    "https://photos.example.com#top",            # a fragment
    "https://user@photos.example.com",           # credentials
    "https://",
    " https://photos.example.com",
    "https://photos.example.com:port",
])
def test_an_operator_address_that_is_not_an_https_origin_is_refused(value):
    with pytest.raises(ValueError, match="IMMICH_PUBLIC_URL must be an https origin") as refusal:
        _render(site={**STORAGE, "IMMICH_PUBLIC_URL": value})
    assert "https://photos.example.com" in str(refusal.value), "the message shows the accepted form"


def test_an_operator_address_with_a_port_is_accepted():
    assert _render(site={**STORAGE, "IMMICH_PUBLIC_URL": "https://photos.example.com:8443"}).env[
        "IMMICH_SSO_ONLY"] == "1"


def test_the_lock_cannot_be_set_by_hand():
    """One source of truth: the lock follows the address. A hand-set flag on the private address
    would turn password login off with nothing saying why."""
    with pytest.raises(ValueError, match="IMMICH_SSO_ONLY is derived"):
        _render(site={**STORAGE, "IMMICH_SSO_ONLY": "1"})


def test_write_config_locks_sign_in_to_google_on_an_operator_address(tmp_path):
    config, log = _write_config(tmp_path, public_url=PUBLIC_URL, client_id="client-id",
                                client_secret="client-secret", sso_only=True)
    assert config["passwordLogin"]["enabled"] is False
    assert config["passkey"]["enabled"] is False
    assert config["oauth"]["enabled"] is True
    assert config["oauth"]["autoRegister"] is False, "only accounts an admin created can sign in"
    assert config["oauth"]["autoLaunch"] is True
    assert config["server"]["externalDomain"] == PUBLIC_URL
    assert config["oauth"]["mobileOverrideEnabled"] is True
    assert config["oauth"]["mobileRedirectUri"] == f"{PUBLIC_URL}/api/oauth/mobile-redirect"
    assert "Google sign-in only" in log and "client-secret" not in log


def test_write_config_leaves_password_login_on_without_the_lock(tmp_path):
    config, _log = _write_config(tmp_path, public_url="https://photos.example.ts.net",
                                 client_id="client-id", client_secret="client-secret")
    assert config["passwordLogin"]["enabled"] is True
    assert config["oauth"]["autoLaunch"] is False
    assert "passkey" not in config, "upstream's default (off) stands"


@pytest.mark.parametrize("public_url, client_id, client_secret, missing", [
    ("", "client-id", "client-secret", "IMMICH_PUBLIC_URL"),
    (PUBLIC_URL, "", "client-secret", "OAUTH2_PROXY_CLIENT_ID"),
    (PUBLIC_URL, "client-id", "", "OAUTH2_PROXY_CLIENT_SECRET"),
])
def test_write_config_refuses_to_start_locked_without_google_sign_in(tmp_path, public_url, client_id,
                                                                     client_secret, missing):
    """Password login off and no Google client would be a locked door; password login on would be
    an open one on a public address. Neither: the command fails and Immich is never started."""
    done, output = _run_write_config(tmp_path, public_url=public_url, client_id=client_id,
                                     client_secret=client_secret, sso_only=True)
    assert done.returncode != 0
    assert not output.exists(), "no config file, so nothing can start from a half-written one"
    assert "refusing to start" in done.stderr and missing in done.stderr


def test_the_start_command_stops_when_write_config_fails():
    """`&&`: a refused config never reaches upstream's start.sh."""
    command, = next(s for s in PLUGIN.services if s.name == "immich-server").command
    assert " && exec start.sh" in command and ";" not in command


# ── the dashboard card ──────────────────────────────────────────────────────────

def test_the_dashboard_card_links_the_clean_name_and_probes_the_ping_endpoint():
    card, = json.loads((SERVICE_DIR / "catalog.json").read_text(encoding="utf-8"))["cards"]
    assert card["plugin"] == "immich" and card["tailnet_label"] == IMMICH_TAILNET_LABEL
    assert card["check"] == "http://immich-server:2283/api/server/ping"
    assert card["port"] == PLUGIN.edge_site.port and card["has_gpu"] is False
    assert "ops_service" not in card


# ── the tailnet sidecar follows the plugin ──────────────────────────────────────

def test_the_sidecar_is_rendered_only_with_immich_and_tailnet_names():
    """`photos.<tailnet>` is a tailnet node of its own: a stack that has tailnet-names without
    immich must not register one for a service it does not run."""
    without = _render(plugins=("edge", "tailnet-names"), site=EDGE_SITE)
    doc = without.compose_dict()
    assert "tailnet-chat" in doc["services"]
    assert "tailnet-photos" not in doc["services"]
    assert "ts-state-photos" not in doc["volumes"]
    assert "ts-state-photos" not in without.manifest()["backup"]

    both = _render(plugins=("immich", "edge", "tailnet-names"), site={**STORAGE, **EDGE_SITE})
    doc = both.compose_dict()
    assert doc["services"]["tailnet-photos"]["environment"]["TS_HOSTNAME"] == IMMICH_TAILNET_LABEL
    assert "ts-state-photos" in doc["volumes"]
    assert both.manifest()["backup"]["ts-state-photos"] == "live"


def test_immich_without_tailnet_names_renders_no_sidecar():
    doc = _render(plugins=("immich", "edge"), site={**STORAGE, **EDGE_SITE}).compose_dict()
    assert not [name for name in doc["services"] if name.startswith("tailnet-")]
    assert not [name for name in doc["volumes"] if name.startswith("ts-state-")]
