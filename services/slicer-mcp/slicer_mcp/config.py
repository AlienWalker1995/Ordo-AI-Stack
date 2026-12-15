"""The server's settings, read from the environment (the image sets none: these are its defaults)."""
from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path

from .engine import SlicerEngine
from .files import FileStore
from .presets import PresetLibrary
from .tools import SlicerTools

SLICER_HOME = "/opt/bambustudio"


class ConfigError(ValueError):
    """A setting the server cannot start with. The message names the variable."""


@dataclasses.dataclass(frozen=True)
class Config:
    files_dir: Path          # the shared folder: models in, sliced files out
    work_dir: Path           # scratch space for one slice at a time (/tmp in the container)
    binary: Path
    profiles_dir: Path
    timeout_seconds: int     # one slicer run
    call_seconds: int        # one whole tool call, waiting for the slicer included
    max_input_bytes: int     # one model file


def load_config(env: Mapping[str, str]) -> Config:
    return Config(
        files_dir=Path(env.get("SLICER_FILES_DIR", "/files")),
        work_dir=Path(env.get("SLICER_WORK_DIR", "/tmp")),
        binary=Path(env.get("SLICER_BINARY", f"{SLICER_HOME}/bin/bambu-studio")),
        profiles_dir=Path(env.get("SLICER_PROFILES_DIR", f"{SLICER_HOME}/resources/profiles")),
        timeout_seconds=_positive(env, "SLICER_TIMEOUT_SECONDS", 600),
        # Inside the gateway's 900 second timeout for a call (plugin.yaml), with a minute to spare.
        call_seconds=_positive(env, "SLICER_CALL_SECONDS", 840),
        max_input_bytes=_positive(env, "SLICER_MAX_INPUT_BYTES", 256 * 1024 * 1024),
    )


def _positive(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "")
    if not raw:
        return default
    if not raw.isdigit() or int(raw) <= 0:
        raise ConfigError(f"{name} must be a positive whole number (got {raw!r})")
    return int(raw)


def build_tools(config: Config) -> SlicerTools:
    return SlicerTools(PresetLibrary(config.profiles_dir), SlicerEngine(config.binary, config.timeout_seconds),
                       FileStore(config.files_dir, config.max_input_bytes), config.work_dir,
                       call_seconds=config.call_seconds)
