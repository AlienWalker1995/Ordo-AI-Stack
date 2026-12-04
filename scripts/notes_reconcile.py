#!/usr/bin/env python3
"""Make the LiveSync CouchDB database match the host's notes/ mirror under one folder.

The host sync (`ordo notes-sync`, services/obsidian-livesync) carries live edits between notes/ and
CouchDB, but two kinds of change can leave the two apart:

  * Files changed while the sync was down or refused to start (its marker check failed). The
    LiveSync CLI restores a file the database has and the folder lacks, and sends a change on its next
    start only for files it has seen before.
  * A restore, a copy or a tool that wrote into notes/ without the sync running.

This tool compares the two sides under --prefix and reports the drift:

  stale     a live document whose file is not on disk (devices still show it)
  missing   a file on disk with no live document, or with a document of another size
            (devices do not have it, or have an older version)

With --apply it removes the drift through the same paths the sync itself uses:

  * stale documents are soft-deleted (`deleted: true`, `mtime` = now). Their content chunks stay,
    so `notes_undelete.py` can reverse it. A pre-image of every changed document is saved first.
  * missing files are touched (mtime set to now) in batches. The sync's watcher sees each touch
    as an edit and uploads the file. The tool waits for every batch to appear in the database
    before it touches the next one, so the sync is never flooded and the result is verified.

The disk is the source of truth, so the tool refuses to run when the disk cannot be trusted: the
notes dir must exist and hold files, and the folder named by --prefix must exist unless
--prefix-removed says the whole folder was deleted on purpose.

CouchDB publishes no host port, so requests run through `docker exec` inside the CouchDB
container, with the credentials that container already holds. No secret reaches this process.
Document content is never read or printed: only paths, sizes and counts.

--all does the same for every top-level folder in one call: the folders on disk plus the ones only
the database still knows, and the files directly in the vault root as the folder "(vault root)". A
folder name that cannot name a folder inside the vault is skipped and counted. A folder that is not on
disk is reported as drift, but --apply leaves it alone unless --prefix-removed says the folders
missing from disk were deleted on purpose. --all --json prints counts per folder and no path, for
the scheduled check (ordo/host/notes_drift.py); it never combines with --apply.

Usage:
  python scripts/notes_reconcile.py --notes-dir data/memory-vault/notes --prefix "Projects/x/" \\
      --backup-dir data/_backups/notes-reconcile
  python scripts/notes_reconcile.py --notes-dir data/memory-vault/notes --all
  ... add --apply (with --backup-dir) to write. Without it the tool only reports. Exit code 1 means
  drift remains.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

ALL_DOCS_PAGE_SIZE = 2000
BULK_BATCH_SIZE = 500
# The highest code point CouchDB collates: the end of every key range that starts with a prefix.
HIGH_KEY = "￰"
# No size limit by default: the sync uploads a file of any size (a device skips a file over its own
# `syncMaxSizeInMB`; the host's is 0, no limit). 0 means no limit.
DEFAULT_MAX_BYTES = 0
# LiveSync stores file content as chunk documents whose ids start with a short family tag ("h:...").
# They hold no path and outnumber the file documents by far, so the folder scan jumps over a family.
CHUNK_FAMILY = re.compile(r"^[a-z]{1,2}:")
# One request per top-level folder, per chunk family and per root-level document. A scan that needs
# more is not converging, so it fails instead of running on.
MAX_FOLDER_SCAN_REQUESTS = 5000
# The prefix of the files that sit directly in the vault root, and how --all names them.
ROOT_PREFIX = ""
ROOT_LABEL = "(vault root)"
# The host sync's adoption marker (MARKER in ordo/host/notes_sync.py): at the top of the vault on disk
# and never in the database (hidden files are not synced). Excluded here, or it is a permanent
# "missing" entry: --all --json reports it forever, and --apply waits out the batch timeout for a
# document that never appears, so the repair can never report clean.
NOTES_ROOT_MARKER = ".ordo-notes-root"


@dataclass
class Drift:
    """The difference between the database and the mirror under one prefix."""

    stale: list[dict] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    in_sync: int = 0
    excluded: list[str] = field(default_factory=list)
    oversized: list[str] = field(default_factory=list)
    unsafe_path: list[str] = field(default_factory=list)


def normalise_prefix(prefix: str) -> str:
    """A vault-relative folder as "a/b/": forward slashes, no leading slash, one trailing slash."""
    parts = PurePosixPath(prefix.replace("\\", "/")).parts
    if not parts or parts[0] == "/" or ".." in parts:
        raise ValueError(f"--prefix must name a folder inside the vault, got {prefix!r}")
    return "/".join(parts) + "/"


def is_safe_path(doc_path: str) -> bool:
    """True when a document path names a file inside the notes dir."""
    parts = PurePosixPath(doc_path).parts
    return bool(parts) and not PurePosixPath(doc_path).is_absolute() and ".." not in parts and "\\" not in doc_path


def is_excluded(path: str, exclude_globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in exclude_globs)


def mirror_files(notes_dir: Path, prefix: str) -> dict[str, int]:
    """Every file under notes_dir/prefix as vault-relative path -> size in bytes. At the vault root the
    sync's adoption marker is never synced, so it is not listed."""
    sizes: dict[str, int] = {}
    if prefix == ROOT_PREFIX:
        for entry in notes_dir.iterdir():
            if entry.is_file() and entry.name != NOTES_ROOT_MARKER:
                sizes[entry.name] = entry.stat().st_size
        return sizes
    root = notes_dir.joinpath(*prefix.rstrip("/").split("/"))
    if not root.is_dir():
        return sizes
    for folder, _dirs, names in os.walk(root):
        relative_folder = Path(folder).relative_to(notes_dir).as_posix()
        for name in names:
            sizes[f"{relative_folder}/{name}"] = (Path(folder) / name).stat().st_size
    return sizes


