# Runbook: cross-device Obsidian notes sync (CouchDB LiveSync)

Sync one Obsidian vault across iOS / Mac / PC, reachable from any tailscaled device (and,
optionally, off-tailnet), and readable/writable by the AI stack.

## How it works

```
iOS / Mac / PC  --Self-hosted LiveSync plugin-->  CouchDB  <--livesync-bridge-->  data/memory-vault/notes/
 (native Obsidian, real-time)                     (the URL)   (headless, 24/7)       |
                                                                                     +- memory-vault MCP (RW) - Hermes
 off-tailnet --Tailscale Funnel--> notes.<tailnet> --> CouchDB                        +- rag-ingestion (RO) -> qdrant_search
```

- **CouchDB** is the sync server the Obsidian LiveSync plugin talks to. Reached through the edge at
  `https://<CADDY_TAILNET_HOSTNAME>/couchdb` (CouchDB's own auth - a non-browser sync client can't
  pass Google SSO, so this route bypasses SSO like `/llm` and `/mcp`).
- **`livesync-bridge`** mirrors the CouchDB database to plain `.md` files under
  `data/memory-vault/notes/`, so the AI sees your notes with no desktop app running.
- Human notes live in `notes/`; the AI's own memory stays in `memories/`. RAG indexes the whole
  vault, so `qdrant_search` finds notes automatically and the memory-vault MCP can read them.

## 1. Enable it on the stack

`ordo init`'s default features preset includes **Notes sync**; it mints `COUCHDB_PASSWORD` +
`LIVESYNC_E2EE_PASSPHRASE` into the secret store (materialized into `out/secrets.env`). Then:

```bash
# create the vault notes/ folder (CouchDB data lives in the couchdb-data named volume)
mkdir -p data/memory-vault/notes         # or under your MEMORY_VAULT_PATH
# render, then bring it up; `ordo up` builds the bridge image (from pinned source) on first run
ordo render
ordo up couchdb livesync-bridge
```

Verify: `docker logs ordo-livesync-bridge-1` shows `Database is now ready` and
`Scan offline changes: Enabled`. A note dropped in `data/memory-vault/notes/` reaches CouchDB
within ~3s (polling; Docker Desktop bind mounts emit no inotify events).

## 2. Set up each Obsidian device (iOS / Mac / PC)

The vault on each device is always a **local folder** - the server URL goes in the **plugin**, not
Obsidian's open-vault screen.

1. Obsidian -> open/create a local vault.
2. **Settings -> Community plugins** -> turn off Restricted Mode -> **Browse** -> install
   **Self-hosted LiveSync** -> enable it.
3. On your **first** device, run the LiveSync setup wizard:
   - **URI**: `https://<CADDY_TAILNET_HOSTNAME>/couchdb`  (tailnet) - see step 4 for off-tailnet.
   - **Username / Password**: `COUCHDB_USER` (default `ordoadmin`) / `COUCHDB_PASSWORD` from
     `out/secrets.env`.
   - **Database**: `obsidian-notes`.
   - **End-to-end encryption**: **On**, passphrase = `LIVESYNC_E2EE_PASSPHRASE` from
     `out/secrets.env`. **Leave "Path Obfuscation" OFF** - the bridge writes readable filenames.
   - Let it replicate, then **Copy setup URI**.
4. On every **other** device: install the plugin, choose "Setup from another device", and
   **paste the setup URI** (or scan its QR). Done - all settings carry over.

The E2EE passphrase must be **identical** on every client and matches the one the bridge uses
(from `secrets.env`), or content won't decrypt.

## 3. Off-tailnet access (Tailscale Funnel) - optional, opt-in

Makes the endpoint reachable from devices with **no Tailscale**. Note content is still
end-to-end encrypted at rest in CouchDB, and `require_valid_user` gates all access.

**One-time operator prerequisite** - grant the `notes` node the Funnel attribute in your tailnet
ACL (admin console -> Access controls):

```jsonc
"nodeAttrs": [
  { "target": ["tag:ordo-edge"], "attr": ["funnel"] }
]
```

Then enable the opt-in plugin (`plugins: auto` never enables it: public exposure is a deliberate
flip). Add `obsidian-livesync-funnel` to `plugins:` in `ordo.yaml` (with `TS_AUTHKEY` set:
`ordo secrets set TS_AUTHKEY --from-stdin`), re-render, and start it:

```bash
python -m ordo render
ordo up notes-funnel
docker exec ordo-notes-funnel-1 tailscale funnel status    # confirm it's public
```

