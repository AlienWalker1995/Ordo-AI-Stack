# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| main    | :white_check_mark: |

This project follows a rolling release model. The `main` branch is supported.

## Reporting a Vulnerability

If you discover a security vulnerability, report it privately:

1. Open this repository's **Security** tab and choose **Report a vulnerability** (private vulnerability reporting is enabled).
2. **Do not** open a public issue or pull request for it.
3. Include:
   - Description of the vulnerability
   - Steps to reproduce
   - Potential impact
   - Suggested fix (if any)

We will acknowledge receipt and aim to respond within a reasonable timeframe.

## Security Considerations

> **Secrets (production, since the 2026-07-09 cutover):** operator secret **values** live in one SOPS (age) file in a private repo (`site: SECRETS_SOURCE`) and are materialized into a gitignored **`out/secrets.env`** by `ordo secrets materialize` (a fresh local install without one keeps `out/secrets.env` as the store), kept **separate from derived config** (`.env` stays config-only). No service loads it as an `env_file`: each service declares the secret names it reads, and compose interpolates just those from `--env-file secrets.env`. Verify with `ordo preflight --secrets out/secrets.env`. **Never commit `out/secrets.env`** (nor the operator-real `ordo.yaml`, which carries host paths + tailnet identity). See `docs/runbooks/secrets.md`. The `.env` / `runtime/.env` notes below describe the legacy V1 secret flow.

### Authentication

- **Open WebUI:** The default `WEBUI_AUTH=False` disables login. This is intended for **local/single-user** use only. If you expose the stack to a network (e.g., via port forwarding or LAN access), **enable authentication** by setting `WEBUI_AUTH=True` in the environment.
- **Dashboard:** With the edge on it publishes no host port (with the edge off, only `127.0.0.1:8444`); operators reach it through the Caddy edge (oauth2-proxy + Google SSO) at `${CADDY_TAILNET_HOSTNAME}:8444`. Because it forwards actions to ops-controller with its own token, every state-changing route and everything under `/api/ops/` and `/api/orchestration/` (except `/readiness`) needs a principal: the SSO identity Caddy sets (`X-Forwarded-Email`, trusted only when the TCP peer is `caddy`, which strips client-supplied identity headers) or `Authorization: Bearer <OPS_CONTROLLER_TOKEN>` for internal callers. Health and read-only views stay open. **ops-controller:** Its port is never exposed; it is reachable only on the internal `ordo-net` network, and every call except the health probe must carry `Authorization: Bearer <OPS_CONTROLLER_TOKEN>` (checked in constant time in `ordo/control/api.py`). It refuses to start without the token, and rejected calls are logged with the caller's address, never the presented credential.

### Network Binding