def find_drift(docs: list[dict], files: dict[str, int], prefix: str, exclude_globs: list[str],
               max_bytes: int) -> Drift:
    """Compare the documents under a prefix with the files under it. Pure: touches nothing."""
    drift = Drift()
    live_by_path: dict[str, dict] = {}
    for doc in docs:
        doc_path = doc.get("path", "")
        if not doc_path.startswith(prefix) or doc.get("deleted"):
            continue
        if not is_safe_path(doc_path):
            drift.unsafe_path.append(doc_path)
            continue
        live_by_path[doc_path] = doc

    for doc_path, doc in sorted(live_by_path.items()):
        if doc_path in files:
            continue
        if is_excluded(doc_path, exclude_globs):
            drift.excluded.append(doc_path)
            continue
        drift.stale.append(doc)

    for file_path, size in sorted(files.items()):
        if is_excluded(file_path, exclude_globs):
            drift.excluded.append(file_path)
            continue
        doc = live_by_path.get(file_path)
        if doc is not None and doc.get("size") == size:
            drift.in_sync += 1
            continue
        if max_bytes and size > max_bytes:
            drift.oversized.append(file_path)
            continue
        drift.missing.append(file_path)
    return drift


def soft_deleted(doc: dict, now_ms: int) -> dict:
    """The document as LiveSync writes a deletion: flagged, stamped, content chunks kept."""
    deleted = dict(doc)
    deleted["deleted"] = True
    deleted["mtime"] = now_ms
    return deleted


