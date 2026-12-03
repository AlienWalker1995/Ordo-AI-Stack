"""`ordo notes-drift`: when the notes database and the host's notes folder have drifted, and what the
post to the operator says.

The decision is pure (a state and a report in, a state and a decision out), so the rules are tested
without docker, a clock or a webhook: one reading above the threshold never posts, two in a row do,
a reading at or below it ends the alert. The wiring tests hold the pieces that must name each other:
the report tool's flags, the repair command in the post, the site keys, the scheduled task and the
bridge-restart alert.
"""
from __future__ import annotations

import dataclasses
import importlib.util
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ordo import cli
from ordo.host import deploy, notes_drift
from ordo.host.notes_drift import Decision, FolderCounts, Report, Settings, State
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render
from ordo.render.plugins import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
HOUR = 3600.0
T0 = 1_800_000_000.0   # a real unix time: a last_checked of 0 means "never checked"
SETTINGS = Settings(notes_dir=Path("/vault/notes"), backup_dir=Path("/data/_backups/notes-reconcile"),
                    interval_seconds=6 * HOUR, threshold=20)
ENV = {"NOTES_ENABLED": "1", "DATA_PATH": "/data", "MEMORY_VAULT_PATH": "/vault"}


def _report(stale: int = 0, missing: int = 0, oversized: int = 0, **more: FolderCounts) -> Report:
    folders = {"Projects": FolderCounts(stale=stale, missing=missing, oversized=oversized, on_disk=True)}
    folders.update(more)
    return Report(folders=folders)


CLEAN = _report()
DRIFTED = _report(stale=30, missing=5)


def _decide(state: State, report: Report | None, now: float) -> tuple[State, Decision]:
    return notes_drift.decide(state, report, now=now, threshold=SETTINGS.threshold)


# --------------------------------------------------------------------------- #
# The decision: threshold, two in a row, recovery.
# --------------------------------------------------------------------------- #


def test_clean_drift_once_drift_twice_clean_again():
    """The four transitions the alert is built on."""
    state = State()

    state, decision = _decide(state, CLEAN, 0)
    assert (decision, state.readings_above, state.alert_open) == (Decision.NOTHING, 0, False)

    state, decision = _decide(state, DRIFTED, 1 * HOUR)
    assert (decision, state.readings_above, state.alert_open) == (Decision.NOTHING, 1, False), \
        "one reading may be a file the watcher has not uploaded yet"

    state, decision = _decide(state, DRIFTED, 1.5 * HOUR)
    assert (decision, state.readings_above, state.alert_open) == (Decision.ALERT, 2, True)

    state, decision = _decide(state, CLEAN, 7.5 * HOUR)
    assert (decision, state.readings_above, state.alert_open) == (Decision.RECOVERED, 0, False)

    state, decision = _decide(state, CLEAN, 13.5 * HOUR)
    assert decision is Decision.NOTHING


def test_a_reading_that_falls_back_before_the_second_clears_the_count():
    state, _ = _decide(State(), DRIFTED, 0)
    state, decision = _decide(state, CLEAN, 1800)
    assert (decision, state.readings_above) == (Decision.NOTHING, 0)
    state, decision = _decide(state, DRIFTED, 2 * HOUR)
    assert decision is Decision.NOTHING, "a new drift starts counting from one again"


def test_the_threshold_itself_is_not_drift():
    at_threshold = _report(stale=15, missing=5)
    assert at_threshold.drift == SETTINGS.threshold
    state, decision = _decide(State(readings_above=1), at_threshold, 0)
    assert (decision, state.readings_above) == (Decision.NOTHING, 0)


def test_oversized_files_do_not_count_toward_the_threshold():
    """The bridge skips them by design: no repair clears them, so they must never keep an alert open."""
    assert _report(oversized=500).drift == 0
    assert _decide(State(readings_above=1), _report(oversized=500), 0)[1] is Decision.NOTHING


def test_an_open_alert_is_posted_again_only_after_a_day():
    state = State(readings_above=2, alert_open=True, last_alert_at=0.0)
    state, decision = _decide(state, DRIFTED, 6 * HOUR)
    assert decision is Decision.NOTHING
    state, decision = _decide(state, DRIFTED, notes_drift.REMIND_AFTER_SECONDS + 1)
    assert (decision, state.last_alert_at) == (Decision.REMIND, notes_drift.REMIND_AFTER_SECONDS + 1)
    assert _decide(state, DRIFTED, notes_drift.REMIND_AFTER_SECONDS + 2)[1] is Decision.NOTHING


