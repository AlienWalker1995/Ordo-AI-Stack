# Hermes Agent (Docker-mode)

Hermes is the stack's assistant-agent layer and the default agent. The stack models an agent as a **data manifest** ([`../services/hermes/agent.yaml`](../services/hermes/agent.yaml)) that the renderer wires into a single `agent` compose service; the agent contract (chat via model-gateway, tools via the model-gateway `/mcp` endpoint, GPU via the ops-controller `/jobs` scheduler, `.env` read-only) is in [`agents.md`](agents.md). The image builds from `services/hermes/` via `ordo build agent` and is selected by `agent: hermes` in `ordo.yaml`.

[Hermes Agent](https://github.com/NousResearch/hermes-agent) is the stack's assistant-agent layer. It runs as one compose service, `agent`, that comes up with the rest of the stack. Inside it, upstream's s6 supervisor runs the gateways (`gateway-<profile>`: Discord / Telegram messaging, cron). With the `hermes-dashboard` plugin on, the gateway itself also serves the Webapp on its own listener: the web UI and the backend every Hermes desktop app connects to (port 9119, published by Caddy at `https://${CADDY_TAILNET_HOSTNAME}:8447/` with Hermes's own Google OIDC sign-in, served at its origin root).

## Running

Bring up the whole stack from the repo root (there is no committed root `docker-compose.yml` - the stack is rendered, not hand-run):

```bash
python -m ordo.cli render --out out   # renders ordo.yaml -> out/{.env,docker-compose.yml,secrets.env.example,…}
ordo up --all                          # refuses while a GPU lease holds the card
```

That's it. Hermes starts automatically, waits for model-gateway / model-gateway-keys / dashboard to be healthy, then registers messaging platforms (if configured) and serves the web UI.

Web UI: `https://${CADDY_TAILNET_HOSTNAME}:8447/` (Hermes's own Google OIDC sign-in, its own dedicated Caddy port, served at the origin root - see [docs/runbooks/auth.md](runbooks/auth.md)). The old `https://${CADDY_TAILNET_HOSTNAME}/hermes*` URL still works - Caddy's `:443` front door 302s it to `:8447/`.
Logs: `docker compose -p ordo logs -f agent` (each gateway also logs to `/opt/data/logs/gateways/<profile>/`)
Restart (also picks up changed env or secrets), from the repo root: `ordo recreate agent`
Stop only Hermes: `docker compose -p ordo stop agent`

(All `docker compose` commands below assume you're in `out/`, the rendered output directory, with `-p ordo`.)

## State

All persistent state (the "brain") lives in the **`hermes-home` named volume**, mounted at
`/opt/data` (upstream's `HERMES_HOME`), and again at `/home/hermes/.hermes` and
`/workspace/data/hermes`, the absolute paths the brain's own skills and jobs use; all three are one store. It moved off the `data/hermes/` host bind 2026-08-05
(#143) after a Windows-side write flipped the 9p-synthesized permissions and silently
killed cron for 22h - the volume removes that failure mode.

| Path (inside the volume) | Contents |
|---|---|
| `config.yaml` | Hermes config (endpoints, Discord behavior, skills preferences) |
| `state.db`, `sessions/` | Conversation history (SQLite, FTS5-indexed) |
| `memories/` | `MEMORY.md` and `USER.md`, loaded into every turn (24,000-char cap each) |
| `profiles/<name>/` | Extra agent profiles, each a complete home of its own (see Profiles) |
| `skills/` | Installed and auto-generated skills |
| `cron/` | Scheduled jobs |
| `logs/` | Hermes's own log files (separate from `docker compose logs`) |

Edit brain files via `docker exec ordo-agent-1 /command/s6-setuidgid hermes …` (or the
`\\wsl$\docker-desktop\...\volumes\ordo_hermes-home\_data` path from Windows). To start
from a clean slate, from the repo root: `ordo down`, `docker volume rm ordo_hermes-home`,
`ordo up --all`.

## Discord setup

Same flow as before - the env vars move into the container via the rendered `out/docker-compose.yml`, not into a host-side `.env` Hermes reads.

### One-time Discord Developer Portal setup

1. Open <https://discord.com/developers/applications>, create an application.
2. **Bot → Token:** click *Reset Token*, copy. This becomes `DISCORD_BOT_TOKEN`.
3. **Bot → Privileged Gateway Intents:** enable **Message Content Intent** (required - without this the bot receives empty message text) and **Server Members Intent**.
4. **OAuth2 → URL Generator:** scopes `bot` + `applications.commands`; permissions `274878286912` (View Channels, Send Messages, Read Message History, Embed Links, Attach Files, Send Messages in Threads, Add Reactions). Copy the URL; use it to invite the bot to your server.
5. Discord → Settings → Advanced → enable **Developer Mode**. Right-click your own username → *Copy User ID*. This becomes `DISCORD_ALLOWED_USERS`.

### Config entries

There is no root `.env` - Hermes' non-secret Discord vars are set under `site:` in `ordo.yaml` (template `ordo.example.yaml`), which flows verbatim into the rendered `out/.env`:

```yaml
site:
  DISCORD_ALLOWED_USERS: <your-user-id-from-step-5>
  DISCORD_REQUIRE_MENTION: false
```

The Discord bot token is a file-based secret (`/run/secrets/discord_bot_token`, per `services/hermes/agent.yaml`'s `secret_files` entry): its value is the `DISCORD_BOT_TOKEN` key in the secret store, and `ordo secrets materialize` writes it to `out/secrets/discord_bot_token`, which the render bind-mounts read-only. Set it with `ordo secrets set DISCORD_BOT_TOKEN --from-stdin`, then `ordo recreate agent` (see [secrets runbook](runbooks/secrets.md)).

After editing `ordo.yaml`:

```bash
python -m ordo.cli render --out out   # re-render
ordo recreate agent                   # recreate with new env
```

### Verifying

```bash
docker compose -p ordo logs --tail=50 agent | grep -i discord
```

Expected: `[Discord] Connected as <botname>#<discriminator>`. If the bot appears in Discord as offline, check the Message Content Intent - that's the #1 cause.

## Configuration endpoints (seeded automatically)

The image's boot hook (`services/hermes/ordo-init.sh`, run by upstream's s6 boot as `/etc/cont-init.d/50-ordo`) seeds `config.yaml` inside the `ordo_hermes-home` volume (`/opt/data/config.yaml`) on every start through `hermes config set`, so the Docker-network endpoints are correct:

```yaml
providers:
  ordo:                    # the stack's gateway as a named provider: the model picker lists its /v1/models
    base_url: http://model-gateway:11435/v1
    api_key: <LITELLM_KEY_HERMES>
model:
  provider: custom:ordo
  default: local-chat
mcp_servers:
  gateway:
    url: http://model-gateway:11435/mcp
    headers:
      Authorization: Bearer <LITELLM_KEY_HERMES>
```

It also sets the per-turn budgets, every `auxiliary.<task>.provider` except compression to `main`, and the provider timeouts (see `ordo-init.sh`). In the default home and every profile it sets `auxiliary.compression.provider` to `auto` and removes `auxiliary.compression.context_length`, so the summariser is the chat's current model and the compaction threshold follows that model's window, including after a mid-chat model switch. On a home's first start it also hides reasoning and interim assistant updates from replies, once (marker `.ordo-response-display-seeded-v1`), so later display changes stick. Any other keys you add manually (skills, memory providers, display preferences) are preserved across restarts.

Some settings are not in the volume: the image carries them as Hermes's managed config ([`services/hermes/managed-config.yaml`](../services/hermes/managed-config.yaml), installed as `/etc/hermes/config.yaml`). Hermes lays that file over the `config.yaml` of every home, profiles included (one created while the container runs too), and only root can change it: `hermes config set` on any of these keys is refused, and a value a home's own `config.yaml` holds for one (`hermes plugins auto-update on` writes one) has no effect.

| Key | Value | Why |
|---|---|---|
| `agent.disabled_toolsets` | `[connections]` | Every MCP server goes through the model gateway. The `connections` toolset's one tool, `manage_connections`, installs a plain MCP server into a home's `mcp_servers` once a person in the chat approves it (and links hosted connector accounts). With the toolset off the agent is not offered the tool and a call to it is refused. The agent's shell can still edit its own `config.yaml` or run `hermes mcp add`, which no setting can stop; the gateway-only rule covers that path. Lists are not merged: this list replaces a home's own `agent.disabled_toolsets`, so another toolset to switch off is added here. |
| `plugins.auto_apply` | `false` | Since Hermes 1.0.4 the gateway applies plugin updates unattended by default. Every version in this stack is pinned in the repo, so a plugin changes when the image does. The daily check still runs and only reports. |
| `security.require_https_downloads` | `true` | Hermes's package manager otherwise accepts a plain-http npm mirror. |
| `hooks.pre_tool_call` | the guard hook, `fail_closed` | [`services/hermes/hermes_guard.py`](../services/hermes/hermes_guard.py) runs before every `terminal`, `execute_code`, `write_file` and `patch` call. It refuses changing any file named `SOUL.md` or the hook allowlist, acting on the agent's own gateway, `sudo` and `docker exec` as root, and commits or pushes in the deploy checkout, on the `main`/`master` of a repository with a remote, or in a checkout the call does not name. Each refusal tells the agent what to do instead. A guard that crashes or times out refuses the call. It catches mistakes, not a determined agent: the shell can always phrase an action in a way it does not recognise. |
| `hooks_auto_accept` | `true` | Registers the guard in every home without a per-home approval that the agent could revoke. It also accepts hooks a home declares itself; those run with the agent's own rights, so this grants nothing new. |

To change one, edit the file and `ordo apply`. Hermes cannot update itself in this image either: `hermes update` and the Webapp's update button are refused because the image carries upstream's provenance marker (`/etc/hermes/image-provenance.json`), and the update channel setting does not apply to it.

## Execute-don't-propose behavior

The image seeds an opinionated `SOUL.md` on first run that pushes the agent toward Claude Code-style behavior: execute via tools, never return a plan for approval, only stop when the work is verifiably done. It is ordinary configuration: edit `SOUL.md` from the host to change it. The agent cannot change it itself (the guard hook refuses), and vault federation syncs only the memory files, so a vault note never becomes a second way to edit a soul.

First-run seeding is gated by `/opt/data/.ordo-push-through-seeded` (named after a retired plugin). After that sentinel exists, the boot hook never re-seeds, so your `SOUL.md` edits stick.

To replace your existing `SOUL.md` with the shipped opinionated default (one-liner - also reuses the seed inside the image):

```bash
docker compose -p ordo exec agent sh -c "cp /opt/ordo-seed/SOUL.md /opt/data/SOUL.md"
```

The seeded `SOUL.md` routes container work through the `ops-router` tools. Its own containers go through a guarded Docker socket; see [`runbooks/bounded-hermes.md`](runbooks/bounded-hermes.md) for the privilege model.

## Claude Code as a sub-agent

The image ships the Claude Code CLI (pinned in `services/hermes/Dockerfile`) and upstream's bundled
`claude-code` skill with this stack's notes spliced in (`services/hermes/skill-overlays/claude-code/`),
so Hermes can hand a coding task to `claude -p` and review the result. It runs on the operator's Claude
subscription, the official client, not an API key.

1. On a machine with a browser and Claude Code installed: `claude setup-token` (prints a long-lived token).
2. On the host: `ordo secrets set CLAUDE_CODE_OAUTH_TOKEN --from-stdin`, paste it, then `ordo apply`.

Only `/usr/local/bin/claude` (the wrapper, `services/hermes/claude-code`) reads the token, per call, from
its file secret; it is never in the agent's environment. Without it, `claude` exits 78 and prints these
steps. Claude Code's settings and sessions live in `/opt/data/claude-code`. Its managed settings (`/etc/claude-code/managed-settings.json`, from `services/hermes/claude-code-managed-settings.json`) pin every run to the subscription at Anthropic, even one that skips the wrapper. Bump the CLI by changing
`CLAUDE_CODE_VERSION` in the Dockerfile.

## Acting on GitHub as an app

Hermes can act on GitHub as the operator's GitHub App instead of as the operator. The app has its own
`<app-name>[bot]` identity, so it can approve a pull request the operator opened (GitHub never lets an
author approve their own PR), its reviews and merges are labelled as the app's, and it holds only the
permissions it was installed with.

1. github.com/settings/apps/new: a name, any homepage URL, **Webhook: Active** unchecked. Repository
   permissions: Contents *Read and write*, Pull requests *Read and write*, Checks *Read*, Commit
   statuses *Read*. *Only on this account*, then Create.
2. On the app's page, note the **App ID**, then *Generate a private key* (a `.pem` downloads).
   *Install App* on the repositories it should act on.
3. On the host (the store holds one line per value, so the key goes in base64-encoded):
   ```bash
   ordo secrets set GITHUB_APP_ID --from-stdin          # paste the App ID, then Ctrl-D
   base64 -w0 <app>.private-key.pem | ordo secrets set GITHUB_APP_PRIVATE_KEY --from-stdin
   ordo apply
   ```

Inside the agent, `github-app-token <owner/repo>` prints a one-hour token scoped to that one repository
(`GH_TOKEN=$(github-app-token owner/repo) ...`). It reads the two file secrets per call, never from
the environment, and without them exits 78 with these steps.

## Codex as a sub-agent

The same for OpenAI's Codex CLI (`CODEX_VERSION`) and upstream's `codex` skill
(`services/hermes/skill-overlays/codex/`), on the operator's ChatGPT subscription. ChatGPT's sign-in
refreshes its own tokens, so it is not a secret in the store: sign in once, from the host:

```
docker exec -it --user hermes ordo-agent-1 codex login --device-auth
```

Open the printed link in any browser and enter the code. The sign-in lands in `/opt/data/codex` (the
brain volume, which the dashboard shares; the brain backup skips it). Until then `codex` exits 78 with
that command. The wrapper (`services/hermes/codex`) drops any `OPENAI_API_KEY` so a run always uses the
subscription, and the image's admin-managed config (`/etc/codex/managed_config.toml`, from
`services/hermes/codex-managed-config.toml`) backs that up for any run that skips the wrapper: it forces
the ChatGPT sign-in and turns off Codex's shell snapshots, which would otherwise record the shell
environment, tokens included. Sign out with the same `docker exec` and `codex logout`.

## Desktop app and Chat tab sessions

The gateway's Webapp runs the agent sessions of its Chat tab and of every Hermes desktop app. The
gateway in the `agent` container serves it on its own listener when the `hermes-dashboard` plugin is
on (the boot hook sets Hermes's `webapp:` config; upstream's separate `hermes dashboard` service was
deprecated in Hermes 1.0 and is no longer started). So:

- A session has the same tools from the desktop app as from Discord: guarded Docker, `/c/dev`,
  `/workspace/data`, Claude Code and Codex.
- The desktop app's gateway controls (status, start, stop, restart, per-profile gateways, logs) act on
  the real gateways through s6. Restarting a gateway from there is safe; `ordo recreate agent` restarts
  the whole container, Webapp included, so check Hermes is idle first.
- Files: the Webapp reads, downloads and browses one directory, by default the Hermes home
  (`/opt/data`). A file the agent wrote elsewhere (`/c/dev`, `/workspace/data`, `/tmp`) answers 403
  when a chat links it. To widen it, set upstream's `HERMES_DASHBOARD_FILES_ROOT` under `site:` in
  `out/ordo.yaml` and `ordo apply`. It takes one directory, and `/` is the only one that holds every
  path the agent works in. At `/`, a signed-in Webapp user can read and write whatever the agent's
  user can, without asking the agent:
  - the gateway's own environment (`/proc/self/environ`, `/run/s6/container_environment`) and the
    secret files under `/run/secrets`: the agent's keys and tokens. Nothing can hide these from the
    process that serves the Webapp;
  - everything under the code mirror (`/c/dev`), which on a default layout includes `out/secrets`;
  - the guarded Docker socket.
  Upstream still refuses credential file names (`.env`, `auth.json`) and credential folders
  (`.ssh`, `.aws`, ...). A signed-in user can already get all of this by asking the agent, so the
  setting removes a step, not a wall: sign-in is the control. Leave it unset unless every Webapp
  user is trusted with all of it.
- File route log: the edge writes one line (client address, method, URI, status) for every request
  to the Webapp's file route families: `/api/fs/*` (browse, preview, download, save, rename),
  `/api/files` and `/api/files/*` (the file manager) and `/api/git/*` (status, diffs and the review
  pane, which return file content and file names). Read it with `docker compose -p ordo logs caddy`.
  What it does not record:
  - the file a save, an upload, a rename, a delete or a git write acted on. Those routes take the
    path in the request body, which is never logged, so the line shows only that the route was
    called. A read (`GET`) carries its path in the query, so the line shows what was read;
  - who signed in. The session cookie, the session token and the download ticket are removed from
    the line, so the caller is a client address;
  - anything outside those families: files the agent reads in a chat or a shell reads in the
    Webapp's terminal (both run over WebSockets), and images served by `/api/media` from the Hermes
    home.

  So it is a record of the file routes, not of every file read through the Webapp. The families
  are pinned to the routes of the pinned agent image by `tests/test_caddyfile_invariants.py`.

  What is redacted in which line of `docker compose -p ordo logs caddy`:

  | Line | Written for | Query string | Request headers |
  |---|---|---|---|
  | File route log (`http.log.access.*`) | every request to the file route families | kept, with the values of `token` and `ticket` replaced by `REDACTED` | kept, without `X-Hermes-Session-Token`; `Cookie` and `Authorization` read `REDACTED` |
  | Error line (`http.log.error*`) | any request, on any site of the edge, that an upstream could not answer (a 502 while the agent restarts, for example) | replaced by `?REDACTED` | none |

  The error line used to carry the request as sent. Caddy redacts `Authorization`, `Cookie`,
  `Set-Cookie` and `Proxy-Authorization` on its own and nothing else, and the file route log's
  filter applies to access lines only, so the session token (as a query value and as a header) and
  the download ticket were written whenever the agent was unreachable. The edge's default logger
  now drops the query string and every request header from every line it writes
  (`auth/caddy/Caddyfile`, global options); `tests/test_edge_log_redaction.py` runs the pinned
  Caddy against an unreachable upstream and reads its log.
- Sign-in: Google, through Hermes's bundled OIDC provider (setup: [runbooks/auth.md](runbooks/auth.md)).
  Only `/api/status` answers without signing in. The stack dashboard's Hermes card probes it through Caddy (`edge_check`), so the card goes red when the site does.

## Profiles (more than one bot)

`hermes profile create <name>` adds a profile under `/opt/data/profiles/<name>/`: its own `SOUL.md`, memory, skills and sessions. One gateway serves every profile (upstream's multiplexer); do not run a second gateway per profile. A profile created while the gateway runs is served after the next restart (`ordo recreate agent`, or restart `gateway-default` inside the container); `/opt/data/gateway_state.json` lists `served_profiles`.

- **Route a channel to a profile** in the default `config.yaml`:
  ```yaml
  gateway:
    profile_routes:
    - name: <name>-channel
      platform: discord
      chat_id: "<channel id>"
      profile: <name>
  ```
  The boot hook only sets individual keys, so routes survive restarts and recreates.
- **Trim the clone.** A new profile copies the default's `MEMORY.md` and `.env`; cut both to what that profile needs and give it its own `SOUL.md`.

## Updating Hermes

The image is upstream's published `nousresearch/hermes-agent` plus this stack's layer, and it never modifies Hermes: stack behavior is configuration in the boot hook and the managed config, the `ops-router` and `vision-preview` plugins, the `comfyui` image_gen backend, the repo-owned ComfyUI skill notes and the seed `SOUL.md`. The base is pinned by digest in `services/hermes/Dockerfile`, next to `HERMES_PINNED_SHA` (the upstream commit that digest was built from; the build fails if they disagree). To upgrade:

1. `docker buildx imagetools inspect nousresearch/hermes-agent:v<release>` for the new digest (upstream publishes a tag per release); pull it and read `revision` from `/etc/hermes/image-provenance.json`.
2. Replace the tag, the digest and `HERMES_PINNED_SHA` together in `services/hermes/Dockerfile`, and commit. `tests/test_caddyfile_invariants.py` fails until the Webapp's file routes are read again from the new image (the comment above `HERMES_FILE_ROUTES` says how), so a file route upstream added is logged at the edge.
3. Read the release's new settings and changed defaults (`hermes_cli/config_defaults.py` between the two tags). One that updates, installs or downloads something unasked is turned off in `services/hermes/managed-config.yaml`.
4. `ordo backup --only agent`, then `ordo apply` from the repo root (it builds the image, renders and recreates `agent`).

Upstream migrates `config.yaml` on the first boot of a new release and logs each change; read `docker logs ordo-agent-1` after an upgrade.

## Troubleshooting

**Service is `unhealthy`:**

```bash
docker compose -p ordo logs agent | tail -50
docker exec ordo-agent-1 /command/s6-svstat /run/service/gateway-default
```

**Web UI returns 502 / connection refused at `:8447`:**
- Check the gateway is serving the Webapp: `docker exec ordo-agent-1 curl -s localhost:9119/api/status`.
- Check the Webapp is configured: `docker exec ordo-agent-1 printenv ORDO_HERMES_WEBAPP_PUBLIC_URL` (empty means the `hermes-dashboard` plugin is off) and `docker exec --user hermes ordo-agent-1 hermes config get webapp.enabled` (the boot hook sets it to `true`).
- Check Caddy logs for routing errors on the `:8447` site block: `docker compose -p ordo logs caddy | grep -i hermes`.

**Discord bot shows online but doesn't reply:**
- Message Content Intent disabled in Developer Portal.

**Clean restart (throws away all sessions + skills):** see the clean-slate steps under State.

