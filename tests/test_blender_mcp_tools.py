"""Every blender-mcp tool: what it refuses at the boundary, what it asks Blender to do, and what it
reports back.

Blender itself is `FakeRunner` here: it records each job and answers the way the real one does
(runner.py). The process handling in runner.py is exercised for real, with a Python script in
Blender's place. The real Blender runs in the image build (blender_mcp/selfcheck.py) and in
tests/test_blender_mcp_image.py.
"""
from __future__ import annotations

import ast
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "services" / "blender-mcp"
sys.path.insert(0, str(SERVICE))

from blender_mcp import runner as runner_module  # noqa: E402
from blender_mcp import tools as tools_module  # noqa: E402
from blender_mcp.config import ConfigError, load_config  # noqa: E402
from blender_mcp.files import FileStore, default_output_name  # noqa: E402
from blender_mcp.runner import BlenderRunner, Run, RunnerError  # noqa: E402
from blender_mcp.tools import TOOL_NAMES, BlenderTools, ToolError  # noqa: E402

CUBE_REPORT = {
    "objects": [{"name": "cube", "vertices": 8, "edges": 18, "faces": 12, "triangles": 12,
                 "min_mm": [-10.0, -10.0, 0.0], "max_mm": [10.0, 10.0, 20.0], "size_mm": [20.0, 20.0, 20.0],
                 "surface_area_mm2": 2400.0, "watertight": True, "open_edges": 0, "volume_mm3": 8000.0}],
    "min_mm": [-10.0, -10.0, 0.0], "max_mm": [10.0, 10.0, 20.0], "size_mm": [20.0, 20.0, 20.0],
    "triangles": 12, "watertight": True,
}
PNG = b"\x89PNG\r\n\x1a\n" + b"picture"


class FakeRunner:
    """Stands in for Blender: records each job and its time limit, writes what the job asks for
    (an exported model, a picture, a script's files) and answers with `answer`."""

    def __init__(self) -> None:
        self.jobs: list[dict] = []
        self.time_limits: list[int] = []
        self.answer = Run(exit_code=0, output="Blender quit\n", result=CUBE_REPORT)
        self.script_writes: dict[str, bytes] = {}
        self.error: str | None = None

    def run(self, job: dict, work_dir: Path, timeout_seconds: int) -> Run:
        self.jobs.append(job)
        self.time_limits.append(timeout_seconds)
        if self.error:
            raise RunnerError(self.error)
        if job["action"] == "script":
            self.script_source = Path(job["script_file"]).read_text(encoding="utf-8")
            for name, content in self.script_writes.items():
                target = Path(job["working_directory"]) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
        elif self.answer.exit_code == 0 and "error" not in (self.answer.result or {}):
            if job["action"] == "export":
                Path(job["output"]).write_bytes(b"exported " + job["format"].encode())
            if job["action"] == "render":
                Path(job["output"]).write_bytes(PNG)
        return self.answer


@pytest.fixture
def setup(tmp_path):
    files = tmp_path / "files"
    work = tmp_path / "work"
    files.mkdir()
    work.mkdir()
    (files / "cube.stl").write_text("solid cube\nendsolid cube\n", encoding="ascii")
    runner = FakeRunner()
    tools = BlenderTools(runner, FileStore(files, max_input_bytes=1024 * 1024), work, tool_seconds=300,
                         max_script_seconds=600)
    return tools, runner, files, work


# --- run_script ---------------------------------------------------------------------------------------

def test_a_script_returns_its_output_and_the_files_it_produced(setup):
    tools, runner, files, work = setup
    runner.answer = Run(exit_code=0, output="made a part\nBlender quit\n", result=None)
    runner.script_writes = {"part.stl": b"solid part", "renders/view.png": PNG}
    result = tools.run_script("print('made a part')")
    assert result["output"] == "made a part\nBlender quit\n" and result["output_truncated"] is False
    assert result["files"] == [{"path": "part.stl", "bytes": 10}, {"path": "renders/view.png", "bytes": len(PNG)}]
    assert result["files_changed"] == 2
    job = runner.jobs[0]
    assert job["action"] == "script" and job["working_directory"] == str(files)
    assert runner.script_source == "print('made a part')"
    assert runner.time_limits == [120]                       # the default
    assert list(work.iterdir()) == []                        # the script file is gone with the run