def test_a_check_that_cannot_run_is_posted_once_after_two_in_a_row_and_keeps_the_drift_count():
    state = State(readings_above=1)
    state, decision = _decide(state, None, 0)
    assert (decision, state.readings_above) == (Decision.NOTHING, 1)
    state, decision = _decide(state, None, 600)
    assert decision is Decision.CHECK_FAILED
    state, decision = _decide(state, None, 1200)
    assert decision is Decision.NOTHING, "the failure is posted once, not every tick"
    state, decision = _decide(state, CLEAN, 1800)
    assert (decision, state.failed_checks, state.failure_posted) == (Decision.NOTHING, 0, False)


def test_a_failed_check_does_not_move_the_clock_so_the_next_tick_retries():
    overdue = State(last_checked=T0)
    state, _ = _decide(overdue, None, T0 + 6 * HOUR)
    assert state.last_checked == T0
    assert notes_drift.check_is_due(state, SETTINGS, T0 + 6 * HOUR + 600)


def test_when_a_check_is_due():
    settled = State(last_checked=T0)
    assert not notes_drift.check_is_due(settled, SETTINGS, T0 + 5 * HOUR)
    assert notes_drift.check_is_due(settled, SETTINGS, T0 + 6 * HOUR - notes_drift.DUE_SLACK_SECONDS)
    assert notes_drift.check_is_due(State(), SETTINGS, T0), "a first run checks at once"
    waiting = State(last_checked=T0, readings_above=1)
    assert not notes_drift.check_is_due(waiting, SETTINGS, T0 + 600)
    assert notes_drift.check_is_due(waiting, SETTINGS, T0 + notes_drift.CONFIRM_AFTER_SECONDS)
    opened = State(last_checked=T0, readings_above=2, alert_open=True)
    assert not notes_drift.check_is_due(opened, SETTINGS, T0 + notes_drift.CONFIRM_AFTER_SECONDS),         "an open alert goes back to the normal interval"


# --------------------------------------------------------------------------- #
# The post.
# --------------------------------------------------------------------------- #


def test_the_alert_states_counts_per_folder_and_the_one_repair_command():
    report = _report(stale=8339, missing=7252, oversized=3,
                     Notes=FolderCounts(stale=12, missing=0, oversized=0, on_disk=True),
                     Gone=FolderCounts(stale=4, missing=0, oversized=0, on_disk=False),
                     Quiet=FolderCounts(stale=0, missing=0, oversized=0, on_disk=True))
    text = notes_drift.alert_text(report, SETTINGS)

    assert "8355 stale documents" in text and "7252 missing files" in text and "3 oversized skipped" in text
    assert "- Projects: 8339 / 7252 / 3" in text
    assert "- Notes: 12 / 0 / 0" in text
    assert "- Gone: 4 / 0 / 0 (folder not on the host)" in text
    assert "Quiet" not in text, "a folder with nothing out of step is not listed"
    assert "--prefix-removed" in text
    assert notes_drift.repair_command(SETTINGS) in text
    assert text.count("--apply") == 2, "the repair command, and the hint that leaving it out lists the paths"
    assert "above it on 2 checks in a row" in text and "Threshold 20" in text


def test_the_repair_command_is_one_the_report_tool_accepts():
    spec = importlib.util.spec_from_file_location("notes_reconcile_for_drift_test", ROOT / "scripts" / "notes_reconcile.py")
    tool = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = tool
    spec.loader.exec_module(tool)
    argv = shlex.split(notes_drift.repair_command(SETTINGS))
    assert argv[:2] == ["python", "scripts/notes_reconcile.py"]
    args = tool.build_parser().parse_args(argv[2:])
    assert args.all and args.apply and args.notes_dir == SETTINGS.notes_dir and args.backup_dir == SETTINGS.backup_dir


def test_the_post_holds_no_path_below_the_top_level_folder_and_nothing_private():
    """A report carries counts only, so a post cannot name a document; this holds the texts to it."""
    texts = [notes_drift.alert_text(DRIFTED, SETTINGS), notes_drift.alert_text(DRIFTED, SETTINGS, reminder=True),
             notes_drift.recovered_text(CLEAN), notes_drift.failed_text()]
    for text in texts:
        assert ".md" not in text and "Projects/" not in text
        assert "http" not in text.lower() and "webhook" not in text.lower() and "@" not in text
    assert "still out of step" in texts[1]


