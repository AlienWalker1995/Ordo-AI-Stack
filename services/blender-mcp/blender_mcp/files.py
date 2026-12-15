"""The one folder the server reads models from and writes models to.

Every path a tool takes is relative to that folder and must stay inside it once symbolic links
are resolved. It is the folder the slicer plugin (`slicer-mcp`) reads models from, so an exported
model can be handed to it unchanged.

These checks bind the server's own tools. A script given to `run_script` is arbitrary code: it is
held by the container, not by this module.
"""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

# What the import tools read (in_blender.py says how each format's unit is treated).
MODEL_SUFFIXES = (".stl", ".obj", ".ply", ".3mf", ".glb", ".gltf")
EXPORT_FORMATS = ("stl", "3mf")
# The file-name rule the slicer and printer plugins use: plain characters, no folder.
_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ ()+-]{0,119}")


class FileError(ValueError):
    """A path or name the server refuses. The message says what is allowed."""


class FileStore:
    def __init__(self, root: Path, max_input_bytes: int) -> None:
        self.root = Path(root)
        self.max_input_bytes = max_input_bytes

    def input_file(self, relative: str) -> Path:
        """An existing model file inside the folder, with an allowed suffix and size."""
        if not isinstance(relative, str) or not relative.strip():
            raise FileError("a file path is required, relative to the shared files folder")
        root = self.root.resolve()
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or path == root:
            raise FileError(f"{relative!r} is outside the shared files folder: give a path relative to it")
        if not path.name.lower().endswith(MODEL_SUFFIXES):
            raise FileError(f"{relative!r} is not one of {', '.join(MODEL_SUFFIXES)}")
        if not path.is_file():
            raise FileError(f"{relative!r} does not exist in the shared files folder")
        size = path.stat().st_size
        if size > self.max_input_bytes:
            raise FileError(f"{relative!r} is {size} bytes, more than the {self.max_input_bytes} allowed")
        return path

    def output_file(self, name: str, model_format: str) -> Path:
        """Where an exported model named `name` goes: the top of the folder, never a subfolder."""
        suffix = f".{model_format}"
        if (not isinstance(name, str) or not _FILE_NAME.fullmatch(name) or not name.lower().endswith(suffix)
                or name.strip() != name):
            raise FileError(f"the output name must be a plain file name ending in {suffix} (letters, digits, "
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

    def snapshot(self) -> dict[str, tuple[int, int]]:
        """Every file in the folder with its size and modification time, to tell afterwards which
        files a script produced."""
        found: dict[str, tuple[int, int]] = {}
        root = self.root.resolve()
        for folder, _, names in os.walk(root):
            for name in names:
                path = Path(folder) / name
                try:
                    status = path.lstat()
                except OSError:
                    continue                      # removed while the folder was being read
                found[path.relative_to(root).as_posix()] = (status.st_size, status.st_mtime_ns)
        return found


def default_output_name(source: Path, model_format: str) -> str:
    """`bracket v2.glb` -> `bracket v2.stl`, with any character the file-name rule refuses replaced."""
    stem = source.name
    for suffix in MODEL_SUFFIXES:
        if stem.lower().endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    stem = re.sub(r"[^A-Za-z0-9._ ()+-]", "_", stem).strip(" .") or "model"
    if not stem[0].isalnum():
        stem = f"m{stem}"
    suffix = f".{model_format}"
    return f"{stem[:120 - len(suffix)]}{suffix}"
