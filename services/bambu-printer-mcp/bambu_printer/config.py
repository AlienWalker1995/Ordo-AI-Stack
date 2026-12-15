"""The server's configuration, read once from the container environment.

Every value comes from a `site:` key of the operator's `ordo.yaml` (plugin.yaml maps them), except
the access code, which is a file secret and is passed in by the caller.
"""
from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from pathlib import Path


class ConfigError(ValueError):
    """A configuration value is missing or not usable. The message names the site key."""


@dataclasses.dataclass(frozen=True)
class ModelLimits:
    """The vendor's published maximum temperatures for a printer model, in degrees Celsius."""
    nozzle_max_c: int
    bed_max_c: int


# The models this server supports: the P1 and A1 series, which share the camera protocol (JPEG
# frames on port 6000) and the SD card path of a print job. Maximums are the vendor's technical
# specifications ("Max Hot End Temperature", "Max Build Plate Temperature").
MODEL_LIMITS: dict[str, ModelLimits] = {
    "P1P": ModelLimits(nozzle_max_c=300, bed_max_c=100),
    "P1S": ModelLimits(nozzle_max_c=300, bed_max_c=100),
    "A1": ModelLimits(nozzle_max_c=300, bed_max_c=100),
    "A1MINI": ModelLimits(nozzle_max_c=300, bed_max_c=80),
}

_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_SERIAL = re.compile(r"[0-9A-Z]{8,32}")
_HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.:-]{0,253}[A-Za-z0-9])?")


@dataclasses.dataclass(frozen=True)
class Config:
    host: str
    model: str
    serial: str                  # "" = take it from the pinned certificate's common name
    certificate_sha256: str      # "" = trust the certificate seen on the first connection
    nozzle_max_c: int
    bed_max_c: int
    allowed_tools: tuple[str, ...]   # () = every tool
    state_dir: Path
    files_dir: Path
    access_code: str = dataclasses.field(repr=False)   # never printed with the rest


def normalise_fingerprint(text: str) -> str:
    """A SHA-256 certificate fingerprint as 64 lowercase hex digits (colons and spaces dropped)."""
    fingerprint = text.replace(":", "").replace(" ", "").lower()
    if not _FINGERPRINT.fullmatch(fingerprint):
        raise ConfigError("BAMBU_CERT_SHA256 must be the SHA-256 fingerprint of the printer's certificate: "
                          "64 hex digits, colons optional")
    return fingerprint


def _limit(env: Mapping[str, str], key: str, model_maximum: int) -> int:
    """An operator limit can lower the model's maximum, never raise it."""
    raw = env.get(key, "").strip()
    if not raw:
        return model_maximum
    if not raw.isdigit() or not 0 < int(raw) <= model_maximum:
        raise ConfigError(f"{key} must be a whole number of degrees Celsius from 1 to {model_maximum} "
                          f"(the model's maximum); got {raw!r}")
    return int(raw)


def load_config(env: Mapping[str, str], access_code: str) -> Config:
    host = env.get("BAMBU_HOST", "").strip()
    if not _HOST.fullmatch(host):
        raise ConfigError("BAMBU_HOST must be the printer's IP address or host name on the local network")
    model = env.get("BAMBU_MODEL", "").strip().upper().replace(" ", "").replace("_", "")
    if model not in MODEL_LIMITS:
        raise ConfigError(f"BAMBU_MODEL must be one of {', '.join(MODEL_LIMITS)}; got {model!r}")
    serial = env.get("BAMBU_SERIAL", "").strip().upper()
    if serial and not _SERIAL.fullmatch(serial):
        raise ConfigError("BAMBU_SERIAL must be the printer's serial number (letters and digits)")
    fingerprint = env.get("BAMBU_CERT_SHA256", "").strip()
    if not access_code:
        raise ConfigError("the BAMBU_ACCESS_CODE secret is empty: store the printer's LAN access code "
                          "with `ordo secrets set BAMBU_ACCESS_CODE --from-stdin`")
    if not access_code.isascii() or len(access_code) > 32:
        raise ConfigError("the BAMBU_ACCESS_CODE secret is not a LAN access code (at most 32 ASCII characters)")
    limits = MODEL_LIMITS[model]
    allowed_raw = env.get("BAMBU_ALLOWED_TOOLS", "")
    allowed = tuple(name.strip() for name in allowed_raw.split(",") if name.strip())
    if not allowed and allowed_raw.strip():
        # An empty value means the site key was left unset: the manifest renders
        # ${BAMBU_ALLOWED_TOOLS:-} and compose delivers an unset key as "". Only a NON-empty value
        # that names nothing looks like a mistake, and it would otherwise enable every tool.
        raise ConfigError(f"BAMBU_ALLOWED_TOOLS must name at least one tool, or be left blank; "
                          f"{allowed_raw!r} names none (blank offers every tool)")
    return Config(
        host=host, model=model, serial=serial,
        certificate_sha256=normalise_fingerprint(fingerprint) if fingerprint else "",
        nozzle_max_c=_limit(env, "BAMBU_MAX_NOZZLE_TEMP", limits.nozzle_max_c),
        bed_max_c=_limit(env, "BAMBU_MAX_BED_TEMP", limits.bed_max_c),
        allowed_tools=allowed,
        state_dir=Path(env.get("BAMBU_STATE_DIR", "/state")),
        files_dir=Path(env.get("BAMBU_FILES_DIR", "/files")),
        access_code=access_code,
    )
