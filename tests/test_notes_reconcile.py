"""notes_reconcile: what counts as drift between the LiveSync database and the notes/ mirror, and
how the tool removes it.

The comparison is a pure function over the documents and the mirror. The CouchDB transport (curl
inside the container) is replaced with a fake that serves documents and records what was written;
the fake also plays the host sync, turning a touched file into a live document.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "notes_reconcile.py"
_spec = importlib.util.spec_from_file_location("notes_reconcile_under_test", _PATH)
nr = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = nr  # dataclasses resolves a class's module through sys.modules
_spec.loader.exec_module(nr)

PREFIX = "Projects/game/"
NOW_MS = 1_796_000_000_000


def _doc(path: str, size: int, deleted: bool = False) -> dict:
    return {"_id": path.lower(), "_rev": "3-abc", "children": ["h:+one"], "path": path,
            "ctime": 1_793_975_581_881, "mtime": 1_794_230_664_000, "size": size, "type": "plain", "eden": {},
            "deleted": deleted}


def _mirror_file(notes_dir: Path, path: str, content: bytes) -> Path:
    target = notes_dir.joinpath(*path.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return target


def _drift(docs, files, exclude=(), max_bytes=nr.DEFAULT_MAX_BYTES):
    return nr.find_drift(docs, files, PREFIX, list(exclude), max_bytes)


# ---- the comparison ----

def test_a_live_document_with_no_file_is_stale():
    drift = _drift([_doc("Projects/game/old/a.md", 5)], {})
    assert [doc["path"] for doc in drift.stale] == ["Projects/game/old/a.md"]
    assert drift.missing == []


def test_a_file_with_no_document_is_missing():
    drift = _drift([], {"Projects/game/new/a.md": 5})
    assert drift.missing == ["Projects/game/new/a.md"]
    assert drift.stale == []


def test_a_file_whose_document_has_the_same_size_is_in_sync():
    drift = _drift([_doc("Projects/game/a.md", 5)], {"Projects/game/a.md": 5})
    assert (drift.in_sync, drift.stale, drift.missing) == (1, [], [])


def test_a_file_whose_document_has_another_size_is_missing():
    drift = _drift([_doc("Projects/game/a.md", 5)], {"Projects/game/a.md": 9})
    assert drift.missing == ["Projects/game/a.md"]
    assert drift.stale == [], "the document is not stale: its file exists"


def test_a_soft_deleted_document_is_neither_stale_nor_a_match():
    deleted = _doc("Projects/game/a.md", 5, deleted=True)
    assert _drift([deleted], {}).stale == []
    assert _drift([deleted], {"Projects/game/a.md": 5}).missing == ["Projects/game/a.md"]


def test_documents_outside_the_prefix_are_ignored():
    drift = _drift([_doc("Projects/gameplay/a.md", 5), _doc("Other/a.md", 5)], {})
    assert drift.stale == []


def test_the_id_range_is_case_blind_but_the_path_match_is_not():
    # "projects/game/a.md" is in the id range of the prefix; its path is under another folder.
    drift = _drift([_doc("projects/GAME/a.md", 5)], {})
    assert drift.stale == []


def test_an_excluded_path_is_left_alone_on_both_sides():
    drift = _drift([_doc("Projects/game/renders/old.png", 5)], {"Projects/game/renders/new.png": 7},
                   exclude=["Projects/game/renders/*"])
    assert (drift.stale, drift.missing) == ([], [])
    assert sorted(drift.excluded) == ["Projects/game/renders/new.png", "Projects/game/renders/old.png"]


def test_no_file_is_too_large_by_default():
    drift = _drift([], {"Projects/game/huge.png": 500 * 1024 * 1024})
    assert (drift.missing, drift.oversized) == (["Projects/game/huge.png"], [])


def test_a_file_larger_than_a_given_limit_is_reported_and_not_uploaded():
    drift = _drift([], {"Projects/game/huge.png": 11}, max_bytes=10)
    assert (drift.missing, drift.oversized) == ([], ["Projects/game/huge.png"])


@pytest.mark.parametrize("path", ["Projects/game/../../outside.md", "Projects/game/x\\y.md"])
def test_a_document_path_that_would_leave_the_notes_dir_is_never_deleted(path):
    drift = _drift([_doc(path, 5)], {})
    assert drift.stale == []
    assert drift.unsafe_path == [path]


def test_soft_deleted_keeps_everything_but_the_flag_and_the_time():
    doc = _doc("Projects/game/a.md", 5)
    deleted = nr.soft_deleted(doc, NOW_MS)
    assert deleted["deleted"] is True
    assert deleted["mtime"] == NOW_MS
    for key in ("_id", "_rev", "children", "path", "ctime", "size", "type", "eden"):
        assert deleted[key] == doc[key]
    assert doc["deleted"] is False, "the input document (the pre-image) must not be mutated"


@pytest.mark.parametrize(("given", "expected"), [
    ("Projects/game", "Projects/game/"), ("Projects/game/", "Projects/game/"), ("Projects\\game", "Projects/game/"),
])
def test_normalise_prefix(given, expected):
    assert nr.normalise_prefix(given) == expected


@pytest.mark.parametrize("given", ["", "/", "/abs/path", "../up", "a/../../b"])
def test_normalise_prefix_refuses_a_folder_outside_the_vault(given):
    with pytest.raises(ValueError, match="inside the vault"):
        nr.normalise_prefix(given)


def test_mirror_files_lists_sizes_by_vault_relative_path(tmp_path):
    _mirror_file(tmp_path, "Projects/game/a.md", b"hello")
    _mirror_file(tmp_path, "Projects/game/sub/b.png", b"1234567")
    _mirror_file(tmp_path, "Projects/other/c.md", b"x")
    assert nr.mirror_files(tmp_path, PREFIX) == {"Projects/game/a.md": 5, "Projects/game/sub/b.png": 7}


def test_mirror_files_of_a_missing_folder_is_empty(tmp_path):
    assert nr.mirror_files(tmp_path, PREFIX) == {}


# ---- the run ----

class FakeCouch:
    """Stands in for CouchViaDocker and for the host sync.

    Serves the given documents and records the bulk write. With `notes_dir` set it also behaves as
    the sync does: each time the documents are listed, every file under the notes dir that was
    touched since the fake was built appears as a live document (unless named in `never_uploads`).
    """

    def __init__(self, docs: list[dict], conflict_ids: tuple[str, ...] = (), notes_dir: Path | None = None,
                 never_uploads: tuple[str, ...] = ()):
        self.docs = {doc["path"]: doc for doc in docs}
        self.conflict_ids = conflict_ids
        self.notes_dir = notes_dir
        self.never_uploads = never_uploads
        self.written: list[dict] = []
        self.baseline_mtimes = self._mtimes()

    def _mtimes(self) -> dict[str, int]:
        if self.notes_dir is None:
            return {}
        return {path.relative_to(self.notes_dir).as_posix(): path.stat().st_mtime_ns
                for path in self.notes_dir.rglob("*") if path.is_file()}

    def file_documents_under(self, prefix: str) -> list[dict]:
        for path, mtime in self._mtimes().items():
            if mtime != self.baseline_mtimes.get(path) and path not in self.never_uploads:
                self.docs[path] = _doc(path, (self.notes_dir / path).stat().st_size)
        if prefix == nr.ROOT_PREFIX:
            return [doc for doc in self.docs.values() if "/" not in doc["path"]]
        return [doc for doc in self.docs.values() if doc["path"].startswith(prefix)]

    def scan_top_level(self) -> tuple[list[str], list[dict]]:
        folders = sorted({doc["path"].split("/", 1)[0] for doc in self.docs.values() if "/" in doc["path"]})
        return folders, self.file_documents_under(nr.ROOT_PREFIX)

    def bulk_update(self, docs: list[dict]) -> list[dict]:
        rows = []
        for doc in docs:
            if doc["_id"] in self.conflict_ids:
                rows.append({"id": doc["_id"], "error": "conflict"})
                continue
            self.written.append(doc)
            self.docs[doc["path"]] = doc
            rows.append({"ok": True, "id": doc["_id"], "rev": "4-def"})
        return rows


def _run(monkeypatch, tmp_path, couch: FakeCouch, *extra: str) -> int:
    monkeypatch.setattr(nr, "CouchViaDocker", lambda container, database: couch)
    return nr.main(["--notes-dir", str(tmp_path / "notes"), "--prefix", PREFIX,
                    "--backup-dir", str(tmp_path / "backup"), "--upload-poll", "0", "--upload-timeout", "5", *extra])


def _old_mtime(target: Path) -> None:
    """Give a file an mtime in the past, so a touch by the tool is visible to the fake sync."""
    import os
    os.utime(target, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))


def test_a_dry_run_writes_nothing_and_reports_drift_with_exit_code_1(monkeypatch, tmp_path, capsys):
    target = _mirror_file(tmp_path / "notes", "Projects/game/new.md", b"hello")
    before = target.stat().st_mtime_ns
    couch = FakeCouch([_doc("Projects/game/old.md", 5)])

    assert _run(monkeypatch, tmp_path, couch) == 1
    assert couch.written == []
    assert target.stat().st_mtime_ns == before, "a dry run must not touch a file"
    assert not (tmp_path / "backup").exists()
    assert "dry run" in capsys.readouterr().out


def test_no_drift_is_exit_code_0(monkeypatch, tmp_path):
    _mirror_file(tmp_path / "notes", "Projects/game/a.md", b"hello")
    assert _run(monkeypatch, tmp_path, FakeCouch([_doc("Projects/game/a.md", 5)])) == 0


def test_apply_soft_deletes_stale_documents_after_saving_the_pre_image(monkeypatch, tmp_path):
    _mirror_file(tmp_path / "notes", "Projects/game/kept.md", b"hello")
    stale = _doc("Projects/game/old.md", 5)
    couch = FakeCouch([stale, _doc("Projects/game/kept.md", 5)])

    assert _run(monkeypatch, tmp_path, couch, "--apply") == 0
    assert [doc["path"] for doc in couch.written] == ["Projects/game/old.md"]
    assert couch.written[0]["deleted"] is True
    pre_images = list((tmp_path / "backup").glob("reconcile-pre-image-*.json"))
    assert len(pre_images) == 1
    assert json.loads(pre_images[0].read_text(encoding="utf-8")) == [stale]


def test_apply_touches_missing_files_and_waits_for_the_sync(monkeypatch, tmp_path):
    notes = tmp_path / "notes"
    for name in ("a.md", "b.md", "c.md"):
        _old_mtime(_mirror_file(notes, f"Projects/game/{name}", b"hello"))
    couch = FakeCouch([], notes_dir=notes)

    assert _run(monkeypatch, tmp_path, couch, "--apply", "--upload-batch", "2") == 0
    assert sorted(couch.docs) == ["Projects/game/a.md", "Projects/game/b.md", "Projects/game/c.md"]


def test_a_file_the_sync_never_uploads_is_reported_with_exit_code_1(monkeypatch, tmp_path, capsys):
    notes = tmp_path / "notes"
    _old_mtime(_mirror_file(notes, "Projects/game/a.md", b"hello"))
    couch = FakeCouch([], notes_dir=notes, never_uploads=("Projects/game/a.md",))

    assert _run(monkeypatch, tmp_path, couch, "--apply", "--upload-timeout", "0") == 1
    assert "not uploaded: 1" in capsys.readouterr().out


def test_a_conflict_is_reported_with_exit_code_1(monkeypatch, tmp_path, capsys):
    (tmp_path / "notes" / "Projects" / "game").mkdir(parents=True)
    _mirror_file(tmp_path / "notes", "Projects/game/kept.md", b"hello")
    couch = FakeCouch([_doc("Projects/game/old.md", 5), _doc("Projects/game/kept.md", 5)],
                      conflict_ids=("projects/game/old.md",))
    assert _run(monkeypatch, tmp_path, couch, "--apply") == 1
    assert "conflict" in capsys.readouterr().out


def test_no_delete_and_no_upload_limit_what_apply_does(monkeypatch, tmp_path):
    notes = tmp_path / "notes"
    target = _mirror_file(notes, "Projects/game/new.md", b"hello")
    _old_mtime(target)
    before = target.stat().st_mtime_ns
    couch = FakeCouch([_doc("Projects/game/old.md", 5)], notes_dir=notes)

    assert _run(monkeypatch, tmp_path, couch, "--apply", "--no-delete", "--no-upload") == 0
    assert couch.written == []
    assert target.stat().st_mtime_ns == before


def test_a_missing_or_empty_notes_dir_is_refused(monkeypatch, tmp_path, capsys):
    couch = FakeCouch([_doc("Projects/game/old.md", 5)])
    assert _run(monkeypatch, tmp_path, couch, "--apply") == 2
    (tmp_path / "notes").mkdir()
    assert _run(monkeypatch, tmp_path, couch, "--apply") == 2
    assert couch.written == []
    assert "refusing" in capsys.readouterr().err


def test_a_missing_prefix_folder_is_refused_unless_declared_removed(monkeypatch, tmp_path):
    _mirror_file(tmp_path / "notes", "Other/a.md", b"x")
    couch = FakeCouch([_doc("Projects/game/old.md", 5)])

    assert _run(monkeypatch, tmp_path, couch, "--apply") == 2
    assert couch.written == [], "a vanished folder must not be read as a deletion of everything in it"

    assert _run(monkeypatch, tmp_path, couch, "--apply", "--prefix-removed") == 0
    assert [doc["path"] for doc in couch.written] == ["Projects/game/old.md"]


# ---- the whole vault in one call (--all) ----

def _run_all(monkeypatch, tmp_path, couch, *extra: str) -> int:
    monkeypatch.setattr(nr, "CouchViaDocker", lambda container, database: couch)
    return nr.main(["--notes-dir", str(tmp_path / "notes"), "--all", "--upload-poll", "0", "--upload-timeout", "5",
                    *extra])


def _two_folder_vault(tmp_path):
    notes = tmp_path / "notes"
    _mirror_file(notes, "Projects/x/kept.md", b"hello")
    _mirror_file(notes, "Projects/x/new.md", b"hello")
    _mirror_file(notes, "Ideas/kept.md", b"hello")
    return notes


def test_json_reports_counts_per_top_level_folder_and_no_path(monkeypatch, tmp_path, capsys):
    _two_folder_vault(tmp_path)
    couch = FakeCouch([_doc("Projects/x/kept.md", 5), _doc("Projects/x/old.md", 5), _doc("Ideas/kept.md", 5)])

    assert _run_all(monkeypatch, tmp_path, couch, "--json") == 1
    out = capsys.readouterr().out
    assert json.loads(out) == {"folders": {
        "(vault root)": {"stale": 0, "missing": 0, "oversized": 0, "in_sync": 0, "on_disk": True},
        "Ideas": {"stale": 0, "missing": 0, "oversized": 0, "in_sync": 1, "on_disk": True},
        "Projects": {"stale": 1, "missing": 1, "oversized": 0, "in_sync": 1, "on_disk": True},
    }, "skipped_names": 0}
    assert "old.md" not in out and "new.md" not in out, "a path below the top-level folder must never be printed"
    assert couch.written == []


def test_all_covers_a_folder_that_only_the_database_knows(monkeypatch, tmp_path, capsys):
    _two_folder_vault(tmp_path)
    couch = FakeCouch([_doc("Gone/a.md", 5), _doc("Gone/b.md", 5)])

    assert _run_all(monkeypatch, tmp_path, couch, "--json") == 1
    folders = json.loads(capsys.readouterr().out)["folders"]
    assert folders["Gone"] == {"stale": 2, "missing": 0, "oversized": 0, "in_sync": 0, "on_disk": False}


def test_all_with_nothing_out_of_step_is_exit_code_0(monkeypatch, tmp_path):
    _two_folder_vault(tmp_path)
    docs = [_doc("Projects/x/kept.md", 5), _doc("Projects/x/new.md", 5), _doc("Ideas/kept.md", 5)]
    assert _run_all(monkeypatch, tmp_path, FakeCouch(docs), "--json") == 0


def test_all_apply_writes_one_pre_image_for_every_folder(monkeypatch, tmp_path):
    notes = _two_folder_vault(tmp_path)
    for name in ("Projects/x/new.md",):
        _old_mtime(notes / name)
    couch = FakeCouch([_doc("Projects/x/kept.md", 5), _doc("Projects/x/old.md", 5), _doc("Ideas/kept.md", 5),
                       _doc("Ideas/old.md", 5)], notes_dir=notes)

    assert _run_all(monkeypatch, tmp_path, couch, "--apply", "--backup-dir", str(tmp_path / "backup")) == 0
    assert sorted(doc["path"] for doc in couch.written) == ["Ideas/old.md", "Projects/x/old.md"]
    assert len(list((tmp_path / "backup").glob("reconcile-pre-image-*.json"))) == 1, "a second would overwrite the first"
    assert "Projects/x/new.md" in couch.docs, "the missing file was uploaded"


def test_all_apply_leaves_a_folder_missing_from_disk_alone_unless_declared_removed(monkeypatch, tmp_path):
    _two_folder_vault(tmp_path)
    couch = FakeCouch([_doc("Projects/x/kept.md", 5), _doc("Projects/x/new.md", 5), _doc("Ideas/kept.md", 5),
                       _doc("Gone/a.md", 5)])
    backup = str(tmp_path / "backup")

    assert _run_all(monkeypatch, tmp_path, couch, "--apply", "--backup-dir", backup) == 0
    assert couch.written == [], "a folder missing from the mirror must not be read as deleted on purpose"

    assert _run_all(monkeypatch, tmp_path, couch, "--apply", "--backup-dir", backup, "--prefix-removed") == 0
    assert [doc["path"] for doc in couch.written] == ["Gone/a.md"]


@pytest.mark.parametrize("argv", [
    ["--all", "--json", "--apply", "--backup-dir", "b"],   # a count report never writes
    ["--json", "--prefix", "Projects/x/"],                  # --json is the --all report
    ["--all", "--apply"],                                   # a write needs its pre-image folder
    ["--all", "--prefix", "Projects/x/"],                   # one scope per run
    [],                                                     # a scope is required
])
def test_unsafe_or_incomplete_flag_combinations_are_refused(monkeypatch, tmp_path, argv):
    couch = FakeCouch([])
    monkeypatch.setattr(nr, "CouchViaDocker", lambda container, database: couch)
    with pytest.raises(SystemExit) as stopped:
        nr.main(["--notes-dir", str(tmp_path), *argv])
    assert stopped.value.code == 2


class FakeFolderScanPost:
    """CouchViaDocker._post for the folder scan: serves _all_docs as CouchDB does, ids in byte order."""

    def __init__(self, docs: list[dict]):
        self.docs = sorted(docs, key=lambda doc: doc["_id"])
        self.requests = 0

    def __call__(self, endpoint: str, body: dict) -> dict:
        self.requests += 1
        rows = [{"id": doc["_id"], "doc": doc} for doc in self.docs if doc["_id"] >= body["startkey"]]
        return {"rows": rows[:body["limit"]]}


def test_the_folder_scan_jumps_over_folders_and_chunk_families_and_keeps_the_folder_case():
    chunks = [{"_id": f"h:+chunk{n}"} for n in range(50)] + [{"_id": "i:index"}]
    files = [_doc(f"Projects/x/{n}.md", 5) for n in range(40)] + [_doc("Ideas/a.md", 5), _doc("root.md", 5)]
    couch = nr.CouchViaDocker("couch", "db")
    scan = FakeFolderScanPost(chunks + files)
    couch._post = scan

    folders, root_documents = couch.scan_top_level()
    assert folders == ["Ideas", "Projects"]
    assert [doc["path"] for doc in root_documents] == ["root.md"]
    assert scan.requests < 12, "one request per folder, family and root file, not one per document"


def test_the_folder_scan_that_never_finishes_fails_loudly(monkeypatch):
    monkeypatch.setattr(nr, "MAX_FOLDER_SCAN_REQUESTS", 3)
    couch = nr.CouchViaDocker("couch", "db")
    couch._post = FakeFolderScanPost([_doc(f"root{n}.md", 5) for n in range(10)])
    with pytest.raises(RuntimeError, match="did not finish"):
        couch.scan_top_level()


def test_a_folder_name_the_tool_rejects_is_skipped_and_counted_not_fatal(monkeypatch, tmp_path, capsys):
    _two_folder_vault(tmp_path)
    couch = FakeCouch([_doc("Projects/x/kept.md", 5), _doc("Projects/x/new.md", 5), _doc("Ideas/kept.md", 5),
                       _doc("../escape/a.md", 5)])
    assert _run_all(monkeypatch, tmp_path, couch, "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["skipped_names"] == 1
    assert sorted(out["folders"]) == ["(vault root)", "Ideas", "Projects"]

    assert _run_all(monkeypatch, tmp_path, couch) == 0
    assert "skipped 1 folder name(s)" in capsys.readouterr().out


def test_files_in_the_vault_root_are_reported_and_repaired_like_a_folder(monkeypatch, tmp_path, capsys):
    notes = _two_folder_vault(tmp_path)
    _old_mtime(_mirror_file(notes, "new-root.md", b"hello"))
    _mirror_file(notes, "same.md", b"hello")
    couch = FakeCouch([_doc("Projects/x/kept.md", 5), _doc("Projects/x/new.md", 5), _doc("Ideas/kept.md", 5),
                       _doc("same.md", 5), _doc("old-root.md", 5)], notes_dir=notes)

    assert _run_all(monkeypatch, tmp_path, couch, "--json") == 1
    root = json.loads(capsys.readouterr().out)["folders"]["(vault root)"]
    assert (root["stale"], root["missing"], root["in_sync"]) == (1, 1, 1)

    assert _run_all(monkeypatch, tmp_path, couch, "--apply", "--backup-dir", str(tmp_path / "backup")) == 0
    assert [doc["path"] for doc in couch.written] == ["old-root.md"]
    assert "new-root.md" in couch.docs, "the missing root file was uploaded"


def test_the_marker_at_the_vault_root_is_not_drift_and_never_touched(monkeypatch, tmp_path):
    """The sync's adoption marker is at the top of the vault on disk and never in the database (hidden
    files are not synced): without excluding it, the scheduled --all --json check reports missing: 1
    forever, and --all --apply waits out the batch timeout for a document that never appears, so the
    repair can never report clean."""
    notes = _two_folder_vault(tmp_path)
    marker = notes / nr.NOTES_ROOT_MARKER
    marker.write_text("root-id\n", encoding="utf-8")
    mtime_before = marker.stat().st_mtime_ns
    docs = [_doc("Projects/x/kept.md", 5), _doc("Projects/x/new.md", 5), _doc("Ideas/kept.md", 5)]
    couch = FakeCouch(docs, notes_dir=notes)

    assert _run_all(monkeypatch, tmp_path, couch, "--json") == 0, "the marker is not drift"
    assert _run_all(monkeypatch, tmp_path, couch, "--apply", "--backup-dir", str(tmp_path / "backup")) == 0, \
        "the repair reports clean when only the marker differs"
    assert marker.stat().st_mtime_ns == mtime_before, "--apply must not touch the marker"
    assert nr.NOTES_ROOT_MARKER not in couch.docs


def test_mirror_files_of_the_root_lists_only_the_files_directly_in_it(tmp_path):
    _mirror_file(tmp_path, "top.md", b"abc")
    _mirror_file(tmp_path, "Projects/x/deep.md", b"abcd")
    assert nr.mirror_files(tmp_path, nr.ROOT_PREFIX) == {"top.md": 3}


def test_mirror_files_of_the_root_skips_the_sync_marker(tmp_path):
    """The adoption marker sits at the top of the vault and is never synced (hidden files are not), so
    it is not a file of the mirror."""
    _mirror_file(tmp_path, nr.NOTES_ROOT_MARKER, b"root-id\n")
    _mirror_file(tmp_path, "top.md", b"abc")
    assert nr.mirror_files(tmp_path, nr.ROOT_PREFIX) == {"top.md": 3}, \
        "the marker would otherwise be drift on every run"


def test_the_marker_name_tracks_the_one_the_sync_writes():
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from ordo.host import notes_sync
    assert nr.NOTES_ROOT_MARKER == notes_sync.MARKER, \
        "a rename in one place leaves the other counting the marker as a missing file"
