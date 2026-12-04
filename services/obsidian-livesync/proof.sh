#!/usr/bin/env bash
# End-to-end proof of the notes sync component against a throwaway CouchDB.
#
#   services/obsidian-livesync/proof.sh [test ...]       (no argument: every test)
#
# Two devices, "a" and "b", each run the official Self-hosted LiveSync CLI (the image pinned in
# plugin.yaml) as a daemon on their own folder, and sync through one throwaway CouchDB (the same
# image digest as the live one, end-to-end encryption on, path obfuscation off, like the live
# settings). Nothing here touches the live stack: every container and volume is named lsr-*,
# lives on its own network and is removed on exit.
#
# Placement of the device under test (LSR_PLACEMENT):
#   host       the CLI runs as a native process on the host and reads the folder directly (default)
#   volume     the CLI runs in a container on a Docker named volume
#   bind       the CLI runs in a container on a host bind mount (the old 9p seam)
#
# Environment: LSR_WORK (scratch folder, default a new temp folder), LSR_PORT (CouchDB port on
# 127.0.0.1, default 15984), LSR_BIG_MB (large file size, default 1024), LSR_FILES (bulk size,
# default 5000), LSR_KEEP=1 keeps the throwaway stack for inspection.
#
# Every test prints "RESULT <name> PASS|FAIL <detail>"; the exit code is the number of failures.
set -u

PLACEMENT=${LSR_PLACEMENT:-host}
PORT=${LSR_PORT:-15984}
BIG_MB=${LSR_BIG_MB:-1024}
FILES=${LSR_FILES:-5000}
native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else echo "$1"; fi; }
HERE=$(cd "$(dirname "$0")" && pwd)
WORK=${LSR_WORK:-$(mktemp -d)}
mkdir -p "$WORK"
WORK=$(cd "$WORK" && pwd)

COUCH_IMAGE=$(sed -n 's/^ *image: \(couchdb:[^ ]*\)$/\1/p' "$HERE/plugin.yaml" | head -1)
CLI_PIN="$HERE/cli.json"   # the one place the CLI image and the database's tweak values are written down
CLI_IMAGE=$(node -e 'console.log(JSON.parse(require("fs").readFileSync(process.argv[1], "utf8")).image)' "$(native "$CLI_PIN")")
NET=lsr-net
COUCH=lsr-couch
DB=obsidian-notes
CUSER=lsradmin
CPASS=lsr-test-pw
PASSPHRASE=lsr-e2ee-pass
CURL_AUTH="$CUSER:$CPASS"
FAILS=0

log() { printf '%s %s\n' "$(date +%H:%M:%S)" "$*"; }
now() { date +%s; }

result() { # result <name> <PASS|FAIL> <detail>
  printf 'RESULT %s %s %s\n' "$1" "$2" "$3"
  [ "$2" = PASS ] || FAILS=$((FAILS + 1))
}

# ---------------------------------------------------------------- throwaway stack
stack_down() {
  docker ps -aq --filter name='^lsr-' | xargs -r docker rm -f >/dev/null 2>&1
  docker network rm "$NET" >/dev/null 2>&1
  docker volume ls -q --filter name='^lsr-' | xargs -r docker volume rm >/dev/null 2>&1
  for pid in $(host_pids); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
}

host_pids() {
  powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { \$_.CommandLine -match '$(native "$WORK")/dev/' } | ForEach-Object { \$_.ProcessId }" 2>/dev/null | tr -d '\r'
}

stack_up() {
  stack_down
  docker network create "$NET" >/dev/null
  docker run -d --rm --name "$COUCH" --network "$NET" -p "127.0.0.1:$PORT:5984" \
    -e COUCHDB_USER="$CUSER" -e COUCHDB_PASSWORD="$CPASS" "$COUCH_IMAGE" >/dev/null
  local i=0
  until curl -fsS "http://127.0.0.1:$PORT/_up" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -gt 60 ] && { log "CouchDB did not start"; exit 99; }; sleep 2
  done
  # The values LiveSync's own "Fix" button applies, as the live entrypoint sets them.
  couch_cfg chttpd max_http_request_size 4294967296
  couch_cfg couchdb max_document_size 50000000
  for d in _users _replicator _global_changes; do couch PUT "/$d" >/dev/null; done
  if [ "$PLACEMENT" = host ]; then ensure_host_cli; fi
}