With the edge on, only Caddy publishes host ports - **eight** in the port-per-service model (2026-07-24) with the opt-in `immich` plugin enabled, seven without it: `:443` (front door - landing page, `/oauth2` Google callback, `/llm/*` and `/mcp` APIs, and 302s from every legacy subpath) plus one dedicated port per UI service (`:8443` Open WebUI, `:8444` Dashboard + `/grafana/` embed, `:8446` ComfyUI, `:8447` Hermes, `:8449` LiteLLM admin UI, `:8450` Langfuse, and `:8451` Immich with that plugin), each SSO-gated except Hermes, which signs users in itself with Google OIDC ([runbooks/auth.md](docs/runbooks/auth.md)), and Immich, which has its own accounts and optional Google sign-in ([services/immich](services/immich/README.md#signing-in)), all bound to `CADDY_BIND`. The rendered compose's `${CADDY_BIND:?…}` failsafe rejects an **empty/unset** value (it does not police the address itself); the default guidance is the host's tailnet IP, and an operator may deliberately bind `0.0.0.0` to accept LAN exposure (with NAT/no-port-forward as the internet boundary). Binding the tailnet IP has a cost on Windows/Docker Desktop: Docker starts containers before Tailscale brings its interface up, so after a reboot the publish silently fails and `:443` refuses connections while every container reports healthy; `0.0.0.0` cannot race. The SSO-free `/llm/*` route is an allowlist: it proxies LiteLLM's API under `/llm/v1/` (every route there checks the key) and answers 404 for everything else the gateway serves (admin UI, swagger, key management, health details, metrics), which stays behind the SSO-gated `:8449`. With `0.0.0.0` the SSO-free routes (`/llm/*` and `/mcp` with their LiteLLM key, `/couchdb/*` with CouchDB auth) and the two self-authenticating ports (Hermes's own Google sign-in on `:8447`, Immich's own sign-in on `:8451`) are reachable from the LAN as well as the tailnet; each still requires its credential. One Google sign-in covers every SSO-gated port (all but Hermes's `:8447` and Immich's `:8451`) **and the clean per-service tailnet names** via a domain-scoped oauth2-proxy cookie (the OAuth callback stays on `:443`; the SSO gate's `rd=` carries `{host}` - portless - so a single wildcard `--whitelist-domain=.<domain>` + `--cookie-domain=.<domain>` in the edge plugin covers every SSO-gated port and every sidecar name) - that sign-in needs no Google OAuth redirect URI beyond the one `:443` callback. A service with a Google sign-in of its own needs its own redirect URIs registered: Immich's are added to the edge's Google client ([services/immich](services/immich/README.md#signing-in)). All other services publish no host ports and are reachable only over the internal `ordo-net` network, gated by the Caddy edge (oauth2-proxy + Google SSO).

**Opt-in public address for Immich (`site: IMMICH_PUBLIC_URL`, off by default).** The one deliberate path from the public internet into the stack. The stack still publishes no port for it: the operator runs an ingress of their own (a tunnel connector or reverse proxy attached to `ordo-net`) that forwards to `immich-server:2283`. Setting the key means, by the operator's choice:

- **What becomes reachable:** Immich's login page, its whole API and every share link. Nothing else in the stack is served through it, but the ingress container sits on `ordo-net` and can reach what any service there can, so it is part of the trusted base.
- **What protects it:** Google sign-in only. With the key set the plugin turns password login and passkeys off, keeps Google auto-registration off (only an account an admin created for that Google address signs in), and disables admin setup (`IMMICH_ALLOW_SETUP=false`). The configuration is a file, so none of this can be changed from Immich's admin UI, its API or its `immich-admin` commands. Without the Google client the service does not start, so it is never open and never locked out by a missing secret.
- **Residual risk:** a vulnerability in Immich is reachable before any sign-in, by anyone. Share links are public by design: whoever holds one sees that share, so give sensitive albums a password or an expiry date. A user's Google account is their key. The lock covers the whole instance (the private address too) and follows the key, not the ingress: remove the ingress before removing the key.
- **Practical:** keep the Immich pin current, expect request-size caps on public proxies (upload over the private address), and see [services/immich](services/immich/README.md#serving-it-on-a-public-address) for the steps, the redirect URIs and the recovery path when Google sign-in breaks.

### Secrets

- Notes sync uses two stack secrets, `COUCHDB_PASSWORD` (the CouchDB admin login every LiveSync device and `ordo notes-sync` use) and `LIVESYNC_E2EE_PASSPHRASE` (encrypts note content in CouchDB; the same value on every device). Both are minted into the secret store; CouchDB refuses anonymous requests from its first start.
- **Accepted exception:** `out/notes-sync/settings.json` holds `COUCHDB_PASSWORD` and `LIVESYNC_E2EE_PASSPHRASE` in clear text, outside `out/secrets.env`, because the LiveSync CLI reads them from its settings file and the daemon cannot run without it. It is a second copy of values already in `out/secrets.env`, in the same gitignored tree. `ordo notes-sync` restricts it to the operator (an NTFS ACL via `icacls` on Windows, mode 0600 elsewhere) before writing the secrets into it, and `ordo doctor` fails when anyone else can reach it. See `docs/runbooks/notes-sync.md`.
- `out/secrets.env` and `out/secrets/` are readable by the operator only: by mode on POSIX, and on Windows by an NTFS access control list naming the operator alone, because a new file there otherwise inherits its folder's entries for other accounts. Every `ordo` command that writes them sets this, and `ordo doctor` fails when one is reachable by anyone else ([runbooks/secrets.md](docs/runbooks/secrets.md)).
- **Accepted trade-off (`immich` plugin):** with the plugin enabled, the edge's Google OAuth client (`OAUTH2_PROXY_CLIENT_ID`, `OAUTH2_PROXY_CLIENT_SECRET`) is also delivered to `immich-server`, as read-only secret files, so Immich's own Google sign-in works without a second Google client to create and rotate. oauth2-proxy and the LiteLLM admin UI's Google login already read the same pair. `immich-server` is third-party software that runs as root and is reachable without the SSO gate, so the client secret is exposed if it is compromised: whoever holds the client ID and secret can act as the edge's OAuth client toward Google, and rotating the secret means rotating it for every service that shares it. The alternative is a dedicated Google client for Immich, which the plugin does not offer today.
- **Read-only MCP plugins (`cloudflare-mcp`, `google-workspace-mcp`, both opt-in):** each gives an agent a view of an outside account and must not be able to change it. Two locks hold that, and both are required: the gateway allowlist (`allowed_tools`, which LiteLLM applies to the tool list and to every call) and a credential that is itself read-only (a Cloudflare API token with read permissions only; a Google service account delegated `gmail.readonly` and `drive.readonly` only). With `cloudflare-mcp` enabled, `model-gateway` calls `https://mcp.cloudflare.com` with that token; with `google-workspace-mcp` enabled, the `mcp-google-workspace` container calls Google's APIs. What the agent reads there (mail, file content, log fields) is untrusted input.
- **Accepted trade-off (`google-workspace-mcp` plugin):** the service account key uses domain-wide delegation, so whoever holds it can read the mail and Drive files of every account in the domain for the two delegated scopes, although the server only signs in as the one configured account. The key is delivered to that one container as a read-only file; the container is third-party software with a route to the internet. Use a service account created for this alone ([services/google-workspace-mcp](services/google-workspace-mcp/README.md)).
- **Accepted risk (`bambu-printer-mcp` plugin, opt-in):** it lets an agent heat and move a physical machine, a Bambu Lab 3D printer on the local network. Enabling it means accepting these risks:
  - **Fire and mechanical risk.** An agent can set the nozzle and bed temperatures, start a print, home and move the axes, and load or unload filament while nobody is watching. A wrong or injected instruction can overheat material, crash the tool head into a part or the bed, or run a print that fails unattended. The printer's own firmware protections are the last line, and this project has not tested them.
  - **Raw G-code bypasses validation.** The `send_gcode` tool passes its input to the printer unchecked: it can exceed the configured temperature limits, switch off the firmware's travel limits and run any command the firmware accepts.
  - **Untrusted input drives it.** Whatever the agent reads (a web page, a file, a chat message) can try to steer these tools, and the printer's file names and status fields are themselves untrusted input to the agent.
  - **The printer loses the vendor's cloud.** It must run in LAN Only Mode with Developer Mode on, which removes the vendor's authorization of control requests: anything on the LAN that knows the access code can control it.

  The mitigations: it is off by default and `plugins: auto` never enables it; only keys granted the server see its tools; every numeric input is checked against the model's limits (which `site: BAMBU_MAX_NOZZLE_TEMP` and `BAMBU_MAX_BED_TEMP` can lower, never raise) and every enumeration and file name is checked; motion, filament and print-start tools are refused while a job is active; `site: BAMBU_ALLOWED_TOOLS` limits the server to the tools you name, so monitoring only, or everything except `send_gcode`, is one setting; every mutating tool reports what the printer confirmed, or fails; the access code is a file in that one container, sent only over a TLS connection verified against the printer's pinned certificate; the container runs as an unprivileged user and publishes no port. None of this makes unattended heating safe: do not leave a printer an agent can control unattended, and keep it clear of anything that burns ([services/bambu-printer-mcp](services/bambu-printer-mcp/README.md)).
- **`slicer-mcp` plugin (opt-in):** it runs a third-party slicer (a pinned Bambu Studio release, a large C++ desktop program) on model files an agent supplies, so treat every model file as untrusted input to that program: a file that exploits it runs code in the `mcp-slicer` container. What bounds that code: the container is on the internal MCP network like the other MCP servers (no route to the stack, the LAN or the internet), holds no secret, runs as uid 1000 with `no-new-privileges` and the CPU and memory limits every MCP server gets, and each slice runs under a time limit. It gets no lockdown beyond that: its root filesystem is writable and Docker's default capability set is not dropped (a non-root process under `no-new-privileges` holds none of them in effect). Two exposures remain: the files in the one host folder it shares with the agent and the printer plugin (`<DATA_PATH>/bambu-printer`), which a compromised slicer can read and replace, including a print file another plugin later sends to a printer; and the other MCP servers on the same internal network, which such code can call directly, without the gateway's key. The server's verification of a sliced file reads its G-code against the printable area and the temperatures; it is a check for slicing mistakes, not a safety guarantee for a print ([services/slicer-mcp](services/slicer-mcp/README.md)).
- **Never commit** `out/.env` or `out/secrets.env`. They are gitignored, along with the operator-real `ordo.yaml`.
- Start from `ordo init` (or `ordo.example.yaml`); `ordo render` produces `out/.env` and `out/docker-compose.yml`. Secret values go through `ordo secrets set KEY --from-stdin`, never a hand edit of `out/secrets.env`.
- API keys (OpenAI, Anthropic, etc.) and tokens live only in the secret store (materialized into `out/secrets.env`), never in this repository.
- **Never commit** `data/` - it is gitignored and contains user-specific runtime state (Hermes session data, Discord guild/user IDs, etc.). All secrets and setup-specific values belong in `data/` or `out/secrets.env`, not in shared code.

### Data

All runtime data is stored under `BASE_PATH/data/` via bind mounts. Ensure appropriate filesystem permissions and backups. The `data/` directory is gitignored and must remain untracked.

## Pre-deployment checklist

- [ ] `OPS_CONTROLLER_TOKEN` set (generate: `openssl rand -hex 32`)
- [ ] `out/.env` / `out/secrets.env` not committed (in `.gitignore`)
- [ ] Ops controller port (9000) not exposed to host/network
- [ ] Dashboard bound to localhost or Tailscale-only when multi-user

## Threat mitigations

| Threat | Check |
|--------|-------|
| docker.sock exposure | Only the control plane mounts it (`ops-controller`, guard-scoped to this project, and refusing to cycle the services running the request, plus the `agent`); the monitoring plugin's `docker-socket-proxy` is the only other holder: a GET/HEAD path allowlist of exactly the Docker API paths Alloy calls is what keeps it read-only (the `:ro` mount is defence in depth only, since a read-only bind of a socket still accepts writes through it), reachable only from Alloy on the plugin's private internal network (`-allowfrom=alloy`); MCP servers and the dashboard UI do not |
| Controller compromise | No host port; reachable only on `ordo-net`; every call but `/health` needs the `OPS_CONTROLLER_TOKEN` bearer token |
| MCP SSRF (egress-capable servers) | **Partial, not enforced on Docker Desktop.** `memory-vault` sits only on `ordo-mcp-net` (`internal: true`, no route out). `searxng`, `qdrant-rag`, `orchestration` and `comfyui-mcp` also join `ordo-net`, so they can reach every stack service, the LAN, the tailnet and the internet; `searxng`'s `web_url_read` fetches any URL a prompt names. The opt-in `google-workspace-mcp` joins it too, to call Google's APIs; its allowed tools take no URL. The opt-in `bambu-printer-mcp` joins it to reach the printer on the LAN; its tools take no host and no URL, and the only address it dials is `site: BAMBU_HOST`. `./scripts/ssrf-egress-block.sh` (iptables `DOCKER-USER` drops for RFC1918, 100.64/10, metadata; it also cuts `bambu-printer-mcp` off from a printer in those ranges) is a manual, Linux-engine-only step: nothing applies it at bring-up, and on Docker Desktop (Windows, macOS) the engine's iptables are out of reach, so `scripts/ssrf-egress-block.ps1` only prints advice. |
| Secret exfiltration (general) | Controller-only API keys; dashboard `/api/services` strips tokens from returned URLs |
| Unauthenticated admin | Dashboard reached only via the Caddy edge (oauth2-proxy + Google SSO); no host port |

## Audit

- [ ] Audit log path writable: `data/ops-controller/`

## Break-glass

1. **Reset OPS_CONTROLLER_TOKEN:** Generate new token, update `out/secrets.env`, then, outside a GPU lease and from the repo root, `ordo recreate ops-controller dashboard` plus every other service that sends it (`grep -n '${OPS_CONTROLLER_TOKEN' out/docker-compose.yml`). `ordo recreate` is lease-checked and `--no-deps`; a hand-assembled compose bring-up is neither
2. **Restore data:** Restore `data/` from a local backup
3. **Disable MCP tools:** Remove the `kind: mcp` plugins from `ordo.yaml`'s `plugins:` list, then `ordo render` and recreate `model-gateway`
4. **Safe mode:** Stop the `mcp-*` services and `agent`; use `inference-engine-gpu` + `open-webui` only
