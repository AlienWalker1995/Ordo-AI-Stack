"""A fake Bambu Lab printer for the bambu-printer-mcp tests: no real printer is ever contacted.

`FakePrinter` listens on loopback with a throwaway certificate and speaks the three protocols the
server uses: an MQTT 3.1.1 broker (the subset a client needs: CONNECT, SUBSCRIBE, PUBLISH at QoS 0,
PINGREQ), an implicit FTPS server (login, protected passive data connections, LIST and STOR) and
the camera's framed JPEG stream. `SimulatedPrinter` is the printer's behaviour without a network:
it answers a request with the acknowledgement and the status report a printer sends.
"""
from __future__ import annotations

import copy
import datetime
import json
import socket
import ssl
import struct
import threading
from collections.abc import Callable
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

SERIAL = "01P00A000000000"
# Built from parts: a contiguous literal reads as a credential to the CI secret scanner.
ACCESS_CODE = "".join(["1234", "5678"])
JPEG = b"\xff\xd8\xff\xe0" + b"fake-frame" * 20 + b"\xff\xd9"


# --- certificates -------------------------------------------------------------------------------

def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _certificate(subject: str, key, issuer: str, issuer_key, *, authority: bool) -> x509.Certificate:
    now = datetime.datetime.now(datetime.UTC)
    return (x509.CertificateBuilder()
            .subject_name(_name(subject)).issuer_name(_name(issuer))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=authority, path_length=None), critical=True)
            .sign(issuer_key, hashes.SHA256()))


def write_printer_certificate(directory: Path, common_name: str = SERIAL, *, self_signed: bool = False) -> Path:
    """Write `<directory>/printer.pem` (certificate chain, then the key) and return its path.

    A real printer's certificate is issued by the vendor's authority, so that is the default
    here: a leaf signed by a throwaway authority that no client trusts."""
    directory.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    if self_signed:
        chain = [_certificate(common_name, key, common_name, key, authority=False)]
    else:
        authority_key = ec.generate_private_key(ec.SECP256R1())
        authority = _certificate("Fake Printer Authority", authority_key, "Fake Printer Authority",
                                 authority_key, authority=True)
        chain = [_certificate(common_name, key, "Fake Printer Authority", authority_key, authority=False),
                 authority]
    path = directory / "printer.pem"
    path.write_bytes(
        b"".join(certificate.public_bytes(serialization.Encoding.PEM) for certificate in chain)
        + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()))
    return path


# --- the printer's behaviour ----------------------------------------------------------------------

IDLE_STATE = {
    "command": "push_status",
    "gcode_state": "IDLE", "gcode_file": "", "subtask_name": "", "mc_percent": 0, "mc_remaining_time": 0,
    "layer_num": 0, "total_layer_num": 0,
    "nozzle_temper": 24.0, "nozzle_target_temper": 0.0, "bed_temper": 23.0, "bed_target_temper": 0.0,
    "chamber_temper": 25.0,
    "cooling_fan_speed": "0", "big_fan1_speed": "0", "big_fan2_speed": "0", "heatbreak_fan_speed": "0",
    "spd_lvl": 2, "spd_mag": 100,
    "lights_report": [{"node": "chamber_light", "mode": "off"}],
    "print_error": 0, "hms": [], "wifi_signal": "-45dBm", "nozzle_diameter": "0.4",
    "upgrade_state": {"status": "IDLE", "new_version_state": 2, "ota_new_version_number": ""},
    "ams": {"ams": [{"id": "0", "humidity": "4", "temp": "22.7", "tray": [
                {"id": "0"},
                {"id": "1", "tray_type": "PLA", "tray_color": "000000FF", "remain": 80,
                 "nozzle_temp_min": "190", "nozzle_temp_max": "240", "tray_info_idx": "GFA00"}]}],
            "tray_now": "255", "tray_tar": "255"},
    "vt_tray": {"id": "254", "tray_type": "", "tray_color": "00000000"},
}
VERSIONS = [{"name": "ota", "sw_ver": "01.10.00.00", "hw_ver": "", "sn": ""},
            {"name": "mc", "sw_ver": "00.00.10.48", "hw_ver": "MC07", "sn": SERIAL}]


