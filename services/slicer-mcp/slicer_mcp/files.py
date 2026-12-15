"""The one folder the server reads models from and writes sliced files to.

Every path a tool takes is relative to that folder and must stay inside it once symbolic links
are resolved. Output names follow the printer plugin's rule for the files it uploads
(`bambu-printer-mcp`, `upload_file`), so a sliced file can be handed to it unchanged.
"""
from __future__ import annotations

import re
import tempfile
from pathlib import Path

MODEL_SUFFIXES = (".stl", ".3mf", ".obj", ".step", ".stp")
SLICED_SUFFIX = ".gcode.3mf"
# The printer plugin's file-name rule: plain characters, no folder, at most 120 characters.
_PRINT_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ ()+-]{0,119}")


class FileError(ValueError):
    """A path or name the server refuses. The message says what is allowed."""


class FileStore:
    def __init__(self, root: Path, max_input_bytes: int) -> None:
        self.root = Path(root)
        self.max_input_bytes = max_input_bytes

    def input_file(self, relative: str, suffixes: tuple[str, ...] = MODEL_SUFFIXES) -> Path:
        """An existing file inside the folder, with an allowed suffix and size."""
        if not isinstance(relative, str) or not relative.strip():
            raise FileError("a file path is required, relative to the shared files folder")
        root = self.root.resolve()
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or path == root:
            raise FileError(f"{relative!r} is outside the shared files folder: give a path relative to it")
        if not path.name.lower().endswith(suffixes):
            raise FileError(f"{relative!r} is not one of {', '.join(suffixes)}")
        if not path.is_file():
            raise FileError(f"{relative!r} does not exist in the shared files folder")
        size = path.stat().st_size
        if size > self.max_input_bytes:
            raise FileError(f"{relative!r} is {size} bytes, more than the {self.max_input_bytes} allowed")
        return path

    def output_file(self, name: str) -> Path:
        """Where a sliced file named `name` goes: the top of the folder, never a subfolder."""
        if (not isinstance(name, str) or not _PRINT_FILE_NAME.fullmatch(name)
                or not name.lower().endswith(SLICED_SUFFIX) or name.strip() != name):
            raise FileError(f"the output name must be a plain file name ending in {SLICED_SUFFIX} (letters, digits, "
                            "spaces and . _ ( ) + -, at most 120 characters, no folder)")
        return self.root / name

    def writable_problem(self) -> str | None:
        """Why a file cannot be written to the folder, or None when one can."""
        try:
            with tempfile.TemporaryFile(dir=self.root):
                pass
        except OSError as error:
            return f"the shared files folder {self.root} is not writable ({error.strerror})"
        return None

    def relative(self, path: Path) -> str:
        return path.resolve().relative_to(self.root.resolve()).as_posix()


def default_output_name(first_input: Path) -> str:
    """`bracket v2.stl` -> `bracket v2.gcode.3mf`, with any character the printer plugin refuses replaced."""
    stem = first_input.name
    for suffix in (SLICED_SUFFIX, *MODEL_SUFFIXES):
        if stem.lower().endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    stem = re.sub(r"[^A-Za-z0-9._ ()+-]", "_", stem).strip(" .") or "model"
    if not stem[0].isalnum():
        stem = f"m{stem}"
    return f"{stem[:120 - len(SLICED_SUFFIX)]}{SLICED_SUFFIX}"