def test_a_file_the_script_changed_is_reported_and_one_it_left_alone_is_not(setup):
    tools, runner, _, _ = setup
    runner.answer = Run(exit_code=0, output="", result=None)
    runner.script_writes = {"cube.stl": b"solid cube, now larger\nendsolid cube\n"}
    assert [entry["path"] for entry in tools.run_script("pass")["files"]] == ["cube.stl"]
    runner.script_writes = {}
    assert tools.run_script("pass")["files"] == []


def test_a_long_output_keeps_its_end(setup):
    tools, runner, _, _ = setup
    runner.answer = Run(exit_code=0, output="x" * 40000 + "THE END", result=None)
    result = tools.run_script("pass")
    assert result["output_truncated"] is True
    assert len(result["output"]) == 32 * 1024 and result["output"].endswith("THE END")


def test_a_script_that_fails_is_an_error_that_carries_its_output_and_its_files(setup):
    tools, runner, files, _ = setup
    runner.answer = Run(exit_code=1, output="before\nTraceback (most recent call last):\nRuntimeError: boom\n",
                        result=None)
    runner.script_writes = {"half.stl": b"solid"}
    with pytest.raises(ToolError) as failure:
        tools.run_script("raise RuntimeError('boom')")
    message = str(failure.value)
    assert message.startswith("the script failed (exit code 1). Files it created or changed: half.stl.")
    assert "RuntimeError: boom" in message and "before" in message
    assert (files / "half.stl").exists()                     # what it wrote stays


def test_a_script_that_runs_out_of_time_is_an_error(setup):
    tools, runner, _, _ = setup
    runner.answer = Run(exit_code=None, output="working\n", result=None)
    with pytest.raises(ToolError, match="the script was stopped after 5 seconds. Files it created or changed: none."):
        tools.run_script("while True: pass", timeout_seconds=5)
    assert runner.time_limits == [5]


@pytest.mark.parametrize("timeout", [0, -1, 601, 1.5, "60", True, None])
def test_the_time_limit_must_be_a_whole_number_within_the_ceiling(setup, timeout):
    tools, runner, _, _ = setup
    with pytest.raises(ToolError, match="timeout_seconds must be a whole number from 1 to 600"):
        tools.run_script("pass", timeout_seconds=timeout)
    assert runner.jobs == []


@pytest.mark.parametrize("script", ["", "   \n", None, 5])
def test_an_empty_script_is_refused(setup, script):
    tools, runner, _, _ = setup
    with pytest.raises(ToolError, match="script must be the Python source"):
        tools.run_script(script)
    assert runner.jobs == []


def test_a_script_larger_than_the_ceiling_is_refused(setup):
    tools, runner, _, _ = setup
    with pytest.raises(ToolError, match="more than the 262144 allowed"):
        tools.run_script("#" * (256 * 1024 + 1))
    assert runner.jobs == []


def test_a_job_that_holds_the_server_well_past_its_time_limit_is_reported_as_stuck(setup, monkeypatch):
    # Every tool waits for the one running job. A job still running long after its own time limit
    # means the server is wedged; /healthz reports it (server.py).
    tools, runner, _, _ = setup
    monkeypatch.setattr(tools_module, "STUCK_AFTER_SECONDS", 0)
    release = threading.Event()
    answer = runner.answer
    runner.run = lambda job, work_dir, timeout_seconds: (release.wait(10), answer)[1]
    worker = threading.Thread(target=tools.run_script, args=("pass",), kwargs={"timeout_seconds": 1})
    assert tools.stuck_seconds() == 0
    worker.start()
    try:
        time.sleep(0.3)
        assert tools.stuck_seconds() == 0                     # running, within its time limit
        time.sleep(1.2)
        assert tools.stuck_seconds() > 0                      # past it
    finally:
        release.set()
        worker.join(10)
    assert tools.stuck_seconds() == 0                         # the job ended


def test_the_health_endpoint_reports_a_stuck_job():
    server = (SERVICE / "server.py").read_text(encoding="utf-8")
    healthz = server[server.index("async def healthz"):]
    assert "tools.stuck_seconds()" in healthz


# --- one deadline for the whole call -------------------------------------------------------------------