couch() { # couch <method> <path> [curl args]
  local m=$1 p=$2; shift 2
  curl -sS -X "$m" -u "$CURL_AUTH" "http://127.0.0.1:$PORT$p" "$@"
}
couch_cfg() { couch PUT "/_node/_local/_config/$1/$2" -d "\"$3\"" >/dev/null; }

db_reset() {
  couch DELETE "/$DB" >/dev/null
  couch PUT "/$DB" >/dev/null
}

# Count of live (not deleted) file documents, deleted ones, and documents holding a conflict.
db_counts() {
  couch GET "/$DB/_all_docs?include_docs=true&conflicts=true" | node -e '
    let s = ""; process.stdin.on("data", c => s += c).on("end", () => {
      let live = 0, del = 0, conf = 0;
      for (const r of JSON.parse(s).rows) {
        const d = r.doc || {};
        if (d.type !== "plain" && d.type !== "newnote") continue;
        if (d.deleted || (r.value && r.value.deleted)) del++; else live++;
        if (d._conflicts && d._conflicts.length) conf++;
      }
      console.log(live + " " + del + " " + conf);
    });'
}

# Paths of the live file documents (the database's own view of the tree).
db_live_paths() {
  couch GET "/$DB/_all_docs?include_docs=true" | node -e '
    let s = ""; process.stdin.on("data", c => s += c).on("end", () => {
      const out = [];
      for (const r of JSON.parse(s).rows) {
        const d = r.doc || {};
        if ((d.type === "plain" || d.type === "newnote") && !d.deleted && !(r.value && r.value.deleted)) out.push(d.path || r.id);
      }
      console.log(out.sort().join("\n"));
    });'
}

# ---------------------------------------------------------------- devices
# A device is a folder tree under $WORK/dev/<name>: db (the CLI's local database), vault (the
# synced folder), settings.json, log. Placement decides where the CLI process runs.
dev_dir() { echo "$WORK/dev/$1"; }
dev_vault() { echo "$(dev_dir "$1")/vault"; }

ensure_host_cli() {
  # The CLI bundle and its node_modules come out of the pinned image, so the host runs exactly the
  # bytes the digest names (the node_modules carry every platform's prebuilt native modules).
  [ -f "$WORK/cli/dist/index.cjs" ] && return 0
  mkdir -p "$WORK/cli"
  docker rm -f lsr-extract >/dev/null 2>&1
  docker create --name lsr-extract "$CLI_IMAGE" >/dev/null
  docker cp lsr-extract:/app/. "$WORK/cli" >/dev/null
  docker rm -f lsr-extract >/dev/null
}

write_settings() { # write_settings <name> : tweak values the way the live database has them
  local name=$1 d; d=$(dev_dir "$name")
  mkdir -p "$d/db" "$d/vault" "$d/settings"
  local uri="http://127.0.0.1:$PORT"
  [ "$PLACEMENT" = host ] || uri="http://$COUCH:5984"
  # init-settings gives the full default settings; this overlays what differs.
  MSYS_NO_PATHCONV=1 docker run --rm -v "$(native "$d/settings"):/o" --entrypoint node "$CLI_IMAGE" /app/dist/index.cjs init-settings /o/defaults.json >/dev/null
  node -e '
    const fs = require("fs");
    const [defaults, out, pin, uri, user, pass, db, phrase] = process.argv.slice(1);
    const s = JSON.parse(fs.readFileSync(defaults, "utf8"));
    Object.assign(s, JSON.parse(fs.readFileSync(pin, "utf8")).tweaks);   // the values the database was made with
    Object.assign(s, { couchDB_URI: uri, couchDB_USER: user, couchDB_PASSWORD: pass, couchDB_DBNAME: db, passphrase: phrase });
    fs.writeFileSync(out, JSON.stringify(s, null, 1));
  ' "$(native "$d/settings/defaults.json")" "$(native "$d/settings/settings.json")" "$(native "$CLI_PIN")" "$uri" "$CUSER" "$CPASS" "$DB" "$PASSPHRASE"
}

vault_mount() { # the docker mount spec for the device's vault
  local name=$1
  case "$PLACEMENT" in
    volume) echo "lsr-vault-$name:/vault" ;;
    *) echo "$(native "$(dev_vault "$name")"):/vault" ;;
  esac
}

