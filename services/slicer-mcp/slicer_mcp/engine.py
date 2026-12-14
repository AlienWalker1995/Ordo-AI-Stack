"""Running the slicer's command line (Bambu Studio) as a child process with a time limit.

The slicer needs no display for slicing. Without one it cannot draw the plate thumbnails a
desktop export embeds, logs that (`glfwInit return error`), and writes the file without them.
"""
from __future__ import annotations

import dataclasses
import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

LOG_TAIL_CHARACTERS = 2000
# How long to keep reading the slicer's output after it was killed at its time limit. A process it
# started in a session of its own survives that kill and may hold the output open forever.
POST_KILL_GRACE_SECONDS = 5


class EngineError(RuntimeError):
    """The slicer could not be run, ran out of time, or reported a failure."""


@dataclasses.dataclass(frozen=True)
class SliceJob:
    inputs: list[Path]
    work_dir: Path
    output_name: str
    plate: int                                   # 0: every plate
    settings_files: list[Path] = dataclasses.field(default_factory=list)
    filament_files: list[Path] = dataclasses.field(default_factory=list)
    bed_type: str = ""
    arrange: bool | None = None                  # None: leave the placement to the slicer's default
    orient: bool | None = None
    skip_objects: list[int] = dataclasses.field(default_factory=list)   # identify ids

    def arguments(self) -> list[str]:
        arguments = ["--debug", "2"]
        if self.settings_files:
            arguments += ["--load-settings", ";".join(str(path) for path in self.settings_files)]
        if self.filament_files:
            arguments += ["--load-filaments", ";".join(str(path) for path in self.filament_files)]
        if self.bed_type:
            arguments += ["--curr-bed-type", self.bed_type]
        if self.arrange is not None:
            arguments += ["--arrange", "1" if self.arrange else "0"]
        if self.orient is not None:
            arguments += ["--orient", "1" if self.orient else "0"]
        if self.skip_objects:
            arguments += ["--skip-objects", ",".join(str(identify_id) for identify_id in self.skip_objects)]
        arguments += ["--slice", str(self.plate), "--outputdir", str(self.work_dir),
                      "--export-3mf", self.output_name]
        return arguments + [str(path) for path in self.inputs]


class SlicerEngine:
    def __init__(self, binary: Path, timeout_seconds: int) -> None:
        self.binary = Path(binary)
        self.timeout_seconds = timeout_seconds

    def slice(self, job: SliceJob, timeout_seconds: float | None = None) -> dict[str, Any]:
        """Run one slice, for at most `timeout_seconds` (and never longer than the engine's own
        limit). Returns the slicer's `result.json`; raises EngineError when the slicer fails, with
        its own reason and the end of its log."""
        completed = self._run(job.arguments(), job.work_dir, timeout_seconds)
        result_file = job.work_dir / "result.json"
        result: dict[str, Any] = {}
        if result_file.is_file():
            try:
                result = json.loads(result_file.read_text(encoding="utf-8"))
            except ValueError:
                result = {}
        if completed.returncode != 0 or result.get("return_code", 0) != 0:
            reason = result.get("error_string") or f"exit code {completed.returncode}"
            raise EngineError(f"the slicer failed: {reason}\n{_tail(completed.stdout)}")
        if not (job.work_dir / job.output_name).is_file():
            raise EngineError(f"the slicer reported success but wrote no {job.output_name}\n{_tail(completed.stdout)}")
        return result

    def mesh_info(self, model: Path, work_dir: Path, timeout_seconds: float | None = None) -> list[dict[str, Any]]:
        """The slicer's own measurement of a model file (`--info`): one entry per object."""
        completed = self._run(["--info", str(model)], work_dir, timeout_seconds)
        if completed.returncode != 0:
            raise EngineError(f"the slicer could not read {model.name}: exit code {completed.returncode}\n"
                              f"{_tail(completed.stdout)}")
        return parse_mesh_info(completed.stdout)

    def _run(self, arguments: list[str], work_dir: Path,
             timeout_seconds: float | None = None) -> subprocess.CompletedProcess[str]:
        limit = self.timeout_seconds if timeout_seconds is None else min(self.timeout_seconds, timeout_seconds)
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LD_LIBRARY_PATH": str(self.binary.parent),      # the libraries the release ships beside it
            "LC_ALL": "C",                                   # the release's own launcher sets this
            "HOME": str(work_dir),                           # its settings folder: thrown away with the job
        }
        try:
            process = subprocess.Popen(
                [str(self.binary), *arguments], cwd=work_dir, env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                start_new_session=True)
        except OSError as error:
            raise EngineError(f"the slicer cannot be started ({self.binary}): {error.strerror}") from None
        try:
            output, _ = process.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            _reap_after_kill(process)
            raise EngineError(f"the slicer did not finish within {limit:.0f} seconds and was stopped") from None
        return subprocess.CompletedProcess(process.args, process.returncode, output, None)


def _kill_group(process: subprocess.Popen) -> None:
    """Stop the slicer and anything it started (it runs in a session of its own)."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (AttributeError, ProcessLookupError, PermissionError):
        process.kill()


def _reap_after_kill(process: subprocess.Popen) -> None:
    """Wait for the killed slicer, reading its output for at most POST_KILL_GRACE_SECONDS. When
    something else still holds the output open, stop reading: close the pipe and reap the slicer
    alone."""
    try:
        process.communicate(timeout=POST_KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        # On POSIX (the container) communicate() reads with a selector, so the pipe is free to
        # close. Elsewhere a reader thread may still be blocked on it and close() would wait for it.
        if os.name == "posix" and process.stdout is not None:
            process.stdout.close()
        process.wait(timeout=POST_KILL_GRACE_SECONDS)


def _tail(output: str | None) -> str:
    return (output or "")[-LOG_TAIL_CHARACTERS:]


def parse_mesh_info(output: str) -> list[dict[str, Any]]:
    """`--info` prints one `[file name]` section per object, as `key = value` lines."""
    sections: list[dict[str, str]] = []
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            sections.append({})
        elif sections and " = " in line:
            key, _, value = line.partition(" = ")
            sections[-1][key.strip()] = value.strip()
    meshes = []
    for fields in sections:
        try:
            meshes.append({
                "size_mm": {axis: float(fields[f"size_{axis}"]) for axis in "xyz"},
                "min_mm": {axis: float(fields[f"min_{axis}"]) for axis in "xyz"},
                "max_mm": {axis: float(fields[f"max_{axis}"]) for axis in "xyz"},
                "facets": int(fields["number_of_facets"]),
                "parts": int(fields["number_of_parts"]),
                "manifold": fields.get("manifold", "") == "yes",
                "volume_mm3": float(fields["volume"]),
            })
        except (KeyError, ValueError):
            continue
    return meshes
