"""Every bambu-printer-mcp tool: what it refuses at the boundary, what it sends, and that a
mutating tool answers with what the printer reported afterwards (or fails, with a timeout that
says what was awaited). The printer is `SimulatedPrinter` (tests/bambu_printer_fakes.py) behind
the real session logic; no network and no real printer.
"""
from __future__ import annotations

import ast
import base64
import copy
import sys
import threading
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "services" / "bambu-printer-mcp"
sys.path.insert(0, str(SERVICE))

from bambu_printer import link as link_module  # noqa: E402
from bambu_printer import tools as tools_module  # noqa: E402
from bambu_printer.config import ConfigError, load_config  # noqa: E402
from bambu_printer.tools import ToolError  # noqa: E402

from bambu_printer_fakes import ACCESS_CODE, IDLE_STATE, JPEG, SERIAL, SimulatedPrinter  # noqa: E402


class OfflineLink:
    """The link's surface with the real session and no sockets: files and the camera are in memory."""

    def __init__(self, simulated: SimulatedPrinter) -> None:
        self.session = link_module.PrinterSession(self._publish)
        self._simulated = simulated
        self.files: dict[str, bytes] = {"old-part.3mf": b"x" * 10}
        self.store_uploads = True
        self.session.mark_connected()
        self.session.handle_message({"print": copy.deepcopy(IDLE_STATE)})

    def _publish(self, request: dict) -> None:
        for report in self._simulated.answer(request):
            self.session.handle_message(report)

    def connection(self) -> dict:
        return {"connected": True, "detail": "", "serial": SERIAL, "certificate_sha256": "ab" * 32}

    def list_files(self, directory: str) -> list[dict]:
        return [{"name": name, "size": len(content), "directory": False} for name, content in self.files.items()]

    def upload_file(self, name: str, stream) -> None:
        if self.store_uploads:
            self.files[name] = stream.read()

    def capture_frame(self) -> bytes:
        return JPEG


def _site(tmp_path, **site) -> dict:
    files = tmp_path / "files"
    files.mkdir(exist_ok=True)
    return {"BAMBU_HOST": "192.0.2.10", "BAMBU_MODEL": "P1S", "BAMBU_SERIAL": SERIAL,
            "BAMBU_STATE_DIR": str(tmp_path), "BAMBU_FILES_DIR": str(files), **site}


@pytest.fixture
def simulated():
    return SimulatedPrinter()


@pytest.fixture
def link(simulated):
    return OfflineLink(simulated)


@pytest.fixture
def tools(tmp_path, link):
    return tools_module.PrinterTools(load_config(_site(tmp_path), ACCESS_CODE), link, confirm_timeout=0.3)


def _printing(simulated, link, state="RUNNING"):
    simulated.state["gcode_state"] = state
    link.session.handle_message({"print": {"command": "push_status", "gcode_state": state}})


# --- the tool list ----------------------------------------------------------------------------------

READ_ONLY = {"get_status", "get_full_state", "get_ams", "get_firmware", "list_files", "get_camera_frame"}
MUTATING = {"upload_file", "start_print", "pause_print", "resume_print", "stop_print",
            "set_nozzle_temperature", "set_bed_temperature", "set_fan_speed", "set_speed_level",
            "set_chamber_light", "home_axes", "jog_axis", "load_filament", "unload_filament",
            "ams_control", "set_ams_filament", "send_gcode"}


def test_every_tool_is_either_read_only_or_mutating():
    assert set(tools_module.READ_ONLY_TOOLS) == READ_ONLY
    assert set(tools_module.MUTATING_TOOLS) == MUTATING
    assert not READ_ONLY & MUTATING
    methods = {name for name in vars(tools_module.PrinterTools) if not name.startswith("_")}
    assert methods == READ_ONLY | MUTATING


def test_raw_gcode_is_one_tool_with_a_name_that_says_so():
    assert [name for name in MUTATING if "gcode" in name] == ["send_gcode"]


def test_the_operator_can_offer_a_subset_of_the_tools():
    assert tools_module.enabled_tools(()) == tools_module.ALL_TOOLS
    monitoring = tools_module.enabled_tools(tuple(sorted(READ_ONLY)))
    assert monitoring == tools_module.READ_ONLY_TOOLS
    without_gcode = tools_module.enabled_tools(tuple(name for name in tools_module.ALL_TOOLS if name != "send_gcode"))
    assert "send_gcode" not in without_gcode and len(without_gcode) == len(tools_module.ALL_TOOLS) - 1
    with pytest.raises(ConfigError, match="send_gcod"):
        tools_module.enabled_tools(("get_status", "send_gcod"))


def test_the_server_registers_the_enabled_tools_and_reads_the_access_code_from_its_file():
    # Read from source: the MCP SDK is not a test dependency.
    # (tests/test_bambu_printer_mcp_server.py runs the registration itself where the SDK is installed.)
    source = (SERVICE / "server.py").read_text(encoding="utf-8")
    assert "mcp_tools.register(mcp, tools, enabled_tools(config.allowed_tools))" in source
    assert 'read_secret("BAMBU_ACCESS_CODE")' in source
    registration = (SERVICE / "bambu_printer" / "mcp_tools.py").read_text(encoding="utf-8")
    names = {node.id for node in ast.walk(ast.parse(registration)) if isinstance(node, ast.Name)}
    assert {"READ_ONLY_TOOLS", "in_worker_thread"} <= names


