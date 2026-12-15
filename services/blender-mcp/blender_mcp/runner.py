"""Running Blender as a child process: a fresh headless session per call, with a time limit.

Each call starts `blender --background` on factory settings, runs `in_blender.py` with one job
(a JSON file), and ends. Nothing carries over from one call to the next: no scene, no setting.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any

IN_BLENDER_SCRIPT = Path(__file__).with_name("in_blender.py")
# The 3MF add-on the image installs (Dockerfile). Blender has no 3MF support of its own.
THREEMF_ADDON = "bl_ext.user_default.ThreeMF_io"
# How long to keep reading Blender's output after it was killed at the time limit. A process the
# script started in a session of its own survives that kill and may hold the output open forever.
POST_KILL_GRACE_SECONDS = 5


class RunnerError(RuntimeError):
    """Blender could not be started."""


@dataclasses.dataclass(frozen=True)
class Run:
    exit_code: int | None        # None: stopped at the time limit
    output: str                  # stdout and stderr, in the order they were written
    result: dict[str, Any] | None  # what in_blender.py reported, when it got that far

    @property
    def timed_out(self) -> bool:
        return self.exit_code is None


class BlenderRunner:
    def __init__(self, binary: Path, user_resources: Path, threads: int) -> None:
        self.binary = Path(binary)
        self.user_resources = Path(user_resources)
        self.threads = threads

    def command(self, job_file: Path) -> list[str]:
        return [
            str(self.binary), "--background",
            "--factory-startup",              # no user preferences, no startup file
            "--offline-mode",                 # Blender and its add-ons may not use the network
            "--disable-autoexec",             # a file's embedded scripts are not run on load
            "--python-exit-code", "1",        # a Python error ends Blender with exit code 1
            "--threads", str(self.threads),
            "--addons", THREEMF_ADDON,
            "--python", str(IN_BLENDER_SCRIPT),
            "--", str(job_file),
        ]

    def run(self, job: dict[str, Any], work_dir: Path, timeout_seconds: int) -> Run:
        """Run one job. `job["action"]` picks what in_blender.py does; its report, if it wrote
        one, is `Run.result`."""
        job_file = work_dir / "job.json"
        result_file = work_dir / "result.json"
        job_file.write_text(json.dumps({**job, "result_file": str(result_file)}), encoding="utf-8")
        # Blender writes to its user folder (a cache beside the installed add-on). The image's copy
        # is not writable by the run-time user, so each run gets its own, thrown away with the job.
        user_resources = work_dir / "blender-user"
        try:
            shutil.copytree(self.user_resources, user_resources)
        except OSError as error:
            raise RunnerError(f"Blender's user folder cannot be copied from {self.user_resources}: "
                              f"{error.strerror}") from None
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(work_dir),
            "TMPDIR": str(work_dir),
            "BLENDER_USER_RESOURCES": str(user_resources),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        try:
            process = subprocess.Popen(
                self.command(job_file), cwd=job.get("working_directory") or work_dir, env=environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                errors="replace", start_new_session=True)
        except OSError as error:
            raise RunnerError(f"Blender cannot be started ({self.binary}): {error.strerror}") from None
        try:
            output, _ = process.communicate(timeout=timeout_seconds)
            exit_code: int | None = process.returncode
        except subprocess.TimeoutExpired:
            _kill_group(process)
            output = _output_after_kill(process)
            exit_code = None
        return Run(exit_code=exit_code, output=output or "", result=_read_result(result_file))


def _output_after_kill(process: subprocess.Popen) -> str:
    """What Blender wrote, read for at most POST_KILL_GRACE_SECONDS after the kill. When something
    else still holds the output open, stop reading: close the pipe and reap Blender alone."""
    try:
        output, _ = process.communicate(timeout=POST_KILL_GRACE_SECONDS)
        return output or ""
    except subprocess.TimeoutExpired as expired:
        partial = expired.output or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", "replace")
        # On POSIX (the container) communicate() reads with a selector, so the pipe is free to
        # close. Elsewhere a reader thread may still be blocked on it and close() would wait for it.
        if os.name == "posix" and process.stdout is not None:
            process.stdout.close()
        try:
            process.wait(timeout=POST_KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            # SIGKILL is already sent; a process stuck in uninterruptible I/O exits when that I/O
            # ends. Return what was read rather than fail the call over it.
            return partial + "\n[output cut off: Blender did not exit within the grace period after the kill]\n"
        return partial + "\n[output cut off: a process the script started kept Blender's output open]\n"


def _read_result(result_file: Path) -> dict[str, Any] | None:
    try:
        result = json.loads(result_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def _kill_group(process: subprocess.Popen) -> None:
    """Stop Blender and anything it started (it runs in a session of its own)."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (AttributeError, ProcessLookupError, PermissionError):
        process.kill()
