# Data Schemas, Lifecycle, and Persistence

> The stack keeps a **single data root**, `data/` at the repo root; `site.DATA_PATH` in `ordo.yaml` renders it into the compose bind mounts. Config and bring-up flow through the render substrate: edit the declarative source `ordo.yaml` (tracked template `ordo.example.yaml`), run `ordo render` (`python -m ordo.cli render --out out`), then bring up the rendered stack from the repo root (`ordo up --all`). Never hand-edit rendered output. Authoritative guide: [`operator-guide.md`](operator-guide.md).

Reference for where data lives, how it moves, and what survives a restart / rebuild.

## Data Sources and Sinks

### Sources

| Source | Description | Consumer |
|---|---|---|
| `out/.env` (rendered from `ordo.yaml`) | Derived configuration | Compose interpolation (`--env-file`); each service receives only the keys it declares (`derived_env:`) |
| `out/bind-configs.env` (written by the host's `ordo render` / `ordo apply` from the checkout) | The sha256 of each config bind a service declares (`config_mounts:`) | Compose interpolation (`--env-file`) into the `ordo.bind-config.*` labels, so an edited config file recreates its service; a control-plane render keeps the host's values |
| `out/model-gateway/mcp_servers.yaml` (rendered from `ordo.yaml`) | Enabled MCP servers, as the LiteLLM `mcp_servers` fragment | `model-gateway` (merged into its config at startup) |
| `out/mcp/servers.json` (rendered from `ordo.yaml`) | Enabled MCP servers plus the registered-plugin map | Not mounted by any service; native mode's checklist (`ordo/host/native.py`) points the operator at it |
| `out/model-gateway/keys.json` (rendered from the manifests' `litellm_key:` blocks) | Per-consumer virtual keys plus their model and MCP grants | `model-gateway-keys` (one-shot bootstrap) |
| `data/rag-input/` | Drop zone for RAG documents | `rag-ingestion` watch directory |
| `models/gguf/` | Optional host copy of GGUFs (`ordo fetch --models-dir models/gguf`, the native path) | Not mounted by any service |
| `models-gguf` named volume | llama.cpp GGUF files at runtime (ext4 inside the Docker VM) | `inference-engine-gpu` / `inference-engine-cpu` / `inference-engine-embed` (`/models:ro`), dashboard (`/gguf-models`, lists and deletes model files) |
| `comfyui-models` named volume | ComfyUI checkpoints, LoRAs, VAEs, encoders | `comfyui` (RO), `ops-controller` (RW, `/models/comfyui`: downloads) |

### Sinks

| Sink | Description | Format |
|---|---|---|
| `data/ops-controller/audit.log` | Privileged-action audit log | JSONL (append-only) |
| `data/ops-controller/scheduler-state.json` | GPU scheduler lease and eviction state (running leases with wall-clock deadlines, queue, evicted residents), rewritten atomically on every transition and adopted by the next ops-controller at startup (`SCHEDULER_STATE_PATH`) | JSON (versioned) |
| `qdrant-data` named volume | Vector DB storage (RAG profile) | Qdrant native |
| `data/dashboard/` | Workflow versions, dismissed attention items | JSON |
| `hermes-home` named volume | Hermes agent brain (sessions, config, skills, cron) | JSON / SQLite / YAML |
| `comfyui-output` named volume | Generated media (renders); `comfyui` writes it at `/root/ComfyUI/output`, the agent reads and moves files at `/workspace/data/comfyui-output`, the dashboard lists it at `/comfyui-output` (RO). Not a host directory: see [ComfyUI outputs](#comfyui-outputs) | mixed |
| `comfyui-app` named volume | ComfyUI app tree + custom nodes - app version pinned by `COMFYUI_APP_REF`, declared node packs pinned by `scripts/comfyui/custom_nodes.json`, both reconciled on boot ([configuration.md](configuration.md#comfyui-application-version)) | mixed |
| `couchdb-data` named volume | CouchDB (Obsidian LiveSync) | CouchDB native |
| `open-webui-data` named volume | Open WebUI accounts + uploads | SQLite / files |

## Data Schemas

### Audit Log

**Location:** `data/ops-controller/audit.log` (`AUDIT_LOG_PATH=/data/audit.log` in the container). Append-only JSONL, one fsync'd line per record.

Every state-changing call to ops-controller (every `POST`, whatever the route) leaves exactly one record, whatever its outcome: success, dry run, refusal (`401` without the bearer, `403` outside the principal's allowlist, `409` during a GPU lease, `400` without `confirm`) or failure. Reads (`GET`) leave none, except a read the caller's principal is not granted (`403`), which is recorded like a write. The records are written in one place, `ControlPlane.handle()` in `ordo/control/api.py`, so a new route is audited without opting in.

```json
{"ts":1790281806.1,"caller":"dashboard","action":"restart","target":"searxng","result":"ok","method":"POST","path":"/services/searxng/restart","status":200,"dry_run":false,"confirm":true}
{"ts":1790281810.4,"caller":"hermes","action":"start","target":"inference-engine-gpu","result":"refused","method":"POST","path":"/services/inference-engine-gpu/start","status":409,"dry_run":false,"confirm":true,"error":"'inference-engine-gpu' is evicted for a GPU lease held by ['gate-comfyui']; ..."}
{"ts":1790281815.0,"caller":"gpu-gate","action":"lease.request","target":"gate-comfyui","result":"ok","method":"POST","path":"/jobs","status":200,"dry_run":false,"confirm":false,"detail":"granted"}
```

| Field | Type | Description |
|---|---|---|
| `ts` | float | Unix timestamp |
| `principal` | string | What the bearer token proved (`ordo/control/principals.py`): `admin` (`OPS_CONTROLLER_TOKEN`), `hermes` (`OPS_CONTROLLER_TOKEN_HERMES`, a route allowlist) or `unauthenticated` (no token, or a wrong one). The evidence of who called. Absent from records written before principals existed |
| `caller` | string | The caller's `X-Actor` header (`dashboard`, `orchestration`, `hermes`, `gpu-gate`, `comfyui-mcp`, or a finer name such as `hermes:cron:<job-id>`), reduced to `[A-Za-z0-9_.:@-]`, at most 64 characters; `unknown` when absent. Self-declared: a claim, useful for attribution within one principal, never proof |
| `action` | string | `start`, `stop`, `restart`, `recreate`, `container.restart`, `compose.up`, `compose.down`, `compose.restart`, `model_config`, `apply`, `plugin.enable`, `plugin.disable`, `lease.request`, `lease.heartbeat`, `lease.release`, `models.download`, `comfyui_pip_install`, `gpu_assign`, `project.restart` and `project.logs` (a managed project's container, target `<project>/<container>`; a log read is the one audited `GET`); `docker.<what>` for the agent's Docker calls through the guard ([bounded-hermes.md](runbooks/bounded-hermes.md)), changes and refusals only; `unknown` for a path that is no route |
| `target` | string | The service, container, plugin, model id, lease id or file the call names (empty for a whole-stack compose verb) |
| `result` | string | `ok` (2xx/3xx), `refused` (4xx) or `error` (5xx) |
| `method`, `path`, `status` | string, string, int | The request line and the HTTP status answered |
| `dry_run`, `confirm` | bool | The request body's flags |
| `error` | string (optional) | The answer's error message, at most 300 characters |
| `detail` | string (optional) | For `lease.request`: `granted`, `queued` or `rejected` (a job the card can never hold) |

Nothing else from the request is recorded: no headers, no credential, and no body field beyond the one that names the target (a download URL's query string is dropped). Older records, from before every call was audited, have only `ts`, `caller`, `action`, `target`, `result` (and sometimes `detail`, `metadata`), and still read back.

Size-bounded: when the live file reaches 10 MB it becomes `audit.1.log`, older generations shift up (`audit.2.log` ...), and five are kept, so the log never exceeds about 60 MB. `GET /audit?limit=N` (bearer-protected, `1 <= N <= 1000`) returns the newest `N` records across the generations, newest first; the dashboard's activity feed reads it.

### MCP Registry

**Location:** `out/mcp/servers.json` (the enabled-server list) and `out/model-gateway/mcp_servers.yaml`
(the LiteLLM fragment), both emitted by `ordo render` from the `kind: mcp` plugin manifests.
Nothing lives under `data/mcp/` any more.

A `servers.json` entry, for the `qdrant-rag` server (service `mcp-qdrant-rag`):

```json
{
  "id": "qdrant-rag",
  "litellm_name": "qdrant_rag",
  "plugin_id": "qdrant-rag",
  "name": "Qdrant RAG (MCP tools)",
  "service": "mcp-qdrant-rag",
  "url": "http://mcp-qdrant-rag:9000/mcp",
  "network": "stack",
  "tools": ["qdrant_status", "..."],
  "hosted": false
}
```

The matching `mcp_servers.yaml` entry, keyed by `litellm_name` (hyphens replaced by underscores):

```yaml
mcp_servers:
  qdrant_rag:
    server_id: qdrant-rag
    url: http://mcp-qdrant-rag:9000/mcp
    transport: http
    available_on_public_internet: false
    timeout: 60
    mcp_info: {server_name: qdrant-rag}
```

Per-key scoping replaces the old per-client policy fields: a virtual key's
`object_permission.mcp_servers` grant decides which servers it sees, enforced by
`require_key_mcp_access_defined: true`.

LiteLLM namespaces tools `<litellm_name>-<tool>`, so Hermes sees
`gateway__memory_vault-read_note`.

### Model Engines (`serves:`)

**Declared in:** a plugin service's `serves:` block (the core chat engine is declared by the render, `ordo/render/compose.py`). **Stamped as:** `ordo.serves.*` labels on the rendered service and its container (`ordo/render/engines.py`). **Read by:** `/registry/models` (`ordo/render/served_models.py`).

```yaml
services:
  - name: my-engine
    serves:
      model: my-chat          # the id clients address it by
      kind: chat              # chat | embedding | image | stt | tts
      metrics: llamacpp       # llamacpp | ninfer-log | none
      port: 8080              # required when metrics is read over HTTP (llamacpp)
      metrics_path: /metrics  # optional, default /metrics
      fallback_for: local-chat  # optional: the model this one stands in for
      model_env: MODEL_REPO   # optional: env key naming a model that is not a file
```

The device (`gpu` or `cpu`) is not declared: it is read from the service's rendered GPU wiring. Nothing keeps a list of engine service names, so a plugin that declares `serves:` is listed with no code change. `metrics` names how the engine's throughput is read. `ninfer-log` reads NInfer's request log: its /metrics has no per-phase time, so the per-request timings come from the log (engines.METRICS_FORMATS).

### RAG Chunk (Qdrant Point)

Stored in Qdrant on the `qdrant-data` named volume. Collection name defaults to `documents` (`RAG_COLLECTION`).

```json
{
  "id": "unique-chunk-id",
  "vector": [0.1, 0.2, "..."],
  "payload": {
    "document_name": "example.md",
    "chunk_index": 0,
    "content": "The actual chunk text",
    "chunk_size": 400,
    "chunk_overlap": 50
  }
}
```

Configuration: `EMBED_MODEL`, `RAG_CHUNK_SIZE`, `RAG_CHUNK_OVERLAP` in `out/.env` (rendered from `ordo.yaml`).

## Data Lifecycle

### Initialization

Triggered by `ordo render` + the first `ordo up --all`.

- Creates `data/` and `models/` subdirectories.
- Emits the MCP artifacts into `out/` (`out/mcp/servers.json`, `out/model-gateway/mcp_servers.yaml`); nothing is written under `data/mcp/`.
- Hardware detection (`hardware: auto` / `ordo detect`) and GPU pinning happen at render time, not via a separate script - `ordo render` inspects the host and writes the resolved config directly into `out/` (`.env`, `docker-compose.yml`); there is no `overrides/compute.yml` step to run.

All directories created this way persist across restarts and rebuilds.

### Model Pull

**llama.cpp GGUF:** runtime models live in the `models-gguf` **named volume** (ext4 inside the Docker VM; Windows bind mounts ride the 9p bridge, which wedges under a 20GB+ sequential model load). Files get there by download, straight into the volume:

- `ordo up` fetches every model file the services it starts load that the volume lacks: the chat model and its vision projector (`inference-engine-gpu`), the CPU fallback (`inference-engine-cpu`) and the embedder (`inference-engine-embed`). `--no-fetch` skips it. Its host preflight first checks there is disk for every one of those files not already in the volume.
- `ordo fetch` does the same for the whole rendered stack and also re-verifies files already present (`ordo fetch <catalog-id>` for one entry plus its projector, `--all` for the catalog, `--plan-only` to list present/missing).

Both run a short-lived helper container (`curlimages/curl`, digest-pinned in `ordo/render/models_volume.py`) that mounts only the volume, downloads with resume into a hidden `.<file>.part`, verifies the catalog sha256 and renames the file into place. A checksum mismatch deletes the download and fails; an interrupted download resumes on the next run. Sources and checksums come from `catalog/models.yaml` (`models:` for chat, `support_models:` for the CPU fallback and embedder); an unpinned entry is refused unless `ordo fetch --allow-unverified`. A catalog entry marked `gated: true` gets `HF_TOKEN` from `out/secrets.env`, passed to the helper by name, never printed.

A vision projector is pinned in the model's `mmproj:` mapping (`file`, `source`, `sha256`, `size_bytes`) and fetched like the weights, under its model-specific `file` name. A multi-token prediction head that ships as a separate GGUF is pinned the same way in the model's `mtp:` mapping. A model whose `mmproj:` is a bare path has no pinned source: without that file `inference-engine-gpu` starts with vision off; copy it in by hand: `docker run --rm -v ordo_models-gguf:/dst -v "$(pwd)/models/gguf:/src:ro" alpine cp /src/<file>.gguf /dst/`.

A model switch (the dashboard's Models page, or `POST /model-config` on `ops-controller`) never recreates `inference-engine-gpu` onto a file the volume lacks: it answers 409 naming the missing files and the `ordo fetch <catalog-id>` to run on the host, and changes nothing.

**ComfyUI:** add a model with the `download_comfyui_model` MCP tool (`url` plus `category`, e.g. `checkpoints`, `loras`, `vae`). It calls `ops-controller` `POST /models/download`, which writes into the `comfyui-models` **named volume** (the same volume ComfyUI reads RO), so the file lands where ComfyUI looks with no copy step. One download runs at a time; poll `get_comfyui_model_download_status`. The pinned weight URLs are listed under `weights:` in each media plugin: Music3 in `services/song-gen/plugin.yaml`, MiniMax-H3-Image (with sha256s) in `services/image-gen/plugin.yaml`.

### ComfyUI outputs

ComfyUI's render outputs live in the `comfyui-output` **named volume**, not under `data/`. ComfyUI's
asset system (`--enable-assets`) rescans its models, input and output trees whenever `GET
/object_info` finds it idle, and a stat on the Windows 9p bind costs about 2,000 times one on ext4
(6.86 ms vs 0.003 ms): a ~4,000-file output tree took 25-44 s per scan and blocked ComfyUI's HTTP
loop. Every reader mounts the volume at the path it used before:

| Service | Path | Access |
|---|---|---|
| `comfyui` | `/root/ComfyUI/output` | RW (writes renders) |
| `agent` (Hermes) | `/workspace/data/comfyui-output` (over its `/workspace/data` bind; `COMFYUI_OUTPUT_DIR`) | RW (skills read and move outputs; the weekly storage purge deletes old ones) |
| `dashboard` | `/comfyui-output` | RO (`GET /api/orchestration/outputs`) |

**From Windows**, Docker Desktop exposes the volume (compose names it `ordo_comfyui-output`) at:

```
\wsl.localhost\docker-desktop\mnt\docker-desktop-disk\data\docker\volumes\ordo_comfyui-output\_data
```

Open it in Explorer or `Test-Path` it from PowerShell; Docker Desktop must be running.

**One-time move from the old `data/comfyui-output/` bind** (an install that predates the volume).
Run it after `ordo apply` has recreated `comfyui`, so compose has created the volume. It copies
every file and directory the volume lacks and never overwrites one, so it is idempotent and safe
after ComfyUI has already written new renders; it ends by checking that every source path is in
the volume. From the repo root, in Git Bash:

```bash
docker volume inspect ordo_comfyui-output >/dev/null   # refuse if compose has not created it
MSYS_NO_PATHCONV=1 docker run --rm -u 0 \
  -v "$(pwd)/data/comfyui-output:/src:ro" -v ordo_comfyui-output:/dst \
  --entrypoint sh curlimages/curl:8.22.0@sha256:58adaa4e8dca9c988bae2aba4ab3434a0bb2da16bbe3f92dec39ec7785166777 -c '
  cd /src &&
  find . -mindepth 1 | while IFS= read -r p; do [ -e "/dst/$p" ] || cp -a "$p" "/dst/$p" || exit 1; done &&
  find . -mindepth 1 | while IFS= read -r p; do [ -e "/dst/$p" ] || { echo "MISSING $p"; exit 1; }; done &&
  echo "seeded: $(find . -type f | wc -l) files present in the volume"'
```

Then delete the host directory (`rm -rf data/comfyui-output`): nothing mounts it any more, and a
leftover copy is a second place outputs appear to live.

### RAG Ingestion (`--profile rag`)

1. `rag-ingestion` watches `data/rag-input/` for new files.
2. Each file is chunked per `RAG_CHUNK_SIZE` / `RAG_CHUNK_OVERLAP`, and every chunk is capped in characters so it fits the embedding server (`RAG_EMBED_MAX_TOKENS`).
3. Chunks are embedded via `EMBED_MODEL` through the model gateway.
4. Points are written to Qdrant (`qdrant-data` named volume).

Status: the dashboard's `GET /api/overview` reports the collection point count as `knowledge.documents`.

### Audit Logging

`ops-controller` appends one JSONL line to `data/ops-controller/audit.log` for every state-changing control-plane call, refusals included (schema: [Audit Log](#audit-log)). Rotation by size (10 MB, five generations kept); export by copying `data/ops-controller/audit*.log`.

### Hermes Runtime State

Hermes keeps its own state in the `hermes-home` named volume (mounted at `/home/hermes/.hermes`): session records, Discord per-user allowlists, scheduled tasks. The compose entrypoint re-seeds Docker-network endpoints on each start, so switching Docker networks doesn't require wiping state. See [hermes-agent.md](hermes-agent.md) for upgrade notes.

## Data Persistence Rules

### Persistent (bind-mounted)

| Store | Purpose | Survives restart | Survives rebuild |
|---|---|---|---|
| `hermes-home` volume | Hermes brain (sessions, config, skills, cron) | yes | yes |
| `qdrant-data` volume | Vector DB | yes | yes |
| `couchdb-data` volume | CouchDB (LiveSync) | yes | yes |
| `open-webui-data` volume | Open WebUI accounts | yes | yes |
| `models-gguf` volume | llama.cpp GGUF weights | yes | yes |
| `comfyui-models` volume | ComfyUI weights | yes | yes |
| `comfyui-app` volume | ComfyUI app + custom nodes | yes | yes |
| `comfyui-output` volume | ComfyUI render outputs | yes | yes |
| `data/rag-input/` | RAG drop zone | yes | yes |
| `data/ops-controller/` | Audit log | yes | yes |
| `litellm-db-data` volume | LiteLLM Postgres (virtual keys, teams, spend) | yes | yes |
| `data/dashboard/` | Workflow versions, dismissed attention items | yes | yes |

### Ephemeral

| Location | Purpose | Survives restart |
|---|---|---|
| `/tmp` (tmpfs) | Scratch | no |
| Container layer writes | Read-only rootfs on most custom services | no |

## Stopping the stack

```bash
ordo down --dry-run    # what it removes, what it keeps, and the compose command it would run
ordo down              # stop the whole stack
ordo up --all          # start it again, with the same data
```

`ordo down` stops and removes every container of the stack and its network, every profile included.
It keeps every named volume, everything under `DATA_PATH`, the rendered config in `out/` and every
image, and prints the volumes it keeps. Run it from the repo root, like `ordo up`.

- It refuses while the GPU is leased, because the work holding the lease would be lost. `--force`
  stops anyway, and also stops a stack whose control plane cannot report its lease.
- It has no option that deletes data. Removing data is a separate step you take on purpose:
  [Data Cleanup](#data-cleanup) lists what can be removed, and [Back up](#back-up) comes first.
- On a host where `ordo deploy` is scheduled, the next change on `origin/main` starts the stack
  again, and `ordo down` says so. To keep the stack down, disable the `Ordo deploy` scheduled task
  (Windows) or remove its crontab line.

## Backup and Recovery

`ordo backup` writes the stack's state to one archive; `ordo restore` puts it back. Both read the
rendered stack in `out/` (`--stack DIR` for another), so render first.

### What is saved, and how

- **Config:** `out/ordo.yaml`, `out/secrets.env` and `out/images.json`.
- **Named volumes:** every volume the rendered compose declares, each by the method its manifest
  declares under `backup:` (`ordo/render/backup_policy.py`; a plugin's `plugin.yaml`, an agent's
  `agent.yaml`, `CORE_BACKUP` in `ordo/render/compose.py` for the core). The render copies the
  declarations into `out/manifest.json` (`backup:`); a volume nothing declares is taken `stopped`.

| Method | Used for | Backup | Restore |
|---|---|---|---|
| `pg_dump` | `litellm-db-data`, `langfuse-db-data` | `pg_dump -Fc` in the running server, online | loads the dump into a temporary database beside the live one, then (clients stopped) renames it over the live one in one transaction and drops the old copy |
| `stopped` | `hermes-home`, `qdrant-data`, `couchdb-data`, `open-webui-data`, `grafana-data`, the Langfuse ClickHouse, Redis and MinIO volumes, `immich-db-data` | stops the services writing the volume, snapshots its files, starts them again | stops the writers, unpacks into a staging directory in the volume, swaps it in by renames, starts them |
| `live` | `caddy_data`, `caddy_config`, the Tailscale `ts-state-*` volumes, `comfyui-app` | snapshot with the services running (no database in them) | as `stopped` |
| `skip` | `models-gguf`, `comfyui-models`, `comfyui-output` (transient renders, purged after 21 days), `ltx-models`, `hf-hub-cache`, `prometheus-data`, `alertmanager-data`, `loki-data`, `alloy-data`, `langfuse-clickhouse-logs`, `immich-model-cache`, every volume the operator created and named in `site:` (Immich's upload location and libraries) | not saved: re-derivable (`ordo fetch`, `download_comfyui_model`), a cache, metrics and logs, or the operator's own storage | nothing |

A raw copy of a running database's files is not a backup, so every database is either dumped with
its own tool or copied with its server stopped. Services are stopped and started with
`docker compose stop|start` (never recreated), together with the services in their network
namespace; read-only mounters keep running, and ops-controller is never stopped.

### Back up

```bash
ordo backup --dry-run                  # the plan: each volume, its method, what it stops
ordo backup                            # -> ~/ordo-backups/ordo-backup-ordo-<UTC time>.tar
ordo backup --out /mnt/offsite/ordo    # elsewhere (never inside the checkout: refused)
ordo backup --only agent qdrant        # only the volumes these services write, no config
```

The archive holds `manifest.json` (every
member with its sha256, each volume's method, and the image and image id of the services that wrote
it), `config/`, `volumes/<volume>.tar.gz` and `databases/<volume>.pgdump`. **It contains every
secret:** it is written outside the checkout and readable by its owner only (mode 600, or an NTFS
ACL granting the current user alone on Windows). When the archive cannot be limited that way (a
volume without access control, such as a FAT-formatted drive), `ordo backup` stops before writing a
secret into it: pass `--out` with a directory that can, then copy the archive. Keep a copy off the machine.

Host directories under `data/` are plain files on the host disk and are not in the archive: copy
them with your host backup (`data/ops-controller/audit*.log`, `data/dashboard/`).
Never restore `data/ops-controller/scheduler-state.json`: it is the live GPU lease state.

### Restore

```bash
ordo restore ~/ordo-backups/ordo-backup-ordo-<time>.tar --dry-run   # verify checksums, print the plan
ordo restore ~/ordo-backups/ordo-backup-ordo-<time>.tar             # everything
ordo restore <archive> --only agent                                 # just the volumes agent writes
```

A restore verifies every checksum before it changes anything, refuses while a GPU lease is held (or
its state cannot be read), stops only the services it restores and starts only those that were
running. A config file is written only where it is absent; a present one that differs is kept and
reported. A snapshot or dump whose rendered image differs from the one that wrote it is refused
(`--allow-image-change` overrides, when that software reads older data); a dump from a newer
PostgreSQL major than the running server is refused either way. Running it twice gives the same
result.

Nothing is destroyed before its replacement is proven. A file snapshot is unpacked into
`.ordo-restore-staging/` inside the volume and swapped in by renames; an unpack that fails part way
(a damaged snapshot, a full disk) leaves the volume as it was. A dump is loaded into
`<database>_ordo_restore` first; a load that fails leaves the live database as it was. When a
restore fails, the services it stopped stay stopped and it prints what state the data is in and how
to start them (`ordo up <service>`). If a restore was killed mid-swap, the volume holds
`.ordo-restore-previous/` (or the server holds `<database>_ordo_previous`): the next restore refuses
until you inspect and remove it.

**On a new machine:** clone the checkout, then

```bash
ordo restore <archive>      # writes out/ordo.yaml, out/secrets.env, out/images.json; asks for a render
ordo apply                  # build, render and start the stack (empty volumes)
ordo restore <archive>      # now restores every volume and database into it
```

## Data Migration

### Move `data/` to a different disk

```yaml
# ordo.yaml
site:
  DATA_PATH: /new/path/to/data
```

```bash
mkdir -p /new/path/to/data
cp -a data/. /new/path/to/data/
python -m ordo.cli render --out out
ordo down
ordo up --all
```

## Data Cleanup

| Data | Action | Frequency |
|---|---|---|
| `data/ops-controller/audit.log` | Optional: archive rotated files (`audit.1.log` ... `audit.5.log`) before they age out; rotation bounds the size on its own | As needed |
| `data/rag-input/` | Remove processed files | As needed |
| `comfyui-output` volume | `scripts/storage_purge.py` deletes outputs older than 21 days (the agent's weekly Storage Purge cron) | Weekly |
| `models-gguf` volume | Remove unused models | Quarterly |

```bash
# Archive the rotated audit generations (the live audit.log stays in place)
mkdir -p audit-archive && cp data/ops-controller/audit.*.log audit-archive/

# Prune GGUF models (list, then delete unused files inside the volume)
docker run --rm -v ordo_models-gguf:/models alpine ls -la /models
docker run --rm -v ordo_models-gguf:/models alpine rm /models/<model-file>.gguf
```