def _budget_tools(setup, monkeypatch, call_seconds: float) -> BlenderTools:
    _, runner, files, work = setup
    monkeypatch.setattr(tools_module, "MIN_RUN_SECONDS", 0.05)
    return BlenderTools(runner, FileStore(files, max_input_bytes=1024 * 1024), work, tool_seconds=300,
                        max_script_seconds=600, call_seconds=call_seconds)


def test_a_run_gets_no_more_than_what_is_left_of_the_calls_budget(setup, monkeypatch):
    # The gateway gives a whole tool call 900 seconds (plugin.yaml). A 600 second script that
    # waited for another job must still end inside that.
    _, runner, _, _ = setup
    tools = _budget_tools(setup, monkeypatch, call_seconds=100)
    tools.run_script("pass", timeout_seconds=600)
    tools.inspect_model("cube.stl")
    assert all(0 < limit <= 100 for limit in runner.time_limits), runner.time_limits


def test_a_script_cut_short_by_the_calls_budget_says_so(setup, monkeypatch):
    _, runner, _, _ = setup
    tools = _budget_tools(setup, monkeypatch, call_seconds=50)
    runner.answer = Run(exit_code=None, output="working\n", result=None)
    with pytest.raises(ToolError, match="the script was stopped after 50 seconds .*call's 50 second budget"):
        tools.run_script("while True: pass", timeout_seconds=600)


def test_a_call_that_waits_behind_another_job_for_its_whole_budget_is_refused(setup, monkeypatch):
    _, runner, _, _ = setup
    tools = _budget_tools(setup, monkeypatch, call_seconds=0.5)
    tools._one_job.acquire()
    try:
        started = time.monotonic()
        with pytest.raises(ToolError, match="another job held Blender"):
            tools.run_script("pass")
        assert time.monotonic() - started < 5
    finally:
        tools._one_job.release()
    assert runner.jobs == []


def test_an_export_that_ends_after_the_calls_deadline_is_not_written(setup, monkeypatch):
    _, runner, files, _ = setup
    tools = _budget_tools(setup, monkeypatch, call_seconds=0.6)
    run = runner.run
    runner.run = lambda job, work_dir, timeout_seconds: (time.sleep(0.8), run(job, work_dir, timeout_seconds))[1]
    with pytest.raises(ToolError, match="after this call's .* second budget"):
        tools.export_model("cube.stl", "3mf")
    assert sorted(path.name for path in files.iterdir()) == ["cube.stl"]


def test_the_call_budget_ends_inside_the_gateways_timeout():
    config = load_config({})
    assert config.max_script_seconds <= config.call_seconds < 900
    assert config.tool_seconds <= config.call_seconds


# --- the shared folder must take writes ---------------------------------------------------------------

def test_a_shared_folder_the_server_cannot_write_is_named_with_the_fix(setup, monkeypatch):
    tools, runner, _, _ = setup
    monkeypatch.setattr(tools._files, "writable_problem",
                        lambda: "the shared files folder /files is not writable (Permission denied)")
    for call in (lambda: tools.run_script("pass"), lambda: tools.export_model("cube.stl", "3mf")):
        with pytest.raises(ToolError) as refused:
            call()
        assert "<DATA_PATH>/bambu-printer" in str(refused.value) and "chown 1000:1000" in str(refused.value)
    assert runner.jobs == []


def test_the_file_store_reports_a_folder_that_takes_no_writes(tmp_path):
    assert FileStore(tmp_path, 1).writable_problem() is None
    problem = FileStore(tmp_path / "missing", 1).writable_problem()
    assert problem and "missing" in problem and "not writable" in problem


def test_the_server_logs_the_folder_problem_at_start():
    server = (SERVICE / "server.py").read_text(encoding="utf-8")
    assert "writable_problem()" in server[:server.index("@mcp.tool")]


# --- inspect_model ------------------------------------------------------------------------------------

def test_inspect_reports_what_blender_measured(setup):
    tools, runner, files, _ = setup
    report = tools.inspect_model("cube.stl")
    assert report["path"] == "cube.stl" and report["bytes"] == (files / "cube.stl").stat().st_size
    assert report["size_mm"] == [20.0, 20.0, 20.0] and report["watertight"] is True
    assert report["objects"][0]["volume_mm3"] == 8000.0
    assert runner.jobs == [{"action": "inspect", "model": str((files / "cube.stl").resolve())}]
    assert runner.time_limits == [300]


