<p align="center">
  <img src="docs/assets/hero.png" alt="Ordo" width="100%">
</p>

<h1 align="center">Ordo</h1>

<p align="center">
  <em>Local-first AI homelab: stand up services from a one-line manifest, then let them intelligently share one GPU, one declarative source, one scheduler, one dashboard.</em>
</p>

<p align="center">
  <a href="https://github.com/AlienWalker1995/Ordo-AI-Stack/actions/workflows/ci.yml"><img src="https://github.com/AlienWalker1995/Ordo-AI-Stack/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/local--first-AI%20homelab-6f42c1.svg" alt="Local-first AI homelab">
</p>

**Ordo** is a local-first, single-operator AI homelab built around two ideas:

**1 · Services are cheap to add.** Every service, MCP tool, and agent is a declarative **manifest**, not hand-written plumbing. Drop a `plugin.yaml` (or `agent.yaml` / `catalog.json`) in, and `ordo render` composes it into the running stack - network wiring, front-door route, dashboard card, health check, and dependencies included. Adding a capability is an edit to one source file, not a compose-surgery session.

**2 · Services intelligently share one GPU.** A homelab has one expensive card and many things that want it - a resident chat model, image/video diffusion, 3D, voice. Ordo runs a real **scheduler** (`ordo serve`) that arbitrates GPU *residency*: the chat model stays resident and co-runs when a job fits, or is cleanly evicted and **restored** when a big render needs the whole card. Every GPU service *declares* how it competes (`gpu_arbitration:` - resident, burst, or exempt), and for work that can't ask politely - a render hand-queued in a web UI - an admission **gate** forces the request through the scheduler before it can touch the card. Two tenants never silently saturate the GPU (the failure that hard-crashed the box before the gate existed).

Everything else follows from those two. The stack runs local models on a pluggable GPU inference engine (llama.cpp or NInfer) behind an **OpenAI-compatible** LiteLLM gateway, **Open WebUI** for chat, **ComfyUI** for image/video diffusion, and that same gateway's **MCP endpoint** (`/mcp`) for shared tools - all fronted by one **dashboard** and reached through a single **SSO front door** (Caddy + oauth2-proxy). Every choice is made once - in an **interactive terminal wizard** - and captured in one declarative source (`ordo.yaml`) that renders into the running config. Derived files are regenerated, never hand-edited, so configuration drift is structurally impossible.

## Requirements

- **Operating system:** Linux, macOS or Windows. Each has a one-line installer (below).
- **git** and **Python 3.11 or newer.** The installer checks both and stops if either is missing.
- **Docker** with the Compose v2 plugin (the `docker compose` command). On Windows, use Docker Desktop with its WSL 2 backend.
- **GPU (optional).** Chat works without one: the model then runs on the CPU, slower. Image, video and voice generation need an NVIDIA GPU, and Docker must be able to hand that GPU to containers:
  - Linux: install the NVIDIA Container Toolkit, run `sudo nvidia-ctk runtime configure --runtime=docker`, then restart Docker.
  - Windows: Docker Desktop's WSL 2 backend provides GPU support, with a current NVIDIA driver installed on Windows.
  - macOS: the model runs on the CPU, because Docker cannot reach the Apple GPU. AMD and Intel GPUs are experimental.
- **Accounts:** none. The setup wizard asks for no account and no token.
- **Disk space and download size.** The first start downloads model files and builds or pulls container images. The model files are the part with known sizes (from [`catalog/models.yaml`](catalog/models.yaml), in the units `ordo preflight` prints):

  | Model files | Size | Downloaded when |
  |---|---|---|
  | Chat model, picked to fit your hardware | 0.5 GB (a very small host) to 22.8 GB (a high-end NVIDIA card) | always |
  | Embedding model, used for document search | 0.3 GB | `ordo up --all`, with document search enabled |
  | CPU fallback chat model, which answers while the GPU is busy | 36.3 GB | `ordo up --all`, on a host with 40 GB of RAM or more |

  So a first start downloads between 0.5 GB and 59.4 GB of model files. `ordo preflight` prints the exact figure for your host and stops the start when the disk has less free space than that. Container images come on top and are not counted by that check. Image and video models are separate again: they download when you first use them.
