"""E6: rag-ingestion's hidden-path exclusion (the mechanism the eval scratch folder now relies on
to stay out of RAG), and how the index follows deleted, moved and no-longer-ingested files (see
services/rag/README.md; services/evals/ordo_evals/runner._check_rag_leak stays as the harness's own
safety net)."""
from __future__ import annotations

import types

import ingest
import pytest


def test_is_hidden_excludes_a_dot_prefixed_folder_at_any_depth(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "WATCH_DIR", tmp_path)
    assert ingest._is_hidden(tmp_path / ".trash" / "run-1" / "note.md")
    assert ingest._is_hidden(tmp_path / "memory-vault" / ".obsidian" / "note.md")
    assert not ingest._is_hidden(tmp_path / "memory-vault" / "notes" / "note.md")


def test_iter_supported_files_skips_hidden_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "WATCH_DIR", tmp_path)
    hidden = tmp_path / "memory-vault" / ".trash"
    hidden.mkdir(parents=True)
    (hidden / "old.md").write_text("deleted note\n", encoding="utf-8")
    notes = tmp_path / "memory-vault" / "notes"
    notes.mkdir()
    (notes / "keep.md").write_text("real content\n", encoding="utf-8")

    files = ingest._iter_supported_files()

    assert [f.name for f in files] == ["keep.md"]


def test_the_eval_scratch_folder_is_an_excluded_prefix():
    """E6: the evals harness's vault scratch folder is not hidden (the memory-vault MCP denies hidden
    paths), so rag-ingestion keeps it out by name. Locks the ingester's prefix to the harness's root
    so a rename on either side cannot silently reopen the leak."""
    from ordo_evals.checks import VAULT_EVAL_ROOT

    assert f"memory-vault/{VAULT_EVAL_ROOT}/" in ingest.EXCLUDED_PREFIXES


def test_iter_supported_files_skips_the_eval_scratch_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "WATCH_DIR", tmp_path)
    scratch = tmp_path / "memory-vault" / "ordo-scratch" / "run-1"
    scratch.mkdir(parents=True)
    (scratch / "note.md").write_text("eval-token abc123\n", encoding="utf-8")
    notes = tmp_path / "memory-vault" / "notes"
    notes.mkdir()
    (notes / "keep.md").write_text("real content\n", encoding="utf-8")

    files = ingest._iter_supported_files()

    assert [f.name for f in files] == ["keep.md"]


@pytest.mark.parametrize("folder", [".trash", "ordo-scratch"])
def test_ingest_path_refuses_a_hidden_or_scratch_file_even_called_directly(tmp_path, monkeypatch, folder):
    """The watchdog event path calls `ingest_path()` per file, not `_iter_supported_files()`; the
    hidden-path and excluded-folder guards must be enforced there too so a create/modify event for a
    scratch note is never embedded even though it was never in the periodic scan's queue."""
    monkeypatch.setattr(ingest, "WATCH_DIR", tmp_path)
    folder_path = tmp_path / "memory-vault" / folder / "run-1"
    folder_path.mkdir(parents=True)
    note = folder_path / "note.md"
    note.write_text("eval-token abc123\n", encoding="utf-8")

    assert ingest.ingest_path(note, {}) is False


def test_a_folder_that_only_starts_like_the_scratch_root_is_still_ingested(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "WATCH_DIR", tmp_path)
    near = tmp_path / "memory-vault" / "ordo-scratch-notes"
    near.mkdir(parents=True)
    (near / "keep.md").write_text("real content\n", encoding="utf-8")

    assert [f.name for f in ingest._iter_supported_files()] == ["keep.md"]


class _DeleteRecorder:
    """Stands in for httpx.Client and records the source of every points/delete request."""

    def __init__(self):
        self.deleted = []

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, params=None, headers=None):
        assert url.endswith("/points/delete")
        self.deleted.append(json["filter"]["must"][0]["match"]["value"])
        return types.SimpleNamespace(status_code=200, raise_for_status=lambda: None)


@pytest.fixture()
def deletes(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "WATCH_DIR", tmp_path)
    recorder = _DeleteRecorder()
    monkeypatch.setattr(ingest.httpx, "Client", recorder)
    return recorder


def _write(root, rel):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("text", encoding="utf-8")
    return path