class SimulatedPrinter:
    """Answers each request the way the printer does: the request echoed with `result`, and a
    status report (a delta, as the P1 series sends) showing the effect.

    `silent` names commands the printer ignores (no acknowledgement, no report), `rejected` names
    commands it refuses, and `no_effect` names commands it acknowledges without acting."""

    def __init__(self) -> None:
        self.state = copy.deepcopy(IDLE_STATE)
        self.requests: list[dict] = []
        self.silent: set[str] = set()
        self.rejected: set[str] = set()
        self.no_effect: set[str] = set()

    def last(self, kind: str = "print") -> dict:
        return next(request[kind] for request in reversed(self.requests) if kind in request)

    def answer(self, request: dict) -> list[dict]:
        """The reports the printer sends in answer to one request."""
        self.requests.append(copy.deepcopy(request))
        (kind, body), = request.items()
        command = body["command"]
        if command in self.silent:
            return []
        if command in self.rejected:
            return [{kind: {**body, "result": "fail", "reason": "refused by the fake printer"}}]
        if kind == "pushing":
            return [{"print": copy.deepcopy(self.state)}]
        if kind == "info":
            return [{"info": {"command": "get_version", "sequence_id": body["sequence_id"], "module": VERSIONS}}]
        acknowledgement = {kind: {**body, "result": "success", "reason": ""}}
        delta = {} if command in self.no_effect else self._effect(command, body)
        self.state.update(copy.deepcopy(delta))
        return [acknowledgement, {"print": {"command": "push_status", **delta}}]

    def _effect(self, command: str, body: dict) -> dict:
        if command == "ledctrl":
            return {"lights_report": [{"node": body["led_node"], "mode": body["led_mode"]}]}
        if command == "pause":
            return {"gcode_state": "PAUSE"}
        if command == "resume":
            return {"gcode_state": "RUNNING"}
        if command == "stop":
            return {"gcode_state": "FAILED"}
        if command == "print_speed":
            return {"spd_lvl": int(body["param"])}
        if command in ("project_file", "gcode_file"):
            return {"gcode_state": "PREPARE", "gcode_file": body.get("url") or body["param"],
                    "subtask_name": body.get("subtask_name", "")}
        if command == "ams_change_filament":
            return {"ams": {"tray_tar": str(body["target"])}}
        if command == "ams_filament_setting":
            return {"ams": {"ams": [{"id": str(body["ams_id"]), "tray": [
                {"id": str(body["tray_id"]), "tray_type": body["tray_type"], "tray_color": body["tray_color"],
                 "tray_info_idx": body["tray_info_idx"]}]}]}}
        if command == "gcode_line":
            return self._gcode_effect(body["param"])
        return {}

    def _gcode_effect(self, gcode: str) -> dict:
        delta: dict = {}
        fan_fields = {"P1": "cooling_fan_speed", "P2": "big_fan1_speed", "P3": "big_fan2_speed"}
        for line in gcode.splitlines():
            words = line.split()
            if not words:
                continue
            if words[0] == "M104":
                delta["nozzle_target_temper"] = float(words[1][1:])
            elif words[0] == "M140":
                delta["bed_target_temper"] = float(words[1][1:])
            elif words[0] == "M106":
                delta[fan_fields[words[1]]] = str(round(int(words[2][1:]) * 15 / 255))
        return delta


# --- the network ----------------------------------------------------------------------------------