- **First-run time.** No fixed figure: it depends on your connection and CPU. The first `ordo up` builds the stack's own images (the `ordo/...` ones) on your machine, because nothing publishes them, and pulls the others. When the chat model picked for your GPU needs the patched llama.cpp engine, that engine is compiled from source (llama.cpp with CUDA) during this step.

## Install

One command takes a fresh machine from nothing to a configured stack - it installs the `ordo` CLI and drops you straight into the interactive setup wizard, **in the same terminal**. Open your normal terminal and run the line for your platform:

**macOS / Linux** (bash · zsh · or Git Bash on Windows):

```bash
curl -fsSL https://raw.githubusercontent.com/AlienWalker1995/Ordo-AI-Stack/main/install.sh | sh
```

```bash
# no curl? use wget:
wget -qO- https://raw.githubusercontent.com/AlienWalker1995/Ordo-AI-Stack/main/install.sh | sh
```

**Windows** (PowerShell):

```powershell
irm https://raw.githubusercontent.com/AlienWalker1995/Ordo-AI-Stack/main/install.ps1 | iex
```

> The Windows line must run in **PowerShell**, not `cmd`. (`curl … | sh` only works inside a POSIX shell - Git Bash or WSL - so on native Windows use the PowerShell one-liner.)

Either path checks prerequisites (git, Docker + `docker compose` v2, Python 3.11+; warns if there's no NVIDIA GPU), clones the repo (`~/ordo`, or `%USERPROFILE%\ordo` on Windows; override with the `ORDO_DIR` env var), installs the CLI into a virtualenv, and launches the wizard.

### Running `ordo` after the installer

The installer puts the `ordo` command in a virtualenv (a private Python environment) at `.venv` inside the repo folder. It is not on your `PATH`, so a new terminal does not know `ordo` until you do one of these, from the repo folder:

**macOS / Linux:**

```bash
cd ~/ordo && . .venv/bin/activate    # once per terminal; after this, plain `ordo` works
ordo --help
```

In Git Bash on Windows the second part is `. .venv/Scripts/activate`.

**Windows** (PowerShell): call the program by its path. Wherever these docs say `ordo ...`, type `.\.venv\Scripts\ordo.exe ...`:

```powershell
cd $HOME\ordo
.\.venv\Scripts\ordo.exe --help
```

Run every `ordo` command from the repo folder: it reads and writes the `out/` folder there. The installer prints the exact line for your machine when it finishes.

### Quickstart: local only, no accounts

`ordo init` asks three questions, each with a default (press **Enter**):

1. **Model**: the best fit for the detected hardware, or pick another.
2. **Features**: chat only, chat + tools, or everything this hardware supports (default).
3. **Start now?**: renders the config, checks this host (`ordo preflight`), and runs `ordo up --all`.

It writes `out/ordo.yaml` and `out/secrets.env` (internal secrets generated, never committed) and prints the model and plugins it chose. It also records where the repo and its data folder are (`BASE_PATH`, `DATA_PATH`), so there is no path to set by hand.

Later, by hand: `ordo up --all` (it runs the host checks first; `--no-preflight` skips them). It downloads the chat model into its volume on a first run, checksum-verified ([Model Pull](docs/data.md#model-pull)).

### Starting small

Pressing Enter three times starts everything your hardware supports. Two choices make the first start smaller:

- **Answer "Chat only" at question 2.** The stack is then rendered without web search, image and video, voice, monitoring and notes sync.
- **Choose what `ordo up` starts.** It takes exactly one of `--all`, `--core` or a list of service names:

| Command | What it starts |
|---|---|
| `ordo up --core` | The core and the agent: the chat model server, the model gateway with its database, the control plane (`ops-controller`), the dashboard, the agent and its tool servers. It does not start the chat UI (Open WebUI). Of the model files, only the chat model is downloaded. |
| `ordo up --all` | Everything the wizard's answers rendered. With "Chat only" that is the core plus Open WebUI and document search (Qdrant, the embedding model, the ingester), and the CPU fallback model on a host with 40 GB of RAM or more. With "Everything" it adds web search, monitoring, notes sync and, where the NVIDIA hardware is enough for them, image, video and voice. |

For scale: on a CPU-only host with 16 GB of RAM, `--core` is 10 containers after "Chat only", `--all` is 14 after "Chat only" and 24 after "Everything". More hardware enables more services.

The smallest setup with a chat window is "Chat only" at question 2, then `ordo up --all`. To answer the questions again before the first start, run `ordo init --force`.

### What a local install gives you

Until you turn on remote access, the stack publishes two addresses, both on this machine only (`127.0.0.1`):

| UI | URL | Started by |
|---|---|---|
| Chat (Open WebUI) | http://127.0.0.1:8443 | `ordo up --all` |
| Dashboard | http://127.0.0.1:8444 | `ordo up --all` or `--core` |

**Dashboard sign-in.** The dashboard shows status without signing in, but its actions (start or stop a service, switch the model) need a sign-in. `ordo up` ends by printing a sign-in link, `http://127.0.0.1:8444/#sign-in=<token>`: open it once in your browser. The link holds your sign-in token, so do not share it.

Everything else is served only through the front door that [remote access](#remote-access-optional-later) adds, so it is not reachable on a local-only install: ComfyUI, the Hermes agent's web UI, the LiteLLM admin UI, Langfuse, the embedded Grafana view, and the API routes for other programs (`/llm/*` and `/mcp`).

### Stopping a service

The dashboard's Services page has Start, Restart and Stop buttons for each service (sign in first). A stopped service stays stopped until you start it again. There is no `ordo` command yet that stops or removes the whole stack.

More first-run workflows: [Getting started](docs/GETTING_STARTED.md).

### Remote access (optional, later)

```bash
ordo remote enable     # Tailscale hostname, bind address, Google OAuth client, allowlisted emails
ordo up --all
```

Caddy then becomes the one front door (HTTPS on your tailnet, Google sign-in) and the loopback ports close. `ordo remote disable` reverses it. Details: [auth runbook](docs/runbooks/auth.md).

## Overview

**Deployment model:** a single operator running the stack on their own hardware. Out of the box the chat UI and dashboard listen on `127.0.0.1` only; with remote access on (`ordo remote enable`) the stack is reached through one authenticated front door and only the edge proxy publishes host ports: every UI sits behind Google sign-in, and one sign-in (a domain-scoped cookie) covers the stack, gated by an email allowlist you control; the Hermes dashboard is the one UI that runs its own Google sign-in. Internal services (model gateway, the MCP servers behind it, vector store) publish no host ports and are reachable only on the project network, or through the front door's authenticated API routes. The concrete port layout lives in [configuration.md](docs/configuration.md#network-ports) and the [auth runbook](docs/runbooks/auth.md).

**Who it is for:** anyone who wants to run local AI models on their own machine and reach them securely from their own devices - with configuration discipline built in rather than bolted on.

## How it works

Ordo is driven by a render engine, not by hand-edited compose files:

```mermaid
flowchart LR
    subgraph source["Declarative source"]
        Y["ordo.yaml<br/>(hardware · model · capabilities)"]
        M["manifests<br/>(plugin.yaml · agent.yaml · catalog)"]
    end
    R{{"ordo render"}}
    subgraph out["Rendered runtime (out/, regenerated - never hand-edited)"]
        C[".env · docker-compose.yml<br/>agent context · MCP server list · service catalog"]
    end
    D[("ordo up")]
    Y --> R
    M --> R
    R --> C
    C --> D
```

- **One source of truth** - `ordo.yaml` declares hardware, model, plugins, and overrides.
- **`ordo render`** turns that source (+ detected hardware + model catalog + plugin/agent/service manifests) into the complete runtime config under `out/` (gitignored). Services run from the rendered output; to change anything, edit the source and re-render. Edits to derived files never survive, so model choice, context sizes, and agent config can never fall out of sync.
- **Core #1 - a service is a manifest.** A service, MCP server, or agent is a declarative manifest the renderer composes in when its hardware needs are met - it brings its own compose block, front-door route, dashboard card, health check, and GPU declaration. Adding one is a file, not a code change. See [`docs/agents.md`](docs/agents.md).
- **Core #2 - compute-sharing is a scheduler with teeth** (`ordo serve`, the `ops-controller` service): FIFO admission, co-run-when-it-fits, **evict-and-restore** the resident model for a big job, LRU idle-evict - a deterministic decision engine, not a reactive watchdog. Each GPU service *declares* its arbitration (`gpu_arbitration:` - mode `resident`/`burst`/`exempt` × enforcement `broker`/`client`/`gate`/`none`). Queue-driven services that can't self-arbitrate sit behind an admission **gate** that acquires a lease before forwarding a submission, so nothing bypasses the scheduler and co-saturates the card.

Full engine reference, the plugin/agent registries, and the render-discipline runbook are in [`docs/operator-guide.md`](docs/operator-guide.md).

## Features

With remote access on, every UI is published only through the front door, behind Google sign-in, and APIs are exposed on authenticated front-door routes (`/llm/*`, `/mcp`). Without it, see [What a local install gives you](#what-a-local-install-gives-you). What the stack gives you:

- **Chat** - Open WebUI backed by an **OpenAI-compatible model gateway** (LiteLLM in front of the GPU inference engine, llama.cpp or NInfer), so any OpenAI-style client works against your local models.
- **Image & video** - ComfyUI workflows with scheduler-gated GPU access; large models download on demand.
- **Agents** - a pluggable agent framework (`agent.yaml` manifests) with an included default assistant (Hermes): chat through the model gateway, tools through that gateway's `/mcp` endpoint, GPU through the scheduler.
- **Shared tools** - MCP servers run as their own services on an internal network and are aggregated behind one `/mcp` URL on the model gateway, so host clients (Claude Code, editors) and in-stack services use the same endpoint and key.
- **Unified dashboard**: five pages (Overview, Services, Models, Performance, Logs) covering stack health, per-container actions and logs, one safe GPU model switch, and an embedded Grafana performance view; plus a Ctrl/Cmd K command palette.
- **Ops controller** - the render/scheduler control plane (internal, token-auth).
- **Agent tracing**: optional self-hosted [Langfuse](services/langfuse/README.md): every agent turn, LLM call and tool call as a searchable trace, plus datasets and evals, with unattended first-boot setup. Opt-in; the agent fails open when it is off or down.
- **Photo library**: optional self-hosted [Immich](services/immich/README.md): timeline, albums, search by content and face, and phone backup, over the photo folders you already have, mounted read-only. CPU only, its own sign-in with optional Google sign-in. Opt-in; it needs storage you name.
- **Optional, hardware-gated plugins** - voice (STT + TTS), RAG (Qdrant retrieval), and monitoring (Grafana + Prometheus + GPU exporter, Alertmanager alerting to Discord, and every container's logs in Loki through Alloy, kept 7 days) enable when your hardware supports them.

## Security

- **Front door:** Caddy + oauth2-proxy gates every browser-reachable UI at the network edge. One sign-in covers the whole stack - no per-service re-auth. The email allowlist is operator-controlled (and never committed). See [docs/runbooks/auth.md](docs/runbooks/auth.md).
- **No host ports on services:** with the edge on, only the edge proxy publishes host ports; everything else lives on the project network. With the edge off (the fresh-install default), Open WebUI (`127.0.0.1:8443`) and the dashboard (`127.0.0.1:8444`) publish on loopback only.
- **Secret management:** SOPS + age. One encrypted store in a private repo (`site: SECRETS_SOURCE`); `ordo secrets materialize` decrypts it **on the host only** into the gitignored `out/secrets.env`, and `ordo secrets set|rotate` change it. Plaintext never enters this repo or a log. Never synthesize placeholder secret values to clear an error: `ordo secrets list` names what is missing. Full notes: [SECURITY.md](SECURITY.md) · [docs/runbooks/secrets.md](docs/runbooks/secrets.md).
- **What the default agent can reach on your machine:** the agent (Hermes) is an AI assistant that runs commands by itself, and it starts with both `ordo up --core` and `--all`. Its manifest, [`services/hermes/agent.yaml`](services/hermes/agent.yaml), gives its container:
  - Docker, through a guard in the control plane. It can run, build and `exec`, use Compose, and stop or remove other containers on the machine. The guard refuses containers that could reach the host (privileged, host namespaces, host folders other than the code folder), GPU containers without a lease, deleting volumes it did not create, and changing its own container or the control plane.
  - a host folder, read-write, at `/c/dev` inside the container. The folder is the one named by `site: CODE_ROOT` in `out/ordo.yaml`; when that key is unset it is the host path `/c/dev`.
  - the stack's data folder (`DATA_PATH`), read-write, at `/workspace/data`.

  The code folder is the wider of the two: whatever the host runs from that folder, the agent can change. Keep the checkout the stack deploys from, and anything else the host executes, outside it if that matters to you.

  There is no `ordo.yaml` switch that removes Docker or the code folder mount. `CODE_ROOT` only changes which folder is mounted. Removing either is an edit to that manifest, or a different agent (`agent:` in `ordo.yaml`, see [docs/agents.md](docs/agents.md)).

## Architecture

```mermaid
flowchart TB
    U["Your device"] --> E["Edge proxy (Caddy, TLS)<br/>+ oauth2-proxy - SSO, one cookie, email allowlist"]
    E --> UIs["SSO-gated UIs (one port per app)<br/>chat · dashboard · automation · image/video · agent · code intelligence"]
    E --> API["Authenticated API routes<br/>/llm/* (OpenAI-compatible) · /mcp (MCP tools)"]
    subgraph internal["Project network - no host ports"]
        MG["Model gateway (LiteLLM)<br/>chat → llama.cpp / NInfer · /mcp tool aggregation"]
        DB[("litellm-db<br/>virtual keys · spend")]
        OPS["Ops controller<br/>render + GPU scheduler"]
        GPU[("GPU")]
        subgraph mcpnet["MCP network (ordo-mcp-net, internal)"]
            MCPS["mcp-comfyui · mcp-orchestration · mcp-qdrant-rag<br/>mcp-searxng · mcp-memory-vault"]
        end
    end
    UIs -- "own key each (Hermes · Open WebUI)" --> MG
    API -- "LiteLLM key" --> MG
    MG --> DB
    MG -- "only reachable from the gateway" --> MCPS
    OPS -- "leases · evict/restore" --> GPU
    MG -- "resident model" --> GPU
```

Local-first AI; operator-deployed front door. The dashboard does not mount `docker.sock`; the scheduler's process broker is hard-scoped to the stack's own containers.

## Development & testing

- **Runtime:** everything runs in containers; install Docker. `ordo init` records the repo path (`site: BASE_PATH` in `out/ordo.yaml`), so there is nothing to set by hand.
- **Substrate:** the render engine is a real `ordo` command (`pip install -e .`; runtime dep = just PyYAML; `.[serve]` adds the control plane). Python **3.11+**.

```bash
# render-engine tests (no host Python needed)
docker run --rm -v "$PWD:/w" -w /w python:3.11-slim \
  sh -c "pip install -q -r requirements-dev.txt && PYTHONPATH=. python -m pytest -q tests/substrate"
```

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)): TruffleHog secret scan, pytest + ruff, and a real `docker compose config` gate on the rendered stack.

## Access & deployment models

The stack's UIs are served through a **swappable edge layer** - the same rendered compose stack
behind any of three front doors: a private **Tailscale tailnet** (the default), a
**self-hosted public domain**, or a **cloud VM**. All three keep the same SSO gate; the public
ones add exposure and hardening requirements. See [docs/deployment-models.md](docs/deployment-models.md).

## Docs

[Getting started](docs/GETTING_STARTED.md) · [Operator guide (`docs/operator-guide.md`)](docs/operator-guide.md) · [Access & deployment models](docs/deployment-models.md) · [Auth front door](docs/runbooks/auth.md) · [Secrets](docs/runbooks/secrets.md) · [Alerting](docs/runbooks/alerting.md) · [Notes sync (Obsidian)](docs/runbooks/notes-sync.md) · [Data](docs/data.md) · [Hermes agent](docs/hermes-agent.md) · [Contributing](CONTRIBUTING.md) · [Security policy](SECURITY.md)

## License

[MIT License](LICENSE) - Copyright (c) 2026 Ordo contributors.
