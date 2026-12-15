"""The connection to one printer: the MQTT session with its cached state, and the short-lived
FTPS and camera connections. Every connection is TLS against the pinned certificate (`tls.py`);
what goes over them is built and parsed by `protocol.py`.
"""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import ftplib
import json
import logging
import secrets
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, BinaryIO

import paho.mqtt.client as mqtt

from . import protocol
from .config import Config
from .tls import CertificateError, CertificateStore, PinnedCertificate, pinned_context

logger = logging.getLogger("bambu_printer")


class PrinterUnavailable(RuntimeError):
    """The printer cannot be reached, or refused the connection. A printer that is switched off
    is the ordinary cause."""


class CommandRejected(RuntimeError):
    """The printer answered a command with a result other than success."""


class CommandTimeout(TimeoutError):
    """The printer did not confirm a command in time."""


class SourceUnreadable(RuntimeError):
    """The local file to upload could not be read. The printer is not at fault."""


# The sign-in refusals that stay true until the operator changes the access code. Every other
# refusal (a printer that is booting or updating answers "Server unavailable") is retried.
_CREDENTIAL_REFUSALS = ("Bad user name or password", "Not authorized")


@dataclasses.dataclass(frozen=True)
class Ports:
    mqtt: int = protocol.MQTT_PORT
    ftps: int = protocol.FTPS_PORT
    camera: int = protocol.CAMERA_PORT


@dataclasses.dataclass(frozen=True)
class Confirmation:
    """What the printer sent back for one command."""
    acknowledgement: dict | None     # the printer's answer to the request, when one arrived
    state: dict                      # the merged status after it


class PrinterSession:
    """The printer's reported state and the commands awaiting an answer.

    Transport-free: `publish` sends one request, and whoever receives the printer's reports
    passes each to `handle_message`."""

    def __init__(self, publish: Callable[[dict], None]) -> None:
        self._publish = publish
        # Re-entrant, so a transport that answers inside `publish` (the tests' simulated printer)
        # can call `handle_message` on the same thread.
        self._changed = threading.Condition(threading.RLock())
        self._state: dict = {}
        self._versions: list[dict] = []
        self._awaited: dict[str, tuple[str, str]] = {}      # sequence id -> (type, command)
        self._acknowledgements: dict[str, dict] = {}
        self._sequence = 0
        self._reports = 0
        self._reports_at_connect = 0     # `_reports` when the current connection was made
        self._last_report_at: float | None = None
        self._connected = False
        self._detail = "not connected yet"

    # -- fed by the transport --

    def mark_connected(self) -> None:
        with self._changed:
            self._connected = True
            self._reports_at_connect = self._reports
            self._detail = ""
            self._changed.notify_all()

    def mark_disconnected(self, detail: str) -> None:
        with self._changed:
            self._connected = False
            self._detail = detail
            self._changed.notify_all()

    def handle_message(self, message: dict) -> None:
        """Take one message from the report topic: a status report, or the answer to a request."""
        with self._changed:
            for kind, body in message.items():
                if not isinstance(body, dict):
                    continue
                command = body.get("command")
                if kind == "print" and command == "push_status":
                    protocol.merge_report(self._state, {key: value for key, value in body.items()
                                                        if key not in ("command", "sequence_id")})
                    self._reports += 1
                    self._last_report_at = time.monotonic()
                elif kind == "info" and command == "get_version" and isinstance(body.get("module"), list):
                    self._versions = body["module"]
                sequence_id = str(body.get("sequence_id", ""))
                if self._awaited.get(sequence_id) == (kind, command):
                    self._acknowledgements[sequence_id] = body
            self._changed.notify_all()

    # -- read by the tools --

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def detail(self) -> str:
        return self._detail

    def wait_until_connected(self, timeout: float) -> bool:
        """Wait up to `timeout` seconds until the printer is connected and has sent a status report
        on this connection. A report from before a reconnect does not count: the printer may have
        changed in between (a job started from its own screen). True when that happened in time."""
        with self._changed:
            return self._changed.wait_for(self._reported_since_connect, timeout)

    def _reported_since_connect(self) -> bool:
        return self._connected and self._reports > self._reports_at_connect

    def snapshot(self) -> dict:
        with self._changed:
            return copy.deepcopy(self._state)

    def versions(self) -> list[dict]:
        with self._changed:
            return copy.deepcopy(self._versions)

    def seconds_since_last_report(self) -> float | None:
        with self._changed:
            return None if self._last_report_at is None else round(time.monotonic() - self._last_report_at, 1)

    def send(self, request: dict) -> None:
        """Send a request without waiting for its answer."""
        with self._changed:
            self._send(request, await_answer=False)

    def confirm(self, request: dict, effect: Callable[[dict], bool] | None = None, *,
                awaiting: str = "the expected state", timeout: float) -> Confirmation:
        """Send a request and wait for the printer to confirm it.

        Without `effect`, the confirmation is the printer's acknowledgement. With `effect` (a test
        on the reported state), it is the reported state passing that test, in something the
        printer sent after the request: its acknowledgement or a later status report. Either way an
        acknowledgement that reports a failure raises `CommandRejected`, and no confirmation
        within `timeout` seconds raises `CommandTimeout`."""
        with self._changed:
            if not self._connected:
                raise PrinterUnavailable(self._detail or "the printer is not connected")
            reports_before = self._reports
            sequence_id, command = self._send(request, await_answer=True)

            def settled() -> bool:
                acknowledgement = self._acknowledgements.get(sequence_id)
                if acknowledgement is not None and protocol.acknowledgement_failed(acknowledgement):
                    return True
                if effect is None:
                    return acknowledgement is not None
                heard_since = acknowledgement is not None or self._reports > reports_before
                return heard_since and effect(self._state)

            confirmed = self._changed.wait_for(settled, timeout)
            acknowledgement = self._acknowledgements.pop(sequence_id, None)
            del self._awaited[sequence_id]
            if acknowledgement is not None and protocol.acknowledgement_failed(acknowledgement):
                raise CommandRejected(f"the printer refused {command}: result {acknowledgement.get('result')!r}, "
                                      f"reason {acknowledgement.get('reason', '')!r}")
            if not confirmed:
                if effect is None:
                    raise CommandTimeout(f"the printer did not acknowledge {command} within {timeout:g} s")
                answered = "acknowledged it" if acknowledgement is not None else "did not acknowledge it"
                raise CommandTimeout(f"the printer did not report {awaiting} within {timeout:g} s after {command} "
                                     f"(it {answered})")
            return Confirmation(acknowledgement=copy.deepcopy(acknowledgement), state=copy.deepcopy(self._state))

    def _send(self, request: dict, *, await_answer: bool) -> tuple[str, str]:
        (kind, body), = request.items()
        self._sequence += 1
        sequence_id = str(self._sequence)
        if await_answer:
            self._awaited[sequence_id] = (kind, body["command"])
        self._publish({kind: {"sequence_id": sequence_id, **body}})
        return sequence_id, body["command"]


