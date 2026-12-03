#!/usr/bin/env bash
# End-to-end check of the bridge's delete guard against a real CouchDB and a real bind mount.
# Not part of CI (it needs Docker and about twenty-five minutes). Run it after changing delete-guard.ts,
# patch-storage-peer.ts or the bridge's pinned source:
#
#   services/obsidian-livesync/e2e-bulk.sh <image> [work-dir]
#
# <image> is a built ordo/livesync-bridge image. It starts a throwaway CouchDB and bridge on their
# own network, with short guard timings, and proves three things:
#   1. a folder of files moved on the host right after it was uploaded (more files than the burst
#      limit) is deleted at its old path and uploaded at its new path, with no restart of the
#      bridge. The bridge's own uploads come back through the database's changes feed minutes
#      later, while the deletion is still held: those versions must not be written back, or the
#      old folder reappears and the move is undone;
#   2. a folder that vanishes and comes back inside the bulk hold deletes nothing;
#   3. a single deleted file is still propagated by the ordinary hold.
# Everything it creates is removed on exit. The credentials below exist only inside this test.
set -u

IMAGE=${1:?usage: e2e-bulk.sh <bridge image> [work-dir]}
WORK=${2:-$(mktemp -d)}
COUCH_IMAGE="couchdb:3.5.3@sha256:bed314d10cdf58c0fff63352db4c3f168df58a185a773c0e2295105375c5ef10"
NET=lsb-e2e-net
COUCH=lsb-e2e-couch
BRIDGE=lsb-e2e-bridge
DB=e2enotes
USER_NAME=e2e
USER_PW=e2e-only-password
FILES=520
BURST=50
HOLD_MS=5000
BULK_HOLD_MS=240000

cleanup() {
  docker rm -f "$BRIDGE" "$COUCH" >/dev/null 2>&1
  docker network rm "$NET" >/dev/null 2>&1
  rm -rf "$WORK/notes"
}
trap cleanup EXIT
cleanup
mkdir -p "$WORK/notes/keep" "$WORK/notes/moved-from"
NOTES_WIN=$(cygpath -w "$WORK/notes" 2>/dev/null || echo "$WORK/notes")

fail() { echo "E2E FAIL: $*"; docker logs --tail 40 "$BRIDGE" 2>&1 | cut -c1-200; exit 1; }

# count_docs <path prefix> <true|false for deleted>: file documents under a prefix in the database.
count_docs() {
  docker exec "$COUCH" curl -fsS -u "$USER_NAME:$USER_PW" -H 'Content-Type: application/json' \
    -X POST "http://127.0.0.1:5984/$DB/_find" \
    -d "{\"selector\":{\"path\":{\"\$gte\":\"$1\",\"\$lt\":\"$1￰\"}},\"fields\":[\"path\",\"deleted\"],\"limit\":5000}" \
    | python -c "
import json, sys
docs = json.load(sys.stdin)['docs']
wanted = sys.argv[1] == 'true'
print(sum(1 for d in docs if bool(d.get('deleted')) == wanted))" "$2"
}

# wait_for <seconds> <description> <command...>: poll until the command prints the expected value.
wait_for() {
  local limit=$1 what=$2 expected=$3; shift 3
  local waited=0 got=""
  while [ "$waited" -lt "$limit" ]; do
    got=$("$@" 2>/dev/null)
    [ "$got" = "$expected" ] && { echo "ok: $what ($got) after ${waited}s"; return 0; }
    sleep 5; waited=$((waited + 5))
  done
  fail "$what: expected $expected, got '$got' after ${limit}s"
}

docker network create "$NET" >/dev/null || fail "network"
docker run -d --name "$COUCH" --network "$NET" -e COUCHDB_USER="$USER_NAME" -e COUCHDB_PASSWORD="$USER_PW" \
  "$COUCH_IMAGE" >/dev/null || fail "couchdb start"

for i in $(seq 1 5); do echo "keep $i" > "$WORK/notes/keep/keep-$i.md"; done
for i in $(seq 1 "$FILES"); do echo "note $i" > "$WORK/notes/moved-from/note-$i.md"; done

