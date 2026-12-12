"""Unit tests for rag-ingestion chunking and helpers (no Docker)."""
from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path


def _stub_watchdog() -> None:
    """ingest.py imports watchdog; tests do not install rag-ingestion requirements."""
    if "watchdog.events" in sys.modules:
        return
    events = types.ModuleType("watchdog.events")

    class FileSystemEventHandler:  # noqa: D401
        pass

    events.FileSystemEventHandler = FileSystemEventHandler
    sys.modules["watchdog.events"] = events
    observers = types.ModuleType("watchdog.observers")

    class Observer:  # noqa: D401
        pass

    observers.Observer = Observer
    sys.modules["watchdog.observers"] = observers
    sys.modules["watchdog"] = types.ModuleType("watchdog")


def _load_ingest():
    _stub_watchdog()
    path = Path(__file__).resolve().parent.parent / "services" / "rag" / "ingest.py"
    spec = importlib.util.spec_from_file_location("rag_ingest", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["rag_ingest"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_chunk_splits_words_with_overlap():
    ingest = _load_ingest()
    # size/overlap are in words (see CHUNK_SIZE in ingest)
    chunks = ingest._chunk("one two three four five", size=2, overlap=0, max_chars=1000)
    assert chunks == ["one two", "three four", "five"]

    chunks_ov = ingest._chunk("a b c d e f", size=3, overlap=1, max_chars=1000)
    assert len(chunks_ov) >= 2
    assert chunks_ov[0] == "a b c"
    # step is size - overlap = 2
    assert chunks_ov[1] == "c d e"


def test_chunk_empty():
    ingest = _load_ingest()
    assert ingest._chunk("", 10, 0, 1000) == []
    assert ingest._chunk("   ", 10, 0, 1000) == []


def test_chunk_cuts_text_with_no_whitespace_to_the_character_budget():
    # A CSV or minified JSON file is one "word" to a whitespace split: it used to become one chunk
    # of the whole file, far over what the embedding server takes.
    ingest = _load_ingest()
    text = "1234.5,678.9,area_7;" * 500
    chunks = ingest._chunk(text, size=400, overlap=50, max_chars=300)
    assert max(len(chunk) for chunk in chunks) <= 300
    assert "".join(chunks) == text


def test_chunk_holds_the_character_budget_for_any_mix_of_word_lengths():
    ingest = _load_ingest()
    words = [("w" * length) for length in (1, 5, 40, 99, 100, 101, 350, 3, 7, 1000, 2)] * 20
    for overlap in (0, 10, 50):
        chunks = ingest._chunk(" ".join(words), size=50, overlap=overlap, max_chars=100)
        assert max(len(chunk) for chunk in chunks) <= 100
        assert "".join("".join(chunks).split()).count("w") >= sum(len(word) for word in words)


def test_chunk_cut_short_by_the_budget_overlaps_in_proportion():
    # 10-character words under a 109-character budget: 10 words a window, where the word budget
    # alone allows 40. A full window would overlap 20 words; these overlap 5, so each window
    # advances 5 words instead of crawling one word at a time.
    ingest = _load_ingest()
    words = [f"word{index:06d}" for index in range(100)]
    chunks = ingest._chunk(" ".join(words), size=40, overlap=20, max_chars=109)
    assert chunks[0].split() == words[0:10]
    assert chunks[1].split() == words[5:15]
    assert len(chunks) == 19


def test_chunk_within_the_budget_is_unchanged_by_it():
    ingest = _load_ingest()
    words = [f"w{index}" for index in range(1000)]
    chunks = ingest._chunk(" ".join(words), size=400, overlap=50, max_chars=100_000)
    assert [chunk.split() for chunk in chunks] == [words[0:400], words[350:750], words[700:1000]]


def test_the_default_character_budget_is_inside_the_embedders_token_limit():
    saved = {name: os.environ.pop(name, None) for name in ("EMBED_MAX_INPUT_TOKENS", "EMBED_DOCUMENT_PREFIX")}
    try:
        os.environ["EMBED_DOCUMENT_PREFIX"] = "title: none | text: "
        ingest = _load_ingest()
        assert ingest.EMBED_MAX_INPUT_TOKENS == 2048   # the plugin's RAG_EMBED_MAX_TOKENS default
        assert ingest.MAX_CHUNK_CHARS + len(ingest.EMBED_DOCUMENT_PREFIX) == 1843
    finally:
        os.environ.pop("EMBED_DOCUMENT_PREFIX", None)
        for name, value in saved.items():
            if value is not None:
                os.environ[name] = value


def test_file_key_relative():
    ingest = _load_ingest()
    path = ingest.WATCH_DIR / "docs" / "note.md"
    key = ingest._file_key(path)
    assert key.replace("\\", "/") == "docs/note.md"


def test_supported_extensions_include_common_types():
    ingest = _load_ingest()
    assert ".pdf" in ingest.SUPPORTED_EXTENSIONS
    assert ".md" in ingest.SUPPORTED_EXTENSIONS


def test_scan_interval_default_matches_the_plugin():
    # The plugin sets RAG_SCAN_INTERVAL_SEC:-120 (services/rag/plugin.yaml); the code fallback must
    # agree so a bare run with no env set scans at the deployed cadence, not the old 15 s loop.
    saved = os.environ.pop("SCAN_INTERVAL_SEC", None)
    try:
        ingest = _load_ingest()
        assert ingest.SCAN_INTERVAL_SEC == 120
    finally:
        if saved is not None:
            os.environ["SCAN_INTERVAL_SEC"] = saved
