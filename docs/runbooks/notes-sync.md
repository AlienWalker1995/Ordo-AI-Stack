# Runbook: cross-device Obsidian notes sync (CouchDB LiveSync)

Sync one Obsidian vault across iOS / Mac / PC, reachable from any tailscaled device (and,
optionally, off-tailnet), and readable/writable by the AI stack.

## How it works

```
iOS / Mac / PC  --Self-hosted LiveSync plugin-->  CouchDB  <--livesync-cli (host process)-->  data/memory-vault/notes/
 (native Obsidian, real-time)                     (the URL)   (the same LiveSync core)          |
                                                                                                +- memory-vault MCP (RW) - Hermes
 off-tailnet --Tailscale Funnel--> notes.<tailnet> --> CouchDB                                   +- rag-ingestion (RO) -> qdrant_search
```

- **CouchDB** is the sync server the Obsidian LiveSync plugin talks to. Reached through the edge at
  `https://<CADDY_TAILNET_HOSTNAME>/couchdb` (CouchDB's own auth - a non-browser sync client can't
  pass Google SSO, so this route bypasses SSO like `/llm` and `/mcp`). CouchDB publishes no host port:
  Caddy is the only service that does. The host's own device uses the same route and the same login
  as the Obsidian devices, so the edge must be on (`ordo remote enable`) and the host must resolve its own
  `CADDY_TAILNET_HOSTNAME` (Tailscale running on it).
- **The host folder is one more LiveSync device.** `ordo notes-sync` runs the official Self-hosted
  LiveSync CLI (`livesync-cli`, the same core as the plugin) as a native process on the host. It reads
  `data/memory-vault/notes/` on NTFS directly: no container, no bind mount, no polling, so the folder
  cannot report files as gone that are not. Its image is pinned by digest in
  `services/obsidian-livesync/cli.json`; the process runs the bundle copied out of that image.
- Human notes live in `notes/`; the AI's own memory stays in `memories/`. RAG indexes the whole
  vault, so `qdrant_search` finds notes automatically and the memory-vault MCP can read them.
- What the folder sync does not carry: hidden files and folders (`.obsidian`, `.git`, the sync's own
  marker). Obsidian settings, themes and plugins travel between the Obsidian devices with
  **Customization sync** (see the configuration policy below).
  **The host never pushes `.obsidian`.** The CLI selects no path that starts with a dot while its
  `syncInternalFiles` setting is off (the CLI's own check, `isSelectedPath`; hidden-file sync is a plugin
  feature the CLI leaves off), so `workspace.json`, `workspace-mobile.json`, `workspace.json.bak`, `cache/`,
  `.trash/` and the host's own `app.json` (which is `{}`) are never sent to the devices, before the folder
  is adopted or while the daemon runs. The host is a headless device for the agents; the Obsidian laptops
  keep their settings in step with each other through the plugin's Customization sync, and the host does not
  take part. The pin (`services/obsidian-livesync/cli.json`) states `syncInternalFiles: false` instead of
  relying on the default, and its `syncInternalFilesIgnorePatterns` also lists the per-device files, so if
  hidden-file sync is ever turned on for the host, `workspace*.json(.bak)`, `.obsidian/cache/` and `.trash/`
  stay out while `app.json`, `appearance.json`, `core-plugins.json`, `community-plugins.json` and
  `plugins/*/data.json` could be shared. The CLI supports no per-file include for hidden paths beyond that
  regex list. The proof's `obsidian_not_synced` puts all of those files in the host folder before adoption,
  rewrites them while the daemon runs, and no hidden path reaches the database or a device; a note beside
  them does.

## 1. Enable it on the stack

`ordo init`'s default features preset includes **Notes sync**; it mints `COUCHDB_PASSWORD` +
`LIVESYNC_E2EE_PASSPHRASE` into the secret store (materialized into `out/secrets.env`). Then:

```bash
mkdir -p data/memory-vault/notes         # or under your MEMORY_VAULT_PATH
ordo render
ordo up couchdb                          # the database; the folder sync is a host process
ordo notes-sync --install-schedule       # a scheduled task runs a pass now and every 5 minutes
ordo notes-sync                          # or run it in the foreground now (Ctrl+C stops it)
```

