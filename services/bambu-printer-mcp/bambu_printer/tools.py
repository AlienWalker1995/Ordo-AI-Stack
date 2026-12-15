"""The tools an agent can call. Each validates its arguments before anything is sent, and each
mutating tool returns what the printer reported afterwards, never an optimistic "ok".

The public methods of `PrinterTools` are the tools: the method name is the tool name, and the
docstring is the description the agent reads. `server.py` registers them with the MCP SDK.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import io
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import protocol
from .config import Config, ConfigError
from .link import CommandTimeout, Confirmation, PrinterUnavailable

# Tools that change nothing on the printer: the set a monitoring-only install allows
# (`BAMBU_ALLOWED_TOOLS`, README.md).
READ_ONLY_TOOLS = ("get_status", "get_full_state", "get_ams", "get_firmware", "list_files", "get_camera_frame")
# Tools that upload, heat, move or otherwise change the printer. `send_gcode` is the one tool that
# passes its input to the printer unchecked.
MUTATING_TOOLS = ("upload_file", "start_print", "pause_print", "resume_print", "stop_print",
                  "set_nozzle_temperature", "set_bed_temperature", "set_fan_speed", "set_speed_level",
                  "set_chamber_light", "home_axes", "jog_axis", "load_filament", "unload_filament",
                  "ams_control", "set_ams_filament", "send_gcode")

ALL_TOOLS = READ_ONLY_TOOLS + MUTATING_TOOLS


def enabled_tools(allowed: tuple[str, ...]) -> tuple[str, ...]:
    """The tools the server offers: every tool, or exactly those the operator named in
    `BAMBU_ALLOWED_TOOLS`. An unknown name is refused, so a typing error cannot quietly drop a tool."""
    unknown = sorted(set(allowed) - set(ALL_TOOLS))
    if unknown:
        raise ConfigError(f"BAMBU_ALLOWED_TOOLS names unknown tools {unknown}; the tools are {', '.join(ALL_TOOLS)}")
    return tuple(name for name in ALL_TOOLS if name in allowed) if allowed else ALL_TOOLS


MAX_BASE64_UPLOAD_BYTES = 4 * 1024 * 1024
# A file from the mounted folder is streamed to the printer, never held in memory; the limit
# refuses what is no print file before anything is sent.
MAX_MOUNTED_UPLOAD_BYTES = 1024 * 1024 * 1024
MAX_GCODE_CHARACTERS = 4096
MAX_JOG_MILLIMETRES = 100
MAX_PLATE = 36
MAX_AMS_UNITS = 4
PRINT_FILE_SUFFIXES = (".3mf", ".gcode")

_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ ()+-]{0,119}")
_DIRECTORY = re.compile(r"/?([A-Za-z0-9._ -]{1,64}/?){0,4}")
_MATERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9+ -]{0,15}")
_FILAMENT_ID = re.compile(r"[A-Za-z0-9]{0,16}")
_COLOR = re.compile(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?")


class ToolError(ValueError):
    """An argument was refused, or the printer is in a state the tool does not act in. Nothing
    was sent to the printer."""


def _whole_number(name: str, value: Any, low: int, high: int, unit: str = "") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ToolError(f"{name} must be a whole number from {low} to {high}{unit}; got {value!r}")
    return value


def _flag(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ToolError(f"{name} must be true or false; got {value!r}")
    return value


def _choice(name: str, value: Any, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise ToolError(f"{name} must be one of {', '.join(choices)}; got {value!r}")
    return value


def _print_file_name(filename: Any) -> str:
    if (not isinstance(filename, str) or not _FILE_NAME.fullmatch(filename)
            or not filename.lower().endswith(PRINT_FILE_SUFFIXES) or ".." in filename):
        raise ToolError("file name must be a plain name ending in .3mf or .gcode: letters, digits, spaces and "
                        f"._()+- only, no folders, at most 120 characters; got {filename!r}")
    return filename


class PrinterTools:
    def __init__(self, config: Config, link, confirm_timeout: float = 20.0) -> None:
        self._config = config
        self._link = link
        self._confirm_timeout = confirm_timeout
        # One server talks to one printer: held by _one_mutating_at_a_time across a mutating
        # tool's job-state check and the command that follows (see that method for why).
        self._mutating = threading.Lock()

    # --- reading -------------------------------------------------------------------------------

    def get_status(self) -> dict:
        """Whether the printer is reachable, and its current state: job state and progress,
        temperatures, fans, speed level, light, errors (print error and HMS codes) and the
        configured temperature limits. A printer that is switched off answers with
        connection.connected false and the reason; the rest is then the last state it reported."""
        state = self._link.session.snapshot()
        return {
            "connection": self._link.connection(),
            "state": protocol.job_state(state),
            "progress": protocol.progress(state),
            "temperatures": protocol.temperatures(state),
            "fans_percent": self._fans(state),
            "speed_level": protocol.speed_level(state),
            "chamber_light": protocol.light_mode(state),
            "errors": protocol.errors(state),
            "wifi_signal": state.get("wifi_signal"),
            "limits": {"nozzle_max_celsius": self._config.nozzle_max_c, "bed_max_celsius": self._config.bed_max_c},
        }

    def get_full_state(self) -> dict:
        """Everything the printer has reported, as it names it (the merged `print` report):
        use it for a field get_status does not show."""
        return self._link.session.snapshot()

    def get_ams(self) -> dict:
        """The AMS units and their trays (material, color, remaining percent, nozzle temperature
        range), the external spool, and which tray is loaded (254 is the external spool, 255 none)."""
        state = self._link.session.snapshot()
        return {"units": protocol.ams_units(state), "external_spool": protocol.external_spool(state),
                "loaded_tray": protocol.loaded_tray(state), "target_tray": protocol.target_tray(state)}

    def get_firmware(self) -> dict:
        """The firmware and hardware versions of the printer's modules, asked from the printer now,
        and its firmware upgrade state."""
        self._link.session.confirm(protocol.get_version(), timeout=self._confirm_timeout)
        return {"modules": self._link.session.versions(),
                "upgrade_state": self._link.session.snapshot().get("upgrade_state", {})}

    def list_files(self, directory: str = "/") -> dict:
        """The files in a folder of the printer's SD card (default: its root, where uploads go)."""
        if not isinstance(directory, str) or not _DIRECTORY.fullmatch(directory) or ".." in directory:
            raise ToolError(f"directory must be a plain path on the SD card such as / or /cache; got {directory!r}")
        return {"directory": directory, "files": self._link.list_files(directory)}

    def get_camera_frame(self) -> bytes:
        """One current image from the printer's chamber camera, to look at the print."""
        return self._link.capture_frame()

    # --- print job -----------------------------------------------------------------------------

    def upload_file(self, filename: str, path: str = "", content_base64: str = "") -> dict:
        """Upload a sliced print file (.3mf or .gcode) to the root of the printer's SD card as
        `filename`. Give exactly one source: `path`, a file inside the server's mounted files
        folder (relative to it), or `content_base64`, the file itself for a small one (at most
        4 MiB). Confirmed by the printer listing the file with the uploaded size."""
        name = _print_file_name(filename)
        if bool(path) == bool(content_base64):
            raise ToolError("give exactly one of path and content_base64")
        if path:
            mounted = self._mounted_file(path)
            size = mounted.stat().st_size
            with mounted.open("rb") as stream:
                self._link.upload_file(name, stream)
        else:
            content = self._decoded(content_base64)
            size = len(content)
            self._link.upload_file(name, io.BytesIO(content))
        listed = next((entry for entry in self._link.list_files("/") if entry["name"] == name), None)
        if listed is None or listed["size"] != size:
            raise CommandTimeout(f"the printer does not list {name} with {size} bytes after the upload "
                                 f"(it reports {listed!r})")
        return {"confirmed": True, "reported": listed}

    def start_print(self, filename: str, plate: int = 1, bed_leveling: bool = True, flow_calibration: bool = True,
                    vibration_calibration: bool = True, timelapse: bool = False, use_ams: bool = False,
                    ams_mapping: list[int] | None = None) -> dict:
        """Start printing a file that is on the SD card (see upload_file and list_files).
        For a .3mf project: `plate` is the plate number, and `ams_mapping` (required with
        use_ams) lists, per filament of the project in order, the AMS tray to use: 0 to 15
        (unit times 4 plus tray), or -1 for a filament the plate does not use. A plain .gcode
        file takes no options. Refused while a job is active, and for an empty file. A failed
        upload can leave a partial file under the name: upload it again before printing it.
        Confirmed by the printer reporting a job state of PREPARE, SLICING or RUNNING."""
        name = _print_file_name(filename)
        _whole_number("plate", plate, 1, MAX_PLATE)
        options = {"bed_leveling": bed_leveling, "flow_calibration": flow_calibration,
                   "vibration_calibration": vibration_calibration, "timelapse": timelapse, "use_ams": use_ams}
        for option, value in options.items():
            _flag(option, value)
        mapping = self._ams_mapping(use_ams, ams_mapping)
        with self._one_mutating_at_a_time():
            # Held from this check until the command is confirmed below: a second start_print issued
            # meanwhile sees this one's effect (PREPARE and on) instead of acting on the same state.
            self._refuse_during_a_job("start a print")
            listed = next((entry for entry in self._link.list_files("/") if entry["name"] == name), None)
            if listed is None:
                raise ToolError(f"{name} is not on the printer's SD card: upload it first")
            if listed["size"] == 0:
                raise ToolError(f"{name} is empty on the printer's SD card (a failed upload?): upload it again")
            if name.lower().endswith(".gcode"):
                request = protocol.gcode_file(name)
            else:
                request = protocol.project_file(name, plate=plate, ams_mapping=mapping, **options)
            confirmation = self._confirm(request, lambda state: protocol.job_state(state) in ("PREPARE", "SLICING",
                                                                                              "RUNNING"),
                                         awaiting="a started job")
        return self._job_result(confirmation)

    def pause_print(self) -> dict:
        """Pause the running print. Confirmed by the printer reporting the job state PAUSE."""
        return self._change_job("pause", protocol.pause(), needs=("RUNNING",), then=("PAUSE",))

    def resume_print(self) -> dict:
        """Resume the paused print. Confirmed by the printer reporting the job state RUNNING."""
        return self._change_job("resume", protocol.resume(), needs=("PAUSE",), then=("RUNNING",))

    def stop_print(self) -> dict:
        """Stop (cancel) the active print; it cannot be resumed. Confirmed by the printer
        reporting a job state of FAILED, IDLE or FINISH."""
        return self._change_job("stop", protocol.stop(), needs=protocol.ACTIVE_JOB_STATES,
                                then=protocol.ENDED_JOB_STATES)

    # --- machine control -----------------------------------------------------------------------

    def set_nozzle_temperature(self, celsius: int) -> dict:
        """Set the nozzle target temperature in degrees Celsius; 0 switches the heater off.
        Limited to the configured maximum (get_status shows it). Confirmed by the printer
        reporting that target."""
        _whole_number("celsius", celsius, 0, self._config.nozzle_max_c, " degrees Celsius")
        confirmation = self._confirm(
            protocol.gcode_line(protocol.gcode_nozzle_temperature(celsius)),
            lambda state: state.get("nozzle_target_temper") == celsius, awaiting=f"a nozzle target of {celsius}")
        return self._result(confirmation, protocol.temperatures(confirmation.state))

    def set_bed_temperature(self, celsius: int) -> dict:
        """Set the heated bed target temperature in degrees Celsius; 0 switches the heater off.
        Limited to the configured maximum (get_status shows it). Confirmed by the printer
        reporting that target."""
        _whole_number("celsius", celsius, 0, self._config.bed_max_c, " degrees Celsius")
        confirmation = self._confirm(
            protocol.gcode_line(protocol.gcode_bed_temperature(celsius)),
            lambda state: state.get("bed_target_temper") == celsius, awaiting=f"a bed target of {celsius}")
        return self._result(confirmation, protocol.temperatures(confirmation.state))

    def set_fan_speed(self, fan: str, percent: int) -> dict:
        """Set a fan: `fan` is part, aux or chamber, `percent` is 0 to 100. Confirmed by the
        printer reporting that fan at the level the request names, within one step (fans are
        reported in steps of about 7 percent, so exact levels are not promised); for 0 it must
        report off. A fan that stays several steps away - the command was not applied - times
        out like any missing confirmation."""
        _choice("fan", fan, tuple(protocol.FAN_WORDS))
        _whole_number("percent", percent, 0, 100)
        expected = protocol.fan_level_for_percent(percent)

        def fan_follows(state: dict) -> bool:
            reported = protocol.fan_percent(state, fan)
            if reported is None:
                return False
            if percent == 0:
                return reported == 0
            level = round(reported * protocol.FAN_STEPS / 100)
            return max(expected - 1, 0) <= level <= min(expected + 1, protocol.FAN_STEPS)

        confirmation = self._confirm(protocol.gcode_line(protocol.gcode_fan(fan, percent)), fan_follows,
                                     awaiting=f"the {fan} fan at the level the request names")
        return self._result(confirmation, {"fans_percent": self._fans(confirmation.state)})

    def set_speed_level(self, level: str) -> dict:
        """Set the print speed level: silent, standard, sport or ludicrous. Confirmed by the
        printer reporting that level."""
        _choice("level", level, tuple(protocol.SPEED_LEVELS))
        confirmation = self._confirm(protocol.print_speed(level), lambda state: protocol.speed_level(state) == level,
                                     awaiting=f"the speed level {level}")
        return self._result(confirmation, {"speed_level": protocol.speed_level(confirmation.state)})

    def set_chamber_light(self, on: bool) -> dict:
        """Switch the chamber light on or off. Confirmed by the printer reporting that mode."""
        mode = "on" if _flag("on", on) else "off"
        confirmation = self._confirm(protocol.chamber_light(mode), lambda state: protocol.light_mode(state) == mode,
                                     awaiting=f"the chamber light {mode}")
        return self._result(confirmation, {"chamber_light": protocol.light_mode(confirmation.state)})

    def home_axes(self) -> dict:
        """Home all axes (G28). Refused while a job is active. Confirmed by the printer's
        acknowledgement; the motion itself takes longer and is not awaited."""
        with self._one_mutating_at_a_time():
            self._refuse_during_a_job("home the axes")
            return self._result(self._confirm(protocol.gcode_line(protocol.GCODE_HOME)))

    def jog_axis(self, axis: str, distance_mm: int) -> dict:
        """Move one axis (X, Y or Z) by a relative distance in whole millimetres, from -100 to
        100, in the machine's own direction for that axis. Refused while a job is active.
        Confirmed by the printer's acknowledgement; the motion itself is not awaited."""
        letter = axis.upper() if isinstance(axis, str) else axis
        _choice("axis", letter, protocol.JOG_AXES)
        _whole_number("distance_mm", distance_mm, -MAX_JOG_MILLIMETRES, MAX_JOG_MILLIMETRES, " millimetres")
        if distance_mm == 0:
            raise ToolError("distance_mm must not be 0")
        with self._one_mutating_at_a_time():
            self._refuse_during_a_job("move an axis")
            return self._result(self._confirm(protocol.gcode_line(protocol.gcode_move(letter, distance_mm))))

    # --- filament ------------------------------------------------------------------------------

    def load_filament(self, ams: int = 0, tray: int = 0, external_spool: bool = False,
                      nozzle_celsius: int | None = None) -> dict:
        """Load filament into the nozzle from an AMS tray (`ams` 0 to 3, `tray` 0 to 3) or from
        the external spool (`external_spool` true). `nozzle_celsius` is the loading temperature;
        left out, it is the middle of the tray's reported nozzle range, and it is required for
        the external spool. Refused while a job is active. Confirmed by the printer reporting
        the tray as its target; loading then takes a few minutes (follow it with get_ams)."""
        _flag("external_spool", external_spool)
        if external_spool and nozzle_celsius is None:
            raise ToolError("nozzle_celsius is required to load from the external spool")
        if nozzle_celsius is not None:
            self._loading_temperature(nozzle_celsius)
        if not external_spool:
            self._tray_numbers(ams, tray)
        # Before reading the trays: right after a connect the first report, which lists them,
        # may still be on its way.
        with self._one_mutating_at_a_time():
            self._refuse_during_a_job("load filament")
            state = self._link.session.snapshot()
            if external_spool:
                request = protocol.load_from_external_spool(nozzle_celsius)
                target = protocol.EXTERNAL_SPOOL_TRAY
            else:
                described = self._ams_tray(state, ams, tray)
                if described["empty"]:
                    raise ToolError(f"AMS {ams} tray {tray} is empty")
                if nozzle_celsius is None:
                    if "nozzle_min_celsius" not in described or "nozzle_max_celsius" not in described:
                        raise ToolError("nozzle_celsius is required: the tray reports no nozzle temperature range")
                    nozzle_celsius = (described["nozzle_min_celsius"] + described["nozzle_max_celsius"]) // 2
                self._loading_temperature(nozzle_celsius)
                request = protocol.load_from_ams(ams, tray, nozzle_celsius)
                target = ams * protocol.TRAYS_PER_AMS + tray
            return self._filament_result(self._confirm(request, lambda now: protocol.target_tray(now) == str(target),
                                                       awaiting=f"the target tray {target}"))

    def unload_filament(self) -> dict:
        """Unload the filament that is in the nozzle. Refused while a job is active. Confirmed
        by the printer reporting no tray (255) as its target; unloading then takes a minute."""
        with self._one_mutating_at_a_time():
            self._refuse_during_a_job("unload filament")
            loaded = protocol.loaded_tray(self._link.session.snapshot())
            from_ams = loaded.isdigit() and int(loaded) < MAX_AMS_UNITS * protocol.TRAYS_PER_AMS
            ams_id = int(loaded) // protocol.TRAYS_PER_AMS if from_ams else protocol.EXTERNAL_SPOOL_AMS_ID
            return self._filament_result(self._confirm(
                protocol.unload(ams_id), lambda now: protocol.target_tray(now) == str(protocol.NO_TRAY),
                awaiting=f"the target tray {protocol.NO_TRAY}"))

    def ams_control(self, action: str) -> dict:
        """Tell the AMS to resume (retry a filament operation), reset, pause, or that a manual
        step is done. Confirmed by the printer's acknowledgement."""
        _choice("action", action, protocol.AMS_ACTIONS)
        return self._result(self._confirm(protocol.ams_control(action)))

    def set_ams_filament(self, material: str, color: str, nozzle_min_celsius: int, nozzle_max_celsius: int,
                         ams: int = 0, tray: int = 0, external_spool: bool = False, filament_id: str = "") -> dict:
        """Tell the printer which filament is in an AMS tray or on the external spool, for spools
        without a tag: `material` (PLA, PETG, ...), `color` as RRGGBB hex, the nozzle temperature
        range, and optionally the slicer's filament profile id. Confirmed by the printer's
        acknowledgement; the tray as reported afterwards is returned."""
        _flag("external_spool", external_spool)
        if not isinstance(material, str) or not _MATERIAL.fullmatch(material):
            raise ToolError(f"material must be a filament type such as PLA or PETG; got {material!r}")
        if not isinstance(color, str) or not _COLOR.fullmatch(color):
            raise ToolError(f"color must be RRGGBB or RRGGBBAA hex digits; got {color!r}")
        if not isinstance(filament_id, str) or not _FILAMENT_ID.fullmatch(filament_id):
            raise ToolError(f"filament_id must be letters and digits; got {filament_id!r}")
        _whole_number("nozzle_max_celsius", nozzle_max_celsius, 1, self._config.nozzle_max_c, " degrees Celsius")
        _whole_number("nozzle_min_celsius", nozzle_min_celsius, 1, nozzle_max_celsius, " degrees Celsius")
        if external_spool:
            ams_id, tray_id = protocol.EXTERNAL_SPOOL_AMS_ID, protocol.EXTERNAL_SPOOL_TRAY
        else:
            self._tray_numbers(ams, tray)
            self._await_first_report("set a tray's filament")
            self._ams_tray(self._link.session.snapshot(), ams, tray)
            ams_id, tray_id = ams, tray
        confirmation = self._confirm(protocol.ams_filament_setting(
            ams_id=ams_id, tray_id=tray_id, filament_id=filament_id, material=material,
            color_rgba=color.upper().ljust(8, "F"), nozzle_min_celsius=nozzle_min_celsius,
            nozzle_max_celsius=nozzle_max_celsius))
        reported = (protocol.external_spool(confirmation.state) if external_spool
                    else self._ams_tray(confirmation.state, ams, tray))
        return self._result(confirmation, reported)

    # --- raw G-code ----------------------------------------------------------------------------

    def send_gcode(self, gcode: str) -> dict:
        """Send raw G-code lines to the printer exactly as given. NOT validated: this bypasses
        the temperature limits and every other check of the other tools, and can heat or move
        the machine in any way its firmware allows. Confirmed by the printer's acknowledgement
        that it received the lines, not by their effect."""
        if (not isinstance(gcode, str) or not gcode.strip() or len(gcode) > MAX_GCODE_CHARACTERS
                or not all(character == "\n" or " " <= character <= "~" for character in gcode)):
            raise ToolError(f"gcode must be 1 to {MAX_GCODE_CHARACTERS} characters of printable ASCII, "
                            "one command per line")
        return self._result(self._confirm(protocol.gcode_line(gcode.rstrip("\n") + "\n")))

    # --- shared --------------------------------------------------------------------------------

    def _confirm(self, request: dict, effect: Callable[[dict], bool] | None = None,
                 awaiting: str = "") -> Confirmation:
        return self._link.session.confirm(request, effect, awaiting=awaiting, timeout=self._confirm_timeout)

    def _result(self, confirmation: Confirmation, reported: dict | None = None) -> dict:
        result: dict[str, Any] = {"confirmed": True}
        if reported is not None:
            result["reported"] = reported
        result["acknowledgement"] = confirmation.acknowledgement
        return result

    def _job_result(self, confirmation: Confirmation) -> dict:
        return self._result(confirmation, {"state": protocol.job_state(confirmation.state),
                                           **protocol.progress(confirmation.state)})

    def _filament_result(self, confirmation: Confirmation) -> dict:
        return self._result(confirmation, {"target_tray": protocol.target_tray(confirmation.state),
                                           "loaded_tray": protocol.loaded_tray(confirmation.state)})

    def _change_job(self, verb: str, request: dict, *, needs: tuple[str, ...], then: tuple[str, ...]) -> dict:
        # The state check and the command it authorises run under the per-server lock (one
        # pause cannot race another call past its check on the same reported state).
        with self._one_mutating_at_a_time():
            state = protocol.job_state(self._link.session.snapshot())
            if state not in needs:
                raise ToolError(f"cannot {verb}: the printer reports the job state {state}, not {' or '.join(needs)}")
            confirmation = self._confirm(request, lambda now: protocol.job_state(now) in then,
                                         awaiting=f"the job state {' or '.join(then)}")
        return self._job_result(confirmation)

    def _await_first_report(self, action: str) -> None:
        """Wait, at most the confirm timeout, for a status report sent on the current connection
        (on first connect it is on its way: the link asks for it). Without one, refuse."""
        session = self._link.session
        if not session.wait_until_connected(self._confirm_timeout):
            if not session.connected:
                raise PrinterUnavailable(session.detail or "the printer is not connected")
            raise ToolError(f"cannot {action}: no status report from the printer since it connected, so its "
                            "state is not known; try again in a moment")

    def _refuse_during_a_job(self, action: str) -> None:
        """Fail closed: act only on a status report, sent on the current connection, that names a
        job state in which no job is active."""
        self._await_first_report(action)
        state = protocol.job_state(self._link.session.snapshot())
        if state in protocol.ACTIVE_JOB_STATES:
            raise ToolError(f"cannot {action} while a job is active: the printer reports the job state {state}")
        if state not in protocol.ENDED_JOB_STATES:
            raise ToolError(f"cannot {action}: the printer reports the job state {state}, so whether a job is "
                            f"active is not known (acting needs {' or '.join(protocol.ENDED_JOB_STATES)})")

    @contextlib.contextmanager
    def _one_mutating_at_a_time(self):
        """Held from a tool's job-state check until its command is confirmed, on one server for one
        printer. Tools run in worker threads, so without it two mutating calls issued in parallel
        both read the same reported state and both pass their checks - e.g. two `start_print`
        calls each see IDLE and each start the print. Held by every tool whose decision reads the
        reported job state (`_refuse_during_a_job`, `_change_job`)."""
        with self._mutating:
            yield

    def _fans(self, state: dict) -> dict:
        return {fan: protocol.fan_percent(state, fan) for fan in protocol.FAN_WORDS}

    def _loading_temperature(self, celsius: Any) -> None:
        _whole_number("nozzle_celsius", celsius, 1, self._config.nozzle_max_c, " degrees Celsius")

    def _tray_numbers(self, ams: Any, tray: Any) -> None:
        _whole_number("ams", ams, 0, MAX_AMS_UNITS - 1)
        _whole_number("tray", tray, 0, protocol.TRAYS_PER_AMS - 1)

    def _ams_tray(self, state: dict, ams: Any, tray: Any) -> dict:
        self._tray_numbers(ams, tray)
        unit = next((unit for unit in protocol.ams_units(state) if unit["ams"] == ams), None)
        if unit is None:
            raise ToolError(f"the printer reports no AMS {ams}")
        described = next((entry for entry in unit["trays"] if entry["tray"] == tray), None)
        if described is None:
            raise ToolError(f"the printer reports no tray {tray} in AMS {ams}")
        return described

    def _ams_mapping(self, use_ams: bool, ams_mapping: Any) -> list[int]:
        if not use_ams:
            if ams_mapping:
                raise ToolError("ams_mapping needs use_ams true")
            return []
        highest = MAX_AMS_UNITS * protocol.TRAYS_PER_AMS - 1
        if (not isinstance(ams_mapping, list) or not 1 <= len(ams_mapping) <= highest + 1
                or any(isinstance(entry, bool) or not isinstance(entry, int) or not -1 <= entry <= highest
                       for entry in ams_mapping)):
            raise ToolError(f"ams_mapping must list 1 to {highest + 1} tray numbers, each -1 to {highest}, "
                            "when use_ams is true")
        return ams_mapping

    def _mounted_file(self, path: str) -> Path:
        """The file `path` names inside the mounted files folder, checked to exist and to be at most
        MAX_MOUNTED_UPLOAD_BYTES (from its size on disk, before anything reads it)."""
        refused = ToolError(f"path must name a file inside the mounted files folder ({self._config.files_dir})")
        if not isinstance(path, str) or "\x00" in path:
            raise refused
        root = self._config.files_dir.resolve()
        candidate = (root / path).resolve()
        if candidate == root or not candidate.is_relative_to(root):
            raise refused
        if not candidate.is_file():
            raise ToolError(f"no such file in the mounted files folder: {Path(path).as_posix()}")
        if candidate.stat().st_size > MAX_MOUNTED_UPLOAD_BYTES:
            raise ToolError(f"{Path(path).as_posix()} is too large: a print file is at most "
                            f"{MAX_MOUNTED_UPLOAD_BYTES} bytes")
        return candidate

    def _decoded(self, content_base64: str) -> bytes:
        too_large = ToolError(f"content_base64 is too large: at most {MAX_BASE64_UPLOAD_BYTES} bytes decoded; "
                              "put a larger file in the mounted files folder and pass path")
        if not isinstance(content_base64, str) or len(content_base64) > MAX_BASE64_UPLOAD_BYTES * 2:
            raise too_large
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError):
            raise ToolError("content_base64 is not valid base64") from None
        if len(content) > MAX_BASE64_UPLOAD_BYTES:
            raise too_large
        return content