def test_a_vault_with_many_long_folder_names_stays_under_the_discord_limit():
    folders = {f"{'F' * 200}{n}": FolderCounts(stale=n, missing=1, oversized=0, on_disk=True) for n in range(100)}
    text = notes_drift.alert_text(Report(folders=folders), SETTINGS)
    assert len(text) < 2000
    assert "and 85 more folders" in text


# --------------------------------------------------------------------------- #
# Settings and the report tool.
# --------------------------------------------------------------------------- #


def test_the_defaults_are_every_six_hours_and_twenty_documents():
    settings = notes_drift.settings_from_env(ENV)
    assert settings.interval_seconds == 6 * HOUR and settings.threshold == 20
    assert settings.notes_dir == Path("/vault/notes")
    assert settings.backup_dir == Path("/data/_backups/notes-reconcile")


def test_the_site_keys_set_the_interval_and_the_threshold():
    settings = notes_drift.settings_from_env({**ENV, notes_drift.INTERVAL_KEY: "0.5", notes_drift.THRESHOLD_KEY: "100"})
    assert (settings.interval_seconds, settings.threshold) == (1800.0, 100)


def test_the_vault_defaults_to_the_one_under_the_data_path():
    env = {"NOTES_ENABLED": "1", "DATA_PATH": "/data"}
    assert notes_drift.settings_from_env(env).notes_dir == Path("/data/memory-vault/notes")


def test_a_stack_without_notes_sync_has_no_check():
    assert notes_drift.settings_from_env({"DATA_PATH": "/data"}) is None


@pytest.mark.parametrize(("key", "value"), [
    (notes_drift.INTERVAL_KEY, "often"), (notes_drift.INTERVAL_KEY, "0"), (notes_drift.THRESHOLD_KEY, "many"),
    (notes_drift.THRESHOLD_KEY, "-1"),
])
def test_a_value_that_cannot_be_used_is_refused_naming_its_key(key, value):
    with pytest.raises(ValueError, match=key):
        notes_drift.settings_from_env({**ENV, key: value})


def test_parse_report_reads_the_tools_counts():
    text = json.dumps({"folders": {"Projects": {"stale": 2, "missing": 3, "oversized": 1, "in_sync": 9, "on_disk": True}}})
    assert notes_drift.parse_report(text) == Report(
        folders={"Projects": FolderCounts(stale=2, missing=3, oversized=1, on_disk=True)})


@pytest.mark.parametrize("text", ["", "not json", "[]", '{"folders": {"a": {"stale": 1}}}', '{"folders": []}'])
def test_parse_report_refuses_anything_else(text):
    with pytest.raises(ValueError, match="not a notes_reconcile"):
        notes_drift.parse_report(text)


def _fake_run(stdout: str = "", returncode: int = 0, stderr: str = ""):
    calls: list[list[str]] = []

    def run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    return run, calls


def test_the_check_runs_the_tool_in_report_only_mode_through_the_stacks_database_container():
    counts = json.dumps({"folders": {"Projects": {"stale": 1, "missing": 0, "oversized": 0, "in_sync": 1, "on_disk": True}}})
    run, calls = _fake_run(counts, returncode=1)
    report = notes_drift.run_report(SETTINGS, "ordo", run=run)
    assert report is not None and report.stale == 1, "exit code 1 is how the tool says there is drift"
    argv = calls[0]
    assert Path(argv[1]) == ROOT / "scripts" / "notes_reconcile.py"
    assert "--all" in argv and "--json" in argv
    assert not {"--apply", "--no-delete", "--no-upload"} & set(argv), "the check has no way to write"
    assert argv[argv.index("--container") + 1] == "ordo-couchdb-1"


@pytest.mark.parametrize(("stdout", "returncode"), [("", 2), ("garbage", 0), ("", 0)])
def test_a_tool_that_fails_or_prints_nonsense_is_no_reading(stdout, returncode, capsys):
    run, _ = _fake_run(stdout, returncode=returncode, stderr="boom")
    assert notes_drift.run_report(SETTINGS, "ordo", run=run) is None


