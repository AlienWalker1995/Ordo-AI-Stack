"""The one place `ordo notes-sync` starts, watches and ends processes of the LiveSync CLI.

Two properties are held here, for every CLI process on the database folder (the daemon, the first
`fetch`, and each command of a conflict-settle pass), instead of at each place that runs one:

1. No CLI child outlives this process. Every child is started by `Children.spawn`, which ties it to a
   job object that kills its members when the last handle closes (Windows: a hard stop of this process,
   `taskkill /F` or a crash, cannot be caught), and registers it, so a stop signal, an exception or the
   end of the pass kills whatever is still running (`kill_all`).

2. The folder guard is continuous. `Children.watch` runs one watchdog thread for the whole pass. It checks
   the folder against its marker every `poll` seconds, whatever the main thread is doing (waiting for the
   daemon, scanning CouchDB for conflicts, settling them), and the moment the folder fails it kills every
   registered child and refuses to start another. The CLI reads an emptied stand-in for the vault as "every
   file deleted", so what matters is that no CLI process is alive when that happens; the main thread then
   learns of it through `raise_if_lost()`, which every step of the pass calls.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from typing import IO, Any


class RootLost(Exception):
    """The folder stopped being the vault (the message says why). Whatever was running has been killed."""


class Children:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: set[subprocess.Popen[bytes]] = set()
        self._lost: str | None = None
        self._job: Any = None   # Windows: the job object that ends its members with this process

    # -- starting and registering ------------------------------------------------------------------

    def spawn(self, argv: Sequence[str], *, stdout: IO[bytes] | int, stderr: IO[bytes] | int) -> subprocess.Popen[bytes]:
        """Start a CLI child: its own process group (Windows can ask only a group to stop gracefully),
        tied to this process, registered. Raises RootLost, starting nothing, once the folder has failed."""
        with self._lock:
            if self._lost:
                raise RootLost(self._lost)
            group = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            proc = subprocess.Popen(list(argv), stdout=stdout, stderr=stderr, stdin=subprocess.DEVNULL,
                                    creationflags=group)
            self._tie(proc)
            self._live.add(proc)
            return proc

    def register(self, proc: subprocess.Popen[bytes]) -> None:
        """Track a child that was started elsewhere (a test's stand-in); the same rules apply to it."""
        with self._lock:
            lost = self._lost
            if not lost:
                self._live.add(proc)
        if lost:
            _kill(proc)
            raise RootLost(lost)

    def forget(self, proc: subprocess.Popen[bytes]) -> None:
        with self._lock:
            self._live.discard(proc)

    # -- ending ---------------------------------------------------------------------------------------

    def kill_all(self, reason: str | None = None) -> None:
        """Kill every registered child now. With a `reason` the folder is marked lost: no child is started
        and every `raise_if_lost()` raises until the next `watch`."""
        with self._lock:
            if reason and not self._lost:
                self._lost = reason
            victims = list(self._live)
            self._live.clear()
        for proc in victims:
            _kill(proc)

    def raise_if_lost(self) -> None:
        lost = self._lost
        if lost:
            raise RootLost(lost)

    @property
    def lost(self) -> str | None:
        return self._lost

    # -- the watchdog ---------------------------------------------------------------------------------

    @contextlib.contextmanager
    def watch(self, root_check: Callable[[], str | None], poll: float) -> Iterator[None]:
        """Check the folder every `poll` seconds for as long as the block runs, whatever else it does. When
        the check fails, every child is killed (`kill_all(reason)`). However the block ends, nothing started
        in it is left running."""
        self._lost = None
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(poll):
                try:
                    problem = root_check()
                except Exception as e:   # a check that cannot be made is a folder that cannot be trusted
                    problem = f"the folder check failed ({type(e).__name__}: {e})"
                if problem:
                    self.kill_all(problem)
                    return

        watchdog = threading.Thread(target=loop, name="notes-sync-folder-guard", daemon=True)
        watchdog.start()
        try:
            yield
        finally:
            stop.set()
            watchdog.join()
            self.kill_all()
            self._lost = None   # the next pass starts from a clean slate

    # -- Windows: end with this process -----------------------------------------------------------------

    def _tie(self, proc: subprocess.Popen[bytes]) -> None:
        """Put `proc` in a job object that kills its members when the last handle to it closes, which
        happens when this process ends. Best effort: a failure is printed and the signal handlers and
        kill_all remain."""
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

            class Basic(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class IoCounters(ctypes.Structure):
                _fields_ = [(name, ctypes.c_uint64) for name in
                            ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                             "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class Extended(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", IoCounters),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            if self._job is None:
                job = kernel32.CreateJobObjectW(None, None)
                if not job:
                    raise ctypes.WinError(ctypes.get_last_error())
                info = Extended()
                info.BasicLimitInformation.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                    raise ctypes.WinError(ctypes.get_last_error())
                self._job = job
            if not kernel32.AssignProcessToJobObject(self._job, int(proc._handle)):   # noqa: SLF001 - Popen's own handle
                raise ctypes.WinError(ctypes.get_last_error())
        except (OSError, AttributeError, ValueError) as e:
            print(f"ordo notes-sync: could not tie the CLI to this process ({e}); a hard stop of this process "
                  "would leave it running", file=sys.stderr)


def _kill(proc: subprocess.Popen[bytes]) -> None:
    try:
        proc.kill()
    except OSError:
        pass


children = Children()