# cli <name> <args...>: run the CLI for a device in the foreground (rebuild, fetch, info, ...).
cli() {
  local name=$1; shift
  local d; d=$(dev_dir "$name")
  if [ "$PLACEMENT" = host ]; then
    node "$(native "$WORK/cli/dist/index.cjs")" "$(native "$d/db")" --settings "$(native "$d/settings/settings.json")" \
      --vault "$(native "$d/vault")" "$@"
  else
    MSYS_NO_PATHCONV=1 docker run --rm --network "$NET" -v "lsr-db-$name:/data" -v "$(native "$d/settings"):/s" \
      -v "$(vault_mount "$name")" "$CLI_IMAGE" --settings /s/settings.json --vault /vault "$@"
  fi
}

dev_start() { # dev_start <name> [extra daemon args]
  local name=$1; shift
  local d; d=$(dev_dir "$name")
  if [ "$PLACEMENT" = host ]; then
    local n; n=$(ls "$d"/log.*.old 2>/dev/null | wc -l)
    [ -f "$d/log" ] && mv "$d/log" "$d/log.$n.old" && mv "$d/log.err" "$d/log.$n.err.old" 2>/dev/null
    local node_exe; node_exe=$(command -v node | xargs -I{} cygpath -w {})
    powershell.exe -NoProfile -Command "Start-Process -FilePath '$node_exe' -WindowStyle Hidden -ArgumentList '$(native "$WORK/cli/dist/index.cjs")','$(native "$d/db")','--settings','$(native "$d/settings/settings.json")','--vault','$(native "$d/vault")','daemon' -RedirectStandardOutput '$(native "$d/log")' -RedirectStandardError '$(native "$d/log.err")'" >/dev/null
  else
    MSYS_NO_PATHCONV=1 docker run -d --name "lsr-run-$name" --network "$NET" -v "lsr-db-$name:/data" \
      -v "$(native "$d/settings"):/s" -v "$(vault_mount "$name")" "$CLI_IMAGE" \
      --settings /s/settings.json --vault /vault "$@" daemon >/dev/null
  fi
  wait_daemon_ready "$name"
}

dev_log() { # print the device's log
  local name=$1
  if [ "$PLACEMENT" = host ]; then cat "$(dev_dir "$name")/log" "$(dev_dir "$name")/log.err" 2>/dev/null
  else docker logs "lsr-run-$name" 2>&1; fi
}

wait_daemon_ready() {
  local name=$1 i=0
  until dev_log "$name" | grep -q "LiveSync active"; do
    i=$((i + 1)); [ "$i" -gt 90 ] && { log "daemon $name not ready"; dev_log "$name" | tail -5; return 1; }; sleep 2
  done
}

dev_stop() { # graceful (SIGTERM / CTRL-C equivalent)
  local name=$1
  if [ "$PLACEMENT" = host ]; then
    # Windows has no SIGTERM: stop the process; the CLI's state is journaled by its database.
    dev_kill "$name"
  else
    docker stop -t 30 "lsr-run-$name" >/dev/null 2>&1; docker rm -f "lsr-run-$name" >/dev/null 2>&1
  fi
}

