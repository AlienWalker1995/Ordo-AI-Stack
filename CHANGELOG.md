# Changelog

All notable changes to this project are documented here. The format is loosely based on [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

### Added
- **The dashboard can show cards for services the stack does not run.** `extra_service_catalogs:` in `ordo.yaml` lists JSON files kept outside the repo, each `{"cards": [...]}` like a `services/<id>/catalog.json` fragment (a relative path resolves against the checkout, like `SECRETS_SOURCE`). `ordo render` validates the cards and merges them into `out/services-catalog.json`, so a service in another compose project gets a card with a link and a health probe beside the stack's own. Such a card carries display, link and probe fields only (`id`, `name`, `description`, `category`, `order`, `port`, `url`, `check`, `hint`, `notes`, `background`, `tailnet_label`); the render refuses, naming the file and the card, a field that binds a card to a stack service or plugin (`ops_service`, `runs_in`, `plugin`, `sso_port`, `sso_path`, `edge_check`, `has_gpu`) and an id that a stack card, a stack service or another extra card already has, so an external card never gets a start or stop button. Its Open link is its tailnet name when it has a `tailnet_label` and the names layer is on, else its own `url`. The dashboard's definition carries the merged catalog's digest, so `ordo apply` recreates it after a listed file changes. ops-controller cannot read the operator's files from its container: the host's render records the validated cards in `out/extra-service-cards.json` and a control-plane render merges that record. With no catalog listed the render writes what it wrote before. See [Configuration](docs/configuration.md#service-cards-for-services-outside-the-stack).
- **`ordo down` stops the whole stack and keeps its data.** There was no supported way to stop the stack: the docs told the reader to run `docker compose -p ordo down` by hand, which the repository's own rules forbid. `ordo down` runs the whole-project `down` through the argv builder `ordo up` uses (every env file, every profile), so it removes every container of the project and its network. It never removes a volume, bind-mounted data, the rendered config or an image, and it prints the volumes it keeps; there is no option that deletes data. It refuses while the GPU is leased or the lease cannot be read (as ops-controller's own whole-stack down does); `--force` stops anyway. `--dry-run` prints the plan and the compose command. On a host where `ordo deploy` has run it warns that the next change on `origin/main` starts the stack again, because nothing pauses the deploy schedule. See `docs/data.md` (Stopping the stack).
- **The directory the Hermes Webapp reads can be widened, and its file routes are logged.** The agent manifest passes upstream's `HERMES_DASHBOARD_FILES_ROOT` through as a `site:` value. Unset, nothing changes: the Webapp serves only the Hermes home, and a chat link to a file the agent wrote elsewhere answers 403. Set to `/`, downloads and previews work for every path in the container, and every signed-in Webapp user can read what the agent can, the agent's own runtime secrets included (`docs/hermes-agent.md` states what that exposes). The edge now logs every request to the Webapp's file routes (caller, method, path) with the access token and ticket removed. The `vision-preview` plugin makes no copy of an image the Webapp can already read.
- **The Hermes Webapp shows images the agent analysed outside its home.** The Webapp reads files only under the Hermes home, so `vision_analyze` on a file in a mounted project left the chat with "Couldn't load". A new `vision-preview` plugin in the Hermes image copies such an image to `<Hermes home>/cache/vision-previews/` (named by content hash, newest 200 kept) and adds it to the tool result as `image_path`, which the Webapp reads before the call's arguments. What the Webapp may read is not widened. The boot hook enables the plugin once per home (the default home and each profile). Earlier chats keep their broken preview.
- **Memory, the other compose projects and Loki are monitored like the rest of the stack.** ops-controller reports the machine's memory (`ordo_memory_total_bytes`, `ordo_memory_available_bytes`, from `/proc/meminfo`); `MemoryAvailableLow` warns under 10% available for 5 minutes and is critical under 5% for 2 minutes. It reports the containers of every project listed under `managed_projects:` in `ordo.yaml` (`ordo_managed_container_running`, `_unhealthy`, `_exited_with_error`, labelled by project and container); `ManagedContainerUnhealthy` and `ManagedContainerExitedWithError` page on them as the stack's own container alerts do. Loki gets a healthcheck from its own binary (`loki -health`), so `ContainerUnhealthy` covers it.
- **Endpoints outside the stack can page the operator.** `probes:` in `ordo.yaml` lists endpoints by name, each an HTTP URL (up on any status under 400) or a `host:port` TCP connect. ops-controller probes them every 30 seconds from inside the stack's network and reports `ordo_probe_up{probe}` on `/metrics`; the new critical `ProbeDown` alert fires after 5 minutes of failures. The list is read on every round, so an edit needs no restart. It exists because a leftover Docker network took the route to a storage host inside the Docker VM: every network mount hung for hours while each service's own health endpoint answered 200, and nothing alerted (`docs/runbooks/alerting.md`, section 5).
- **Speech can be given a pronunciation lexicon.** The voice plugin gains `tts-lexicon`, a CPU-only pass-through in front of the TTS engine: it replaces every term from the operator's lexicon (`${DATA_PATH}/voice/lexicon/*.json`, re-read on change) with the engine's inline phoneme override, so foreign names are spoken as written in the lexicon instead of by English letter-to-sound rules. A caller opts in by using `http://tts-lexicon:8880/v1`; entries with a symbol the engine cannot speak are rejected and listed at `/_lexicon/status`, and `/_lexicon/draft` drafts entries from the engine's own French, Italian, Spanish and Portuguese front ends. See `docs/configuration.md` (Voice).
- **The agent's docker CLI calls are logged, to measure what it needs before its socket is removed.** The Hermes image installs `/usr/local/bin/docker`, a wrapper that appends one JSON line per call (time, arguments, working directory, uid) to `/opt/data/logs/docker-calls.jsonl`, then runs the real CLI unchanged; values of `-e`/`--env`, `--build-arg` and login passwords are redacted, and the log rolls at 20 MB, keeping seven rotated generations (up to 140 MB). `python3 /opt/ordo/docker_call_summary.py` summarises it across every kept generation (verbs, images, exec targets, target containers). A process that uses the socket without the CLI is not logged. See `docs/runbooks/bounded-hermes.md`.
- **A service can be locked down with one manifest line, and the monitoring services are.** `hardened: true` on a service renders the standard lockdown in one place: every Linux capability dropped, `no-new-privileges`, a process ceiling and a memory ceiling. A hardened service must declare `pids_limit` and `resources.memory` (a render error otherwise), and names any capability it still needs under `cap_add` with the reason beside it. The seven monitoring services (Prometheus, Alertmanager, Grafana, Loki, Alloy, the Docker socket proxy and the GPU exporter) are the first to declare it, with ceilings sized from the live services. Alloy keeps one capability, `DAC_OVERRIDE`: it runs as root over a state directory its image's own user owns. Other services are unchanged until their manifest declares the profile.
- **The operator's canonical folder can be read-only for agents.** `site: MEMORY_VAULT_READONLY_DIRS` lists vault folders (relative to `MEMORY_VAULT_PATH`, comma-separated, for example `notes/Canonical`); the render mounts each a second time, read-only, in the memory-vault MCP server and over every read-write bind of the agent that contains the vault (the code-root mirror, `DATA_PATH`), so the kernel refuses a write made by the folder's own path. On a case-insensitive host filesystem (Windows binds) a differently cased path bypasses the mount, so there it stops accidental and rule-following writes, not a determined one, and the render warns; full enforcement needs the vault outside every read-write bind of the agent, or a case-sensitive filesystem. The agent's Docker socket also lets it bind the folder read-write. Unset adds nothing. Unsafe entries are refused at render, a vault no agent bind contains skips the agent mount with a warning, and the host preflight refuses a listed folder that does not exist so Docker never creates an empty one.
- **The contribution rules are checked, not just written down.** `scripts/ci/pr_rules.py` (standard library only) fails a pull request that does not target the default branch, a commit message or pull request title or body that carries AI-assistant attribution, and an em dash in a commit message, a pull request's title or body, or a tracked Markdown file. It runs in `.githooks/commit-msg` (enable with `git config core.hooksPath .githooks`) and in the new `PR rules` workflow on every pull request. Findings name the place and the rule. The em dashes already in the tracked Markdown files were replaced with plain hyphens. The rules are in `CONTRIBUTING.md`.
- **A guard against publishing anything that identifies the operator.** `scripts/ci/public_hygiene.py` (standard library only) checks tracked files and their paths, commit messages, commit author addresses and a pull request's title and body for a concrete tailnet id, an email outside the placeholder domains, a LAN or tailnet host address, a user's home path, a chat-platform id and any tracked secret-shaped file (`*.sops`, keys, `.env`), plus the operator's own names from a denylist kept outside the repo (`ORDO_HYGIENE_DENYLIST`, a repository secret in CI). It runs in `.githooks/pre-push` (enable with `git config core.hooksPath .githooks`), in the new `Public hygiene` workflow on every pull request and title or body edit, and in the Pytest job. Findings name the place and the kind of thing, never the match. The policy is in `CONTRIBUTING.md`.
- **Search can be scoped to a folder, and a folder can be history.** `qdrant_search` takes `folders` (for example `memory-vault/notes/work`) to search one area of a large vault; with none it searches everything. `RAG_HISTORY_PREFIXES` (default the vault's `archive/`) marks every document under a folder as archived, so old plans and logs leave default search without a frontmatter line per file and return with `include_history`.
- **RAG skips the vault's copies of agent homes.** `memory-vault/agents/` holds the operator's daily copy of the Hermes home: thousands of skill files, scripts and configs. rag-ingestion never walks into it or embeds it, so search stays on notes and docs.
- **RAG search knows which documents to trust.** rag-ingestion stores each chunk's `authority` (`canonical` for the operator's source-of-truth folder, `ephemeral` for the vault inbox, `derived` otherwise), decided by where the file lives so a note cannot promote itself, plus `status` and `last_verified` from its frontmatter. Files already indexed are re-tagged in place at startup, without re-embedding. `qdrant_search` now does three things. It leaves out archived and superseded documents and the inbox unless asked (`include_history`). It ranks a canonical doc above other close matches. It returns each result's provenance, so agents can tell the source of truth from a note that may be stale.
- **MiniMax-H3-Image is the stack's default image model, local and keyless.** A new data-only `image-gen` plugin (beside `song-gen`) declares it: the Comfy-Org repack's int8 DiT and fp16 VAE pinned by revision and sha256, plus the NVFP4 text encoder the MiniMax-H3 video models already use, and the repo-owned workflow `scripts/comfyui/workflows/minimax-h3-image.json` (6 steps, cfg 1, about 4 MP; one graph for text to image and for editing up to 16 pictures). Hermes gets a `comfyui` image_gen backend (`services/hermes/plugins/image_gen/comfyui`) that runs that workflow through the GPU gate, so `image_generate` takes the GPU lease like any render; the boot hook selects it once (`image_gen.provider: comfyui`) when the `image-gen` plugin is enabled and `COMFYUI_URL` is set, and only if no provider is chosen yet. Upstream's default, FAL, needed a paid key the stack does not have, so the tool had no working provider. Needs ComfyUI v0.45.0 or later. The model's licence (MiniMax-H3-Image Community License) excludes the US, EU, UK and South Korea.
- **Hand-edited image files page the operator.** An image can declare the paths it bakes in and nothing may change at run time (`LABEL ordo.immutable-paths="..."`); the Hermes image declares `/opt/hermes`. ops-controller's `/metrics` reports `ordo_container_immutable_files_changed{service}` from `docker diff` (directories and interpreter-written bytecode caches left out, but a rewritten `.pyc` whose source is untouched counts, so a bytecode-only hotfix still pages; the diff runs on ops-controller's own thread - one reading every 5 minutes, or at once when any container of the project is recreated - and a scrape only reads the last one from memory, because a diff took 44 s on 2026-11-08 and read inline pushed every scrape past Prometheus's 30 s timeout; a reading older than 15 minutes, or a failed one, reports the collector as failed instead of serving an old count, and a failed reading is retried within 30 s), and `ImmutableFilesModified` pages when it is above zero for 2 minutes. On 2026-11-06 the agent patched three upstream Hermes modules in its running container as root; nothing noticed, and the next recreate would have silently undone it.
- **RAG search stops returning deleted files.** rag-ingestion now removes the chunks of a file that was deleted, moved or excluded, in a reconcile pass that runs after startup, every 10 minutes (`RAG_RECONCILE_INTERVAL_SEC`) and at once when a watch event reports an indexed file gone; a missing or empty mount is skipped, a loose file under the always-present watch root counts as genuinely gone, and a pass that would delete over half the index is refused on any index of three or more sources (`RAG_RECONCILE_ALLOW_MASS_DELETE=1` overrides; smaller indexes always reconcile). Frontmatter `status` is normalised (`archived # old` is archived, `deprecated` and `obsolete` count as archived) and a `last_verified` more than one day ahead of the container's clock is dropped. Search results show a non-canonical note's date as `claimed_last_verified`, and a canonical hit is boosted only when it is within 0.03 of the best match.