def test_a_tool_that_cannot_start_or_times_out_is_no_reading():
    def run(argv, **_kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    assert notes_drift.run_report(SETTINGS, "ordo", run=run) is None


# --------------------------------------------------------------------------- #
# The pass: state on disk, posts, schedule.
# --------------------------------------------------------------------------- #


@pytest.fixture
def stack(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / ".env").write_text("\n".join(f"{key}={value}" for key, value in ENV.items()) + "\n", encoding="utf-8")
    return out


class Script:
    """A report_fn that serves the given readings in order, and a post_fn that records the posts."""

    def __init__(self, *readings: Report | None, failing_posts: int = 0):
        self.readings = list(readings)
        self.posts: list[str] = []
        self.checks = 0
        self.failing_posts = failing_posts   # the first N posts are lost (Discord unreachable)

    def report(self, settings, project):
        self.checks += 1
        return self.readings.pop(0)

    def post(self, out, text):
        if self.failing_posts:
            self.failing_posts -= 1
            return False
        self.posts.append(text)
        return True


def _pass(out: Path, script: Script, now: float, force: bool = False) -> int:
    return notes_drift.run_once(out, "ordo", force=force, now=T0 + now, report_fn=script.report, post_fn=script.post)


def test_a_drift_is_posted_on_the_second_check_and_its_end_on_the_third(stack):
    script = Script(DRIFTED, DRIFTED, CLEAN)

    assert _pass(stack, script, 0) == 0
    assert script.posts == [] and script.checks == 1

    assert _pass(stack, script, 600) == 0
    assert script.checks == 1, "not due: the confirmation waits CONFIRM_AFTER_SECONDS"

    assert _pass(stack, script, 1800) == 0
    assert len(script.posts) == 1 and "out of step" in script.posts[0]
    assert notes_drift.repair_command(SETTINGS) in script.posts[0]

    assert _pass(stack, script, 1800 + 2 * HOUR) == 0
    assert script.checks == 2, "an open alert goes back to the normal interval"
    assert _pass(stack, script, 1800 + 6 * HOUR) == 0
    assert script.checks == 3
    assert len(script.posts) == 2 and "back in step" in script.posts[1]
    assert State.load(stack / "notes-drift" / "state.json").alert_open is False


def test_the_state_lives_under_the_rendered_stack_directory_and_survives_a_new_process(stack):
    _pass(stack, Script(DRIFTED), 0)
    path = stack / "notes-drift" / "state.json"
    state = State.load(path)
    assert (state.readings_above, state.last_checked, state.last_drift) == (1, T0, 35)
    assert dataclasses.asdict(state)["updated_at"]
    assert not list(ROOT.glob("**/notes-drift/state.json")), "no state file inside the checkout"


def test_a_check_that_cannot_run_exits_1_and_is_retried_on_the_next_pass(stack):
    script = Script(None, None, CLEAN)
    assert _pass(stack, script, 0) == 1
    assert _pass(stack, script, 600) == 1
    assert len(script.posts) == 1 and "cannot run" in script.posts[0]
    assert _pass(stack, script, 1200) == 0
    assert script.checks == 3


def test_force_checks_now_even_when_no_check_is_due(stack):
    script = Script(CLEAN, CLEAN)
    _pass(stack, script, 0)
    _pass(stack, script, 60)
    assert script.checks == 1
    _pass(stack, script, 120, force=True)
    assert script.checks == 2


def test_a_stack_without_notes_sync_does_nothing(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / ".env").write_text("DATA_PATH=/data\n", encoding="utf-8")
    script = Script()
    assert _pass(out, script, 0) == 0
    assert script.checks == 0 and not (out / "notes-drift").exists()


def test_an_unrendered_stack_or_a_bad_setting_is_an_error_not_a_default(tmp_path, stack, capsys):
    assert _pass(tmp_path / "nowhere", Script(), 0) == 1
    (stack / ".env").write_text("NOTES_ENABLED=1\nDATA_PATH=/data\nNOTES_DRIFT_THRESHOLD=lots\n", encoding="utf-8")
    assert _pass(stack, Script(), 0) == 1
    assert "NOTES_DRIFT_THRESHOLD" in capsys.readouterr().err


def test_the_status_command_prints_the_state_and_changes_nothing(stack, capsys):
    assert cli.main(["notes-drift", "--status", "--out", str(stack)]) == 0
    assert json.loads(capsys.readouterr().out)["readings_above"] == 0
    assert not (stack / "notes-drift").exists()


def test_a_forced_pass_through_the_cli_with_no_notes_sync_says_so(tmp_path, capsys):
    out = tmp_path / "out"
    out.mkdir()
    (out / ".env").write_text("DATA_PATH=/data\n", encoding="utf-8")
    assert cli.main(["notes-drift", "--force", "--out", str(out)]) == 0
    assert "not enabled" in capsys.readouterr().out


def test_the_scheduled_task_is_the_deploys_mechanism_with_its_own_name_and_tick(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(deploy.os, "name", "posix")
    assert notes_drift.install_schedule(out=tmp_path / "out", project="ordo") == 0
    line = capsys.readouterr().out.splitlines()[-1]
    assert line.startswith(f"*/{notes_drift.TICK_MINUTES} * * * * mkdir -p ")
    assert "-m ordo notes-drift" in line and "notes-drift/notes-drift.log" in line
    assert notes_drift.TASK_NAME != deploy.SCHEDULED_TASK_NAME


def test_the_post_goes_through_the_operators_channel_and_cannot_ping_anyone(tmp_path, monkeypatch):
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / deploy.WEBHOOK_SECRET_FILE).write_text("https://example.invalid/hook", encoding="utf-8")
    sent = []

    class Response:
        def close(self):
            pass

    monkeypatch.setattr(deploy.urllib.request, "urlopen",
                        lambda request, timeout: sent.append(json.loads(request.data)) or Response())
    assert deploy.post_to_operator_channel(tmp_path, "text") is True
    assert sent == [{"content": "text", "allowed_mentions": {"parse": []}}]


# --------------------------------------------------------------------------- #
# The wiring that has to agree across files.
# --------------------------------------------------------------------------- #

CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
HW = {"gpus": [{"name": "RTX 5090", "vram_gb": 32}], "ram_gb": 128}


def test_the_site_keys_reach_the_rendered_env_the_check_reads():
    site = {notes_drift.INTERVAL_KEY: "12", notes_drift.THRESHOLD_KEY: "50", "MEMORY_VAULT_PATH": "/srv/vault",
            "DATA_PATH": "/srv/data", "BASE_PATH": "/srv/ordo"}
    rc = render(Source.from_dict({"hardware": HW, "model": "auto", "plugins": ["obsidian-livesync"], "site": site}),
                CATALOG, REGISTRY)
    settings = notes_drift.settings_from_env(rc.env)
    assert settings is not None, "the notes plugin renders NOTES_ENABLED"
    assert (settings.interval_seconds, settings.threshold) == (12 * HOUR, 50)
    assert settings.notes_dir == Path("/srv/vault/notes")


def test_the_example_source_documents_both_site_keys():
    example = (ROOT / "ordo.example.yaml").read_text(encoding="utf-8")
    for key in (notes_drift.INTERVAL_KEY, notes_drift.THRESHOLD_KEY):
        assert key in example
    assert f"{notes_drift.DEFAULT_INTERVAL_HOURS:g}" in example and str(notes_drift.DEFAULT_THRESHOLD) in example


def test_the_default_database_container_is_the_one_the_plugin_renders():
    doc = render(Source.from_dict({"hardware": HW, "model": "auto", "plugins": ["obsidian-livesync"]}),
                 CATALOG, REGISTRY).compose_dict()
    assert "couchdb" in doc["services"], "the report tool reaches it as <project>-couchdb-1"


def test_the_restart_alert_names_the_bridge_service_the_plugin_renders():
    rules = yaml.safe_load((ROOT / "monitoring" / "prometheus" / "rules" / "ordo-alerts.yml").read_text(encoding="utf-8"))
    rule = next(r for group in rules["groups"] for r in group["rules"] if r["alert"] == "NotesBridgeRestarted")
    doc = render(Source.from_dict({"hardware": HW, "model": "auto", "plugins": ["obsidian-livesync"]}),
                 CATALOG, REGISTRY).compose_dict()
    assert 'service="livesync-bridge"' in rule["expr"] and "livesync-bridge" in doc["services"]
    assert "ordo_container_restarts_total" in rule["expr"]
    assert rule["labels"]["severity"] == "critical"
    assert "for" not in rule, "a trip restarts the bridge once: waiting would let the alert miss it"


# --------------------------------------------------------------------------- #
# Review fixes: lost posts, forced runs, a damaged state file, odd folder names.
# --------------------------------------------------------------------------- #


def test_the_post_reports_whether_it_was_delivered(tmp_path):
    assert deploy.post_to_operator_channel(tmp_path, "x") is False, "no webhook set: not delivered"
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / deploy.WEBHOOK_SECRET_FILE).write_text("not a url", encoding="utf-8")
    assert deploy.post_to_operator_channel(tmp_path, "x") is False