def test_a_model_blender_cannot_read_is_an_error_with_blenders_reason(setup):
    tools, runner, _, _ = setup
    runner.answer = Run(exit_code=0, output="noise\n", result={"error": "RuntimeError: STL Import: Failed to read file"})
    with pytest.raises(ToolError, match="Blender could not process cube.stl: RuntimeError: STL Import: Failed"):
        tools.inspect_model("cube.stl")


def test_a_blender_that_crashes_is_an_error_with_the_end_of_its_output(setup):
    tools, runner, _, _ = setup
    runner.answer = Run(exit_code=-11, output="reading\nSegmentation fault\n", result=None)
    with pytest.raises(ToolError, match=r"(?s)could not process cube.stl \(exit code -11\):.*Segmentation fault"):
        tools.inspect_model("cube.stl")


def test_a_model_tool_that_runs_out_of_time_is_an_error(setup):
    tools, runner, _, _ = setup
    runner.answer = Run(exit_code=None, output="", result=None)
    with pytest.raises(ToolError, match="did not finish cube.stl within 300 seconds and was stopped"):
        tools.inspect_model("cube.stl")


def test_a_blender_that_cannot_be_started_is_an_error(setup):
    tools, runner, _, _ = setup
    runner.error = "Blender cannot be started (/opt/blender/blender): No such file or directory"
    with pytest.raises(ToolError, match="Blender cannot be started"):
        tools.inspect_model("cube.stl")


# --- export_model -------------------------------------------------------------------------------------

@pytest.mark.parametrize("model_format", ["stl", "3mf"])
def test_export_writes_the_model_in_the_shared_folder_and_measures_it(setup, model_format):
    tools, runner, files, work = setup
    (files / "part.glb").write_bytes(b"glTF")
    result = tools.export_model("part.glb", model_format)
    assert result["path"] == result["filename"] == f"part.{model_format}"
    assert result["format"] == model_format
    assert (files / f"part.{model_format}").read_bytes() == b"exported " + model_format.encode()
    assert result["bytes"] == len(b"exported ") + len(model_format) and len(result["sha256"]) == 64
    assert result["size_mm"] == [20.0, 20.0, 20.0]
    job = runner.jobs[0]
    assert job["action"] == "export" and job["format"] == model_format
    assert job["model"] == str((files / "part.glb").resolve())
    assert Path(job["output"]).parent.parent == work         # Blender writes to scratch space
    assert list(work.iterdir()) == []
    assert [path.name for path in files.iterdir() if path.name.startswith(".exporting-")] == []


def test_an_exported_file_is_readable_by_the_other_users_of_the_shared_folder(setup):
    # The agent and the slicer plugin read the folder as other users than this server's.
    tools, _, files, _ = setup
    tools.export_model("cube.stl", "3mf")
    assert stat.S_IMODE((files / "cube.3mf").stat().st_mode) & 0o044 == 0o044


def test_export_takes_an_output_name_and_replaces_an_older_file_whole(setup):
    tools, _, files, _ = setup
    (files / "print me.3mf").write_bytes(b"an older export")
    result = tools.export_model("cube.stl", "3mf", "print me.3mf")
    assert result["path"] == "print me.3mf" and (files / "print me.3mf").read_bytes() == b"exported 3mf"


def test_export_never_overwrites_the_model_it_reads(setup):
    tools, runner, files, _ = setup
    with pytest.raises(ToolError, match="would replace the model it is made from"):
        tools.export_model("cube.stl", "stl")
    assert runner.jobs == [] and (files / "cube.stl").read_text(encoding="ascii").startswith("solid cube")


def test_a_failed_export_leaves_no_file(setup):
    tools, runner, files, _ = setup
    runner.answer = Run(exit_code=0, output="", result={"error": "ValueError: cube.stl holds no mesh"})
    with pytest.raises(ToolError, match="holds no mesh"):
        tools.export_model("cube.stl", "3mf")
    assert sorted(path.name for path in files.iterdir()) == ["cube.stl"]


@pytest.mark.parametrize("model_format", ["obj", "STL", "gcode", ""])
def test_an_export_format_other_than_stl_and_3mf_is_refused(setup, model_format):
    tools, runner, _, _ = setup
    with pytest.raises(ToolError, match="format must be one of stl, 3mf"):
        tools.export_model("cube.stl", model_format)
    assert runner.jobs == []


