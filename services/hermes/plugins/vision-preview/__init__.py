"""vision-preview: the Hermes Webapp can show an image the agent analysed outside the Hermes home.

The problem. In the official Docker layout the Hermes home is /opt/data, and the Webapp then reads
files only under that root (hermes_cli/web_server_files.py, "Path is outside the managed read
boundary"). This stack mounts the operator's projects elsewhere in the container, so when the agent
runs `vision_analyze` on a file there, the chat shows "Couldn't load <file>": the Webapp asks for
the path in the tool call's arguments and is refused.

What this does. After `vision_analyze` returns, the image is copied into
`<Hermes home>/cache/vision-previews/<sha256><ext>` and that path is added to the tool result as
`image_path`. The Webapp takes its preview path from the result before the arguments, so it loads
the copy, which is inside the boundary. The boundary itself is not widened.

Limits, on purpose:
- Only a string result that parses as a JSON object is touched. A vision-capable main model gets a
  multimodal result (a dict), which already carries the image and is left alone.
- Only a regular local file that really is an image (by its first bytes), up to MAX_IMAGE_BYTES.
- A result that already names an image is left alone.
- Chats from before the plugin was on keep their broken preview: their results are already stored.
- The copy is a second, bounded store: the newest MAX_PREVIEWS files are kept.

Every failure leaves the result as the tool returned it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TOOL_NAME = "vision_analyze"
PREVIEW_DIR = ("cache", "vision-previews")
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_PREVIEWS = 200
# A temporary file older than this was left by a copy that never finished (the process was killed).
STALE_TEMPORARY_SECONDS = 3600
# The result fields the Webapp reads a preview path from, in its order
# (apps/desktop/src/components/assistant-ui/tool/fallback-model/index.ts, toolImageUrl).
WEBAPP_PREVIEW_FIELDS = ("image_url", "screenshot_path", "url", "path", "image_path")
# Upstream's override of the directory the Webapp reads (hermes_cli/web_server_files.py).
WEBAPP_FILES_ROOT_ENV = "HERMES_DASHBOARD_FILES_ROOT"
RESULT_FIELD = "image_path"
# Extension the copy gets, by the file's first bytes. The Webapp decides "is an image" by extension.
_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"BM", ".bmp"),
)


def hermes_home() -> Path:
    """The active Hermes home: /opt/data, or a profile's directory under it."""
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def readable_root() -> Path:
    """The directory the Webapp already reads from: the operator's override when set, else the
    Hermes root that holds every profile."""
    forced = os.environ.get(WEBAPP_FILES_ROOT_ENV, "").strip()
    if forced:
        return Path(forced)
    from hermes_constants import get_default_hermes_root
    return Path(get_default_hermes_root())


def image_extension(head: bytes) -> str | None:
    """The extension for a file that starts with these bytes, or None when it is not an image."""
    for signature, extension in _SIGNATURES:
        if head.startswith(signature):
            return extension
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return None


def local_image(reference: Any) -> Path | None:
    """The local image file a vision_analyze `image_url` names, or None.

    None for a URL, a data: URI, a missing file, a directory, a file over MAX_IMAGE_BYTES and a
    file that is not an image.
    """
    if not isinstance(reference, str) or not reference.strip():
        return None
    text = reference.strip()
    if text.startswith("file://"):
        text = text[len("file://"):]
    elif "://" in text or text.startswith("data:"):
        return None
    try:
        path = Path(text).expanduser().resolve()
        if not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES:
            return None
        with path.open("rb") as handle:
            head = handle.read(16)
    except (OSError, RuntimeError, ValueError):
        return None
    return path if image_extension(head) else None


def is_under(root: Path, path: Path) -> bool:
    try:
        path.relative_to(root.resolve())
    except ValueError:
        return False
    return True


def store_preview(source: Path, directory: Path) -> Path:
    """Copy `source` into `directory` under its content hash and return the copy.

    The same image is stored once. The copy is written to a temporary name and renamed, so the
    Webapp never reads a half-written file. Raises ValueError when the file has grown past
    MAX_IMAGE_BYTES since `local_image` measured it.
    """
    with source.open("rb") as handle:
        data = handle.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"{source.name} is over {MAX_IMAGE_BYTES} bytes")
    extension = image_extension(data[:16]) or source.suffix.lower()
    target = directory / (hashlib.sha256(data).hexdigest() + extension)
    directory.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        os.utime(target)  # used again: keep it among the newest
        return target
    handle, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(temporary, target)
    except OSError:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target


def prune_previews(directory: Path, keep: int = MAX_PREVIEWS) -> None:
    """Delete all but the `keep` most recently used previews, and temporary files no copy finished.

    A fresh temporary file belongs to a copy in progress and is left alone.
    """
    files = [entry for entry in directory.iterdir() if entry.is_file()]
    previews = sorted((entry for entry in files if entry.suffix != ".tmp"),
                      key=lambda entry: entry.stat().st_mtime, reverse=True)
    abandoned_before = time.time() - STALE_TEMPORARY_SECONDS
    abandoned = [entry for entry in files if entry.suffix == ".tmp" and entry.stat().st_mtime < abandoned_before]
    for stale in previews[keep:] + abandoned:
        stale.unlink(missing_ok=True)


def preview_result(args: Any, result: Any) -> str | None:
    """The vision_analyze result with a readable `image_path` added, or None to leave it alone."""
    if not isinstance(result, str) or not isinstance(args, dict):
        return None
    source = local_image(args.get("image_url"))
    if source is None or is_under(readable_root(), source):
        return None
    try:
        parsed = json.loads(result)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or any(parsed.get(field) for field in WEBAPP_PREVIEW_FIELDS):
        return None
    directory = hermes_home().joinpath(*PREVIEW_DIR)
    preview = store_preview(source, directory)
    prune_previews(directory)
    parsed[RESULT_FIELD] = str(preview)
    return json.dumps(parsed, indent=2, ensure_ascii=False)


def _on_transform_tool_result(tool_name: str = "", args: Any = None, result: Any = None, **_: Any) -> str | None:
    if tool_name != TOOL_NAME:
        return None
    try:
        return preview_result(args, result)
    except Exception as error:  # the preview is a convenience: never cost the agent its result
        logger.warning("vision-preview: no preview copy for this result: %s", error)
        return None


def register(ctx) -> None:
    ctx.register_hook("transform_tool_result", _on_transform_tool_result)