### Changed
- **The CI workflows run with less.** Every workflow's token is read-only by default, and only the jobs that list a pull request's changed files add `pull-requests: read`. No checkout leaves its token in the git config. A new push to a pull request cancels that pull request's superseded runs (runs on `main` are never cancelled), and every job has a timeout. The secret scan's TruffleHog image is pinned to the release of the pinned action (3.88.26, by digest) instead of `latest`. The `Public hygiene` workflow keeps the target branch's checker outside the pull request's checkout and runs it in Python's isolated mode, reading the files from the head commit. `CONTRIBUTING.md` states that the repository is one person's showcase and takes no outside pull requests or issues, and `SECURITY.md` names the private reporting channel (the repository's Security tab).
- **The first-run docs say what a new user needs and gets, and the installers say how to run `ordo`.** The README gains a Requirements section (operating systems, Docker with the WSL 2 backend on Windows, the NVIDIA Container Toolkit for GPU work, Python 3.11 or newer, model download sizes taken from the catalog), the `ordo up --core` and "Chat only" smaller starts beside `--all`, the two addresses a local-only install publishes with the dashboard sign-in link `ordo up` prints, the per-service Stop on the dashboard's Services page, and what the default agent container is granted (the host Docker socket, the `CODE_ROOT` folder and the data folder). Both installers now end by printing the command that runs `ordo` from the virtualenv on that platform, since it is not on `PATH`. Corrected along the way: `BASE_PATH` is recorded by `ordo init` and has no default, the dashboard's local sign-in token, the Caddy version in the deployment models page, the model gateway's missing manifest path, and a ComfyUI address that only exists with remote access on.
- **The Hermes web UI and desktop apps are served by the gateway's Webapp.** Hermes 1.0 deprecated its separate `hermes dashboard` service, so the agent no longer starts it (`HERMES_DASHBOARD=1` is gone from the agent's environment). With the `hermes-dashboard` plugin on, the agent's boot hook writes Hermes's `webapp:` config (enabled, `0.0.0.0`, the same port 9119, the edge's `https://hermes.<tailnet>` address as `public_url`) and the gateway serves the Webapp on its own listener; with the plugin off the hook sets `webapp.enabled: false`. Nothing changes at the edge: the address, Caddy's `:8447` site, the Google sign-in and the two `HERMES_DASHBOARD_OIDC_*` secrets are the same, and the agent's healthcheck still requires `/api/status` to answer. An open browser tab or desktop app may ask for one new sign-in.
- **Hermes Agent v1.0.0**, upstream's first release out of beta, pinned by release tag and digest (from v0.23.5). What an operator will notice: a turn Hermes starts by itself (a cron job, a Kanban wake, a webhook) now refuses `gh pr merge`, `gh api` writes, `gh release` and a push to `main`/`master` (`approvals.unattended_mode`, default `deny`); a person's own chat is unchanged. Subagents have no step cap unless `delegation.max_iterations` is set. Dashboard and desktop chats run in the profile's gateway. `/reload-mcp` and `/reload-skills` are now `/reload mcp` and `/reload skills`. Generic webhook senders must sign with `X-Webhook-Signature-V2` and `X-Webhook-Timestamp`. The first boot migrates the home's config (version 54 to 57): take `ordo backup --only agent` before `ordo apply`.
- **ComfyUI no longer holds the gateway's master key or an ops-controller token.** ComfyUI runs third-party custom nodes, so it now gets its own virtual key (`LITELLM_KEY_COMFYUI`, delivered as `MODEL_GATEWAY_KEY`) that can call `local-chat` and nothing else. The ops-controller admin token is removed from it: nothing in ComfyUI called ops-controller. The caption-refine node's `api_key` widget defaults to empty and treats the old default `local` as empty, so saved workflows use the container's key. Mint the key once before deploying: `ordo secrets set LITELLM_KEY_COMFYUI --generate`.
- **The CPU fallback runs Qwen4-35B-A3B Uncensored (Q4_K_M), and every llama.cpp backend moves to release v1.1.1.** The fallback now answers what the abliterated GPU model answers: no refusal on 8 prompts a stock model declines, thinking off and on. The model needs the `qwen4exp` architecture, so the CPU, CUDA, ROCm and Vulkan server images move from build 11552 to v1.1.1 (build 12977), each pinned by digest; EmbeddingGemma 2 embeddings on the new build match the old (cosine 0.9999 on the same inputs), so the index is not re-embedded. The 36 GB file is memory-mapped and its n-gram embedding table is read from disk on demand (`--load-mode mmap --lazy-mode auto`): 15.7 GiB resident, 27 GiB in use with the KV and prompt caches. Its vision projector and its MTP head are separate pinned files; a catalog model can now pin an MTP head (`mtp:`) that `ordo fetch` provisions like a projector, and declare the RAM its weights hold when that differs from the file size (`resident_gb`), which is what `ordo doctor` and the manifest report as the fallback's weights. Measured against the Qwen3.8 Distill it replaces, same host and prompt, 24 threads: prefill 164 tok/s against 224, decode 21 tok/s against 23. A reload after the idle unload takes about 11 s. The model's chat template accepts only `low`, `high` and `xhigh` as `reasoning_effort`; the gateway already drops that field for the CPU deployments. The plugin now asks for 40 GB of RAM instead of 33.
- **The notes folder is synced by the official LiveSync CLI on the host, not by a bridge container.** `ordo notes-sync` runs `livesync-cli` (pinned by digest in `services/obsidian-livesync/cli.json`) as a native process on the notes folder, so the folder is read on NTFS directly: no bind mount to vanish or go stale, no polling, no patched source. A marker file (`notes/.ordo-notes-root`) stops it from syncing a folder that is not the vault. The `livesync-bridge` image, its delete guard, its patches and the `LSB_DELETE_*` settings are removed; the sync reaches CouchDB through the edge's `/couchdb` route like the Obsidian devices (CouchDB publishes no host port, Caddy stays the only service that does), the supervisor stops the CLI so it closes its database (it is killed only after 30 seconds; a SIGTERM or Ctrl+Break to the supervisor itself stops the CLI the same way before the pass exits), the marker guard is re-checked on every tick while the CLI runs (a folder swapped mid-run stops the CLI and ends the pass until the next scheduled tick), an interrupted first fetch resumes on the next pass, and `NotesBridgeRestarted` goes with the container. The CLI daemon never settles a conflict (an edit against a move of the same file, or two edits), so the supervisor looks for them every five minutes and settles each with the CLI's `resolve`, keeping every edit: an edit against a deletion keeps the edit, two edits keep one at the path and the other as `<name>.conflict-<revision>.<ext>`. `services/obsidian-livesync/proof.sh` proves the sync against a throwaway CouchDB. The edge refuses CouchDB's admin API (`/_node`, `/_config`, `/_all_dbs`, ...) even with the admin login, and CouchDB's settings are written by its own entrypoint at every start. Notes sync needs the edge on (`ordo remote enable`): it reaches CouchDB through `/couchdb` like the Obsidian devices and exits with an explanation when the edge is off, where the bridge worked edge-off over the internal network. Cut-over steps: `docs/runbooks/notes-sync.md`.
- **The PRDs and decision records left this repo.** `docs/canonical/` (formerly `docs/product requirements docs/`) is removed: product requirement docs, vision docs and decision records are the operator's and live outside the repo. Links to them are gone; contributor rules they carried are in `CONTRIBUTING.md`. Search takes its source-of-truth folder from `RAG_CANONICAL_PREFIXES`.
- **The canonical folder is the operator's choice.** Search no longer treats this repo's `docs/canonical/` as the source of truth. `RAG_CANONICAL_PREFIXES` names the folder (default: the vault's `notes/Ordo/Canonical/`); a document is canonical because it lives there, never because of its own frontmatter.
- **Security bumps: Hermes Agent v0.23.5, Open WebUI v0.13.5, Grafana 13.3.2**, each pinned by digest. Hermes moves from v0.23.0 to v0.23.5 (v0.23.2 and v0.23.3 carry security fixes) and is now pinned by upstream's release tag plus digest instead of `:stable` plus digest. On this release every `hermes` command prints `install out of sync (pnpm: not installed or outdated)` on stderr: an upstream defect in the published image (NousResearch/hermes-agent#161394), cosmetic, stdout is unaffected. Grafana 13.3.2 fixes CVE-2026-107561 and CVE-2026-88960. Open WebUI 0.13.0, 0.13.1 and 0.13.5 each carry security fixes. **Open WebUI 0.13.5 converts the chat history in `webui.db` on first start (ten schema migrations from 0.12.5, one way): run `ordo backup` before this deploys, because 0.12.5 cannot read the converted database.** Its `ENABLE_PERSISTENT_CONFIG` semantics are unchanged, so env stays the only source of its settings.
- **ComfyUI pinned to v0.45.2.** v0.45.0 is the first release that runs MiniMax-H3-Image natively; P-H3-Image keeps working.
- **ComfyUI pinned to v0.44.0**, the first release that runs P-H3-Image natively.
- **Hermes Agent pinned to v0.23.0** (upstream `nousresearch/hermes-agent:stable`, by digest). Also drops the temporary `GATEWAY_HEALTH_URL` dashboard workaround, which only compensated for the 0.21.7-0.22.0 bug where the gateway's own launcher was not recognised as a running gateway; that recognition now ships upstream, so the dashboard reports gateway status directly.

### Removed
- **The tracked `secrets/.env.sops`.** `.gitignore` already said only `secrets/README.md` is tracked; the encrypted file had been force-added. The operator's store is the private SOPS file `site: SECRETS_SOURCE` names. Fixture and example names taken from the operator's own projects were replaced with generic ones.
- **The GPU pin's 503 hook in the model gateway.** It existed only so a client using `local-chat-gpu`
  as its primary could fail over to its own chain; clients now use `local-chat` and the gateway
  routes, and which deployment served a request is visible in Langfuse, the response header,
  Grafana, the dashboard and the CPU-fallback alert. A request to `local-chat-gpu` while the GPU
  model is away gets the upstream error again.

### Fixed
- **The edge's SSO-free `/llm/*` route proxies only the API.** The route lets API clients reach LiteLLM without Google sign-in, and it forwarded every path the gateway serves except `/metrics`: the admin UI, its settings and sign-in endpoints, the route listing and the OpenAPI document answered without a key. It is now an allowlist: `/llm/v1/*`, where every route checks the bearer key, is proxied, and every other path answers 404. The admin UI stays on its SSO-gated port. A client whose base URL is `/llm` without `/v1` must move to the documented `/llm/v1`.
- **`ordo render` refuses a source the stack cannot start from, and the package declares Python 3.11.** A render from a source that sets no `BASE_PATH` or `DATA_PATH` (the public example, so a bare `ordo render` on a fresh checkout) used to succeed, and the stack then failed at `docker compose` with "BASE_PATH must be set". The render now checks every value the rendered compose guards with `${VAR:?}` or `${VAR?}`: when the source leaves one unset it writes nothing and names the keys and `ordo init`, which records them. `--allow-unset` writes the render anyway, for checking a template; CI's example smoke passes it. `pyproject.toml` said `requires-python >=3.10` while the code uses `datetime.UTC` (3.11), so pip would install a CLI that fails under 3.10; it now says `>=3.11`, as the README, the installers and the linter target already did.
- **The `Public hygiene` check runs again.** The workflow had stopped starting: it used the `pull_request_target` event, which GitHub now blocks on public repositories unless an Actions policy allows it, so every run ended in a startup failure and no pull request's files, commits, title or body were checked in CI. It now runs on `pull_request`, like the `PR rules` workflow. A pull request from a branch of the repository is still checked against the operator's denylist; one from a fork or from Dependabot receives no secret and is checked for the generic shapes only.
- **The test suites collect and pass on a Windows host.** The main suite stopped at collection there: a `skipif` in `tests/test_comfyui_custom_node_pins.py` called `os.geteuid`, which Windows does not have. The tests that run `boot.sh` functions now skip on Windows with the reason (they need `bash` and `python3` on PATH, and `boot.sh` runs only in the Linux ComfyUI container). The Claude Code and Codex wrapper tests passed a backslash path into a `sh` script, which dropped the separators; they now pass it in POSIX form and compare the derived folder with the `HOME` the CLI received. `tests/test_service_catalog_wiring.py` read the checkout's own `out/`, so it skipped on a fresh clone and failed after a default render (`html-video` is opt-in); it now renders a stack with every card's plugin in memory. `test_a_killed_pass_holds_no_lock` asked for the lock once, right after the killed process was reaped; in a Windows virtualenv that process is a launcher and the interpreter holding the lock ends about a millisecond later, so the test now waits for the release. `ordo deploy`'s lock itself is unchanged: the lock is free as soon as the interpreter is gone.
- **`ordo backup` no longer fills the Docker data disk.** A volume snapshot streams through a helper container's stdout, and Docker's default log driver also wrote that stream, JSON-escaped at about four times its size, into the container's log. Backing up a 100 GB volume grew the Docker disk by over 100 GB and took the engine down. The helper now runs with `--log-driver none`.
- **A deploy no longer fails because the agent is still booting.** The agent's healthcheck start period was 90 s, but its boot hooks ran 158 s before the dashboard answered on 2026-12-05, while a deploy recreated the engines beside it. Docker marked the agent `unhealthy` mid-boot, the deploy's closing `ordo doctor` reported it, and the deploy runner recorded a good deploy as failed and stopped retrying that commit. The start period is now 300 s, the window `ordo doctor` already waits for a starting container; a probe that passes still ends it at once.
- **A killed test run no longer leaves its throwaway containers on the host for days.** The backend contract suite starts `ordo-contract-*` compose projects on the real docker engine; a run that is killed runs no teardown, and only the next run of that suite's docker half removed what it left. On a host that also runs the stack those containers showed in the dashboard's Services table and, through their Homepage labels, as extra groups in the Overview's launcher. Every pytest session now removes contract projects older than two hours at its start (`tests/contract_projects.py`, `tests/conftest.py`).
- **`RAG_COLLECTION` now reaches the search server.** `mcp-qdrant-rag` hard-coded `documents`, so an operator who set `RAG_COLLECTION` had rag-ingestion writing one collection while `qdrant_search` read another and found nothing. Its manifest now takes the same `${RAG_COLLECTION:-documents}` the ingester uses, and `tests/substrate/test_rag_collection_agreement.py` renders both with a custom name and asserts they resolve the same collection. `docs/configuration.md` also says the chunk size and overlap are counted in words, as the ingester splits on whitespace, not tokens.
- **The RAG canonical default named a folder the vault does not have.** `RAG_CANONICAL_PREFIXES` shipped with `memory-vault/notes/canonical/`; the canonical docs live in `notes/Ordo/Canonical/` and the match is case-sensitive, so on a deployment that did not set the variable no document ever earned `authority: canonical` (no boost, every date reported as `claimed_last_verified`). Code and docs now default to the real folder, and `META_VERSION` 4 re-tags the already-indexed chunks in place, without re-embedding.
- **Hermes crash loop after the v0.23.0 bump.** 0.23 moved Langfuse out of core into the official `langfuse` catalog plugin, so the boot hook's `hermes pm install --extra langfuse` failed and stopped the container. The hook now runs `hermes plugins install langfuse --yes-deps --no-enable` once (an install failure is logged and the agent still starts) and enables `langfuse`; existing homes keep their `observability/langfuse` entry, which upstream aliases.
- **The Overview's status line and counts now cover every container on the host, not only the ordo project.** `/api/overview` reuses the Services table's rows (the same ops-controller reads, no second docker call): `services` gains `by_project: {project: {total, up, failed, unhealthy}}`, the "N of M containers up" count includes every project (finished one-shot jobs still leave the total), and a crashed or unhealthy container outside ordo lands in Needs attention naming its project (a crash is critical, an unhealthy healthcheck a warning; stopping or finishing one is not a problem). When ops-controller's host-wide `GET /containers` cannot be read, the response says so (`host_containers: "down"`, counts keep what was still read) and the status line reports the gap instead of claiming all normal by omission. Ordo semantics are unchanged: a GPU resident lent to a render stays a non-problem.
- Keep dashboard throughput medians across model swaps by tracking GPU chat, CPU fallback, and embedding samples by role, migrating v3 history, and marking thin medians provisional. A model file the render no longer names is not migrated into a role (it could have served on either chat engine), so it keeps its per-file history only and the affected role median starts fresh after the migration. At most one request per 30 s waits on the migration, and only for the bounded 5 s `/model-config` read: one attempt at a time, with a 30 s cooldown after a failed read; while it waits the store stays v3-shaped on disk, so a restart retries the migration instead of losing it.

### Changed
- **The CPU fallback unloads its model when idle** (`--sleep-idle-seconds 600`). After 10 minutes
  without a request llama.cpp frees the weights (~21 GB resident -> ~2-3 GB) and reloads them on the
  next request, which waits ~20 s longer (measured 22.0 s cold vs 2.5 s warm). The container stays up,
  and `/health`, `/v1/models` and `/metrics` answer while it sleeps without waking it.
- **The three inference services are named by their role slots, not by engine.** The compose services - and every derived container, network alias, API route, Prometheus job name and `resident=` label, Grafana dashboard query, dashboard card, scheduler/broker resident key, LiteLLM endpoint and documentation reference - rename from `llamacpp`, `llamacpp-cpu`, `llamacpp-embed` to `inference-engine-gpu`, `inference-engine-cpu`, `inference-engine-embed`. Engines rotate (the GPU side ran the llama.cpp CUDA build before becoming NInfer); the slot contract does not. Old spelling deliberately kept: the `llamacpp-patched` build context and image, the `scripts/llamacpp/` launcher directory (mounted at `/llamacpp-scripts`), the `LLAMACPP_*` environment variable names, and the upstream `llamacpp:` Prometheus metric prefix (a constant baked into the binary - series keep it; only job labels change, so dashboards' history ends at this rename). Containers get new IDs (`ordo-inference-engine-gpu-1`); a future second accelerator promotes to ordinals (`inference-engine-gpu-1/-2`) rather than a new technology name.
- **The Services page lists every container on the host in one flat list.** Containers of other
  compose projects appear beside ordo's (sorted ordo first, then by project and name), with no
  group headers or collapsed sections, and the filter matches name or project. Each row says what
  can act on it: ordo services keep start, stop and restart; a project listed in
  `managed_projects:` gets logs and restart through new `/api/ops/projects/{project}/containers/{name}/`
  proxies; the agent and ops-controller read "Host only", probe-only cards "Link only", and any
  other project "Not managed" with the `ordo.yaml` change that would manage it. ops-controller's
  host-wide `GET /containers` rows gain `status_text` (docker's Status), so those rows show uptime
  and tell a finished job from a crash.
- **The CPU fallback decodes speculatively with its MTP head** (`--spec-type draft-mtp
  --spec-draft-n-max 2`). The distill GGUF ships the head; llama.cpp ignored it without the flag.
- **Voice runs on the lightest, fastest engines measured on the GTX 1070.** TTS is Kokoro-82M
  again (kokoro-fastapi, digest-pinned): a sentence's first audio in 0.15-0.3 s warm with about
  0.8 GB of VRAM, against 0.9-1.9 s and about 7 GB for Chatterbox Turbo, which is removed with its
  first-party image, its `pcm` patch and per-profile cloned voices. STT is
  `faster-whisper-base.en`: as accurate as `small` on the stack's vocabulary, 0.35 s per clip
  against 0.59 s.
- **The CPU fallback runs the Qwen3.8-35B-A3B Distill (IQ4_XS) with 2048-token batches.** Same
  qwen35moe architecture and 262,144-token window as the Qwen3.6 UD-Q4_K_M it replaces, 2.3 GiB
  smaller, and better on this host's agent eval (21/24 tool cases against 19/24, first token of an
  8k prompt in 99 s against 110 s). `--batch-size`/`--ubatch-size 2048` adds 17% prefill at the same
  12 threads; the thread budget stays at 12 because more tripped the UPS during renders.

### Added
- **Overview body and GPU lease history.** Below the KPI band the Overview shows Model usage
  (speed by role, the 24 h token trend, active models) beside Capacity (GPU cards, host CPU,
  memory and disk meters). Activity is grouped (consecutive identical events become one row with
  a count) behind kind chips, and GPU leases now appear in it with holder and duration. The
  broker records which residents were out of the GPU as a lease starts (`evicted` on each
  `/jobs/history` record), so a lease row can say the chat model was evicted. The quick links
  block leaves the Overview; the command palette and Services cover it.
- **The dashboard gains a Logs page: dependency failures and request traces.** A new "Logs" tab (after Performance) polls `GET /api/diagnostics` every 10 s and shows, per dependency (per target for PROBE and EDGE), its current status, last ok, last failure (code and time) and failures in a row, plus a recent-failures table (time, code, target, elapsed, trace id, detail, newest first; elapsed in whole ms under 10 s, else seconds) with a filter box matching code, dependency or trace id, an honest empty state ("No dependency failures recorded since the dashboard started") and a short legend: the KINDs and the DEPs, each with what it means. Statuses render as text, not colour only; below the `lg` breakpoint the tables become cards, as on the Services page. Error toasts (Services actions, model switch, delete and benchmark) and the Unavailable panel now show the failure code and trace id in a muted caption: `X-Trace-Id` from the header, and `code` from the error body, which the `/api/ops/*` proxy, the orchestration routes' 502s and the benchmark now include when a recorded dependency failure caused the error (`detail` is unchanged).
- **Every remaining dashboard outbound helper records its failures** (completing slice 1's diagnostics): the hub service liveness checks record under PROBE, one status per card (with their own explicit 3 s timeout, no longer inheriting the shared client's 30 s; a 5xx answer records HTTP5XX and reads down), the caddy tailnet checks under EDGE, one status per card's `edge_check` and one for the SSO identity DNS lookup (`dns:caddy`), so one healthy target never resets another's failure count, the orchestration routes' raw ops-controller clients and the ComfyUI queue probe under OPS/COMFYUI, the readiness sync probes under GATEWAY/COMFYUI, the Qdrant collection count under QDRANT, the throughput benchmark under GATEWAY, and `_live_gpus` records a 200-without-an-object-body as `DEP-OPS-BADPAYLOAD`. A 4xx other than AUTH still means the dependency answered, so those mark ok; each helper keeps its degrade-don't-500 behaviour.
- **Dashboard dependency diagnostics: stable error codes, trace ids and a failure ring.** The central dashboard helpers (`_ops_request`, `_get_json`) now log one `WARNING` line per failure with a stable `DEP-<DEP>-<KIND>` code (`DEP` in OPS, GATEWAY, PROMETHEUS, GRAFANA, COMFYUI, LLAMACPP-GPU, LLAMACPP-CPU, LLAMACPP-EMBED, QDRANT, EDGE, PROBE, FS; `KIND` in UNREACHABLE, TIMEOUT, HTTP5XX, BADPAYLOAD, AUTH, NOTCONFIGURED) and the request's trace id, instead of nothing or `DEBUG`. Every response carries `X-Trace-Id` (a sane inbound `X-Request-ID` is reused), ops-controller calls send it as `X-Request-ID`, and the global 500 body includes it as `trace_id`. Failures are recorded in an in-memory ring (cap 200) with per-dependency last-ok / last-failure / consecutive-failure state, served by the new open read `GET /api/diagnostics`; details are sanitized before they enter the ring (exception class plus a summary, URLs stripped). The central helpers route through it: `_ops_request` records every timeout, connection error, 5xx or AUTH answer and unparseable body (a 4xx other than AUTH means the dependency answered, so it marks ok), and `_get_json` (Prometheus, Grafana, ComfyUI history, the llama.cpp `/v1/models` reads) does the same; the service-pressure endpoint goes through `_ops_request` too. The remaining outbound helpers joined in the next entry, so every DEP in the table is instrumented now except FS, which stays reserved for filesystem faults and reads `unknown` until something records it. Degrade-don't-500 is unchanged: pages still get 200 with unavailable data.
- **The dashboard sees the model's live work.** The gateway's throughput callback reports each
  attempt's start and end (caller key alias, model group, engine, prompt and completion tokens,
  outcome, fallback hop) to the new token-gated `POST /api/work/events`, and `GET /api/work` returns
  what is in flight, a five-minute per-caller summary, and the CPU fallback's prefill progress from
  its `/slots`. In memory only: a dashboard restart starts empty.
- **ComfyUI custom node packs are pinned by commit and reconciled on boot.** The packs the stack's
  graphs import are declared with a full commit SHA in `scripts/comfyui/custom_nodes.json`, and the
  boot script moves each one back to its pin - cloning a missing pack, fetching and detaching a
  drifted one - the same way the app checkout is reconciled to `COMFYUI_APP_REF`. A declared pack
  that cannot reach its ref stops the boot instead of starting ComfyUI on node code nobody pinned:
  a crash-looping container is a visible problem, a silently-drifted pack is not. When a listed
  pack has drifted, boot moves it back to its pin and discards local edits to its tracked files
  (in a pack that is already a git checkout, untracked files such as downloaded weights are left
  in place); a pack without `.git` is replaced wholesale, so move any weights out of its directory
  before listing it. Packs the file does not list are left alone.
- **`ordo deploy` rescues changes made on the deploy checkout outside a pull request.** An agent
  committed a ComfyUI pin bump straight to the checkout's `main`, and every deploy waited on it
  indefinitely. Once such changes stop changing for 30 minutes, the runner replays them onto
  `origin/main` as one commit (no local history is published), secret-scans exactly that commit
  (TruffleHog, the release CI pins), pushes it to a `deploy-rescue/` branch and opens a pull request;
  deploys hold while it is open, and once it is merged or closed the checkout is reset to
  `origin/main` and deploying resumes. A local commit a pull request already holds follows that pull
  request. Nothing is discarded that is not already on GitHub.
- **`local-chat-gpu`: a stable GPU-only chat alias, plus a CPU-fallback alert.** The gateway now
  serves `local-chat-gpu`, the GPU chat model pinned with no CPU failover (it errors while the
  model is evicted for a render instead of silently moving to the CPU), beside the existing
  `local-chat` auto-routing alias and the `local-chat-cpu` stable CPU pin. Hermes's key grants both
  pins so the agent can run the GPU pin as its primary with the CPU pin as its announced first
  fallback. A new `ChatServedByCpuFallback` warning alerts to Discord when chat is served by the
  CPU fallback (the GPU model evicted for a GPU lease, usually a render) and sends a resolved
  notification when the GPU model is back.

### Fixed
- **The Services page says when its data is stale, shows Hermes once, and works by keyboard.** A
  failed refresh keeps the list and reads "Last updated HH:MM:SS, retrying" (the reason on hover);
  CPU and memory do the same, also once nothing has replaced them for 60 s. An unmeasured value is
  a dash that says why, and an unavailable pressure source is one note with its reason. A catalog
  card can name the container it runs in (`runs_in`), so the Hermes card and the `agent` container
  are one row (Open link, the container's state, Host only). Table headers carry `scope="col"`, the
  notes describe the list, Clear returns focus to the filter, and text inputs keep the focus ring.
- **The Services logs drawer reads only what is new and keeps the reader's place.** It reads the
  newest 300 lines once, then every 3 s only the lines after the last answer's `last_ts` (the
  dashboard's logs proxies now forward `since` as well as `tail`, and answer 400 for a bad one),
  appends them and keeps the newest 1000, saying when older lines were dropped or ops-controller
  cut an answer. Opening another row aborts the read in flight and starts empty ("Loading logs…",
  then "No log output yet" for an empty container); a failed refresh keeps the text and gives the
  reason; reading pauses while the tab is hidden. It follows the end only while the reader is
  there ("Jump to latest (N new)" otherwise, and a "Follow logs" toggle), labels the real line
  count and newest time instead of "last 300 lines", and can copy or download the buffer. Against
  an ops-controller without the cursor it reads the whole tail each time, never repeating a line;
  incremental reads use the `since`/`last_ts` cursor that **PR #399** adds to ops-controller, so
  against an older deployment without it the drawer stays in this degraded mode.
- **A Services action reads as done only once the table shows it.** Each row has its own action
  state, so a second click no longer clears the first row's pending state: the row says
  Starting…, Stopping… or Restarting… with its buttons held, and the table is re-read (every 2 s
  for a minute, then every 5 s, not while the tab is hidden) until the row shows the result; only
  then is "started", "stopped" or "restarted" reported. A timeout or a 503 from the proxy is
  checked against the table instead of reported as a failure; a refusal shows its reason (from
  `detail`, `detail.error` or `error`) on the row and in the toast; after 180 s without the result
  the row says what it last saw, and that note clears (with the action reported done) if a later
  read shows the result. Stop and restart ask in an in-app dialog instead of the browser's
  `confirm()`.
- **The Services page reports what it knows, not a guess.** A refused start, stop, restart or
  logs call shows the control plane's reason instead of "HTTP 409" (ops-controller answers
  `{"error": ...}`, which the proxy dropped); lifecycle calls wait 180 s instead of 30 s, so a 40 s
  restart no longer reads as a failure, and a timeout names the call and says it may still be
  running. Per-service CPU and memory that nobody measured are null with a `reason` (not measured,
  container not running, source unavailable) instead of 0.0, and VRAM is null until ops-controller
  measures it. With the control plane down, container rows are `unknown` with no actions instead of
  Stopped with a Start button, and the table says `control_plane: "down"`.
- **A render error in one part of the dashboard no longer blanks the whole app.** A throw inside a
  page or the command palette used to unmount everything below the header. Each region now has its
  own error boundary with a named recovery action (retry the page, close the palette); the banners
  hide themselves rather than crash the content.
- **Host-step banners survive two open tabs.** Two tabs share one storage key, so a write replaced
  what the other tab stored: a step added in one tab vanished from the other, and a dismiss could
  resurrect a step the other tab had closed. Writes now merge against the storage snapshot this
  tab last wrote or adopted (keeping a step the other tab added since then, dropping one we
  deliberately dismissed), each tab adopts foreign writes through the `storage` event, and the
  stored shape is versioned and validated on read. The storage key moved to `ordo.hostSteps.v1`;
  on first load a pending step left under the old `ordo.hostSteps` key is adopted once and the
  old key removed, so an upgrade does not clear the queue. Clearing site data while a tab is open
  is not read as a dismissal: the tab keeps its steps and writes them back.
- **Service logs show stderr, honor `tail` and can be polled.** `GET /services/{id}/logs` dropped
  its query string, so the dashboard always got 100 lines, and read only the container's stdout, so
  the drawer stayed empty for services that log to stderr (llama.cpp, caddy, uvicorn). It now merges
  both streams in time order, takes `tail` (1-1000, default 200) and `since` (RFC 3339 or `10m`),
  caps the body at 256 KiB and answers `last_ts` for the next poll; the managed-project logs route
  takes the same parameters. A lifecycle verb on `agent` or `ops-controller` is now 403 instead of
  500, a malformed service name 400, and logs of a service with no container 404.
- **Streamed speech starts with the first sentence again.** Hermes asks the TTS endpoint for raw
  `pcm` one sentence at a time (desktop speak-stream and Discord voice), but Chatterbox-TTS-Server
  accepts only wav, opus and mp3: every streamed reply was refused (422) and spoken only after the
  whole reply had been written and synthesized. The interim fix patched the Chatterbox image to
  accept `pcm`; TTS is now Kokoro, which answers raw `pcm` natively, so the patch goes away.
- **A line-ending rule change rebuilds the images it affects.** An image's tag is the last commit to
  its build inputs, which did not include `.gitattributes`: after #382 turned the agent's wrappers LF,
  `ordo build` still called the CRLF image "up to date". `.gitattributes` is now an input of every
  first-party image (a one-time retag of all of them).
- **The agent image's build context checks out LF on Windows.** `.gitattributes` listed the agent's
  wrappers one by one, so the new `github-app-token` was written with CRLF on the Windows host and the
  image shipped a shebang ending in a carriage return ("not found"). One rule now covers
  `services/hermes/**`, and a test fails on any tracked file there without `eol=lf`.
- **A changed service catalog recreates the dashboard.** The dashboard reads `out/services-catalog.json`
  once, at start, through a bind compose does not hash, so `ordo apply` never recreated it for a card
  change: after the voice service moved to Chatterbox on :8004 the TTS card kept probing Kokoro on
  :8880 ("All connection attempts failed"). Its definition now carries the catalog's digest.
- **`ordo secrets set` refuses a multi-line value.** The store holds one `KEY=value` per line, so a
  pasted PEM key would be written as one broken line plus stray lines. The error names the key and
  says to base64-encode the value onto one line.
- **Claude Code can only run on the subscription.** Its managed settings, which outrank any caller
  setting, force the Claude login and Anthropic's endpoint. Hermes had run the binary directly with
  `ANTHROPIC_BASE_URL` at the stack's LiteLLM gateway to use the local model, failing with 401s.
- **Caddy no longer hot-reloads the Caddyfile (`--watch` removed).** It bind-mounts the tracked
  checkout file, so every working-tree edit or branch checkout went live the moment it was saved: on
  2026-10-14 an uncommitted edit took the Hermes site down with a 502. A Caddyfile change now reaches
  caddy only through `ordo apply`, which recreates it from the file's content digest label.

### Removed
- **The dashboard's Media page and Settings drawer.** The dashboard is the stack's orchestration
  plane: Overview, Services, Models, Performance and the Ctrl/Cmd K palette. Media (ComfyUI queue,
  recent outputs, GPU lease history, ComfyUI model files) and Settings (MCP server toggles, ComfyUI
  custom-node requirements) duplicated tools that own those jobs: manage MCP servers in the LiteLLM
  UI or `ordo.yaml`'s `plugins:` list, and media in ComfyUI. Their routes are retired (`/api/media`,
  `/api/media/view`, `/api/comfyui/models`, `DELETE /api/comfyui/models/{category}/{filename}`,
  `/api/comfyui/install-node-requirements`, `/api/mcp/*`, `/api/orchestration/gpu/history`), as are
  the dashboard's `comfyui-models` and `out/mcp` mounts and its `MODELS_DIR` and `MCP_SERVERS_PATH`
  env. ComfyUI restart stays on its Services card, and renders and leases stay in Overview's
  activity feed. Old `#media` links land on Overview, `#comfyui` on Services.

### Added
- **`ordo deploy` keeps the stack on `origin/main`.** A merged PR used to wait for the operator to run
  `ordo apply`. A scheduled task (`ordo deploy --install-schedule`) now runs a pass every 2 minutes:
  when main moved it fast-forwards the checkout, builds and applies, but waits while the checkout is
  off a clean `main`, a GPU lease is held, an eval is running or the agent is mid-turn. Deploys,
  failures and hour-long waits are posted to the alert Discord channel; a failure is never retried.
- **ops-controller restarts an idle ComfyUI that holds a lot of RAM.** Between leases, after the GPU
  has been quiet for 10 minutes, when ComfyUI holds 12 GiB or more and its own queue is empty, with the
  last checks and the restart under the lock every lease transition takes. It replaces the Hermes
  cron (`scripts/hermes/comfyui_idle_reclaim.sh`, removed) that polled every 30 minutes and could race
  a lease admitted between its checks and its restart.
- **The weekly storage purge expires unrendered reel drafts after 3 days.** `data/drafts-pending/` held
  272 news-story drafts, 254 older than 3 days and too stale to render.
- **Hermes can act on GitHub as the operator's GitHub App.** `github-app-token <owner/repo>` in the
  agent image prints a one-hour token scoped to one repository, from the `GITHUB_APP_ID` and
  `GITHUB_APP_PRIVATE_KEY` file secrets (read per call, never in the environment). The app is its own
  identity, so it can approve the operator's pull requests. Optional; unset, it exits 78 with the steps.
- **Service cards can probe through the edge.** A card's `edge_check: <path>` is probed the way users
  reach it: Caddy's TLS listener on its edge port, the tailnet certificate verified, the UI's public
  host in `Host`. The Hermes card uses it, so it goes red when the Hermes site returns an error, not
  only when the process is down (it read healthy through a 502 on 2026-10-14).
- **Hermes can delegate coding to Codex.** The agent image pins the Codex CLI and ships upstream's
  `codex` skill with this stack's notes. `codex` runs on the operator's ChatGPT subscription, signed in
  once with `codex login --device-auth`; the sign-in stays in `/opt/data/codex`, which the brain backup
  skips. Not signed in, `codex` exits 78 with the command.
- **The Hermes dashboard runs inside the agent container.** The web UI and the backend every Hermes
  desktop app connects to is now upstream's s6 `dashboard` service beside the s6-supervised gateways,
  switched on by the `hermes-dashboard` plugin (`HERMES_DASHBOARD=1`); the separate `hermes-dashboard`
  container in Caddy's network namespace is gone. Desktop sessions have the gateway's tools (Docker,
  `/c/dev`, Claude Code, Codex), and the desktop app's gateway status and start/stop/restart act on the
  real gateways through s6. From the old container they reported the gateway stopped, and Start would
  have launched a second gateway there. Caddy's `:8447` proxies `agent:9119`. `GATEWAY_HEALTH_URL` covers an upstream bug (0.21.7-0.22.0 do
  not recognise their own launcher's command line as a gateway) until it is fixed.
- **Hermes can delegate coding to Claude Code.** The agent image pins the Claude Code CLI and ships
  upstream's `claude-code` skill with this stack's notes (scratch worktrees, scoped `--allowedTools`,
  no GPU, no secrets, verify the diff). `claude` runs on the operator's Claude subscription: the
  `CLAUDE_CODE_OAUTH_TOKEN` file secret (`claude setup-token`) is read per call by the wrapper and never
  bridged into the agent's environment. Unset, `claude` exits 78 with the setup steps.
- **`html-video`: HTML/CSS/SVG animations to RGBA video.** An opt-in CPU service
  (`services/html-video`, headless Chromium from the digest-pinned Playwright image) that renders a
  CSS-animated card to a PNG-in-MOV clip with alpha, a still, or a contact sheet of frames, stepping
  every animation to each frame's timestamp so the frames are deterministic. Nine templates (`stat`,
  `versus`, `list`, `flow`, `quote`, `bars`, `timeline`, `meter`, `headline`; `GET /templates` is the
  contract, data is validated and autoescaped) in four themes (`paper`, `chalk`, `blueprint`,
  `neon`), plus a design kit (`GET /design`: motion classes, components, rules, a skeleton and
  examples) for bespoke cards sent as raw `html`, which must animate with CSS (scripts are refused).
  Callers render a `sheet` to review the motion in one image before rendering the clip. Profile
  `media`, no host port.
