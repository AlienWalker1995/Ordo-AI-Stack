"""The Bambu Lab local protocol: every vendor-specific name, payload and byte layout lives here.

The vendor publishes no specification. What is below comes from two places, named per item:

- observed on a P1S (firmware 01.10.00.00, LAN Only Mode, Developer Mode on): the MQTT endpoint
  and sign-in, the two topics, `get_version`, `pushall`, the partial reports of the P1 series, and
  the `ledctrl` request with its acknowledgement;
- community sources, not verified here against a printer: the OpenBambuAPI documentation
  (github.com/Doridian/OpenBambuAPI: mqtt.md, video.md, ftp.md), and the ha-bambulab and
  bambulabs_api projects, whose payloads this module follows where the documentation is silent.

When the printer's protocol changes, this is the one file to change.
"""
from __future__ import annotations

import ftplib
import ssl
import struct
from collections.abc import Callable
from typing import Any

# --- endpoints and sign-in (MQTT observed; FTPS and camera from OpenBambuAPI) -------------------------

MQTT_PORT = 8883          # MQTT over TLS
FTPS_PORT = 990           # FTP over implicit TLS
CAMERA_PORT = 6000        # P1 and A1 series: JPEG frames over TLS
USERNAME = "bblp"         # every service; the password is the printer's LAN access code


def report_topic(serial: str) -> str:
    return f"device/{serial}/report"


def request_topic(serial: str) -> str:
    return f"device/{serial}/request"


class ProtocolError(Exception):
    """The printer sent something this module does not understand."""


# --- requests -------------------------------------------------------------------------------------
# A request is `{<type>: {"command": ..., ...}}`. The session adds `sequence_id`; the printer
# answers on the report topic with the same type, command and sequence_id plus `result`.

def get_version() -> dict:
    return {"info": {"command": "get_version"}}


def push_all() -> dict:
    """Ask for the full status. Not to be sent often: OpenBambuAPI warns that the P1P lags when
    it is asked more than once every few minutes, so the link sends it on connect only."""
    return {"pushing": {"command": "pushall"}}


def chamber_light(mode: str) -> dict:
    """`mode` is "on" or "off". The four timing fields belong to the flashing mode and must be
    present all the same."""
    return {"system": {"command": "ledctrl", "led_node": "chamber_light", "led_mode": mode,
                       "led_on_time": 500, "led_off_time": 500, "loop_times": 0, "interval_time": 0}}


def pause() -> dict:
    return {"print": {"command": "pause", "param": ""}}


def resume() -> dict:
    return {"print": {"command": "resume", "param": ""}}


def stop() -> dict:
    return {"print": {"command": "stop", "param": ""}}


SPEED_LEVELS = {"silent": 1, "standard": 2, "sport": 3, "ludicrous": 4}


def print_speed(level: str) -> dict:
    return {"print": {"command": "print_speed", "param": str(SPEED_LEVELS[level])}}


def gcode_line(gcode: str) -> dict:
    """Run G-code lines (newline separated, newline terminated)."""
    return {"print": {"command": "gcode_line", "param": gcode}}


def sd_card_url(filename: str) -> str:
    """Where a print job finds a file uploaded to the root of the SD card. The P1 and A1 series
    take `file:///sdcard/<name>` (ha-bambulab's LEGACY_SDCARD_PRINTERS); newer models take
    `ftp:///<name>` and are not supported by this server."""
    return f"file:///sdcard/{filename}"


def project_file(filename: str, *, plate: int, bed_leveling: bool, flow_calibration: bool,
                 vibration_calibration: bool, timelapse: bool, use_ams: bool, ams_mapping: list[int]) -> dict:
    """Print one plate of an uploaded `.3mf` project. Field names and the two integer twins
    (`auto_bed_leveling`, `extrude_cali_flag`) follow ha-bambulab's builder, which follows the
    vendor's slicer; the ids are "0" for a local print."""
    return {"print": {
        "command": "project_file",
        "param": f"Metadata/plate_{plate}.gcode",
        "url": sd_card_url(filename),
        "subtask_name": filename,
        "bed_type": "auto",
        "timelapse": timelapse,
        "bed_leveling": bed_leveling,
        "auto_bed_leveling": 1 if bed_leveling else 0,
        "flow_cali": flow_calibration,
        "extrude_cali_flag": 1 if flow_calibration else 0,
        "vibration_cali": vibration_calibration,
        "layer_inspect": False,
        "use_ams": use_ams,
        "ams_mapping": list(ams_mapping) if use_ams else [0],
        "profile_id": "0", "project_id": "0", "subtask_id": "0", "task_id": "0",
    }}


