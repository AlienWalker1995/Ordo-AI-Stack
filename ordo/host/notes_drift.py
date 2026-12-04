"""`ordo notes-drift`: tell the operator when the notes database and the host's notes folder disagree.

The host sync (`ordo notes-sync`) keeps CouchDB and `<vault>/notes/` in step, but two host-side events
leave them apart without anyone noticing: a sync that stopped or refused to start (its marker check
failed), and anything written to the folder while it was not running (docs/runbooks/notes-sync.md). `scripts/notes_reconcile.py` measures and repairs that drift;
this command runs its report on a schedule and posts to the operator's Discord channel when the
drift is real. It reports and never repairs.

A scheduled task (`ordo notes-drift --install-schedule`, the same mechanism as `ordo deploy`) runs
one pass every TICK_MINUTES. A pass does nothing until a check is due: every
`NOTES_DRIFT_CHECK_INTERVAL_HOURS` (default 6), or CONFIRM_AFTER_SECONDS after a check that found
drift above `NOTES_DRIFT_THRESHOLD` (default 20 documents, stale plus missing). Both are `site:`
keys of ordo.yaml, read from the rendered <out>/.env.

A file an agent wrote a minute ago is uploaded by the sync's watcher on its own, so one reading
above the threshold proves nothing. The alert needs CONSECUTIVE_CHECKS readings in a row above it;
the second one is taken CONFIRM_AFTER_SECONDS after the first, so a real drift is reported within
about half an hour of being seen. A reading at or below the threshold clears the count, and ends a
posted alert with a recovery message.

What the post says: counts per top-level folder and the one command that repairs. It never carries a
document path below the top-level folder or any content (the report tool is asked for counts only).

The state (readings in a row, whether an alert is open, when the last check ran) lives in
<out>/notes-drift/state.json, beside the deploy's state: the rendered stack directory is on the host
disk, outside the checkout, and nothing purges it.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import enum
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

from . import deploy, parity

TASK_NAME = "Ordo notes drift"
COMMAND = "notes-drift"
TICK_MINUTES = 10
# A pass runs a check when this much of the interval has passed, so a pass that starts a little early
# does not push the next check a whole tick later.
DUE_SLACK_SECONDS = 300.0
CONSECUTIVE_CHECKS = 2
CONFIRM_AFTER_SECONDS = 1800.0
# An open alert that is still true is posted again after this long.
REMIND_AFTER_SECONDS = 24 * 3600.0
# Checks that could not run (docker down, the tool failing) in a row before the failure is posted.
FAILED_CHECKS_BEFORE_POST = 2
INTERVAL_KEY = "NOTES_DRIFT_CHECK_INTERVAL_HOURS"
THRESHOLD_KEY = "NOTES_DRIFT_THRESHOLD"
DEFAULT_INTERVAL_HOURS = 6.0
DEFAULT_THRESHOLD = 20
# Discord refuses a message over 2000 characters.
MAX_FOLDERS_LISTED = 15
MAX_FOLDER_NAME_CHARS = 60
REPORT_TOOL = deploy.REPO_ROOT / "scripts" / "notes_reconcile.py"
REPORT_TIMEOUT_SECONDS = 900
POST_PREFIX = "**Ordo notes sync**"


@dataclasses.dataclass(frozen=True)
class Settings:
    notes_dir: Path
    backup_dir: Path
    interval_seconds: float
    threshold: int


@dataclasses.dataclass(frozen=True)
class FolderCounts:
    stale: int
    missing: int
    oversized: int
    on_disk: bool


@dataclasses.dataclass(frozen=True)
class Report:
    """What one check measured: counts per top-level folder, nothing below the folder."""

    folders: Mapping[str, FolderCounts]
    skipped_names: int = 0   # folder names in the database the tool could not use as a folder

    @property
    def stale(self) -> int:
        return sum(folder.stale for folder in self.folders.values())

    @property
    def missing(self) -> int:
        return sum(folder.missing for folder in self.folders.values())

    @property
    def oversized(self) -> int:
        return sum(folder.oversized for folder in self.folders.values())

    @property
    def drift(self) -> int:
        """The number a threshold applies to. Oversized files are left out: a device with a size limit skips them by
        design, so no repair would ever clear them."""
        return self.stale + self.missing


@dataclasses.dataclass(frozen=True)
class State:
    last_checked: float = 0.0           # unix seconds of the last check that produced a reading
    readings_above: int = 0             # readings in a row above the threshold
    alert_open: bool = False            # a drift alert was posted and no reading has cleared it
    last_alert_at: float = 0.0
    failed_checks: int = 0              # checks in a row that could not run
    failure_posted: bool = False
    last_drift: int = 0
    updated_at: str = ""

    @classmethod
    def load(cls, path: Path) -> State:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError):
            print(f"notes-drift state {path} is unreadable: starting from a fresh state", file=sys.stderr)
            return cls()
        fields = {field.name for field in dataclasses.fields(cls)}
        try:
            return cls(**{key: value for key, value in doc.items() if key in fields})
        except (AttributeError, TypeError):
            print(f"notes-drift state {path} is not a state: starting from a fresh state", file=sys.stderr)
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        stamped = dataclasses.replace(self, updated_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"))
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dataclasses.asdict(stamped), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)


class Decision(enum.Enum):
    NOTHING = "nothing"
    ALERT = "alert"
    REMIND = "remind"
    RECOVERED = "recovered"
    CHECK_FAILED = "check failed"


# --------------------------------------------------------------------------- #
# Pure logic: settings, the report, the decision and the texts.
# --------------------------------------------------------------------------- #


def settings_from_env(env: Mapping[str, str]) -> Settings | None:
    """The check's settings from the rendered .env, or None when notes sync is not enabled.

    Raises ValueError naming the key when a value cannot be used: a typo must not quietly fall back
    to a default the operator did not choose.
    """
    if env.get("NOTES_ENABLED") != "1":
        return None
    data_path = env.get("DATA_PATH", "")
    if not data_path:
        raise ValueError("DATA_PATH is not set in the rendered .env: render first (ordo render)")
    vault = Path(env.get("MEMORY_VAULT_PATH") or f"{data_path}/memory-vault")
    try:
        interval_hours = float(env.get(INTERVAL_KEY) or DEFAULT_INTERVAL_HOURS)
    except ValueError:
        raise ValueError(f"{INTERVAL_KEY} must be a number of hours, got {env.get(INTERVAL_KEY)!r}") from None
    try:
        threshold = int(env.get(THRESHOLD_KEY) or DEFAULT_THRESHOLD)
    except ValueError:
        raise ValueError(f"{THRESHOLD_KEY} must be a whole number of documents, got {env.get(THRESHOLD_KEY)!r}") from None
    if interval_hours <= 0:
        raise ValueError(f"{INTERVAL_KEY} must be above 0, got {interval_hours}")
    if threshold < 0:
        raise ValueError(f"{THRESHOLD_KEY} must be 0 or more, got {threshold}")
    return Settings(notes_dir=vault / "notes", backup_dir=Path(data_path) / "_backups" / "notes-reconcile",
                    interval_seconds=interval_hours * 3600, threshold=threshold)


def parse_report(text: str) -> Report:
    """The counts `notes_reconcile.py --all --json` prints. Raises ValueError on any other shape."""
    try:
        doc = json.loads(text)
        folders = {name: FolderCounts(stale=int(row["stale"]), missing=int(row["missing"]),
                                      oversized=int(row["oversized"]), on_disk=bool(row["on_disk"]))
                   for name, row in doc["folders"].items()}
        skipped = int(doc.get("skipped_names", 0))
    except (json.JSONDecodeError, KeyError, TypeError, ValueError, AttributeError) as e:
        raise ValueError(f"not a notes_reconcile --json report ({type(e).__name__})") from None
    return Report(folders=folders, skipped_names=skipped)


def check_is_due(state: State, settings: Settings, now: float) -> bool:
    """Whether a pass should run a check now: the interval has passed since the last reading, or a
    reading above the threshold is waiting for its confirmation."""
    if not state.last_checked:
        return True
    waiting = state.readings_above > 0 and not state.alert_open
    wait = CONFIRM_AFTER_SECONDS if waiting else settings.interval_seconds
    return now - state.last_checked >= wait - DUE_SLACK_SECONDS


def decide(state: State, report: Report | None, *, now: float, threshold: int) -> tuple[State, Decision]:
    """The next state and what to post, given a check's report (None: the check could not run)."""
    if report is None:
        failed = state.failed_checks + 1
        post = failed >= FAILED_CHECKS_BEFORE_POST and not state.failure_posted
        return (dataclasses.replace(state, failed_checks=failed, failure_posted=state.failure_posted or post),
                Decision.CHECK_FAILED if post else Decision.NOTHING)

    state = dataclasses.replace(state, last_checked=now, failed_checks=0, failure_posted=False,
                                last_drift=report.drift)
    if report.drift <= threshold:
        recovered = state.alert_open
        return (dataclasses.replace(state, readings_above=0, alert_open=False),
                Decision.RECOVERED if recovered else Decision.NOTHING)

    state = dataclasses.replace(state, readings_above=state.readings_above + 1)
    if state.readings_above < CONSECUTIVE_CHECKS:
        return state, Decision.NOTHING
    if not state.alert_open:
        return dataclasses.replace(state, alert_open=True, last_alert_at=now), Decision.ALERT
    if now - state.last_alert_at >= REMIND_AFTER_SECONDS:
        return dataclasses.replace(state, last_alert_at=now), Decision.REMIND
    return state, Decision.NOTHING