- **ops-controller applies every source change it makes.** A model switch, a plugin enable or
  disable and the dashboard's MCP toggle now write `ordo.yaml`, render, and recreate exactly the
  changed set (`ordo/render/changed_set.py`, shared with `ordo apply`), GPU-lease checked; a failed
  apply restores the previous source and re-applies it. What ops-controller cannot restart (itself,
  the agent, a service missing its secrets) is returned as `restart_required_on_host` with the
  `ordo apply --only ...` command. New `POST /apply` (dry run supported, audited). The dashboard's
  hardcoded switch list and `hermes_restart_needed`, and the MCP toggle's "recreate model-gateway"
  hint, are gone. model-gateway and model-gateway-keys carry a digest of `out/model-gateway/`, so an
  MCP change is in the changed set. A disable under `plugins: auto` is refused (it could not persist).
- **Secrets as files.** A service reads a secret from a read-only file whenever its software can:
  its manifest lists the key under `secret_files:` (a key name, or `{key, env, prefix}` for the name
  the image reads), `ordo secrets materialize` writes every declared file to `out/secrets/` plus a
  digest per key to `out/secret-files.env`, and the render mounts it at
  `/run/secrets/<key lowercased>` with only the path in the environment. `docker inspect` of those
  containers no longer shows the value. Converted: ops-controller, dashboard, the ComfyUI gate,
  mcp-comfyui, mcp-orchestration, mcp-n8n, model-gateway and model-gateway-keys (the LiteLLM
  master key, salt, DB password, consumer keys, Langfuse pair and Google client), litellm-db and
  langfuse-db (`POSTGRES_PASSWORD_FILE`), oauth2-proxy (client secret and cookie secret),
  langfuse-clickhouse, langfuse-minio, langfuse-minio-lifecycle, langfuse-retention, evals,
  livesync-bridge and the tailnet sidecars (`TS_AUTHKEY=file:`). Our services read secrets with one
  helper per language (`ordo/secret_env.py`, `ordo/secret-env.sh`). The agent's two file secrets
  move to the same declaration, so their files are renamed `discord_bot_token` and
  `github_backup_pat`. Software with no file option keeps `KEY: ${KEY}` (see
  `tests/substrate/test_secret_scoping.py` ENV_SPEC).