def gcode_file(filename: str) -> dict:
    """Print an uploaded plain `.gcode` file. The command takes an absolute path on the printer
    (OpenBambuAPI); `/sdcard` is where the P1 and A1 series mount the card."""
    return {"print": {"command": "gcode_file", "param": f"/sdcard/{filename}"}}


EXTERNAL_SPOOL_AMS_ID = 255
EXTERNAL_SPOOL_TRAY = 254     # the external spool as a tray number, in `tray_now` and as a load target
NO_TRAY = 255                 # nothing loaded; also the target of an unload
TRAYS_PER_AMS = 4


def load_from_ams(ams: int, tray: int, nozzle_celsius: int) -> dict:
    return _change_filament(ams_id=ams, slot_id=tray, target=ams * TRAYS_PER_AMS + tray, nozzle_celsius=nozzle_celsius)


def load_from_external_spool(nozzle_celsius: int) -> dict:
    return _change_filament(ams_id=EXTERNAL_SPOOL_AMS_ID, slot_id=0, target=EXTERNAL_SPOOL_TRAY,
                            nozzle_celsius=nozzle_celsius)


def unload(ams_id: int) -> dict:
    return _change_filament(ams_id=ams_id, slot_id=NO_TRAY, target=NO_TRAY, nozzle_celsius=0)


def _change_filament(*, ams_id: int, slot_id: int, target: int, nozzle_celsius: int) -> dict:
    """ha-bambulab's SWITCH_AMS_TEMPLATE (P1 series firmware 01.02.99.10 and later)."""
    return {"print": {"command": "ams_change_filament", "ams_id": ams_id, "slot_id": slot_id, "target": target,
                      "curr_temp": 0, "tar_temp": nozzle_celsius}}


AMS_ACTIONS = ("resume", "reset", "pause", "done")


def ams_control(action: str) -> dict:
    return {"print": {"command": "ams_control", "param": action}}


def ams_filament_setting(*, ams_id: int, tray_id: int, filament_id: str, material: str, color_rgba: str,
                         nozzle_min_celsius: int, nozzle_max_celsius: int) -> dict:
    return {"print": {"command": "ams_filament_setting", "ams_id": ams_id, "tray_id": tray_id,
                      "tray_info_idx": filament_id, "tray_color": color_rgba, "tray_type": material,
                      "nozzle_temp_min": nozzle_min_celsius, "nozzle_temp_max": nozzle_max_celsius}}


def acknowledgement_failed(acknowledgement: dict) -> bool:
    """A printer that refuses a request echoes it with a `result` other than success (case varies)."""
    result = acknowledgement.get("result")
    return result is not None and str(result).lower() != "success"


# --- G-code the tools send through `gcode_line` (ha-bambulab's commands.py and utils.py) --------------

GCODE_HOME = "G28\n"
FAN_WORDS = {"part": "P1", "aux": "P2", "chamber": "P3"}
JOG_AXES = ("X", "Y", "Z")


def gcode_nozzle_temperature(celsius: int) -> str:
    return f"M104 S{celsius}\n"


def gcode_bed_temperature(celsius: int) -> str:
    return f"M140 S{celsius}\n"


def gcode_fan(fan: str, percent: int) -> str:
    return f"M106 {FAN_WORDS[fan]} S{round(255 * percent / 100)}\n"


def gcode_move(axis: str, millimetres: int) -> str:
    """A relative move of one axis with the soft end stops kept on, then the previous mode restored."""
    feed_rate = 900 if axis == "Z" else 3000
    return ("M211 S\nM211 X1 Y1 Z1\nM1002 push_ref_mode\nG91 \n"
            f"G1 {axis}{millimetres}.0 F{feed_rate}\n"
            "M1002 pop_ref_mode\nM211 R\n")


# --- status reports ---------------------------------------------------------------------------------

def merge_report(state: dict, delta: dict) -> None:
    """Merge one `print` report into the cached state, in place.

    The P1 and A1 series send the full status only when asked (`pushall`); every other report
    names just what changed. A dictionary merges key by key. A list of items that carry an `id`
    (AMS units, their trays) merges item by item, and an item that carries nothing but its id
    (and `state`) is an emptied slot, which replaces what was cached. Any other list (errors,
    lights) is sent whole and replaces the cached one."""
    for key, value in delta.items():
        cached = state.get(key)
        if isinstance(value, dict) and isinstance(cached, dict):
            merge_report(cached, value)
        elif _has_ids(value) and _has_ids(cached):
            _merge_by_id(cached, value)
        else:
            state[key] = value


