"""Operator mounts: storage the operator owns, named in `site:` and mounted into a service.

A plugin service declares where an operator-chosen location is mounted, and the operator names the
location in `ordo.yaml`:

    operator_mounts:
      - {key: IMMICH_UPLOAD_LOCATION, target: /data}
      - {key: IMMICH_LIBRARIES, target: /libraries, named: true, read_only: true}

The site value of a plain mount is one source. The value of a `named: true` mount is a
comma-separated list of `name=source`, and each source is mounted at `<target>/<name>`. A key that
is unset or blank mounts nothing; a location the service cannot run without is also listed in the
plugin's `requires.site`, which refuses the render while it is unset.

A source is one of two things, told apart by its spelling:

  - a host folder: an absolute path (`/srv/photos`, or `C:/photos` on Windows), bind-mounted;
  - a Docker volume the operator created (`docker volume create ...`), by its name. It is rendered
    as an `external` volume, so compose uses the volume of exactly that name and refuses to start
    the service when it does not exist. This is the form for network storage: Docker mounts an
    NFS-backed volume when the container starts and the start fails while the export is
    unreachable, where a host folder that should have been a mount point is just an empty folder.

`ordo backup` does not save an operator volume (the render declares it `skip`): its contents are the
operator's storage, with a backup of their own.
"""
from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterable, Mapping
from typing import Any

from . import backup_policy

_SITE_KEY = re.compile(r"^[A-Z][A-Z0-9_]*$")
# Docker's own rule for a volume name.
_VOLUME_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
# The folder name a `named` source is mounted under.
_MOUNT_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:/")
# Characters that would break a compose short-syntax mount or be interpolated by compose. The one
# colon a source may hold is a Windows drive's (`C:/photos`).
_UNSAFE_CHARACTERS = re.compile(r"[\\$,=\x00-\x1f]")

# Who declares the backup method of an operator volume (the name backup_policy.collect reports when
# the volume's name is already taken by one of the stack's own volumes).
BACKUP_DECLARED_BY = "site (operator volume)"


@dataclasses.dataclass(frozen=True)
class OperatorMount:
    """One `operator_mounts:` entry of a service manifest."""
    key: str                  # the `site:` key holding the source(s)
    target: str               # the container path (a `named` mount: the parent of each `<name>`)
    read_only: bool = False
    named: bool = False       # the site value is a `name=source` list

    def volumes(self, site: Mapping[str, Any]) -> list[ResolvedMount]:
        """The mounts this entry renders for `site`, in the order the operator listed them."""
        text = str(site.get(self.key, "") or "").strip()
        if not text:
            return []
        if not self.named:
            return [ResolvedMount(_source(self.key, text), self.target, self.read_only)]
        mounts: list[ResolvedMount] = []
        for entry in text.split(","):
            name, separator, source = entry.strip().partition("=")
            name = name.strip()
            if not separator or not _MOUNT_NAME.fullmatch(name):
                raise ValueError(
                    f"site: {self.key} entry {entry.strip()!r} must be `name=source`, the name in lowercase "
                    f"letters, digits, hyphens and underscores (it is mounted at {self.target}/<name>)")
            if any(mount.target == f"{self.target}/{name}" for mount in mounts):
                raise ValueError(f"site: {self.key} names {name!r} twice")
            mounts.append(ResolvedMount(_source(self.key, source.strip()), f"{self.target}/{name}", self.read_only))
        return mounts


@dataclasses.dataclass(frozen=True)
class ResolvedMount:
    """One rendered mount: a host folder or an operator volume, at a container path."""
    source: str
    target: str
    read_only: bool

    @property
    def is_volume(self) -> bool:
        return not _is_host_path(self.source)

    def compose(self) -> str:
        """The compose short-syntax mount. A volume is mounted `nocopy`: Docker otherwise fills an
        empty volume from the image's folder at that path and sets the volume root's owner, which
        writes to the operator's storage and fails on an export that maps every user to one id."""
        options = [*(["ro"] if self.read_only else []), *(["nocopy"] if self.is_volume else [])]
        return ":".join([self.source, self.target, *([",".join(options)] if options else [])])


def _is_host_path(source: str) -> bool:
    return source.startswith("/") or bool(_DRIVE_PREFIX.match(source))


def _source(key: str, source: str) -> str:
    """`source` validated as a host folder or a volume name."""
    spelled = _DRIVE_PREFIX.sub("", source, count=1) if _DRIVE_PREFIX.match(source) else source
    if not source:
        raise ValueError(f"site: {key} has an empty source")
    if _UNSAFE_CHARACTERS.search(source) or ":" in spelled:
        raise ValueError(f"site: {key} source {source!r} has a backslash, colon, comma, equals sign, dollar "
                         "sign or control character (write a Windows path with forward slashes: C:/photos)")
    if _is_host_path(source):
        if ".." in source.split("/"):
            raise ValueError(f"site: {key} source {source!r} has a '..' segment")
        return source.rstrip("/") or "/"
    if not _VOLUME_NAME.fullmatch(source):
        raise ValueError(
            f"site: {key} source {source!r} is neither an absolute host path (/srv/photos, C:/photos) nor "
            "the name of a Docker volume (letters, digits, `_`, `.` and `-`)")
    return source


def parse(where: str, raw: Any) -> tuple[OperatorMount, ...]:
    """A service manifest's `operator_mounts:` list, validated."""
    mounts: list[OperatorMount] = []
    for entry in raw or []:
        if not isinstance(entry, Mapping) or not {"key", "target"} <= set(entry) <= {
                "key", "target", "read_only", "named"}:
            raise ValueError(f"{where}: operator_mounts entry {entry!r} must be "
                             "{key: SITE_KEY, target: /container/path, read_only: bool, named: bool}")
        key, target = str(entry["key"]), str(entry["target"])
        if not _SITE_KEY.fullmatch(key):
            raise ValueError(f"{where}: operator_mounts key {key!r} must be an UPPER_SNAKE site key")
        if not target.startswith("/") or ":" in target or target != target.rstrip("/"):
            raise ValueError(f"{where}: operator_mounts target {target!r} must be an absolute container path")
        flags = {}
        for flag in ("read_only", "named"):
            value = entry.get(flag, False)
            if not isinstance(value, bool):
                raise ValueError(f"{where}: operator_mounts {flag} must be true or false (got {value!r})")
            flags[flag] = value
        mounts.append(OperatorMount(key=key, target=target, **flags))
    keys = [mount.key for mount in mounts]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise ValueError(f"{where}: operator_mounts lists {repeated} more than once")
    return tuple(mounts)


def resolve(mounts: Iterable[OperatorMount], site: Mapping[str, Any]) -> list[ResolvedMount]:
    """Every mount a service's `operator_mounts` render for `site`. Two mounts at one container path
    are refused."""
    resolved = [mount for declared in mounts for mount in declared.volumes(site)]
    targets = [mount.target for mount in resolved]
    repeated = sorted({target for target in targets if targets.count(target) > 1})
    if repeated:
        raise ValueError(f"operator mounts collide at {repeated}")
    return resolved


def backup_declaration(volumes: Iterable[str]) -> tuple[str, dict[str, str]]:
    """The `(declared by, policy)` pair for backup_policy.collect: an operator volume is never saved
    by `ordo backup`."""
    return BACKUP_DECLARED_BY, {volume: backup_policy.SKIP for volume in volumes}