# --- reads ------------------------------------------------------------------------------------------

def test_status_gives_state_temperatures_progress_and_errors(tools, link):
    link.session.handle_message({"print": {"command": "push_status", "gcode_state": "RUNNING", "mc_percent": 42,
                                           "mc_remaining_time": 17, "layer_num": 3, "total_layer_num": 9,
                                           "nozzle_temper": 219.4, "nozzle_target_temper": 220.0,
                                           "hms": [{"attr": 0x03000100, "code": 0x00010004}]}})
    status = tools.get_status()
    assert status["connection"]["connected"] is True
    assert status["state"] == "RUNNING"
    assert status["progress"] == {"percent": 42, "remaining_minutes": 17, "layer": 3, "total_layers": 9,
                                  "file": "", "task": ""}
    assert status["temperatures"]["nozzle"] == {"current": 219.4, "target": 220.0}
    assert status["temperatures"]["bed"] == {"current": 23.0, "target": 0.0}
    assert status["fans_percent"] == {"part": 0, "aux": 0, "chamber": 0}
    assert status["speed_level"] == "standard"
    assert status["chamber_light"] == "off"
    assert status["errors"]["hms"][0]["code"] == "HMS_0300_0100_0001_0004"
    assert status["limits"] == {"nozzle_max_celsius": 300, "bed_max_celsius": 100}


def test_status_of_a_printer_that_is_off_says_so_instead_of_failing(tmp_path, simulated):
    link = OfflineLink(simulated)
    link.session.mark_disconnected("the printer at 192.0.2.10 is not reachable: timed out")
    link.connection = lambda: {"connected": False, "detail": "the printer at 192.0.2.10 is not reachable: timed out"}
    tools = tools_module.PrinterTools(load_config(_site(tmp_path), ACCESS_CODE), link, confirm_timeout=0.3)
    status = tools.get_status()
    assert status["connection"]["connected"] is False
    assert "not reachable" in status["connection"]["detail"]
    with pytest.raises(link_module.PrinterUnavailable, match="not reachable"):
        tools.set_chamber_light(True)


def test_full_state_is_the_merged_report(tools):
    assert tools.get_full_state()["gcode_state"] == "IDLE"
    assert "vt_tray" in tools.get_full_state()


def test_ams_lists_units_trays_and_the_external_spool(tools):
    ams = tools.get_ams()
    assert ams["loaded_tray"] == "255"
    assert ams["units"][0]["trays"] == [
        {"tray": 0, "empty": True},
        {"tray": 1, "empty": False, "material": "PLA", "color": "000000FF", "remaining_percent": 80,
         "filament_id": "GFA00", "nozzle_min_celsius": 190, "nozzle_max_celsius": 240}]
    assert ams["external_spool"]["empty"] is True


def test_firmware_asks_the_printer_for_its_versions(tools, simulated):
    firmware = tools.get_firmware()
    assert simulated.last("info")["command"] == "get_version"
    assert firmware["modules"][0] == {"name": "ota", "sw_ver": "01.10.00.00", "hw_ver": "", "sn": ""}
    assert firmware["upgrade_state"]["status"] == "IDLE"


def test_firmware_times_out_when_the_printer_does_not_answer(tools, simulated):
    simulated.silent.add("get_version")
    with pytest.raises(link_module.CommandTimeout, match="get_version"):
        tools.get_firmware()


def test_files_are_listed(tools):
    assert tools.list_files() == {"directory": "/", "files": [{"name": "old-part.3mf", "size": 10,
                                                               "directory": False}]}


@pytest.mark.parametrize("directory", ["../etc", "/cache/../..", "a\nb", "/" + "x" * 300])
def test_listing_refuses_a_directory_that_is_not_a_plain_path(tools, directory):
    with pytest.raises(ToolError, match="directory"):
        tools.list_files(directory)


def test_the_camera_frame_is_a_jpeg(tools):
    assert tools.get_camera_frame() == JPEG


# --- upload -----------------------------------------------------------------------------------------

def test_upload_from_the_mounted_folder_is_confirmed_from_the_printers_listing(tools, link, tmp_path):
    (tmp_path / "files" / "bracket.3mf").write_bytes(b"3mf" * 100)
    result = tools.upload_file("bracket.3mf", path="bracket.3mf")
    assert link.files["bracket.3mf"] == b"3mf" * 100
    assert result == {"confirmed": True, "reported": {"name": "bracket.3mf", "size": 300, "directory": False}}


def test_upload_from_base64(tools, link):
    result = tools.upload_file("clip.gcode", content_base64=base64.b64encode(b"G28\n").decode())
    assert link.files["clip.gcode"] == b"G28\n"
    assert result["reported"]["size"] == 4


def test_an_upload_the_printer_does_not_list_afterwards_is_an_error(tools, link):
    link.store_uploads = False
    with pytest.raises(link_module.CommandTimeout, match="does not list"):
        tools.upload_file("clip.gcode", content_base64=base64.b64encode(b"G28\n").decode())


@pytest.mark.parametrize("filename", ["../evil.3mf", "dir/part.3mf", "part.exe", ".3mf", "part.3mf\n", "a" * 200 + ".3mf",
                                      "CON\x00.3mf", "part.3MF.txt"])