def _has_ids(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, dict) and "id" in item for item in value)


def _merge_by_id(cached: list[dict], incoming: list[dict]) -> None:
    for item in incoming:
        position = next((index for index, known in enumerate(cached) if known["id"] == item["id"]), None)
        if position is None:
            cached.append(item)
        elif set(item) <= {"id", "state"}:
            cached[position] = item
        else:
            merge_report(cached[position], item)


ACTIVE_JOB_STATES = ("PREPARE", "SLICING", "RUNNING", "PAUSE")
ENDED_JOB_STATES = ("IDLE", "FINISH", "FAILED")
_FAN_FIELDS = {"part": "cooling_fan_speed", "aux": "big_fan1_speed", "chamber": "big_fan2_speed"}
# A fan is reported as "0" to FAN_STEPS ("about 7 percent" steps); set_fan_speed maps a requested
# percent onto this scale when it checks the printer's answer (fan_level_for_percent).
FAN_STEPS = 15


def job_state(state: dict) -> str:
    return str(state.get("gcode_state", "unknown"))


def light_mode(state: dict) -> str:
    for light in state.get("lights_report", []):
        if light.get("node") == "chamber_light":
            return str(light.get("mode", "unknown"))
    return "unknown"


def fan_percent(state: dict, fan: str) -> int | None:
    try:
        return round(int(state[_FAN_FIELDS[fan]]) * 100 / FAN_STEPS)
    except (KeyError, TypeError, ValueError):
        return None


def fan_level_for_percent(percent: int) -> int:
    """The 0 to FAN_STEPS level a report carries after the printer was sent `percent`
    (`gcode_fan` sends S round(255*percent/100); the level is that value back on the report's
    scale). The vendor publishes no mapping spec, so callers accept the neighbouring levels too."""
    return round(round(255 * percent / 100) * FAN_STEPS / 255)


def speed_level(state: dict) -> str:
    names = {number: name for name, number in SPEED_LEVELS.items()}
    return names.get(state.get("spd_lvl"), "unknown")


def temperatures(state: dict) -> dict:
    return {
        "nozzle": {"current": state.get("nozzle_temper"), "target": state.get("nozzle_target_temper")},
        "bed": {"current": state.get("bed_temper"), "target": state.get("bed_target_temper")},
        "chamber": {"current": state.get("chamber_temper")},
    }


def progress(state: dict) -> dict:
    return {"percent": state.get("mc_percent"), "remaining_minutes": state.get("mc_remaining_time"),
            "layer": state.get("layer_num"), "total_layers": state.get("total_layer_num"),
            "file": state.get("gcode_file", ""), "task": state.get("subtask_name", "")}


def errors(state: dict) -> dict:
    """The print error code and the health (HMS) list, each HMS entry also as the code the vendor's
    wiki documents (`HMS_xxxx_xxxx_xxxx_xxxx`)."""
    health = []
    for entry in state.get("hms", []):
        attr, code = int(entry.get("attr", 0)), int(entry.get("code", 0))
        health.append({"code": f"HMS_{attr >> 16:04X}_{attr & 0xFFFF:04X}_{code >> 16:04X}_{code & 0xFFFF:04X}",
                       "attr": attr, "raw_code": code})
    return {"print_error": state.get("print_error", 0), "fail_reason": state.get("fail_reason", ""),
            "hms": health}


def loaded_tray(state: dict) -> str:
    return str(state.get("ams", {}).get("tray_now", NO_TRAY))


def target_tray(state: dict) -> str:
    return str(state.get("ams", {}).get("tray_tar", NO_TRAY))


def tray(raw: dict) -> dict:
    """One AMS tray, or the external spool, in plain names. A tray with no material is empty."""
    if not raw.get("tray_type"):
        return {"empty": True}
    described: dict[str, Any] = {"empty": False, "material": raw["tray_type"], "color": raw.get("tray_color", ""),
                                 "remaining_percent": raw.get("remain"), "filament_id": raw.get("tray_info_idx", "")}
    for name, field in (("nozzle_min_celsius", "nozzle_temp_min"), ("nozzle_max_celsius", "nozzle_temp_max")):
        if str(raw.get(field, "")).isdigit():
            described[name] = int(raw[field])
    return described


