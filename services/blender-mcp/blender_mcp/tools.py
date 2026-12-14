"""The tools the Blender MCP server offers, as plain methods (no MCP import: server.py registers them).

Every tool starts a fresh headless Blender (runner.py), which ends when the call does. Three
tools do one fixed thing to a model file. `run_script` runs Python the agent wrote: that is
arbitrary code, held by the container it runs in and by nothing in this module.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .files import EXPORT_FORMATS, FileError, FileStore, default_output_name
from .runner import BlenderRunner, Run, RunnerError

TOOL_NAMES = ("run_script", "inspect_model", "export_model", "render_preview")

MAX_SCRIPT_CHARACTERS = 256 * 1024
MAX_OUTPUT_CHARACTERS = 32 * 1024          # of a script's output, the end is kept
MAX_FILES_LISTED = 200
ERROR_OUTPUT_CHARACTERS = 4000
DEFAULT_SCRIPT_SECONDS = 120
MIN_PREVIEW_PIXELS = 64
MAX_PREVIEW_PIXELS = 1024
SHARED_FILE_MODE = 0o644
# A job still holding the server this long after its own time limit is stuck: the runner stops
# Blender at the limit and gives up on its output within seconds, so this should never happen.
STUCK_AFTER_SECONDS = 60


class ToolError(Exception):
    """A request the server refuses, or a Blender run that failed. The message is for the agent."""


class BlenderTools:
    def __init__(self, runner: BlenderRunner, files: FileStore, work_root: Path, tool_seconds: int,
                 max_script_seconds: int) -> None:
        self._runner = runner
        self._files = files
        self._work_root = Path(work_root)
        self._tool_seconds = tool_seconds
        self._max_script_seconds = max_script_seconds
        # One Blender at a time: the container has one CPU and a fixed memory ceiling.
        self._one_job = threading.Lock()
        # When the running job's time limit ends (time.monotonic()), None while no job runs.
        self._job_deadline: float | None = None

    @contextlib.contextmanager
    def _job(self, timeout_seconds: int):
        """Hold the server for one Blender run with this time limit."""
        with self._one_job:
            self._job_deadline = time.monotonic() + timeout_seconds
            try:
                yield
            finally:
                self._job_deadline = None

    def stuck_seconds(self) -> float:
        """How long the running job has held the server beyond its time limit plus
        STUCK_AFTER_SECONDS; 0 when no job is stuck."""
        deadline = self._job_deadline
        if deadline is None:
            return 0
        return max(0.0, time.monotonic() - deadline - STUCK_AFTER_SECONDS)

    # --- run_script ---------------------------------------------------------------------------------

    def run_script(self, script: str, timeout_seconds: int = DEFAULT_SCRIPT_SECONDS) -> dict:
        """Run a Python script in a fresh headless Blender and return what it printed and the
        files it produced.

        The session starts empty (no objects) on factory settings, with one Blender unit set to
        one millimetre and the 3MF add-on enabled, and ends with the call: nothing is kept
        between calls except files. The working directory is the shared files folder, so a
        relative path the script reads or writes is relative to it (`bpy.ops.wm.stl_export(
        filepath="part.stl")`). There is no network, no display and no GPU: render with Cycles
        on the CPU. The script is stopped after `timeout_seconds` (default 120).

        Returns `output` (stdout and stderr; the end, if it is long) and `files` (each file in
        the shared folder the run created or changed). A script that raises, exits with an error
        or runs out of time is an error that carries its output; files it wrote before that stay."""
        if not isinstance(script, str) or not script.strip():
            raise ToolError("script must be the Python source to run")
        if len(script) > MAX_SCRIPT_CHARACTERS:
            raise ToolError(f"the script is {len(script)} characters, more than the {MAX_SCRIPT_CHARACTERS} allowed")
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int)
                or not 1 <= timeout_seconds <= self._max_script_seconds):
            raise ToolError(f"timeout_seconds must be a whole number from 1 to {self._max_script_seconds}")
        with self._job(timeout_seconds), tempfile.TemporaryDirectory(dir=self._work_root) as work_dir:
            script_file = Path(work_dir) / "script.py"
            script_file.write_text(script, encoding="utf-8")
            before = self._files.snapshot()
            run = self._run({"action": "script", "script_file": str(script_file),
                             "working_directory": str(self._files.root)}, Path(work_dir), timeout_seconds)
            after = self._files.snapshot()
        changed = sorted(path for path, state in after.items() if before.get(path) != state)
        result = {
            "output": run.output[-MAX_OUTPUT_CHARACTERS:],
            "output_truncated": len(run.output) > MAX_OUTPUT_CHARACTERS,
            "files": [{"path": path, "bytes": after[path][0]} for path in changed[:MAX_FILES_LISTED]],
            "files_changed": len(changed),
        }
        if run.timed_out or run.exit_code != 0:
            how = (f"was stopped after {timeout_seconds} seconds" if run.timed_out
                   else f"failed (exit code {run.exit_code})")
            listed = ", ".join(entry["path"] for entry in result["files"]) or "none"
            raise ToolError(f"the script {how}. Files it created or changed: {listed}. "
                            f"Output:\n{run.output[-ERROR_OUTPUT_CHARACTERS:]}")
        return result

    # --- inspect_model ------------------------------------------------------------------------------

    def inspect_model(self, path: str) -> dict:
        """Import a model from the shared files folder (`path` is relative to it: .stl, .obj,
        .ply, .3mf, .glb or .gltf) and report its dimensions and mesh statistics, in millimetres.

        Per object: bounding box, size, vertex, edge, face and triangle counts, surface area,
        whether the mesh is watertight (every edge joins exactly two faces) and, if it is, its
        volume. STL, OBJ and PLY carry no unit and are read as millimetres; glTF is read as
        metres. Changes nothing."""
        model = self._input(path)
        with self._job(self._tool_seconds), tempfile.TemporaryDirectory(dir=self._work_root) as work_dir:
            report = self._report(self._run({"action": "inspect", "model": str(model)}, Path(work_dir),
                                            self._tool_seconds), model.name)
        return {"path": self._files.relative(model), "bytes": model.stat().st_size, **report}

    # --- export_model -------------------------------------------------------------------------------

    def export_model(self, path: str, format: str, output_name: str = "") -> dict:
        """Import a model from the shared files folder and write it there as `format`: `stl` or
        `3mf`, in millimetres, with every object's placement and modifiers applied.

        `output_name` is a plain file name ending in that format's suffix (default: the model's
        name with the new suffix). An existing file of that name is replaced; the model itself
        is never overwritten. Returns the new file's path, size and SHA-256 and the same
        measurements inspect_model reports, taken from the model as it was exported. The slicer
        plugin's tools take the returned `path` as it is."""
        model = self._input(path)
        if format not in EXPORT_FORMATS:
            raise ToolError(f"format must be one of {', '.join(EXPORT_FORMATS)}")
        output = self._guarded(self._files.output_file, output_name or default_output_name(model, format), format)
        if output.resolve() == model:
            raise ToolError("the output would replace the model it is made from: give another output_name")
        with self._job(self._tool_seconds), tempfile.TemporaryDirectory(dir=self._work_root) as work_dir:
            exported = Path(work_dir) / f"export.{format}"
            report = self._report(self._run({"action": "export", "model": str(model), "format": format,
                                             "output": str(exported)}, Path(work_dir), self._tool_seconds),
                                  model.name)
            if not exported.is_file():
                raise ToolError(f"Blender reported success but wrote no {format} file")
            self._publish(exported, output)
        return {"path": self._files.relative(output), "filename": output.name, "format": format,
                "bytes": output.stat().st_size, "sha256": _sha256(output), **report}

    # --- render_preview -----------------------------------------------------------------------------

    def render_preview(self, path: str, width: int = 768, height: int = 576) -> bytes:
        """Import a model from the shared files folder and return a picture of it (PNG), seen
        from the front right and above with the whole model in view. `width` and `height` are
        in pixels, 64 to 1024 each. Rendered on the CPU; it takes a few seconds. Changes nothing."""
        model = self._input(path)
        for name, pixels in (("width", width), ("height", height)):
            if (isinstance(pixels, bool) or not isinstance(pixels, int)
                    or not MIN_PREVIEW_PIXELS <= pixels <= MAX_PREVIEW_PIXELS):
                raise ToolError(f"{name} must be a whole number from {MIN_PREVIEW_PIXELS} to {MAX_PREVIEW_PIXELS}")
        with self._job(self._tool_seconds), tempfile.TemporaryDirectory(dir=self._work_root) as work_dir:
            picture = Path(work_dir) / "preview.png"
            self._report(self._run({"action": "render", "model": str(model), "output": str(picture),
                                    "width": width, "height": height}, Path(work_dir), self._tool_seconds),
                         model.name)
            if not picture.is_file():
                raise ToolError("Blender reported success but wrote no picture")
            return picture.read_bytes()

    # --- helpers ------------------------------------------------------------------------------------

    def _input(self, path: str) -> Path:
        return self._guarded(self._files.input_file, path)

    def _run(self, job: dict[str, Any], work_dir: Path, timeout_seconds: int) -> Run:
        return self._guarded(self._runner.run, job, work_dir, timeout_seconds)

    def _report(self, run: Run, model_name: str) -> dict:
        """What in_blender.py measured, or the reason a fixed tool's Blender run failed."""
        if run.timed_out:
            raise ToolError(f"Blender did not finish {model_name} within {self._tool_seconds} seconds and was stopped")
        if run.result is not None and "error" in run.result:
            raise ToolError(f"Blender could not process {model_name}: {run.result['error']}")
        if run.exit_code != 0 or run.result is None:
            raise ToolError(f"Blender could not process {model_name} (exit code {run.exit_code}):\n"
                            f"{run.output[-ERROR_OUTPUT_CHARACTERS:]}")
        return run.result

    def _publish(self, exported: Path, output: Path) -> None:
        """Put the file in the shared folder whole: copied beside its final name, then renamed, so
        a reader never sees half a file and a failed copy leaves no file behind."""
        descriptor, partial_name = tempfile.mkstemp(dir=output.parent, prefix=".exporting-", suffix=".part")
        os.close(descriptor)
        partial = Path(partial_name)
        try:
            shutil.copyfile(exported, partial)
            # The temporary file is private to this user. The agent and the other plugins read
            # the folder as other users, so the finished file is made readable by all.
            os.chmod(partial, SHARED_FILE_MODE)
            os.replace(partial, output)
        except OSError as error:
            partial.unlink(missing_ok=True)
            raise ToolError(f"the exported file could not be written to the shared files folder: "
                            f"{error.strerror}") from None

    @staticmethod
    def _guarded(function, *arguments):
        """Call into another module and turn its refusals into a ToolError the agent can read."""
        try:
            return function(*arguments)
        except (FileError, RunnerError) as error:
            raise ToolError(str(error)) from None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