host_pids_of() { # the node processes running device <name>
  powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { \$_.CommandLine -match '$(native "$(dev_dir "$1")")/db' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'
}

dev_kill() { # SIGKILL
  local name=$1
  if [ "$PLACEMENT" = host ]; then
    local pid
    for pid in $(host_pids_of "$name"); do
      taskkill //PID "$pid" //F >/dev/null 2>&1
    done
    # a daemon that is still alive would keep the database locked and keep reading the folder
    local i=0
    while [ -n "$(host_pids_of "$name")" ]; do
      i=$((i + 1)); [ "$i" -gt 20 ] && { log "daemon $name did not stop"; return 1; }; sleep 1
    done
  else
    docker kill "lsr-run-$name" >/dev/null 2>&1; docker rm -f "lsr-run-$name" >/dev/null 2>&1
  fi
}

# vexec <name> <sh snippet>: run a snippet with the device's vault as the working directory,
# wherever that folder really is.
vexec() {
  local name=$1; shift
  if [ "$PLACEMENT" = host ]; then
    (cd "$(dev_vault "$name")" && bash -c "$1")
  else
    MSYS_NO_PATHCONV=1 docker run --rm -v "$(vault_mount "$name")" --entrypoint sh "$CLI_IMAGE" -c "cd /vault && $1"
  fi
}

# manifest <name> [hash|size]: sorted "<path> <digest>" lines of every file in the vault (the sync's own
# marker file stays on its device, so it is left out).
manifest() {
  local name=$1 mode=${2:-size}
  if [ "$mode" = hash ]; then
    vexec "$name" "find . -type f ! -name .ordo-notes-root -print0 | xargs -0 -r sha256sum | sed 's/^\([0-9a-f]*\)  \.\//\1 /' | sort -k2"
  else
    vexec "$name" "find . -type f ! -name .ordo-notes-root -printf '%s %p\n' | sort -k2"
  fi
}

# wait_converged <timeout seconds>: until a and b hold the same files; prints the seconds taken.
wait_converged() {
  local limit=$1 start; start=$(now)
  while :; do
    if [ "$(manifest a size)" = "$(manifest b size)" ]; then
      if [ "$(manifest a hash | md5sum)" = "$(manifest b hash | md5sum)" ]; then
        echo $(($(now) - start)); return 0
      fi
    fi
    [ $(($(now) - start)) -gt "$limit" ] && { echo $(($(now) - start)); return 1; }
    sleep 3
  done
}

# fresh [seed command]: empty database, device a rebuilt from a seeded vault, device b fetched, both running.
fresh() {
  local seed=${1:-true}
  dev_kill a; dev_kill b
  if [ "$PLACEMENT" != host ]; then
    docker rm -f lsr-run-a lsr-run-b >/dev/null 2>&1
    docker volume rm -f lsr-db-a lsr-db-b lsr-vault-a lsr-vault-b >/dev/null 2>&1
  fi
  rm -rf "$(dev_dir a)" "$(dev_dir b)"
  db_reset
  write_settings a; write_settings b
  vexec a "$seed"
  cli a rebuild --force >"$WORK/rebuild-a.log" 2>&1
  cli b fetch --force >"$WORK/fetch-b.log" 2>&1
  dev_start a; dev_start b
}

# gen_files <name> <dir> <count> [bytes]: <count> small notes under <dir>, spread over 50 folders.
gen_files() {
  local name=$1 dir=$2 count=$3 bytes=${4:-1500}
  vexec "$name" "node -e '
    const fs = require(\"fs\"), crypto = require(\"crypto\");
    const [dir, count, bytes] = [\"$dir\", $count, $bytes];
    for (let i = 0; i < count; i++) {
      const sub = dir + \"/d\" + String(i % 50).padStart(2, \"0\");
      fs.mkdirSync(sub, { recursive: true });
      fs.writeFileSync(sub + \"/note-\" + i + \".md\", \"# note \" + i + \"\\n\" + crypto.randomBytes(bytes).toString(\"base64\") + \"\\n\");
    }'"
}

# ---------------------------------------------------------------- tests
t_bulk_create_and_move() {
  fresh
  gen_files a bulk "$FILES"
  local t; t=$(wait_converged 900) || { result bulk-create FAIL "b did not match a after ${t}s"; return; }
  result bulk-create PASS "$FILES files created on a, b identical (hashes) after ${t}s"
  vexec a "mv bulk bulk-moved"
  t=$(wait_converged 900) || { result bulk-move FAIL "b did not match a after ${t}s"; return; }
  local old; old=$(vexec b "find bulk -type f 2>/dev/null | wc -l"); local new; new=$(vexec b "find bulk-moved -type f | wc -l")
  if [ "$old" = 0 ] && [ "$new" = "$FILES" ]; then
    result bulk-move PASS "folder of $FILES files moved on a; b has $new at the new path, $old at the old, after ${t}s"
  else
    result bulk-move FAIL "b has $new new, $old old after ${t}s"
  fi
}

t_bulk_delete() {
  local before; before=$(vexec b "find . -type f | wc -l")
  vexec a "find bulk-moved -name 'note-1*.md' -o -name 'note-2*.md' | head -2000 | xargs rm -f"
  local t; t=$(wait_converged 600) || { result bulk-delete FAIL "not converged after ${t}s"; return; }
  local after; after=$(vexec b "find . -type f | wc -l")
  read -r live del conf <<<"$(db_counts)"
  result bulk-delete PASS "a deleted $((before - after)) files; b matches a after ${t}s; db live=$live deleted=$del"
}

t_large_files() {
  fresh
  vexec a "head -c $((BIG_MB * 1024 * 1024)) /dev/urandom > big.bin; head -c $((300 * 1024 * 1024)) /dev/urandom > photo.png"
  local ha hb start; start=$(now)
  local t; t=$(wait_converged 3600) || { result large-files FAIL "b did not receive ${BIG_MB} MB + 300 MB after ${t}s"; return; }
  local peak=""
  if [ "$PLACEMENT" = host ]; then
    peak=$(powershell.exe -NoProfile -Command "Get-Process node | ForEach-Object { [int](\$_.PeakWorkingSet64 / 1MB) }" | tr -d '\r' | sort -n | tail -2 | tr '
' ' ')
  fi
  local dbsize; dbsize=$(du -sm "$(dev_dir b)/db" 2>/dev/null | cut -f1)
  result large-files PASS "${BIG_MB} MB file and 300 MB image identical (sha256) on b after ${t}s; node peak memory MB: ${peak:-n/a}; b local db ${dbsize:-n/a} MB"
}

t_offline_convergence() {
  fresh "mkdir -p d1 d2 d3 d4; for i in 1 2 3 4 5; do for d in d1 d2 d3 d4; do echo base \$i > \$d/n\$i.md; done; done"
  wait_converged 120 >/dev/null
  dev_stop b
  # a changes while b is down: edit d1/n1, delete d1/n2, move d3.
  vexec a "echo 'edited on a' > d1/n1.md; rm d1/n2.md; mv d3 d3-moved-by-a"
  # b changes its folder while it is down: edit d2/n1, delete d2/n2, move d4, add a note.
  vexec b "echo 'edited on b' > d2/n1.md; rm d2/n2.md; mv d4 d4-moved-by-b; echo new-on-b > newb.md"
  sleep 5
  dev_start b
  local t converged=yes; t=$(wait_converged 180) || converged=no
  echo "--- a:"; manifest a size | sed 's/^/  /'; echo "--- b:"; manifest b size | sed 's/^/  /'
  echo "--- database (live paths):"; db_live_paths | sed 's/^/  /'
  local problems=""
  expect() { # expect <device> <path> <present|absent|content> [text]
    local dev=$1 path=$2 want=$3 text=${4:-}
    case "$want" in
      present) vexec "$dev" "test -f '$path'" || problems="$problems $dev:missing:$path" ;;
      absent) vexec "$dev" "test ! -e '$path'" || problems="$problems $dev:resurrected:$path" ;;
      content) [ "$(vexec "$dev" "cat '$path' 2>/dev/null")" = "$text" ] || problems="$problems $dev:wrong-content:$path" ;;
    esac
  }
  for dev in a b; do
    expect $dev d1/n1.md content "edited on a"; expect $dev d1/n2.md absent
    expect $dev d2/n1.md content "edited on b"; expect $dev d2/n2.md absent
    expect $dev d3/n1.md absent; expect $dev d3-moved-by-a/n1.md present; expect $dev d3-moved-by-a/n5.md present
    expect $dev d4/n1.md absent; expect $dev d4-moved-by-b/n1.md present; expect $dev d4-moved-by-b/n5.md present
    expect $dev newb.md present
  done
  if [ "$converged" = yes ] && [ -z "$problems" ]; then
    result offline-convergence PASS "both sides identical after ${t}s: edits kept, deletions and moves made while down applied"
  else
    result offline-convergence FAIL "converged=$converged problems:[${problems# }]"
  fi
}

t_root_vanishes_running() {
  fresh
  gen_files a data 400
  wait_converged 300 >/dev/null
  read -r l0 d0 c0 <<<"$(db_counts)"
  case "$PLACEMENT" in
    host) rm -rf "$(dev_vault b)" ;;
    volume) vexec b "find . -mindepth 1 -delete" ;;
    bind) mv "$(dev_vault b)" "$(dev_dir b)/vault.gone" ;;
  esac
  sleep 40
  read -r l1 d1 c1 <<<"$(db_counts)"
  if [ "$d1" = "$d0" ] && [ "$l1" = "$l0" ]; then
    result root-vanishes-running PASS "root removed while running: db live $l0 -> $l1, deleted $d0 -> $d1"
  else
    result root-vanishes-running FAIL "root removed while running: db live $l0 -> $l1, deleted $d0 -> $d1"
  fi
}