def test_upload_refuses_a_file_name_that_is_not_a_plain_print_file(tools, filename):
    with pytest.raises(ToolError, match="file name"):
        tools.upload_file(filename, content_base64="QQ==")


def test_upload_takes_exactly_one_source(tools):
    with pytest.raises(ToolError, match="exactly one"):
        tools.upload_file("part.3mf")
    with pytest.raises(ToolError, match="exactly one"):
        tools.upload_file("part.3mf", path="part.3mf", content_base64="QQ==")


def test_upload_refuses_a_path_outside_the_mounted_folder(tools, tmp_path):
    (tmp_path / "secret.3mf").write_bytes(b"outside")
    for path in ("../secret.3mf", str(tmp_path / "secret.3mf")):
        with pytest.raises(ToolError, match="inside"):
            tools.upload_file("part.3mf", path=path)


def test_upload_refuses_a_path_with_a_nul_byte(tools):
    with pytest.raises(ToolError, match="path must name a file"):
        tools.upload_file("part.3mf", path="part\x00.3mf")


def test_upload_refuses_a_mounted_file_over_the_size_limit_without_reading_it(tools, link, tmp_path, monkeypatch):
    monkeypatch.setattr(tools_module, "MAX_MOUNTED_UPLOAD_BYTES", 10)
    (tmp_path / "files" / "huge.3mf").write_bytes(b"x" * 11)

    def no_reading(*args, **kwargs):
        raise AssertionError("an oversized file must be refused before it is read")

    monkeypatch.setattr(Path, "read_bytes", no_reading)
    monkeypatch.setattr(Path, "open", no_reading)
    with pytest.raises(ToolError, match="too large"):
        tools.upload_file("huge.3mf", path="huge.3mf")
    assert "huge.3mf" not in link.files


def test_a_mounted_file_is_streamed_to_the_printer_not_read_whole(tools, link, tmp_path, monkeypatch):
    (tmp_path / "files" / "bracket.3mf").write_bytes(b"3mf" * 100)

    def no_reading_whole(*args, **kwargs):
        raise AssertionError("a mounted file must be streamed, not read into memory")

    monkeypatch.setattr(Path, "read_bytes", no_reading_whole)
    assert tools.upload_file("bracket.3mf", path="bracket.3mf")["reported"]["size"] == 300
    assert link.files["bracket.3mf"] == b"3mf" * 100


def test_upload_refuses_a_missing_file_bad_base64_and_an_oversized_payload(tools):
    with pytest.raises(ToolError, match="no such file"):
        tools.upload_file("part.3mf", path="absent.3mf")
    with pytest.raises(ToolError, match="base64"):
        tools.upload_file("part.3mf", content_base64="not base64!")
    too_big = base64.b64encode(b"x" * (tools_module.MAX_BASE64_UPLOAD_BYTES + 1)).decode()
    with pytest.raises(ToolError, match="too large"):
        tools.upload_file("part.3mf", content_base64=too_big)


# --- print job --------------------------------------------------------------------------------------

def test_start_print_sends_the_options_and_reports_the_printers_state(tools, simulated):
    result = tools.start_print("old-part.3mf", plate=2, bed_leveling=False, timelapse=True, use_ams=True,
                               ams_mapping=[1, 0])
    body = simulated.last()
    assert body["command"] == "project_file" and body["param"] == "Metadata/plate_2.gcode"
    assert body["url"] == "file:///sdcard/old-part.3mf"
    assert (body["bed_leveling"], body["timelapse"], body["use_ams"], body["ams_mapping"]) == (False, True, True, [1, 0])
    assert result["confirmed"] is True
    assert result["reported"]["state"] == "PREPARE"
    assert result["acknowledgement"]["result"] == "success"


def test_start_print_of_a_gcode_file_uses_the_gcode_command(tools, simulated, link):
    link.files["clip.gcode"] = b"G28\n"
    tools.start_print("clip.gcode")
    assert simulated.last() == {"command": "gcode_file", "param": "/sdcard/clip.gcode",
                                "sequence_id": simulated.last()["sequence_id"]}


def test_start_print_refuses_a_file_that_is_not_on_the_printer(tools):
    with pytest.raises(ToolError, match="not on the printer"):
        tools.start_print("absent.3mf")


def test_start_print_refuses_an_empty_file(tools, simulated, link):
    # An upload that failed at its start can leave an empty file behind.
    link.files["empty.gcode"] = b""
    with pytest.raises(ToolError, match="empty"):
        tools.start_print("empty.gcode")
    assert not simulated.requests


def test_start_print_refuses_while_a_job_is_active(tools, simulated, link):
    _printing(simulated, link)
    with pytest.raises(ToolError, match="RUNNING"):
        tools.start_print("old-part.3mf")


@pytest.mark.parametrize("kwargs, message", [
    ({"plate": 0}, "plate"), ({"plate": 99}, "plate"), ({"plate": True}, "plate"),
    ({"use_ams": True}, "ams_mapping"), ({"use_ams": True, "ams_mapping": []}, "ams_mapping"),
    ({"use_ams": True, "ams_mapping": [0, 99]}, "ams_mapping"),
    ({"use_ams": True, "ams_mapping": [0] * 17}, "ams_mapping"),
    ({"use_ams": True, "ams_mapping": ["0"]}, "ams_mapping"),
    ({"ams_mapping": [0]}, "use_ams"),
    ({"bed_leveling": "yes"}, "bed_leveling"),
])
def test_start_print_refuses_bad_options(tools, kwargs, message):
    with pytest.raises(ToolError, match=message):
        tools.start_print("old-part.3mf", **kwargs)