def test_reconcile_deletes_the_chunks_of_a_deleted_file(tmp_path, deletes):
    _write(tmp_path, "memory-vault/notes/keep.md")
    _write(tmp_path, "memory-vault/notes/also.md")
    state = {"memory-vault/notes/keep.md": "1", "memory-vault/notes/also.md": "2",
             "memory-vault/notes/gone.md": "3"}
    seen = {"memory-vault/notes/gone.md": (1, 1)}

    assert ingest.reconcile_index(state, {}, seen) == 1

    assert deletes.deleted == ["memory-vault/notes/gone.md"]
    assert "memory-vault/notes/gone.md" not in state and "memory-vault/notes/gone.md" not in seen


def test_reconcile_covers_sources_still_waiting_for_a_metadata_update(tmp_path, deletes):
    _write(tmp_path, "memory-vault/notes/a.md")
    _write(tmp_path, "memory-vault/notes/b.md")
    state = {"memory-vault/notes/a.md": "1", "memory-vault/notes/b.md": "2"}
    stale = {"memory-vault/notes/gone.md": "3"}

    assert ingest.reconcile_index(state, stale, {}) == 1

    assert deletes.deleted == ["memory-vault/notes/gone.md"] and stale == {}


def test_reconcile_purges_sources_under_an_excluded_prefix(tmp_path, deletes):
    _write(tmp_path, "memory-vault/notes/a.md")
    _write(tmp_path, "memory-vault/notes/b.md")
    _write(tmp_path, "memory-vault/agents/hermes/skill.md")     # on disk, but never ingested
    state = {"memory-vault/notes/a.md": "1", "memory-vault/notes/b.md": "2",
             "memory-vault/agents/hermes/skill.md": "3"}

    ingest.reconcile_index(state, {}, {})

    assert deletes.deleted == ["memory-vault/agents/hermes/skill.md"]


def test_reconcile_purges_hidden_and_unsupported_files(tmp_path, deletes):
    for rel in ("notes/a.md", "notes/b.md", "notes/c.md", "notes/.trash/old.md", "notes/photo.png"):
        _write(tmp_path, rel)
    state = {"notes/a.md": "1", "notes/b.md": "2", "notes/c.md": "3",
             "notes/.trash/old.md": "4", "notes/photo.png": "5"}

    ingest.reconcile_index(state, {}, {})

    assert sorted(deletes.deleted) == ["notes/.trash/old.md", "notes/photo.png"]


def test_a_moved_file_is_deleted_under_its_old_path_and_queued_under_the_new(tmp_path, deletes):
    new = _write(tmp_path, "notes/new.md")
    old = tmp_path / "notes" / "old.md"
    queue, removed = set(), set()
    handler = ingest._EventHandler(queue, ingest.threading.Lock(), removed)

    handler.on_moved(types.SimpleNamespace(is_directory=False, src_path=str(old), dest_path=str(new)))
    _write(tmp_path, "notes/keep.md")
    state = {"notes/old.md": "1", "notes/new.md": "2", "notes/keep.md": "3"}

    assert queue == {new}
    assert ingest.an_indexed_file_is_gone(list(removed), state, {})   # so the reconcile runs now
    assert deletes.deleted == []                                      # the event deletes nothing itself
    ingest.reconcile_index(state, {}, {})
    assert deletes.deleted == ["notes/old.md"] and "notes/old.md" not in state


def test_a_delete_event_asks_for_a_reconcile_unless_the_file_is_back(tmp_path, deletes):
    back = _write(tmp_path, "notes/back.md")
    gone = tmp_path / "notes" / "gone.md"
    state = {"notes/back.md": "1", "notes/gone.md": "2"}
    removed = set()
    handler = ingest._EventHandler(set(), ingest.threading.Lock(), removed)

    handler.on_deleted(types.SimpleNamespace(is_directory=False, src_path=str(back)))
    assert not ingest.an_indexed_file_is_gone(sorted(removed), state, {})   # saved by replace: still there

    handler.on_deleted(types.SimpleNamespace(is_directory=False, src_path=str(gone)))
    assert ingest.an_indexed_file_is_gone(sorted(removed), state, {})
    ingest.reconcile_index(state, {}, {})
    assert deletes.deleted == ["notes/gone.md"] and list(state) == ["notes/back.md"]