The scheduled task has no logon trigger: it fires when it is registered and repeats every 5 minutes. A pass
holds a lock while it runs, so a pass that finds the sync already running ends at once; the pass that holds
the lock supervises the CLI and starts it again when it exits. After a reboot or a stopped pass, the next
tick starts it. The task is registered for the signed-in operator (`LogonType Interactive`), so it runs
while that user is signed in and not after they sign out. "Run whether the user is signed in or not" (S4U)
cannot be registered without elevation: Windows answers "Access is denied" to a non-elevated
`Register-ScheduledTask`, and the other way to get it is storing the account's password. CouchDB runs in
Docker Desktop, which also runs in the operator's session, so the sync has nothing to sync against after
sign-out in any case. Lock the screen or disconnect the session instead of signing out on an always-on host.

Needs Node.js 22.22 or later on the host (`node --version`) and Docker (used once per CLI version, to
copy the CLI out of its image). CouchDB's settings (`require_valid_user`, size limits, CORS) are not the pass's job: the container's
entrypoint writes them into `local.d/10-ordo-livesync.ini` at every start. The first pass creates the four
databases, runs
`fetch` (the database's files are written into the folder; files the folder has that differ are kept
as conflicts, never overwritten; nothing is deleted), writes the marker `notes/.ordo-notes-root`
and starts the daemon. Verify: `out/notes-sync/daemon.log` ends with `LiveSync active`; a note
dropped in `notes/` reaches the other devices within seconds.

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
     `out/secrets.env`. **Leave "Path Obfuscation" OFF** (the folder sync's tweak values in
     `cli.json` match a database without it).
   - **Maximum file size** (`syncMaxSizeInMB`): `0` (no limit) on desktop, a limit your phone can hold
     on mobile (see "Large files").
   - Let it replicate, then **Copy setup URI**.
4. On every **other** device: install the plugin, choose "Setup from another device", and
   **paste the setup URI** (or scan its QR). Done - all settings carry over.

The E2EE passphrase must be **identical** on every client and matches the one the host device uses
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

## 4. The host sync: what it does and what it refuses

- **A file deleted in the folder is a deletion on every device**, as it is on any LiveSync device.
  While the process runs this is exact (NTFS reports the deletion). A file deleted while the process
  was down is deleted at the next start if the sync had seen the file; a file the sync had not seen
  yet is restored from the database instead.
- **The folder is missing** (`notes/` does not exist): the CLI refuses to start (`Vault directory ...
  does not exist`) and the supervisor reports it. While running, removing the folder deletes
  nothing in the database.
- **The folder exists but is not the vault** (an unmounted drive, a swapped-in empty folder): this is
  the case the CLI cannot see, because an empty folder reads as "every file was deleted". Before every
  start `ordo notes-sync` checks `notes/.ordo-notes-root` against the id recorded in
  `out/notes-sync/state.json`. No marker or another id: nothing is started and nothing is sent.
  Hidden files are never synced, so the marker stays on the host.
  One watchdog thread (`ordo/host/notes_children.py`) runs the same check five times a second for the whole
  pass, whatever the pass is doing: waiting for the daemon, scanning CouchDB for conflicts (paged reads that
  can block for a minute), or settling conflicts. A folder that is emptied in place (a backup restored over
  it) or swapped for a new empty one gets every CLI child killed within that interval (killed, not asked,
  because a graceful stop would let it finish sending the deletions it has queued), nothing new is started,
  and the pass ends with exit 1. The proofs: a 1000-file folder emptied both ways with the daemon running,
  at the start of and during a settle pass, and while the pass was blocked in the conflict scan (CouchDB
  paused): in each, no deletion reached the database. The marker is not a
  note: `notes_reconcile.py` and the drift check leave it out.
- **Conflicts** (a file edited on two devices, or a file edited on one device while its folder is moved
  or the file renamed on another) leave two revisions of the file in the database. The Obsidian plugin
  settles them in its own conflict dialog on each device. The host CLI daemon has no conflict handler and
  never settles one, so the host's folder would stay different from the devices for good. `ordo notes-sync`
  settles them itself (next section). Until then both versions stay in the database and each device keeps
  its own file on disk: nothing is overwritten.