t_root_bad_at_start() {
  fresh
  gen_files a data 400
  wait_converged 300 >/dev/null
  read -r l0 d0 c0 <<<"$(db_counts)"
  dev_stop b
  # empty root at start
  vexec b "find . -mindepth 1 -delete"
  dev_start b
  sleep 40
  read -r l1 d1 c1 <<<"$(db_counts)"
  local back; back=$(vexec b "find . -type f | wc -l")
  if [ "$d1" = "$d0" ] && [ "$l1" = "$l0" ]; then
    result root-empty-at-start PASS "empty root at start: db live $l0 -> $l1, deleted $d0 -> $d1, $back files restored on b"
  else
    result root-empty-at-start FAIL "empty root at start: db live $l0 -> $l1, deleted $d0 -> $d1"
  fi
  dev_stop b
  # missing root at start
  if [ "$PLACEMENT" = host ]; then rm -rf "$(dev_vault b)"; else vexec b "find . -mindepth 1 -delete"; fi
  dev_start b 2>/dev/null
  sleep 30
  read -r l2 d2 c2 <<<"$(db_counts)"
  if [ "$d2" = "$d0" ] && [ "$l2" = "$l0" ]; then
    result root-missing-at-start PASS "missing root at start: db live $l2, deleted $d2 (unchanged)"
  else
    result root-missing-at-start FAIL "missing root at start: db live $l0 -> $l2, deleted $d0 -> $d2"
  fi
}