def test_delete_events_for_a_whole_vanished_mount_delete_nothing(tmp_path, deletes):
    """A mount that drops out sends a delete event per file. Those events only ask for a reconcile,
    and the reconcile keeps a root that has no files on disk."""
    _write(tmp_path, "stack-docs/a.md")
    state = {"stack-docs/a.md": "1", "memory-vault/notes/a.md": "2", "memory-vault/notes/b.md": "3"}
    removed = set()
    handler = ingest._EventHandler(set(), ingest.threading.Lock(), removed)
    for name in ("a.md", "b.md"):
        handler.on_deleted(types.SimpleNamespace(is_directory=False,
                                                 src_path=str(tmp_path / "memory-vault" / "notes" / name)))

    assert ingest.an_indexed_file_is_gone(sorted(removed), state, {})
    ingest.reconcile_index(state, {}, {})

    assert deletes.deleted == [] and len(state) == 3


def test_reconcile_never_deletes_from_a_root_with_no_files_on_disk(tmp_path, deletes, caplog):
    _write(tmp_path, "stack-docs/a.md")
    state = {"stack-docs/a.md": "1", "memory-vault/notes/a.md": "2", "memory-vault/notes/b.md": "3"}

    assert ingest.reconcile_index(state, {}, {}) == 0       # memory-vault is missing: a mount not ready

    assert deletes.deleted == [] and "memory-vault/notes/a.md" in state
    assert "skipped root memory-vault" in caplog.text


def test_reconcile_in_an_empty_watch_tree_sheds_loose_files_but_keeps_mounted_subfolders(deletes, caplog):
    """With nothing on disk every subfolder is a mount that is not ready and is kept — but the
    watch root itself always exists, so a loose file right under it is genuinely gone."""
    state = {"notes/a.md": "1", "b.md": "2"}

    assert ingest.reconcile_index(state, {}, {}) == 1

    assert deletes.deleted == ["b.md"] and list(state) == ["notes/a.md"]
    assert "skipped root notes" in caplog.text and "skipped root ." not in caplog.text


def test_a_loose_file_at_the_watch_root_is_removed_when_the_folders_survive(tmp_path, deletes, caplog):
    """Deleting every loose file under the watch root while the mounted subfolders keep files used
    to keep those chunks forever, warning about a mount that cannot be missing."""
    _write(tmp_path, "notes/a.md")
    state = {"notes/a.md": "1", "report.txt": "2"}

    assert ingest.reconcile_index(state, {}, {}) == 1

    assert deletes.deleted == ["report.txt"] and "notes/a.md" in state
    assert "skipped root ." not in caplog.text


def test_a_small_index_sheds_all_of_its_loose_files_without_the_override(tmp_path, deletes):
    """Below the guard's size floor a refused pass could never shed the last files: two orphans of
    two indexed sources are already 'over half', so a one- or two-file index needs no override."""
    _write(tmp_path, "notes/a.md")
    state = {"a.md": "1", "b.md": "2"}     # both loose at the watch root, both gone

    assert ingest.reconcile_index(state, {}, {}) == 2

    assert sorted(deletes.deleted) == ["a.md", "b.md"]


def test_the_delete_fraction_guard_still_applies_from_three_sources_up(tmp_path, deletes, caplog):
    _write(tmp_path, "notes/a.md")
    state = {"a.md": "1", "b.md": "2", "c.md": "3"}     # all three loose files gone

    assert ingest.reconcile_index(state, {}, {}) == 0

    assert deletes.deleted == [] and len(state) == 3
    assert "REFUSED" in caplog.text


def test_reconcile_refuses_to_delete_over_the_configured_fraction(tmp_path, deletes, monkeypatch, caplog):
    _write(tmp_path, "notes/a.md")
    state = {"notes/a.md": "1", "notes/x.md": "2", "notes/y.md": "3"}     # 2 of 3 are orphans

    assert ingest.reconcile_index(state, {}, {}) == 0

    assert deletes.deleted == [] and len(state) == 3
    assert "REFUSED" in caplog.text
    monkeypatch.setattr(ingest, "RECONCILE_ALLOW_MASS_DELETE", True)
    assert ingest.reconcile_index(state, {}, {}) == 2
    assert sorted(deletes.deleted) == ["notes/x.md", "notes/y.md"]


def test_reconcile_deletes_up_to_the_fraction(tmp_path, deletes):
    _write(tmp_path, "notes/a.md")
    state = {"notes/a.md": "1", "notes/x.md": "2"}                          # exactly 50%

    assert ingest.reconcile_index(state, {}, {}) == 1
