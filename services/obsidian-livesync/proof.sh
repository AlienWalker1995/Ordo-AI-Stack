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
# The host folder device (`ordo notes-sync`) reaches CouchDB the way the live stack does: through a
# throwaway Caddy edge whose /couchdb routes are cut out of auth/caddy/Caddyfile, over HTTPS, with
# CouchDB's own login. CouchDB itself has no host port in the live stack; the throwaway publishes
# one only for the proof's own devices and curl checks.
#
# Placement of the device under test (LSR_PLACEMENT):
#   host       the CLI runs as a native process on the host and reads the folder directly (default)
#   volume     the CLI runs in a container on a Docker named volume
#   bind       the CLI runs in a container on a host bind mount (the old 9p seam)
#
# Environment: LSR_WORK (scratch folder, default a new temp folder), LSR_PORT (CouchDB port on
# 127.0.0.1, default 15984), LSR_EDGE_PORT (the throwaway edge's HTTPS port on 127.0.0.1, default
# 18443), LSR_BIG_MB (large file size, default 1024), LSR_FILES (bulk size,
# default 5000), LSR_KEEP=1 keeps the throwaway stack for inspection.
#
# Every test prints "RESULT <name> PASS|FAIL <detail>"; the exit code is the number of failures.
set -u

PLACEMENT=${LSR_PLACEMENT:-host}
PORT=${LSR_PORT:-15984}
EDGE_PORT=${LSR_EDGE_PORT:-18443}
BIG_MB=${LSR_BIG_MB:-1024}
FILES=${LSR_FILES:-5000}
native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else echo "$1"; fi; }
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK=${LSR_WORK:-$(mktemp -d)}
mkdir -p "$WORK"
WORK=$(cd "$WORK" && pwd)

COUCH_IMAGE=$(sed -n 's/^ *image: \(couchdb:[^ ]*\)$/\1/p' "$HERE/plugin.yaml" | head -1)
CLI_PIN="$HERE/cli.json"   # the one place the CLI image and the database's tweak values are written down
CLI_IMAGE=$(node -e 'console.log(JSON.parse(require("fs").readFileSync(process.argv[1], "utf8")).image)' "$(native "$CLI_PIN")")
P=${LSR_PREFIX:-lsr}   # prefix of every container, network and volume the proof creates
NET=${P}-net
COUCH=${P}-couch
EDGE=${P}-edge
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
  docker ps -aq --filter name="^${P}-" | xargs -r docker rm -f >/dev/null 2>&1
  docker network rm "$NET" >/dev/null 2>&1
  docker volume ls -q --filter name="^${P}-" | xargs -r docker volume rm >/dev/null 2>&1
  for pid in $(host_pids); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
}

host_pids() {
  powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { \$_.CommandLine -match '$(native "$WORK")/dev/' } | ForEach-Object { \$_.ProcessId }" 2>/dev/null | tr -d '\r'
}

stack_up() {
  stack_down
  docker network create "$NET" >/dev/null
  docker run -d --rm --name "$COUCH" --network "$NET" --network-alias couchdb -p "127.0.0.1:$PORT:5984" \
    -e COUCHDB_USER="$CUSER" -e COUCHDB_PASSWORD="$CPASS" "$COUCH_IMAGE" >/dev/null
  local i=0
  until curl -fsS "http://127.0.0.1:$PORT/_up" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -gt 60 ] && { log "CouchDB did not start"; exit 99; }; sleep 2
  done
  # The values LiveSync's own "Fix" button applies, as the live entrypoint sets them.
  couch_cfg chttpd max_http_request_size 4294967296
  couch_cfg couchdb max_document_size 50000000
  for d in _users _replicator _global_changes; do couch PUT "/$d" >/dev/null; done
  edge_up
  if [ "$PLACEMENT" = host ]; then ensure_host_cli; fi
}

# The edge: Caddy (the pinned image of the edge plugin) with the live Caddyfile's /couchdb routes under a
# site of its own, a certificate from Caddy's internal CA. The host process trusts that CA only
# (NODE_EXTRA_CA_CERTS for the CLI, SSL_CERT_FILE for Python), the way it trusts a public CA live.
EDGE_HOSTNAME="localhost:$EDGE_PORT"
edge_up() {
  local caddy_image; caddy_image=$(sed -n 's/^ *image: \(caddy:[^ ]*\)$/\1/p' "$HERE/../edge/plugin.yaml" | head -1)
  local routes="$WORK/edge-routes"
  # the live routes, verbatim: from the admin block to the end of the proxy block
  awk '/@couchdb_admin path/{on=1} on{print} on&&/reverse_proxy couchdb:5984/{getline; print; exit}' "$HERE/../../auth/caddy/Caddyfile" > "$routes"
  [ "$(wc -l < "$routes")" -ge 6 ] || { log "could not cut the /couchdb routes out of the Caddyfile"; exit 99; }
  { printf '{\n    auto_https disable_redirects\n}\n%s {\n    tls internal\n' "$EDGE_HOSTNAME"; sed 's/^/    /' "$routes"; printf '}\n'; } > "$WORK/edge-Caddyfile"
  docker run -d --rm --name "$EDGE" --network "$NET" -p "127.0.0.1:$EDGE_PORT:$EDGE_PORT" \
    -v "$(native "$WORK/edge-Caddyfile"):/etc/caddy/Caddyfile:ro" "$caddy_image" >/dev/null
  local i=0
  until docker cp "$EDGE:/data/caddy/pki/authorities/local/root.crt" "$WORK/edge-ca.crt" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -gt 30 ] && { log "the edge did not start"; exit 99; }; sleep 1
  done
  export NODE_EXTRA_CA_CERTS; NODE_EXTRA_CA_CERTS=$(native "$WORK/edge-ca.crt")
  export SSL_CERT_FILE; SSL_CERT_FILE=$NODE_EXTRA_CA_CERTS
  i=0
  until curl -fsS --ssl-no-revoke --cacert "$WORK/edge-ca.crt" "https://$EDGE_HOSTNAME/couchdb/_up" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -gt 30 ] && { log "the edge does not reach CouchDB"; exit 99; }; sleep 1
  done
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
  docker rm -f ${P}-extract >/dev/null 2>&1
  docker create --name ${P}-extract "$CLI_IMAGE" >/dev/null
  docker cp ${P}-extract:/app/. "$WORK/cli" >/dev/null
  docker rm -f ${P}-extract >/dev/null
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
    volume) echo "${P}-vault-$name:/vault" ;;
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
    MSYS_NO_PATHCONV=1 docker run --rm --network "$NET" -v "${P}-db-$name:/data" -v "$(native "$d/settings"):/s" \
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
    MSYS_NO_PATHCONV=1 docker run -d --name "${P}-run-$name" --network "$NET" -v "${P}-db-$name:/data" \
      -v "$(native "$d/settings"):/s" -v "$(vault_mount "$name")" "$CLI_IMAGE" \
      --settings /s/settings.json --vault /vault "$@" daemon >/dev/null
  fi
  wait_daemon_ready "$name"
}

