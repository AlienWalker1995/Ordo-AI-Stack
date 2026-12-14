"""The bambu-printer-mcp protocol client against a fake printer (tests/bambu_printer_fakes.py):
a fake MQTT broker, a fake FTPS server and a fake camera, all over TLS on loopback. No real
printer is contacted.

Covered here: the wire formats (`protocol.py`), the certificate pin (`tls.py`), and the link
(`link.py`): merging the P1 series' partial reports into cached state, and confirming a command
from the printer's acknowledgement and its next report, including the timeout.
"""
from __future__ import annotations

import io
import ssl
import struct
import sys
import time
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "services" / "bambu-printer-mcp"
sys.path.insert(0, str(SERVICE))

from bambu_printer import link as link_module  # noqa: E402
from bambu_printer import protocol, tls  # noqa: E402
from bambu_printer.config import load_config  # noqa: E402

from bambu_printer_fakes import (  # noqa: E402
    ACCESS_CODE,
    JPEG,
    SERIAL,
    FakePrinter,
    SimulatedPrinter,
    write_printer_certificate,
)


@pytest.fixture
def printer(tmp_path):
    fake = FakePrinter(write_printer_certificate(tmp_path / "printer"))
    yield fake
    fake.close()


def _config(tmp_path, **site):
    state = tmp_path / "state"
    files = tmp_path / "files"
    state.mkdir(exist_ok=True)
    files.mkdir(exist_ok=True)
    env = {"BAMBU_HOST": "127.0.0.1", "BAMBU_MODEL": "P1S", "BAMBU_SERIAL": SERIAL,
           "BAMBU_STATE_DIR": str(state), "BAMBU_FILES_DIR": str(files), **site}
    return load_config(env, ACCESS_CODE)


def _link(tmp_path, printer, **site):
    config = _config(tmp_path, **site)
    ports = link_module.Ports(mqtt=printer.mqtt_port, ftps=printer.ftps_port, camera=printer.camera_port)
    return link_module.PrinterLink(config, ports=ports, retry_seconds=0.1)


@pytest.fixture
def connected(tmp_path, printer):
    link = _link(tmp_path, printer)
    link.start()
    assert link.session.wait_until_connected(10), link.connection()
    yield link
    link.close()