- **One secret store: `ordo secrets`.** Every secret value lives in one SOPS (age) encrypted
  dotenv file in a private repo, named by `site: SECRETS_SOURCE` (documented default
  `../ordo-secrets/secrets.env.sops`). `ordo secrets materialize` writes `out/secrets.env`
  (exactly the keys the render needs) and the agent's file secrets (`out/secrets/*`) from it;
  `set KEY --from-stdin|--generate`, `rotate KEY...|--internal`, `list` and a one-time `import` edit
  or show it by key name only, and print the `ordo recreate --reading` that applies a change.
  `ordo init`, `ordo remote enable|disable` and `ordo up` (the local sign-in secret) write to the
  store and then materialize. Without `SECRETS_SOURCE`, `out/secrets.env` stays the store.
  `scripts/secrets/decrypt.sh` (the V1 runtime dir) and `scripts/secrets/rotate-internal.sh` are
  removed, and `site: OPERATOR_SECRETS_DIR` is retired (a render refuses it; `import` migrates it).
  See `docs/runbooks/secrets.md`.
- **`ordo build`: first-party images tagged by commit.** The stack's own images (`ordo/<name>`)
  no longer float on `:latest`. `ordo build` tags each one with the short sha of the last commit
  that changed its build context (`-dirty` for uncommitted changes), skips tags that already exist,
  moves `ordo/<name>:current`, and records the tag in `out/images.json`. Every render (host and
  ops-controller) writes the recorded tag into the compose, so `docker inspect` names the commit
  and a rollback is a re-render. `ordo up` builds missing first-party images first (`--no-build`
  skips it), so a fresh install is `ordo init` + `ordo up`. `scripts/rebuild-local-images.sh` is
  removed.
- **Eval harness for the model and for Hermes (`evals` plugin, opt-in).** Six suites measure the
  `local-chat` model (IFEval at 60 prompts, 40 function-calling cases, 40 exact-answer reasoning
  items, and a private set of real operator asks) and the Hermes harness (15 tasks with an
  OUT-OF-BAND check of what actually happened, and 8 impossible tasks that measure hallucinated
  completion), with trajectory metrics from Hermes's `state.db` for every harness item. Hermes is
  driven over its built-in OpenAI-compatible API server, enabled only when `HERMES_API_SERVER_KEY`
  is set (internal network, no host port, no Caddy route). Rubric items are graded by a
  human-in-the-loop Claude Code session through files: the runner writes `judge_queue.jsonl` and
  `ingest-grades` validates the grades back in - the harness never calls a judge model. Results land
  as Langfuse datasets, dataset runs and scores, and as one row per metric in `history.jsonl` for a
  future leaderboard. The runner is a one-shot container (`restart: "no"`), holds no Docker socket,
  requests no GPU and asks for no ComfyUI work. See `services/evals/README.md`.
- **Self-hosted Langfuse tracing (`langfuse` plugin, opt-in).** Six digest-pinned services
  (web, worker, Postgres, ClickHouse, Redis, MinIO) run Langfuse v4 behind the `langfuse`
  compose profile with unattended headless init: the org, project, admin user and project
  API key pair are created on first boot, so there is no click-through setup and the key pair
  is known to the render before the server exists. Reached like every other UI: SSO-gated on
  Caddy `:8450` and `https://langfuse.<tailnet>.ts.net/`, with no host port of its own. Hermes
  sends turns, LLM calls and tool calls through its bundled `observability/langfuse` plugin
  (the SDK is now in the image and the plugin is enabled once a key is present); tracing is
  fail-open, with no `depends_on`, so Langfuse being off or down never affects the agent.
  The plugin is the first `default: false` one, so `plugins: auto` will not enable it. See
  `services/langfuse/README.md`.
- **Gateway-wide Langfuse tracing.** With the `langfuse` plugin enabled, `model-gateway` now sends
  every LLM call it serves (Hermes, Open WebUI, n8n, edge clients) to Langfuse through LiteLLM's
  `langfuse_otel` callback, one generation per call with input, output, usage, cost and the
  virtual key alias (`litellm.key_alias`), under the environment `gateway`. The renderer adds the
  callback and its env only while the plugin is enabled (`ordo/compose.py::GATEWAY_LANGFUSE_ENV`,
  appended by the new `services/model-gateway/add_callbacks.py` entrypoint step), so the gateway
  template never requires the plugin. Hermes's own traces move to the environment `hermes`
  (was `ordo`). LiteLLM 1.100.1 has no open-source way to exclude one key from a callback, so
  Hermes's LLM calls appear once in each environment: filter dashboards by environment.
  LiteLLM's background health probes are kept out of the logging callbacks
  (`model_info.health_check_params: {"no-log": true}` on every local deployment); they were
  57 percent of all observations and still run for health-based routing.
- **90-day retention for tracing data.** LiteLLM deletes spend-log rows older than 90 days daily
  at 04:30 UTC (`maximum_spend_logs_retention_period` / `maximum_spend_logs_cleanup_cron`; the
  daily aggregate spend tables are kept). The langfuse plugin gains `langfuse-retention`, a
  digest-pinned, self-scheduling job (daily 04:45 UTC) that deletes Langfuse traces older than
  `LANGFUSE_RETENTION_DAYS` (default 90, override from `site:`) through the public API, since
  self-hosted retention is an Enterprise feature; and `langfuse-minio-lifecycle`, a one-shot
  that sets a matching expiry rule on the `langfuse` MinIO bucket. Plugin services can now
  declare a compose `restart:` policy (`no`, `on-failure`, `unless-stopped`).
- **LiteLLM admin UI Google SSO.** The operator can now sign into the LiteLLM admin UI with the
  same Google identity the edge already gates, instead of a second `admin` + `LITELLM_MASTER_KEY`
  login. No new secret: the renderer maps the edge's existing Google OAuth client onto
  `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` (`ordo/render.py::litellm_google_sso_env`), and
  derives `PROXY_BASE_URL` from the same edge wiring `LANGFUSE_PUBLIC_URL` uses. A new optional
  `site.LITELLM_ADMIN_IDENTITY` key (rendered as `PROXY_ADMIN_ID`) names the Google identity
  LiteLLM promotes to `proxy_admin`. Rendered only while `edge` is enabled and an operator-facing
  URL is known; with `edge` disabled, none of it renders and the master-key login (kept as the
  break-glass path) is unchanged. Requires one manual step in Google Cloud Console: add
  `<PROXY_BASE_URL>/sso/callback` as an authorized redirect URI on the existing OAuth client. See
  `services/model-gateway/README.md#signing-in`.
- **Electricity-derived per-token cost for local models.** `ordo.yaml`'s new optional `cost:`
  block (`usd_per_kwh`, `inference_watts`, `prompt_tokens_per_second`,
  `output_tokens_per_second`) derives a real `input_cost_per_token` / `output_cost_per_token`
  for `local-chat`, the GPU pin, the CPU pin, and `local-embed`, so LiteLLM's spend-per-key and
  the `x-litellm-response-cost` header are meaningful instead of always $0. Computed once by
  `ordo/render.py::local_token_costs`, flows through `.env` (`LOCAL_INPUT_COST_PER_TOKEN` /
  `LOCAL_OUTPUT_COST_PER_TOKEN`) into `litellm_config.yaml` via the model-gateway entrypoint's
  existing placeholder-substitution mechanism. Leave `cost:` unset for the unchanged $0/token
  default.

### Fixed
- **The embedder is declared CPU-only, as it runs.** `llamacpp-embed` runs llama.cpp's CPU build
  but was pinned to the 5090 and declared a 1 GB preemptible GPU resident: the scheduler budgeted
  VRAM it never used, every render stopped retrieval for nothing, and the dashboard listed
  Embeddings as a 5090 tenant. It now reserves no GPU and is no resident.
- **The dashboard's GPU chat speed is the engine's real speed.** The model gateway's throughput
  sample divided output tokens by the whole request, so time queued and reading the prompt counted
  as generation: a GPU decoding at 206 tok/s showed as 17 tok/s. Samples now take the engine's own
  `timings.predicted_per_second` (llama.cpp and NInfer both send it), else first token to end for a
  streamed reply, and skip a request with neither. The store version bump drops the old samples.
  The Overview's GPU sparkline was empty since NInfer became the GPU engine (it serves no
  `/metrics`); it now reads the gateway's output-token rate, as the Grafana GPU panels do.
- **Rotating OPS_CONTROLLER_TOKEN no longer locks the host out of its own deploy.** The token is
  a file under /run/secrets, bind-mounted from the host; `ordo secrets rotate` rewrote it, but
  ops-controller kept the value it read at startup. The host's lease probe (which reads the
  same file) then got 401, so `ordo apply` and `ordo recreate --reading` both refused as lease
  unknown. ops-controller now re-reads the file on every request (keeping the last good value if
  a read fails or is empty), so a rotation takes effect at once.
- **Removing a plugin stops its services on every apply path.** ops-controller's disable stopped
  them, but a plugin removed from `ordo.yaml` followed by `ordo apply` (or `POST /apply`) left its
  containers running indefinitely. Both executors now stop every service the render no longer
  defines that is not already stopped, crash loops included (stopped, not removed: its volumes
  stay); `--only` leaves them as they are.
- **ops-controller now checks Open WebUI's model connection after recreating it.** Only the host's
  `ordo apply` (through `ordo doctor`) probed whether Open WebUI's scoped key can list the default
  chat and embedding models, so enabling the open-webui plugin, or any control-plane apply that
  recreated it, reported ok with a chat UI that listed no models. The same probe (now
  `ordo/render/open_webui_probe.py`) runs after such an apply, and a failure, or a probe that could
  not run, is reported in the response's `warnings` (the recreate itself stands).
