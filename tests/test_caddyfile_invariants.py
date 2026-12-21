"""Static invariants of `auth/caddy/Caddyfile`.

These are cheap grep-style assertions on textual content — no Caddy adapter
or docker daemon required — that guard the security-fragile lines we'd
notice only at integration smoke time: an SSO exemption typo either breaks
the sign-in flow or exempts a wider path than intended.

If any of these tests fail, treat it as a regression of an explicit
security guarantee — not a refactor opportunity.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CADDYFILE = REPO_ROOT / "auth" / "caddy" / "Caddyfile"


@pytest.fixture(scope="module")
def caddyfile_text() -> str:
    return CADDYFILE.read_text(encoding="utf-8")


def test_oauth2_endpoints_exempt_from_auth(caddyfile_text: str) -> None:
    """The /oauth2/* dance (start, callback, sign_out) must bypass forward_auth."""
    assert "/oauth2/*" in caddyfile_text, (
        "Caddyfile missing /oauth2/* exemption; the OIDC sign-in flow cannot "
        "complete without it."
    )


def test_healthz_exempt_from_auth(caddyfile_text: str) -> None:
    """/healthz must remain reachable without a session for liveness probes."""
    assert "/healthz" in caddyfile_text


def test_caddy_tls_uses_tailscale_cert(caddyfile_text: str) -> None:
    """Caddy must use the Tailscale-issued cert mounted at /etc/caddy/certs/,
    not attempt ACME auto-https against the .ts.net hostname (which would
    fail and lock out the front door on cert-renewal day)."""
    assert "auto_https off" in caddyfile_text
    assert "/etc/caddy/certs/tailnet.crt" in caddyfile_text
    assert "/etc/caddy/certs/tailnet.key" in caddyfile_text


def test_caddy_renames_xauthrequest_to_xforwarded(caddyfile_text: str) -> None:
    """Caddy `copy_headers Source>Target` syntax renames oauth2-proxy's
    X-Auth-Request-* headers into the X-Forwarded-* names that the
    dashboard's edge-identity check (dashboard/auth.py) reads."""
    assert "X-Auth-Request-Email>X-Forwarded-Email" in caddyfile_text


def test_sso_gate_strips_client_supplied_identity_headers(caddyfile_text: str) -> None:
    """Identity headers reaching an upstream must come from forward_auth only.

    `copy_headers` already deletes a client-supplied copy of each TARGET header
    (X-Forwarded-Email/User/Preferred-Username; verified against caddy 2.11.4), but a
    client-supplied X-Auth-Request-* header passes through to the upstream untouched.
    The shared gate therefore deletes every client X-Auth-Request-* header BEFORE
    forward_auth runs, so no upstream can be handed a forged oauth2-proxy identity."""
    snippet = caddyfile_text.split("(sso_forward_auth) {", 1)[1].split("\n}\n", 1)[0]
    strip = snippet.find("request_header -X-Auth-Request-*")
    gate = snippet.find("forward_auth oauth2-proxy:4180")
    assert strip != -1, "the SSO gate no longer strips client-supplied X-Auth-Request-* headers"
    assert gate != -1, "the SSO gate no longer calls oauth2-proxy"
    assert strip < gate, "the strip must run before forward_auth copies the real identity in"
    assert "X-Auth-Request-Email>X-Forwarded-Email" in snippet
    # Not left to copy_headers' unstated behaviour: a Caddy upgrade that kept a client's copy would
    # let any client claim to be the operator, with every other test green.
    for header in ("X-Forwarded-Email", "X-Forwarded-User", "X-Forwarded-Preferred-Username"):
        explicit = snippet.find(f"request_header -{header}\n")
        assert explicit != -1 and explicit < gate, f"the SSO gate does not delete a client-sent {header}"


def test_the_sso_cookie_reaches_oauth2_proxy_only(caddyfile_text: str) -> None:
    """The session cookie covers the whole tailnet domain, so every UI would receive it and could
    replay it to the dashboard. It is removed after forward_auth has read it, on the gated sites
    and on the ones that sign users in themselves. (Checked on caddy 2.11.9: forward_auth still
    sees the cookie, the upstream gets the other cookies only.)"""
    assert '(drop_sso_cookie) {\n    request_header Cookie "_oauth2_proxy[^;]*(; )?" ""\n}' in caddyfile_text
    gate = caddyfile_text.split("(sso_forward_auth) {", 1)[1].split("\n}\n", 1)[0]
    assert -1 < gate.find("forward_auth oauth2-proxy:4180") < gate.find("import drop_sso_cookie")
    own = caddyfile_text.split("(self_authenticating_service) {", 1)[1].split("\n}\n", 1)[0]
    assert "import drop_sso_cookie" in own
    # Every proxy is covered: the two snippets above, the three front-door routes, and nothing
    # else but the proxies to oauth2-proxy itself and the two a gated route already covers.
    lines = [line.strip() for line in caddyfile_text.splitlines()]
    proxies = [i for i, line in enumerate(lines) if line.startswith("reverse_proxy ")]
    uncovered = [lines[i] for i in proxies if lines[i - 1] != "import drop_sso_cookie"]
    assert sorted(uncovered) == ["reverse_proxy dashboard:8080", "reverse_proxy grafana:3000",
                                 "reverse_proxy oauth2-proxy:4180", "reverse_proxy oauth2-proxy:4180",
                                 "reverse_proxy {args[0]}", "reverse_proxy {args[0]}"]


def test_no_ai_toolkit_references(caddyfile_text: str) -> None:
    """ai-toolkit was retired 2026-07-24. :8443 has since been REASSIGNED to Open WebUI
    (port-per-service model) — so the port existing is fine; a reference to the dead
    ai-toolkit upstream is not."""
    assert "ai-toolkit" not in caddyfile_text, "stale ai-toolkit reference in Caddyfile"


# ── port-per-service model (2026-07-24) ─────────────────────────────────────────
# Every UI service gets its own SSO-gated port; :443 is the front door. These
# invariants guard the two ways that model can silently rot: a service port
# losing its forward_auth gate (exposes the UI to the tailnet with no SSO), and
# the rd= redirect using {host} instead of {hostport} (strands sign-ins on :443).

def _declared_sites():
    """Every UI's edge site, from its ONE declaration (the owner's `edge_site` manifest field; the
    core model-gateway's in ordo/render/engine.py). The Caddyfile is checked against these."""
    from ordo.render.dashboards import DashboardRegistry
    from ordo.render.engine import declared_edge_sites
    from ordo.render.plugins import PluginRegistry

    services = REPO_ROOT / "services"
    return declared_edge_sites(PluginRegistry.load(services), DashboardRegistry.load(services))


SERVICE_PORTS = {str(site.port): site.upstream for site in _declared_sites().values()}

# A numbered site that is not a UI: plain-HTTP healthz for the container healthcheck.
NON_UI_PORT_SITES = {"80"}

# The sites that are not behind the SSO gate because the service signs its users in itself:
# Hermes (:8447) and Immich (:8451). test_only_hermes_and_immich_skip_the_sso_gate holds each
# one's own login in place.
SELF_AUTHENTICATING_PORTS = ["8447", "8451"]


def _port_sites(text: str) -> list[str]:
    """The port of every `:<port> {` site block, in file order (duplicates kept)."""
    return re.findall(r"^:(\d+) \{", text, flags=re.MULTILINE)


def test_every_service_port_has_a_site(caddyfile_text: str) -> None:
    for port, upstream in SERVICE_PORTS.items():
        assert f":{port} {{" in caddyfile_text, f"missing site block for :{port}"
        assert upstream in caddyfile_text, f"missing upstream {upstream}"


def test_each_declared_port_has_exactly_one_site_proxying_its_upstream(caddyfile_text: str) -> None:
    """The declaration and the Caddyfile agree in both directions: one site per declared port,
    routing to the declared upstream, and no UI port site that no service declares."""
    sites = _port_sites(caddyfile_text)
    for port, upstream in SERVICE_PORTS.items():
        assert sites.count(port) == 1, f":{port} must have exactly one site block (found {sites.count(port)})"
        block = _site_block(caddyfile_text, port)
        routes = (f"import sso_service {upstream}", f"import self_authenticating_service {upstream}",
                  f"reverse_proxy {upstream}")
        assert any(route in block for route in routes), (
            f":{port} must proxy its declared upstream {upstream}")
    undeclared = sorted(set(sites) - set(SERVICE_PORTS) - NON_UI_PORT_SITES)
    assert not undeclared, (
        f"Caddyfile sites {undeclared} are declared by no service; add an `edge_site` to the owner")


def test_sso_gate_is_shared_and_host_based(caddyfile_text: str) -> None:
    """All ported sites import the single (sso_forward_auth) snippet, whose rd=
    uses {host} (portless), NOT {hostport}.

    Why portless: the per-service Tailscale sidecar nodes (chat/dash/…
    .<tailnet>.ts.net) `serve`-forward their clean Host with no port, so the gate
    must match on the portless host — {hostport} would emit a bogus
    chat.<tailnet>:8443 rd and break sidecar sign-in. The one whitelisted
    wildcard domain in the edge plugin covers every resulting rd. If this flips
    back to {hostport}, the clean-URL sidecars lose SSO."""
    assert "(sso_forward_auth)" in caddyfile_text, "shared SSO snippet missing"
    assert "rd={scheme}://{host}{uri}" in caddyfile_text, "rd= must carry {host}"
    assert "rd={scheme}://{hostport}" not in caddyfile_text, (
        "rd= must NOT use {hostport} — it breaks the Tailscale sidecar clean URLs")
    # every service site pulls the gate in, except the ones that sign users in themselves
    for port in SERVICE_PORTS:
        if port in SELF_AUTHENTICATING_PORTS:
            continue
        block = _site_block(caddyfile_text, port)
        assert "import sso_service" in block or "import sso_forward_auth" in block, (
            f":{port} lost its SSO gate")


def test_root_no_longer_serves_a_ui_catchall(caddyfile_text: str) -> None:
    """:443's route block must NOT end in a reverse_proxy catch-all to a UI app
    (the old open-webui-at-root model). The landing page + 404 are the only
    unmatched-path handlers on :443."""
    root_site = caddyfile_text.split("{$CADDY_TAILNET_HOSTNAME} {", 1)[1]
    tail = root_site[root_site.rfind("handle {"):]
    assert "reverse_proxy" not in tail, ":443 catch-all proxies a UI again — port model regressed"


def test_legacy_paths_redirect_to_subdomains(caddyfile_text: str) -> None:
    """Old bookmarks must keep working AND land on the canonical URL: each pre-port
    subpath 302s to the clean per-service tailnet subdomain (chat/dash/hermes/…),
    not the :844x port. The port sites still exist as the sidecars' proxy target +
    a direct fallback, but the user-facing redirect targets are the subdomains."""
    for legacy, target in (
        ("/chat*", "https://chat.{$CADDY_TAILNET_DOMAIN}/"),
        ("/dash*", "https://dash.{$CADDY_TAILNET_DOMAIN}/"),
        ("/comfy*", "https://comfy.{$CADDY_TAILNET_DOMAIN}/"),
        ("/hermes*", "https://hermes.{$CADDY_TAILNET_DOMAIN}/"),
        ("/grafana*", "https://dash.{$CADDY_TAILNET_DOMAIN}/grafana/"),
    ):
        assert f"redir {legacy} {target} 302" in caddyfile_text, (
            f"legacy redirect for {legacy} must target the canonical subdomain {target}")


# ── converged uniform-serving model (feat/clean-tailnet-urls) ───────────────────
# The formerly-divergent UIs (Hermes X-Forwarded-Prefix; codebase-memory, removed 2026-11-07,
# used nginx sub_filter) now serve at their origin root behind a plain
# `import sso_service <upstream>` — identical to :8443/:8446. These invariants FAIL
# if any adapter (handle_path, redir-to-subpath bounce, X-Forwarded-Prefix) returns.

def _site_block(text: str, port: str) -> str:
    """Return the body of the `:<port> { … }` site block (brace-matched)."""
    return _block_after(text, f":{port} {{")


def _block_after(text: str, marker: str) -> str:
    """Return the body of the block that `marker` (a line ending in `{`) opens, brace-matched."""
    start = text.index(marker) + len(marker)
    depth = 1
    i = start
    while i < len(text) and depth:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    return text[start:i - 1]


def test_formerly_divergent_ports_serve_at_root(caddyfile_text: str) -> None:
    """8447/8449/8450 each proxy at root via their site snippet with no adapter — no
    handle_path, no `redir /` bounce to a subpath.

    :8447 (Hermes) uses (self_authenticating_service): the Webapp runs its own Google
    OIDC login so its desktop app can connect (see the test below), and its upstream is the
    agent, whose gateway serves the Webapp.

    :8449 is the LiteLLM admin UI (at /ui/; swagger at /). It needs a port root because the
    admin UI / swagger HTML request root-absolute `/ui/_next/*` / `/swagger/*` assets, which
    escape a prefix-stripping handler and 404. The :443 `/llm/*` route does not serve it at
    all: it proxies only `/v1/*` and answers 404 for everything else.

    :8450 is Langfuse's web app - a Next.js SPA with the same root-absolute asset paths, so
    it gets a port root for the same reason. It is the ONLY route into langfuse-web (the
    service publishes no host port), so losing the SSO gate here exposes the trace store.
    """
    port_of = {upstream: port for port, upstream in SERVICE_PORTS.items()}
    for snippet, upstream in (("self_authenticating_service", "agent:9119"),
                              ("sso_service", "model-gateway:11435"),
                              ("sso_service", "langfuse-web:3000")):
        port = port_of[upstream]
        block = _site_block(caddyfile_text, port)
        assert f"import {snippet} {upstream}" in block, (
            f":{port} must serve {upstream} via `import {snippet}` at root")
        assert "handle_path" not in block, (
            f":{port} reintroduced handle_path — an adapter is back")
        assert "redir /" not in block, (
            f":{port} reintroduced a redir bounce — an adapter is back")


def test_no_forwarded_prefix_injection(caddyfile_text: str) -> None:
    """No site may inject X-Forwarded-Prefix — that was the Hermes subpath adapter."""
    assert "X-Forwarded-Prefix" not in caddyfile_text, (
        "X-Forwarded-Prefix reintroduced — the Hermes subpath adapter is back")


def test_couchdb_livesync_bypasses_sso_and_blocks_fauxton(caddyfile_text: str) -> None:
    """The Obsidian Self-hosted LiveSync sync endpoint (/couchdb) must bypass Google SSO — the
    LiveSync clients are not browsers and authenticate to CouchDB directly (require_valid_user,
    set by the bridge). It lives on the :443 front door (a bypass route like /llm and /mcp), NOT
    behind the shared SSO gate. Fauxton (/_utils, the admin UI) must be blocked outright so it is
    never internet-reachable when the endpoint is exposed via Tailscale Funnel."""
    assert "handle_path /couchdb/*" in caddyfile_text, (
        "Caddyfile missing the /couchdb LiveSync route — Obsidian cross-device sync will fail.")
    assert "reverse_proxy couchdb:5984" in caddyfile_text, "/couchdb must proxy to couchdb:5984"
    assert "/couchdb/_utils" in caddyfile_text, (
        "Fauxton (/couchdb/_utils) must be explicitly blocked — the CouchDB admin UI must never be "
        "internet-reachable via Funnel.")
    # on the :443 front door, not inside an :844x SSO-gated port block
    root_site = caddyfile_text.split("{$CADDY_TAILNET_HOSTNAME} {", 1)[1]
    assert "handle_path /couchdb/*" in root_site, "/couchdb must be on the :443 front door (SSO bypass)"


def test_comfyui_is_routed_through_its_gpu_admission_gate(caddyfile_text: str) -> None:
    """The web UI is the one caller that cannot arbitrate itself.

    ComfyUI starts executing the moment Queue Prompt is pressed, so the edge must enter through
    the admission gate that takes GPU residency BEFORE the submission lands. A direct
    `comfyui:8188` upstream here re-opens the exact path that ran a render beside the resident
    llama.cpp at ~98% VRAM until the host bugchecked (0x113, 2026-08-08).

    The gate service name is derived from the declaration in services/comfyui/plugin.yaml, so
    assert against the renderer rather than a copied string.
    """
    from ordo.render.gpu import gate_service_name

    assert f"import sso_service {gate_service_name('comfyui')}:8188" in caddyfile_text
    assert "import sso_service comfyui:8188" not in caddyfile_text, (
        "the edge routes straight to ComfyUI, bypassing GPU admission")


def test_mcp_route_proxies_litellm_and_has_no_static_token(caddyfile_text: str) -> None:
    """/mcp is LiteLLM's MCP gateway on model-gateway. Auth is LiteLLM's own Bearer (virtual/master
    key), enforced upstream: a missing key is a 401 from LiteLLM, so the route can never degrade to
    open. The old static MCP_GATEWAY_TOKEN gate and the mcp-gateway:8811 upstream must be gone."""
    root_site = caddyfile_text.split("{$CADDY_TAILNET_HOSTNAME} {", 1)[1]
    assert "@mcp path /mcp /mcp/*" in root_site
    assert "reverse_proxy model-gateway:11435 {" in root_site
    assert "flush_interval -1" in root_site
    assert "mcp-gateway:8811" not in caddyfile_text
    assert "MCP_GATEWAY_TOKEN" not in caddyfile_text
    assert "handle_path /mcp" not in caddyfile_text, "/mcp must NOT be stripped: LiteLLM serves at /mcp"


def _path_matches(patterns: str, path: str) -> bool:
    """Whether `path` matches one of a Caddy path matcher's space-separated patterns. Caddy's path
    matcher is case-insensitive, and a pattern ending in `*` matches by prefix."""
    for pattern in patterns.split():
        if pattern.endswith("*"):
            if path.lower().startswith(pattern[:-1].lower()):
                return True
        elif path.lower() == pattern.lower():
            return True
    return False


def _llm_route_proxies(caddyfile_text: str, path: str) -> bool:
    """Whether the edge forwards `/llm<path>` to model-gateway, read from the route itself.

    The route must have exactly this shape: one named path matcher, one `handle` on it holding the
    only `reverse_proxy`, and a catch-all `handle` that answers 404. `path` is the request path
    after `handle_path` stripped `/llm`.
    """
    route = _block_after(caddyfile_text, "handle_path /llm/* {")
    matchers = re.findall(r"^\s*@(\w+) path (.+)$", route, flags=re.MULTILINE)
    assert len(matchers) == 1, "the /llm route must name its allowed paths in one path matcher"
    name, patterns = matchers[0]
    assert route.count("reverse_proxy") == 1, "the /llm route must have exactly one reverse_proxy"
    assert "reverse_proxy model-gateway:11435" in _block_after(route, f"handle @{name} {{"), (
        "the /llm route's reverse_proxy must sit inside the handle on its allowed paths")
    assert "respond 404" in _block_after(route, "handle {"), (
        "everything the /llm route does not allow must be answered 404 by a catch-all handle")
    return _path_matches(patterns, path)


@pytest.mark.parametrize("path", [
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/embeddings",
    "/v1/models",
    "/v1/responses",
    "/v1/messages",
])
def test_llm_route_proxies_the_api(caddyfile_text: str, path: str) -> None:
    """/llm/* bypasses SSO so programmatic clients (base URL `https://<host>/llm/v1`) can reach the
    OpenAI-compatible API. Every route under /v1/ checks LiteLLM's own Bearer key."""
    assert _llm_route_proxies(caddyfile_text, path), f"/llm{path} must reach model-gateway"


@pytest.mark.parametrize("path", [
    "/",
    "/ui",
    "/ui/",
    "/ui/_next/static/chunk.js",
    "/.well-known/litellm-ui-config",
    "/litellm/.well-known/litellm-ui-config",
    "/routes",
    "/openapi.json",
    "/docs",
    "/redoc",
    "/swagger/swagger-ui.css",
    "/sso/key/generate",
    "/sso/callback",
    "/key/generate",
    "/user/info",
    "/config/yaml",
    "/health/readiness",
    "/public/model_hub",
    "/chat/completions",
    "/v1",
    "/v10/models",
])
def test_llm_route_does_not_proxy_the_rest_of_the_gateway(caddyfile_text: str, path: str) -> None:
    """model-gateway serves its admin UI, sign-in, key management, route listing and OpenAPI document
    on the same port as the API, and several of those answer without a key. The SSO-bypassing route
    is an allowlist, so none of them is reachable through it; the admin UI has its own SSO-gated
    port. A denylist here would have to follow every LiteLLM release."""
    assert not _llm_route_proxies(caddyfile_text, path), f"/llm{path} must not reach model-gateway"


def test_llm_route_blocks_litellm_metrics(caddyfile_text: str) -> None:
    """/llm/* bypasses SSO for programmatic clients, and LiteLLM's /metrics needs no key
    (require_auth_for_metrics_endpoint: false, so the in-network Prometheus can scrape it). Its
    labels carry key aliases, user emails and client IPs, so the edge must never forward the
    stripped /metrics paths, or the tailnet reads them unauthenticated."""
    for path in ("/metrics", "/metrics/", "/metrics/anything"):
        assert not _llm_route_proxies(caddyfile_text, path), f"/llm{path} must not reach model-gateway"


def test_only_hermes_and_immich_skip_the_sso_gate_and_their_own_logins_are_configured(caddyfile_text: str) -> None:
    """Every UI port sits behind oauth2-proxy except Hermes (:8447), whose desktop app cannot pass
    a browser SSO gate, so the dashboard authenticates itself with Google OIDC. Skipping the edge
    gate is only safe while that login is configured: Hermes engages its gate on a loopback bind
    only for a non-loopback public URL, and an OIDC issuer is what gives it a provider. Drop either
    and the dashboard would be served to the tailnet with no login at all.

    Immich (:8451) is the second: its phone apps cannot pass the gate either, and it requires a
    login for every request by itself. What must hold there is that Google sign-in cannot create
    an account."""
    import yaml

    start = caddyfile_text.index("(self_authenticating_service) {")
    snippet = caddyfile_text[start:caddyfile_text.index("\n}\n", start)]
    assert "forward_auth" not in snippet and "sso_forward_auth" not in snippet
    assert "header_up Host" not in snippet and "header_up Origin" not in snippet, (
        "Hermes validates Host and Origin against its public URL; the edge must pass them through")
    users = [port for port, upstream in SERVICE_PORTS.items()
             if f"import self_authenticating_service {upstream}" in _site_block(caddyfile_text, port)]
    assert users == SELF_AUTHENTICATING_PORTS, f"only Hermes and Immich may skip the SSO gate, found {users}"

    # The gateway in the agent container serves the Webapp.
    agent = yaml.safe_load((REPO_ROOT / "services" / "hermes" / "agent.yaml").read_text(encoding="utf-8"))
    env = agent["environment"]
    assert env["HERMES_DASHBOARD_OIDC_ISSUER"] == "https://accounts.google.com"
    assert env["ORDO_HERMES_WEBAPP_PUBLIC_URL"] == "${HERMES_DASHBOARD_ENABLED:+https://hermes.${CADDY_TAILNET_DOMAIN}}"
    assert env["HERMES_DASHBOARD_OIDC_CLIENT_ID"] == "${HERMES_DASHBOARD_OIDC_CLIENT_ID:-}"
    assert "HERMES_DASHBOARD_OIDC_CLIENT_SECRET" in agent["secret_files"]
    plugin = yaml.safe_load((REPO_ROOT / "services" / "hermes-dashboard" / "plugin.yaml").read_text(encoding="utf-8"))
    assert {"HERMES_DASHBOARD_OIDC_CLIENT_ID", "HERMES_DASHBOARD_OIDC_CLIENT_SECRET"} <= set(plugin["secrets"])

    # Immich: the tracked config template its server starts from.
    immich = json.loads((REPO_ROOT / "services" / "immich" / "immich-config.json").read_text(encoding="utf-8"))
    assert immich["oauth"]["autoRegister"] is False, "Google sign-in must not create Immich accounts"
    assert immich["oauth"]["issuerUrl"] == "https://accounts.google.com"


# The upstream commit HERMES_FILE_ROUTES was read from: the one services/hermes/Dockerfile pins.
HERMES_FILE_ROUTES_READ_FROM = "364f6582025d4c9c85690e1030924699f175b02d"

# Every route of the pinned agent image's Webapp that reads, lists or changes files at a path the
# caller names. Read from upstream's source inside the pinned image (/opt/hermes/hermes_cli):
# web_routers/files.py, web_routers/report_export.py (since 1.0.5) and web_routers/git.py, which hold
# every caller of the two path boundaries in web_server_files.py, `_hosted_fs_read_guard` (preview,
# export and git reads) and
# `_resolve_managed_path` (the file manager), and of `_fs_path`, which resolves a path with no
# boundary at all (most git routes).
#
# RE-DERIVE THIS LIST WHENEVER THE AGENT IMAGE PIN CHANGES (the test below fails until you do):
#   docker run --rm --network none --entrypoint sh <the image services/hermes/Dockerfile pins> -c \
#     'cd /opt/hermes/hermes_cli && grep -rlE "_hosted_fs_read_guard|_resolve_managed_path|_fs_path" \
#      --include=*.py . && grep -nE "@router\.(get|head|post|put|patch|delete)" web_routers/files.py web_routers/report_export.py web_routers/git.py'
# A file that is not files.py, report_export.py, git.py or web_server_files.py in the first list, or a route outside
# /api/fs/, /api/files and /api/git/ that takes a path, is a new family: log it in the Caddyfile.
HERMES_FILE_ROUTES = (
    # Reads through `_hosted_fs_read_guard`: content, listings and metadata.
    "/api/fs/list",
    "/api/fs/read-text",
    "/api/fs/read-data-url",
    "/api/fs/stat",
    "/api/fs/download",
    "/api/files/ticket",                # mints the download ticket; the guard runs when it is minted
    "/api/fs/export-report/preflight",  # which export formats a previewed report can be written in
    "/api/git/file-diff",
    "/api/git/review/diff",
    "/api/git/review/commit-context",
    # Reads through `_resolve_managed_path`.
    "/api/files",                       # GET lists a directory, DELETE removes a file
    "/api/files/read",
    "/api/files/download",
    "/api/files/stream",
    # Writes through either boundary.
    "/api/fs/write-text",
    "/api/fs/rename",
    "/api/files/upload",
    "/api/files/upload-stream",
    "/api/files/mkdir",
    "/api/fs/export-report",            # writes a `<stem>-export` folder beside the report it read
    # A path with no read boundary: file names and repository state of any directory.
    "/api/fs/git-root",
    "/api/git/status",
    "/api/git/review/list",
    "/api/git/worktrees",
    "/api/git/branches",
    "/api/git/review/stage",
    "/api/git/review/revert",
    "/api/git/review/commit",
)


def _hermes_site_logs(caddyfile_text: str, path: str) -> bool:
    """Whether the Hermes site writes an access-log line for `path`, read from the site itself:
    one `not path` matcher names the logged routes and `log_skip` skips everything else."""
    site = _site_block(caddyfile_text, "8447")
    matchers = re.findall(r"^\s*@(\w+) not path (.+)$", site, flags=re.MULTILINE)
    assert len(matchers) == 1, "the Hermes site must name its logged routes in one `not path` matcher"
    name, patterns = matchers[0]
    assert re.findall(r"^\s*log_skip (.*)$", site, flags=re.MULTILINE) == [f"@{name}"], (
        "the Hermes site must skip the log for exactly the routes outside that matcher")
    return _path_matches(patterns, path)


def test_the_hermes_file_route_list_was_read_from_the_pinned_agent_image() -> None:
    """HERMES_FILE_ROUTES is upstream's, and upstream adds file routes between releases (the git
    diff routes returned file content unlogged). A new pin means the list is re-derived."""
    dockerfile = (REPO_ROOT / "services" / "hermes" / "Dockerfile").read_text(encoding="utf-8")
    pinned = re.search(r"^ARG HERMES_PINNED_SHA=([0-9a-f]{40})$", dockerfile, flags=re.MULTILINE)
    assert pinned, "services/hermes/Dockerfile no longer declares HERMES_PINNED_SHA"
    assert pinned.group(1) == HERMES_FILE_ROUTES_READ_FROM, (
        "the agent image pin changed: re-derive HERMES_FILE_ROUTES from the new image (the comment "
        "above it says how), log any new family in the Caddyfile, then set "
        "HERMES_FILE_ROUTES_READ_FROM to the new HERMES_PINNED_SHA")


@pytest.mark.parametrize("path", HERMES_FILE_ROUTES)
def test_the_hermes_site_logs_every_upstream_file_route(caddyfile_text: str, path: str) -> None:
    """A file route the edge does not log is a read with no record of it."""
    assert _hermes_site_logs(caddyfile_text, path), f"{path} is not logged"


@pytest.mark.parametrize("path", [
    "/",
    "/api/status",
    "/api/ws",
    "/api/pty",
    "/api/media",
    "/api/filesystem",
    "/api/gitx/status",
    "/assets/index.js",
])
def test_the_hermes_site_logs_nothing_but_the_file_route_families(caddyfile_text: str, path: str) -> None:
    """The log is the file routes' record, not an access log of the whole Webapp: chat, status
    polls and assets would bury it."""
    assert not _hermes_site_logs(caddyfile_text, path), f"{path} is logged"


def test_the_hermes_site_log_carries_nothing_that_grants_access(caddyfile_text: str) -> None:
    """The line must not carry a credential: the log goes to stdout and on to the log store."""
    site = _site_block(caddyfile_text, "8447")
    assert re.search(r"log \{\s+output stdout", site), "the Hermes site has no access log"
    query = re.search(r"request>uri query \{([^}]*)\}", site)
    assert query, "the logged URI is not filtered"
    assert "replace token REDACTED" in query.group(1), "the session token in the query is logged"
    assert "replace ticket REDACTED" in query.group(1), "the download ticket in the query is logged"
    assert "request>headers>X-Hermes-Session-Token delete" in site, "the session token header is logged"


def test_every_other_log_line_drops_the_request_query_and_headers(caddyfile_text: str) -> None:
    """A site's `log` filter covers that site's access lines only. The line Caddy writes when it
    cannot serve a request (an upstream that is down: a 502) goes through the default logger with
    the request in it, and Caddy redacts only Authorization, Cookie, Set-Cookie and
    Proxy-Authorization there: the query string and every other header are written as sent. The
    default logger therefore drops the query and all request headers, for every site.
    tests/test_edge_log_redaction.py runs the pinned Caddy and reads the lines it writes."""
    global_options = _block_after(caddyfile_text, "{")
    assert caddyfile_text.lstrip().startswith("{"), "the Caddyfile no longer opens with its global options"
    assert "log default {" in global_options, "the default logger is not configured: it writes requests as sent"
    default_log = _block_after(global_options, "log default {")
    assert re.search(r"format filter \{\s+wrap json\s+fields \{", default_log), (
        "the default logger no longer filters its lines")
    fields = _block_after(default_log, "fields {")
    assert re.search(r"^\s*request>uri regexp \\\?\.\* \?REDACTED\s*$", fields, flags=re.MULTILINE), (
        "the default logger writes the request's query string")
    assert re.search(r"^\s*request>headers delete\s*$", fields, flags=re.MULTILINE), (
        "the default logger writes the request's headers")
    # A second logger would need its own filter: the Hermes site's access log is the only other one.
    assert len(re.findall(r"^\s*log (?:\w+ )?\{", caddyfile_text, flags=re.MULTILINE)) == 2, (
        "a new `log` block writes through its own logger: give it a filter, then count it here")
