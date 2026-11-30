"""notes_undelete: which soft-deleted LiveSync documents the tool reinstates, and how.

The decision is a pure function over the documents and the host's notes/ mirror. The CouchDB
transport (curl inside the container) is replaced with a fake that records what was written.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "notes_undelete.py"
_spec = importlib.util.spec_from_file_location("notes_undelete_under_test", _PATH)
nu = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = nu  # dataclasses resolves a class's module through sys.modules
_spec.loader.exec_module(nu)

DELETED_AT_MS = 1_795_992_476_003
REAL_MTIME_MS = 1_794_230_664_000


def _deleted_doc(path: str, size: int) -> dict:
    return {"_id": path.lower(), "_rev": "39-abc", "children": ["h:+one", "h:+two"], "path": path,
            "ctime": 1_793_975_581_881, "mtime": DELETED_AT_MS, "size": size, "type": "plain", "eden": {},
            "deleted": True}


def _mirror_file(notes_dir: Path, path: str, content: bytes) -> Path:
    target = notes_dir.joinpath(*path.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    os.utime(target, ns=(REAL_MTIME_MS * 1_000_000, REAL_MTIME_MS * 1_000_000))
    return target


def test_a_document_whose_file_is_still_on_disk_is_reinstated_with_the_file_mtime(tmp_path):
    _mirror_file(tmp_path, "Notes/2026-11-06.md", b"hello")
    doc = _deleted_doc("Notes/2026-11-06.md", size=5)

    plan = nu.plan_undelete([doc], tmp_path)

    assert len(plan.reinstate) == 1
    reinstated = plan.reinstate[0]
    assert reinstated["deleted"] is False
    assert reinstated["mtime"] == REAL_MTIME_MS, "the deletion time must be replaced by the file's real mtime"
    # everything that makes the write valid and the content reachable is untouched
    for key in ("_id", "_rev", "children", "path", "ctime", "size", "type", "eden"):
        assert reinstated[key] == doc[key]
    assert doc["deleted"] is True, "the input document (the pre-image) must not be mutated"


def test_a_document_with_no_file_on_disk_is_left_deleted(tmp_path):
    plan = nu.plan_undelete([_deleted_doc("Notes/really-deleted.md", size=5)], tmp_path)
    assert plan.reinstate == []
    assert plan.missing_on_disk == ["Notes/really-deleted.md"]


def test_a_document_whose_file_has_another_size_is_left_deleted(tmp_path):
    _mirror_file(tmp_path, "Notes/edited-since.md", b"a longer body than the document")
    plan = nu.plan_undelete([_deleted_doc("Notes/edited-since.md", size=5)], tmp_path)
    assert plan.reinstate == []
    assert plan.size_differs == ["Notes/edited-since.md"]


def test_a_directory_at_the_path_is_not_a_file(tmp_path):
    (tmp_path / "Notes" / "folder.md").mkdir(parents=True)
    plan = nu.plan_undelete([_deleted_doc("Notes/folder.md", size=0)], tmp_path)
    assert plan.missing_on_disk == ["Notes/folder.md"]


@pytest.mark.parametrize("path", ["../outside.md", "Notes/../../outside.md", "/etc/passwd", "Notes\\x.md", ""])
def test_a_path_that_would_leave_the_notes_dir_is_never_read(tmp_path, path):
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir()
    (tmp_path / "outside.md").write_bytes(b"hello")
    plan = nu.plan_undelete([_deleted_doc(path, size=5)], notes_dir)
    assert plan.reinstate == []
    assert plan.unsafe_path == [path]


def test_parse_utc_reads_a_z_suffixed_instant_as_milliseconds():
    assert nu.parse_utc("2026-11-29T22:47:56Z") == 1_795_992_476_000
    assert nu.parse_utc("2026-11-29T17:47:56-05:00") == 1_795_992_476_000


def test_parse_utc_refuses_an_instant_without_a_timezone():
    with pytest.raises(ValueError, match="no timezone"):
        nu.parse_utc("2026-11-29T22:47:56")


class FakeCouch:
    """Stands in for CouchViaDocker: serves the given documents, records the bulk write."""

    def __init__(self, docs: list[dict], conflict_ids: tuple[str, ...] = ()):
        self.docs = docs
        self.conflict_ids = conflict_ids
        self.window: tuple[int, int] | None = None
        self.written: list[dict] = []

    def soft_deleted_between(self, since_ms: int, until_ms: int) -> list[dict]:
        self.window = (since_ms, until_ms)
        return self.docs

    def bulk_update(self, docs: list[dict]) -> list[dict]:
        self.written.extend(docs)
        return [{"id": d["_id"], "error": "conflict"} if d["_id"] in self.conflict_ids
                else {"ok": True, "id": d["_id"], "rev": "40-def"} for d in docs]


def _run(monkeypatch, tmp_path, couch: FakeCouch, *extra: str) -> int:
    monkeypatch.setattr(nu, "CouchViaDocker", lambda container, database: couch)
    return nu.main(["--notes-dir", str(tmp_path / "notes"), "--since", "2026-11-29T22:40:00Z",
                    "--until", "2026-11-29T23:30:00Z", "--backup-dir", str(tmp_path / "backup"), *extra])


def test_a_dry_run_writes_nothing(monkeypatch, tmp_path):
    _mirror_file(tmp_path / "notes", "Notes/a.md", b"hello")
    couch = FakeCouch([_deleted_doc("Notes/a.md", size=5)])

    assert _run(monkeypatch, tmp_path, couch) == 0

    assert couch.written == []
    assert not (tmp_path / "backup").exists()
    assert couch.window == (nu.parse_utc("2026-11-29T22:40:00Z"), nu.parse_utc("2026-11-29T23:30:00Z"))


def test_apply_saves_the_pre_image_then_writes_only_the_proven_documents(monkeypatch, tmp_path):
    _mirror_file(tmp_path / "notes", "Notes/a.md", b"hello")
    docs = [_deleted_doc("Notes/a.md", size=5), _deleted_doc("Notes/gone.md", size=5)]
    couch = FakeCouch(docs)

    assert _run(monkeypatch, tmp_path, couch, "--apply") == 0

    assert [d["path"] for d in couch.written] == ["Notes/a.md"]
    assert couch.written[0]["deleted"] is False
    pre_images = list((tmp_path / "backup").glob("soft-deleted-docs-*.json"))
    assert len(pre_images) == 1
    assert json.loads(pre_images[0].read_text(encoding="utf-8")) == docs, "the pre-image is the docs as found"


def test_a_conflict_on_write_is_reported_as_a_failure(monkeypatch, tmp_path, capsys):
    _mirror_file(tmp_path / "notes", "Notes/a.md", b"hello")
    couch = FakeCouch([_deleted_doc("Notes/a.md", size=5)], conflict_ids=("notes/a.md",))

    assert _run(monkeypatch, tmp_path, couch, "--apply") == 1
    assert "not written (conflict): notes/a.md" in capsys.readouterr().out


def test_a_missing_notes_dir_is_refused_before_any_database_call(monkeypatch, tmp_path):
    couch = FakeCouch([])
    assert _run(monkeypatch, tmp_path, couch) == 2
    assert couch.window is None