def repair_command(settings: Settings) -> str:
    return (f'python scripts/notes_reconcile.py --notes-dir "{settings.notes_dir.as_posix()}" --all '
            f'--backup-dir "{settings.backup_dir.as_posix()}" --apply')


def alert_text(report: Report, settings: Settings, *, reminder: bool = False) -> str:
    """The post for a drift above the threshold: counts per top-level folder and the repair command."""
    lines = [f"{POST_PREFIX} {'still ' if reminder else ''}out of step: {report.stale} stale documents "
             f"(devices show them, the host has no file), {report.missing} missing files (the host has them, "
             f"devices do not), {report.oversized} oversized skipped. Threshold {settings.threshold}, "
             f"above it on {CONSECUTIVE_CHECKS} checks in a row.",
             "Per top-level folder (stale / missing / oversized):"]
    drifting = sorted(((name, folder) for name, folder in report.folders.items()
                       if folder.stale or folder.missing or folder.oversized),
                      key=lambda item: (-(item[1].stale + item[1].missing), item[0]))
    for name, folder in drifting[:MAX_FOLDERS_LISTED]:
        lines.append(f"- {name[:MAX_FOLDER_NAME_CHARS]}: {folder.stale} / {folder.missing} / {folder.oversized}"
                     + ("" if folder.on_disk else " (folder not on the host)"))
    if len(drifting) > MAX_FOLDERS_LISTED:
        lines.append(f"- and {len(drifting) - MAX_FOLDERS_LISTED} more folders")
    if report.skipped_names:
        lines.append(f"{report.skipped_names} folder name(s) in the database cannot be checked (not a folder inside the vault).")
    lines.append("Repair, from the repo checkout (leave out --apply to list the paths first; "
                 f"soft-deletes are reversible with scripts/notes_undelete.py): `{repair_command(settings)}`")
    if any(not folder.on_disk and (folder.stale or folder.missing) for folder in report.folders.values()):
        lines.append("A folder marked not on the host is only repaired with --prefix-removed: add it once you know "
                     "the folder was removed on purpose.")
    return "\n".join(lines)