class PrinterLink:
    """One printer: the session kept alive over MQTT, plus file and camera access."""

    def __init__(self, config: Config, ports: Ports = Ports(), retry_seconds: float = 10.0,
                 network_timeout: float = 5.0) -> None:
        self._config = config
        self._ports = ports
        self._retry_seconds = retry_seconds
        self._network_timeout = network_timeout
        self._certificates = CertificateStore(config.state_dir, config.host, ports.mqtt,
                                              expected_serial=config.serial,
                                              expected_sha256=config.certificate_sha256, timeout=network_timeout)
        self.session = PrinterSession(self._publish)
        self._client: mqtt.Client | None = None
        self._serial = config.serial
        self._stopping = threading.Event()
        self._supervisor = threading.Thread(target=self._establish_then_connect, name="bambu-printer-link",
                                            daemon=True)

    # -- lifecycle --

    def start(self) -> None:
        self._supervisor.start()

    def close(self) -> None:
        self._stopping.set()
        if self._client is not None:
            self._client.disconnect()
            self._client.loop_stop()

    def _establish_then_connect(self) -> None:
        """Until the printer's certificate is pinned no credential may be sent, so wait for the
        printer here; after that the MQTT client connects and reconnects on its own thread."""
        while not self._stopping.is_set():
            try:
                pinned = self._certificates.pinned()
            except (OSError, CertificateError) as error:
                self.session.mark_disconnected(self._describe(error))
                self._stopping.wait(self._retry_seconds)
                continue
            self._serial = self._config.serial or pinned.common_name
            self._client = self._mqtt_client(pinned)
            self._client.connect_async(self._config.host, self._ports.mqtt, keepalive=60)
            self._client.loop_start()
            return

    def _mqtt_client(self, pinned: PinnedCertificate) -> mqtt.Client:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"ordo-{secrets.token_hex(4)}",
                             protocol=mqtt.MQTTv311)
        client.username_pw_set(protocol.USERNAME, self._config.access_code)
        client.tls_set_context(pinned_context(pinned.pem))
        # Only switches off paho's host name match (the certificate names a serial number, not a
        # host). The context above still requires the pinned certificate.
        client.tls_insecure_set(True)
        client.reconnect_delay_set(min_delay=1, max_delay=30)
        client.on_connect = self._on_connect
        client.on_connect_fail = self._on_connect_fail
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        return client

    # -- MQTT callbacks (the client's thread) --

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            if reason_code.getName() in _CREDENTIAL_REFUSALS:
                # A wrong access code stays wrong until the operator changes the secret, which
                # recreates this container: stop here instead of signing in with it again and again.
                self.session.mark_disconnected(f"the printer refused the MQTT sign-in ({reason_code}): "
                                               "check the BAMBU_ACCESS_CODE secret")
                client.disconnect()
                return
            # Anything else (a printer still starting up) passes: the client signs in again by itself.
            self.session.mark_disconnected(f"the printer is not ready for the MQTT sign-in ({reason_code}); "
                                           "trying again")
            return
        client.subscribe(protocol.report_topic(self._serial))
        self.session.mark_connected()
        self.session.send(protocol.get_version())
        self.session.send(protocol.push_all())
        logger.info("connected to the printer")

    def _on_connect_fail(self, client, userdata) -> None:
        # The MQTT client does not say why. connection() (the get_status tool) finds out which.
        self.session.mark_disconnected(
            f"the printer at {self._config.host} is not reachable, or presents another certificate than the "
            "pinned one: get_status tells which")

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        if not self._stopping.is_set() and self.session.connected:
            self.session.mark_disconnected(f"the connection to the printer was lost ({reason_code})")

    def _on_message(self, client, userdata, message) -> None:
        try:
            report = json.loads(message.payload)
        except ValueError:
            logger.warning("ignored a report that is not JSON (%d bytes)", len(message.payload))
            return
        if isinstance(report, dict):
            self.session.handle_message(report)

    def _publish(self, request: dict) -> None:
        if self._client is None:
            raise PrinterUnavailable(self.session.detail or "the printer is not connected")
        self._client.publish(protocol.request_topic(self._serial), json.dumps(request))

    # -- status --

    def connection(self) -> dict:
        """Whether the printer is reachable, and if not, why. Never raises."""
        status: dict[str, Any] = {"connected": self.session.connected, "detail": self.session.detail,
                                  "serial": self._serial,
                                  "seconds_since_last_report": self.session.seconds_since_last_report()}
        pinned = self._certificates.recorded()
        if pinned is None:
            return status
        status["certificate_sha256"] = pinned.sha256
        if not self.session.connected:
            # Tell a printer that is off from one that presents another certificate.
            try:
                presented = self._certificates.presented_sha256()
            except OSError as error:
                status["detail"] = status["detail"] or self._describe(error)
                return status
            if presented != pinned.sha256:
                status["presented_certificate_sha256"] = presented
                status["detail"] = self._certificate_changed()
        return status

    def _describe(self, error: Exception) -> str:
        if isinstance(error, CertificateError):
            return str(error)
        if isinstance(error, ssl.SSLCertVerificationError):
            return self._certificate_changed()
        return f"the printer at {self._config.host} is not reachable: {error}"

    def _certificate_changed(self) -> str:
        return ("the printer presents a certificate other than the pinned one, so nothing was sent to it. "
                "If the printer was replaced or reset, set BAMBU_CERT_SHA256 to its new fingerprint")

    # -- files and camera: one short connection per call --

    def list_files(self, directory: str) -> list[dict]:
        with self._ftps() as ftps:
            lines = ftps.list_lines(directory)
        return protocol.parse_listing(lines)

    def upload_file(self, name: str, stream: BinaryIO) -> None:
        """Upload `stream` as /`name`. A failure to read the stream raises SourceUnreadable; a
        failure of the printer's file service raises PrinterUnavailable. Either can leave a
        partial file on the printer."""
        with self._ftps() as ftps:
            ftps.storbinary(f"STOR /{name}", _LocalSource(stream))

    def capture_frame(self) -> bytes:
        try:
            context = pinned_context(self._certificates.pinned().pem)
            with socket.create_connection((self._config.host, self._ports.camera),
                                          timeout=self._network_timeout) as raw, \
                    context.wrap_socket(raw) as camera:
                camera.sendall(protocol.camera_sign_in(self._config.access_code))
                return protocol.read_camera_frame(camera.recv)
        except protocol.ProtocolError as error:
            raise PrinterUnavailable(f"the camera did not send a frame: {error}") from None
        except (OSError, CertificateError) as error:
            raise PrinterUnavailable(f"the camera is not available: {self._describe(error)}") from None

    @contextlib.contextmanager
    def _ftps(self) -> Iterator[protocol.ImplicitFtps]:
        """One signed-in FTPS connection with protected data connections."""
        ftps: protocol.ImplicitFtps | None = None
        try:
            context = pinned_context(self._certificates.pinned().pem)
            ftps = protocol.ImplicitFtps(context, self._network_timeout)
            ftps.connect(self._config.host, self._ports.ftps)
            ftps.login(protocol.USERNAME, self._config.access_code)
            ftps.prot_p()
            yield ftps
        except SourceUnreadable:
            raise
        except ftplib.Error as error:
            raise PrinterUnavailable(f"the printer's file service refused the request: {error}") from None
        except (OSError, EOFError, CertificateError) as error:
            raise PrinterUnavailable(
                f"the printer's file service is not available: {self._describe(error)}") from None
        finally:
            if ftps is not None:
                ftps.close()


class _LocalSource:
    """The file being uploaded, with read errors told apart from the printer's: an OSError while
    reading it is raised as SourceUnreadable, which _ftps passes through unchanged."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream

    def read(self, size: int = -1) -> bytes:
        try:
            return self._stream.read(size)
        except OSError as error:
            raise SourceUnreadable(f"the file to upload could not be read: {error}") from None