def _wait(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


# --- merging partial reports ---------------------------------------------------------------------

def test_a_partial_report_changes_only_what_it_names():
    state = {"gcode_state": "IDLE", "nozzle_temper": 24.0, "upgrade_state": {"status": "IDLE", "progress": "0"}}
    protocol.merge_report(state, {"nozzle_temper": 31.5, "upgrade_state": {"progress": "40"}})
    assert state == {"gcode_state": "IDLE", "nozzle_temper": 31.5,
                     "upgrade_state": {"status": "IDLE", "progress": "40"}}


def test_a_list_without_ids_is_replaced_whole():
    state = {"hms": [{"attr": 1, "code": 2}], "lights_report": [{"node": "chamber_light", "mode": "off"}]}
    protocol.merge_report(state, {"hms": [], "lights_report": [{"node": "chamber_light", "mode": "on"}]})
    assert state == {"hms": [], "lights_report": [{"node": "chamber_light", "mode": "on"}]}


def test_ams_units_and_trays_merge_by_id():
    state = {"ams": {"tray_now": "255", "ams": [{"id": "0", "humidity": "4", "tray": [
        {"id": "0", "tray_type": "PLA", "remain": 80}, {"id": "1", "tray_type": "PETG", "remain": 50}]}]}}
    protocol.merge_report(state, {"ams": {"tray_now": "1", "ams": [{"id": "0", "tray": [{"id": "1", "remain": 49}]}]}})
    assert state == {"ams": {"tray_now": "1", "ams": [{"id": "0", "humidity": "4", "tray": [
        {"id": "0", "tray_type": "PLA", "remain": 80}, {"id": "1", "tray_type": "PETG", "remain": 49}]}]}}


def test_a_tray_reported_with_only_its_id_is_an_emptied_slot():
    # The printer reports a slot whose spool was removed as a bare {"id": n}: the old filament
    # must not stay in the cache.
    state = {"ams": {"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "PLA", "remain": 80}]}]}}
    protocol.merge_report(state, {"ams": {"ams": [{"id": "0", "tray": [{"id": "0"}]}]}})
    assert state == {"ams": {"ams": [{"id": "0", "tray": [{"id": "0"}]}]}}


def test_a_new_ams_unit_is_added():
    state = {"ams": {"ams": [{"id": "0", "tray": []}]}}
    protocol.merge_report(state, {"ams": {"ams": [{"id": "1", "tray": [{"id": "0"}]}]}})
    assert [unit["id"] for unit in state["ams"]["ams"]] == ["0", "1"]


# --- wire formats ----------------------------------------------------------------------------------

def test_the_light_request_is_the_payload_the_printer_accepted():
    assert protocol.chamber_light("on") == {"system": {
        "command": "ledctrl", "led_node": "chamber_light", "led_mode": "on",
        "led_on_time": 500, "led_off_time": 500, "loop_times": 0, "interval_time": 0}}


def test_a_project_print_names_the_plate_and_the_file_on_the_sd_card():
    request = protocol.project_file("part.3mf", plate=2, bed_leveling=True, flow_calibration=False,
                                    vibration_calibration=True, timelapse=False, use_ams=True, ams_mapping=[1, 0])
    body = request["print"]
    assert body["command"] == "project_file"
    assert body["param"] == "Metadata/plate_2.gcode"
    assert body["url"] == "file:///sdcard/part.3mf"
    assert body["subtask_name"] == "part.3mf"
    assert (body["bed_leveling"], body["auto_bed_leveling"]) == (True, 1)
    assert (body["flow_cali"], body["extrude_cali_flag"]) == (False, 0)
    assert (body["use_ams"], body["ams_mapping"]) == (True, [1, 0])
    assert (body["project_id"], body["profile_id"], body["task_id"], body["subtask_id"]) == ("0", "0", "0", "0")


def test_gcode_for_temperatures_fans_and_motion():
    assert protocol.gcode_nozzle_temperature(215) == "M104 S215\n"
    assert protocol.gcode_bed_temperature(60) == "M140 S60\n"
    assert protocol.gcode_fan("part", 100) == "M106 P1 S255\n"
    assert protocol.gcode_fan("aux", 50) == "M106 P2 S128\n"
    assert protocol.gcode_fan("chamber", 0) == "M106 P3 S0\n"
    assert protocol.GCODE_HOME == "G28\n"
    move = protocol.gcode_move("Z", -10)
    assert "G91" in move and "G1 Z-10.0 F900" in move and move.endswith("M211 R\n")
    assert "G1 X25.0 F3000" in protocol.gcode_move("X", 25)


def test_the_camera_sign_in_packet_is_eighty_bytes_of_header_user_and_code():
    packet = protocol.camera_sign_in(ACCESS_CODE)
    assert len(packet) == 80
    assert struct.unpack_from("<IIII", packet) == (0x40, 0x3000, 0, 0)
    assert packet[16:48] == b"bblp" + b"\x00" * 28
    assert packet[48:80] == ACCESS_CODE.encode() + b"\x00" * (32 - len(ACCESS_CODE))


def test_a_camera_frame_must_be_a_whole_jpeg():
    def reader(data):
        stream = io.BytesIO(data)
        return stream.read

    whole = struct.pack("<IIII", len(JPEG), 0, 1, 0) + JPEG
    assert protocol.read_camera_frame(reader(whole)) == JPEG
    truncated = JPEG[:-2] + b"xx"
    with pytest.raises(protocol.ProtocolError, match="JPEG"):
        protocol.read_camera_frame(reader(struct.pack("<IIII", len(truncated), 0, 1, 0) + truncated))
    with pytest.raises(protocol.ProtocolError, match="size"):
        protocol.read_camera_frame(reader(struct.pack("<IIII", 64 * 1024 * 1024, 0, 1, 0)))


def test_a_directory_listing_is_parsed_into_names_and_sizes():
    lines = ["-rw-rw-rw-   1 root  root      12345 Jan 01 00:00 two words.3mf",
             "drwxrwxrwx   1 root  root          0 Jan 01 00:00 cache"]
    assert protocol.parse_listing(lines) == [
        {"name": "two words.3mf", "size": 12345, "directory": False},
        {"name": "cache", "size": 0, "directory": True}]


def test_the_error_list_is_given_as_the_codes_the_vendor_documents():
    state = {"print_error": 0, "hms": [{"attr": 0x03000100, "code": 0x00010004}]}
    assert protocol.errors(state)["hms"] == [{"code": "HMS_0300_0100_0001_0004", "attr": 0x03000100,
                                              "raw_code": 0x00010004}]


# --- the certificate pin ---------------------------------------------------------------------------

def _store(tmp_path, printer, **kwargs):
    state = tmp_path / "pins"
    state.mkdir(exist_ok=True)
    return tls.CertificateStore(state, "127.0.0.1", printer.mqtt_port, timeout=5, **kwargs)


def test_the_first_connection_records_the_certificate(tmp_path, printer):
    store = _store(tmp_path, printer, expected_serial=SERIAL)
    pinned = store.pinned()
    assert pinned.common_name == SERIAL
    assert pinned.sha256 == store.presented_sha256()
    assert (tmp_path / "pins" / tls.PIN_FILE).is_file()


def test_the_serial_is_read_from_the_certificate_when_none_is_configured(tmp_path, printer):
    assert _store(tmp_path, printer).pinned().common_name == SERIAL


def test_a_certificate_issued_to_another_serial_is_refused(tmp_path, printer):
    store = _store(tmp_path, printer, expected_serial="01P00A999999999")
    with pytest.raises(tls.CertificateError, match="BAMBU_SERIAL"):
        store.pinned()
    assert not (tmp_path / "pins" / tls.PIN_FILE).exists()


def test_a_certificate_other_than_the_configured_fingerprint_is_refused(tmp_path, printer):
    with pytest.raises(tls.CertificateError, match="BAMBU_CERT_SHA256"):
        _store(tmp_path, printer, expected_sha256="0" * 64).pinned()


def test_the_configured_fingerprint_is_accepted(tmp_path, printer):
    fingerprint = _store(tmp_path, printer).presented_sha256()
    assert _store(tmp_path, printer, expected_sha256=fingerprint).pinned().sha256 == fingerprint


@pytest.mark.parametrize("self_signed", [False, True])
def test_the_pinned_context_accepts_the_printer_and_no_other_certificate(tmp_path, printer, self_signed):
    printer.use_certificate(write_printer_certificate(tmp_path / "first", self_signed=self_signed))
    pinned = _store(tmp_path, printer, expected_serial=SERIAL).pinned()
    context = tls.pinned_context(pinned.pem)
    assert context.verify_mode == ssl.CERT_REQUIRED

    def handshake():
        import socket
        with socket.create_connection(("127.0.0.1", printer.mqtt_port), timeout=5) as raw, \
                context.wrap_socket(raw) as connection:
            return connection.version()

    assert handshake() == "TLSv1.2"
    # Another certificate with the same serial as its common name: an impostor, or a replaced printer.
    printer.use_certificate(write_printer_certificate(tmp_path / "second", self_signed=self_signed))
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake()


def test_a_recorded_pin_survives_a_restart_and_still_refuses_a_changed_certificate(tmp_path, printer):
    first = _store(tmp_path, printer, expected_serial=SERIAL).pinned()
    printer.use_certificate(write_printer_certificate(tmp_path / "second"))
    restarted = _store(tmp_path, printer, expected_serial=SERIAL)
    assert restarted.pinned() == first                      # the record, not what is presented now
    assert restarted.presented_sha256() != first.sha256


def test_configuring_the_new_fingerprint_pins_the_replaced_printer(tmp_path, printer):
    first = _store(tmp_path, printer).pinned()
    printer.use_certificate(write_printer_certificate(tmp_path / "second"))
    new_fingerprint = _store(tmp_path, printer).presented_sha256()
    pinned = _store(tmp_path, printer, expected_sha256=new_fingerprint).pinned()
    assert pinned.sha256 == new_fingerprint != first.sha256


# --- the link: MQTT ---------------------------------------------------------------------------------

def test_connecting_signs_in_and_caches_the_full_state_and_the_versions(connected, printer):
    assert printer.mqtt_logins == [("bblp", ACCESS_CODE)]
    assert _wait(lambda: connected.session.versions())
    assert connected.session.snapshot()["gcode_state"] == "IDLE"
    assert [module["name"] for module in connected.session.versions()] == ["ota", "mc"]
    sent = [next(iter(request)) for request in printer.simulated.requests]
    assert sorted(sent) == ["info", "pushing"]
    assert connected.connection()["connected"] is True
    assert connected.connection()["serial"] == SERIAL


def test_a_partial_report_from_the_printer_is_merged_into_the_cache(connected, printer):
    printer.push({"print": {"command": "push_status", "nozzle_temper": 201.5}})
    assert _wait(lambda: connected.session.snapshot().get("nozzle_temper") == 201.5)
    assert connected.session.snapshot()["gcode_state"] == "IDLE"      # the rest is kept


def test_a_command_is_confirmed_by_the_acknowledgement_and_the_next_report(connected, printer):
    confirmation = connected.session.confirm(
        protocol.chamber_light("on"), effect=lambda state: protocol.light_mode(state) == "on", timeout=5)
    assert confirmation.acknowledgement["result"] == "success"
    assert protocol.light_mode(confirmation.state) == "on"
    assert printer.simulated.last("system")["led_mode"] == "on"
    assert printer.simulated.last("system")["sequence_id"] == confirmation.acknowledgement["sequence_id"]


def test_a_command_the_printer_refuses_is_an_error_with_its_reason(connected, printer):
    printer.simulated.rejected.add("ledctrl")
    with pytest.raises(link_module.CommandRejected, match="refused by the fake printer"):
        connected.session.confirm(protocol.chamber_light("on"),
                                  effect=lambda state: protocol.light_mode(state) == "on", timeout=5)


def test_a_command_the_printer_never_answers_times_out(connected, printer):
    printer.simulated.silent.add("ledctrl")
    started = time.monotonic()
    with pytest.raises(link_module.CommandTimeout, match="ledctrl"):
        connected.session.confirm(protocol.chamber_light("on"),
                                  effect=lambda state: protocol.light_mode(state) == "on", timeout=0.3)
    assert time.monotonic() - started < 3


def test_an_acknowledged_command_without_the_effect_times_out(connected, printer):
    printer.simulated.no_effect.add("ledctrl")
    with pytest.raises(link_module.CommandTimeout, match="did not report"):
        connected.session.confirm(protocol.chamber_light("on"),
                                  effect=lambda state: protocol.light_mode(state) == "on", timeout=0.3)


def test_a_wrong_access_code_is_reported_and_not_tried_again(tmp_path, printer):
    printer.access_code = "".join(["8765", "4321"])
    link = _link(tmp_path, printer)
    link.start()
    try:
        assert _wait(lambda: "refused" in link.connection()["detail"])
        assert link.connection()["connected"] is False
        time.sleep(2.5)                                     # longer than the client's first retry delay
        assert len(printer.mqtt_logins) == 1
        with pytest.raises(link_module.PrinterUnavailable):
            link.session.confirm(protocol.chamber_light("on"), timeout=0.3)
    finally:
        link.close()


def test_a_printer_that_is_not_ready_yet_is_tried_again(tmp_path, printer):
    # A printer that is booting or updating its firmware answers the sign-in with "server
    # unavailable". That is no reason to give up: the link must keep trying, and say why it waits.
    printer.connack_refusals = [3, 3]
    link = _link(tmp_path, printer)
    link.start()
    try:
        assert _wait(lambda: "not ready" in link.connection()["detail"], seconds=10), link.connection()
        assert "BAMBU_ACCESS_CODE" not in link.connection()["detail"]
        assert link.session.wait_until_connected(15), link.connection()
        assert len(printer.mqtt_logins) == 3
    finally:
        link.close()


def test_a_printer_that_is_off_is_unavailable_and_is_found_when_it_comes_back(tmp_path):
    certificate = write_printer_certificate(tmp_path / "printer")
    switched_off = FakePrinter(certificate)
    ports = (switched_off.mqtt_port, switched_off.ftps_port, switched_off.camera_port)
    switched_off.close()                                    # nothing listens on these ports now
    link = link_module.PrinterLink(_config(tmp_path), ports=link_module.Ports(*ports), retry_seconds=0.1)
    link.start()
    try:
        assert _wait(lambda: "not reachable" in link.connection()["detail"])
        assert link.connection()["connected"] is False
        with pytest.raises(link_module.PrinterUnavailable, match="not reachable"):
            link.session.confirm(protocol.chamber_light("on"), timeout=0.3)
        switched_on = FakePrinter(certificate, ports=ports)
        try:
            assert link.session.wait_until_connected(10), link.connection()
        finally:
            switched_on.close()
    finally:
        link.close()


def test_the_link_reconnects_after_the_printer_drops_the_connection(connected, printer):
    printer.drop_clients()
    assert _wait(lambda: connected.connection()["connected"] is False)
    assert _wait(lambda: connected.connection()["connected"] is True, seconds=15)
    assert len(printer.mqtt_logins) == 2


def test_a_changed_certificate_is_refused_and_named_in_the_status(connected, printer, tmp_path):
    printer.use_certificate(write_printer_certificate(tmp_path / "impostor"))
    printer.drop_clients()
    assert _wait(lambda: "certificate" in connected.connection()["detail"], seconds=15)
    status = connected.connection()
    assert status["connected"] is False
    assert status["presented_certificate_sha256"] != status["certificate_sha256"]
    assert len(printer.mqtt_logins) == 1                    # the access code was not sent to the impostor


# --- the link: FTPS and camera ----------------------------------------------------------------------

def test_files_on_the_printer_are_listed(connected, printer):
    assert connected.list_files("/") == [{"name": "old-part.3mf", "size": 10, "directory": False}]


def test_an_upload_arrives_whole(connected, printer):
    content = bytes(range(256)) * 400
    connected.upload_file("new part.3mf", io.BytesIO(content))
    assert printer.files["new part.3mf"] == content
    assert {"name": "new part.3mf", "size": len(content), "directory": False} in connected.list_files("/")


def test_a_source_that_cannot_be_read_is_not_blamed_on_the_printer(connected, printer):
    class VanishingFile(io.BytesIO):
        def read(self, *args):
            raise FileNotFoundError(2, "No such file or directory")

    with pytest.raises(link_module.SourceUnreadable, match="could not be read") as raised:
        connected.upload_file("gone.3mf", VanishingFile())
    assert "file service" not in str(raised.value)


def test_the_camera_returns_one_frame(connected, printer):
    assert connected.capture_frame() == JPEG


def test_the_camera_refusing_the_access_code_is_an_error(tmp_path, printer):
    link = _link(tmp_path, printer)
    printer.access_code = "".join(["8765", "4321"])
    with pytest.raises(link_module.PrinterUnavailable, match="camera"):
        link.capture_frame()


def test_file_and_camera_connections_refuse_a_changed_certificate(connected, printer, tmp_path):
    printer.use_certificate(write_printer_certificate(tmp_path / "impostor"))
    with pytest.raises(link_module.PrinterUnavailable, match="certificate"):
        connected.list_files("/")
    with pytest.raises(link_module.PrinterUnavailable, match="certificate"):
        connected.capture_frame()


def test_simulated_printer_is_the_same_behaviour_without_a_network():
    simulated = SimulatedPrinter()
    reports = simulated.answer({"print": {"command": "pause", "param": "", "sequence_id": "7"}})
    assert reports[0]["print"]["result"] == "success" and reports[1]["print"]["gcode_state"] == "PAUSE"