def recovered_text(report: Report) -> str:
    return f"{POST_PREFIX} back in step: {report.drift} documents out of step now."


def failed_text() -> str:
    return (f"{POST_PREFIX} drift check cannot run ({FAILED_CHECKS_BEFORE_POST} checks in a row failed). "
            "Run `python -m ordo notes-drift --force` to see why.")


# --------------------------------------------------------------------------- #
# The pass.
# --------------------------------------------------------------------------- #

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def run_report(settings: Settings, project: str, *, run: Runner = subprocess.run) -> Report | None:
    """Run the report tool in report-only mode (it has no write flag here) and parse its counts.
    None when it could not produce them; the reason goes to the log, never into a post."""
    argv = [sys.executable, str(REPORT_TOOL), "--notes-dir", str(settings.notes_dir), "--all", "--json",
            "--container", f"{project}-couchdb-1"]
    try:
        proc = run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                   timeout=REPORT_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"notes_reconcile.py did not run: {type(e).__name__}", file=sys.stderr)
        return None
    if proc.returncode not in (0, 1):
        print(f"notes_reconcile.py exited {proc.returncode}: {(proc.stderr or '').strip()[:300]}", file=sys.stderr)
        return None
    try:
        return parse_report(proc.stdout)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return None


def run_once(out: Path, project: str, *, force: bool = False, now: float,
             report_fn: Callable[[Settings, str], Report | None] = run_report,
             post_fn: Callable[[Path, str], bool] = deploy.post_to_operator_channel) -> int:
    """One pass: run a check if one is due, post if the decision says so, then save the state.
    0 = nothing to report or the check is not due; 1 = the check could not run or a post was lost.

    A forced run (`--force`) only measures and prints: it neither counts as a reading nor posts, so
    running it twice cannot skip the confirmation gap between two readings.

    The state is saved only once its post was delivered. A post that fails leaves the state as it was
    before this check, so the check is still due on the next pass and the post is tried again.
    """
    env_file = out / ".env"
    if not env_file.exists():
        print(f"no rendered stack in {out}: run `ordo render` first", file=sys.stderr)
        return 1
    try:
        settings = settings_from_env(parity.load_env(env_file))
    except ValueError as e:
        print(f"ordo notes-drift: {e}", file=sys.stderr)
        return 1
    if settings is None:
        if force:
            print("notes sync is not enabled in this stack: nothing to check")
        return 0

    state_path = out / COMMAND / "state.json"
    state = State.load(state_path)
    if force:
        report = report_fn(settings, project)
        if report is None:
            return 1
        print(_summary(report, settings))
        print("forced run: measured only, the state is untouched and nothing is posted")
        return 0
    if not check_is_due(state, settings, now):
        return 0

    report = report_fn(settings, project)
    new_state, decision = decide(state, report, now=now, threshold=settings.threshold)
    if report is not None:
        print(f"{_summary(report, settings)}: {decision.value}")
    text = {Decision.ALERT: lambda: alert_text(report, settings), Decision.REMIND: lambda: alert_text(report, settings, reminder=True),
            Decision.RECOVERED: lambda: recovered_text(report), Decision.CHECK_FAILED: failed_text}.get(decision)
    if text is not None and not post_fn(out, text()):
        print(f"the {decision.value} post was not delivered: the state is kept as it was, so the next pass tries again",
              file=sys.stderr)
        return 1
    new_state.save(state_path)
    return 0 if report is not None else 1


def _summary(report: Report, settings: Settings) -> str:
    skipped = f", {report.skipped_names} folder name(s) skipped" if report.skipped_names else ""
    return (f"checked: {report.stale} stale, {report.missing} missing, {report.oversized} oversized{skipped} "
            f"(threshold {settings.threshold})")


def print_status(out: Path) -> int:
    print(json.dumps(dataclasses.asdict(State.load(out / COMMAND / "state.json")), indent=2))
    return 0


def install_schedule(*, out: Path, project: str) -> int:
    return deploy.install_task(task_name=TASK_NAME, minutes=TICK_MINUTES, command=COMMAND, out=out, project=project)