def test_a_lost_alert_post_is_retried_on_the_next_pass_and_not_forgotten_for_a_day(stack):
    script = Script(DRIFTED, DRIFTED, DRIFTED, failing_posts=1)
    _pass(stack, script, 0)
    assert _pass(stack, script, 1800) == 1, "the confirming check posts; Discord is down"
    state = State.load(stack / "notes-drift" / "state.json")
    assert (state.readings_above, state.alert_open) == (1, False), "the alert is not recorded as sent"

    assert _pass(stack, script, 1800 + 600) == 0, "the next tick retries"
    assert len(script.posts) == 1 and "out of step" in script.posts[0]
    assert State.load(stack / "notes-drift" / "state.json").alert_open is True


def test_a_lost_recovery_post_keeps_the_alert_open_until_delivered(stack):
    script = Script(DRIFTED, DRIFTED, CLEAN, CLEAN)
    _pass(stack, script, 0)
    _pass(stack, script, 1800)
    script.failing_posts = 1
    assert _pass(stack, script, 1800 + 6 * HOUR) == 1
    assert State.load(stack / "notes-drift" / "state.json").alert_open is True
    assert _pass(stack, script, 1800 + 6 * HOUR + 600) == 0
    assert "back in step" in script.posts[-1]
    assert State.load(stack / "notes-drift" / "state.json").alert_open is False


