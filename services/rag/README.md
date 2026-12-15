# rag-ingestion (folder-watch ingester)

Build context for the RAG ingester image, referenced by the `rag` plugin
([`plugin.yaml`](plugin.yaml)) as `ordo/rag-ingestion`. A small Python service that watches
a folder, chunks + embeds documents against `inference-engine-embed`, and upserts to Qdrant (`documents`
collection, 768-dim EmbeddingGemma 2 space, matching the qdrant-rag MCP's query vectors). Project buildable
image, so `ordo preflight` reports a missing one as "build first".

## Build
```
ordo build rag-ingestion
```

This directory is the single source of truth for the service (`ingest.py`, `requirements.txt`,
`Dockerfile`) - the manifest references the image by name, so it can't drift from the build context.

## Hidden-path exclusion

`_is_hidden()` (`ingest.py`) excludes any file whose path has a dot-prefixed component anywhere
under `WATCH_DIR`, e.g. `.obsidian/`, `.trash/`, or `.git/`, applied to both the periodic scan
(`_iter_supported_files`) and the watchdog event path (`ingest_path`), so a hidden folder is never
indexed by either code path.

## Excluded folders

`EXCLUDED_PREFIXES` (`ingest.py`) names folders that are never indexed although they are not hidden,
checked by both code paths like the hidden-path rule: the vault's copies of agent homes
(`memory-vault/agents/`) and the `evals` plugin's scratch folder (`memory-vault/ordo-scratch/`, see
`services/evals/ordo_evals/checks.py`'s `VAULT_EVAL_ROOT`). The scratch folder cannot be hidden
because the memory-vault MCP denies every dot-prefixed path, and Hermes must reach it through that
MCP. `tests/rag/test_ingest.py` locks the prefix to `VAULT_EVAL_ROOT`.

## Chunk size

A chunk is at most `CHUNK_SIZE` words and at most `MAX_CHUNK_CHARS` characters, whichever comes
first (`_chunk`). The character budget is what keeps a chunk inside the embedding server's limit:
a token covers at least one character, so the budget is 90% of `EMBED_MAX_INPUT_TOKENS`, less the
document prefix. The exception is a character the model has no token for, which costs a token per
byte: a chunk full of those can pass the limit inside the budget, and `_embed_one` then retries it
truncated. The manifest sets `EMBED_MAX_INPUT_TOKENS` and the server's `--batch-size` and
`--ubatch-size` from one value, `RAG_EMBED_MAX_TOKENS` (default 2048), which the render refuses
above the server's `--ctx-size`. A "word" longer than the
budget (a CSV row, minified JSON or HTML) is cut into pieces, so a file with no whitespace becomes
many chunks that fit, or is skipped as a data dump once it passes `MAX_CHUNKS_PER_FILE`.

## Failed files

A file that fails is tried again after 60 seconds, doubling to at most an hour (`RetryBackoff`):
that covers a busy or restarting embedding server or Qdrant. A file the embedding server refuses
as invalid (HTTP 413 or 422, `PermanentIngestError`) is logged once as
`Not ingesting <file>` and is not tried again until it changes or the service restarts. If an
earlier version of it was indexed, that version is removed, as it is for a file skipped as a data
dump: search does not keep answering from content the file no longer holds. HTTP 400 is retried,
because the pinned llama.cpp server answers it for its own configuration or a malformed request,
never for one file's content.

## Deleted, moved and no-longer-ingested files

The index follows the disk:
- a reconcile pass (`reconcile_index`) deletes every indexed source whose file is gone or that the
  rules no longer ingest (excluded prefix, hidden folder, unsupported type). It runs right after the
  first full pass at startup, then every `RECONCILE_INTERVAL_SEC` (default 600), because Docker Desktop
  bind mounts may emit no delete events;
- a delete or move event for an indexed file makes that pass run now (a move also ingests the new
  path). The event deletes nothing itself, so there is one deletion path and the guards below cover it.

Two guards stop a lost mount from wiping the index:
- a top-level folder with no files on disk (mount not ready or evicted) is skipped with a warning;
  loose files directly under the watch root never count as such a missing mount, because that
  directory always exists (it is created at startup);
- a pass that would delete more than `RECONCILE_MAX_DELETE_FRACTION` (default 0.5) of the indexed
  sources is refused and logged as an error, unless `RECONCILE_ALLOW_MASS_DELETE=1`; the guard does
  not fire below three indexed sources, where a refusal could never shed the last files.

The eval harness still keeps its own check (`ordo_evals.runner._check_rag_leak`) that no point is
rooted under the eval scratch folder after cleanup.