class CouchViaDocker:
    """The CouchDB calls this tool makes, run with curl inside the CouchDB container."""

    def __init__(self, container: str, database: str):
        self.container = container
        self.database = database

    def _post(self, endpoint: str, body: dict) -> dict | list:
        curl = (
            'curl -fsS -u "$COUCHDB_USER:$COUCHDB_PASSWORD" -H "Content-Type: application/json" '
            f"-X POST http://127.0.0.1:5984/{self.database}/{endpoint} -d @-"
        )
        result = subprocess.run(
            ["docker", "exec", "-i", self.container, "sh", "-c", curl],
            input=json.dumps(body).encode(),
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"CouchDB {endpoint} failed: {result.stderr.decode(errors='replace').strip()}")
        return json.loads(result.stdout)

    def file_documents_under(self, prefix: str) -> list[dict]:
        """Every file document (live or soft-deleted) whose path starts with prefix.

        A file document's id is its path in lower case, so the id range of the lower-cased prefix
        holds them all and the primary index answers without scanning the content chunks. The
        `path` field is then matched exactly, because the id has lost the case. The root prefix ("")
        is the files directly in the vault root, found by the folder scan (a range over every id
        would read the content chunks).
        """
        if prefix == ROOT_PREFIX:
            return self.scan_top_level()[1]
        low = prefix.lower()
        docs: list[dict] = []
        start_key = low
        skip = 0
        while True:
            page = self._post("_all_docs?include_docs=true", {
                "startkey": start_key, "endkey": low + HIGH_KEY, "limit": ALL_DOCS_PAGE_SIZE, "skip": skip,
            })
            rows = page["rows"]
            docs.extend(row["doc"] for row in rows if row.get("doc") and row["doc"].get("path", "").startswith(prefix))
            if len(rows) < ALL_DOCS_PAGE_SIZE:
                return docs
            start_key = rows[-1]["id"]
            skip = 1

    def scan_top_level(self) -> tuple[list[str], list[dict]]:
        """(the first path segment of every file document, the file documents in the vault root),
        without reading the content chunks.

        Documents are listed in id order, and a file document's id is its lower-cased path. So the
        scan reads one document, notes its folder, and jumps past every id under that folder
        ("name/" ends before "name0"); a chunk family is jumped the same way. The name is taken from
        the document's own `path`, because the id has lost the case.
        """
        folders: list[str] = []
        root_documents: list[dict] = []
        start_key = ""
        for _ in range(MAX_FOLDER_SCAN_REQUESTS):
            rows = self._post("_all_docs?include_docs=true", {"startkey": start_key, "limit": 1})["rows"]
            if not rows:
                return folders, root_documents
            doc_id = rows[0]["id"]
            family = CHUNK_FAMILY.match(doc_id)
            if family:
                start_key = doc_id[:family.end() - 1] + chr(ord(":") + 1)
            elif "/" in doc_id:
                lowered = doc_id.split("/", 1)[0]
                named = (rows[0].get("doc") or {}).get("path", "").split("/", 1)[0]
                folders.append(named if named.lower() == lowered else lowered)
                start_key = lowered + chr(ord("/") + 1)
            else:
                doc = rows[0].get("doc") or {}
                if doc.get("path") and "/" not in doc["path"]:
                    root_documents.append(doc)
                start_key = doc_id + "\u0000"
        raise RuntimeError(f"folder scan did not finish in {MAX_FOLDER_SCAN_REQUESTS} requests")

    def bulk_update(self, docs: list[dict]) -> list[dict]:
        """Write the documents; one result row per document (a stale _rev is a per-row conflict)."""
        rows: list[dict] = []
        for start in range(0, len(docs), BULK_BATCH_SIZE):
            rows.extend(self._post("_bulk_docs", {"docs": docs[start:start + BULK_BATCH_SIZE]}))
        return rows