def test_a_lost_cannot_run_post_is_posted_again_not_marked_as_posted(stack):
    script = Script(None, None, None, failing_posts=1)
    _pass(stack, script, 0)
    assert _pass(stack, script, 600) == 1
    assert State.load(stack / "notes-drift" / "state.json").failure_posted is False
    _pass(stack, script, 1200)
    assert len(script.posts) == 1 and "cannot run" in script.posts[0]


def test_a_forced_run_measures_and_prints_but_leaves_the_state_and_posts_nothing(stack):
    script = Script(DRIFTED, DRIFTED, DRIFTED)
    assert _pass(stack, script, 0, force=True) == 0
    assert _pass(stack, script, 5, force=True) == 0
    assert script.checks == 2 and script.posts == []
    assert not (stack / "notes-drift").exists(), "no state was written"
    # and a counted reading afterwards still starts at one
    _pass(stack, script, 100)
    assert State.load(stack / "notes-drift" / "state.json").readings_above == 1


def test_a_forced_run_does_not_shorten_the_confirmation_gap(stack):
    script = Script(DRIFTED, DRIFTED, DRIFTED)
    _pass(stack, script, 0)
    _pass(stack, script, 60, force=True)
    assert script.posts == []
    _pass(stack, script, 120)
    assert script.checks == 2, "the counted second reading still waits for CONFIRM_AFTER_SECONDS"


@pytest.mark.parametrize("content", ["", "{\"last_checked\": 17", "[]", "nonsense"])
def test_a_damaged_state_file_starts_fresh_and_says_so(tmp_path, capsys, content):
    path = tmp_path / "state.json"
    path.write_text(content, encoding="utf-8")
    state = State.load(path)
    assert state == State()
    assert "fresh state" in capsys.readouterr().err


def test_the_check_goes_on_after_a_damaged_state_file(stack):
    (stack / "notes-drift").mkdir()
    (stack / "notes-drift" / "state.json").write_text("{\"last_che", encoding="utf-8")
    script = Script(CLEAN)
    assert _pass(stack, script, 0) == 0 and script.checks == 1
    assert State.load(stack / "notes-drift" / "state.json").last_checked == T0


def test_skipped_folder_names_and_the_root_come_through_the_report():
    text = json.dumps({"folders": {"(vault root)": {"stale": 1, "missing": 0, "oversized": 0, "in_sync": 3,
                                                     "on_disk": True}}, "skipped_names": 2})
    report = notes_drift.parse_report(text)
    assert report.skipped_names == 2 and report.stale == 1
    alert = notes_drift.alert_text(report, SETTINGS)
    assert "- (vault root): 1 / 0 / 0" in alert
    assert "2 folder name(s) in the database cannot be checked" in alert
    assert notes_drift.parse_report(json.dumps({"folders": {}})).skipped_names == 0