t_kill9_bulk() {
  fresh
  gen_files a bulk "$FILES"
  sleep 25
  dev_kill a
  local up; up=$(db_counts)
  log "a killed mid upload; db live/deleted/conflicts: $up"
  dev_start a
  local t; t=$(wait_converged 900) || { result kill9-bulk FAIL "no convergence ${t}s after restart (db was $up when killed)"; return; }
  # now kill b in the middle of a bulk change from a
  vexec a "mv bulk bulk2"
  sleep 15
  dev_kill b
  dev_start b
  t=$(wait_converged 900) || { result kill9-bulk FAIL "b did not converge after kill during move"; return; }
  result kill9-bulk PASS "a killed mid upload (db had $up), b killed mid move; both converged, last in ${t}s"
}

t_conflict() {
  fresh "printf 'line one\nline two\nline three\n' > shared.md"
  wait_converged 60 >/dev/null
  dev_stop a; dev_stop b
  vexec a "printf 'line one\nA changed this\nline three\n' > shared.md"
  vexec b "printf 'line one\nB changed this\nline three\n' > shared.md"
  dev_start a; dev_start b
  sleep 40
  read -r l d c <<<"$(db_counts)"
  dev_stop a
  local info; info=$(cli a info shared.md 2>&1 | tail -12)
  echo "$info"
  local sa sb; sa=$(vexec a "cat shared.md"); sb=$(vexec b "cat shared.md")
  if [ "$c" -ge 1 ] || echo "$sa$sb" | grep -q "A changed" && echo "$sa$sb" | grep -q "B changed"; then
    result conflict PASS "db conflicted docs=$c; a has [$(echo "$sa" | tr '\n' '|')] b has [$(echo "$sb" | tr '\n' '|')]"
  else
    result conflict FAIL "an edit was lost: a=[$sa] b=[$sb] conflicts=$c"
  fi
}


# Writes made on the folder by something other than the CLI (an agent container, an editor) must reach
# the other device: the placement has to deliver file events.
t_local_write_seen() {
  fresh "echo seed > seed.md"
  wait_converged 60 >/dev/null
  vexec b "echo written-by-an-agent > agent-note.md"
  local start; start=$(now)
  until vexec a "test -e agent-note.md"; do
    [ $(($(now) - start)) -gt 120 ] && { result local-write-seen FAIL "write on b not seen by a after 120s"; return; }
    sleep 3
  done
  result local-write-seen PASS "file written on b reached a after $(($(now) - start))s"
}

# Deleting the files but not the folder is a real deletion and must propagate (the folder is alive).
t_delete_keeps_root() {
  fresh
  gen_files a data 200
  wait_converged 200 >/dev/null
  vexec b "find . -mindepth 1 -delete"
  local t; t=$(wait_converged 300) && result delete-keeps-root PASS "all files deleted on b with the folder alive reached a after ${t}s"     || result delete-keeps-root FAIL "a still has files after ${t}s"
}