- **Settling conflicts** is part of the supervisor, no second scheduled task. Every 5 minutes it reads
  CouchDB for file documents with more than one live branch (one read; the daemon is left alone). A
  conflict seen on two checks in a row (so the plugin's own settling gets its chance first) is settled:
  the supervisor stops the CLI, runs `sync`, settles each conflict with the CLI's `resolve`, runs `sync`
  and starts the CLI again, about a minute at most for a handful of conflicts. `resolve <path> <revision>`
  keeps one revision and deletes the others, so the pass keeps every edit by storing it first:
  - an edit against a deletion or a move keeps the edit: the file comes back at the path it was edited
    at, beside the moved copy (the devices then hold both; delete whichever you do not want);
  - two edits of one file keep CouchDB's winner at the path and store the other as
    `<name>.conflict-<revision hash>.<ext>` in the same folder, on every device, for you to reconcile;
  - the conflict is resolved only after every copy it needs is in the CLI's database.
  The log lines are `settled the conflict on <path>` and `left the conflict on <path> for the next pass`
  (in the `ordo notes-sync` log). The same pass by hand, with the CLI stopped: `COUCHDB_PASSWORD=... python -m
  ordo.host.notes_resolve --cli <bundle>/dist/index.cjs --db <out>/notes-sync/db --settings
  <out>/notes-sync/settings.json --vault <notes> --couchdb-url https://<CADDY_TAILNET_HOSTNAME>/couchdb --couchdb-user <user>
  --database obsidian-notes`. Do not turn on the CLI's `resolveConflictsByNewerFile` setting: a deletion
  is usually newer than an edit and would win.
- **Restart and crash**: the CLI keeps its position and its own database in `out/notes-sync/db/`. After
  a crash or a kill it replays from there; a bulk change interrupted mid-way finishes on the next start.
- **Stopping**: the supervisor asks the CLI to shut down and waits up to 30 seconds for it to finish its
  writes and close its database (on Windows `CTRL_BREAK_EVENT`, which `ordo/host/notes_sync_stop.cjs` hands
  to the CLI's own shutdown handler; elsewhere `SIGTERM`). Only a CLI that does not exit in that time is
  killed. Stop the scheduled task or press Ctrl+C in the foreground; ending the process from Task Manager
  is a kill. Every CLI process (the daemon, the first fetch, each command of a settle pass) is started by one function (`Children.spawn` in `ordo/host/notes_children.py`). A stop signal to the supervisor (`SIGTERM`, Ctrl+Break) stops the CLI first, any exception kills what is left, and on Windows every child is tied to the supervisor's job object, so a hard stop of the supervisor (`taskkill /F`, a crash), also during a settle pass, ends them too: no CLI is left running on the database for the next pass to collide with. Do not run a second CLI on `out/notes-sync/db/`: one process per database folder.
- **The first fetch runs like the daemon**: its output is in `out/notes-sync/daemon.log` (progress is visible
  there), it stops when the pass is stopped, and on Windows it ends with the pass even when the pass is
  killed, so the next tick never starts a second fetch beside it.
- **The first fetch is resumable**: the folder is adopted by one `fetch`, which can run for hours on a large
  database. The marker and `state.json` are written only after it succeeds. If the pass is interrupted
  (a reboot), the next pass finds the CLI's database without a recorded id, prints
  `the first fetch did not finish; fetching again` and fetches again, which replaces the CLI's partial
  database from the remote. Nothing is deleted, and the files already written to the folder are kept.

**The CLI's settings file holds secrets in clear text.** `out/notes-sync/settings.json` carries the CouchDB
password and the E2EE passphrase, because the CLI reads them from it and the daemon needs it to run. It is
a second copy of what `out/secrets.env` already holds, in the same tree. `ordo notes-sync` writes it with an
NTFS ACL that removes every other entry and grants the operator only (`icacls`; mode 0600 elsewhere),
before the secrets go in, and `ordo doctor` fails when anyone else can reach it. Rotating either secret rewrites it on the next pass. The CLI (pinned 1.0.53) has no other way to be given them: its only environment variable is `LIVESYNC_P2P_STATS_JSONL`, its options are `--vault`, `--settings`, `--force`, `--interval`, `--write-settings` and the like, and it reads `couchDB_PASSWORD` and `passphrase` as literals from the settings file, which it also rewrites itself (so a file without them would get them back from a `remote-add` or a settings migration). Do not copy it off the host.

## 5. Large files

The ceiling is set by memory on the device doing the transfer, not by a setting.

| Where | Setting or limit | Value |
|---|---|---|
| each LiveSync device | Maximum file size (`syncMaxSizeInMB`) | `0` = no limit. A file over a device's limit is skipped by that device, in both directions. |
| each LiveSync device | Chunk size (`customChunkSize`, a database-wide tweak) | `60`: chunks of up to about 6 MB (100 KiB x (60 + 1)); a 1 GB file is a few hundred chunk documents |
| CouchDB | `couchdb/max_document_size` | `50000000` (50 MB): a chunk document, base64 and encrypted, is about 1.4 times its chunk |
| CouchDB | `chttpd/max_http_request_size` | `4294967296` (4 GiB) per request |
| host CLI process | memory | about 4.8 GB peak to upload 1 GB, 8.7 GB peak to receive it (measured), so plan 5 to 9 times the largest file |
| phones | memory | far lower than the host: a large PDF or video can crash the app (upstream issue 680): set a limit there |

CouchDB writes the two values (and `require_valid_user`) into its own config at every start, so it never answers an anonymous request. A pass does not set them: the edge refuses CouchDB's admin API (`/_node`, `/_config`, `/_all_dbs`, ...) even with the admin login, so the admin password cannot rewrite its settings from wherever the edge is reachable. The same refusal means the LiveSync plugin's "Check database configuration" / "Fix" button cannot reach the admin API; nothing needs fixing, the settings are already applied. To read or change a setting, use `docker exec ordo-couchdb-1 curl ... localhost:5984/_node/_local/_config/...` on the host (changes made there last until the container is recreated, which rewrites the ini). A file larger than about a tenth of the
host's free memory should be expected to fail on the host, not on CouchDB.

## 6. Database health

The database holds every revision's chunks. After many edits, moves and deletions it grows beyond
the live vault (here: deleted file documents still hold their content). Three levers, in order of
effort. Always take a backup first (`ordo backup`, CouchDB stopped) and run the drift report (below)
to see that the database and the folder agree.

1. **Compaction** (CouchDB, safe, online): reclaims old document revisions. It does not remove the
   chunks of a file that is merely marked deleted: those are live documents to CouchDB. CouchDB's
   auto-compaction (smoosh, default settings) acts when a database file is more than twice its live data;
   `GET /obsidian-notes` shows `sizes.file` against `sizes.active`, and `POST /obsidian-notes/_compact`
   forces a pass. It needs free disk about the size of the database.
2. **Garbage Collection V3** (the LiveSync plugin on an Obsidian device, Edge Case mode, CouchDB only):
   marks chunks no current file references as deleted and compacts. It requires the device to hold
   every chunk locally (**Fetch chunks on demand** off), which for a database of tens of GB means a
   full local copy; every device must have synced first. It cannot be run from the CLI (there is
   no command).
3. **Rebuild from the folder** (`livesync-cli ... rebuild --force`, or **Overwrite Server Data with This
   Device's Files** on a device): rebuilds the remote from one authoritative vault, dropping every
   tombstone and unreferenced chunk. All other devices must then run **Reset synchronisation / Fetch**.
   The most thorough, the most disruptive; the host folder is the natural authoritative copy. Never run
   it without a backup, and never on a folder that has not been compared with the database
   (`notes_reconcile.py`).

## 7. Moving a stack from the old bridge to the host sync (one time)

The order never lets a side that is out of date send deletions: the bridge, the only thing that infers
deletions from a mount, stops first; the host sync adopts the folder with `fetch`, which deletes nothing;
a report with `notes_reconcile.py` sits between every step.

1. **Back up.** `ordo backup` (it stops CouchDB for the snapshot of `couchdb-data`; the database is
   tens of GB, so check free disk first), and copy the folder `<vault>/notes/` somewhere outside the vault.
2. **Stop the bridge**: `docker stop ordo-livesync-bridge-1`. From here nothing converts an absent file
   into a deletion. Tell every device to pause sync (or close Obsidian) until step 7.
3. **Measure**: `python scripts/notes_reconcile.py --notes-dir <vault>/notes --all`. Note the stale
   and missing counts. Repair real drift (the repair command above) before going on, or accept what the report shows.
4. **Deploy the change** (merge to the default branch; the deploy runner renders it). The edge must be on:
   the host sync reaches CouchDB through `/couchdb`, and a local-only stack (edge off) gets no notes sync
   until `ordo remote enable`. The bridge
   service is gone from the render and the container is removed (`docker rm ordo-livesync-bridge-1` if the
   deploy leaves it). CouchDB is not changed: it still publishes no host port.
5. **First pass**: `ordo notes-sync` in the foreground. Watch for `fetch` finishing, the marker written
   and `LiveSync active` in `out/notes-sync/daemon.log`. Files the folder has that differ from the
   database are kept as conflicts; nothing is deleted.
6. **Measure again**: the report from step 3 must show the same or lower drift, and no new stale
   documents. Then `ordo notes-sync --install-schedule`.
7. **Resume the devices** one at a time. Drop a note in `notes/`, edit one on a device, delete one in
   each place: each reaches the other side in seconds.
8. **Clean up**: remove the `ordo/livesync-bridge` images and the `ordo-livesync-bridge` container.
   Keep the backup until the drift check has been quiet for a week.

Rollback at any step before 8: stop `ordo notes-sync` (end the scheduled task and the process), revert
the deploy, `ordo up livesync-bridge`. Before `ordo up livesync-bridge`, confirm the folder still holds
the vault: `notes/.ordo-notes-root` is present and the file count is what you expect. The bridge reads
whatever the folder holds when it starts, and an emptied or swapped folder reads to it as every file
deleted, which it sends to every device. Nothing the host sync does destroys database content (`fetch`
deletes nothing, the daemon deletes only files you delete), so the database is restored from the backup
only if it was damaged, never as a routine rollback.

## Troubleshooting

- **`ordo notes-sync` says "not starting the CLI"** - the folder failed the marker check (see section 4).
  Find out why the folder is not the vault. If the folder is right and the marker was lost (a restore, a
  hand clean-up), write the id from `out/notes-sync/state.json` back into `notes/.ordo-notes-root`.
- **`daemon.log` shows `Vault directory ... does not exist`** - the notes folder is missing; create it
  or restore it, the next scheduled pass starts the sync again.
- **A device cannot connect (CouchDB unreachable)** - `docker logs ordo-couchdb-1`; through the edge, as
  the devices and the host sync reach it, `curl -u <user>:<pw> https://<CADDY_TAILNET_HOSTNAME>/couchdb/_up`.
- **`ordo notes-sync` says the edge is off** - the host sync reaches CouchDB through the edge's `/couchdb`
  route, like the Obsidian devices, and CouchDB publishes no host port. Enable the edge (`ordo remote
  enable`) and render.
- **The first fetch was interrupted (a reboot) and the sync is not running** - nothing to repair. The next
  pass sees the CLI's database (`out/notes-sync/db/.livesync`) without a recorded id in `state.json`, prints
  `the first fetch did not finish; fetching again` and fetches again; `daemon.log` ends with `LiveSync
  active` when it is done. Run `ordo notes-sync` in the foreground to watch it. If `state.json` is missing
  but `notes/.ordo-notes-root` exists, the adoption had finished: the id is taken from the marker and
  nothing is fetched. Do not delete `out/notes-sync/db/` by hand to "start over": the next fetch does that
  itself.
- **The host sync stopped after a Node.js upgrade or removal** - `ordo notes-sync` prints the version
  it found; the CLI needs 22.22 or later.
- **Devices show folders or files the host no longer has, or lack files the host has** - the database
  has drifted from the folder (files changed while the sync was down are the usual cause).
  `ordo notes-drift` finds it on a schedule (see "The drift check" below). Report the drift for the whole
  vault, then repair it:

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
  the sync has uploaded each batch. A folder that is not on disk is reported but left alone:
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
- **Mobile can't connect** - CORS. CouchDB's own start-up config sets the required origins
  (`app://obsidian.md`, `capacitor://localhost`) at every start; confirm with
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
  sync's watcher on its own. A reading at or below the threshold clears the count, and ends an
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

A sync that stops or refuses to start does not wait for the next check to be visible: the supervisor
prints the reason and `out/notes-sync/daemon.log` is the CLI's own log. The cases that leave the folder
and the database apart are a pass that refused to start (the marker check, "not starting the CLI"), a
CLI that kept exiting (`the CLI exited N times ... giving up`) and a host that was down; the drift check
above finds all of them within hours. Read the end of `out/notes-sync/daemon.log` and the task's own log
(`out/notes-sync/notes-sync.log`), then run the drift report above.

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