def test_start_print_times_out_when_the_printer_does_not_start(tools, simulated):
    simulated.no_effect.add("project_file")
    with pytest.raises(link_module.CommandTimeout, match="did not report"):
        tools.start_print("old-part.3mf")


def test_two_parallel_start_prints_send_exactly_one_start(tools, simulated, link, monkeypatch):
    # Both callers would read IDLE at their check: without a per-server lock each starts the
    # print; with it the second one sees the first's effect (PREPARE) and is refused.
    session = link.session
    real_confirm = session.confirm
    gate, release = threading.Event(), threading.Event()
    sent = {"count": 0}

    def gated_confirm(request, effect=None, **kwargs):
        sent["count"] += 1
        if sent["count"] == 1:
            gate.set()               # the first caller is at its send, check passed
            release.wait(timeout=5)  # hold it here until the second caller has run its check
        return real_confirm(request, effect, **kwargs)

    monkeypatch.setattr(session, "confirm", gated_confirm)
    outcomes: dict[str, tuple[str, object]] = {}

    def call(name: str) -> None:
        try:
            outcomes[name] = ("confirmed", tools.start_print("old-part.3mf"))
        except Exception as error:
            outcomes[name] = ("refused", error)

    first = threading.Thread(target=call, args=("first",))
    first.start()
    assert gate.wait(timeout=5), "the first start_print never reached its send"
    second = threading.Thread(target=call, args=("second",))
    second.start()
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)
    kinds = sorted(kind for kind, _ in outcomes.values())
    assert kinds == ["confirmed", "refused"], outcomes
    refused_error = next(value for kind, value in outcomes.values() if kind == "refused")
    assert isinstance(refused_error, ToolError) and "while a job is active" in str(refused_error)
    starts = [request for request in simulated.requests if request.get("print", {}).get("command") == "project_file"]
    assert len(starts) == 1, f"the printer got {len(starts)} start commands"


@pytest.mark.parametrize("tool, needs, command, reported", [
    ("pause_print", "RUNNING", "pause", "PAUSE"),
    ("resume_print", "PAUSE", "resume", "RUNNING"),
    ("stop_print", "RUNNING", "stop", "FAILED"),
])
def test_pause_resume_and_stop_are_confirmed_by_the_reported_state(tools, simulated, link, tool, needs, command,
                                                                   reported):
    _printing(simulated, link, needs)
    result = getattr(tools, tool)()
    assert simulated.last()["command"] == command
    assert result["confirmed"] is True and result["reported"]["state"] == reported


@pytest.mark.parametrize("tool", ["pause_print", "resume_print", "stop_print"])
def test_pause_resume_and_stop_refuse_when_there_is_nothing_to_act_on(tools, simulated, tool):
    with pytest.raises(ToolError, match="IDLE"):
        getattr(tools, tool)()
    assert not simulated.requests


@pytest.mark.parametrize("tool, needs, command", [
    ("pause_print", "RUNNING", "pause"), ("resume_print", "PAUSE", "resume"), ("stop_print", "RUNNING", "stop")])
def test_pause_resume_and_stop_time_out_without_the_new_state(tools, simulated, link, tool, needs, command):
    _printing(simulated, link, needs)
    simulated.no_effect.add(command)
    with pytest.raises(link_module.CommandTimeout, match="did not report"):
        getattr(tools, tool)()


# --- machine control ----------------------------------------------------------------------------------

@pytest.mark.parametrize("tool, field, gcode", [
    ("set_nozzle_temperature", "nozzle", "M104 S215\n"),
    ("set_bed_temperature", "bed", "M140 S60\n"),
])
def test_a_temperature_target_is_confirmed_by_the_reported_target(tools, simulated, tool, field, gcode):
    celsius = 215 if field == "nozzle" else 60
    result = getattr(tools, tool)(celsius)
    assert simulated.last() == {"command": "gcode_line", "param": gcode, "sequence_id": simulated.last()["sequence_id"]}
    assert result["confirmed"] is True
    assert result["reported"][field]["target"] == float(celsius)


@pytest.mark.parametrize("tool, too_hot", [("set_nozzle_temperature", 301), ("set_bed_temperature", 101)])
def test_a_temperature_outside_the_models_limits_is_refused(tools, simulated, tool, too_hot):
    for celsius in (too_hot, -1, 21.5, "200", True, None):
        with pytest.raises(ToolError, match="Celsius"):
            getattr(tools, tool)(celsius)
    assert not simulated.requests
    getattr(tools, tool)(too_hot - 1)       # the maximum itself is allowed
    getattr(tools, tool)(0)                 # and 0 switches the heater off


