"""The source's `probes:`: endpoints outside the stack the operator wants to hear about when they stop answering.

Each entry names an endpoint and one way to reach it:

    probes:
      - name: media-server
        url: https://media.example.com/health   # an HTTP GET; any status under 400 is "up"
      - name: storage-nfs
        tcp: 192.0.2.10:2049                    # a TCP connect; an accepted connection is "up"

ops-controller probes each one from inside the stack's network (ordo/control/endpoint_probes.py) and
reports `ordo_probe_up{probe="<name>"}` on GET /metrics; the `ProbeDown` alert reads it. This module
is the contract both sides share: `Source.validate` rejects a malformed entry at load, and the
control plane parses the same list into `ProbeSpec`s.
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any

# The `probe` label's value, so it must be short and unambiguous in an alert line.
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_KINDS = ("url", "tcp")
_KEYS = ("name", *_KINDS)


@dataclasses.dataclass(frozen=True)
class ProbeSpec:
    name: str
    kind: str      # "url" or "tcp"
    target: str    # the URL, or "host:port"

    def tcp_address(self) -> tuple[str, int]:
        """(host, port) of a tcp probe. An IPv6 host is written in brackets: [::1]:2049."""
        host, _, port = self.target.rpartition(":")
        return host.removeprefix("[").removesuffix("]"), int(port)


def _parse_one(index: int, entry: Any) -> ProbeSpec:
    where = f"probes[{index}]"
    if not isinstance(entry, dict):
        raise ValueError(f"{where} must be a mapping with `name` and one of {list(_KINDS)}")
    for key in entry:
        if key not in _KEYS:
            raise ValueError(f"{where}: unknown key {key!r} (valid keys: {list(_KEYS)})")
    name = entry.get("name")
    if not isinstance(name, str) or not _NAME.match(name):
        raise ValueError(f"{where}: name {name!r} must match {_NAME.pattern}")
    kinds = [kind for kind in _KINDS if kind in entry]
    if len(kinds) != 1:
        raise ValueError(f"probes: {name!r} needs exactly one of {list(_KINDS)}")
    kind = kinds[0]
    target = entry[kind]
    if not isinstance(target, str) or not target.strip():
        raise ValueError(f"probes: {name!r} has an empty {kind}")
    target = target.strip()
    if kind == "url" and not target.startswith(("http://", "https://")):
        raise ValueError(f"probes: {name!r} url must start with http:// or https://, got {target!r}")
    if kind == "tcp":
        host, _, port = target.rpartition(":")
        if not host or not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError(f"probes: {name!r} tcp must be host:port with a port from 1 to 65535, got {target!r}")
    return ProbeSpec(name=name, kind=kind, target=target)


def parse_probes(entries: Any) -> list[ProbeSpec]:
    """The validated probes, in the source's order. Raises ValueError naming the first bad entry."""
    if not isinstance(entries, list):
        raise ValueError("probes must be a list of {name, url | tcp} entries")
    specs: list[ProbeSpec] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        spec = _parse_one(index, entry)
        if spec.name in seen:
            raise ValueError(f"probes: {spec.name!r} is listed twice")
        seen.add(spec.name)
        specs.append(spec)
    return specs
