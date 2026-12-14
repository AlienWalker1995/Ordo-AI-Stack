"""Every slicer-mcp tool: what it refuses at the boundary, what it asks the slicer to do, and that
`slice_model` never hands back a file that failed verification.

The slicer itself is `FakeEngine`: it records the job and writes the sliced file a test chose, in
the real layout (tests/slicer_mcp_fixtures.py). The presets are the small profiles folder from the
same module. The real slicer runs in the image build and in tests/test_slicer_mcp_image.py.
"""
from __future__ import annotations

import ast
import json
import os
import signal
import stat
import sys
import time
import zipfile
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "services" / "slicer-mcp"
sys.path.insert(0, str(SERVICE))

from slicer_mcp import engine as engine_module  # noqa: E402
from slicer_mcp import tools as tools_module  # noqa: E402
from slicer_mcp.config import ConfigError, load_config  # noqa: E402
from slicer_mcp.engine import EngineError, SliceJob, SlicerEngine  # noqa: E402
from slicer_mcp.files import FileError, FileStore, default_output_name  # noqa: E402
from slicer_mcp.presets import PresetLibrary  # noqa: E402
from slicer_mcp.tools import TOOL_NAMES, SlicerTools, ToolError  # noqa: E402

from slicer_mcp_fixtures import (  # noqa: E402
    BED_TYPE,
    FILAMENT,
    PRINTER,
    PROCESS,
    PROJECT_SETTINGS,
    gcode_text,
    write_profiles,
    write_project,
)

MODEL_REQUEST = {"printer": PRINTER, "process": PROCESS, "filament": FILAMENT, "bed_type": BED_TYPE}
ONE_CUBE = [(2, "cube.stl", 15, 1, 118.0, 118.0)]


class FakeEngine:
    """Stands in for the slicer: records each job and writes the G-code in `gcode_by_plate` as
    the job's output file, for the objects in `objects`."""

    def __init__(self) -> None:
        self.jobs: list[SliceJob] = []
        self.gcode_by_plate = {1: gcode_text()}
        self.objects = ONE_CUBE
        self.skipped: tuple[int, ...] = ()
        self.failure: str | None = None
        self.time_limits: list[float | None] = []        # what each run was given
        self.slice_seconds = 0.0                         # how long a slice takes

    def slice(self, job: SliceJob, timeout_seconds: float | None = None) -> dict:
        self.jobs.append(job)
        self.time_limits.append(timeout_seconds)
        time.sleep(self.slice_seconds)
        if self.failure:
            raise EngineError(self.failure)
        write_project(job.work_dir / job.output_name, objects=self.objects, gcode_by_plate=self.gcode_by_plate,
                      skipped=self.skipped)
        return {"return_code": 0}

    def mesh_info(self, model: Path, work_dir: Path, timeout_seconds: float | None = None) -> list[dict]:
        self.time_limits.append(timeout_seconds)
        return [{"size_mm": {"x": 20.0, "y": 20.0, "z": 20.0}}]


@pytest.fixture
def setup(tmp_path):
    files = tmp_path / "files"
    work = tmp_path / "work"
    files.mkdir()
    work.mkdir()
    (files / "cube.stl").write_text("solid cube\nendsolid cube\n", encoding="ascii")
    engine = FakeEngine()
    tools = SlicerTools(PresetLibrary(write_profiles(tmp_path / "profiles")), engine,
                        FileStore(files, max_input_bytes=1024 * 1024), work)
    return tools, engine, files, work


# --- slice_model: models ------------------------------------------------------------------------------

def test_slicing_a_model_returns_the_file_and_its_verification(setup):
    tools, engine, files, _ = setup
    result = tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    assert result["path"] == result["filename"] == "cube.gcode.3mf"
    assert result["plate"] == 1
    assert (files / "cube.gcode.3mf").stat().st_size == result["bytes"]
    assert len(result["sha256"]) == 64
    summary = result["verification"]
    assert summary["passed"] is True and summary["failures"] == []
    assert summary["objects_expected"] == ["cube.stl"]
    assert summary["printer_model"] == "Test Printer"
    assert summary["nozzle_temperature_at_start_c"] == 220 and summary["bed_temperature_at_start_c"] == 55