def ams_units(state: dict) -> list[dict]:
    units = []
    for unit in state.get("ams", {}).get("ams", []):
        units.append({"ams": int(unit["id"]), "humidity": unit.get("humidity"), "temperature": unit.get("temp"),
                      "trays": [{"tray": int(raw["id"]), **tray(raw)} for raw in unit.get("tray", [])]})
    return units


def external_spool(state: dict) -> dict:
    return tray(state.get("vt_tray", {}))


# --- camera (OpenBambuAPI video.md, "A1 and P1") ------------------------------------------------------

MAX_FRAME_BYTES = 8 * 1024 * 1024
_FRAME_HEADER_BYTES = 16


def camera_sign_in(access_code: str) -> bytes:
    """The 80 bytes sent once after connecting: payload size 0x40, type 0x3000, two zero words
    (little endian), then the user name and the access code, each padded with zeros to 32 bytes."""
    return (struct.pack("<IIII", 0x40, 0x3000, 0, 0)
            + USERNAME.encode("ascii").ljust(32, b"\x00")
            + access_code.encode("ascii").ljust(32, b"\x00"))


def read_camera_frame(read: Callable[[int], bytes]) -> bytes:
    """One JPEG image: a 16 byte header whose first word is the image size, then the image.
    `read(n)` returns up to n bytes, and nothing once the printer has closed the connection."""
    size = struct.unpack_from("<I", _read_exactly(read, _FRAME_HEADER_BYTES))[0]
    if not 0 < size <= MAX_FRAME_BYTES:
        raise ProtocolError(f"the camera announced a frame size of {size} bytes")
    image = _read_exactly(read, size)
    if not (image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9")):
        raise ProtocolError("the camera frame is not a whole JPEG image")
    return image


def _read_exactly(read: Callable[[int], bytes], count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = read(count - len(data))
        if not chunk:
            raise ProtocolError("the camera closed the connection (it does so on a wrong access code)")
        data += chunk
    return data


# --- files (OpenBambuAPI ftp.md; the three overrides follow bambulabs_api's ftp_client.py) ------------

class ImplicitFtps(ftplib.FTP_TLS):
    """FTP over implicit TLS, the way the printer serves it.

    The standard library's FTP_TLS is explicit (it upgrades a plain connection), so three things
    differ here: the control connection is wrapped in TLS as soon as it opens; a data connection
    resumes the control connection's TLS session, which the printer requires; and a data
    connection is closed without the TLS shutdown handshake, which the printer does not answer
    after an upload. Listing does the same, so it works whether or not the printer ends its side
    of a data connection cleanly."""

    def __init__(self, context: ssl.SSLContext, timeout: float) -> None:
        super().__init__(context=context, timeout=timeout)
        self._control: ssl.SSLSocket | None = None

    @property
    def sock(self):
        return self._control

    @sock.setter
    def sock(self, value) -> None:
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._control = value

    def ntransfercmd(self, cmd, rest=None):
        connection, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            connection = self.context.wrap_socket(connection, session=self.sock.session)
        return connection, size

    def storbinary(self, cmd, fp, blocksize=32768, callback=None, rest=None):
        self.voidcmd("TYPE I")
        connection = self.transfercmd(cmd, rest)
        try:
            while block := fp.read(blocksize):
                connection.sendall(block)
        finally:
            connection.close()
        return self.voidresp()

    def list_lines(self, directory: str) -> list[str]:
        """The lines of a `LIST` answer."""
        connection = self.transfercmd(f"LIST {directory}")
        try:
            with connection.makefile("r", encoding="utf-8", errors="replace") as lines:
                listing = [line.rstrip("\r\n") for line in lines]
        finally:
            connection.close()
        self.voidresp()
        return listing


def parse_listing(lines: list[str]) -> list[dict]:
    """A `LIST` answer in the long `ls -l` form: mode, links, owner, group, size, three date
    fields, then the name (which may contain spaces)."""
    entries = []
    for line in lines:
        fields = line.split(None, 8)
        if len(fields) != 9 or not fields[4].isdigit():
            raise ProtocolError(f"the printer's directory listing has an unexpected line: {line!r}")
        entries.append({"name": fields[8], "size": int(fields[4]), "directory": line.startswith("d")})
    return entries