Off-tailnet LiveSync **URI**: `https://notes.<CADDY_TAILNET_DOMAIN>/` (same username / password /
database / passphrase). On-tailnet clients can keep using `.../couchdb`.

## Troubleshooting

- **Bridge stuck "waiting for CouchDB"** - CouchDB isn't up/healthy yet, or `COUCHDB_PASSWORD`
  mismatch between `couchdb` and `livesync-bridge` (both read it from `secrets.env`). Check
  `docker logs ordo-couchdb-1`.
- **AI/host-written notes not syncing to devices** - the bridge polls the bind mount
  (`CHOKIDAR_INTERVAL`, 60s); live host writes need `CHOKIDAR_USEPOLLING=1` (default on). A file
  changed while the bridge was down syncs the next time it is touched (the offline scan is off: it
  read a not-yet-mounted folder as deletions).
- **A host-side deletion takes about a minute and a half to reach devices** - by design. The
  bridge's delete guard holds every deletion for `LSB_DELETE_HOLD_MS` (30s) on top of the poll
  interval and then confirms the file is really absent while the mount still lists files; the
  confirmed deletions are forwarded `LSB_DELETE_CONCURRENCY` (8) at a time. A
  bulk (more than 500 files at once) is held for five quiet minutes instead: see below.
- **A folder was moved, renamed or deleted on the host (more than `LSB_DELETE_BURST_LIMIT`, 500,
  files)** - the guard logs `delete guard: BULK` and holds the batch. Once no file has vanished
  for `LSB_DELETE_BULK_HOLD_MS` (5 minutes) it checks that the mount is alive (a file outside
  the batch still answers) and that none of the reported files has come back, then logs
  `BULK confirmed` and propagates the deletions. The new paths of a move upload as ordinary new
  files. Devices follow within about ten minutes; nothing needs to be done.
- **Log line `delete guard: TRIPPED`, bridge restarted** - the mount could not prove itself: the
  folder became empty or unreadable, or every file was reported gone with no survivor. That is
  what a host shutdown or a file-sharing restart looks like, so no deletion was sent to CouchDB
  and the bridge restarted through its mount-readiness gate. If files really were deleted, the
  database now holds documents the host no longer has: repair it with `notes_reconcile.py`
  (next entry).
- **Devices show folders or files the host no longer has, or lack files the host has** - the
  database has drifted from the mirror (a tripped guard, or files changed while the bridge was
  down: the offline scan is off). `ordo notes-drift` finds it on a schedule (see "The drift check"
  below). Report the drift for the whole vault, then repair it:

  ```bash
  python scripts/notes_reconcile.py --notes-dir <vault>/notes --all
  python scripts/notes_reconcile.py --notes-dir <vault>/notes --all       --backup-dir <data>/_backups/notes-reconcile --apply
  ```

  `--all` covers every top-level folder (the folders on disk and the ones only the database
  knows) and the files directly in the vault root, reported as "(vault root)"; `--prefix "<folder>/"`
  does the same for one folder. A folder name in the database that cannot name a folder inside the
  vault is skipped and counted in the output. Without `--apply` the tool only reports (exit code 1 when there is drift). With
  `--apply` it soft-deletes documents whose file is gone (pre-image saved, reversible with
  `notes_undelete.py`) and touches files that have no document, batch by batch, waiting until
  the bridge has uploaded each batch. A folder that is not on disk is reported but left alone:
  `--prefix-removed` says it was deleted on purpose, and is required when `--prefix` names it.
  `--exclude <glob>` leaves paths alone on both sides. The disk is the source of truth: the tool
  refuses to run against a missing or empty notes folder.
- **Notes were wrongly deleted on every device** - LiveSync marks a deleted note with
  `deleted: true` and keeps its content, so it is reversible. `doc_del_count` does not count
  these. With the files still in the host's `notes/` folder (or restored there from a backup):

  ```bash
  python scripts/notes_undelete.py --notes-dir <vault>/notes       --since <UTC start of the deletions> --until <UTC end> --backup-dir <data>/_backups/<name>
  ```

  It reports what it would reinstate (only documents whose file is on disk with the same size);
  add `--apply` to write. Devices then get the notes back on their next sync. Never wipe CouchDB
  or press a device's "Overwrite remote" to fix this.
- **Mobile can't connect** - CORS. The bridge sets the required origins
  (`app://obsidian.md`, `capacitor://localhost`) via the `_config` API at startup; confirm with
  `docker exec ordo-couchdb-1 curl -s -u <user>:<pw> localhost:5984/_node/_local/_config/cors`.