def test_the_slicer_is_given_resolved_presets_never_the_shipped_files(setup):
    tools, engine, _, _ = setup
    seen = {}

    def capture(job: SliceJob, timeout_seconds: float | None = None) -> dict:
        seen["printer"], seen["process"] = (json.loads(path.read_text(encoding="utf-8")) for path in job.settings_files)
        (seen["filament"],) = (json.loads(path.read_text(encoding="utf-8")) for path in job.filament_files)
        return FakeEngine.slice(engine, job)

    engine.slice = capture
    tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    assert seen["printer"]["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]      # inherited
    assert seen["printer"]["machine_start_gcode"].startswith("; start of Test Printer")  # included
    assert seen["filament"]["filament_density"] == ["1.26"]                               # inherited
    assert seen["process"]["layer_height"] == "0.2"
    assert all("inherits" not in preset and "include" not in preset for preset in seen.values())


def test_the_slicer_command_line_for_models(setup):
    tools, engine, files, work = setup
    tools.slice_model(["cube.stl"], orient=True, output_name="part-a.gcode.3mf", **MODEL_REQUEST)
    arguments = engine.jobs[0].arguments()
    job_dir = engine.jobs[0].work_dir
    assert job_dir.parent == work
    assert arguments[:2] == ["--debug", "2"]
    assert arguments[arguments.index("--load-settings") + 1] == f"{job_dir / 'printer.json'};{job_dir / 'process.json'}"
    assert arguments[arguments.index("--load-filaments") + 1] == str(job_dir / "filament.json")
    assert arguments[arguments.index("--curr-bed-type") + 1] == BED_TYPE
    assert arguments[arguments.index("--arrange") + 1] == "1"
    assert arguments[arguments.index("--orient") + 1] == "1"
    assert arguments[arguments.index("--slice") + 1] == "0"
    assert arguments[arguments.index("--outputdir") + 1] == str(job_dir)
    assert arguments[arguments.index("--export-3mf") + 1] == "part-a.gcode.3mf"
    assert arguments[-1] == str((files / "cube.stl").resolve())
    assert "--skip-objects" not in arguments


def test_a_slice_that_fails_verification_is_an_error_and_writes_no_file(setup):
    tools, engine, files, work = setup
    # The slicer "succeeds" with its default bed: what an unresolved printer preset produces.
    engine.gcode_by_plate = {1: gcode_text(printable_area="0x0,200x0,200x200,0x200", objects={15: (90.0, 90.0, 20.0)})}
    with pytest.raises(ToolError) as refusal:
        tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    message = str(refusal.value)
    assert message.startswith("the slice failed verification and no file was written")
    detail = json.loads(message.split(": ", 1)[1])
    assert any("printable area" in failure for failure in detail["failures"])
    assert detail["verification"]["passed"] is False
    assert sorted(path.name for path in files.iterdir()) == ["cube.stl"]
    assert list(work.iterdir()) == []                              # the scratch folder is gone too


@pytest.mark.parametrize("sliced, reason", [
    (dict(nozzle=200), "nozzle is at 200"),
    (dict(bed=35), "bed is at 35"),
    (dict(weight_g=0.0), "filament weight of zero"),
    (dict(printer_model="Other Printer"), "printer model"),
    (dict(objects={15: (2.0, 2.0, 10.0)}), "excluded area"),
])
def test_each_wrong_result_is_refused_with_its_reason(setup, sliced, reason):
    tools, engine, files, _ = setup
    engine.gcode_by_plate = {1: gcode_text(**sliced)}
    with pytest.raises(ToolError, match=reason):
        tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    assert not (files / "cube.gcode.3mf").exists()


def test_a_part_the_slicer_dropped_is_refused(setup):
    tools, engine, files, _ = setup
    (files / "clip.stl").write_text("solid clip\nendsolid clip\n", encoding="ascii")
    with pytest.raises(ToolError, match="the models hold 2 objects, the sliced plate prints 1"):
        tools.slice_model(["cube.stl", "clip.stl"], **MODEL_REQUEST)


def test_models_that_need_a_second_plate_are_refused(setup):
    tools, engine, _, _ = setup
    engine.gcode_by_plate = {1: gcode_text(), 2: gcode_text()}
    engine.objects = [*ONE_CUBE, (4, "clip.stl", 26, 2, 60.0, 60.0)]
    with pytest.raises(ToolError, match="needed 2 plates"):
        tools.slice_model(["cube.stl"], **MODEL_REQUEST)


def test_a_slicer_failure_is_reported_with_its_reason_and_writes_no_file(setup):
    tools, engine, files, _ = setup
    engine.failure = "the slicer failed: Some objects are located over the boundary of the heated bed."
    with pytest.raises(ToolError, match="over the boundary of the heated bed"):
        tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    assert not (files / "cube.gcode.3mf").exists()


@pytest.mark.parametrize("missing", ["printer", "process", "filament", "bed_type"])
def test_slicing_models_needs_every_preset_and_the_bed_type(setup, missing):
    tools, engine, _, _ = setup
    with pytest.raises(ToolError, match="needs printer, process, filament and bed_type"):
        tools.slice_model(["cube.stl"], **{**MODEL_REQUEST, missing: ""})
    assert engine.jobs == []


def test_an_unknown_bed_type_or_preset_is_refused_before_the_slicer_runs(setup):
    tools, engine, _, _ = setup
    with pytest.raises(ToolError, match="bed_type must be one of"):
        tools.slice_model(["cube.stl"], **{**MODEL_REQUEST, "bed_type": "Glass"})
    with pytest.raises(ToolError, match="no printer preset named"):
        tools.slice_model(["cube.stl"], **{**MODEL_REQUEST, "printer": "No Such Printer"})
    assert engine.jobs == []


def test_a_preset_made_for_another_printer_is_refused(tmp_path, setup):
    tools, engine, files, work = setup
    profiles = tmp_path / "profiles"
    other = json.loads((profiles / "BBL" / "filament" / f"{FILAMENT}.json").read_text(encoding="utf-8"))
    other.update(name="Other PLA @Other Printer", compatible_printers=["Other Printer 0.4 nozzle"])
    (profiles / "BBL" / "filament" / "other.json").write_text(json.dumps(other), encoding="utf-8")
    index = json.loads((profiles / "BBL.json").read_text(encoding="utf-8"))
    index["filament_list"].append({"name": other["name"], "sub_path": "filament/other.json"})
    (profiles / "BBL.json").write_text(json.dumps(index), encoding="utf-8")
    fresh = SlicerTools(PresetLibrary(profiles), engine, FileStore(files, max_input_bytes=1024 * 1024), work)
    with pytest.raises(ToolError, match="is not made for printer"):
        fresh.slice_model(["cube.stl"], **{**MODEL_REQUEST, "filament": other["name"]})
    assert engine.jobs == []
    assert [preset["name"] for preset in fresh.list_presets("filament", printer=PRINTER)["presets"]] == [FILAMENT]
    assert fresh.list_presets("filament")["count"] == 2


# --- slice_model: a project -------------------------------------------------------------------------

@pytest.fixture
def project_setup(setup):
    tools, engine, files, _ = setup
    write_project(files / "parts.3mf")
    engine.objects = [(2, "bracket.stl", 47, 1, 118.0, 124.0), (4, "clip.stl", 58, 1, 123.0, 112.0)]
    engine.gcode_by_plate = {1: gcode_text(objects={47: (118.0, 124.0, 20.0), 58: (123.0, 112.0, 10.0)})}
    return tools, engine, files


def test_a_project_plate_is_sliced_with_the_settings_it_carries(project_setup):
    tools, engine, files = project_setup
    result = tools.slice_model(["parts.3mf"], plate=1)
    assert result["path"] == "parts.gcode.3mf" and result["plate"] == 1
    assert result["verification"]["objects_expected"] == ["bracket.stl", "clip.stl"]
    job = engine.jobs[0]
    assert job.settings_files == [] and job.filament_files == [] and job.bed_type == ""
    arguments = job.arguments()
    assert arguments[arguments.index("--slice") + 1] == "1"
    assert "--arrange" not in arguments and "--orient" not in arguments and "--load-settings" not in arguments
    assert arguments[-1] == str((files / "parts.3mf").resolve())


def test_only_objects_skips_the_other_objects_of_the_plate(project_setup):
    tools, engine, _ = project_setup
    engine.skipped = (47,)
    engine.gcode_by_plate = {1: gcode_text(objects={58: (123.0, 112.0, 10.0)})}
    result = tools.slice_model(["parts.3mf"], plate=1, only_objects=["clip.stl"])
    arguments = engine.jobs[0].arguments()
    assert arguments[arguments.index("--skip-objects") + 1] == "47"
    assert result["verification"]["objects_expected"] == ["clip.stl"]


def test_a_project_object_missing_from_the_gcode_is_refused(project_setup):
    tools, engine, files = project_setup
    engine.gcode_by_plate = {1: gcode_text(objects={47: (118.0, 124.0, 20.0)})}      # clip.stl was dropped
    with pytest.raises(ToolError, match="objects missing from the G-code"):
        tools.slice_model(["parts.3mf"], plate=1)
    assert not (files / "parts.gcode.3mf").exists()


def test_a_project_is_checked_against_its_own_settings(project_setup):
    tools, engine, _ = project_setup
    engine.gcode_by_plate = {1: gcode_text(objects={47: (118.0, 124.0, 20.0), 58: (123.0, 112.0, 10.0)}, bed=35)}
    with pytest.raises(ToolError, match="bed is at 35"):
        tools.slice_model(["parts.3mf"], plate=1)


@pytest.mark.parametrize("arguments, message", [
    (dict(plate=3), r"plate must be one of the project's plates: \[1, 2\]"),
    (dict(plate=0), "plate must be one of"),
    (dict(plate=True), "plate must be one of"),
    (dict(plate=1, only_objects=["lid.stl"]), "plate 1 has no object named"),
    (dict(plate=1, bed_type=BED_TYPE), "sliced with the settings it carries"),
])
def test_a_bad_project_request_is_refused_before_the_slicer_runs(project_setup, arguments, message):
    tools, engine, _ = project_setup
    with pytest.raises(ToolError, match=message):
        tools.slice_model(["parts.3mf"], **arguments)
    assert engine.jobs == []


def test_a_project_can_be_held_to_a_printer_preset(project_setup):
    # A project that declares a bed larger than the real printer's passes against its own settings.
    # Given `printer`, its printable area, height and model are what the slice is held to instead.
    tools, engine, files = project_setup
    large = {**PROJECT_SETTINGS, "printable_area": ["0x0", "400x0", "400x400", "0x400"]}
    write_project(files / "large.3mf", settings=large)
    objects = {47: (300.0, 300.0, 20.0), 58: (123.0, 112.0, 10.0)}
    engine.gcode_by_plate = {1: gcode_text(printable_area="0x0,400x0,400x400,0x400", objects=objects)}
    assert tools.slice_model(["large.3mf"], plate=1)["verification"]["passed"] is True
    with pytest.raises(ToolError, match="printable area") as refused:
        tools.slice_model(["large.3mf"], plate=1, printer=PRINTER, output_name="held.gcode.3mf")
    assert "the G-code was made for a printable area of" in str(refused.value)
    assert not (files / "held.gcode.3mf").exists()
    assert engine.jobs[-1].settings_files == []                   # the project's own settings slice it


def test_slice_model_says_a_project_is_verified_against_its_own_settings_unless_printer_is_given():
    doc = " ".join(SlicerTools.slice_model.__doc__.split())
    assert "verified against the settings it carries" in doc and "`printer`" in doc


def test_only_objects_is_refused_for_models(setup):
    tools, _, _, _ = setup
    with pytest.raises(ToolError, match="only_objects selects objects of a project plate"):
        tools.slice_model(["cube.stl"], only_objects=["cube.stl"], **MODEL_REQUEST)


# --- one deadline for the whole call -------------------------------------------------------------------

def _budget_tools(setup, monkeypatch, call_seconds: float) -> SlicerTools:
    tools, engine, files, work = setup
    monkeypatch.setattr(tools_module, "MIN_RUN_SECONDS", 0.05)
    return SlicerTools(tools._library, engine, tools._files, work, call_seconds=call_seconds)


def test_every_slicer_run_gets_what_is_left_of_the_calls_budget(setup, monkeypatch):
    # The gateway gives a whole tool call 900 seconds (plugin.yaml); the server must finish inside
    # that, so each run of the slicer gets the time left, not a fresh budget of its own.
    _, engine, _, _ = setup
    tools = _budget_tools(setup, monkeypatch, call_seconds=100)
    tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    assert len(engine.time_limits) == 2 and all(limit is not None for limit in engine.time_limits)
    assert 0 < engine.time_limits[1] <= engine.time_limits[0] <= 100


def test_a_call_that_waits_behind_another_job_for_its_whole_budget_is_refused(setup, monkeypatch):
    _, engine, files, _ = setup
    tools = _budget_tools(setup, monkeypatch, call_seconds=0.5)
    tools._one_job.acquire()                                   # another call's slice is running
    try:
        started = time.monotonic()
        with pytest.raises(ToolError, match="another job held the slicer"):
            tools.slice_model(["cube.stl"], **MODEL_REQUEST)
        assert time.monotonic() - started < 5
    finally:
        tools._one_job.release()
    assert engine.jobs == [] and not (files / "cube.gcode.3mf").exists()


def test_a_slice_that_ends_after_the_calls_deadline_is_not_written(setup, monkeypatch):
    # The gateway has given up on the call by then: a file written now would surprise a retry.
    _, engine, files, _ = setup
    tools = _budget_tools(setup, monkeypatch, call_seconds=0.6)
    engine.slice_seconds = 0.8
    with pytest.raises(ToolError, match="after this call's .* second budget"):
        tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    assert not (files / "cube.gcode.3mf").exists()


def test_a_call_whose_budget_is_used_up_runs_no_slicer(setup, monkeypatch):
    _, engine, _, _ = setup
    tools = _budget_tools(setup, monkeypatch, call_seconds=0.5)
    monkeypatch.setattr(tools_module, "MIN_RUN_SECONDS", 1.0)
    with pytest.raises(ToolError, match="budget is used up"):
        tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    assert engine.jobs == []


def test_the_call_budget_ends_inside_the_gateways_timeout():
    config = load_config({})
    assert config.timeout_seconds <= config.call_seconds < 900


# --- the shared folder must take writes ---------------------------------------------------------------

def test_a_shared_folder_the_server_cannot_write_is_named_with_the_fix_before_slicing(setup, monkeypatch):
    tools, engine, files, _ = setup
    monkeypatch.setattr(tools._files, "writable_problem",
                        lambda: "the shared files folder /files is not writable (Permission denied)")
    with pytest.raises(ToolError) as refused:
        tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    message = str(refused.value)
    assert "<DATA_PATH>/bambu-printer" in message and "chown 1000:1000" in message
    assert engine.jobs == []


def test_the_file_store_reports_a_folder_that_takes_no_writes(tmp_path):
    assert FileStore(tmp_path, 1).writable_problem() is None
    problem = FileStore(tmp_path / "missing", 1).writable_problem()
    assert problem and "missing" in problem and "not writable" in problem


def test_the_server_logs_the_folder_problem_at_start():
    server = (SERVICE / "server.py").read_text(encoding="utf-8")
    assert "writable_problem()" in server[:server.index("@mcp.custom_route")]


# --- files ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["../cube.stl", "/etc/passwd.stl", "sub/../../cube.stl", "", "."])
def test_a_path_outside_the_shared_folder_is_refused(setup, path):
    tools, engine, _, _ = setup
    with pytest.raises(ToolError, match="shared files folder"):
        tools.slice_model([path], **MODEL_REQUEST)
    with pytest.raises(ToolError, match="shared files folder"):
        tools.inspect_model(path)
    assert engine.jobs == []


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
    (files / "notes.txt").write_text("hello", encoding="ascii")
    with pytest.raises(ToolError, match="more than the 1048576 allowed"):
        tools.inspect_model("huge.stl")
    with pytest.raises(ToolError, match="is not one of"):
        tools.inspect_model("notes.txt")
    with pytest.raises(ToolError, match="does not exist"):
        tools.inspect_model("gone.stl")


@pytest.mark.parametrize("count", [0, 33])
def test_the_number_of_model_files_is_limited(setup, count):
    tools, _, _, _ = setup
    with pytest.raises(ToolError, match="1 to 32 paths"):
        tools.slice_model(["cube.stl"] * count, **MODEL_REQUEST)


@pytest.mark.parametrize("name", ["../out.gcode.3mf", "sub/out.gcode.3mf", "out.3mf", "out.gcode", ".hidden.gcode.3mf",
                                  "a" * 120 + ".gcode.3mf", "out;rm.gcode.3mf"])
def test_an_output_name_the_printer_plugin_would_refuse_is_refused(setup, name):
    tools, engine, _, _ = setup
    with pytest.raises(ToolError, match="output name must be a plain file name"):
        tools.slice_model(["cube.stl"], output_name=name, **MODEL_REQUEST)
    assert engine.jobs == []


def test_the_default_output_name_follows_the_first_model():
    assert default_output_name(Path("bracket v2.stl")) == "bracket v2.gcode.3mf"
    assert default_output_name(Path("parts.gcode.3mf")) == "parts.gcode.3mf"
    assert default_output_name(Path("part#1.STL")) == "part_1.gcode.3mf"
    assert default_output_name(Path("_.stl")) == "m_.gcode.3mf"
    assert len(default_output_name(Path("a" * 300 + ".stl"))) == 120


def test_a_sliced_file_is_readable_by_the_other_users_of_the_shared_folder(setup):
    # The agent and the printer plugin read the folder as other users than the slicer's.
    tools, _, files, _ = setup
    tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    assert stat.S_IMODE((files / "cube.gcode.3mf").stat().st_mode) & 0o044 == 0o044


def test_an_existing_sliced_file_is_replaced_whole(setup):
    tools, _, files, _ = setup
    (files / "cube.gcode.3mf").write_bytes(b"an older slice")
    result = tools.slice_model(["cube.stl"], **MODEL_REQUEST)
    assert zipfile.is_zipfile(files / "cube.gcode.3mf")
    assert result["bytes"] == (files / "cube.gcode.3mf").stat().st_size
    assert [path.name for path in files.iterdir() if path.name.startswith(".slicing-")] == []


def test_the_file_store_names_what_it_refuses(tmp_path):
    store = FileStore(tmp_path, max_input_bytes=10)
    with pytest.raises(FileError, match="a file path is required"):
        store.input_file("   ")
    with pytest.raises(FileError, match="a file path is required"):
        store.input_file(None)


# --- inspect_model, list_presets, verify_sliced_file --------------------------------------------------

def test_inspect_reports_the_slicers_measurement_and_a_projects_content(setup):
    tools, _, files, _ = setup
    report = tools.inspect_model("cube.stl")
    assert report["kind"] == "model" and report["path"] == "cube.stl"
    assert report["meshes"] == [{"size_mm": {"x": 20.0, "y": 20.0, "z": 20.0}}]
    write_project(files / "parts.3mf")
    report = tools.inspect_model("parts.3mf")
    assert report["kind"] == "project" and [plate["plate"] for plate in report["plates"]] == [1, 2]
    assert report["settings"]["printer_model"] == "Test Printer"


def test_list_presets_summarises_each_kind(setup):
    tools, _, _, _ = setup
    printers = tools.list_presets("printer")
    assert printers["count"] == 1 and printers["vendors"] == ["BBL"]
    assert printers["presets"][0] == {
        "name": PRINTER, "printer_model": "Test Printer", "nozzle_diameter": ["0.4"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "250",
        "bed_exclude_area": ["0x0", "18x0", "18x28", "0x28"],
        "extruder_variants": ["Direct Drive Standard", "Direct Drive High Flow"]}
    assert BED_TYPE in printers["bed_types"]
    assert tools.list_presets("process", printer=PRINTER)["presets"][0]["layer_height"] == "0.2"
    assert tools.list_presets("filament", search="pla")["presets"][0]["filament_density"] == ["1.26"]
    assert tools.list_presets("filament", search="petg")["count"] == 0


def test_list_presets_refuses_an_unknown_kind_printer_or_vendor(setup):
    tools, _, _, _ = setup
    with pytest.raises(ToolError, match="kind must be one of"):
        tools.list_presets("nozzle")
    with pytest.raises(ToolError, match="no printer preset named"):
        tools.list_presets("filament", printer="No Such Printer")
    with pytest.raises(ToolError, match="no vendor named"):
        tools.list_presets("printer", vendor="Nobody")


def test_verify_reports_a_good_file_and_a_bad_one_without_raising(setup):
    tools, _, files, _ = setup
    write_project(files / "good.gcode.3mf", objects=ONE_CUBE, gcode_by_plate={1: gcode_text()})
    write_project(files / "bad.gcode.3mf", objects=ONE_CUBE, gcode_by_plate={1: gcode_text(nozzle=180)})
    good = tools.verify_sliced_file("good.gcode.3mf")
    assert good["plate"] == 1 and good["verification"]["passed"] is True
    bad = tools.verify_sliced_file("bad.gcode.3mf")["verification"]
    assert bad["passed"] is False and "nozzle is at 180" in " | ".join(bad["failures"])


def test_verify_can_hold_a_file_to_a_printer_preset(setup):
    tools, _, files, _ = setup
    small = {**PROJECT_SETTINGS, "printable_area": ["0x0", "180x0", "180x180", "0x180"]}
    text = gcode_text(printable_area="0x0,180x0,180x180,0x180", objects={15: (80.0, 80.0, 20.0)})
    write_project(files / "small.gcode.3mf", objects=ONE_CUBE, settings=small, gcode_by_plate={1: text})
    assert tools.verify_sliced_file("small.gcode.3mf")["verification"]["passed"] is True
    held = tools.verify_sliced_file("small.gcode.3mf", printer=PRINTER)["verification"]
    assert held["passed"] is False and "printable area" in " | ".join(held["failures"])


def test_verify_needs_a_sliced_file_and_a_plate_it_holds(setup):
    tools, _, files, _ = setup
    write_project(files / "unsliced.gcode.3mf")
    write_project(files / "two.gcode.3mf", gcode_by_plate={1: gcode_text(), 2: gcode_text()})
    with pytest.raises(ToolError, match="holds no G-code"):
        tools.verify_sliced_file("unsliced.gcode.3mf")
    with pytest.raises(ToolError, match=r"plate must be one of the sliced plates: \[1, 2\]"):
        tools.verify_sliced_file("two.gcode.3mf")
    with pytest.raises(ToolError, match="is not one of .gcode.3mf"):
        tools.verify_sliced_file("cube.stl")


# --- the slicer process -------------------------------------------------------------------------------

def _script_engine(tmp_path, script: str, timeout_seconds: int = 30) -> SlicerEngine:
    """An engine whose "slicer" is a Python script, to exercise the real process handling."""
    program = tmp_path / "fake_slicer.py"
    program.write_text(script, encoding="utf-8")
    engine = SlicerEngine(Path(sys.executable), timeout_seconds)
    run = engine._run
    engine._run = lambda arguments, work_dir, timeout_seconds=None: run([str(program), *arguments], work_dir,
                                                                          timeout_seconds)
    return engine


def _job(tmp_path) -> SliceJob:
    work = tmp_path / "job"
    work.mkdir()
    return SliceJob(inputs=[tmp_path / "cube.stl"], work_dir=work, output_name="out.gcode.3mf", plate=0)


def test_the_engine_reports_the_slicers_own_reason(tmp_path):
    script = ("import json, sys\n"
              "out = sys.argv[sys.argv.index('--outputdir') + 1]\n"
              "json.dump({'return_code': -52, 'error_string': 'Some objects are located over the boundary.'},"
              " open(out + '/result.json', 'w'))\n"
              "print('log line before the failure')\nsys.exit(204)\n")
    with pytest.raises(EngineError) as failure:
        _script_engine(tmp_path, script).slice(_job(tmp_path))
    assert "Some objects are located over the boundary." in str(failure.value)
    assert "log line before the failure" in str(failure.value)


def test_the_engine_refuses_a_success_that_wrote_no_file(tmp_path):
    with pytest.raises(EngineError, match="reported success but wrote no out.gcode.3mf"):
        _script_engine(tmp_path, "print('done')\n").slice(_job(tmp_path))


def test_the_engine_stops_a_slicer_that_runs_out_of_time(tmp_path):
    with pytest.raises(EngineError, match="did not finish within 1 seconds"):
        _script_engine(tmp_path, "import time\ntime.sleep(60)\n", timeout_seconds=1).slice(_job(tmp_path))


def test_a_run_is_given_the_lower_of_its_own_ceiling_and_the_time_left(tmp_path):
    with pytest.raises(EngineError, match="did not finish within 1 seconds"):
        _script_engine(tmp_path, "import time\ntime.sleep(60)\n", timeout_seconds=30).slice(_job(tmp_path),
                                                                                            timeout_seconds=1)


def test_a_process_that_escapes_the_time_limit_holding_the_slicers_output_cannot_wedge_the_engine(tmp_path):
    pid_file = tmp_path / "escaped.pid"
    script = ("import subprocess, sys, time\n"
              "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
              f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
              "time.sleep(60)\n")
    started = time.monotonic()
    try:
        with pytest.raises(EngineError, match="did not finish within 1 seconds"):
            _script_engine(tmp_path, script, timeout_seconds=1).slice(_job(tmp_path))
        elapsed = time.monotonic() - started
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGTERM)
            except OSError:
                pass
    assert elapsed < 1 + engine_module.POST_KILL_GRACE_SECONDS + 10, elapsed


def test_the_engine_reports_a_slicer_that_cannot_be_started(tmp_path):
    with pytest.raises(EngineError, match="cannot be started"):
        SlicerEngine(tmp_path / "no-such-binary", 5).mesh_info(tmp_path / "cube.stl", tmp_path)


def test_the_slicer_sees_no_variable_of_the_servers_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_SERVER_SETTING", "private")
    script = ("import json, os, sys\n"
              "out = sys.argv[sys.argv.index('--outputdir') + 1]\n"
              "json.dump(sorted(os.environ), open(out + '/out.gcode.3mf', 'w'))\n")
    job = _job(tmp_path)
    _script_engine(tmp_path, script).slice(job)
    seen = set(json.loads((job.work_dir / "out.gcode.3mf").read_text(encoding="utf-8")))
    assert "SOME_SERVER_SETTING" not in seen
    assert {"HOME", "LC_ALL", "LD_LIBRARY_PATH", "PATH"} <= seen


def test_mesh_info_is_parsed_per_object():
    output = ("[2026] [warning] cli mode\n[parts.3mf]\nsize_x = 20.000000\nsize_y = 20.000000\nsize_z = 10.000000\n"
              "min_x = -10.000000\nmin_y = -10.000000\nmin_z = 0.000000\nmax_x = 10.000000\nmax_y = 10.000000\n"
              "max_z = 10.000000\nnumber_of_facets = 12\nmanifold = yes\nnumber_of_parts =  1\nvolume = 4000.000244\n"
              "[parts.3mf]\nsize_x = 5.000000\nsize_y = 5.000000\nsize_z = 5.000000\nmin_x = 0.000000\n"
              "min_y = 0.000000\nmin_z = 0.000000\nmax_x = 5.000000\nmax_y = 5.000000\nmax_z = 5.000000\n"
              "number_of_facets = 12\nmanifold = no\nnumber_of_parts =  2\nvolume = 125.000000\ntrailing log line\n")
    meshes = engine_module.parse_mesh_info(output)
    assert [mesh["size_mm"] for mesh in meshes] == [{"x": 20.0, "y": 20.0, "z": 10.0}, {"x": 5.0, "y": 5.0, "z": 5.0}]
    assert [(mesh["manifold"], mesh["parts"], mesh["facets"]) for mesh in meshes] == [(True, 1, 12), (False, 2, 12)]
    assert meshes[0]["volume_mm3"] == 4000.000244
    assert engine_module.parse_mesh_info("no sections here\n") == []


# --- configuration and the tool list ------------------------------------------------------------------

def test_the_defaults_are_the_images_paths_and_limits():
    config = load_config({})
    assert config.files_dir == Path("/files") and config.work_dir == Path("/tmp")
    assert config.binary == Path("/opt/bambustudio/bin/bambu-studio")
    assert config.profiles_dir == Path("/opt/bambustudio/resources/profiles")
    assert config.timeout_seconds == 600 and config.max_input_bytes == 256 * 1024 * 1024


@pytest.mark.parametrize("value", ["0", "-5", "ten", "1.5"])
def test_a_limit_must_be_a_positive_whole_number(value):
    with pytest.raises(ConfigError, match="SLICER_TIMEOUT_SECONDS"):
        load_config({"SLICER_TIMEOUT_SECONDS": value})


def test_the_server_registers_exactly_the_documented_tools():
    assert TOOL_NAMES == ("inspect_model", "list_presets", "slice_model", "verify_sliced_file")
    assert all(callable(getattr(SlicerTools, name)) and getattr(SlicerTools, name).__doc__ for name in TOOL_NAMES)
    # server.py marks every tool but the one that writes a file as read-only.
    tree = ast.parse((SERVICE / "server.py").read_text(encoding="utf-8"))
    writing = next(ast.literal_eval(node.value) for node in tree.body
                   if isinstance(node, ast.Assign) and node.targets[0].id == "WRITING_TOOLS")
    assert writing == {"slice_model"}