def test_the_operator_can_lower_the_limits_and_never_raise_them(tmp_path, link):
    lowered = tools_module.PrinterTools(
        load_config(_site(tmp_path, BAMBU_MAX_NOZZLE_TEMP="250", BAMBU_MAX_BED_TEMP="70"), ACCESS_CODE), link,
        confirm_timeout=0.3)
    with pytest.raises(ToolError, match="0 to 250"):
        lowered.set_nozzle_temperature(260)
    with pytest.raises(ToolError, match="0 to 70"):
        lowered.set_bed_temperature(80)
    with pytest.raises(ConfigError, match="BAMBU_MAX_NOZZLE_TEMP"):
        load_config(_site(tmp_path, BAMBU_MAX_NOZZLE_TEMP="350"), ACCESS_CODE)


def test_the_a1_mini_bed_stops_at_eighty(tmp_path, link):
    mini = tools_module.PrinterTools(load_config(_site(tmp_path, BAMBU_MODEL="A1 mini"), ACCESS_CODE), link,
                                     confirm_timeout=0.3)
    with pytest.raises(ToolError, match="0 to 80"):
        mini.set_bed_temperature(90)


def test_a_temperature_the_printer_does_not_take_up_times_out(tools, simulated):
    simulated.no_effect.add("gcode_line")
    with pytest.raises(link_module.CommandTimeout, match="nozzle target"):
        tools.set_nozzle_temperature(200)


@pytest.mark.parametrize("fan, word", [("part", "P1"), ("aux", "P2"), ("chamber", "P3")])
def test_a_fan_speed_is_confirmed_by_the_reported_fan(tools, simulated, fan, word):
    result = tools.set_fan_speed(fan, 100)
    assert simulated.last()["param"] == f"M106 {word} S255\n"
    assert result["confirmed"] is True and result["reported"]["fans_percent"][fan] == 100
    assert tools.set_fan_speed(fan, 0)["reported"]["fans_percent"][fan] == 0


@pytest.mark.parametrize("fan, percent", [("heatbreak", 50), ("part", 101), ("part", -1), ("part", 50.5), ("part", "50")])
def test_a_fan_request_outside_the_enumeration_or_range_is_refused(tools, simulated, fan, percent):
    with pytest.raises(ToolError, match="fan|percent"):
        tools.set_fan_speed(fan, percent)
    assert not simulated.requests


def test_a_fan_that_does_not_change_times_out(tools, simulated):
    simulated.no_effect.add("gcode_line")
    with pytest.raises(link_module.CommandTimeout, match="part fan"):
        tools.set_fan_speed("part", 100)


def test_lowering_a_running_part_fan_that_stays_at_its_old_level_is_not_confirmed(tools, simulated, link):
    # The part fan is running at step 10 (about 67 percent). A request for 20 must be answered
    # at about step 3; a report that stays at the old level confirms nothing.
    link.session.handle_message({"print": {"command": "push_status", "cooling_fan_speed": "10"}})
    simulated.no_effect.add("gcode_line")
    with pytest.raises(link_module.CommandTimeout, match="part fan"):
        tools.set_fan_speed("part", 20)


def test_a_mid_fan_speed_is_confirmed_at_the_nearest_reported_step(tools, simulated):
    # 50 percent sends G-code S128; the fake reports it as step 8, which reads back as 53
    # percent - within one step of what was asked, so confirmed.
    result = tools.set_fan_speed("part", 50)
    assert result["confirmed"] is True
    assert result["reported"]["fans_percent"]["part"] == 53


@pytest.mark.parametrize("level, number", [("silent", "1"), ("standard", "2"), ("sport", "3"), ("ludicrous", "4")])
def test_the_speed_level_is_confirmed_by_the_reported_level(tools, simulated, level, number):
    result = tools.set_speed_level(level)
    assert simulated.last() == {"command": "print_speed", "param": number,
                                "sequence_id": simulated.last()["sequence_id"]}
    assert result["confirmed"] is True and result["reported"]["speed_level"] == level


def test_an_unknown_speed_level_is_refused_and_an_ignored_one_times_out(tools, simulated):
    with pytest.raises(ToolError, match="silent, standard, sport, ludicrous"):
        tools.set_speed_level("warp")
    simulated.no_effect.add("print_speed")
    with pytest.raises(link_module.CommandTimeout, match="speed level"):
        tools.set_speed_level("sport")


def test_the_light_is_confirmed_by_the_reported_mode(tools, simulated):
    result = tools.set_chamber_light(True)
    assert simulated.last("system")["led_mode"] == "on"
    assert result == {"confirmed": True, "reported": {"chamber_light": "on"},
                      "acknowledgement": result["acknowledgement"]}
    assert result["acknowledgement"]["result"] == "success"
    assert tools.set_chamber_light(False)["reported"] == {"chamber_light": "off"}


def test_the_light_refuses_a_value_that_is_not_a_boolean_and_times_out_when_ignored(tools, simulated):
    with pytest.raises(ToolError, match="true or false"):
        tools.set_chamber_light("on")
    simulated.silent.add("ledctrl")
    with pytest.raises(link_module.CommandTimeout, match="ledctrl"):
        tools.set_chamber_light(True)


def test_home_is_confirmed_by_the_printers_acknowledgement(tools, simulated):
    result = tools.home_axes()
    assert simulated.last()["param"] == "G28\n"
    assert result["confirmed"] is True and result["acknowledgement"]["result"] == "success"


def test_a_jog_is_confirmed_by_the_printers_acknowledgement(tools, simulated):
    result = tools.jog_axis("x", 25)
    assert "G1 X25.0 F3000" in simulated.last()["param"]
    assert result["acknowledgement"]["result"] == "success"
    assert "G1 Z-5.0 F900" in (tools.jog_axis("Z", -5) and simulated.last()["param"])