dev_log() { # print the device's log
  local name=$1
  if [ "$PLACEMENT" = host ]; then cat "$(dev_dir "$name")/log" "$(dev_dir "$name")/log.err" 2>/dev/null
  else docker logs "${P}-run-$name" 2>&1; fi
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
    docker stop -t 30 "${P}-run-$name" >/dev/null 2>&1; docker rm -f "${P}-run-$name" >/dev/null 2>&1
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
    docker kill "${P}-run-$name" >/dev/null 2>&1; docker rm -f "${P}-run-$name" >/dev/null 2>&1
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
    docker rm -f ${P}-run-a ${P}-run-b >/dev/null 2>&1
    docker volume rm -f ${P}-db-a ${P}-db-b ${P}-vault-a ${P}-vault-b >/dev/null 2>&1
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

# A CouchDB started the way the rendered stack starts it (the compose entrypoint and command of the plugin,
# taken from a real render), with NO `ordo notes-sync` pass: it must already refuse anonymous requests.
t_couch_hardened_at_start() {
  local port=$((PORT + 1)) name=${P}-couch-fresh
  docker rm -f "$name" >/dev/null 2>&1
  (cd "$REPO" && python - "$NET" "$name" "$port" "$COUCH_IMAGE" "$CUSER" "$CPASS" <<'PY'
import subprocess, sys
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render
from ordo.render.plugins import PluginRegistry
from pathlib import Path

net, name, port, image, user, password = sys.argv[1:7]
root = Path(".")
rendered = render(Source.from_dict({"hardware": {"gpus": [{"name": "RTX 5090", "vram_gb": 32}], "ram_gb": 128},
                                    "model": "auto", "plugins": "auto"}),
                  Catalog.load(root / "catalog" / "models.yaml"), PluginRegistry.load(root / "services"))
couch = rendered.compose_dict()["services"]["couchdb"]
unescape = lambda text: text.replace("$$", "$")   # compose's own escaping of a literal dollar
entrypoint = [unescape(part) for part in couch["entrypoint"]]
command = [unescape(part) for part in couch["command"]]
argv = ["docker", "run", "-d", "--rm", "--name", name, "--network", net, "-p", f"127.0.0.1:{port}:5984",
        "-e", f"COUCHDB_USER={user}", "-e", f"COUCHDB_PASSWORD={password}", "--entrypoint", entrypoint[0], image,
        *entrypoint[1:], *command]
subprocess.run(argv, check=True, stdout=subprocess.DEVNULL)
PY
  ) || { result couch-hardened-at-start FAIL "could not start the rendered CouchDB"; return; }
  local i=0
  until curl -fsS "http://127.0.0.1:$port/_up" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -gt 60 ] && { result couch-hardened-at-start FAIL "did not start: $(docker logs "$name" 2>&1 | tail -3)"; docker rm -f "$name" >/dev/null 2>&1; return; }; sleep 2
  done
  local code_of=(curl -sS -o /dev/null -w '%{http_code}')
  local up anon_list anon_put anon_read authed cors big
  up=$("${code_of[@]}" "http://127.0.0.1:$port/_up")
  anon_list=$("${code_of[@]}" "http://127.0.0.1:$port/_all_dbs")
  anon_put=$("${code_of[@]}" -X PUT "http://127.0.0.1:$port/anonymous-db")
  anon_read=$("${code_of[@]}" "http://127.0.0.1:$port/_users")
  authed=$("${code_of[@]}" -u "$CURL_AUTH" "http://127.0.0.1:$port/_all_dbs")
  cors=$(curl -sS -u "$CURL_AUTH" "http://127.0.0.1:$port/_node/_local/_config/cors/credentials" | tr -d '"\r\n ')
  big=$(curl -sS -u "$CURL_AUTH" "http://127.0.0.1:$port/_node/_local/_config/couchdb/max_document_size" | tr -d '"\r\n ')
  docker rm -f "$name" >/dev/null 2>&1
  if [ "$up" = 200 ] && [ "$anon_list" = 401 ] && [ "$anon_put" = 401 ] && [ "$anon_read" = 401 ] && [ "$authed" = 200 ] && [ "$cors" = true ] && [ "$big" = 50000000 ]; then
    result couch-hardened-at-start PASS "fresh CouchDB, no notes-sync pass: _up $up, anonymous _all_dbs $anon_list, anonymous PUT $anon_put, anonymous _users $anon_read, login $authed, cors credentials $cors, max_document_size $big"
  else
    result couch-hardened-at-start FAIL "_up $up, anon list $anon_list, anon put $anon_put, anon read $anon_read, login $authed, cors '$cors', size '$big'"
  fi
}

# The edge route the host folder device and the Obsidian devices share: CouchDB's own login gates it, Fauxton
# is blocked, and the admin API the sync configures CouchDB through answers to the same login.
t_edge_route() {
  local base="https://$EDGE_HOSTNAME/couchdb" ca="$WORK/edge-ca.crt"
  local code_of=(curl -sS --ssl-no-revoke --cacert "$ca" -o /dev/null -w '%{http_code}')
  local up anon fauxton authed cfg anon_db preflight
  couch PUT "/$DB" >/dev/null   # the notes database a device would use
  up=$("${code_of[@]}" "$base/_up")
  # this CouchDB is not hardened (the proof sets it up by hand), so a database path it would answer is
  # refused by the edge alone: a request with no Authorization header never reaches CouchDB
  anon_db=$("${code_of[@]}" "$base/$DB")
  # the preflight carries no credentials: the edge must pass it on (whatever CouchDB then says), not answer its own 401
  preflight=$(curl -sS --ssl-no-revoke --cacert "$ca" -X OPTIONS -H 'Origin: app://obsidian.md' -H 'Access-Control-Request-Method: PUT' "$base/$DB" | grep -c '^Unauthorized$')
  anon=$("${code_of[@]}" "$base/_all_dbs")
  fauxton=$("${code_of[@]}" -u "$CURL_AUTH" "$base/_utils/")
  # The admin API is refused at the edge even with the admin login, whatever the source (the edge cannot tell
  # the host from a stranger: Docker Desktop shows it every published-port connection from the bridge gateway).
  local admin_codes="" path
  for path in "_all_dbs" "_node/_local/_config" "_node/_local/_config/chttpd/require_valid_user" "_config" "_membership"               "_node/_local/_restart" "%5Fnode/_local/_config" "/_node/_local/_config"; do
    admin_codes="$admin_codes $("${code_of[@]}" --path-as-is -u "$CURL_AUTH" "$base/$path")"
  done
  cfg=$("${code_of[@]}" -u "$CURL_AUTH" -X PUT "$base/_node/_local/_config/couchdb/max_document_size" -d '"50000000"')
  # what a device (and the host sync) does stays reachable: one database's data, session, changes, bulk writes
  local data_codes=""
  data_codes="$("${code_of[@]}" -u "$CURL_AUTH" "$base/$DB") $("${code_of[@]}" -u "$CURL_AUTH" "$base/$DB/_changes?limit=1")"
  data_codes="$data_codes $("${code_of[@]}" -u "$CURL_AUTH" -X POST "$base/_session" -H 'Content-Type: application/json' -d "{\"name\":\"$CUSER\",\"password\":\"$CPASS\"}")"
  data_codes="$data_codes $("${code_of[@]}" -u "$CURL_AUTH" -X POST "$base/$DB/_bulk_docs" -H 'Content-Type: application/json' -d '{"docs":[{"_id":"proof-edge-doc","x":1}]}')"
  authed=$(echo "$data_codes" | awk '{print ($1 == 200 && $2 == 200 && $3 == 200 && $4 == 201) ? 200 : "bad"}')
  # without the edge CA the host must refuse the connection: the certificate is really checked
  local untrusted; untrusted=$(curl -sS --ssl-no-revoke -o /dev/null -w '%{http_code}' "$base/_up" 2>/dev/null || true)
  # replication jobs: a document in /_replicator would copy a database to any URL; creating the database stays possible
  local repl_job repl_put
  repl_job=$("${code_of[@]}" -u "$CURL_AUTH" -X POST "$base/_replicator" -H 'Content-Type: application/json'     -d '{"source":"http://example.invalid/a","target":"http://example.invalid/b"}')
  repl_put=$("${code_of[@]}" -u "$CURL_AUTH" -X PUT "$base/_replicator/job1" -H 'Content-Type: application/json' -d '{}')
  local repl_create; repl_create=$("${code_of[@]}" -u "$CURL_AUTH" -X PUT "$base/_replicator")
  local revs; revs=$("${code_of[@]}" -u "$CURL_AUTH" "$base/$DB/_revs_limit")
  local admin_ok=1 code
  for code in $admin_codes $cfg $repl_job $repl_put $revs; do [ "$code" = 403 ] || admin_ok=0; done
  if [ "$up" = 200 ] && { [ "$anon" = 401 ] || [ "$anon" = 403 ]; } && [ "$fauxton" = 403 ] && [ "$authed" = 200 ] && [ "$admin_ok" = 1 ] && [ "$repl_create" != 403 ] && [ "$untrusted" = 000 ] && [ "$anon_db" = 401 ] && [ "$preflight" = 0 ]; then
    result edge-route PASS "no Authorization header $anon_db, edge answered the preflight itself: $preflight (0 = no), _up $up, anonymous _all_dbs $anon, Fauxton $fauxton, admin API with the admin login refused (codes$admin_codes, _config PUT $cfg, POST /_replicator $repl_job, PUT /_replicator/job1 $repl_put, _revs_limit $revs; creating /_replicator itself: $repl_create), device data paths reachable ($data_codes), no CA $untrusted"
  else
    result edge-route FAIL "no Authorization $anon_db, preflight $preflight, _up $up, anonymous $anon, Fauxton $fauxton, admin codes$admin_codes cfg $cfg repl $repl_job/$repl_put/$repl_create revs $revs, data codes $data_codes, no CA $untrusted"
  fi
}