- **Reset a device** - LiveSync's "rebuild" fetches the whole vault fresh from CouchDB.
- **Never** expose CouchDB's Fauxton admin UI publicly - the edge blocks `/couchdb/_utils`; the
  Funnel path proxies CouchDB directly, so rely on `require_valid_user` there.

## The drift check

`ordo notes-drift` runs the report (`notes_reconcile.py --all --json`, no write flag) and posts to
the operator's Discord channel (the webhook Alertmanager uses) when the database and the host's
notes folder are out of step. It reports and never repairs.

```bash
ordo notes-drift --install-schedule   # a scheduled task (Windows) runs a pass every 10 minutes
ordo notes-drift --force              # measure now and print; nothing is counted or posted
ordo notes-drift --status             # the state: readings in a row, alert open, last check
```

- **Schedule**: a pass runs a check every `NOTES_DRIFT_CHECK_INTERVAL_HOURS` (default 6), set under
  `site:` in `ordo.yaml` (`ordo.example.yaml` shows both keys), applied from the next pass with no
  re-registering. Drift above the threshold is checked again 30 minutes later.
- **Threshold**: stale plus missing documents above `NOTES_DRIFT_THRESHOLD` (default 20), on two
  checks in a row. One reading proves nothing: a file an agent wrote a minute ago is uploaded by the
  bridge's watcher on its own. A reading at or below the threshold clears the count, and ends an
  open alert with a "back in step" post. An open alert is posted again after 24 hours.
  Files over a `--max-bytes` limit, when one is given, are listed but never counted (by default
  there is no limit: a file of any size is compared and uploaded).
- **What the post says**: stale documents (devices show them, the host has no file), missing files
  (the host has them, devices do not), the counts per top-level folder, and the one command that
  repairs it. It never names a document below the top-level folder, and never shows content.
- **What to do**: run the same command without `--apply` to list the paths, check that they are what
  you expect (a folder deleted on purpose, a move), then run the posted command. A folder marked "not
  on the host" is repaired only after adding `--prefix-removed`. The soft-deletes are reversible with
  `notes_undelete.py`; the pre-image is under `<data>/_backups/notes-reconcile`.
- **"drift check cannot run"**: two checks in a row failed (Docker down, CouchDB unreachable, a
  broken setting). `ordo notes-drift --force` prints why; the log is `out/notes-drift/notes-drift.log`.
- **Lost posts**: the state is saved only after its post reaches Discord. A post that fails (Discord
  or the network is down, no webhook set) leaves the state as it was, so the next pass, 10 minutes
  later, checks again and posts again.
- **State**: `out/notes-drift/state.json` in the rendered stack directory, beside the deploy's. A
  damaged file is logged and replaced by a fresh state, so the check goes on. `--force` never
  touches it.

A tripped delete guard does not wait for the next check: the bridge exits when it trips, and the
`NotesBridgeRestarted` alert (Prometheus, `docs/runbooks/alerting.md`) posts to the same channel
within about two minutes of the restart. Read `docker logs ordo-livesync-bridge-1 | grep "delete
guard"` for `TRIPPED`, then run the drift report above.

## Configuration policy: the database is the source of truth

All sync configuration lives in the database; devices conform to it. (The
destructive-button warning below exists because the failure mode is real and
unrecoverable without a server-side backup.)

- **Sync behavior (tweak values - chunking, splitter, E2EE algorithm, …):** stored in
  the remote milestone doc. On any "mismatched tweaks" dialog, always choose **"Use
  remote configuration"**. Never push a single device's divergent settings to the DB.
- **Plugins / themes / snippets:** use **Customization sync v2** (stores customizations
  in the DB, device-aware). Enable on the primary device with automatic scan and mark
  it the base; every other device enables Customization sync with auto-apply.
- **Onboarding a device:** configure nothing by hand - open the **Setup URI** copied
  from the primary device; it carries the full connection + behavior config.
- **LiveSync's own `data.json` is deliberately NOT synced** (excluded via
  `syncInternalFilesIgnorePatterns`) - it holds per-device identity; syncing it loops.
- **Destructive buttons:** "Overwrite remote" / "Rebuild remote database" issues a
  literal `DELETE /obsidian-notes/` against CouchDB. The correct recovery action on a
  device is always **"Fetch from remote"**. Attribution for any future deletion:
  `docker logs ordo-couchdb-1 | grep 'DELETE /obsidian-notes'` (logs method, source
  IP, and user).
