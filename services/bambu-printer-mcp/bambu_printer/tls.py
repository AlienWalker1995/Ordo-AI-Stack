"""Trust for the printer's TLS certificate: one pinned certificate, never a disabled check.

The printer's certificate is issued by the vendor's own authority, which no public trust store
holds, and its subject common name is the printer's serial number. Instead of shipping vendor
authority files that go stale with every new model, this server pins the printer's own certificate:

- The first connection reads the certificate the printer presents (a TLS handshake, nothing else is
  sent), checks it against `BAMBU_CERT_SHA256` when the operator set one, checks that its common
  name is `BAMBU_SERIAL` when the operator set one, and records it in the state volume.
- Every later connection (MQTT, FTPS, camera) verifies the peer against that one certificate with
  the TLS library's own verifier. The access code is only ever sent over such a connection.

A printer that presents another certificate is refused until the operator sets `BAMBU_CERT_SHA256`
to the new fingerprint or removes the state volume.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import socket
import ssl
import threading
from pathlib import Path

PIN_FILE = "printer-certificate.json"


class CertificateError(Exception):
    """The printer's certificate is not the one this server trusts."""


@dataclasses.dataclass(frozen=True)
class PinnedCertificate:
    sha256: str
    common_name: str
    pem: str


def _tls12_client_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # The printers speak TLS 1.2, and some firmware never answers a TLS 1.3 hello (ha-bambulab
    # caps its contexts the same way).
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    # The identity check is the pin below, not a host name: the certificate names a serial number.
    context.check_hostname = False
    return context


def pinned_context(pem: str) -> ssl.SSLContext:
    """A client context that accepts exactly the certificate `pem` and no other."""
    context = _tls12_client_context()
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cadata=pem)
    # The pinned certificate is the printer's own, not an authority: let the verifier anchor on it.
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def fetch_certificate(host: str, port: int, timeout: float) -> bytes:
    """The certificate `host` presents, DER encoded. Only the TLS handshake happens: no credential
    is sent, and the caller decides whether the certificate is trusted."""
    context = _tls12_client_context()
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as raw, context.wrap_socket(raw) as tls:
        return tls.getpeercert(binary_form=True)


def _read_common_name(host: str, port: int, pem: str, timeout: float) -> str:
    """The subject common name of the certificate `pem`, read from a handshake verified against it."""
    with socket.create_connection((host, port), timeout=timeout) as raw, \
            pinned_context(pem).wrap_socket(raw) as tls:
        subject = tls.getpeercert().get("subject", ())
    for relative_name in subject:
        for key, value in relative_name:
            if key == "commonName":
                return value
    raise CertificateError("the printer's certificate has no subject common name")


class CertificateStore:
    """The pinned certificate of one printer, kept in the state volume."""

    def __init__(self, state_dir: Path, host: str, port: int, expected_serial: str = "",
                 expected_sha256: str = "", timeout: float = 10.0) -> None:
        self._path = state_dir / PIN_FILE
        self._host = host
        self._port = port
        self._expected_serial = expected_serial
        self._expected_sha256 = expected_sha256
        self._timeout = timeout
        self._pinned: PinnedCertificate | None = None
        self._lock = threading.Lock()

    def pinned(self) -> PinnedCertificate:
        """The trusted certificate: the recorded one, or the one established now.

        Raises `OSError` when the printer cannot be reached to establish it, and
        `CertificateError` when what it presents is not what the operator configured."""
        with self._lock:
            if self._pinned is None:
                recorded = self._load()
                if recorded is not None and self._operator_changed_the_printer(recorded):
                    recorded = None
                if recorded is None:
                    recorded = self._establish()
                    self._save(recorded)
                self._pinned = recorded
            return self._pinned

    def recorded(self) -> PinnedCertificate | None:
        """The trusted certificate if one is established already; never contacts the printer."""
        return self._pinned

    def presented_sha256(self) -> str:
        """The fingerprint of the certificate the printer presents right now (a diagnostic)."""
        return hashlib.sha256(fetch_certificate(self._host, self._port, self._timeout)).hexdigest()

    def _operator_changed_the_printer(self, recorded: PinnedCertificate) -> bool:
        if self._expected_sha256 and recorded.sha256 != self._expected_sha256:
            return True
        return bool(self._expected_serial) and recorded.common_name != self._expected_serial

    def _establish(self) -> PinnedCertificate:
        der = fetch_certificate(self._host, self._port, self._timeout)
        sha256 = hashlib.sha256(der).hexdigest()
        if self._expected_sha256 and sha256 != self._expected_sha256:
            raise CertificateError(f"the printer at {self._host} presents the certificate {sha256}, "
                                   "which is not the configured BAMBU_CERT_SHA256")
        pem = ssl.DER_cert_to_PEM_cert(der)
        common_name = _read_common_name(self._host, self._port, pem, self._timeout)
        if self._expected_serial and common_name != self._expected_serial:
            raise CertificateError(f"the certificate of the printer at {self._host} is issued to "
                                   f"{common_name!r}, which is not the configured BAMBU_SERIAL")
        return PinnedCertificate(sha256=sha256, common_name=common_name, pem=pem)

    def _load(self) -> PinnedCertificate | None:
        try:
            recorded = json.loads(self._path.read_text(encoding="utf-8"))
            return PinnedCertificate(sha256=str(recorded["sha256"]), common_name=str(recorded["common_name"]),
                                     pem=str(recorded["pem"]))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise CertificateError(f"the recorded certificate {self._path} cannot be read ({error}); "
                                   "remove the state volume to pin the printer again") from None

    def _save(self, certificate: PinnedCertificate) -> None:
        temporary = self._path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(dataclasses.asdict(certificate)), encoding="utf-8")
            os.replace(temporary, self._path)
        except OSError as error:
            raise CertificateError(f"the printer's certificate cannot be recorded in {self._path} "
                                   f"({error.strerror})") from None
