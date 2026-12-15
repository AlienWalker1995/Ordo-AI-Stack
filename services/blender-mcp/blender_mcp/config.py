"""The server's settings, read from the environment (the image sets none: these are its defaults)."""
from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path

from .files import FileStore
from .runner import BlenderRunner
from .tools import BlenderTools


class ConfigError(ValueError):
    """A setting the server cannot start with. The message names the variable."""


@dataclasses.dataclass(frozen=True)
class Config:
    files_dir: Path            # the shared folder: models in, models and script output out
    work_dir: Path             # scratch space for one Blender run at a time (/tmp in the container)
    binary: Path
    user_resources: Path       # where the image installed the 3MF add-on
    threads: int               # Blender's worker threads: the container is limited to one CPU
    tool_seconds: int          # one inspect, export or preview
    max_script_seconds: int    # the longest time limit run_script accepts
    call_seconds: int          # one whole tool call, waiting for Blender included
    max_input_bytes: int       # one model file


def load_config(env: Mapping[str, str]) -> Config:
    return Config(
        files_dir=Path(env.get("BLENDER_FILES_DIR", "/files")),
        work_dir=Path(env.get("BLENDER_WORK_DIR", "/tmp")),
        binary=Path(env.get("BLENDER_BINARY", "/opt/blender/blender")),
        user_resources=Path(env.get("BLENDER_USER_RESOURCES", "/opt/blender-user")),
        threads=_positive(env, "BLENDER_THREADS", 1),
        tool_seconds=_positive(env, "BLENDER_TOOL_SECONDS", 300),
        max_script_seconds=_positive(env, "BLENDER_MAX_SCRIPT_SECONDS", 600),
        # Inside the gateway's 900 second timeout for a call (plugin.yaml), with a minute to spare.
        call_seconds=_positive(env, "BLENDER_CALL_SECONDS", 840),
        max_input_bytes=_positive(env, "BLENDER_MAX_INPUT_BYTES", 256 * 1024 * 1024),
    )


def _positive(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "")
    if not raw:
        return default
    if not raw.isdigit() or int(raw) <= 0:
        raise ConfigError(f"{name} must be a positive whole number (got {raw!r})")
    return int(raw)


def build_tools(config: Config) -> BlenderTools:
    return BlenderTools(BlenderRunner(config.binary, config.user_resources, config.threads),
                        FileStore(config.files_dir, config.max_input_bytes), config.work_dir,
                        config.tool_seconds, config.max_script_seconds, call_seconds=config.call_seconds)
