#!/usr/bin/env python3
"""Reinstate notes that were wrongly soft-deleted in the LiveSync CouchDB database.

Self-hosted LiveSync deletes a note by setting `deleted: true` on its document. The document and
its content chunks (`children`) stay in the database, so a wrong deletion is fully reversible:
set `deleted` back to false and every device re-materializes the file.

`doc_del_count` never shows these (it counts CouchDB tombstones only). This tool finds them with a
`_find` on `deleted: true`, limited to a time window: LiveSync stamps the deletion time into the
document's `mtime`.

A document is reinstated only when the host's notes/ mirror still holds a file at its path with
the same size. That file is the proof that the deletion was false, and its modification time is
written back as the document's `mtime` (the deletion overwrote the real one). Anything else is
reported and left alone.

CouchDB publishes no host port, so requests run through `docker exec` inside the CouchDB
container, with the credentials that container already holds. No secret reaches this process.

Usage:
  python scripts/notes_undelete.py --notes-dir data/memory-vault/notes \\
      --since 2026-01-31T22:40:00Z --until 2026-01-31T23:30:00Z --backup-dir data/_backups/x
  ... add --apply to write. Without it the tool only reports.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

FIND_PAGE_SIZE = 2000
BULK_BATCH_SIZE = 500


@dataclass
class Plan:
    """What an undelete run would do, split by the reason for each decision."""

    reinstate: list[dict] = field(default_factory=list)
    missing_on_disk: list[str] = field(default_factory=list)
    size_differs: list[str] = field(default_factory=list)
    unsafe_path: list[str] = field(default_factory=list)


def parse_utc(text: str) -> int:
    """An ISO-8601 instant ("2026-01-31T22:40:00Z") as epoch milliseconds."""
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError(f"{text!r} has no timezone: write it as UTC, ending in Z")
    return int(moment.astimezone(UTC).timestamp() * 1000)


def local_file_for(notes_dir: Path, doc_path: str) -> Path | None:
    """The mirror file a document path names, or None when the path would leave notes_dir."""
    parts = PurePosixPath(doc_path).parts
    if not parts or PurePosixPath(doc_path).is_absolute() or ".." in parts or "\\" in doc_path:
        return None
    return notes_dir.joinpath(*parts)


def plan_undelete(deleted_docs: list[dict], notes_dir: Path) -> Plan:
    """Decide, per soft-deleted document, whether the mirror proves the deletion was false."""
    plan = Plan()
    for doc in deleted_docs:
        doc_path = doc.get("path", "")
        local_file = local_file_for(notes_dir, doc_path)
        if local_file is None:
            plan.unsafe_path.append(doc_path)
            continue
        if not local_file.is_file():
            plan.missing_on_disk.append(doc_path)
            continue
        stat = local_file.stat()
        if stat.st_size != doc.get("size"):
            plan.size_differs.append(doc_path)
            continue
        reinstated = dict(doc)
        reinstated["deleted"] = False
        reinstated["mtime"] = stat.st_mtime_ns // 1_000_000
        plan.reinstate.append(reinstated)
    return plan


class CouchViaDocker:
    """The three CouchDB calls this tool makes, run with curl inside the CouchDB container."""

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

    def soft_deleted_between(self, since_ms: int, until_ms: int) -> list[dict]:
        """Every whole document with deleted: true and since_ms <= mtime <= until_ms."""
        selector = {"deleted": True, "mtime": {"$gte": since_ms, "$lte": until_ms}}
        docs: list[dict] = []
        bookmark = None
        while True:
            body: dict = {"selector": selector, "limit": FIND_PAGE_SIZE}
            if bookmark:
                body["bookmark"] = bookmark
            page = self._post("_find", body)
            docs.extend(page["docs"])
            if len(page["docs"]) < FIND_PAGE_SIZE:
                return docs
            bookmark = page["bookmark"]

    def bulk_update(self, docs: list[dict]) -> list[dict]:
        """Write the documents; one result row per document (a stale _rev is a per-row conflict)."""
        rows: list[dict] = []
        for start in range(0, len(docs), BULK_BATCH_SIZE):
            rows.extend(self._post("_bulk_docs", {"docs": docs[start:start + BULK_BATCH_SIZE]}))
        return rows


def write_pre_image(backup_dir: Path, deleted_docs: list[dict]) -> Path:
    """Save the documents exactly as found, so the run can be reversed by hand."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir / f"soft-deleted-docs-{stamp}.json"
    target.write_text(json.dumps(deleted_docs), encoding="utf-8")
    return target


def report(plan: Plan) -> None:
    print(f"reinstate:        {len(plan.reinstate)}")
    for label, paths in (
        ("missing on disk", plan.missing_on_disk),
        ("size differs", plan.size_differs),
        ("unsafe path", plan.unsafe_path),
    ):
        print(f"skip, {label + ':':<17}{len(paths)}")
        for doc_path in paths[:20]:
            print(f"    {doc_path}")
        if len(paths) > 20:
            print(f"    ... and {len(paths) - 20} more")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--notes-dir", type=Path, required=True, help="the host's notes/ mirror")
    parser.add_argument("--since", required=True, help="start of the deletion window, UTC ISO-8601")
    parser.add_argument("--until", required=True, help="end of the deletion window, UTC ISO-8601")
    parser.add_argument("--backup-dir", type=Path, required=True, help="where the pre-image JSON is written")
    parser.add_argument("--container", default="ordo-couchdb-1")
    parser.add_argument("--database", default="obsidian-notes")
    parser.add_argument("--apply", action="store_true", help="write the change (default: report only)")
    args = parser.parse_args(argv)

    if not args.notes_dir.is_dir():
        print(f"notes dir not found: {args.notes_dir}", file=sys.stderr)
        return 2
    since_ms, until_ms = parse_utc(args.since), parse_utc(args.until)
    if since_ms > until_ms:
        print("--since is after --until", file=sys.stderr)
        return 2

    couch = CouchViaDocker(args.container, args.database)
    deleted_docs = couch.soft_deleted_between(since_ms, until_ms)
    print(f"soft-deleted in window: {len(deleted_docs)}")
    plan = plan_undelete(deleted_docs, args.notes_dir)
    report(plan)

    if not args.apply:
        print("dry run: nothing written (add --apply)")
        return 0
    if not plan.reinstate:
        return 0

    print(f"pre-image: {write_pre_image(args.backup_dir, deleted_docs)}")
    rows = couch.bulk_update(plan.reinstate)
    failed = [row for row in rows if not row.get("ok")]
    print(f"reinstated: {len(rows) - len(failed)}")
    for row in failed[:20]:
        print(f"    not written ({row.get('error')}): {row.get('id')}")
    if failed:
        print(f"not written: {len(failed)} (a conflict means the document changed meanwhile: run again)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