@pytest.mark.parametrize("axis, distance", [("E", 5), ("X", 0), ("X", 101), ("X", -101), ("X", 1.5), ("X", "5"),
                                            ("XY", 5)])
def test_a_jog_outside_the_enumeration_or_range_is_refused(tools, simulated, axis, distance):
    with pytest.raises(ToolError, match="axis|distance"):
        tools.jog_axis(axis, distance)
    assert not simulated.requests


@pytest.mark.parametrize("call", [lambda t: t.home_axes(), lambda t: t.jog_axis("X", 5)])
def test_motion_is_refused_while_a_job_is_active(tools, simulated, link, call):
    _printing(simulated, link, "PAUSE")
    with pytest.raises(ToolError, match="PAUSE"):
        call(tools)


@pytest.mark.parametrize("call", [lambda t: t.home_axes(), lambda t: t.jog_axis("X", 5),
                                  lambda t: t.send_gcode("M400"), lambda t: t.ams_control("resume")])
def test_an_unacknowledged_or_refused_command_is_an_error(tools, simulated, call):
    simulated.silent.update({"gcode_line", "ams_control"})
    with pytest.raises(link_module.CommandTimeout, match="did not acknowledge"):
        call(tools)
    simulated.silent.clear()
    simulated.rejected.update({"gcode_line", "ams_control"})
    with pytest.raises(link_module.CommandRejected, match="refused by the fake printer"):
        call(tools)


# --- acting tools fail closed while the job state is not known ---------------------------------------

# The tools that would disturb a print: each must see a real report of a job that is not active.
ACTING_TOOLS = [
    pytest.param(lambda t: t.start_print("old-part.3mf"), id="start_print"),
    pytest.param(lambda t: t.home_axes(), id="home_axes"),
    pytest.param(lambda t: t.jog_axis("X", 5), id="jog_axis"),
    pytest.param(lambda t: t.load_filament(external_spool=True, nozzle_celsius=220), id="load_filament"),
    pytest.param(lambda t: t.unload_filament(), id="unload_filament"),
]


class FirstConnectLink(OfflineLink):
    """Signed in, with the first status report not yet arrived: the window after the MQTT
    connect and before the printer answers push_all."""

    def __init__(self, simulated: SimulatedPrinter) -> None:
        self.session = link_module.PrinterSession(self._publish)
        self._simulated = simulated
        self.files = {"old-part.3mf": b"x" * 10}
        self.store_uploads = True
        self.session.mark_connected()


@pytest.mark.parametrize("call", ACTING_TOOLS)
def test_an_acting_tool_is_refused_before_the_first_status_report(tmp_path, simulated, call):
    simulated.state["gcode_state"] = "RUNNING"          # a print is live, but nothing has said so yet
    tools = tools_module.PrinterTools(load_config(_site(tmp_path), ACCESS_CODE), FirstConnectLink(simulated),
                                      confirm_timeout=0.2)
    with pytest.raises(ToolError, match="no status report"):
        call(tools)
    assert not simulated.requests


@pytest.mark.parametrize("call", ACTING_TOOLS)
def test_an_acting_tool_is_refused_when_the_report_names_no_job_state(tmp_path, simulated, call):
    link = FirstConnectLink(simulated)
    link.session.handle_message({"print": {"command": "push_status", "nozzle_temper": 24.0}})
    tools = tools_module.PrinterTools(load_config(_site(tmp_path), ACCESS_CODE), link, confirm_timeout=0.2)
    with pytest.raises(ToolError, match="unknown"):
        call(tools)
    assert not simulated.requests


@pytest.mark.parametrize("call", ACTING_TOOLS)
def test_a_report_from_before_a_reconnect_does_not_count(tools, simulated, link, call):
    # The printer may have started a job from its own screen while the connection was down.
    link.session.mark_disconnected("the connection to the printer was lost")
    link.session.mark_connected()
    with pytest.raises(ToolError, match="no status report"):
        call(tools)
    assert not simulated.requests


def test_an_acting_tool_waits_for_the_first_report_and_then_acts_on_it(tmp_path, simulated):
    link = FirstConnectLink(simulated)
    tools = tools_module.PrinterTools(load_config(_site(tmp_path), ACCESS_CODE), link, confirm_timeout=5)
    first_report = threading.Timer(0.1, link.session.handle_message, [{"print": copy.deepcopy(IDLE_STATE)}])
    first_report.start()
    try:
        assert tools.home_axes()["confirmed"] is True
    finally:
        first_report.cancel()


def test_a_first_report_of_an_active_job_refuses_the_tool(tmp_path, simulated):
    link = FirstConnectLink(simulated)
    tools = tools_module.PrinterTools(load_config(_site(tmp_path), ACCESS_CODE), link, confirm_timeout=5)
    running = {**copy.deepcopy(IDLE_STATE), "gcode_state": "RUNNING"}
    first_report = threading.Timer(0.1, link.session.handle_message, [{"print": running}])
    first_report.start()
    try:
        with pytest.raises(ToolError, match="RUNNING"):
            tools.jog_axis("X", 5)
    finally:
        first_report.cancel()