def write_pre_image(backup_dir: Path, docs: list[dict]) -> Path:
    """Save the documents exactly as found, so the run can be reversed."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir / f"reconcile-pre-image-{stamp}.json"
    target.write_text(json.dumps(docs), encoding="utf-8")
    return target


def folder_label(prefix: str) -> str:
    return prefix.rstrip("/") if prefix != ROOT_PREFIX else ROOT_LABEL


def folder_dir(notes_dir: Path, prefix: str) -> Path:
    return notes_dir if prefix == ROOT_PREFIX else notes_dir.joinpath(*prefix.rstrip("/").split("/"))


def report(drift: Drift, prefix: str) -> None:
    print(f"prefix:    {prefix if prefix != ROOT_PREFIX else ROOT_LABEL}")
    print(f"in sync:   {drift.in_sync}")
    for label, paths in (
        ("stale (document, no file)", [doc["path"] for doc in drift.stale]),
        ("missing (file, no document)", drift.missing),
        ("skip, excluded", drift.excluded),
        ("skip, oversized", drift.oversized),
        ("skip, unsafe path", drift.unsafe_path),
    ):
        print(f"{label + ':':<29}{len(paths)}")
        for path in paths[:10]:
            print(f"    {path}")
        if len(paths) > 10:
            print(f"    ... and {len(paths) - 10} more")


def delete_stale(couch: CouchViaDocker, stale: list[dict], backup_dir: Path, now_ms: int) -> int:
    """Soft-delete the stale documents. Returns how many could not be written."""
    if not stale:
        return 0
    print(f"pre-image: {write_pre_image(backup_dir, stale)}")
    rows = couch.bulk_update([soft_deleted(doc, now_ms) for doc in stale])
    failed = [row for row in rows if not row.get("ok")]
    print(f"soft-deleted: {len(rows) - len(failed)}")
    for row in failed[:10]:
        print(f"    not written ({row.get('error')}): {row.get('id')}")
    if failed:
        print(f"not written: {len(failed)} (a conflict means the document changed meanwhile: run again)")
    return len(failed)


def upload_missing(couch: CouchViaDocker, notes_dir: Path, prefix: str, missing: list[str], batch_size: int,
                   batch_timeout_s: float, poll_s: float, sleep=time.sleep, clock=time.monotonic) -> list[str]:
    """Touch the missing files batch by batch and wait for the sync to upload each batch.

    Returns the paths that did not appear in the database in time.
    """
    not_uploaded: list[str] = []
    for start in range(0, len(missing), batch_size):
        batch = missing[start:start + batch_size]
        wanted: dict[str, int] = {}
        for path in batch:
            target = notes_dir.joinpath(*path.split("/"))
            if not target.is_file():
                continue  # removed since the comparison: nothing to upload
            os.utime(target, None)
            wanted[path] = target.stat().st_size
        deadline = clock() + batch_timeout_s
        while wanted and clock() < deadline:
            sleep(poll_s)
            uploaded = {doc["path"]: doc for doc in couch.file_documents_under(prefix) if not doc.get("deleted")}
            wanted = {path: size for path, size in wanted.items()
                      if uploaded.get(path, {}).get("size") != size}
        done = min(start + batch_size, len(missing))
        print(f"uploaded: {done - len(not_uploaded) - len(wanted)} of {len(missing)}"
              + (f" ({len(wanted)} of this batch not seen in time)" if wanted else ""))
        not_uploaded.extend(sorted(wanted))
    return not_uploaded


def folder_counts(drift: Drift) -> dict:
    """What a scheduled check needs from one folder: counts only, never a path."""
    return {"stale": len(drift.stale), "missing": len(drift.missing), "oversized": len(drift.oversized),
            "in_sync": drift.in_sync}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--notes-dir", type=Path, required=True, help="the host's notes/ mirror")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--prefix", help='vault-relative folder to reconcile, e.g. "Projects/x/"')
    scope.add_argument("--all", action="store_true", help="every top-level folder, in one call")
    parser.add_argument("--backup-dir", type=Path, help="where the pre-image JSON is written (needed by --apply)")
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                        help="vault-relative glob left alone on both sides (repeatable)")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES,
                        help="report, and do not upload, files larger than this many bytes (default 0: no limit)")
    parser.add_argument("--prefix-removed", action="store_true",
                        help="the folder named by --prefix (with --all: every folder missing from disk) was "
                             "deleted on purpose: its absence is not an error")
    parser.add_argument("--no-delete", action="store_true", help="do not soft-delete stale documents")
    parser.add_argument("--no-upload", action="store_true", help="do not touch missing files")
    parser.add_argument("--upload-batch", type=int, default=200, help="files touched per batch")
    parser.add_argument("--upload-timeout", type=float, default=900.0, help="seconds to wait for one batch")
    parser.add_argument("--upload-poll", type=float, default=30.0, help="seconds between checks of a batch")
    parser.add_argument("--container", default="ordo-couchdb-1")
    parser.add_argument("--database", default="obsidian-notes")
    parser.add_argument("--apply", action="store_true", help="write the change (default: report only)")
    parser.add_argument("--json", action="store_true",
                        help="with --all: print counts per folder as JSON and nothing else (no paths, no writes)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.apply and args.backup_dir is None:
        parser.error("--apply needs --backup-dir")
    if args.json and (not args.all or args.apply):
        parser.error("--json needs --all and cannot be combined with --apply")

    if not args.notes_dir.is_dir() or not any(args.notes_dir.iterdir()):
        print(f"notes dir missing or empty, refusing to treat it as the truth: {args.notes_dir}", file=sys.stderr)
        return 2
    couch = CouchViaDocker(args.container, args.database)
    skipped_names = 0   # folder names under --all that cannot name a folder inside the vault

    if args.all:
        scanned_folders, _ = couch.scan_top_level()
        names = {entry.name for entry in args.notes_dir.iterdir() if entry.is_dir()} | set(scanned_folders)
        prefixes = [ROOT_PREFIX]
        for name in sorted(names):
            try:
                prefixes.append(normalise_prefix(name))
            except ValueError:
                skipped_names += 1
    else:
        try:
            prefixes = [normalise_prefix(args.prefix)]
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
        prefix_dir = args.notes_dir.joinpath(*prefixes[0].rstrip("/").split("/"))
        if not prefix_dir.is_dir() and not args.prefix_removed:
            print(f"{prefix_dir} does not exist. If the folder was deleted on purpose, say so with "
                  "--prefix-removed; otherwise the mirror is not whole and nothing is done.", file=sys.stderr)
            return 2

    drifts: dict[str, Drift] = {}
    for prefix in prefixes:
        files = mirror_files(args.notes_dir, prefix)
        drifts[prefix] = find_drift(couch.file_documents_under(prefix), files, prefix, args.exclude, args.max_bytes)

    if args.json:
        print(json.dumps({"folders": {
            folder_label(prefix): {**folder_counts(drift), "on_disk": folder_dir(args.notes_dir, prefix).is_dir()}
            for prefix, drift in drifts.items()}, "skipped_names": skipped_names}))
        return 1 if any(drift.stale or drift.missing for drift in drifts.values()) else 0

    # Under --all, a folder that is not on disk is only touched when the operator said it was removed.
    applicable = {prefix: drift for prefix, drift in drifts.items()
                  if not args.all or args.prefix_removed
                  or folder_dir(args.notes_dir, prefix).is_dir()}
    if skipped_names:
        print(f"skipped {skipped_names} folder name(s) that do not name a folder inside the vault")
    for prefix, drift in drifts.items():
        report(drift, prefix)
        if prefix not in applicable:
            print("not on disk: left alone (--prefix-removed says it was deleted on purpose)")

    pending_stale = [] if args.no_delete else [doc for drift in applicable.values() for doc in drift.stale]
    pending_missing = {} if args.no_upload else {prefix: drift.missing for prefix, drift in applicable.items()}
    if not args.apply:
        print("dry run: nothing written (add --apply)")
        return 1 if (pending_stale or any(pending_missing.values())) else 0

    failures = delete_stale(couch, pending_stale, args.backup_dir, int(time.time() * 1000))
    not_uploaded: list[str] = []
    for prefix, missing in pending_missing.items():
        not_uploaded += upload_missing(couch, args.notes_dir, prefix, missing, args.upload_batch,
                                       args.upload_timeout, args.upload_poll)
    for path in not_uploaded[:10]:
        print(f"    not uploaded: {path}")
    if not_uploaded:
        print(f"not uploaded: {len(not_uploaded)} (is the sync running? run again to retry)")
    return 1 if (failures or not_uploaded) else 0


if __name__ == "__main__":
    sys.exit(main())
