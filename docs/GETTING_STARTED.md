# Getting Started

> ⚠️ **See [`operator-guide.md`](operator-guide.md) for the authoritative getting-started + operator doc.** Ordo is defined and operated entirely from the render substrate. A fresh install is two commands: `ordo init` (the wizard; accept its offer to render) and `ordo up --core` (or `--all`), which builds the stack's own images on first run. The workflow commands below assume you've rendered the stack once (`out/`) and run `ordo` from the repo root; `ordo up` builds any image it needs that is not built yet.

New here? Start with the [README](../README.md#requirements): it lists the requirements, how to run `ordo` after the installer, the smaller `ordo up --core` start, and what a local install publishes.

Quick paths to common workflows for a single homelab operator. A fresh install is local-only: the chat UI and the dashboard publish on `127.0.0.1:8443` / `:8444`, and no Caddy or oauth2-proxy is rendered. With remote access on (`ordo remote enable`, see [Tailscale + SSO front door](#tailscale--sso-front-door) below), Caddy is up on `${CADDY_TAILNET_HOSTNAME}`: `:443` is the landing page (plus `/oauth2`, `/llm/*`, `/mcp`, and 302s from legacy subpaths) and each UI service has its own port (`:8443` Open WebUI, `:8444` dashboard, `:8446` ComfyUI, `:8447` Hermes, `:8449` LiteLLM admin UI, `:8450` Langfuse, plus `:8451` Immich when the opt-in `immich` plugin is enabled), and you can sign in with a Google account on the allowlist (`site: SSO_ALLOWED_EMAILS` in `out/ordo.yaml`). One sign-in covers every port except Hermes's `:8447` and Immich's `:8451`, which sign users in themselves.

## Workflows

### I want to chat

1. Start: `ordo up --all`. It downloads the chat model the render picked into the `models-gguf` volume on the first run, checksum-verified (`ordo fetch <catalog-id>` fetches another catalog model; a model switch goes through the dashboard's Models page).
2. Open Open WebUI: `http://127.0.0.1:8443/` locally, or `https://${CADDY_TAILNET_HOSTNAME}:8443/` with remote access on.
3. The dashboard is at `http://127.0.0.1:8444/` locally. `ordo up` ends by printing a sign-in link for it (`http://127.0.0.1:8444/#sign-in=<token>`): open that link once to use the dashboard's actions ([runbooks/auth.md](runbooks/auth.md#local-mode-dashboard-sign-in-without-the-edge)).

`ordo up --core` starts the model, the gateway, the control plane, the dashboard and the agent, but not Open WebUI: use `--all` for the chat window.

No GPU required for chat (llama.cpp runs on CPU, slower but works).

### I want to generate images (LTX-2)

1. Render the stack (`python -m ordo render` from the repo root; hardware, including NVIDIA/AMD/Intel/CPU, is auto-detected), then `ordo up --all` (brings up every rendered profile, ComfyUI included)
2. Pull LTX-2 models via the dashboard (~60 GB, first run takes a while)
3. Open ComfyUI at `https://${CADDY_TAILNET_HOSTNAME}:8446/`. That address exists only with remote access on (`ordo remote enable`, see [Tailscale + SSO front door](#tailscale--sso-front-door)): `${CADDY_TAILNET_HOSTNAME}` is the name you give it there. A local-only install does not publish ComfyUI on this machine; only the chat UI and the dashboard are.

### Full stack

**Recommended:** follow the [`operator-guide.md`](operator-guide.md) bring-up (`ordo render` → `ordo up --all`): hardware auto-detection, model selection, and plugin gating all happen at render time. With remote access on, Caddy + oauth2-proxy come up alongside the AI services and front-door them automatically, each on its own SSO-gated port.

Alternatively, `ordo up --all` alone brings up the same services without re-rendering, if `out/` is already current.

**Hermes dashboard** (remote access only): `https://${CADDY_TAILNET_HOSTNAME}:8447/` (its own Google sign-in: [runbooks/auth.md](runbooks/auth.md)). See [hermes-agent.md](hermes-agent.md) for setup and Discord configuration.

### RAG (documents in chat)

Use local files as context in **Open WebUI** via Qdrant + the `rag-ingestion` service.

1. **Start the RAG profile** (adds Qdrant + `rag-ingestion`). `ordo up` downloads the embedding model (**EmbeddingGemma 2**) into the `models-gguf` volume that `inference-engine-embed` serves from the first time, checksum-verified (see [data.md: Model Pull](data.md#model-pull)):
   ```bash
   ordo up qdrant inference-engine-embed rag-ingestion
   ```
2. **Drop documents** under `data/rag-input/` (paths come from your `DATA_PATH` / `BASE_PATH`; default is `<repo>/data/rag-input/`). Supported types include `.txt`, `.md`, `.pdf`, and common code extensions - see `services/rag/ingest.py` for `SUPPORTED_EXTENSIONS`.
3. **Open WebUI** → enable RAG for chat (vector DB is already pointed at Qdrant in compose).
4. **Check status:** the dashboard Overview page (`GET /api/overview`, `knowledge.documents`); the collection name defaults to `documents` (`RAG_COLLECTION`).

Env knobs (optional): `EMBED_MODEL`, `RAG_COLLECTION`, `RAG_CHUNK_SIZE`, `RAG_CHUNK_OVERLAP` - set as `site:` keys in `ordo.yaml` (tracked template: [`ordo.example.yaml`](../ordo.example.yaml)) and re-render. The dashboard **RAG** section shows Qdrant collection point count when the stack can reach Qdrant. See `services/rag/README.md` for the full picture.

**Optional - [Agentic Design Patterns](https://github.com/Mathews-Tom/Agentic-Design-Patterns) (MIT book text):** clone or copy the `.md` tree into `data/rag-input/` (for example `git clone --depth 1 https://github.com/Mathews-Tom/Agentic-Design-Patterns.git data/rag-input/agentic-design-patterns`), then run the steps above so `rag-ingestion` can index it.

### Host tools (Cursor, CLI on the host machine)

`model-gateway` has no host port publish (core services publish nothing - see `ordo/render/compose.py`). Host and tailnet tools reach it through the Caddy front door at `/llm/`, which bypasses SSO for programmatic clients and instead requires the LiteLLM bearer key. The front door exists only with remote access on, so a local-only install has no address for this:

- Point Cursor or any OpenAI-compatible client at `https://${CADDY_TAILNET_HOSTNAME}/llm/v1` with `Authorization: Bearer ${LITELLM_MASTER_KEY}`.
- The route proxies the API under `/llm/v1/` only (chat, completions, embeddings, models, responses, Anthropic-format `messages`). Every other path answers 404, so a client whose base URL is `/llm` without `/v1` does not work. LiteLLM's admin UI, swagger and key management are reached through the SSO-gated admin port (see [Network Ports](configuration.md#network-ports)), never through this route.
- This works from the host and from any tailnet device - there is no `127.0.0.1:11435` shortcut. There is no `ordo.yaml` switch that publishes the port on the host: `overrides:` accepts only the llama.cpp tuning keys (anything else is a render error), and `model-gateway` is a core service with no manifest of its own: its container options are in the render code (`_model_gateway` in `ordo/render/compose.py`), changed through a reviewed pull request, which is not the shipped default.

## Tailscale + SSO front door

Single homelab operator with a small Google-account allowlist for friends / family / co-workers - that's the deployment model. Caddy is the only service that publishes host ports; every other service is reached through it, one dedicated port per UI (port-per-service model, since 2026-07-24 - each prebuilt SPA is served at the root it was compiled for, instead of being mounted under a subpath):

The port map is in [configuration.md's Network Ports](configuration.md#network-ports).

The edge (Caddy + oauth2-proxy) stays off until remote access is enabled. `ordo remote enable` is the one path: it writes the `site:` keys (`CADDY_BIND`, `CADDY_TAILNET_HOSTNAME`, `CADDY_TAILNET_DOMAIN`), the Google OAuth client pair and the email allowlist, renders, and offers the Tailscale cert under the file names Caddy loads.

1. Install Tailscale on the host running Ordo AI Stack and on each device that needs access.
2. Create the Google OAuth client per [docs/runbooks/auth.md](runbooks/auth.md). No new redirect URI is needed for the port model; the OAuth callback stays on `:443`.
3. From the repo root: `ordo remote enable` (hostname, bind address, OAuth client, allowlisted emails; accept the cert offer). For the bind address, the tailnet IPv4 from `tailscale ip -4` binds Caddy to that interface only; `0.0.0.0` is also a supported posture (binds all interfaces, still tailnet-dark since nothing else is published).
4. `ordo up --all`.
5. Browse to `https://${CADDY_TAILNET_HOSTNAME}/` from any tailnet device for the landing page, or go straight to a service's port (e.g. `https://${CADDY_TAILNET_HOSTNAME}:8443/` for Open WebUI). Caddy terminates TLS with the Tailscale-issued cert, oauth2-proxy enforces Google sign-in against the allowlist (`site: SSO_ALLOWED_EMAILS` in `out/ordo.yaml`), and one sign-in covers every port except Hermes (`:8447`), which has its own Google sign-in ([runbooks/auth.md](runbooks/auth.md)), and Immich (`:8451`, only with the opt-in `immich` plugin), which has its own accounts ([services/immich](../services/immich/README.md#signing-in)) - the SSO cookie is domain-scoped and the post-login redirect carries `{host}` (portless), so a single wildcard `--whitelist-domain=.<domain>` covers every port and clean sidecar name at once. Old subpath bookmarks (`/chat`, `/dash`, `/comfy`, `/hermes`, `/grafana`) still work - `:443` 302s them to the matching port.

Traffic between tailnet devices is WireGuard-encrypted; Caddy adds app-layer TLS for the Google OAuth flow and the SSO cookie. Open WebUI's own auth (`WEBUI_AUTH`) is off by default because the proxy already gates it; flip to `True` only if you want per-user workspaces inside Open WebUI on top of the shared SSO gate.

> The Tailscale front door above is **one of three swappable access layers** - the same rendered
> stack can also sit behind a self-hosted public domain or a cloud VM, all keeping the same Google SSO
> gate. See [Access & deployment models](deployment-models.md) for what each requires and how they
> differ (only the Tailscale model is wired by default).

## Next steps

- [Access & deployment models](deployment-models.md) - the three swappable edge layers (Tailscale / domain / cloud)
- [Configuration](configuration.md) - environment variables and service setup
- [Data](data.md) - data schemas, lifecycle, and persistence rules
- [Hermes Agent](hermes-agent.md) - agent setup, Discord wiring, upgrade notes
- [MCP tools](../services/model-gateway/README.md): LiteLLM's `/mcp` endpoint aggregating the registered MCP servers (web search, ComfyUI, code and memory tools)