def _first_report_after(link, seconds: float) -> threading.Timer:
    timer = threading.Timer(seconds, link.session.handle_message, [{"print": copy.deepcopy(IDLE_STATE)}])
    timer.start()
    return timer


def test_loading_filament_right_after_connect_waits_for_the_trays(tmp_path, simulated):
    link = FirstConnectLink(simulated)
    tools = tools_module.PrinterTools(load_config(_site(tmp_path), ACCESS_CODE), link, confirm_timeout=5)
    first_report = _first_report_after(link, 0.1)
    try:
        assert tools.load_filament(ams=0, tray=1)["reported"]["target_tray"] == "1"
    finally:
        first_report.cancel()


def test_setting_a_trays_filament_right_after_connect_waits_for_the_trays(tmp_path, simulated):
    link = FirstConnectLink(simulated)
    tools = tools_module.PrinterTools(load_config(_site(tmp_path), ACCESS_CODE), link, confirm_timeout=5)
    first_report = _first_report_after(link, 0.1)
    try:
        result = tools.set_ams_filament("PETG", "FF0000", 220, 250, ams=0, tray=1)
    finally:
        first_report.cancel()
    assert result["confirmed"] is True


def test_setting_a_trays_filament_without_any_report_is_refused(tmp_path, simulated):
    tools = tools_module.PrinterTools(load_config(_site(tmp_path), ACCESS_CODE), FirstConnectLink(simulated),
                                      confirm_timeout=0.2)
    with pytest.raises(ToolError, match="no status report"):
        tools.set_ams_filament("PETG", "FF0000", 220, 250, ams=0, tray=1)
    assert not simulated.requests


def test_an_acting_tool_on_a_disconnected_printer_is_unavailable(tools, simulated, link):
    link.session.mark_disconnected("the printer at 192.0.2.10 is not reachable: timed out")
    with pytest.raises(link_module.PrinterUnavailable, match="not reachable"):
        tools.home_axes()
    assert not simulated.requests


# --- filament ---------------------------------------------------------------------------------------

def test_loading_from_an_ams_tray_is_confirmed_by_the_reported_target_tray(tools, simulated):
    result = tools.load_filament(ams=0, tray=1)
    body = simulated.last()
    assert (body["command"], body["ams_id"], body["slot_id"], body["target"]) == ("ams_change_filament", 0, 1, 1)
    assert body["tar_temp"] == 215                      # midway between the tray's 190 and 240
    assert result["confirmed"] is True and result["reported"]["target_tray"] == "1"


def test_loading_the_external_spool_needs_a_temperature(tools, simulated):
    with pytest.raises(ToolError, match="nozzle_celsius"):
        tools.load_filament(external_spool=True)
    tools.load_filament(external_spool=True, nozzle_celsius=220)
    body = simulated.last()
    assert (body["ams_id"], body["slot_id"], body["target"], body["tar_temp"]) == (255, 0, 254, 220)


@pytest.mark.parametrize("kwargs, message", [
    ({"ams": 4, "tray": 0}, "ams"), ({"ams": 0, "tray": 4}, "tray"), ({"ams": 0, "tray": 0}, "empty"),
    ({"ams": 1, "tray": 0}, "no AMS"), ({"ams": 0, "tray": 1, "nozzle_celsius": 301}, "Celsius"),
])
def test_loading_refuses_a_tray_that_is_out_of_range_absent_or_empty(tools, simulated, kwargs, message):
    with pytest.raises(ToolError, match=message):
        tools.load_filament(**kwargs)
    assert not simulated.requests


def test_unloading_is_confirmed_by_the_reported_target_tray(tools, simulated, link):
    link.session.handle_message({"print": {"command": "push_status", "ams": {"tray_now": "1", "tray_tar": "1"}}})
    result = tools.unload_filament()
    body = simulated.last()
    assert (body["command"], body["ams_id"], body["slot_id"], body["target"]) == ("ams_change_filament", 0, 255, 255)
    assert result["confirmed"] is True and result["reported"]["target_tray"] == "255"


def test_filament_changes_are_refused_while_printing_and_time_out_when_ignored(tools, simulated, link):
    simulated.no_effect.add("ams_change_filament")
    with pytest.raises(link_module.CommandTimeout, match="target tray"):
        tools.load_filament(ams=0, tray=1)
    _printing(simulated, link)
    with pytest.raises(ToolError, match="RUNNING"):
        tools.load_filament(ams=0, tray=1)
    with pytest.raises(ToolError, match="RUNNING"):
        tools.unload_filament()


@pytest.mark.parametrize("action", ["resume", "reset", "pause", "done"])
def test_ams_control_is_confirmed_by_the_printers_acknowledgement(tools, simulated, action):
    result = tools.ams_control(action)
    assert simulated.last() == {"command": "ams_control", "param": action,
                                "sequence_id": simulated.last()["sequence_id"]}
    assert result["confirmed"] is True and result["acknowledgement"]["result"] == "success"


def test_ams_control_refuses_an_unknown_action(tools, simulated):
    with pytest.raises(ToolError, match="resume, reset, pause, done"):
        tools.ams_control("eject")
    assert not simulated.requests


