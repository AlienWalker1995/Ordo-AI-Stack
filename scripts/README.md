# Scripts

Every script listed here is live. Stack bring-up is `ordo` itself (`ordo render`, `ordo up`, `ordo fetch`, `ordo detect`); see [`../docs/operator-guide.md`](../docs/operator-guide.md).

Setup, operations, and maintenance scripts for the Ordo AI Stack.

## Live at runtime (do NOT treat as legacy)

| Script | Role |
| --- | --- |
| `llamacpp/run-llama-server.sh` | **Bind-mounted entrypoint** of the inference-engine-gpu container (`${BASE_PATH}/scripts/llamacpp:/llamacpp-scripts:ro` in the rendered compose). Deleting it takes the LLM down on next restart. |
| `llamacpp/run-ninfer-serve.sh` | The same GPU chat service's entrypoint when the active catalog model has `backend: ninfer`: the render picks it over `run-llama-server.sh` and it turns the rendered `LLAMACPP_*` env into the `ninfer-serve` argv. |
| `stack_monitor.py` | Weekly image/pin audit and upstream new-feature digest (extra compose stacks via `STACK_AUDIT_SOURCES`) - invoked by Hermes cron via the `/c/dev` mirror mount; tested by `tests/test_stack_monitor_*.py`. |
| `storage_purge.py` | Weekly storage purge - invoked by Hermes cron (`cd /c/dev/ordo-ai-stack && python3 scripts/storage_purge.py`); tested by `tests/test_storage_purge.py`. |
| `notes_reconcile.py` | Operator repair tool: makes the LiveSync CouchDB database match the host's `notes/` mirror, one folder (`--prefix`) or the whole vault (`--all`); report-only unless `--apply` (`docs/runbooks/notes-sync.md`). `ordo notes-drift` runs its report on a schedule; tested by `tests/test_notes_reconcile.py` and `tests/substrate/test_notes_drift.py`. |
| `notes_undelete.py` | Operator recovery tool: reinstates notes that were wrongly soft-deleted in the LiveSync CouchDB database, proven against the host's `notes/` mirror (dry run by default; `docs/runbooks/notes-sync.md`); tested by `tests/test_notes_undelete.py`. |
| `secrets/audit-git-history.sh` | Scans this public repo's history for plaintext secrets. Everything else in the secrets flow is `ordo secrets` (`docs/runbooks/secrets.md`). |
| `comfyui/boot.sh` | **Bind-mounted command** of the comfyui container (`/comfyui-scripts/boot.sh`, `services/comfyui/plugin.yaml`): reconciles the ComfyUI checkout on the `comfyui-app` volume to the pinned `COMFYUI_APP_REF` on every start, and moves the declared custom node packs (`scripts/comfyui/custom_nodes.json`) back to their pinned commits when they drift. |
| `evals/run.sh` | Canonical way to invoke `python -m ordo_evals` (the `evals` plugin, `services/evals`): computes git provenance (`GIT_COMMIT`/`GIT_DIRTY`, real host git, the image has none) and runs `docker compose -p ordo --profile evals run --rm evals "$@"` from `out/`. See `services/evals/README.md`'s "Git provenance and the dirty-tree gate (E7)". |

## Health and Diagnostics

| Script | Purpose |
|--------|---------|
| `smoke_test.sh` / `.ps1` | Quick smoke test against the rendered `out/docker-compose.yml` (project `ordo`): optionally starts services, then checks health in-network via `docker compose exec` (only Caddy publishes a host port). |

## CI

| Script | Purpose |
|--------|---------|
| `ci/changelog_fragments.py` | `check` validates the changelog fragments in `changelog.d/` (the `PR rules` check runs it); `assemble` folds them into `CHANGELOG.md` and deletes them, run by the owner (`changelog.d/README.md`). |
| `ci/check-monitoring-config.sh` | CI's monitoring job: validates the Prometheus rules and Alertmanager config with `promtool` / `amtool`. |
| `ci/live-stack-up.sh` | CI's `docker` job: brings up agent, ops-controller and caddy through `ordo init` / `ordo remote enable` / `ordo up` for the live docker tests. Throwaway daemons only: it uses project `ordo`. |

## MCP

There is no MCP-server-editing script any more. An MCP server is a `kind: mcp` plugin manifest,
enabled or disabled by editing `ordo.yaml`'s `plugins:` list. LiteLLM reads its MCP server list from
the rendered config at startup, so there is no hot reload: apply a change with
`ordo render` and then recreate `model-gateway`.

## Security

| Script | Purpose |
|--------|---------|
| `ssrf-egress-block.sh` | iptables rules blocking SSRF from MCP / agent containers to private ranges and cloud metadata. Linux engine only, run by hand (no bring-up step applies it). |
| `ssrf-egress-block.ps1` | Prints advice only; blocks nothing. Docker Desktop's engine iptables are not reachable from Windows or a user WSL distro. |

## ComfyUI

| Script | Purpose |
|--------|---------|
| `comfyui/workflows/minimax-music3.json` | The Music3 workflow the `song-gen` plugin declares (`workflow:` in `services/song-gen/plugin.yaml`, which also lists the model URLs under `weights:`). |
| `comfyui/workflows/minimax-h3-image.json` | The MiniMax-H3-Image workflow (text to image and editing) the `image-gen` plugin declares (`services/image-gen/plugin.yaml`, which also lists the pinned model URLs and sha256s). Hermes' `image_generate` tool runs it through the GPU gate. |

There is no ComfyUI model downloader script. Add a model with the `download_comfyui_model` MCP
tool (`services/comfyui-mcp`, arguments `url` + `category`), which has ops-controller
(`POST /models/download`) fetch the file into ComfyUI's models directory.

## Model Downloads

GGUF model provisioning is **`ordo fetch`** (checksum-mandatory, offline-capable). There is no
GGUF pull script or pull route in the control plane.

## Usage

From the repo root:

**Windows (PowerShell):**
```powershell
$env:BASE_PATH = "F:/ordo-ai-stack"
.\scripts\smoke_test.ps1
```

**Linux/Mac:**
```bash
export BASE_PATH="$HOME/ordo-ai-stack"
./scripts/smoke_test.sh
```