@pytest.mark.parametrize("name", ["../out.3mf", "sub/out.3mf", "out.stl", ".hidden.3mf", "a" * 120 + ".3mf",
                                  "out;rm.3mf", " out.3mf"])
def test_an_output_name_that_is_not_a_plain_file_name_is_refused(setup, name):
    tools, runner, _, _ = setup
    with pytest.raises(ToolError, match="output name must be a plain file name ending in .3mf"):
        tools.export_model("cube.stl", "3mf", name)
    assert runner.jobs == []


def test_the_default_output_name_follows_the_model():
    assert default_output_name(Path("bracket v2.glb"), "stl") == "bracket v2.stl"
    assert default_output_name(Path("part#1.OBJ"), "3mf") == "part_1.3mf"
    assert default_output_name(Path("_.ply"), "stl") == "m_.stl"
    assert len(default_output_name(Path("a" * 300 + ".stl"), "3mf")) == 120


# --- render_preview -----------------------------------------------------------------------------------

def test_a_preview_is_returned_as_the_pictures_bytes(setup):
    tools, runner, files, work = setup
    assert tools.render_preview("cube.stl", width=320, height=240) == PNG
    job = runner.jobs[0]
    assert (job["action"], job["width"], job["height"]) == ("render", 320, 240)
    assert sorted(path.name for path in files.iterdir()) == ["cube.stl"]      # nothing is written
    assert list(work.iterdir()) == []


@pytest.mark.parametrize("size", [dict(width=63), dict(height=1025), dict(width=0), dict(height=-5),
                                  dict(width=320.5), dict(height="240"), dict(width=True)])
def test_a_preview_size_outside_the_limits_is_refused(setup, size):
    tools, runner, _, _ = setup
    with pytest.raises(ToolError, match="must be a whole number from 64 to 1024"):
        tools.render_preview("cube.stl", **size)
    assert runner.jobs == []


# --- files --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["../cube.stl", "/etc/passwd.stl", "sub/../../cube.stl", "", "."])
def test_a_path_outside_the_shared_folder_is_refused_by_every_model_tool(setup, path):
    tools, runner, _, _ = setup
    for call in (lambda: tools.inspect_model(path), lambda: tools.export_model(path, "3mf"),
                 lambda: tools.render_preview(path)):
        with pytest.raises(ToolError, match="shared files folder"):
            call()
    assert runner.jobs == []


def test_a_link_that_leaves_the_shared_folder_is_refused(tmp_path, setup):
    tools, _, files, _ = setup
    outside = tmp_path / "secret.stl"
    outside.write_text("solid secret\nendsolid secret\n", encoding="ascii")
    try:
        (files / "link.stl").symlink_to(outside)
    except OSError:
        pytest.skip("this platform does not let the test create a symbolic link")
    with pytest.raises(ToolError, match="outside the shared files folder"):
        tools.inspect_model("link.stl")


def test_a_file_that_is_too_large_missing_or_of_another_type_is_refused(setup):
    tools, _, files, _ = setup
    (files / "huge.stl").write_bytes(b"x" * (1024 * 1024 + 1))
    (files / "scene.blend").write_bytes(b"BLENDER")
    with pytest.raises(ToolError, match="more than the 1048576 allowed"):
        tools.inspect_model("huge.stl")
    with pytest.raises(ToolError, match="is not one of .stl, .obj, .ply, .3mf, .glb, .gltf"):
        tools.inspect_model("scene.blend")
    with pytest.raises(ToolError, match="does not exist"):
        tools.inspect_model("gone.stl")


# --- the Blender process ------------------------------------------------------------------------------

def _script_runner(tmp_path, script: str) -> BlenderRunner:
    """A runner whose "Blender" is a Python script, to exercise the real process handling. The
    script gets the same arguments Blender would."""
    program = tmp_path / "fake_blender.py"
    program.write_text(script, encoding="utf-8")
    user_resources = tmp_path / "blender-user"
    (user_resources / "extensions").mkdir(parents=True, exist_ok=True)
    (user_resources / "extensions" / "marker").write_text("installed add-on", encoding="utf-8")
    runner = BlenderRunner(Path(sys.executable), user_resources, threads=1)
    command = runner.command
    runner.command = lambda job_file: [str(runner.binary), str(program), *command(job_file)[1:]]
    return runner