def test_setting_a_trays_filament_is_acknowledged_and_returns_the_tray_as_reported(tools, simulated):
    result = tools.set_ams_filament(ams=0, tray=0, material="PETG", color="ff8800", filament_id="GFG00",
                                    nozzle_min_celsius=230, nozzle_max_celsius=260)
    body = simulated.last()
    assert (body["command"], body["ams_id"], body["tray_id"]) == ("ams_filament_setting", 0, 0)
    assert (body["tray_type"], body["tray_color"], body["tray_info_idx"]) == ("PETG", "FF8800FF", "GFG00")
    assert (body["nozzle_temp_min"], body["nozzle_temp_max"]) == (230, 260)
    assert result["acknowledgement"]["result"] == "success"
    assert result["reported"]["material"] == "PETG" and result["reported"]["color"] == "FF8800FF"


@pytest.mark.parametrize("kwargs, message", [
    ({"color": "orange"}, "color"), ({"color": "FF88"}, "color"), ({"material": "PETG; M104 S300"}, "material"),
    ({"material": ""}, "material"), ({"filament_id": "GFG00\n"}, "filament_id"), ({"tray": 9}, "tray"),
    ({"nozzle_min_celsius": 260, "nozzle_max_celsius": 230}, "nozzle_min_celsius"),
    ({"nozzle_max_celsius": 400}, "Celsius"),
])
def test_setting_a_trays_filament_refuses_bad_values(tools, simulated, kwargs, message):
    arguments = {"ams": 0, "tray": 0, "material": "PETG", "color": "FF8800", "filament_id": "GFG00",
                 "nozzle_min_celsius": 230, "nozzle_max_celsius": 260, **kwargs}
    with pytest.raises(ToolError, match=message):
        tools.set_ams_filament(**arguments)
    assert not simulated.requests


# --- raw G-code ---------------------------------------------------------------------------------------

def test_raw_gcode_is_sent_as_given_and_confirmed_by_the_acknowledgement(tools, simulated):
    result = tools.send_gcode("M400\nG4 S1")
    assert simulated.last()["param"] == "M400\nG4 S1\n"
    assert result["confirmed"] is True and result["acknowledgement"]["result"] == "success"


def test_raw_gcode_is_not_checked_against_the_temperature_limits(tools, simulated):
    # The operator asked for raw G-code to pass unchecked; SECURITY.md says so. A grant that must
    # keep the limits leaves this tool out.
    tools.send_gcode("M104 S310")
    assert simulated.last()["param"] == "M104 S310\n"


@pytest.mark.parametrize("gcode", ["", "   \n", "G28\x00", "G1 Xé", "G1 X1\n" * 2000, 42])
def test_raw_gcode_must_be_bounded_printable_text(tools, simulated, gcode):
    with pytest.raises(ToolError, match="gcode"):
        tools.send_gcode(gcode)
    assert not simulated.requests


# --- configuration ------------------------------------------------------------------------------------

@pytest.mark.parametrize("site, message", [
    ({"BAMBU_HOST": ""}, "BAMBU_HOST"), ({"BAMBU_HOST": "host name"}, "BAMBU_HOST"),
    ({"BAMBU_MODEL": "X1C"}, "BAMBU_MODEL"), ({"BAMBU_MODEL": ""}, "BAMBU_MODEL"),
    ({"BAMBU_SERIAL": "not a serial!"}, "BAMBU_SERIAL"),
    ({"BAMBU_CERT_SHA256": "abc"}, "BAMBU_CERT_SHA256"),
    ({"BAMBU_MAX_BED_TEMP": "hot"}, "BAMBU_MAX_BED_TEMP"),
])
def test_a_bad_site_value_is_refused_by_name(tmp_path, site, message):
    with pytest.raises(ConfigError, match=message):
        load_config(_site(tmp_path, **site), ACCESS_CODE)


@pytest.mark.parametrize("raw", [",", ",,", " , "])
def test_an_allowed_tools_value_that_names_nothing_is_refused(tmp_path, raw):
    # Present but naming no tool: left alone it would enable all 23 tools (the server treats an
    # empty allowlist as "offer everything"), so a typo silently opens every tool instead of
    # failing closed.
    with pytest.raises(ConfigError, match="names none"):
        load_config(_site(tmp_path, BAMBU_ALLOWED_TOOLS=raw), ACCESS_CODE)


def test_blank_or_absent_allowed_tools_offer_every_tool(tmp_path):
    # Blank is what the manifest renders when the key is unset (${BAMBU_ALLOWED_TOOLS:-}, and
    # compose delivers an unset variable as ""), so blank must mean unset: every tool offered.
    assert load_config(_site(tmp_path, BAMBU_ALLOWED_TOOLS=""), ACCESS_CODE).allowed_tools == ()
    assert load_config(_site(tmp_path), ACCESS_CODE).allowed_tools == ()


def test_the_access_code_is_required_and_never_shown(tmp_path):
    with pytest.raises(ConfigError, match="BAMBU_ACCESS_CODE"):
        load_config(_site(tmp_path), "")
    config = load_config(_site(tmp_path, BAMBU_CERT_SHA256="AB:" * 31 + "AB",
                               BAMBU_ALLOWED_TOOLS="get_status, get_ams"), ACCESS_CODE)
    assert ACCESS_CODE not in repr(config)
    assert config.certificate_sha256 == "ab" * 32 and config.allowed_tools == ("get_status", "get_ams")
    assert config.serial == SERIAL and config.model == "P1S"
