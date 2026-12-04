"""Settle the conflicts the notes sync cannot settle, without losing an edit.

The LiveSync CLI daemon has no conflict handler. When a file is edited on one device at nearly the same
time as its folder is moved (or the file renamed) on another, or when two devices edit the same file,
CouchDB keeps both revisions of the file's document as a conflict, the daemon never picks one, and the
devices stay different for good (docs/runbooks/notes-sync.md). The Obsidian plugin settles conflicts in its
own dialog; the host has no dialog, so this module does what the plugin's dialog does, in batch:

* A conflict between a live revision and a deletion keeps the live revision: the edit comes back at the
  path it was edited at, next to the moved copy. The deletion is dropped (it was a move's leftover).
* A conflict between two live revisions keeps CouchDB's winner at the path and stores every other live
  revision as a conflict copy, `<name>.conflict-<revision hash>.<ext>`, in the same folder. Both
  versions are files on every device and the person reconciles them.
* A conflict between deletions keeps the winner (nothing is lost).

The CLI's `resolve <path> <revision>` is the only operation that settles a conflict, and it keeps one
revision and deletes the others. A conflict copy is written first (`cat-rev` then `push`), and a
conflict is resolved only after every copy it needs is in the CLI's database, so no step can lose an edit.
`resolve` needs the CLI's database to itself (a second CLI process cannot initialise while the daemon
runs), so the supervisor stops the daemon for the length of a pass and starts it again. Looking for
conflicts is one read of CouchDB and leaves the daemon alone.
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from .notes_children import RootLost, children

CHECK_INTERVAL_SECONDS = 300.0
# A conflict is settled only when it was there on two checks in a row: the plugin on a device settles
# many conflicts by itself within moments (a merge of edits to different lines, its own dialog), and the
# pass should not race it.
CHECKS_BEFORE_RESOLVING = 2
# A conflict whose settlement failed is not tried again at the next check: it waits 1, 2, 4, ... checks
# (at most MAX_BACKOFF_CHECKS, about an hour at the default interval) after each failure, so a conflict that
# cannot be settled costs the daemon a stop now and then, not one in every check.
MAX_BACKOFF_CHECKS = 12
CLI_TIMEOUT_SECONDS = 600
COUCHDB_TIMEOUT_SECONDS = 60
PAGE_SIZE = 500
# LiveSync stores the content chunks of a file under ids that start with "h:". They never conflict and
# are most of the database, so the scan of file documents skips that range.
CHUNK_ID_START, CHUNK_ID_END = "h:", "h;"
CONFLICT_MARKER = ".conflict-"

CliRunner = Callable[[Sequence[str]], "subprocess.CompletedProcess[bytes]"]
Guard = Callable[[], None]   # raises RootLost when the folder is no longer the vault (notes_children)
# How often a running CLI command is polled for its end (so a stop signal to this process is handled).
POLL_SECONDS = 0.2
ArgvFor = Callable[..., list[str]]
Get = Callable[[str], object]


@dataclasses.dataclass(frozen=True)
class Revision:
    rev: str
    deleted: bool

    @property
    def generation(self) -> int:
        return int(self.rev.split("-", 1)[0])

    @property
    def short_hash(self) -> str:
        return self.rev.split("-", 1)[1][:8]


@dataclasses.dataclass(frozen=True)
class Conflict:
    doc_id: str
    path: str
    winner: Revision
    others: tuple[Revision, ...]

    @property
    def signature(self) -> tuple[str, frozenset[str]]:
        return (self.doc_id, frozenset(r.rev for r in (self.winner, *self.others)))


@dataclasses.dataclass(frozen=True)
class Plan:
    keep: str
    copies: tuple[tuple[str, str], ...]   # (revision to store, path to store it at)


def conflict_copy_path(path: str, revision: Revision) -> str:
    folder, _, name = path.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:   # no extension, or a name that is only an extension (".hidden")
        stem, ext = name, ""
    else:
        ext = "." + ext
    copy = f"{stem}{CONFLICT_MARKER}{revision.short_hash}{ext}"
    return f"{folder}/{copy}" if folder else copy


def plan(conflict: Conflict) -> Plan:
    """What to keep and what to store beside it so that no live revision is dropped."""
    everything = (conflict.winner, *conflict.others)
    live = [r for r in everything if not r.deleted]
    if not live:
        return Plan(keep=conflict.winner.rev, copies=())
    keep = conflict.winner if not conflict.winner.deleted else max(live, key=lambda r: (r.generation, r.rev))
    copies = tuple((r.rev, conflict_copy_path(conflict.path, r)) for r in sorted(live, key=lambda r: r.rev) if r is not keep)
    return Plan(keep=keep.rev, copies=copies)


# --------------------------------------------------------------------------- #
# CouchDB: which documents are in conflict
# --------------------------------------------------------------------------- #


def couchdb_get(url: str, user: str, password: str) -> Get:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()

    def get(path: str) -> object:
        req = urllib.request.Request(url + path, headers={"Authorization": f"Basic {token}"})
        with urllib.request.urlopen(req, timeout=COUCHDB_TIMEOUT_SECONDS) as resp:
            return json.load(resp)
    return get


def _is_deleted(doc: Mapping[str, object]) -> bool:
    return bool(doc.get("deleted") or doc.get("_deleted"))


def find_conflicts(get: Get, database: str) -> list[Conflict]:
    """Every file document that has more than one live branch. One paged read of the file documents."""
    db = urllib.parse.quote(database, safe="")
    found: list[Conflict] = []
    for start, end in (("", CHUNK_ID_START), (CHUNK_ID_END, "")):
        last_id: str | None = None
        while True:
            query = {"include_docs": "true", "conflicts": "true", "limit": str(PAGE_SIZE + 1)}
            if start or last_id:
                query["startkey"] = json.dumps(last_id or start)
            if end:
                query["endkey"] = json.dumps(end)
                query["inclusive_end"] = "false"
            page = get(f"/{db}/_all_docs?{urllib.parse.urlencode(query)}")
            rows = page["rows"]   # type: ignore[index]
            for row in rows[:PAGE_SIZE]:
                doc = row.get("doc") or {}
                if doc.get("_conflicts") and doc.get("type") in ("plain", "newnote"):
                    found.append(_conflict_of(get, db, doc))
            if len(rows) <= PAGE_SIZE:
                break
            last_id = rows[PAGE_SIZE]["id"]
    return found


def _conflict_of(get: Get, db: str, doc: Mapping[str, object]) -> Conflict:
    doc_id = str(doc["_id"])
    others = []
    for rev in doc["_conflicts"]:   # type: ignore[union-attr]
        leaf = get(f"/{db}/{urllib.parse.quote(doc_id, safe='')}?{urllib.parse.urlencode({'rev': rev})}")
        others.append(Revision(rev=str(rev), deleted=_is_deleted(leaf)))   # type: ignore[arg-type]
    return Conflict(doc_id=doc_id, path=str(doc.get("path") or doc_id), winner=Revision(str(doc["_rev"]), _is_deleted(doc)),
                    others=tuple(others))


# --------------------------------------------------------------------------- #
# The CLI: settle one conflict, then a whole pass
# --------------------------------------------------------------------------- #


def _ok(proc: subprocess.CompletedProcess[bytes]) -> bool:
    return proc.returncode == 0


def _tail(proc: subprocess.CompletedProcess[bytes]) -> str:
    """The last lines the CLI wrote to stderr, for the message that says why a step failed."""
    lines = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-3:] if proc.stderr else []
    return " | ".join(line.strip() for line in lines)


def resolve_conflict(conflict: Conflict, run: CliRunner, argv_for: ArgvFor, scratch: Path) -> str | None:
    """Settle one conflict with the daemon stopped. None when settled, else why it was left as it is."""
    chosen = plan(conflict)
    for rev, copy_path in chosen.copies:
        source = scratch / "revision"
        got = run(argv_for("cat-rev", conflict.path, rev))
        if not _ok(got):
            return f"could not read revision {rev}"
        source.write_bytes(got.stdout)
        if not _ok(run(argv_for("push", str(source), copy_path))):
            return f"could not store {copy_path}"
    settled = run(argv_for("resolve", conflict.path, chosen.keep))
    if not _ok(settled):
        return f"resolve did not settle revision {chosen.keep}: {_tail(settled)}"
    return None


@dataclasses.dataclass
class PassResult:
    resolved: list[str] = dataclasses.field(default_factory=list)
    left: dict[str, str] = dataclasses.field(default_factory=dict)


def resolve_pass(conflicts: Sequence[Conflict], run: CliRunner, argv_for: ArgvFor) -> PassResult:
    """Settle `conflicts` with the daemon stopped: bring the CLI's database level with the remote, settle
    each conflict, send the result. A conflict that cannot be settled is left for the next pass."""
    result = PassResult()
    if not _ok(run(argv_for("sync"))):
        result.left = {c.path: "the first sync failed" for c in conflicts}
        return result
    with tempfile.TemporaryDirectory(prefix="notes-resolve-") as tmp:
        for conflict in conflicts:
            why = resolve_conflict(conflict, run, argv_for, Path(tmp))
            if why is None:
                result.resolved.append(conflict.path)
            else:
                result.left[conflict.path] = why
    if not _ok(run(argv_for("sync"))):
        result.left.update({p: "the closing sync failed (it is retried when the daemon starts)" for p in result.resolved})
    return result


class Resolver:
    """What the supervisor calls: `due()` between daemon runs of CHECK_INTERVAL_SECONDS, `settle()` with the
    daemon stopped. A failed check or pass is reported and tried again; the one thing that raises is RootLost,
    from a runner built with a root check: the folder is not the vault, and the pass must end."""

    def __init__(self, get: Get, database: str, run: CliRunner, argv_for: ArgvFor, *, log: Callable[[str], None],
                 guard: Guard | None = None):
        def guarded_get(path: str) -> object:   # every page of the conflict scan is made through the guard
            if guard:
                guard()
            return get(path)

        self._get, self._database, self._run, self._argv_for, self._log = guarded_get, database, run, argv_for, log
        self._seen: dict[tuple[str, frozenset[str]], int] = {}
        self._failed: dict[tuple[str, frozenset[str]], list[int]] = {}   # signature -> [failures, checks still to skip]

    def due(self) -> list[Conflict]:
        try:
            conflicts = find_conflicts(self._get, self._database)
        except (OSError, ValueError, KeyError, urllib.error.URLError) as e:
            self._log(f"ordo notes-sync: could not look for conflicts: {e}")
            return []
        counts = {c.signature: self._seen.get(c.signature, 0) + 1 for c in conflicts}
        self._seen = counts
        self._failed = {signature: failure for signature, failure in self._failed.items() if signature in counts}
        due = []
        for conflict in conflicts:
            if counts[conflict.signature] < CHECKS_BEFORE_RESOLVING:
                continue
            failure = self._failed.get(conflict.signature)
            if failure and failure[1] > 0:
                failure[1] -= 1
                continue
            due.append(conflict)
        return due

    def _note_failure(self, conflict: Conflict) -> None:
        failure = self._failed.setdefault(conflict.signature, [0, 0])
        failure[0] += 1
        failure[1] = min(2 ** (failure[0] - 1), MAX_BACKOFF_CHECKS)

    def settle(self, conflicts: Sequence[Conflict]) -> None:
        self._log(f"ordo notes-sync: settling {len(conflicts)} conflict(s)")
        try:
            result = resolve_pass(conflicts, self._run, self._argv_for)
        except RootLost as lost:
            self._log(f"ordo notes-sync: the conflict pass stopped, the folder is no longer the vault: {lost}")
            raise
        except (OSError, subprocess.SubprocessError) as e:
            self._log(f"ordo notes-sync: the conflict pass failed: {e}")
            for conflict in conflicts:
                self._note_failure(conflict)
            return
        for path in result.resolved:
            self._log(f"ordo notes-sync: settled the conflict on {path} (no edit dropped)")
        for conflict in conflicts:
            if conflict.path in result.left:
                self._note_failure(conflict)
                self._log(f"ordo notes-sync: left the conflict on {conflict.path} for a later pass "
                          f"(attempt {self._failed[conflict.signature][0]}): {result.left[conflict.path]}")


def cli_runner(timeout: float = CLI_TIMEOUT_SECONDS, guard: Guard | None = None) -> CliRunner:
    """Run one CLI command and return its result. Started through the one spawn path (notes_children), so it
    is tied to this process, killed by the folder guard, and killed here on any exception (a timeout, a stop
    signal): no command outlives the call. With a `guard`, it is asked before the command and after it: a
    command the guard killed is RootLost, not a failed command."""
    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        if guard:
            guard()
        proc = children.spawn(list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    out, err = proc.communicate(timeout=POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() > deadline:
                        raise
        except BaseException:
            proc.kill()
            proc.communicate()
            raise
        finally:
            children.forget(proc)
        if guard:
            guard()
        return subprocess.CompletedProcess(list(argv), proc.returncode, out, err)
    return run


# --------------------------------------------------------------------------- #
# By hand: `python -m ordo.host.notes_resolve` (the daemon of that database must be stopped)
# --------------------------------------------------------------------------- #


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--node", default="node")
    parser.add_argument("--cli", required=True, help="the CLI's dist/index.cjs")
    parser.add_argument("--db", required=True, help="the CLI's database folder")
    parser.add_argument("--settings", required=True)
    parser.add_argument("--vault", required=True)
    parser.add_argument("--couchdb-url", required=True)
    parser.add_argument("--couchdb-user", required=True)
    parser.add_argument("--database", required=True)
    args = parser.parse_args(argv)
    password = os.environ.get("COUCHDB_PASSWORD", "")

    def argv_for(*command: str) -> list[str]:
        return [args.node, args.cli, args.db, "--settings", args.settings, "--vault", args.vault, *command]

    conflicts = find_conflicts(couchdb_get(args.couchdb_url, args.couchdb_user, password), args.database)
    print(f"ordo notes-sync: {len(conflicts)} conflict(s) to settle", flush=True)
    if conflicts:
        result = resolve_pass(conflicts, cli_runner(), argv_for)
        for path in result.resolved:
            print(f"settled {path}", flush=True)
        for path, why in result.left.items():
            print(f"left {path}: {why}", flush=True)
        return 1 if result.left else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