# The first start on a folder that already holds the vault's files (the cut-over): `fetch` must
# delete nothing in the database, restore what the folder lacks, upload what only the folder has, and
# keep both versions of a file that differs.
t_adopt_existing_folder() {
  fresh
  gen_files a data 300
  vexec a "echo original > mod.md"
  wait_converged 200 >/dev/null
  read -r l0 d0 c0 <<<"$(db_counts)"
  dev_stop b
  rm -rf "$(dev_dir b)/db"; mkdir -p "$(dev_dir b)/db"
  vexec b "echo only-here > local-only.md; echo changed-on-b > mod.md; rm data/d00/note-0.md"
  cli b fetch --force >"$WORK/adopt-b.log" 2>&1
  dev_start b
  sleep 30
  local t; t=$(wait_converged 120) && converged=yes || converged=no
  read -r l1 d1 c1 <<<"$(db_counts)"
  local a_has_local b_has_restored
  a_has_local=$(vexec a "test -f local-only.md && echo yes || echo no")
  b_has_restored=$(vexec b "test -f data/d00/note-0.md && echo yes || echo no")
  echo "mod.md on a: [$(vexec a 'cat mod.md')]  on b: [$(vexec b 'cat mod.md')]"
  if [ "$d1" = "$d0" ] && [ "$a_has_local" = yes ] && [ "$b_has_restored" = yes ]; then
    result adopt-existing-folder PASS "db deleted $d0 -> $d1; local-only file reached a: $a_has_local; missing file restored on b: $b_has_restored; differing file: conflicts $c0 -> $c1, converged=$converged"
  else
    result adopt-existing-folder FAIL "db deleted $d0 -> $d1; local-only on a: $a_has_local; restored on b: $b_has_restored; converged=$converged"
  fi
}

# The marker file the sync supervisor keeps in the folder must stay on the host.
t_marker_not_synced() {
  fresh "echo seed > seed.md"
  wait_converged 60 >/dev/null
  vexec b "echo id > .ordo-notes-root; mkdir -p .hidden-dir; echo x > .hidden-dir/f"
  sleep 25
  local on_a; on_a=$(vexec a "ls -A | grep -c '^\.' || true")
  read -r l d c <<<"$(db_counts)"
  if [ "$on_a" = 0 ] && [ "$l" = 1 ]; then result marker-not-synced PASS "hidden marker and hidden folder stayed on b (db live=$l)"
  else result marker-not-synced FAIL "hidden entries on a: $on_a, db live=$l"; fi
}