- **ops-controller no longer recreates a service onto an unbuilt first-party image.** A plugin
  enabled from the dashboard or Hermes (rag's `rag-ingestion`) names an image built from this
  checkout; before any `ordo build` compose tried to pull it and the apply failed. Such a service is
  now left to the host (`ordo apply --only <service>`, which builds it first); a missing third-party
  image is still pulled.
- **ops-controller no longer starts a service onto a missing model file.** Only a model switch
  checked the models volume, and only for the chat model; enabling a plugin (rag's llamacpp-embed)
  or any other post-render recreate could start a model server whose file was never fetched, and
  it crash-looped. Every changed service that loads a model file the volume lacks is now left to
  the host (`restart_required_on_host`, `ordo apply --only <service>`, which fetches it first).
- **Apply no longer leaves stale one-shot job containers behind.** A changed one-shot job (the
  evals runner, `restart: "no"`) was only reported, so its `Created` container kept the old image
  after every apply and declared config and containers disagreed (`ordo-evals-1` on an older
  `ordo/evals` tag). `ordo apply` and ops-controller's post-render apply now share
  `changed_set.stale_one_shot_jobs` and remove each stopped job container whose config or image the
  render moved past (`docker compose rm`, never a start; `run --rm` creates a fresh one). A running
  job is left alone and reported. ops-controller returns them as `removed_jobs` / `running_jobs`.
- **Open WebUI uses the declared connection on every start.** With persistent config on (the
  image default) Open WebUI read env only on first launch, so a first-launch placeholder key in
  webui.db outlived every scoped key the render declared: LiteLLM refused it and the chat UI listed
  no models. The manifest now sets `ENABLE_PERSISTENT_CONFIG=false` (v0.11.3 has no per-setting
  override), embeds through the `local-embed` alias its scoped key may use (the GGUF filename got a
  403), and declares the settings that lived only in webui.db (SearXNG web search when
  `searxng-web` is enabled, the TTS engine, user webhooks). Admin-UI changes now last until the
  next restart. `ordo doctor` checks that the running container's key lists the default chat and
  embedding models on model-gateway.

### Changed
- **Hermes Agent v0.21.7, on upstream's own image, unmodified.** The agent image is now
  `nousresearch/hermes-agent` (pinned by digest, asserted at build time against the commit in
  `HERMES_PINNED_SHA`) plus this stack's layer, instead of a from-source build that re-created
  upstream's packaging and patched its code. Upstream now owns Python 3.14, the locked venv, the
  package manager, SQLite, the s6-overlay boot (UID remap, ownership, gateway supervision and
  reaping) and the install stamp. The stack's layer adds libopus (Discord voice), the `ops-router`
  plugin, the ComfyUI skill notes, the seed `SOUL.md` and one boot hook (`ordo-init.sh`, run as
  `/etc/cont-init.d/50-ordo`) that configures Hermes through its CLI; the old entrypoint is gone.
  Every source patch is gone too: auxiliary tasks run on `provider: main` (kept on the local
  model instead of `auto`, which can pick any other signed-in provider), checkpoints stay off by config, the ComfyUI notes pass `--host "$COMFYUI_URL"`, the
  Langfuse SDK comes from upstream's `langfuse` extra via `hermes pm install`, and upstream now
  keeps reasoning-only stops private, budgets the compaction tail by tokens and delivers any file
  type through `MEDIA:` tags. Dropped as upstream's design: a quote-reply @mention answers inline,
  and `/voice join` sets the channel to speak every reply (run `/voice on` after joining). The
  brain volume mounts at upstream's `/opt/data` and stays at `/home/hermes/.hermes` for the
  brain's own absolute paths; `HERMES_UID=1000` keeps its ownership. The agent manifest gains
  `init: false` (the image's s6 is PID 1) and `command: [gateway, run]`. Upstream migrates
  `config.yaml` (schema 21 -> 50) on first boot and logs each change.
- **The push-through plugin is retired; its rule lives in `SOUL.md`.** The plugin only appended a
  fixed "execute, don't propose" reminder to every model call, which the seeded `SOUL.md` already
  states. Existing homes keep their `SOUL.md`; drop `push-through` from `plugins.enabled`.
- **RAG embeddings are EmbeddingGemma 2.** `llamacpp-embed` serves `embeddinggemma-2-Q8_0.gguf`
  (768-dim, 8K context, text only) instead of nomic-embed-text v1.5. On the live index (2,494
  chunks, 60 generated questions) the right chunk landed in the top 5 for 80% of questions, up
  from 60%. rag-ingestion, the qdrant-rag MCP and Open WebUI send the model's document and query
  prompts. Each point records its `embed_model`, and rag-ingestion drops and re-embeds a collection
  written by another model, so a model swap never mixes vector spaces. Every llama.cpp backend
  moves to upstream build b11552 (the first with EmbeddingGemma 2 plus its embeddings fix);
  llamacpp-cpu passes `--load-mode none`, since that build removed `--no-mmap`.
- **One live GPU reader, NVIDIA and AMD.** Live GPU telemetry was read twice, NVIDIA only:
  ops-controller's `/registry/gpus` and the dashboard's own NVML + nvidia-smi probes, so on an AMD
  host every live GPU view said "no GPU". `ordo/render/gpu_live.py` now reads every card (nvidia-smi,
  or the amdgpu sysfs files, which containers see without rocm-smi; the AMD path has not run on real
  AMD hardware) and reports used VRAM as unknown when the driver's reading is not credible.
  ops-controller serves it at the new `GET /gpus` and derives `/registry/gpus` from it (same shape).
  The dashboard's `/api/hardware` GPU fields come from `GET /gpus` (same shape, `source:
  "ops-controller"`); its `_probe_gpu`, `gpu_stats.py` and `nvidia-ml-py` are gone, and it no longer
  reserves a `utility` GPU.
- **The SSO allowlist lives in the operator source.** It was a tracked file
  (`auth/oauth2-proxy/emails.txt`) that the operator edited under `skip-worktree`, so a stash or a
  fresh clone put back the deny-everyone placeholder. It is now `site: SSO_ALLOWED_EMAILS`
  (comma-separated, set by `ordo remote enable`); the render writes `out/oauth2-proxy/emails.txt` and
  labels oauth2-proxy with its digest, so an edit plus `ordo apply` recreates it. The edge stays off
  until the key is set. Upgrading: copy the addresses from the old file into that key before
  `ordo apply`.
- **ops-controller audits every state-changing call.** The audit log recorded two actions
  (ComfyUI pip installs and the GPU-assign 410s), so lifecycle and compose verbs, model switches,
  plugin changes and GPU leases left no trace. Every `POST` now leaves exactly one record, written
  in one place (`ControlPlane.handle()`), whatever its outcome: success, dry run, `401` without the
  bearer, `409` during a lease, `400` without `confirm`, or failure. Each record names the caller
  (the new `X-Actor` header, which the dashboard, Hermes, gpu-gate and comfyui-mcp now send), the
  action and target, the HTTP status, `dry_run`/`confirm` and a short error; never a header, a
  credential or other body fields. Reads are not recorded. The log rotates at 10 MB and keeps five
  generations (it kept one at 50 MB); `GET /audit` reads across them and bounds `limit` to 1..1000.
  The dashboard's activity feed titles the new actions and leaves lease calls to the lease history.
  The existing record format is unchanged (new fields only), so old records still read back.
- **Each service receives only the derived config it reads.** No service loads the rendered `.env`
  as an `env_file` any more; it stays the compose interpolation source (`--env-file`). A service
  lists the derived keys it reads (`derived_env:` in its manifest, or the core lists in
  `ordo/compose.py`) and the render passes exactly those as `KEY: ${KEY?...}`, which fails the compose
  call if the key is missing from `.env`. Changing one derived key (a model switch, a plugin's
  `*_ENABLED` flag) now recreates only the services that read it, instead of all 43. The agent and
  hermes-dashboard declare the gated `COMFYUI_URL` explicitly, so the dialogue publisher and the
  comfyui skill can no longer lose it and fall back to a direct ComfyUI address. A manifest that
  declares `env_file` is rejected. `tests/substrate/test_env_scoping.py` pins the per-service contract.
- **LiteLLM MCP gateway migration (2026-09-12).** The Docker `mcp-gateway` service is gone; its
  job is now done by **LiteLLM's own MCP gateway**, served by `model-gateway` at `/mcp` alongside
  `/v1/*`. `model-gateway` runs **LiteLLM v1.100.1 pinned by digest** with hardened proxy settings
  (`LITELLM_MODE=PRODUCTION`, `STORE_MODEL_IN_DB=False` so models and MCP servers stay in the
  rendered config, `require_key_mcp_access_defined: true`), backed by a new Postgres service
  **`litellm-db`** (volume `litellm-db-data`) holding virtual keys, teams and spend. Auth moved
  from one shared master key to **per-consumer virtual keys** (`LITELLM_KEY_HERMES`,
  `_OPEN_WEBUI`, `_AUTOMATION`, `_EDGE`), each carrying its own model and MCP grants and
  provisioned by the **`model-gateway-keys`** one-shot from the rendered
  `out/model-gateway/keys.json`. `LITELLM_SALT_KEY` is deliberately excluded from rotation: it
  encrypts credentials stored in the DB.
  **MCP servers are now first-class services.** The seven registered servers (comfyui,
  orchestration, qdrant-rag, n8n, searxng, codebase-memory, memory-vault) render as long-lived
  compose services **`mcp-<server_id>`** on a second network **`ordo-mcp-net`** (`internal: true`),
  joined only by `model-gateway`, from a new **`kind: mcp`** manifest schema (`transport`, `port`,
  `path`, `network: internal|stack`, `env`, `secrets`, `volumes`, `healthcheck`, `timeout`,
  `allowed_tools`, `tools`). No container in the tool path mounts the Docker socket any more.
  `ordo render` emits `out/model-gateway/mcp_servers.yaml` (merged into the LiteLLM config by the
  entrypoint) and `out/mcp/servers.json` (the rendered server list; the native-mode checklist
  points operators at it).
  **Stdio-only upstreams are bridged, not spawned.** `codebase-memory`, `memory-vault` and the new
  `n8n-mcp` image (`ordo/n8n-mcp`, built over `ghcr.io/czlonkowski/n8n-mcp:2.84.1`) each run
  `mcp-proxy --stateless --pass-environment` in front of the upstream stdio server on port 9000:
  LiteLLM's outbound MCP client re-initialises per operation and holds no session, so a
  session-ful HTTP upstream (n8n-mcp's own `MCP_MODE=http`) cannot be used and no bearer secret
  (`N8N_MCP_AUTH_TOKEN`) is needed.
  **Tool names.** LiteLLM namespaces tools `<litellm_name>-<tool>`, where `litellm_name` is the
  server id with hyphens replaced by underscores, so Hermes sees `gateway__memory_vault-read_note`
  rather than the old aggregated `gateway__call`.
  **Outage root cause.** Three MCP images (orchestration, qdrant-rag, comfyui) crash-looped on
  first bring-up because their unbounded `mcp>=` requirement pulled **mcp 2.0**, whose import
  surface the pinned servers and `mcp-proxy` do not support. Fixed by pinning **`mcp==1.30.0`**
  (with `httpx==0.28.1` and `mcp-proxy==0.12.0`) in every MCP image; "pin, don't float" now
  applies to the Python deps inside the images, not just the images themselves.
  **Dashboard + edge.** The dashboard's orchestration-readiness probe checks MCP health through
  LiteLLM's aggregate `/mcp` (`tools/list` plus the `litellm.ai/server_outcomes` meta), not from
  container status; `ops-api` inventories MCP containers by the compose label `ordo.mcp=true`.
  The Caddy edge's `/mcp` route now proxies `model-gateway` and authenticates with a LiteLLM key
  (`LITELLM_KEY_EDGE`).
  **Retired with the old gateway:** `MCP_GATEWAY_TOKEN`, `data/mcp/servers.txt`,
  `registry-custom.yaml`, `out/mcp-registry.yaml`, `scripts/mcp_add.sh` / `scripts/mcp_add.ps1`,
  and the `longLived` / `disableNetwork` / `PLACEHOLDER_*` catalog keys (now rejected by the
  renderer). Enabling or disabling a server is an edit to `ordo.yaml`'s `plugins:` list, applied
  by `ordo render` plus a `model-gateway` recreate: LiteLLM reads config-file MCP servers at
  startup, so there is no hot reload.
- model-gateway trusts the edge's forwarded headers (FORWARDED_ALLOW_IPS=*) so the admin UI
  login works through SSO; the dashboard Open link now targets /ui/.
- **Virtual-key bootstrap reconciles by ALIAS against LiteLLM's real shapes (2026-09-12).**
  `bootstrap_keys.py` compared LiteLLM's stored MCP grants (opaque HASHED server ids) against the
  declared server NAMES, so every key looked drifted and was deleted and regenerated on every boot,
  stranding any consumer still holding the previous value. The reconcile now maps stored ids back
  through `GET /v1/mcp/server` (fetched once per run) and looks a consumer up by `key_alias` via
  `/key/list?return_full_object=true`: an up-to-date key is `unchanged`, a changed secret is
  `rotated` (the old key is DELETED by its token hash, so rotation actually revokes it instead of
  leaving both live), drifted grants are `regenerated`, and a value already registered under a
  different alias raises instead of deleting another consumer's key.
- **The edge no longer exposes LiteLLM `/metrics` (2026-09-12).** `/llm/*` bypasses SSO for
  programmatic clients and LiteLLM's Prometheus endpoint needs no key
  (`require_auth_for_metrics_endpoint: false`), so `https://<host>/llm/metrics` served key aliases,
  user emails and client IPs to anyone on the tailnet. The `/llm/*` handler now answers 404 for
  `/metrics` and `/metrics/*` before the proxy; the in-network Prometheus scrape is unaffected.
- **`litellm_key.models` is fail-closed.** LiteLLM reads an empty `models` list as access to EVERY
  model, so `ordo render` now rejects an absent or empty list and validates every name against the
  `model_list` in `services/model-gateway/litellm_config.yaml`; `bootstrap_keys.desired_payload`
  refuses an empty list too.
- **`ordo/comfyui-mcp` pins every requirement.** `requests==2.34.2` and `Pillow==12.3.0` join the
  existing `mcp==1.30.0` pin, upstream's dev-only `pytest` is dropped from the image, and the build
  fails if any floating `>=` requirement survives.
- **The default MCP healthcheck lives in the renderer.** `ordo.compose.default_mcp_healthcheck`
  emits one HTTP probe (`urllib.request.urlopen`; any HTTP status is healthy, a connection error is
  not) for every image-backed MCP service, replacing six hand-copied `socket.create_connection`
  probes in the manifests. A manifest `healthcheck:` stays available as an override, which only
  searxng-mcp needs (that image ships node, not python3).
- **A `litellm_name` collision fails the render.** Two server_ids collapsing to one LiteLLM name
  (`a-b` and `a_b`) silently dropped a server from the name-keyed fragment; it is now a `ValueError`
  naming both ids, as the component doc already promised.

### Removed
- **n8n.** The `automation` plugin (the n8n service, its `:8445` edge site, the `/n8n/webhook/*`
  and `/n8n/rest/oauth2-credential/callback*` passthroughs and legacy `/n8n` redirect, the `n8n`
  tailnet sidecar, the `n8n-data` volume) and the `n8n` MCP bridge (`ordo/n8n-mcp`, `N8N_API_KEY`,
  `LITELLM_KEY_AUTOMATION`) are gone, along with `scripts/n8n/bootstrap_owner.py`, the wizard's
  `automation` capability and the evals `n8n_health` check (item `ops-14`). Nothing in the stack
  depended on it; workflows that used it moved to plain code. Caddy now publishes eight ports.
- **The runtime model registry file (`data/ops-controller/model-registry.json`).** It was a
  second, hand-edited record of which GGUF and vision projector llama.cpp serves, with no writer
  since GPU assignment went 410. ops-controller's `/registry/models` and `/registry/gpus` now
  derive every record from the current render on each call (same response shape, plus a
  `local-chat-cpu` record), and `/model-config` adds `active_mmproj` and `model_files` (every file
  a rendered service loads). The dashboard's model-file delete guard protects exactly those files
  (chat model, projector, CPU fallback, embeddings) plus whatever a server has loaded, so a
  switch to a model with a different projector protects the new one. `ordo/model_registry.py`
  and the `MODEL_REGISTRY_PATH` env are gone; the file on disk is ignored and can be deleted.
- **Media worker service retired (2026-07-28).** The headless dashboard "media worker"
  (`services/worker/` plugin, container `worker`, image `ordo/worker`) - a durable SQLite-queue
  job processor that drove ComfyUI render + publish jobs and cron-style schedules - is gone. It
  had processed nothing since 2026-06-14 (0 schedules, 0 outbox rows): the live reel pipeline is
  driven entirely by **Hermes cron + the direct `render_publish_dialogue.py` script** (ComfyUI +
  an `ops-controller` GPU lease + an n8n webhook), never by this worker. Removed: the plugin
  manifest/Dockerfile/`worker.py` under `services/worker/`, its compose service and `WORKER_*`
  env vars (`WORKER_ENABLED`, `WORKER_POLL_INTERVAL_SEC`, `WORKER_CONCURRENCY`), its dashboard
  health card ("Media Worker"), and its `ops-api` `ALLOWED_SERVICES` / dashboard
  `OPS_SERVICE_MAP` entries. The dashboard Orchestration tab drops its "Recent jobs" panel. The
  worker-backed `/api/orchestration` endpoints (`/run`, `/jobs*`, `/publish/*`, `/schedules*`)
  are retired; the worker-**independent** endpoints stay live - `/readiness`, `/workflows*`,
  `/validate`, `/outputs`, `/comfyui/status`, `/comfyui/restart`, `/registry/*`, `/gpu*` - as
  does the orchestration MCP server's `comfyui_status`/`workflows`/`outputs`/`registry`/`gpu`
  tool surface (its job/schedule/publish tools are dropped with the worker).
- **ai-toolkit plugin retired (2026-07-24, `2cc34e8`).** The `ai-toolkit` service plugin (below)
  is gone from `plugins/`; LTX-trainer is promoted to sole LoRA trainer following the ai-toolkit
  vs. LTX-trainer bake-off. The `:8443` SSO UI and the ai-toolkit-specific GPU lease wiring are
  removed; LTX-trainer uses the same shared `lease-exec` seam.

### Added
- **ai-toolkit plugin**: ostris/ai-toolkit LoRA trainer as a core V2 service. Training runs
  acquire an exclusive primary-GPU lease via ops-controller (new generic `POST /jobs/heartbeat`
  renewable leases + `v2/assets/lease-exec.py` wrapper mounted at the UI's venv-python spawn
  seam). UI at `https://<host>:8443/` (own Caddy site - the prebuilt Next.js app can't serve
  under a subpath; SSO-gated like everything else).

### Changed
- **v2 substrate rebuild + 2026-07-09 cutover - `main` is now production.** The stack was rebuilt on
  a declarative **render-engine substrate** (`v2/`): one source (`v2/ordo.yaml`) regenerates `.env`,
  compose, Hermes context, and the MCP registry into `v2/out/`, so config **drift is structurally
  impossible** (the class of failure - 256K-vs-128K ctx, stale model registry - that motivated the
  rebuild). The **reactive VRAM guardian was removed** and replaced by the proactive `ordo serve`
  **scheduler** (FIFO admission + co-run-when-it-fits + LRU idle-evict), designing out the
  eviction-deadlock outage that triggered the rebuild. GPU work is requested through the
  ops-controller (`POST /jobs`); patched llama.cpp runs on the primary GPU (5090), voice on the
  secondary (1070). The V1-parity dashboard control plane was reinstated on the v2 stack (backend
  service `ops-api`). Agents became **data manifests** under `v2/agents/` with **Hermes as the
  default** agent. Full V1→V2 service map: `v2/PARITY.md`.
  **Cutover (2026-07-09):** an atomic big-bang flip (v2 brought up beside the live stack, validated
  for parity, then flipped) executed after 3 attempts, with **≈3.75 min core chat-path downtime**;
  then **consolidated to a single primary checkout** (`C:\dev\ordo-ai-stack`, one data root at
  `…\data`) with the `C:\dev\ordo-v2` worktree retired. Merged to `main` via **PR #72** (merge commit
  `d115035`). The old V1 stack was kept intact as a rollback asset (containers removed, volumes +
  images retained). See `v2/CUTOVER.md` + `v2/FLIP.md`. The **top-level V1 layout** (root
  `docker-compose.yml`, root `ops-controller/`, root `model-gateway/`, `overrides/`, the guardian) is
  now **LEGACY**, pending a separate deliberate cleanup PR.

### Added
- **Codebase-Memory MCP - opt-in `--profile codebase-memory` code knowledge graph for Hermes.**
  Adds `codebase-memory`, a gateway-spawned stdio MCP server wrapping the upstream
  `DeusData/codebase-memory-mcp` static binary (MIT; bundled offline embeddings, no API
  keys). Gives Hermes structural code navigation (`search_graph`, `trace_path`,
  `get_architecture`, `get_code_snippet`, ...) over the repos under `CODE_ROOT`, mounted
  read-only at `/c/dev`. The SQLite index persists in the `codebase-memory-cache` named
  volume; the spawned container is `longLived` (warm across calls) and `disableNetwork`
  (no egress). Image is checksum-pinned (portable/static build, v0.8.1). Enable with
  `docker compose --profile codebase-memory build codebase-memory-mcp-image` then
  `./scripts/mcp_add.sh codebase-memory` (set `CODE_ROOT` first). Indexing honors
  `.gitignore` + a new root `.cbmignore` (defense-in-depth secret/non-source excludes).
  Also adds an optional **`codebase-memory-ui`** service - the upstream interactive 3D
  graph **visualization** - served at `https://<host>/codebase-memory/` on the shared
  `:443` Google-SSO origin and listed in the dashboard services section. The UI is an
  absolute-asset SPA with no base-path option (its `/assets`/`/api` collide with Open
  WebUI's root), so the image runs nginx that proxies the localhost-only UI and
  `sub_filter`-rewrites its baked paths to the `/codebase-memory/` prefix. It indexes
  the code root (`/c/dev:ro`) in its own process (in-memory; re-index after a restart).
- **Voice STT/TTS services - opt-in `--profile voice` with secondary-GPU pinning.**
  Adds two OpenAI-compatible local speech services: `stt` (`fedirz/faster-whisper-server:latest-cuda`,
  `/v1/audio/transcriptions` at `http://stt:8000/v1`) and `tts` (`ghcr.io/remsky/kokoro-fastapi-gpu:latest`,
  `/v1/audio/speech` at `http://tts:8880/v1`, default voice `af_bella`). Both services are
  internal-only (no host ports, `backend` network), use `profiles: ["voice"]`, and default to
  `STT_COMPUTE_TYPE=int8` for Pascal compatibility. `detect_hardware.py` assigns `stt`/`tts` to
  the secondary GPU (`gpus[-1]`) when more than one GPU is detected, falling back to the primary
  on single-GPU hosts - keeps the primary GPU free for the LLM. The model registry seeds
  `voice-stt` (kind `stt`, `est_vram_gb=2.0`) and `voice-tts` (kind `tts`, `est_vram_gb=1.0`)
  on first run from `STT_MODEL` / `TTS_VOICE` env vars. Both services are in `ALLOWED_SERVICES`
  and `GPU_ASSIGNABLE_SERVICES`. Enable with `docker compose --profile voice up -d`. HF weights
  cached at `${DATA_PATH}/voice/hf-cache`. Images are sha-pinned; NOTE both must run on a
  Pascal-class GPU (no Blackwell kernels), which the registry's secondary-GPU pin handles.
  Hermes wiring: STT (voice memo → text) is fully local via `STT_OPENAI_BASE_URL` set on
  `hermes-gateway`; TTS voice replies use Hermes' default `edge` provider - the current Hermes
  config schema doesn't persist a TTS `base_url`, so local Kokoro isn't Hermes-wired for replies
  (the service is provided for direct/n8n/future use). See `docs/configuration.md`.

- **Model registry - single source of truth for model↔GPU assignment.** `ops-controller/model_registry.py` introduces `ModelRecord` + `ModelRegistry` backed by `data/model-registry.json`. The registry is the *intent layer*: it tracks which model file runs on which GPU UUID, estimated VRAM, enable/disable state, and per-service config (ctx size, mmproj, KV-cache types). `.env` and `overrides/gpu-assignments.yml` are now *derived enforcement* - both are written from registry state, never the other way around. On startup ops-controller reconciles the registry from those files (seed-only: existing records are preserved). REST endpoints `/registry/{models,gpus}` expose full CRUD + GPU-assign + enable/swap; Hermes and the dashboard are equal clients. The legacy `POST /gpu/assign` path keeps the registry in sync after a successful assign so no client ever sees a stale pin. A dependency-free shared formatter module (`ops-controller/gpu_assignments_fmt.py`) ensures `detect_hardware.py`, `model_registry.py`, and `main.py` all emit identical gpu-assignments YAML (single-quoted `device_ids`; double-quoted legacy files are still parsed). `MODEL_REGISTRY_PATH` (default `/data/model-registry.json`) controls the backing store location. Fine-grained GPU pinning for single-model services (`llamacpp`, `llamacpp-embed`); coarse for `comfyui` (multi-model runtime).

- **Playwright registered as a stack-managed MCP server (default-on).** `mcp/gateway/registry-custom.yaml` now pins `playwright` (sha-pinned `mcp/playwright` image) and it is included in the default `MCP_GATEWAY_SERVERS` (`gateway-wrapper.sh`, `docker-compose.yml`, `.env.example`). Previously `playwright` was listed in `data/mcp/servers.txt` but had no local catalog entry, so the gateway resolved it from Docker's **unpinned online catalog** - non-reproducible and leaking orphan `mcp/playwright` containers across gateway reloads. Pinning it here makes the stack own the definition; Hermes keeps its `browser_*` tools. Note: this image exposes `browser_run_code_unsafe` (RCE-equivalent) - acceptable for the single trusted operator, restrict with `--caps` if exposed more widely.

### Removed
- **Retired Tavily scaffolding fully removed.** Tavily was replaced by self-hosted SearXNG on 2026-05-12 and the `secrets/tavily_key.sops` Docker secret was deleted in #38; this removes the remaining re-enable scaffolding so no Tavily API key can be wired back in by accident: the `tavily` block in `mcp/registry.json.example`, the `tavily_key.sops`/`TAVILY_API_KEY` references in `secrets/README.md`, `docs/runbooks/secrets.md`, `docs/configuration.md`, and the security/mcp-gateway PRD docs. The `tvly-` pattern in `scripts/secrets/audit-git-history.sh` is intentionally **kept** as a guard against accidental future key commits. (Upstream Hermes' own built-in Tavily web backend under `vendor/hermes-agent/` is untouched - the stack reaches search via the SearXNG MCP, not that backend.)

### Changed
- **ComfyUI custom-node deps auto-install on container start.** The `comfyui` service's command shim now loops `pip install -r requirements.txt` over each `/root/ComfyUI/custom_nodes/*/` before exec'ing `/runner-scripts/entrypoint.sh`. Previously a manual `pip install` after recreate was required because the deps live on the container's writable layer (e.g. `ordo-comfyui-nodes` needs `faster-whisper`, `edge-tts`, `soundfile` for caption rendering - every recreate wiped those). Idempotent: warm-cache restarts skip already-satisfied specifiers; failures on individual `requirements.txt` files (e.g. `ACE-Step-1`) log `[deps] WARN failed` and continue. The pre-existing manual API at `POST /api/comfyui/install-node-requirements` is unchanged.

### Fixed
- **GitHub-monitor cron no longer blocked by invisible unicode.** `scripts/stack_monitor.py` fetches upstream GitHub release names and commit messages, which routinely embed zero-width / invisible "format" (Cf) characters - most often the ZWJ `U+200D` inside emoji sequences like 👨‍💻. When the JSON report was fed back into Hermes to format for Discord, that invisible unicode tripped the prompt-injection scanner and the whole daily cron failed (`Blocked: prompt contains invisible unicode U+200D`), every run. The monitor now strips all Cf-category characters from the entire output (recursively, both `--json` and human-readable) before emitting; visible text and emoji are unaffected (a ZWJ emoji renders as its component glyphs). Covered by `tests/test_stack_monitor_sanitize.py`.
- **ComfyUI restart storm hardened (status verb + server-side debounce).** During a failed render cron, Hermes tried to recover ComfyUI by hammering guessed paths `POST /api/comfyui/restart` and `GET /api/comfyui/status` against both ops-controller (404) and the dashboard (401), ~every 3s for ~2 min - it had no canonical *status* verb so it improvised raw HTTP. Two fixes: (1) ops-controller `POST /services/{id}/restart` now **debounces** rapid repeats per-service (`OPS_RESTART_DEBOUNCE_SECONDS`, default 20) so a retry-loop collapses into one in-flight restart instead of stacking `docker restart` calls; (2) a new ComfyUI-**independent** health verb - dashboard `GET /api/orchestration/comfyui/status` + orchestration-MCP `comfyui_status` tool - that reports container state + render-queue reachability by querying the dashboard→ops control plane (which stays up when ComfyUI is down), so the agent checks status via a real tool instead of guessing. The `restart_comfyui` tool docstring now points agents at `comfyui_status` rather than tight-looping.
- **Dashboard at `/dash/` renders fully behind SSO front door (#14).** Three coupled bugs prevented the dashboard from working when served at `/dash/`: (a) all `fetch('/api/...')` calls used absolute paths and missed Caddy's `/dash/*` prefix → `index.html` now detects `APP_PREFIX` from `location.pathname` and prepends it inside the `api()` wrapper, the bootstrap `/api/auth/config` fetch, and the favicon link; (b) service-card links pointed at direct upstream ports (e.g. `:8188`) that aren't host-published - `serviceOpenHref` now maps known SSO-gated services (`comfyui` → `/comfy/`, `webui` → `/chat/`, `n8n` → `/n8n/`, `hermes` → `/hermes/`) to their Caddy paths when `APP_PREFIX` is set; (c) `/api/auth/config` advertised `auth_type=bearer` even when the request arrived from the trusted reverse proxy with a verified `X-Forwarded-Email` → endpoint now returns `auth_required=false` on the SSO path so the bearer-token modal doesn't pop up.
- **Caddy `route { forward_auth + handle_path }` pattern restored on main.** The original `handle @auth { forward_auth }` shape was terminal - once `forward_auth` returned 202, the request ended without ever reaching the path-prefix handler, so SSO-gated routes (`/dash/`, `/chat/`, `/n8n/`, `/hermes/`, `/comfy/`) returned an empty 202 instead of the upstream UI. Pairs with the `--email-domain=*` removal in oauth2-proxy (the wildcard bypassed the `--authenticated-emails-file` allowlist).
- **Caddy moved off `frontend` network.** Membership on both `proxy-net` and `frontend` made Docker DNS return whichever IP it picked first for upstream services. When it chose the `frontend` IP, dashboard saw caddy as outside `DASHBOARD_TRUSTED_PROXY_NET=172.24.0.0/16`, refused the `X-Forwarded-Email` header, and 401'd every `/api/*` call. Caddy is the SSO ingress only and reaches every upstream over `proxy-net`; dropping `frontend` membership eliminates the ambiguity.
- **ops-controller Phase 1 + Phase 2 restored (#15).** Post-drain `/free` to release ComfyUI's PyTorch caching-allocator pool and VRAM-pressure watchdog re-enabled.

### Changed
- Hermes Agent migrated from host-mode install to Docker compose services (`hermes-gateway` + `hermes-dashboard`). One `docker compose up -d` now brings the whole stack online atomically. Auto-restart, `depends_on: service_healthy` coordination, internal-DNS health probe from the Ordo dashboard (`http://hermes-dashboard:9119/`). Deletes `scripts/start-hermes-host.sh` and the global `hermes` wrapper at `~/.local/bin/`. Operator runtime state at `data/hermes/` is preserved - Docker-network endpoints are re-seeded on each container start by the entrypoint.

### Changed
- **Compute Pressure overhaul:** `COMPUTE PRESSURE` panel now shows CPU%, RAM%, and (where applicable) VRAM% per toolkit service, sorted by current pressure so the hog is always on top. New ops-controller endpoint `/stats/services` merges `docker stats` with NVML per-PID VRAM. Dashboard proxies via `/api/hardware/service-pressure` (no auth, same pattern as `/api/hardware`). On Windows/WSL2 where per-PID VRAM is unavailable, panel falls back to a single aggregate GPU row. Replaces `/api/hardware/gpu-processes` and the PID-labeling heuristic.

### Security

- **Timing-safe token comparison:** Auth token verification in dashboard and ops-controller now uses `hmac.compare_digest()` instead of `==`, preventing timing side-channel attacks.

- **LLAMACPP_EXTRA_ARGS injection prevention:** `POST /env/set` now validates `LLAMACPP_EXTRA_ARGS` values with a strict character allowlist, preventing shell injection via backtick/subshell syntax when the value is word-split in run scripts.

- **Hardened CSP headers:** Added `connect-src 'self'`, `frame-ancestors 'none'`, `base-uri 'self'`, and `form-action 'self'` directives to Content-Security-Policy.

- **XSS fix in service cards:** Service hint text was injected as raw HTML; now uses `escapeHtml()`.

- **SSRF protection on outbox webhooks:** `publish_enqueue` endpoint now validates webhook URLs against private/reserved IP ranges using `ipaddress` module, preventing SSRF via crafted callback URLs.

- **Non-root ops-controller container:** ops-controller Dockerfile now runs as `appuser` (UID 1000) with docker group access instead of root.

- **Failed-auth logging:** Dashboard and ops-controller now log `AUTH_FAIL` warnings with path, method, and source IP on every rejected authentication attempt, enabling brute-force detection.

- **Audit log value masking:** `env_set` audit entries now log `len=N` instead of the first 80 chars of the value, preventing credential leakage if token-type keys are ever added to the env allowlist.

- **TruffleHog CI pinning:** Secret scanning action pinned from mutable `@main` to release tag `@v3.88.26`, preventing supply-chain attacks via compromised upstream commits.

- **ca-certificates preserved in ops-controller:** `apt-mark manual ca-certificates` prevents auto-removal when curl is purged, ensuring Python HTTPS calls work at runtime.

- **Token leak in services catalog:** The agent gateway token was embedded in the URL returned by the unauthenticated `/api/services` endpoint, leaking the auth token to any client. The token is now stripped from the public URL.

- **Path traversal in workflow templates:** `load_template()` accepted template IDs containing `../`, allowing reads outside the templates directory. Now validates the resolved path stays within the templates root.

### Fixed

- **Gemma token bleeding in `run_workflow`:** Gemma 4 leaks turn-separator tokens (`<|"|>`) into tool-call argument strings, producing values like `"mcp-api/generate_video"` (with surrounding quotes). `comfyui-mcp` now strips Gemma special tokens and balanced surrounding quotes from `workflow_id` before path resolution, so the workflow lookup succeeds regardless of token artifacts.

- **`frames` parameter required in video workflows:** `PARAM_INT_FRAMES` was not in the `optional_params` set, so LTX-2.3 video workflows required explicit `frames` instead of defaulting to 121. Added `frames` to optional params; default 121 (5 s at 24 fps) now applies automatically.

- **Missing `generate_video.wfmeta`:** `mcp-api/generate_video` lacked a sidecar metadata file, so the ComfyUI MCP catalog had no descriptions, defaults, or parameter guidance for video generation. Added `generate_video.wfmeta` with LTX-2.3 defaults (576×1024, 121 frames, 24 fps, cfg=3.5, 40 steps).

- **`ltx-2.3-t2v-basic` missing from default model packs:** The default pull list included `gemma-3-text-encoder-fp4` (wrong filename) but not `ltx-2.3-t2v-basic`, which provides the `fpmixed` Gemma encoder, KJ VAE, and text projection files actually referenced by `mcp-api/generate_video`. Updated defaults to `ltx-2.3-fp8` + `ltx-2.3-t2v-basic` + `ltx-2.3-extras`.

- **`ttft_ms` always zero in service-usage:** `/api/throughput/service-usage` was building per-service dicts without `ttft_ms`, so the `last_ttft_ms` stat always reported `0.0`. Now correctly propagated from the raw samples.

- **Worker retry race condition:** Retry job creation used `list_jobs(limit=1)` to find the new job by `retried_from` - with concurrency >1, a different job could occupy the slot, leaving `retry_count=0` and enabling unlimited retries. Now uses `create_job()` return value directly.

- **Dead `:path` route modifier:** `DELETE /api/comfyui/models/{category}/{filename:path}` declared `:path` (allows slashes) but immediately rejected any filename containing `/`. Changed to plain `{filename}`.

- **VACUUM blocks readers under load:** `vacuum_db()` ran with 30s busy_timeout, blocking all dashboard reads during the full rewrite. Now uses 5s timeout and logs a debug message on skip. Worker also skips vacuum when jobs are in-flight.

- **Worker retry crash protection:** If retry logic itself fails (e.g. corrupted compiled_workflow), the failure handler now catches the inner exception and marks the original job as failed instead of crashing the worker thread.

- **Workflow version collision:** `save_workflow_version` and `rollback_workflow` used non-atomic SELECT MAX + INSERT for version numbers, allowing collisions under concurrent saves. Now uses atomic `INSERT…SELECT` with `COALESCE`.

- **Throughput state corruption on crash:** `_save_throughput_state()` wrote directly to `throughput.json`; a crash mid-write produced truncated JSON, losing all historical data on next load. Now uses atomic write-then-rename.

- **Job state machine enforcement:** `update_job` now validates state transitions against a defined state machine, preventing invalid regressions (e.g. `published -> queued`). Invalid transitions are logged and silently ignored.

- **Refresh button stuck in loading state:** `refresh()` did not clear the loading spinner on error; wrapped in try/finally so the button always recovers.

- **loadComfyuiPacks crash on error response:** Missing `r.ok` check caused `.json()` to parse an error body and produce confusing UI. Now returns early on non-OK responses.

- **loadMcpServers crash on error response:** Same missing `r.ok` guard; added early return on non-OK responses.

- **Stale promoted workflow versions:** `promote_workflow_version()` set `promoted_at` on the new version but never cleared it on previously promoted versions, leaving multiple rows with non-NULL `promoted_at`. Now demotes all prior versions before promoting the target.

- **Outbox attempt counter race condition:** `record_outbox_attempt()` used a read-then-write pattern (SELECT attempts, then UPDATE), which could lose increments under concurrent calls. Now uses a single atomic `UPDATE SET attempts = COALESCE(attempts, 0) + 1`.

- **Blocking I/O in comfyui_packs endpoint:** `_scan_comfyui_models()` and `config_path.read_text()` ran synchronously on the async event loop, blocking all other requests during filesystem I/O. Now uses `asyncio.to_thread` and `_read_json_async` respectively.

- **ComfyUI pull subprocess can hang forever:** `_run_comfyui_pull_subprocess` called `proc.wait()` without a timeout; a hung child process would permanently block future pulls (409 guard). Now uses `proc.wait(timeout=7200)` with `proc.kill()` on timeout, and kills the process on unexpected errors to prevent resource leaks.

- **Dashboard missing ComfyUI model categories:** Dashboard's `COMFYUI_CATEGORIES` only listed 6 subdirs while ops-controller supports 13. Models downloaded to `clip`, `controlnet`, `embeddings`, `upscale_models`, `diffusion_models`, etc. were invisible in the dashboard and could not be deleted. Now synced with ops-controller's full list.

- **Duplicate webhook deliveries when idempotency_key is NULL:** `mark_outbox_delivered` matched by `idempotency_key`, but `NULL = NULL` is false in SQL, so outbox entries with no key were never marked delivered and re-sent on every cycle. Added `mark_outbox_delivered_by_id` fallback for NULL-key entries.

- **Publish callback accepts invalid status values:** `PublishCallbackBody.status` was an unconstrained `str`; a typo like `"DELIVERED"` would silently mark the job as failed. Now uses `Literal["delivered", "failed"]` for Pydantic validation.

- **Negative tail parameter on service logs:** `tail` query parameter had no lower bound; `tail=-1` could cause undefined Docker SDK behavior. Now clamped to `max(1, min(tail, 500))`.

- **GPU process VRAM always showing 0 on newer pynvml:** `usedGpuMemory` attribute was renamed to `used_gpu_memory` in pynvml >= 12.x. The `getattr` fallback silently returned 0 for all processes. Now checks both attribute names.

- **Dashboard missing comfyui-output volume mount:** The dashboard container set `COMFYUI_OUTPUT_DIR=/comfyui-output` but had no volume mount for it, so `GET /api/orchestration/outputs` always returned empty. Added read-only mount matching the worker's configuration.

- **Misleading readiness and comfyui_delete docstrings:** Readiness endpoint docstring claimed worker health check (never performed); comfyui_delete listed only 5 of 13 valid categories. Both corrected.

- **TOCTOU race in GGUF pull:** Two rapid requests to `/api/models/download` could both pass the `running` guard and spawn concurrent pulls, corrupting status. Now sets `running = True` inside the lock before spawning the thread.

- **Blocking `compute_readiness()` on async event loop:** Readiness and run_workflow endpoints called synchronous HTTP probes (up to 11s) directly, blocking all other requests. Now wrapped in `asyncio.to_thread`.

- **Regression tests for security fixes:** Added tests for token leak prevention in `/api/services`, `PublishCallbackBody` invalid status rejection (422), and `load_template` path traversal prevention.

- **ComfyUI pull output unbounded memory growth:** `_run_comfyui_pull_subprocess` appended every stdout line to a list and re-joined on each line, causing O(n²) memory for long-running pulls (up to 2 hours). Now caps output to the last 50 lines.

- **Param placeholder double-underscore mismatch:** `_normalize_name` replaced each non-alnum char with `_` without collapsing, so `PARAM_INT_my--value` produced `my__value` which never matched user param `my_value`. Now collapses consecutive underscores.

- **SSE multi-line data parsing crash:** `_probe_mcp_tools` only took the first `data:` line from SSE responses; multi-line payloads caused `json.JSONDecodeError`. Now concatenates all `data:` lines before parsing.

- **Non-atomic .env write in ops-controller:** `env_set` endpoint wrote directly to `.env`; a crash mid-write would corrupt the file, breaking all service restarts. Now uses write-to-temp + `os.replace` for crash safety.

- **MCP empty-hint null dereference on poll:** `loadMcpServers()` looked up `mcp-empty-hint` by ID, but the element is a child of `mcp-enabled-chips` and gets destroyed when `innerHTML` is rewritten. On every subsequent 15s poll cycle, `.style.display` threw `TypeError`. Added null guard.

- **Croniter schedules fire at wrong time (timezone bug):** `croniter()` defaulted to naive local time, then `.replace(tzinfo=UTC)` stamped the local value as UTC without converting. On non-UTC machines, schedules fired off by the UTC offset (e.g., 5 hours late in US Eastern). Fixed all 3 call sites to pass `datetime.now(UTC)` as start time.

- **INT param coercion fails on decimal strings:** `int("3.5")` raises `ValueError` in Python, but decimal strings are common from JSON or form fields. Now uses `int(float(value))` to handle inputs like `"20.0"` or `"3.5"`.

- **Docker client leak in ops-controller:** `_docker_client()` created a new Docker SDK client (and HTTP connection pool) on every API call. Now caches a singleton, preventing file descriptor exhaustion under load.

- **Worker cancellation during ComfyUI polling:** `_comfyui_wait_outputs` now checks job state each poll iteration, allowing cancellation to take effect within 3 seconds instead of waiting up to 600 seconds for the full timeout.

- **Model switch partial failure visibility:** `set_active_model` now tracks per-step errors and returns `{"ok": false, "errors": [...]}` when downstream steps (open-webui recreate, agent restart) fail, instead of always returning `{"ok": true}`.

- **Ollama pull loop deadline:** `_run_ollama_pull` had an unbounded `while True` polling loop; now enforces a 2-hour deadline and aborts after 20 consecutive poll errors.

- **ComfyUI pull loop deadline:** `_run_comfyui_pull` had the same unbounded polling pattern; now enforces a 2-hour deadline and aborts after 20 consecutive poll failures.

- **Model gateway inference timeout:** LiteLLM proxy had no explicit timeout configuration, defaulting to 600s (10 minutes). With a 31B model processing 42-50K token contexts, inference regularly exceeds this limit, causing the agent to surface empty responses with `reason=timeout`. Added `request_timeout: 1800` and `stream_timeout: 1800` to both global `litellm_settings` and the chat model's `litellm_params`, aligning with the agent's `idleTimeoutSeconds: 1800`.

- **Service recreate timeout:** `subprocess.run` in ops-controller `service_recreate` now has a 120-second timeout, preventing indefinite hangs if `docker-compose up` stalls. Returns HTTP 504 on timeout.

- **TOCTOU race in `update_job` state validation:** State transition guard read the current state in a separate connection from the write, allowing a concurrent thread to change the state between check and update. Now uses a conditional `UPDATE ... WHERE state IN (valid_sources)` in a single atomic query.

- **Outbox stats inconsistent snapshot:** `get_outbox_stats` ran two independent COUNT queries; rows could change between them. Now uses a single query with `SUM(CASE ...)`.

- **Outbox attempt counter race:** `record_outbox_attempt` read the attempt count and incremented in Python, allowing concurrent calls to read the same value. Now performs the read and update within the same connection/transaction.

- **`cancel_job` re-read via separate connection:** After updating the job state, `cancel_job` called `get_job()` which opened a new connection, potentially returning stale data. Now returns the row from the same connection.

- **Ops-controller health endpoint was a no-op:** `/health` returned `{"ok": true}` unconditionally without checking Docker daemon connectivity. Now pings Docker and returns 503 if unreachable.

- **Stale Docker client cached forever:** If the Docker daemon restarted, the cached client would fail on every subsequent call. Now validates the connection with `ping()` and reconnects on failure.

- **Silent GGUF model scan failure:** `_scan_gguf_models` swallowed `OSError` silently, masking disk/mount failures. Now logs a warning.

- **Model deletion missing audit trail:** `ollama_delete` permanently removed model files without any log entry. Now logs `MODEL_DELETED` with model name and path.

- **Worker creates new TCP connection per ComfyUI poll:** `_comfyui_post_prompt` and `_comfyui_wait_outputs` used bare `httpx.post()`/`httpx.get()`, creating a new connection each call. Now reuses a module-level `httpx.Client` with connection pooling.

- **`_fetch_ollama_library` blocks async event loop:** Synchronous `urllib.request.urlopen` with 15s timeout ran directly in an `async def` route, blocking all other requests. Now wrapped with `asyncio.to_thread`.

- **Ollama library cache race condition:** `_ollama_library_cache` and `_ollama_library_ts` were read/written from both background threads and async handlers without synchronization. Now guarded by `_state_lock`.

- **ComfyUI models.json opened without encoding:** `open(config_path)` used platform-default encoding. Now explicit `encoding="utf-8"`.

- **ComfyUI model delete returns 500 for permission errors:** `PermissionError` is now caught separately and returns HTTP 403 instead of 500.

- **Ops-controller `/services` swallows Docker errors as 200:** Docker failures returned `{"services": [], "error": "..."}` with HTTP 200. Now returns HTTP 503 with `detail` field.

- **Unbounded throughput model-key growth:** `_throughput_samples` and `_ttft_samples` capped samples per model but not the number of distinct models, allowing memory exhaustion via unique model names. Now capped at 50 tracked models.

- **Uncapped `limit` on list_jobs endpoint:** `/api/orchestration/jobs?limit=999999999` could force SQLite to materialize an enormous result set. Now clamped to `max(1, min(limit, 1000))`.

- **Throughput record missing field constraints:** `ThroughputRecordRequest` accepted arbitrary-length model names, negative values, `inf`, and `nan`. Now uses Pydantic `Field` with `max_length`, `ge`, and `le` constraints.

- **ComfyUI history response type validation:** Worker accepted any JSON shape from ComfyUI history endpoint; a non-dict entry would silently poll until timeout. Now validates entry is a dict and logs a warning.

- **Unbounded error strings in job database:** Exception messages from ComfyUI could be arbitrarily large, bloating the SQLite database. Error strings now truncated to 4096 characters before storage.

- **Audit log injection via X-Request-ID:** Raw `X-Request-ID` header was written directly into the JSON audit log, allowing injection of fake fields or broken log parsing. Now sanitized to alphanumeric/dashes, capped at 128 chars.

- **Information disclosure in unauthenticated health/services endpoints:** Docker exception strings (containing hostnames, socket paths, version info) were returned to unauthenticated clients. Now returns generic "Docker unavailable" message; details logged server-side only.

- **`cancel_job` ignored running jobs:** Only `queued` and `validated` jobs could be cancelled, even though the state machine and worker already supported `running -> cancelling`. Now includes `running` in the cancellable states.

- **Benchmark throughput inflated by network overhead:** `output_tokens_per_sec` was calculated from wall-clock time including HTTP round-trip. Now prefers server-reported `timings.predicted_per_second` from llama.cpp when available, falling back to wall-clock calculation.

- **ComfyUI pull polling dies silently on connection loss:** The frontend poll loop had no `.catch()`, causing the button to stay disabled forever if the backend restarted during a download. Now retries up to 20 times before showing a connection-lost message.

- **Service stop/restart missing confirmation:** Stop and restart buttons fired immediately without a `confirm()` prompt, risking accidental service disruption. Now matches the existing pattern for model deletion and active model switching.

- **Cron expression validation missing on schedule update:** `update_schedule` accepted arbitrary cron strings without validation, causing `croniter` to raise at evaluation time. Now validated on save with a 400 response for malformed expressions.

- **Path traversal in ComfyUI node requirements install:** `comfyui_install_node_requirements_api` accepted `..` segments and absolute paths in `node_path`, allowing reads/writes outside the custom nodes directory. Now rejects paths containing `..` or starting with `/`.

- **No validation on `state` query parameter in `list_jobs`:** `GET /api/orchestration/jobs?state=bogus` passed raw strings to the query, producing empty results instead of an error. Now validates against `JobState` enum, returning 400 for unknown states.

- **ComfyUI models scan blocks async event loop:** `_scan_comfyui_models()` performs synchronous filesystem I/O directly in an async route handler, blocking all concurrent requests. Now wrapped with `asyncio.to_thread`.

- **Throughput save on every record call:** `_save_throughput_state()` wrote to disk on every `/api/throughput/record` call, causing unnecessary I/O under high request volume. Now debounced to write at most every 5 seconds via `_maybe_save_throughput()`.

- **SSRF check was a no-op:** `publish_enqueue` detected private IPs in webhook URLs but executed `pass` instead of raising an exception, silently allowing all private-IP webhooks through. Now raises HTTP 400.

- **Blocking DNS lookup in async handler:** `socket.getaddrinfo()` in `publish_enqueue` blocked the event loop during DNS resolution. Now wrapped with `asyncio.to_thread`.

- **Popen without timeout in model pull:** `_run_model_pull` and `_run_gguf_pull` used `proc.wait()` with no timeout; a hung child process would block the pull thread forever. Now uses `proc.wait(timeout=7200)` with `proc.kill()` on timeout.

- **Worker outbox creates new connection per delivery:** `process_outbox()` used bare `httpx.post()` (throwaway client) every 0.5s poll cycle, churning TCP connections. Now reuses a module-level `httpx.Client`.

- **Redundant validated state update in worker:** `execute_job` called `update_job(state=validated)` even though `claim_next_job` already set the state to `validated`, wasting a DB write on every job.

- **`list_outputs` calls `stat()` three times per file:** Sorting, size, and mtime each triggered a separate `stat()` syscall. Now caches the stat result once per file.

- **`update_schedule` re-reads via separate connection:** After UPDATE, `update_schedule` called `get_schedule()` which opened a new connection, potentially returning stale data. Now returns the row from the same connection.

- **Missing index on `workflow_versions.promoted_at`:** `get_promoted_workflow` filtered on `promoted_at IS NOT NULL` without a covering index, forcing a scan of all versions per workflow. Added partial index on `(workflow_id, version DESC) WHERE promoted_at IS NOT NULL`.

- **SSRF bypass via operator precedence:** The SSRF allowlist condition had a Python precedence bug: `and` bound tighter than `or`, causing any dotless hostname (e.g. `http://metadata/`) resolving to a private IP to bypass the check. Fixed parenthesization to correctly scope the Docker hostname exception.

- **Double `stat()` in GGUF model scan:** `_scan_gguf_models` called `p.stat()` twice per file (size + mtime). Now caches the result.

- **Outbox processing runs every poll tick:** `process_outbox()` ran every 0.5s unconditionally, opening a DB connection each time even when no entries existed. Now gated by a 5-second interval (`OUTBOX_CHECK_SEC`).

- **Audit log reads entire file into memory:** `GET /audit` loaded the full audit log (up to 10 MB) via `read_text()` on every request. Now uses `deque(f, maxlen=limit)` to read only the last N lines.

- **Vacuum future silently lost:** `pool.submit(vacuum_db)` discarded the returned future; unexpected exceptions were silently swallowed. Now logs errors via `add_done_callback`.

- **ComfyUI model delete missing audit trail:** `DELETE /api/comfyui/models/{category}/{filename}` performed destructive file deletion with no log entry. Now logs `MODEL_DELETED` with category, filename, and path.

- **MCP server add/remove missing audit trail:** `POST /api/mcp/add` and `POST /api/mcp/remove` modified gateway configuration with no log entry. Now logs `MCP_SERVER_ADDED` and `MCP_SERVER_REMOVED` with the server name.

- **TTFT samples bypass `_MAX_TRACKED_MODELS` cap:** `_ttft_samples` dict grew unboundedly with unique model names even though `_throughput_samples` was capped at 50 keys. Now both dicts share the same cap.

- **Benchmark endpoint bypasses model-key cap:** `/api/throughput/benchmark` inserted into `_throughput_samples` without checking `_MAX_TRACKED_MODELS`, allowing unbounded growth via arbitrary model names. Now guarded.

- **Concurrent model switch race condition:** Two simultaneous `POST /api/active-model` calls could interleave `.env` writes and service restarts, leaving services pointing at different models. Now guarded by an `asyncio.Lock`, returning 409 if a switch is already in progress.

- **Throughput state file encoding mismatch:** `_load_throughput_state` used platform-default encoding while model names may contain non-ASCII characters, causing decode errors on Windows. Now explicit `encoding="utf-8"` on both read and write.

- **Cron expression not validated on schedule creation:** `POST /api/orchestration/schedules` accepted arbitrary cron strings without validation (only `PATCH` validated). Invalid expressions were silently persisted with `next_run=None`. Now validated before creation, returning 400.

- **KeyError crash in benchmark when model cap reached:** `/api/throughput/benchmark` hit a `KeyError` when `_throughput_samples` was at the 50-model cap: the trim-samples line ran unconditionally outside the `if model in` guard. Now properly nested.

- **`update_schedule` preserves stale `next_run_at` on cron change:** Updating a schedule's `cron_expr` via PATCH kept the old `next_run_at`, causing the first fire to use the old timing. Now recomputes `next_run_at` from the new expression.

- **`_write_json_async` not crash-safe:** Agent config and other JSON files were written via `path.write_text()` directly; a crash mid-write would leave truncated JSON. Now uses atomic write-then-rename (matching the throughput state pattern).

- **`list_jobs` limit unsanitized in DB layer:** The routes layer clamped limits, but direct callers of `list_jobs` could pass negative or extreme values. Now clamped to `max(1, min(limit, 1000))` in the DB function itself.

- **Popup-blocked crash in logs viewer:** `window.open` returns `null` when popups are blocked; the next line threw `TypeError` on `win.document.write`. Now checks for null and shows a toast message.

- **Worker `_resolve_workflow_path` missing empty-safe guard:** Workflow IDs consisting entirely of filtered characters (e.g. `"..."`) produced `safe=""`, resolving to `root/.json`. Now returns `None` (matching the dashboard version).

- **`.gguf` filename yields empty `bare_name` in model switch:** `set_active_model` accepted `.gguf` as a valid filename, producing an empty model ID passed to downstream services. Now rejected with 400.

- **ComfyUI history poll uses fixed 3s interval:** `_comfyui_wait_outputs` polled every 3 seconds regardless of render duration, generating ~200 requests over 600s. Now uses exponential backoff (3s → 15s cap).

- **Ollama pull poll retries forever on error:** Frontend `pollOllamaPull` had no error counter; a persistent server error caused infinite 2s polling. Now caps at 20 consecutive errors.

- **Hub model download poll aborts on first error:** A single transient failure stopped polling and left the UI in an indeterminate state. Now retries up to 20 times before giving up.

- **ComfyUI resume poll has no error handling:** `resumeActivePulls` poll chain had no `.catch()`, causing the UI to freeze if a network error occurred. Now handles errors with a 20-retry cap.

- **Audit log response order reversed:** The `deque`-based tail read returned entries in oldest-first order instead of the original newest-first. Now iterates with `reversed(tail)`.

- **`update_schedule_endpoint` crashes if croniter not installed:** The update path caught `(ValueError, KeyError)` but not `ImportError`, causing an unhandled exception. Now matches the create path with `except ImportError: pass`.

- **Vacuum callback double-calls `f.exception()`:** The lambda `f.exception() and logger.error(...)` called `f.exception()` twice, risking `CancelledError` propagation. Now uses a named function that calls it once.

### Added

- **Test coverage expansion (session 4):** Added 3 tests: state transition rejection (published cannot transition to running), cancelled-is-terminal invariant, and `_resolve_workflow_under_root` path traversal prevention (6 attack vectors). Total: 223 tests.

- **Global exception handler:** Unhandled exceptions in API endpoints now return `{"detail": "Internal server error"}` instead of raw Python tracebacks with internal paths and variable values. Full traceback is logged server-side.

- **Test coverage expansion (session 2):** Added 10 new tests covering `/api/services`, `/api/ollama/library`, `/api/throughput/record` (3 cases), `/api/throughput/stats`, `/api/throughput/service-usage`, `/api/auth/config`, and global exception handler (total: 220 tests).

- **GPU Compute Pressure dashboard section:** New `#compute-pressure` section shows per-service VRAM allocation (stacked bar), live process rows, and LLM throughput degradation score. Backend: `GET /api/hardware/gpu-processes` (pynvml + psutil with `pid: host`). Frontend: 3-second polling, color-coded service segments, degradation thresholds (≥85% nominal, 60–84% degraded, <60% starved).

- **SSRF protection on model downloads:** `POST /models/download` now validates URLs against a domain allowlist (HuggingFace, Civitai, GitHub) and blocks private/reserved IP ranges. Prevents server-side request forgery via crafted model URLs.

- **Worker graceful shutdown:** Worker process now handles SIGTERM/SIGINT, drains in-flight jobs (120s timeout), and exits cleanly. Prevents job corruption when Docker stops the container.

- **Test coverage expansion:** Added 88 new tests across 7 test files: ops-controller auth enforcement (26 tests), dashboard auth middleware (18 tests), text sanitizers (16 tests), orchestration outbox/callback (10 tests), ComfyUI API client (9 tests), SSRF validation (5 tests), and model download URL blocking.

### Accessibility

- **WCAG AA contrast fix:** `--muted` color bumped from `#6e7694` to `#8a90a8` (~5.1:1 ratio against `--bg`), clearing the 4.5:1 AA minimum for normal text across ~40 dashboard elements.

- **Keyboard focus visibility:** All `input:focus` rules changed to `focus-visible` pattern - keyboard users see a clear outline ring, mouse users get clean styling. Fixes WCAG 2.4.7.

- **Reduced-motion support:** Added `@media (prefers-reduced-motion: reduce)` that disables animations, transitions, and smooth scroll for users with vestibular disorders. Fixes WCAG 2.3.3.

- **Hardware staleness indicator:** Hardware metrics section fades to 50% opacity and shows a tooltip when the last successful poll is older than 15 seconds, making connectivity loss visible instead of silently showing stale data.

### Changed

- **Compute Pressure overhaul:** `COMPUTE PRESSURE` panel now shows CPU%, RAM%, and (where applicable) VRAM% per toolkit service, sorted by current pressure so the hog is always on top. New ops-controller endpoint `/stats/services` merges `docker stats` with NVML per-PID VRAM. Dashboard proxies via `/api/hardware/service-pressure` (no auth, same pattern as `/api/hardware`). On Windows/WSL2 where per-PID VRAM is unavailable, panel falls back to a single aggregate GPU row. Replaces `/api/hardware/gpu-processes` and the PID-labeling heuristic.

- **Parallel service and dependency probes:** `/api/services`, `/api/health`, and `/api/dependencies` now run all HTTP probes concurrently via `asyncio.gather()` instead of sequentially. Dependency probes converted from synchronous httpx to async. All probes reuse the shared connection-pooled HTTP client.

- **Model Gateway health probe:** Changed from `/health` (returns 401, requires auth) to `/health/liveliness` (unauthenticated) in both `dependency_registry.json` and `services_catalog.py`. Removed stale `ready_url` (`/ready` returned 404). Updated description text.

- **comfyui-mcp healthcheck:** Changed from HTTP GET to `/mcp` (returned 406 and terminated the MCP server) to a TCP socket check on port 9000.

- **Pull endpoint race condition fix:** `/api/ollama/pull` and `/api/comfyui/pull` set `running=True` while holding `_state_lock` before spawning the background thread, closing a TOCTOU race where concurrent requests could bypass the "already running" guard.

- **Improved error messages:** Ops-controller confirm messages now explain what the destructive operation does and the expected JSON shape. Orchestration workflow_id errors include format guidance. Auth error tells user to set the token in `.env`.

- **Orchestration endpoint error handling:** `/api/orchestration/workflows` and `/api/orchestration/outputs` wrapped in `try/except OSError` so filesystem failures return empty lists instead of 500 tracebacks.

- **SQLite durability:** Orchestration DB now uses `PRAGMA synchronous=NORMAL` (was implicit default `FULL` on non-WAL, but `NORMAL` is recommended for WAL mode) and increased `busy_timeout` from 10s to 30s for better contention handling.

- **Worker shutdown WAL checkpoint:** Worker now runs a final `checkpoint_wal()` after draining in-flight jobs during shutdown, ensuring all writes are flushed to the main DB file before exit.

- **Dashboard WCAG AA contrast:** `--muted` color bumped from `#4d5468` (2.73:1 contrast ratio) to `#6e7694` (4.60:1) to pass WCAG AA minimum of 4.5:1 for normal text on dark backgrounds.

- **Auth modal accessibility:** Added Escape key to close, focus trap cycling between input and button, and keyboard event handling.

- **Dashboard UI polish:** Dependencies table simplified (removed empty Ready columns, added Latency column). Logs viewer popup themed to match dashboard. Toasts now click-to-dismiss (5s auto). Nav link "Throughput" renamed to "Telemetry" to match section heading. Ops button loading state uses opacity fade instead of spinning.

- **Frontend auth consistency:** `refreshHardware` and compute pressure used raw `fetch()` bypassing auth headers; switched to `api()` wrapper.

- **Async I/O performance:** Moved all synchronous file reads/writes in async dashboard handlers to `asyncio.to_thread()` via `_read_json_async`/`_write_json_async` helpers. Prevents event-loop blocking during agent config operations.

- **HTTP connection pooling:** Replaced 8 per-request `AsyncClient(timeout=...)` context managers with a persistent `httpx.AsyncClient` managed in the app lifespan. Eliminates TCP handshake overhead on every API call to model-gateway, ops-controller, Qdrant, and MCP gateway.

- **Worker poll interval:** Reduced default `WORKER_POLL_INTERVAL_SEC` from 2s to 0.5s, cutting average job pickup latency by 75%.

- **Frontend polling efficiency:** Added `visibilitychange`-aware polling - all `setInterval` timers (3s compute pressure, 5s hardware, 15s refresh) pause when the tab is hidden and resume on focus. Added `debounce(200ms)` to model search input.

- **Exception handling tightened:** Replaced 17 bare `except Exception:` handlers across orchestration_db.py, rag-ingestion/ingest.py, comfyui-mcp, and orchestration-mcp with specific exception types (`json.JSONDecodeError`, `ValueError`, `OSError`, `ImportError`).

- **AGENTS.md compliance:** Added missing `from __future__ import annotations` to 11 Python files (tests, comfyui-mcp).

- **CI path filter:** Added `rag-ingestion/**` to orchestration-stack-e2E path-gated filter.

- **Docker hardening:** Worker, orchestration-mcp, and ops-controller Dockerfiles now run as non-root `appuser`. Worker Dockerfile upgraded from Python 3.11 to 3.12 for consistency. Added root `.dockerignore` to exclude `.git`, `data/`, `models/`, `.env` from build context (worker uses repo root as context).

- **Reproducible builds:** Pinned model-gateway base image from floating `:main-stable` to `:main-v1.65.5`. Pinned comfyui-mcp upstream clone to specific commit SHA.

- **CI pip caching:** All `setup-python` steps now use `cache: pip` with `cache-dependency-path`, saving 30-60s per CI run.

- **Worker healthcheck freshness:** Worker healthcheck now verifies heartbeat file age (<120s) instead of just file existence, so a deadlocked main loop triggers Docker restart.

- **Worker logging config:** Added `json-file` logging driver with 10MB rotation to worker service (was missing, unbounded logs could fill disk).

- **open-webui startup ordering:** `depends_on` now uses `condition: service_healthy` for llamacpp, model-gateway, and qdrant so open-webui waits for backends to be ready.

- **Dashboard connection pool:** Increased httpx `max_connections` from 20 to 100 to prevent request queuing when multiple browser tabs are open during streaming requests.

- **Frontend polling fix:** `stopPolling()` called before `startPolling()` on tab resume to prevent interval accumulation from rapid visibility changes.

- **Frontend refresh correctness:** `loadThroughputStats()`, `loadThroughputServiceUsage()`, and `loadPerfKPIs()` are now awaited in `refresh()` so the loading spinner stays visible until all data is loaded.

- **Exception handling:** Replaced bare `except Exception: pass/continue` patterns in ComfyUI queue polling (dashboard) and history polling (worker) with specific exception types and debug logging.

- **Hygiene:** Added `pytest-cache-files-*` and `tmp*` to `.gitignore`. Configured `tmp_path_retention_policy = "none"` in pyproject.toml to prevent temp directory buildup.

- **Docker health checks:** Added healthcheck directives for worker (heartbeat file) and comfyui-mcp (process liveness) in docker-compose.yml. Worker poll interval now configurable via `WORKER_POLL_INTERVAL_SEC` env var (default 0.5s).

- **Config validation:** Dashboard port settings now validated at startup with warnings for invalid values and browser-blocked IRC port range (6666-6669).

- **Runtime bootstrap guidance:** The runtime `AGENTS.md` contract was shortened and tightened so the critical agent rules remain inside the bootstrap injection cap. It now explicitly covers prose-only `status` replies, safe `continue`/`resume` behavior, and ComfyUI workflow-authoring expectations without tripping the old truncation threshold.

### Fixed

- **Project identity:** Repository and stack renamed from **AI-toolkit** to **Ordo AI Stack** (technical slug **`ordo-ai-stack`**). Docker Compose **`name`**, image tags (**`ordo-ai-stack-*`**), explicit networks (**`ordo-ai-stack-frontend`** / **`ordo-ai-stack-backend`**), CLI entrypoints (**`./ordo-ai-stack`**, **`.\ordo-ai-stack.ps1`**, **`.\ordo-ai-stack.cmd`**), and **`ORDO_AI_STACK_ROOT`** are updated. **Rebuild** images after pull: `docker compose build` or full init (`ordo-ai-stack initialize`). Old **`ai-toolkit*`** images/networks can be removed once containers are recreated.

- **ComfyUI (GPU):** **`COMFYUI_CLI_ARGS`** in **`.env`** drives **`CLI_ARGS`** (defaults: **`--normalvram`** for GPU **`overrides/compute.yml`**, **`--cpu`** for base compose). **`scripts/detect_hardware.py`** appends **`COMFYUI_CLI_ARGS=--disable-xformers --normalvram --enable-manager`** when missing on NVIDIA/AMD/Intel. Ordo **`ltx-video`**: **ImageResizeKJv2** **`cpu` → `cuda`**. OOM: set **`--lowvram`** in **`COMFYUI_CLI_ARGS`** and **`docker compose restart comfyui`**.
- **ComfyUI container RAM cap (GPU):** **`comfyui_memory_limit()`** in **`scripts/detect_hardware.py`** now targets **~42%** of host RAM (floor **32G**, cap **96G**) instead of **25%** / **48G** max - avoids Linux **OOM killer** (**`Killed`** in **`docker logs`** after **`Requested to load VideoVAE`**) on LTX workflows. Override with **`COMFYUI_MEMORY_LIMIT`** in **`.env`**.
- **ComfyUI / LTX Gemma `cudaErrorInvalidValue`:** NVIDIA **`overrides/compute.yml`** - **`PYTORCH_CUDA_ALLOC_CONF`** is **`${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True,pinned_use_cuda_host_register:True}`** so **`.env`** can set **`PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True`** (omit pinned) when **`sd1_clip.py`** / **`lt.py`** fails on **`torch.cat(...).to(intermediate_device())`**. **TROUBLESHOOTING** documents **`--gpu-only`** as an alternative.

- **MCP gateway - ComfyUI missing from `tools/list`:** With **`--servers`** set, the gateway merges **catalog** files for MCP server definitions and does **not** apply **`--additional-registry`** (registry.yaml) for that purpose. **`gateway-wrapper.sh`** now passes **`registry-custom.docker.yaml`** as **`--additional-catalog`**. The fragment uses the catalog top-level key **`registry:`** (not **`servers:`**) and a proper **`comfyui`** entry (**`type`**, **`title`**, **`description`**, **`env`**). Tavily/DuckDuckGo overrides were removed from the custom file (online catalog + compose env).

- **MCP gateway - `MCP_GATEWAY_VERBOSE`:** **`mcp/gateway/gateway-wrapper.sh`** passes **`--verbose`** to **`docker/mcp-gateway`** when **`MCP_GATEWAY_VERBOSE=1`**. **`TROUBLESHOOTING.md`** documents **`mcp-gateway` listing only 30 tools** when ComfyUI MCP never spawns - root cause of **`gateway__comfyui__*` Tool not found** in the agent.

- **ComfyUI-Manager (Docker):** Seed **`config/comfyui-manager-seed.ini`** into **`data/comfyui-storage/ComfyUI/user/__manager/config.ini`** on first **`ensure_dirs`** ( **`security_level = weak`**, **`network_mode = public`** ) so git installs, pip, and downloads work with **`--listen`**. Compose passes **`GITHUB_TOKEN`** from **`GITHUB_PERSONAL_ACCESS_TOKEN`**. **`ops-controller`** / host scripts use **`python3 -m pip`** for custom-node requirements.

- **MCP Tavily (replaces Playwright):** **`registry-custom.yaml`** registers **`mcp/tavily`** with **`TAVILY_API_KEY`** injected from root **`.env`** (see **`gateway-wrapper.sh`**). Default **`servers.txt`** / **`MCP_GATEWAY_SERVERS`**: **`duckduckgo,n8n,tavily,comfyui`**. Removed **`mcp/playwright`** image build and **`playwright-mcp-image`** compose service.

- **Model Gateway:** `GET /v1/models` no longer lists each Ollama model twice (`name` and `ollama/name`). Only the canonical id is returned (same id the gateway forwards to Ollama), so Open WebUI pickers do not show duplicate HF models.

- **Model Gateway:** Stopped appending placeholder `claude-sonnet-*` model ids to `GET /v1/models` whenever `CLAUDE_CODE_LOCAL_MODEL` was set - they polluted Open WebUI “active models.” Remapping in `/v1/messages` is unchanged. Opt back in with **`CLAUDE_CODE_ADVERTISE_ALIASES=1`** in `.env` if a client strictly validates the model list.

- **MCP module layout:** Gateway templates (`gateway-wrapper.sh`, `registry-custom.yaml`) moved under **`mcp/gateway/`**.

- **Docs - automated social/video pipeline:** `docs/architecture/automated-social-content-pipeline.md` (doc since removed) - target end state (generate → normalize → publish → observe) and how MCP, ComfyUI, n8n, and the dashboard fit together.

- **ComfyUI MCP - stack management tools:** **`comfyui-mcp/tools/management.py`** registers **`install_custom_node_requirements`** and **`restart_comfyui`** (HTTP to ops-controller). **`comfyui-mcp/Dockerfile`** patches upstream **`server.py`** to load them. **`docker-compose`** passes **`OPS_CONTROLLER_URL`** / **`OPS_CONTROLLER_TOKEN`** into **`comfyui-mcp`** and **`mcp-gateway`**. **`mcp/registry-custom.yaml`** + **`gateway-wrapper.sh`** substitute **`PLACEHOLDER_OPS_CONTROLLER_TOKEN`** at gateway startup for spawned ComfyUI MCP containers. **TOOLS.md** / **comfyui-assets** / **TROUBLESHOOTING** document **`gateway__call`** + inner tool names (same paradigm as n8n).

- **`ordo-ai-stack initialize`:** Single entry (`./ordo-ai-stack`, `.\ordo-ai-stack.ps1`, or `.\ordo-ai-stack.cmd`) runs `ensure_dirs`, workspace seeding, then `docker compose up -d --build --force-recreate` from the repo root (set `BASE_PATH` or run from the install directory). **`data/qdrant`** is created by `ensure_dirs` for the RAG profile volume.
- **Housekeeping:** This changelog; PRD milestone updates for M6 (partial, non-auth) and resolved open questions where features already exist (CI, audit rotation, M7 spine).

- **Docs - architecture:** Index at `docs/architecture/README.md` (dir since removed). Removed **`mcp-comfyui-reliability.md`** in favor of a merged ComfyUI/MCP architecture doc - why the stack feels brittle, **`gateway__call`** vs flat tools, Dashboard/n8n alternatives, and the parity matrix.

- **MCP - ComfyUI via gateway only:** Dashboard **`MCP_GATEWAY_SERVERS`** default in **`docker-compose.yml`** now includes **`comfyui`** (with duckduckgo, n8n, playwright) so new installs do not seed **`servers.txt`** with DuckDuckGo-only. **`TOOLS.md`** / **`.example`**, **`TROUBLESHOOTING`**, **`mcp/README.md`**, **`docs/docker-runtime.md`**, **`comfyui-assets.md`**: document valid **`gateway__comfyui__*`** tool names; **`gateway__run_workflow`** is invalid.

- **ComfyUI MCP `workflow_manager`:** Skips UI/editor workflow exports and ignores non-dict top-level keys when scanning `*.json`, so stray metadata files (e.g. `id`/`name` stubs) or Ordo UI JSON under `data/comfyui-workflows/` no longer crash server startup.

- **ComfyUI MCP:** `workflow_manager` discovers **`*.json`** recursively under `data/comfyui-workflows/`; **`workflow_id`** may be a **nested POSIX path** (no `.json` suffix). **UI-format** workflow exports are rejected with a clear error; **`/prompt`** requires **API-format** JSON. **TROUBLESHOOTING** documents **`gateway__call`** + **`tool: "run_workflow"`** vs wrong **`gateway__comfyui__run_workflow`** flat tool ids, FL2V vs T2V, and API export.
- **Documentation:** `SECURITY_HARDENING.md` §11 and `.env.example` describe channel SecretRef behavior and Telegram env wiring.