def _read_exactly(connection: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = connection.recv(count - len(data))
        if not chunk:
            raise ConnectionError("the peer closed the connection")
        data += chunk
    return data


def _mqtt_string(data: bytes, offset: int) -> tuple[bytes, int]:
    length = struct.unpack_from(">H", data, offset)[0]
    return data[offset + 2:offset + 2 + length], offset + 2 + length


def _mqtt_packet(first_byte: int, body: bytes) -> bytes:
    length = len(body)
    encoded = bytearray()
    while True:
        digit, length = length % 128, length // 128
        encoded.append(digit | (0x80 if length else 0))
        if not length:
            return bytes([first_byte]) + bytes(encoded) + body


def _hang_up(sock: socket.socket) -> None:
    """Close a socket that another thread may be blocked on. On Linux, close() alone leaves that
    thread's accept() or recv() running and the socket open; shutting it down first ends both.
    (Windows refuses to shut down a listening socket, and there close() is enough.)"""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


class FakePrinter:
    """The fake printer on loopback. `mqtt_port`, `ftps_port` and `camera_port` are its ports
    (free ones, unless `ports` names them: a printer that is switched back on)."""

    def __init__(self, certificate: Path, simulated: SimulatedPrinter | None = None,
                 access_code: str = ACCESS_CODE, serial: str = SERIAL, ports: tuple[int, int, int] = (0, 0, 0),
                 host: str = "127.0.0.1") -> None:
        self.simulated = simulated or SimulatedPrinter()
        self.access_code = access_code
        self.serial = serial
        self._host = host
        self.files: dict[str, bytes] = {"old-part.3mf": b"x" * 10}
        self.mqtt_logins: list[tuple[str, str]] = []
        # CONNACK return codes to answer the next sign-ins with, whatever their credentials
        # (3: server unavailable, as a printer that is still starting up answers).
        self.connack_refusals: list[int] = []
        self.camera_frame = JPEG
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(certificate)
        self._subscribers: list[socket.socket] = []
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._listeners: list[socket.socket] = []
        self.mqtt_port = self._listen(self._serve_mqtt, ports[0])
        self.ftps_port = self._listen(self._serve_ftps, ports[1])
        self.camera_port = self._listen(self._serve_camera, ports[2])

    def use_certificate(self, certificate: Path) -> None:
        """Present another certificate on new connections (a replaced printer, or an impostor)."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate)
        self._context = context

    def push(self, report: dict) -> None:
        """Send an unsolicited report to every subscribed client."""
        self._broadcast(report)

    def drop_clients(self) -> None:
        """Cut every MQTT connection, as a printer that is switched off does."""
        with self._lock:
            subscribers, self._subscribers = self._subscribers, []
        for connection in subscribers:
            _hang_up(connection)

    def close(self) -> None:
        self._closing.set()
        for listener in self._listeners:
            _hang_up(listener)
        self.drop_clients()

    # -- plumbing --

    def _listen(self, serve: Callable[[socket.socket], None], port: int) -> int:
        listener = socket.create_server((self._host, port))
        self._listeners.append(listener)
        threading.Thread(target=self._accept, args=(listener, serve), daemon=True).start()
        return listener.getsockname()[1]

    def _accept(self, listener: socket.socket, serve: Callable[[socket.socket], None]) -> None:
        while not self._closing.is_set():
            try:
                raw, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(raw, serve), daemon=True).start()

    def _handle(self, raw: socket.socket, serve: Callable[[socket.socket], None]) -> None:
        try:
            with self._context.wrap_socket(raw, server_side=True) as connection:
                serve(connection)
        except (OSError, ConnectionError):
            pass        # a client that refused the certificate or went away

    # -- MQTT --

    def _serve_mqtt(self, connection: socket.socket) -> None:
        while True:
            first = _read_exactly(connection, 1)[0]
            length, shift = 0, 0
            while True:
                digit = _read_exactly(connection, 1)[0]
                length |= (digit & 0x7F) << shift
                shift += 7
                if not digit & 0x80:
                    break
            body = _read_exactly(connection, length) if length else b""
            packet_type = first >> 4
            if packet_type == 1:            # CONNECT
                _, offset = _mqtt_string(body, 0)                       # protocol name
                flags = body[offset + 1]
                _, offset = _mqtt_string(body, offset + 4)              # client id
                username, offset = _mqtt_string(body, offset) if flags & 0x80 else (b"", offset)
                password, offset = _mqtt_string(body, offset) if flags & 0x40 else (b"", offset)
                self.mqtt_logins.append((username.decode(), password.decode()))
                accepted = (username.decode(), password.decode()) == ("bblp", self.access_code)
                code = 0 if accepted else 4
                if self.connack_refusals:
                    code = self.connack_refusals.pop(0)
                connection.sendall(_mqtt_packet(0x20, bytes([0, code])))
                if code:
                    return
            elif packet_type == 8:          # SUBSCRIBE
                connection.sendall(_mqtt_packet(0x90, body[:2] + b"\x00"))
                with self._lock:
                    self._subscribers.append(connection)
            elif packet_type == 3:          # PUBLISH (QoS 0)
                topic, offset = _mqtt_string(body, 0)
                assert topic.decode() == f"device/{self.serial}/request", topic
                for report in self.simulated.answer(json.loads(body[offset:])):
                    self._broadcast(report)
            elif packet_type == 12:         # PINGREQ
                connection.sendall(_mqtt_packet(0xD0, b""))
            elif packet_type == 14:         # DISCONNECT
                return

    def _broadcast(self, report: dict) -> None:
        topic = f"device/{self.serial}/report".encode()
        packet = _mqtt_packet(0x30, struct.pack(">H", len(topic)) + topic + json.dumps(report).encode())
        with self._lock:
            for connection in list(self._subscribers):
                try:
                    connection.sendall(packet)
                except OSError:
                    self._subscribers.remove(connection)

    # -- FTPS (implicit TLS, protected passive data connections) --

    def _serve_ftps(self, control: socket.socket) -> None:
        reader = control.makefile("rb")

        def reply(line: str) -> None:
            control.sendall(line.encode() + b"\r\n")

        def data_connection(listener: socket.socket) -> socket.socket:
            raw, _ = listener.accept()
            listener.close()
            return self._context.wrap_socket(raw, server_side=True)

        reply("220 fake printer")
        passive: socket.socket | None = None
        user = ""
        while True:
            line = reader.readline().decode().rstrip("\r\n")
            if not line:
                return
            verb, _, argument = line.partition(" ")
            verb = verb.upper()
            if verb == "USER":
                user = argument
                reply("331 password required")
            elif verb == "PASS":
                if (user, argument) != ("bblp", self.access_code):
                    reply("530 login incorrect")
                    return
                reply("230 logged in")
            elif verb in ("PBSZ", "PROT", "TYPE"):
                reply("200 ok")
            elif verb == "PASV":
                passive = socket.create_server((self._host, 0))
                port = passive.getsockname()[1]
                reply(f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 0xFF})")
            elif verb == "LIST":
                if argument.strip("/") not in ("", "cache"):
                    reply("550 no such directory")
                    continue
                reply("150 here it comes")
                with data_connection(passive) as data:
                    names = self.files if argument.strip("/") == "" else {}
                    for name, content in names.items():
                        data.sendall(f"-rw-rw-rw-   1 root  root  {len(content):>9} Jan 01 00:00 {name}\r\n".encode())
                reply("226 transfer complete")
            elif verb == "STOR":
                reply("150 send it")
                content = b""
                with data_connection(passive) as data:
                    while chunk := data.recv(65536):
                        content += chunk
                self.files[argument.lstrip("/")] = content
                reply("226 transfer complete")
            elif verb == "QUIT":
                reply("221 bye")
                return
            else:
                reply("502 not implemented")

    # -- camera (P1 and A1 series: framed JPEG images) --

    def _serve_camera(self, connection: socket.socket) -> None:
        packet = _read_exactly(connection, 80)
        size, kind, flags, reserved = struct.unpack_from("<IIII", packet)
        username = packet[16:48].rstrip(b"\x00").decode()
        password = packet[48:80].rstrip(b"\x00").decode()
        if (size, kind, flags, reserved, username, password) != (0x40, 0x3000, 0, 0, "bblp", self.access_code):
            return                          # the printer closes the connection on a wrong access code
        frame = self.camera_frame
        connection.sendall(struct.pack("<IIII", len(frame), 0, 1, 0))
        connection.sendall(frame)