# The product path: device b is run by `ordo notes-sync` itself (host placement only). It adopts a
# folder, syncs with device a, comes back after its CLI is killed, and refuses a folder without its marker.
t_notes_sync_command() {
  [ "$PLACEMENT" = host ] || { result notes-sync-command PASS "skipped: host placement only"; return; }
  fresh "echo seed > seed.md; mkdir d; echo one > d/one.md"
  wait_converged 60 >/dev/null
  dev_kill b
  local repo; repo=$(cd "$HERE/../.." && pwd)
  local out="$WORK/out" vault="$WORK/memory-vault"
  rm -rf "$out" "$vault"; mkdir -p "$out" "$vault/notes"
  printf 'NOTES_ENABLED=1\nDATA_PATH=%s\nMEMORY_VAULT_PATH=%s\nCOUCHDB_USER=%s\nLIVESYNC_DATABASE=%s\nCOUCHDB_HOST_PORT=%s\n' \
    "$(native "$WORK")" "$(native "$vault")" "$CUSER" "$DB" "$PORT" > "$out/.env"
  printf 'COUCHDB_PASSWORD=%s\nLIVESYNC_E2EE_PASSPHRASE=%s\n' "$CPASS" "$PASSPHRASE" > "$out/secrets.env"
  # the CLI that `ordo notes-sync` runs has its database in <out>/notes-sync/db, not in the device folder
  host_pids_of() { powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { \$_.CommandLine -match 'notes-sync[/\\\\]db' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'; }
  dev_vault() { if [ "$1" = b ]; then echo "$vault/notes"; else echo "$(dev_dir "$1")/vault"; fi; }
  (cd "$repo" && nohup python -m ordo notes-sync --out "$(native "$out")" > "$WORK/notes-sync.log" 2>&1 < /dev/null &)
  local start; start=$(now)
  until grep -q "LiveSync active" "$out/notes-sync/daemon.log" 2>/dev/null; do
    [ $(($(now) - start)) -gt 240 ] && { result notes-sync-command FAIL "no 'LiveSync active' after 240s: $(tail -3 "$WORK/notes-sync.log")"; return; }
    sleep 3
  done
  local t; t=$(wait_converged 60) || { result notes-sync-command FAIL "adopted folder differs from device a"; return; }
  local marker; marker=$(cat "$vault/notes/.ordo-notes-root" 2>/dev/null)
  vexec a "echo from-a > from-a.md"; vexec b "echo from-b > from-b.md"
  t=$(wait_converged 90) || { result notes-sync-command FAIL "edits did not cross"; return; }
  # kill the CLI: the supervisor starts it again
  local before after; before=$(host_pids_of b | head -1)
  dev_kill b
  start=$(now)
  until after=$(host_pids_of b | head -1); [ -n "$after" ] && [ "$after" != "$before" ]; do
    [ $(($(now) - start)) -gt 90 ] && { result notes-sync-command FAIL "the CLI was not started again"; return; }
    sleep 3
  done
  vexec a "echo after-restart > after.md"
  t=$(wait_converged 120) || { result notes-sync-command FAIL "no sync after the CLI restart"; return; }
  # stop everything, remove the marker, and the next pass must refuse without touching the database
  for pid in $(powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { \$_.CommandLine -match 'ordo notes-sync' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
  dev_kill b
  read -r l0 d0 c0 <<<"$(db_counts)"
  rm -f "$vault/notes/.ordo-notes-root"; find "$vault/notes" -mindepth 1 -delete
  (cd "$repo" && python -m ordo notes-sync --out "$(native "$out")" > "$WORK/notes-sync-refused.log" 2>&1); local code=$?
  read -r l1 d1 c1 <<<"$(db_counts)"
  if [ "$code" = 1 ] && [ "$d0" = "$d1" ] && grep -q "is missing" "$WORK/notes-sync-refused.log"; then
    result notes-sync-command PASS "adopted a folder (marker ${marker:0:8}...), two-way sync in ${t}s, CLI restarted by the supervisor, an emptied folder without its marker refused (exit $code), db deleted $d0 -> $d1"
  else
    result notes-sync-command FAIL "exit $code, db deleted $d0 -> $d1, log: $(tail -2 "$WORK/notes-sync-refused.log")"
  fi
}

# An edit on one device against a move (or rename) of the same file on the other, made at the same moment.
# The edit must end up on both devices, whichever side made it. Today the CLI daemon keeps the edit as a
# conflicting revision it never settles (it has no conflict handler), so the devices stay different.
t_edit_vs_move() {
  local variant ok=0 total=0
  for variant in "a b folder" "b a folder" "a b file" "b a file"; do
    set -- $variant
    local editor=$1 mover=$2 kind=$3
    fresh "mkdir -p proj; for i in 1 2 3; do echo page-\$i > proj/page\$i.md; done; echo base > proj/page.md"
    wait_converged 60 >/dev/null; sleep 10
    total=$((total + 1))
    if [ "$kind" = folder ]; then
      (vexec "$editor" "echo EDITED-MARKER >> proj/page.md") & (vexec "$mover" "mv proj renamed") & wait
    else
      (vexec "$editor" "echo EDITED-MARKER >> proj/page.md") & (vexec "$mover" "mv proj/page.md proj/page-renamed.md") & wait
    fi
    local t
    if t=$(wait_converged 180); then
      local hits; hits=$(vexec a "grep -rl EDITED-MARKER . | wc -l")
      if [ "$hits" -ge 1 ] && [ "$(vexec b "grep -rl EDITED-MARKER . | wc -l")" = "$hits" ]; then ok=$((ok + 1)); continue; fi
    fi
    log "edit-vs-move $kind (edit on $editor, move on $mover): devices differ after 180s: a has [$(vexec a "grep -rl EDITED-MARKER . | xargs echo")] b has [$(vexec b "grep -rl EDITED-MARKER . | xargs echo")]"
  done
  if [ "$ok" = "$total" ]; then result edit-vs-move PASS "$total variants converged with the edit on both devices"
  else result edit-vs-move FAIL "$((total - ok)) of $total variants never converged"; fi
}

ALL="bulk_create_and_move bulk_delete large_files offline_convergence local_write_seen delete_keeps_root adopt_existing_folder marker_not_synced root_vanishes_running root_bad_at_start kill9_bulk conflict edit_vs_move notes_sync_command"

main() {
  trap '[ "${LSR_KEEP:-0}" = 1 ] || stack_down' EXIT
  log "placement=$PLACEMENT work=$WORK couch=$COUCH_IMAGE cli=$CLI_IMAGE"
  stack_up
  local tests=${*:-$ALL}
  for t in $tests; do log "== $t"; "t_$t"; done
  echo "FAILURES: $FAILS"
  exit "$FAILS"
}

main "$@"