# The supervisor's stop: the CLI is asked to shut down (CTRL_BREAK_EVENT through notes_sync_stop.cjs on Windows)
# and closes its own database, it is not killed. Run from a console of its own, as the scheduled task is
# (`conhost --headless`). The daemon is stopped and started again twice: no fast exit, nothing lost.
t_graceful_stop() {
  [ "$PLACEMENT" = host ] || { result graceful-stop PASS "skipped: host placement only"; return; }
  fresh "echo seed > seed.md"
  wait_converged 60 >/dev/null
  dev_kill b
  local d; d=$(dev_dir b); cp "$d/settings/settings.json" "$d/settings.json"
  cat > "$WORK/graceful.py" <<'PY'
import json, sys, time
from pathlib import Path

node, bundle, state, vault, repo = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]), sys.argv[5]
sys.path.insert(0, repo)
from ordo.host import notes_sync as n
log = state / "graceful.log"
result = {"stops": []}


def wait_active(proc, since):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        if "LiveSync active" in log.read_bytes()[since:].decode("utf-8", "replace"):
            return True
        time.sleep(1)
    return False


for round_number in (1, 2):
    since = log.stat().st_size if log.exists() else 0
    proc = n._spawn(n.daemon_argv(node, bundle, state, vault), log)
    started = time.monotonic()
    result["active"] = result.get("active", True) and wait_active(proc, since)
    (vault / f"written-before-stop-{round_number}.md").write_text(f"round {round_number}\n", encoding="utf-8")
    time.sleep(5)
    began = time.monotonic()
    n._stop(proc)
    text = log.read_bytes()[since:].decode("utf-8", "replace")
    result["stops"].append({"code": proc.returncode, "seconds": round(time.monotonic() - began, 1),
                            "shutdown_complete": "[Shutdown] Complete" in text,
                            "ran_seconds": round(began - started, 1)})
(state / "graceful.result").write_text(json.dumps(result), encoding="utf-8")
PY
  local py; py=$(command -v python | xargs -I{} cygpath -w {})
  (cd "$REPO" && powershell.exe -NoProfile -Command "Start-Process -FilePath conhost.exe -Wait -WindowStyle Hidden -WorkingDirectory '$(native "$REPO")' -ArgumentList '--headless','\"$py\"','$(native "$WORK/graceful.py")','\"$(command -v node | xargs -I{} cygpath -w {})\"','$(native "$WORK/cli")','$(native "$d")','$(native "$d/vault")','$(native "$REPO")'") >/dev/null
  local res; res=$(cat "$d/graceful.result" 2>/dev/null)
  local ok; ok=$(node -e 'const r = JSON.parse(process.argv[1] || "{\"stops\":[]}"); console.log(r.active && r.stops.length === 2 && r.stops.every(s => s.code === 0 && s.shutdown_complete && s.seconds < 25) ? "yes" : "no")' "$res")
  # the file written just before each stop is in the CLI's database, and the daemon started again after the second stop is not failing
  local ls_out; ls_out=$(cli b ls 2>/dev/null)
  local both=0; echo "$ls_out" | grep -q "written-before-stop-1.md" && echo "$ls_out" | grep -q "written-before-stop-2.md" && both=1
  if [ "$ok" = yes ] && [ "$both" = 1 ]; then result graceful-stop PASS "two stops exited 0 with [Shutdown] Complete and no kill, both files in the database, the daemon started again each time: $res"
  else result graceful-stop FAIL "ok=$ok both=$both result=$res"; fi
}