MSYS_NO_PATHCONV=1 docker run -d --name "$BRIDGE" --network "$NET" \
  -e COUCHDB_INTERNAL_URL="http://$COUCH:5984" -e COUCHDB_USER="$USER_NAME" -e COUCHDB_PASSWORD="$USER_PW" \
  -e LIVESYNC_DATABASE="$DB" -e LIVESYNC_E2EE_PASSPHRASE="e2e-only-passphrase" \
  -e CHOKIDAR_USEPOLLING=1 -e CHOKIDAR_INTERVAL=2000 \
  -e LSB_DELETE_HOLD_MS="$HOLD_MS" -e LSB_DELETE_BURST_LIMIT="$BURST" -e LSB_DELETE_BULK_HOLD_MS="$BULK_HOLD_MS" \
  -v "$NOTES_WIN:/app/data/notes" "$IMAGE" >/dev/null || fail "bridge start"

# The watcher does not report files that existed before it started (the offline scan is off):
# touch them once it is watching, as an agent's write would.
wait_for 120 "bridge is watching" 1 sh -c "docker logs $BRIDGE 2>&1 | grep -c 'Scan offline changes' | head -1"
sleep 8
find "$WORK/notes" -type f -exec touch {} +
wait_for 900 "all files uploaded" $((FILES + 5)) count_docs "" false

echo "--- 1. move a folder of $FILES files (burst limit $BURST)"
mv "$WORK/notes/moved-from" "$WORK/notes/moved-to"
wait_for 60 "guard entered bulk mode" 1 sh -c "docker logs $BRIDGE 2>&1 | grep -c 'delete guard: BULK, more than' "
[ "$(count_docs "moved-from/" true)" = "0" ] || fail "a bulk was propagated before its hold"
# The uploads of the old paths now come back through the changes feed. The deletion is held, the
# documents are still live: without protection the storage peer writes the files again.
old_files_on_disk() { find "$WORK/notes/moved-from" -type f 2>/dev/null | wc -l | tr -d ' '; }
waited=0
while [ "$waited" -lt $(( BULK_HOLD_MS / 1000 * 3 + 120 )) ] && [ "$(count_docs "moved-from/" true)" != "$FILES" ]; do
  [ "$(old_files_on_disk)" = "0" ] || fail "a held deletion was undone: $(old_files_on_disk) old files were written back"
  sleep 10; waited=$((waited + 10))
done
echo "info: $(docker logs "$BRIDGE" 2>&1 | grep -c 'not restored: it is the version that was deleted here') returning versions were refused while the deletion was held"
wait_for 60 "old paths deleted" "$FILES" count_docs "moved-from/" true
wait_for 600 "new paths uploaded" "$FILES" count_docs "moved-to/" false
[ "$(old_files_on_disk)" = "0" ] || fail "old files exist again after the move was propagated"
[ "$(count_docs "keep/" false)" = "5" ] || fail "a file outside the move was touched"
[ "$(docker inspect -f '{{.RestartCount}}' "$BRIDGE")" = "0" ] || fail "the bridge restarted"
docker logs "$BRIDGE" 2>&1 | grep -q "TRIPPED" && fail "the guard tripped on a deliberate move"

echo "--- 2. a folder vanishes and comes back inside the bulk hold"
mv "$WORK/notes/moved-to" "$WORK/moved-away"
sleep $(( (HOLD_MS / 1000) + 6 ))
mv "$WORK/moved-away" "$WORK/notes/moved-to"
sleep $(( (BULK_HOLD_MS / 1000) * 2 + 15 ))
[ "$(count_docs "moved-to/" true)" = "0" ] || fail "files that came back were deleted"
[ "$(count_docs "moved-to/" false)" = "$FILES" ] || fail "files that came back are not live"
docker logs "$BRIDGE" 2>&1 | grep -q "present again" || fail "the guard did not see the files come back"

echo "--- 3. one deleted file takes the ordinary hold"
rm "$WORK/notes/keep/keep-1.md"
wait_for 90 "single deletion propagated" 1 count_docs "keep/" true
[ "$(count_docs "keep/" false)" = "4" ] || fail "more than one file of keep/ was deleted"

echo "E2E PASS"