def _work(tmp_path) -> Path:
    work = tmp_path / "job"
    work.mkdir(parents=True)
    return work


def test_blender_is_started_headless_on_factory_settings_without_network_or_embedded_scripts():
    binary, job_file = Path("/opt/blender/blender"), Path("/tmp/j/job.json")
    command = BlenderRunner(binary, Path("/opt/blender-user"), threads=1).command(job_file)
    assert command[:2] == [str(binary), "--background"]
    for flag in ("--factory-startup", "--offline-mode", "--disable-autoexec"):
        assert flag in command
    assert command[command.index("--python-exit-code") + 1] == "1"
    assert command[command.index("--threads") + 1] == "1"
    assert command[command.index("--addons") + 1] == runner_module.THREEMF_ADDON
    assert command[command.index("--python") + 1] == str(runner_module.IN_BLENDER_SCRIPT)
    assert command[-2:] == ["--", str(job_file)]
    assert "--enable-autoexec" not in command and "-y" not in command


def test_the_runner_hands_blender_the_job_and_reads_its_report(tmp_path):
    script = ("import json, sys\n"
              "job = json.load(open(sys.argv[sys.argv.index('--') + 1]))\n"
              "print('measuring', job['model'])\n"
              "json.dump({'size_mm': [1, 2, 3]}, open(job['result_file'], 'w'))\n")
    run = _script_runner(tmp_path, script).run({"action": "inspect", "model": "/files/a.stl"}, _work(tmp_path), 30)
    assert run.exit_code == 0 and not run.timed_out
    assert run.result == {"size_mm": [1, 2, 3]}
    assert "measuring /files/a.stl" in run.output


def test_the_runner_stops_a_blender_that_runs_out_of_time(tmp_path):
    run = _script_runner(tmp_path, "import time\nprint('started', flush=True)\ntime.sleep(60)\n").run(
        {"action": "inspect"}, _work(tmp_path), 1)
    assert run.timed_out and run.exit_code is None and run.result is None
    assert "started" in run.output


def test_a_process_that_escapes_the_time_limit_holding_blenders_output_cannot_wedge_the_runner(tmp_path):
    # The script starts a child in a session of its own (so killing Blender's process group misses
    # it) that inherits Blender's output and keeps it open. Waiting for the end of that output
    # would wait for the child; the runner gives up on it after a short grace period instead.
    pid_file = tmp_path / "escaped.pid"
    script = ("import subprocess, sys, time\n"
              "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
              f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
              "print('started', flush=True)\n"
              "time.sleep(60)\n")
    started = time.monotonic()
    try:
        run = _script_runner(tmp_path, script).run({"action": "inspect"}, _work(tmp_path), 1)
        elapsed = time.monotonic() - started
    finally:
        if pid_file.exists():
            _stop(int(pid_file.read_text()))
    assert run.timed_out and run.result is None
    assert elapsed < 1 + runner_module.POST_KILL_GRACE_SECONDS + 10, elapsed
    assert "started" in run.output


def test_a_killed_blender_that_does_not_exit_in_the_grace_period_still_returns_its_output():
    # A SIGKILLed process stuck in uninterruptible I/O can outlive the grace period. The runner
    # must return what it read, not let the wait's timeout escape to the agent as a generic error.
    class StuckProcess:
        stdout = None

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired("blender", timeout, output="partial output")

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("blender", timeout)

    output = runner_module._output_after_kill(StuckProcess())
    assert output.startswith("partial output")
    assert "output cut off" in output