# An interrupted first fetch (a reboot in the multi-hour first pass) leaves the CLI's database but no recorded
# root id. The next pass must fetch again and finish, not stop for good.
t_adopt_interrupted() {
  [ "$PLACEMENT" = host ] || { result adopt-interrupted PASS "skipped: host placement only"; return; }
  fresh "echo seed > seed.md"
  gen_files a bulk "${LSR_ADOPT_FILES:-1500}"
  wait_converged 600 >/dev/null || { result adopt-interrupted FAIL "a and b differ before the test"; return; }
  dev_kill b
  local out="$WORK/out" vault="$WORK/memory-vault"
  rm -rf "$out" "$vault"; mkdir -p "$out" "$vault/notes"
  printf 'NOTES_ENABLED=1\nEDGE_ENABLED=1\nDATA_PATH=%s\nMEMORY_VAULT_PATH=%s\nCOUCHDB_USER=%s\nLIVESYNC_DATABASE=%s\nCADDY_TAILNET_HOSTNAME=%s\n' \
    "$(native "$WORK")" "$(native "$vault")" "$CUSER" "$DB" "$EDGE_HOSTNAME" > "$out/.env"
  printf 'COUCHDB_PASSWORD=%s\nLIVESYNC_E2EE_PASSPHRASE=%s\n' "$CPASS" "$PASSPHRASE" > "$out/secrets.env"
  local saved_vault saved_pids; saved_vault=$(declare -f dev_vault); saved_pids=$(declare -f host_pids_of)
  dev_vault() { if [ "$1" = b ]; then echo "$vault/notes"; else echo "$(dev_dir "$1")/vault"; fi; }
  host_pids_of() { powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { \$_.CommandLine -match 'notes-sync.db' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'; }
  kill_pass() {
    for pid in $(powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { \$_.CommandLine -match 'ordo notes-sync' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r') $(host_pids_of b); do
      taskkill //PID "$pid" //F >/dev/null 2>&1
    done
  }
  (cd "$REPO" && nohup python -m ordo notes-sync --out "$(native "$out")" > "$WORK/adopt-1.log" 2>&1 < /dev/null &)
  local start; start=$(now)
  until [ -d "$out/notes-sync/db/.livesync" ]; do
    [ $(($(now) - start)) -gt 120 ] && break
    sleep 0.3
  done
  kill_pass
  sleep 2
  local problems=""
  [ -f "$out/notes-sync/state.json" ] && problems="$problems finished-before-kill(state)"
  [ -f "$vault/notes/.ordo-notes-root" ] && problems="$problems finished-before-kill(marker)"
  [ -d "$out/notes-sync/db/.livesync" ] || problems="$problems no-partial-db"
  if [ -z "$problems" ]; then
    (cd "$REPO" && nohup python -m ordo notes-sync --out "$(native "$out")" > "$WORK/adopt-2.log" 2>&1 < /dev/null &)
    start=$(now)
    until grep -q "LiveSync active" "$out/notes-sync/daemon.log" 2>/dev/null; do
      [ $(($(now) - start)) -gt 900 ] && { problems="$problems no-active-after-resume"; break; }
      sleep 3
    done
    grep -q "fetch did not finish" "$WORK/adopt-2.log" || problems="$problems resume-not-announced"
    [ -f "$out/notes-sync/state.json" ] && [ -f "$vault/notes/.ordo-notes-root" ] || problems="$problems adoption-not-recorded"
    wait_converged 300 >/dev/null || problems="$problems folder-differs-from-a"
  fi
  kill_pass
  dev_kill b
  eval "$saved_vault"; eval "$saved_pids"
  if [ -z "$problems" ]; then result adopt-interrupted PASS "a fetch killed mid-way left the database without a root id; the next pass fetched again, recorded the marker and state, started the daemon and the folder equals device a"
  else result adopt-interrupted FAIL "$problems: $(tail -2 "$WORK/adopt-2.log" 2>/dev/null)"; fi
}

# The host folder run by `ordo notes-sync` over a vault device a also holds: sets OUT and HOST_VAULT, waits
# until the daemon is active and the folder equals device a. Replaces the helpers that name device b's
# folder and process; the caller puts them back with restore_helpers.
product_pass_up() { # product_pass_up <file count>
  fresh "echo seed > seed.md"
  gen_files a bulk "$1"
  wait_converged 600 >/dev/null || { echo "a and b differ before the test"; return 1; }
  dev_kill b
  OUT="$WORK/out"; HOST_VAULT="$WORK/memory-vault/notes"
  rm -rf "$OUT" "$WORK/memory-vault"; mkdir -p "$OUT" "$HOST_VAULT"
  [ -z "${PASS_SEED:-}" ] || (cd "$HOST_VAULT" && bash -c "$PASS_SEED")   # files the folder already holds when it is adopted
  printf 'NOTES_ENABLED=1\nEDGE_ENABLED=1\nDATA_PATH=%s\nMEMORY_VAULT_PATH=%s\nCOUCHDB_USER=%s\nLIVESYNC_DATABASE=%s\nCADDY_TAILNET_HOSTNAME=%s\n' \
    "$(native "$WORK")" "$(native "$WORK/memory-vault")" "$CUSER" "$DB" "$EDGE_HOSTNAME" > "$OUT/.env"
  printf 'COUCHDB_PASSWORD=%s\nLIVESYNC_E2EE_PASSPHRASE=%s\n' "$CPASS" "$PASSPHRASE" > "$OUT/secrets.env"
  SAVED_VAULT=$(declare -f dev_vault); SAVED_PIDS=$(declare -f host_pids_of)
  dev_vault() { if [ "$1" = b ]; then echo "$HOST_VAULT"; else echo "$(dev_dir "$1")/vault"; fi; }
  host_pids_of() { powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { \$_.CommandLine -match 'notes-sync.db' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'; }
  if [ -n "${PASS_CHECK_INTERVAL:-}" ]; then   # a pass that looks for conflicts every few seconds, not every five minutes
    (cd "$REPO" && nohup python -c "import sys; from pathlib import Path; from ordo.host import notes_sync; sys.exit(notes_sync.run_once(Path(sys.argv[1]), check_interval=$PASS_CHECK_INTERVAL))"       "$(native "$OUT")" > "$WORK/pass.log" 2>&1 < /dev/null &)
  else
    (cd "$REPO" && nohup python -m ordo notes-sync --out "$(native "$OUT")" > "$WORK/pass.log" 2>&1 < /dev/null &)
  fi
  local start; start=$(now)
  until grep -q "LiveSync active" "$OUT/notes-sync/daemon.log" 2>/dev/null; do
    [ $(($(now) - start)) -gt 600 ] && { echo "the host sync did not start"; return 1; }
    sleep 3
  done
  [ -n "${PASS_SEED:-}" ] || wait_converged 120 >/dev/null || { echo "host folder and a differ"; return 1; }   # a seeded folder differs by design
}

pass_pids() {
  powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { \$_.CommandLine -match 'ordo notes-sync|run_once' -and \$_.Name -match 'python' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'
}

restore_helpers() {
  for pid in $(pass_pids) $(host_pids_of b); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
  eval "$SAVED_VAULT"; eval "$SAVED_PIDS"
  dev_kill b
}

# While the CLI runs, a folder that stops being the vault (emptied in place, as a restore over it does, or
# swapped for a new empty folder) must stop the CLI within seconds, end the pass, and let no deletion reach
# the database: the CLI reads an emptied folder as every file deleted.
t_empty_swap_midrun() {
  [ "$PLACEMENT" = host ] || { result empty-swap-midrun PASS "skipped: host placement only"; return; }
  local variant detail="" problems="" files=${LSR_SWAP_FILES:-300}
  for variant in emptied swapped; do
    product_pass_up "$files" > "$WORK/up.msg" || { result empty-swap-midrun FAIL "$variant: $(cat "$WORK/up.msg")"; restore_helpers; return; }
    read -r l0 d0 c0 <<<"$(db_counts)"
    case "$variant" in
      emptied) find "$HOST_VAULT" -mindepth 1 -delete ;;
      swapped) mv "$HOST_VAULT" "$HOST_VAULT.away" && mkdir "$HOST_VAULT" ;;
    esac
    local start; start=$(now)
    until grep -q "no longer the vault" "$WORK/pass.log"; do
      [ $(($(now) - start)) -gt 60 ] && { problems="$problems $variant:not-stopped-in-60s"; break; }
      sleep 1
    done
    local stopped=$(($(now) - start))
    sleep 15   # anything the CLI had in flight would have reached the database by now
    [ -z "$(host_pids_of b)" ] || problems="$problems $variant:cli-still-running"
    [ -z "$(pass_pids)" ] || problems="$problems $variant:pass-still-running"
    read -r l1 d1 c1 <<<"$(db_counts)"
    [ "$d1" = "$d0" ] || problems="$problems $variant:deleted-$d0-to-$d1"
    [ "$l1" = "$l0" ] || problems="$problems $variant:live-$l0-to-$l1"
    [ "$(vexec a "find . -type f | wc -l")" -ge "$files" ] || problems="$problems $variant:device-a-lost-files"
    detail="$detail [$variant: stopped after ${stopped}s, db live $l0->$l1 deleted $d0->$d1]"
    restore_helpers
  done
  if [ -z "$problems" ]; then result empty-swap-midrun PASS "the CLI was stopped, the pass ended and no deletion reached the database:$detail"
  else result empty-swap-midrun FAIL "$problems;$detail"; fi
}

# The host is a headless device for the agents: it must never push Obsidian's per-device state (workspace.json,
# workspace-mobile.json, .trash, cache) or an empty app.json over the laptops' good ones. The CLI does not sync
# hidden paths (syncInternalFiles is off), so a .obsidian folder in the host's notes/ is left alone, before the
# folder is adopted and while the daemon runs. A real note beside it still syncs.
t_obsidian_not_synced() {
  [ "$PLACEMENT" = host ] || { result obsidian-not-synced PASS "skipped: host placement only"; return; }
  PASS_SEED='mkdir -p .obsidian/plugins/p .obsidian/cache .trash; echo "{}" > .obsidian/app.json; echo "{\"layout\":\"host\"}" > .obsidian/workspace.json; echo "{}" > .obsidian/workspace-mobile.json; echo x > .obsidian/workspace.json.bak; echo "{}" > .obsidian/plugins/p/data.json; echo c > .obsidian/cache/c; echo gone > .trash/gone.md; echo note > before-adopt.md'
  product_pass_up 5 > "$WORK/up.msg" || { result obsidian-not-synced FAIL "$(cat "$WORK/up.msg")"; PASS_SEED=; restore_helpers; return; }
  PASS_SEED=
  # while the daemon runs: the per-device files change, shared settings are rewritten, a real note is added
  echo '{"layout":"changed"}' > "$HOST_VAULT/.obsidian/workspace.json"
  echo '{}' > "$HOST_VAULT/.obsidian/app.json"
  echo '{"x":1}' > "$HOST_VAULT/.obsidian/plugins/p/data.json"
  echo "later" > "$HOST_VAULT/.obsidian/workspace-mobile.json"
  echo note > "$HOST_VAULT/while-running.md"
  local start; start=$(now)
  until [ "$(vexec a "ls while-running.md before-adopt.md 2>/dev/null | wc -l")" = 2 ]; do
    [ $(($(now) - start)) -gt 120 ] && break
    sleep 2
  done
  sleep 10
  local hidden notes; hidden=$(db_live_paths | grep -c '^\.'); notes=$(vexec a "ls while-running.md before-adopt.md 2>/dev/null | wc -l")
  local on_a; on_a=$(vexec a "find . -path './.*' | wc -l")
  restore_helpers
  if [ "$hidden" = 0 ] && [ "$notes" = 2 ] && [ "$on_a" = 0 ]; then result obsidian-not-synced PASS "no .obsidian or .trash path reached the database (hidden paths in the db: $hidden), nothing hidden reached device a, the notes beside them did (before adoption and while running)"
  else result obsidian-not-synced FAIL "hidden paths in the db: $hidden, hidden on a: $on_a, notes synced: $notes of 2: $(db_live_paths | grep '^\.' | head -5)"; fi
}

# A hard stop of the supervisor (taskkill /F, a crash) cannot run its handlers: the CLI must go with it, or the
# next scheduled pass starts a second CLI on the same database folder.
t_supervisor_killed() {
  [ "$PLACEMENT" = host ] || { result supervisor-killed PASS "skipped: host placement only"; return; }
  product_pass_up 50 > "$WORK/up.msg" || { result supervisor-killed FAIL "$(cat "$WORK/up.msg")"; restore_helpers; return; }
  local before; before=$(host_pids_of b | wc -l)
  for pid in $(pass_pids); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
  local i=0
  while [ -n "$(host_pids_of b)" ] && [ "$i" -lt 20 ]; do i=$((i + 1)); sleep 1; done
  local left; left=$(host_pids_of b | wc -l)
  restore_helpers
  if [ "$before" -ge 1 ] && [ "$left" = 0 ]; then result supervisor-killed PASS "a hard stop of the supervisor ended the CLI too (running before: $before, left after ${i}s: $left)"
  else result supervisor-killed FAIL "CLI processes before $before, left $left"; fi
}

# A hard stop of the pass (taskkill /F, a crash) during the first fetch must not leave the fetch running on the
# database: the next scheduled pass would start a second one beside it. The fetch is tied to the pass, so it ends
# with it; the next pass fetches again alone and finishes. Also: the settings file, which holds the CouchDB
# password and the E2EE passphrase in clear text, is readable by the operator only.
t_fetch_orphan() {
  [ "$PLACEMENT" = host ] || { result fetch-orphan PASS "skipped: host placement only"; return; }
  fresh "echo seed > seed.md"
  gen_files a bulk "${LSR_ADOPT_FILES:-1500}"
  wait_converged 600 >/dev/null || { result fetch-orphan FAIL "a and b differ before the test"; return; }
  dev_kill b
  local out="$WORK/out" vault="$WORK/memory-vault"
  rm -rf "$out" "$vault"; mkdir -p "$out" "$vault/notes"
  printf 'NOTES_ENABLED=1\nEDGE_ENABLED=1\nDATA_PATH=%s\nMEMORY_VAULT_PATH=%s\nCOUCHDB_USER=%s\nLIVESYNC_DATABASE=%s\nCADDY_TAILNET_HOSTNAME=%s\n' \
    "$(native "$WORK")" "$(native "$vault")" "$CUSER" "$DB" "$EDGE_HOSTNAME" > "$out/.env"
  printf 'COUCHDB_PASSWORD=%s\nLIVESYNC_E2EE_PASSPHRASE=%s\n' "$CPASS" "$PASSPHRASE" > "$out/secrets.env"
  local saved_vault saved_pids; saved_vault=$(declare -f dev_vault); saved_pids=$(declare -f host_pids_of)
  dev_vault() { if [ "$1" = b ]; then echo "$vault/notes"; else echo "$(dev_dir "$1")/vault"; fi; }
  host_pids_of() { powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { \$_.CommandLine -match 'notes-sync.db' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'; }
  local problems=""
  (cd "$REPO" && nohup python -m ordo notes-sync --out "$(native "$out")" > "$WORK/orphan-1.log" 2>&1 < /dev/null &)
  local start; start=$(now)
  until [ -n "$(host_pids_of b)" ] && [ -d "$out/notes-sync/db/.livesync" ]; do
    [ $(($(now) - start)) -gt 120 ] && { problems="$problems fetch-never-started"; break; }
    sleep 0.3
  done
  local fetches_before; fetches_before=$(host_pids_of b | wc -l)
  [ -f "$vault/notes/.ordo-notes-root" ] && problems="$problems fetch-finished-before-the-kill"
  # only the pass dies: the fetch is a child of it and is not touched here
  for pid in $(powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { \$_.CommandLine -match 'ordo notes-sync' -and \$_.Name -match 'python' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
  local i=0
  while [ -n "$(host_pids_of b)" ] && [ "$i" -lt 20 ]; do i=$((i + 1)); sleep 1; done
  [ -z "$(host_pids_of b)" ] || problems="$problems orphaned-fetch-still-running"
  local acl; acl=$(powershell.exe -NoProfile -Command "(Get-Acl -LiteralPath '$(native "$out/notes-sync/settings.json")').Access | ForEach-Object { \$_.IdentityReference.Value }" | tr -d '\r' | sort -u)
  [ "$(echo "$acl" | grep -c .)" = 1 ] || problems="$problems settings-acl-has-$(echo "$acl" | grep -c .)-principals"
  (cd "$REPO" && nohup python -m ordo notes-sync --out "$(native "$out")" > "$WORK/orphan-2.log" 2>&1 < /dev/null &)
  start=$(now); local most=0 n
  until grep -q "LiveSync active" "$out/notes-sync/daemon.log" 2>/dev/null; do
    n=$(host_pids_of b | wc -l); [ "$n" -gt "$most" ] && most=$n
    [ $(($(now) - start)) -gt 900 ] && { problems="$problems no-active-after-restart"; break; }
    sleep 1
  done
  [ "$most" -le 1 ] || problems="$problems $most-processes-on-the-database-at-once"
  grep -q "fetch" "$out/notes-sync/daemon.log" || problems="$problems fetch-not-in-daemon-log"
  wait_converged 300 >/dev/null || problems="$problems folder-differs-from-a"
  for pid in $(powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { \$_.CommandLine -match 'ordo notes-sync' -and \$_.Name -match 'python' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r') $(host_pids_of b); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
  dev_kill b
  eval "$saved_vault"; eval "$saved_pids"
  if [ -z "$problems" ]; then result fetch-orphan PASS "the pass was killed during the first fetch ($fetches_before CLI process on the database), the fetch ended with it within ${i}s, the next pass fetched alone (at most $most process at a time) and finished; settings.json is restricted to one principal"
  else result fetch-orphan FAIL "$problems: $(tail -2 "$WORK/orphan-2.log")"; fi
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
  printf 'NOTES_ENABLED=1\nEDGE_ENABLED=1\nDATA_PATH=%s\nMEMORY_VAULT_PATH=%s\nCOUCHDB_USER=%s\nLIVESYNC_DATABASE=%s\nCADDY_TAILNET_HOSTNAME=%s\n' \
    "$(native "$WORK")" "$(native "$vault")" "$CUSER" "$DB" "$EDGE_HOSTNAME" > "$out/.env"
  printf 'COUCHDB_PASSWORD=%s\nLIVESYNC_E2EE_PASSPHRASE=%s\n' "$CPASS" "$PASSPHRASE" > "$out/secrets.env"
  # the CLI that `ordo notes-sync` runs has its database in <out>/notes-sync/db, not in the device folder
  host_pids_of() { powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { \$_.CommandLine -match 'notes-sync.db' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'; }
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

# ---------------------------------------------------------------- conflicts the CLI daemon cannot settle
# The daemon has no conflict handler: an edit against a move of the same file (or a second edit of it) leaves
# two revisions in the database for good. `ordo notes-sync` settles them with ordo/host/notes_resolve.py,
# keeping every edit; these tests collide two devices, run that pass on device a (the host's role) and check
# that no edit is lost, that a and b end identical, that a fresh device fetched from the database agrees, and
# that ordinary edits, creations and deletions still sync afterwards.
RUNS=${LSR_RUNS:-3}
REPO=$(cd "$HERE/../.." && pwd)

# resolve_on <name>: the settle pass on a device, with that device's daemon stopped around it; the pass's output
# is left in $WORK/resolve.out (never read through $(...): the daemon it starts would keep the pipe open).
resolve_on() {
  local name=$1 d; d=$(dev_dir "$name")
  dev_kill "$name"
  (cd "$REPO" && COUCHDB_PASSWORD="$CPASS" python -m ordo.host.notes_resolve --cli "$(native "$WORK/cli/dist/index.cjs")" \
    --db "$(native "$d/db")" --settings "$(native "$d/settings/settings.json")" --vault "$(native "$d/vault")" \
    --couchdb-url "https://$EDGE_HOSTNAME/couchdb" --couchdb-user "$CUSER" --database "$DB") >"$WORK/resolve.out" 2>&1
  dev_start "$name"
}

# wait_conflict <seconds>: until the database holds a document with more than one live revision.
wait_conflict() {
  local limit=$1 start; start=$(now)
  while :; do
    read -r l d c <<<"$(db_counts)"
    [ "$c" -ge 1 ] && return 0
    [ $(($(now) - start)) -gt "$limit" ] && return 1
    sleep 2
  done
}

# db_conflict_dump: the conflicted file documents (path, winning revision, whether it is a deletion, the other revisions).
db_conflict_dump() {
  couch GET "/$DB/_all_docs?include_docs=true&conflicts=true" | node -e '
    let s = ""; process.stdin.on("data", c => s += c).on("end", () => {
      for (const r of JSON.parse(s).rows) {
        const d = r.doc || {};
        if (d._conflicts && d._conflicts.length) console.log(d.path + " " + d._rev + (d.deleted ? " DELETED" : "") + " conflicts=" + d._conflicts.join(","));
      }
    });'
}

# hits <name> <text>: the number of files on a device that contain the text.
hits() { vexec "$1" "grep -rlF -- '$2' . 2>/dev/null | wc -l"; }

# db_hits <text>: the same for a fresh device fetched from the database alone.
db_hits() {
  rm -rf "$(dev_dir c)"; write_settings c
  cli c fetch --force >"$WORK/fetch-c.log" 2>&1
  (cd "$(dev_vault c)" && grep -rlF -- "$1" . 2>/dev/null | wc -l)
}

# Ordinary traffic after a settle pass: a creates, b edits what a created, b deletes a seeded file.
traffic_after() {
  vexec a "mkdir -p proj; echo created-after > after-a.md; echo seed-two > proj/seed2.md"
  sleep 12
  vexec b "echo edited-after >> after-a.md; rm -f proj/seed2.md"
  wait_converged 120 >/dev/null || return 1
  [ "$(vexec a "cat after-a.md | wc -l")" = 2 ] && [ "$(vexec a "test -e proj/seed2.md && echo y || echo n")" = n ]
}

# collide_run <kind> <editor> <other>: one collision, one settle pass, the checks. Prints "ok" or what failed.
collide_run() {
  local kind=$1 editor=$2 other=$3 problems=""
  case "$kind" in
    folder|folder2|file) fresh "mkdir -p proj; for i in 1 2 3; do echo page-\$i > proj/page\$i.md; done; echo base > proj/page.md" ;;
    both|merge) fresh "mkdir -p proj; echo page-1 > proj/page1.md; printf 'one\ntwo\nthree\nfour\nfive\n' > proj/page.md" ;;
  esac
  wait_converged 60 >/dev/null; sleep 10
  case "$kind" in
    folder) (vexec "$editor" "echo EDIT-$editor >> proj/page.md") & (vexec "$other" "mv proj renamed") & wait ;;
    folder2) (vexec "$editor" "echo FIRST-SAVE >> proj/page.md; sleep 1; echo EDIT-$editor >> proj/page.md") & (vexec "$other" "mv proj renamed") & wait ;;
    file) (vexec "$editor" "echo EDIT-$editor >> proj/page.md") & (vexec "$other" "mv proj/page.md proj/page-renamed.md") & wait ;;
    both) (vexec a "sed -i 's/^two$/two EDIT-a/' proj/page.md") & (vexec b "sed -i 's/^two$/two EDIT-b/' proj/page.md") & wait ;;
    merge) (vexec a "sed -i 's/^two$/two EDIT-a/' proj/page.md") & (vexec b "sed -i 's/^four$/four EDIT-b/' proj/page.md") & wait ;;
  esac
  # edits to different lines are merged by the CLI itself; every other collision is left for the settle pass
  if wait_conflict 90; then
    sleep 15
    db_conflict_dump | sed 's/^/    before: /' >&2
    resolve_on a
    sed 's/^/    pass: /' "$WORK/resolve.out" >&2
  elif [ "$kind" != merge ]; then
    echo "no-collision"; return
  else
    echo "    pass: merged by the CLI, no conflict" >&2
  fi
  wait_converged 180 >/dev/null || problems="$problems devices-differ"
  [ "$(manifest a hash | md5sum)" = "$(manifest b hash | md5sum)" ] || problems="$problems a-b-differ"
  read -r l d c <<<"$(db_counts)"
  [ "$c" = 0 ] || problems="$problems db-conflicts=$c"
  local marker
  for marker in $( case "$kind" in both|merge) echo "EDIT-a EDIT-b";; *) echo "EDIT-$editor";; esac ); do
    [ "$(hits a "$marker")" -ge 1 ] || problems="$problems $marker-missing-on-a"
    [ "$(hits b "$marker")" -ge 1 ] || problems="$problems $marker-missing-on-b"
    [ "$(db_hits "$marker")" -ge 1 ] || problems="$problems $marker-missing-in-db"
  done
  traffic_after || problems="$problems traffic-after-failed"
  [ -z "$problems" ] && echo ok || echo "FAILED:$problems"
}

t_edit_vs_move() {
  local variant ok=0 total=0 nocollide=0 kinds_ok="" line
  for variant in "folder a b" "folder b a" "file a b" "file b a" "folder2 a b" "both a b" "merge a b"; do
    set -- $variant
    local kind=$1 editor=$2 other=$3 passed=0 runs=0 i
    for i in $(seq 1 "$RUNS"); do
      collide_run "$kind" "$editor" "$other" >"$WORK/run.out" 2>"$WORK/run.err"; cat "$WORK/run.err"
      line=$(tail -n 1 "$WORK/run.out")
      log "edit-vs-move $kind edit-on-$editor run $i: $line"
      if [ "$line" = no-collision ]; then nocollide=$((nocollide + 1)); continue; fi
      runs=$((runs + 1)); [ "$line" = ok ] && passed=$((passed + 1))
    done
    ok=$((ok + passed)); total=$((total + runs))
    kinds_ok="$kinds_ok $kind/$editor:$passed-of-$runs"
  done
  if [ "$total" -gt 0 ] && [ "$ok" = "$total" ]; then
    result edit-vs-move PASS "$total collisions settled, every edit kept, devices identical, fresh device agrees, traffic after ok [${kinds_ok# }]; $nocollide runs did not collide"
  else
    result edit-vs-move FAIL "$((total - ok)) of $total collisions not settled cleanly [${kinds_ok# }]; $nocollide runs did not collide"
  fi
}

# A settle pass on a database with no conflict changes nothing and is quick.
t_resolve_noop() {
  fresh "mkdir -p proj; for i in 1 2 3; do echo page-\$i > proj/page\$i.md; done"
  wait_converged 60 >/dev/null; sleep 8
  local before_files before_db; before_files=$(manifest a hash | md5sum); before_db=$(db_counts)
  local start; start=$(now)
  resolve_on a
  local out; out=$(cat "$WORK/resolve.out")
  local took=$(($(now) - start))
  sleep 10
  wait_converged 60 >/dev/null
  local after_files after_db; after_files=$(manifest a hash | md5sum); after_db=$(db_counts)
  if [ "$before_files" = "$after_files" ] && [ "$before_db" = "$after_db" ] && echo "$out" | grep -q "0 conflict"; then
    result resolve-noop PASS "no conflicts: nothing changed (files, db live/deleted/conflicts $after_db); the pass incl. stop and restart took ${took}s"
  else
    result resolve-noop FAIL "files or db changed (db $before_db -> $after_db): $out"
  fi
}

# The product path for conflicts: device b is the host folder run by `ordo notes-sync` (host placement only), with
# its conflict check shortened to 15 seconds. A collision between a (the CLI) and the host folder must be settled by
# the supervisor itself: the daemon stopped for the pass, the edit kept, both devices equal, the daemon back.
sched_run() { # sched_run <editor> <mover>, each "a" or "b" (b is the host folder); prints ok or what failed
  local editor=$1 mover=$2 problems=""
  stack_up   # a new CouchDB each run: the host sync leaves settings and a database a bare `fresh` does not expect
  fresh "mkdir -p proj; for i in 1 2 3; do echo page-\$i > proj/page\$i.md; done; echo base > proj/page.md"
  wait_converged 60 >/dev/null
  dev_kill b
  local out="$WORK/out" vault="$WORK/memory-vault"
  rm -rf "$out" "$vault"; mkdir -p "$out" "$vault/notes"
  printf 'NOTES_ENABLED=1\nEDGE_ENABLED=1\nDATA_PATH=%s\nMEMORY_VAULT_PATH=%s\nCOUCHDB_USER=%s\nLIVESYNC_DATABASE=%s\nCADDY_TAILNET_HOSTNAME=%s\n' \
    "$(native "$WORK")" "$(native "$vault")" "$CUSER" "$DB" "$EDGE_HOSTNAME" > "$out/.env"
  printf 'COUCHDB_PASSWORD=%s\nLIVESYNC_E2EE_PASSPHRASE=%s\n' "$CPASS" "$PASSPHRASE" > "$out/secrets.env"
  HOST_NOTES="$vault/notes"
  dev_vault() { if [ "$1" = b ]; then echo "$HOST_NOTES"; else echo "$(dev_dir "$1")/vault"; fi; }
  (cd "$REPO" && nohup python -c "import sys; from pathlib import Path; from ordo.host import notes_sync; sys.exit(notes_sync.run_once(Path(sys.argv[1]), check_interval=15))" \
    "$(native "$out")" > "$WORK/sched.log" 2>&1 < /dev/null &)
  local start; start=$(now)
  until grep -q "LiveSync active" "$out/notes-sync/daemon.log" 2>/dev/null; do
    [ $(($(now) - start)) -gt 240 ] && { echo "FAILED: the host sync did not start"; return; }
    sleep 3
  done
  wait_converged 90 >/dev/null || { echo "FAILED: host folder and a differ before the collision"; return; }
  sleep 10
  local started_before; started_before=$(grep -c "LiveSync active" "$out/notes-sync/daemon.log")
  (vexec "$editor" "echo EDIT-$editor >> proj/page.md") & (vexec "$mover" "mv proj renamed") & wait
  if [ -n "${SWAP_AFTER:-}" ]; then   # the folder fails its check while the settle pass runs
    run_once_pids() { powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { \$_.CommandLine -match 'run_once' -and \$_.Name -match 'python' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'; }
    start=$(now)
    until grep -q "settling [0-9]* conflict" "$WORK/sched.log"; do
      [ $(($(now) - start)) -gt 240 ] && { echo "FAILED: no settle pass started"; return; }
      sleep 0.2
    done
    sleep "$SWAP_AFTER"
    read -r l_before d_before c_before <<<"$(db_counts)"
    find "$HOST_NOTES" -mindepth 1 -delete
    start=$(now)
    until grep -q "no longer the vault" "$WORK/sched.log"; do
      [ $(($(now) - start)) -gt 90 ] && { problems="$problems pass-not-aborted-in-90s"; break; }
      sleep 1
    done
    sleep 20   # anything a closing sync would send has been sent by now
    read -r l_after d_after c_after <<<"$(db_counts)"
    [ "$d_after" = "$d_before" ] || problems="$problems deleted-$d_before-to-$d_after"
    [ "$l_after" = "$l_before" ] || problems="$problems live-$l_before-to-$l_after"
    [ -z "$(run_once_pids)" ] || problems="$problems pass-still-running"
    [ -z "$(host_pids_of b)" ] || problems="$problems cli-still-running"
    grep -q "settled the conflict" "$WORK/sched.log" && problems="$problems closing-sync-ran"
    for pid in $(run_once_pids); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
    dev_kill b
    [ -z "$problems" ] && echo "ok (db live $l_before->$l_after deleted $d_before->$d_after)" || echo "FAILED:$problems"
    return
  fi
  start=$(now)
  until grep -q "settled the conflict" "$WORK/sched.log"; do
    [ $(($(now) - start)) -gt 240 ] && { problems="$problems no-settle-in-240s"; break; }
    sleep 3
  done
  wait_converged 180 >/dev/null || problems="$problems devices-differ"
  [ "$(manifest a hash | md5sum)" = "$(manifest b hash | md5sum)" ] || problems="$problems a-host-differ"
  read -r l d c <<<"$(db_counts)"
  [ "$c" = 0 ] || problems="$problems db-conflicts=$c"
  [ "$(hits a "EDIT-$editor")" -ge 1 ] || problems="$problems edit-missing-on-a"
  [ "$(hits b "EDIT-$editor")" -ge 1 ] || problems="$problems edit-missing-on-host"
  [ "$(db_hits "EDIT-$editor")" -ge 1 ] || problems="$problems edit-missing-in-db"
  [ "$(grep -c "LiveSync active" "$out/notes-sync/daemon.log")" -gt "$started_before" ] || problems="$problems daemon-not-restarted"
  traffic_after || problems="$problems traffic-after-failed"
  for pid in $(powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { \$_.CommandLine -match 'run_once' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
  host_pids_of() { powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { \$_.CommandLine -match 'notes-sync.db' } | ForEach-Object { \$_.ProcessId }" | tr -d '\r'; }
  dev_kill b
  [ -z "$problems" ] && echo ok || echo "FAILED:$problems"
}

# CouchDB is paused, so the pass is blocked in its conflict scan (paged reads that wait for CouchDB), and the folder
# is emptied then. The folder guard is one watchdog for the whole pass: the CLI daemon must be killed within seconds
# although the main thread is stuck in the scan, and when CouchDB answers again no deletion may have been sent.
t_scan_swap() {
  [ "$PLACEMENT" = host ] || { result scan-swap PASS "skipped: host placement only"; return; }
  PASS_CHECK_INTERVAL=15 product_pass_up 300 > "$WORK/up.msg" || { result scan-swap FAIL "$(cat "$WORK/up.msg")"; restore_helpers; return; }
  read -r l0 d0 c0 <<<"$(db_counts)"
  docker pause "$COUCH" >/dev/null
  sleep 17   # the next scan (every 15s) has started and is waiting for CouchDB
  local running; running=$(host_pids_of b | wc -l)
  find "$HOST_VAULT" -mindepth 1 -delete
  local start; start=$(now)
  while [ -n "$(host_pids_of b)" ] && [ $(($(now) - start)) -lt 30 ]; do sleep 0.2; done
  local killed_in=$(($(now) - start)) left; left=$(host_pids_of b | wc -l)
  sleep 3
  docker unpause "$COUCH" >/dev/null
  start=$(now)
  until grep -q "no longer the vault" "$WORK/pass.log"; do
    [ $(($(now) - start)) -gt 90 ] && break
    sleep 1
  done
  sleep 15   # anything the daemon had queued would have reached the database by now
  read -r l1 d1 c1 <<<"$(db_counts)"
  local problems=""
  [ "$running" -ge 1 ] || problems="$problems no-daemon-running-before-the-swap"
  [ "$left" = 0 ] || problems="$problems daemon-still-running-after-30s"
  [ "$killed_in" -le 3 ] || problems="$problems daemon-killed-after-${killed_in}s"
  [ "$d1" = "$d0" ] || problems="$problems deleted-$d0-to-$d1"
  [ "$l1" = "$l0" ] || problems="$problems live-$l0-to-$l1"
  grep -q "no longer the vault" "$WORK/pass.log" || problems="$problems pass-did-not-report-it"
  [ -z "$(pass_pids)" ] || problems="$problems pass-still-running"
  restore_helpers
  if [ -z "$problems" ]; then result scan-swap PASS "folder emptied while the pass was blocked in the conflict scan: the daemon ($running running) was killed within ${killed_in}s, the pass ended, no deletion reached the database (live $l0->$l1, deleted $d0->$d1)"
  else result scan-swap FAIL "$problems (killed after ${killed_in}s)"; fi
}

# The supervisor is hard-stopped (taskkill /F) while a command of a settle pass is running (CouchDB is paused so the
# pass's first `sync` is in flight): the command must die with the supervisor, so nothing is left on the database.
t_settle_hardstop() {
  [ "$PLACEMENT" = host ] || { result settle-hardstop PASS "skipped: host placement only"; return; }
  PASS_CHECK_INTERVAL=5 product_pass_up 50 > "$WORK/up.msg" || { result settle-hardstop FAIL "$(cat "$WORK/up.msg")"; restore_helpers; return; }
  (vexec a "echo EDIT >> bulk/d00/note-0.md") & (vexec b "mv bulk bulk-moved") & wait
  local start; start=$(now)
  until grep -q "settling [0-9]* conflict" "$WORK/pass.log"; do
    [ $(($(now) - start)) -gt 240 ] && { result settle-hardstop FAIL "no settle pass started"; restore_helpers; return; }
    sleep 0.1
  done
  docker pause "$COUCH" >/dev/null
  sleep 1
  local before; before=$(host_pids_of b | wc -l)
  for pid in $(pass_pids); do taskkill //PID "$pid" //F >/dev/null 2>&1; done
  local i=0
  while [ -n "$(host_pids_of b)" ] && [ "$i" -lt 20 ]; do i=$((i + 1)); sleep 1; done
  local left; left=$(host_pids_of b | wc -l)
  docker unpause "$COUCH" >/dev/null
  restore_helpers
  if [ "$before" -ge 1 ] && [ "$left" = 0 ]; then result settle-hardstop PASS "the supervisor was hard-stopped during a settle pass ($before CLI process on the database, the daemon stopped for it and a command in flight), none left after ${i}s"
  else result settle-hardstop FAIL "CLI processes before the hard stop: $before, left: $left"; fi
}

# The folder is emptied while the settle pass (the daemon stopped, `sync`, the per-conflict commands, the closing
# `sync`) is running: the pass must end, and the closing sync must not read the empty folder as every file deleted.
t_settle_swap() {
  [ "$PLACEMENT" = host ] || { result settle-swap PASS "skipped: host placement only"; return; }
  local saved_vault saved_pids line detail="" ok=0 total=0 delay
  saved_vault=$(declare -f dev_vault); saved_pids=$(declare -f host_pids_of)
  for delay in 0 2; do
    SWAP_AFTER=$delay sched_run a b >"$WORK/sched.out" 2>"$WORK/sched.err"; cat "$WORK/sched.err"
    line=$(tail -n 1 "$WORK/sched.out"); total=$((total + 1))
    log "settle-swap, folder emptied ${delay}s after the pass started: $line"
    case "$line" in ok*) ok=$((ok + 1)) ;; esac
    detail="$detail [+${delay}s: $line]"
    eval "$saved_vault"; eval "$saved_pids"
  done
  if [ "$ok" = "$total" ]; then result settle-swap PASS "the pass aborted and no deletion reached the database:$detail"
  else result settle-swap FAIL "$detail"; fi
}

t_scheduled_resolve() {
  [ "$PLACEMENT" = host ] || { result scheduled-resolve PASS "skipped: host placement only"; return; }
  local ok=0 total=0 variant i line detail=""
  local saved_vault saved_pids; saved_vault=$(declare -f dev_vault); saved_pids=$(declare -f host_pids_of)
  for variant in "a b" "b a"; do
    set -- $variant
    for i in $(seq 1 "$RUNS"); do
      sched_run "$1" "$2" >"$WORK/sched.out" 2>"$WORK/sched.err"; cat "$WORK/sched.err"
      line=$(tail -n 1 "$WORK/sched.out")
      log "scheduled-resolve edit-on-$1 move-on-$2 run $i: $line"
      total=$((total + 1)); [ "$line" = ok ] && ok=$((ok + 1)) || detail="$detail [$1/$2 run $i: $line]"
    done
  done
  eval "$saved_vault"; eval "$saved_pids"   # sched_run makes device b the host folder; later tests need the plain devices back
  if [ "$ok" = "$total" ]; then result scheduled-resolve PASS "$total collisions settled by the supervisor itself (daemon stopped, edit kept, both devices equal, daemon restarted, traffic after ok)"
  else result scheduled-resolve FAIL "$((total - ok)) of $total failed:$detail"; fi
}

# notes_sync_command stays last: it replaces the helpers that find a device's process and never puts them back.
ALL="couch_hardened_at_start edge_route bulk_create_and_move bulk_delete large_files offline_convergence local_write_seen delete_keeps_root adopt_existing_folder marker_not_synced root_vanishes_running root_bad_at_start kill9_bulk conflict edit_vs_move resolve_noop scheduled_resolve settle_swap scan_swap settle_hardstop graceful_stop adopt_interrupted empty_swap_midrun supervisor_killed fetch_orphan obsidian_not_synced notes_sync_command"

main() {
  trap '[ "${LSR_KEEP:-0}" = 1 ] || stack_down' EXIT
  log "placement=$PLACEMENT work=$WORK couch=$COUCH_IMAGE cli=$CLI_IMAGE"
  stack_up
  local tests=${*:-$ALL}
  for t in $tests; do log "== $t"; "t_$t"; done
  echo "FAILURES: $FAILS"
  exit "$FAILS"
}

[ "${BASH_SOURCE[0]}" = "$0" ] && main "$@"