def _stop(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def test_the_runner_reports_a_failure_and_a_missing_or_broken_report(tmp_path):
    run = _script_runner(tmp_path, "import sys\nprint('bad', file=sys.stderr)\nsys.exit(1)\n").run(
        {"action": "inspect"}, _work(tmp_path), 30)
    assert run.exit_code == 1 and run.result is None and "bad" in run.output
    broken = ("import json, sys\njob = json.load(open(sys.argv[sys.argv.index('--') + 1]))\n"
              "open(job['result_file'], 'w').write('not json')\n")
    assert _script_runner(tmp_path, broken).run({"action": "inspect"}, _work(tmp_path / "second"), 30).result is None


def test_blender_sees_no_variable_of_the_servers_environment_and_gets_its_own_user_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_SERVER_SETTING", "private")
    script = ("import json, os, sys\n"
              "job = json.load(open(sys.argv[sys.argv.index('--') + 1]))\n"
              "user = os.environ['BLENDER_USER_RESOURCES']\n"
              "open(os.path.join(user, 'cache'), 'w').close()\n"
              "json.dump({'names': sorted(os.environ), 'user': user, 'home': os.environ['HOME'],\n"
              "           'addon': os.path.exists(os.path.join(user, 'extensions', 'marker'))},\n"
              "          open(job['result_file'], 'w'))\n")
    work = _work(tmp_path)
    result = _script_runner(tmp_path, script).run({"action": "inspect"}, work, 30).result
    assert "SOME_SERVER_SETTING" not in result["names"]
    assert {"BLENDER_USER_RESOURCES", "HOME", "PATH", "TMPDIR"} <= set(result["names"])
    # A copy inside the job's scratch folder (Blender writes there), holding the installed add-on.
    assert Path(result["user"]) == work / "blender-user" and result["addon"] is True
    assert Path(result["home"]) == work
    assert not (tmp_path / "blender-user" / "cache").exists()        # the image's copy is untouched


def test_a_blender_that_cannot_be_started_or_has_no_user_folder_is_reported(tmp_path):
    user_resources = tmp_path / "blender-user"
    user_resources.mkdir()
    with pytest.raises(RunnerError, match="cannot be started"):
        BlenderRunner(tmp_path / "no-such-binary", user_resources, 1).run({"action": "inspect"}, _work(tmp_path), 5)
    with pytest.raises(RunnerError, match="user folder cannot be copied"):
        BlenderRunner(Path(sys.executable), tmp_path / "gone", 1).run({"action": "inspect"},
                                                                    _work(tmp_path / "second"), 5)


# --- configuration and the tool list ------------------------------------------------------------------

def test_the_defaults_are_the_images_paths_and_limits():
    config = load_config({})
    assert config.files_dir == Path("/files") and config.work_dir == Path("/tmp")
    assert config.binary == Path("/opt/blender/blender") and config.user_resources == Path("/opt/blender-user")
    assert (config.threads, config.tool_seconds, config.max_script_seconds) == (1, 300, 600)
    assert config.max_input_bytes == 256 * 1024 * 1024


@pytest.mark.parametrize("value", ["0", "-5", "ten", "1.5"])
def test_a_limit_must_be_a_positive_whole_number(value):
    with pytest.raises(ConfigError, match="BLENDER_MAX_SCRIPT_SECONDS"):
        load_config({"BLENDER_MAX_SCRIPT_SECONDS": value})


def _server_tools() -> dict[str, ast.AsyncFunctionDef]:
    """The functions server.py registers as tools, from its source (the MCP SDK is not installed here)."""
    tree = ast.parse((SERVICE / "server.py").read_text(encoding="utf-8"))
    return {node.name: node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and any(ast.unparse(decorator).startswith("mcp.tool(") for decorator in node.decorator_list)}


def test_the_server_registers_exactly_the_documented_tools_with_the_methods_own_signatures():
    registered = _server_tools()
    assert tuple(registered) == TOOL_NAMES == ("run_script", "inspect_model", "export_model", "render_preview")
    for name, function in registered.items():
        method = getattr(BlenderTools, name)
        assert method.__doc__
        own = list(method.__code__.co_varnames[1:method.__code__.co_argcount])
        assert [argument.arg for argument in function.args.args] == own, name


def test_only_the_tools_that_change_nothing_are_marked_read_only():
    read_only = {name for name, function in _server_tools().items()
                 if "annotations=READ_ONLY" in ast.unparse(function.decorator_list[0])}
    assert read_only == {"inspect_model", "render_preview"}


def test_the_job_actions_the_tools_send_are_the_ones_the_blender_side_handles():
    # in_blender.py imports bpy and cannot be imported here: read the actions from its source.
    source = (SERVICE / "blender_mcp" / "in_blender.py").read_text(encoding="utf-8")
    for action in ("script", "inspect", "export", "render"):
        assert f'"{action}"' in source
