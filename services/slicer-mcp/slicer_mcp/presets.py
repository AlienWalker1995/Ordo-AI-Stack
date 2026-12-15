"""The slicer's shipped system presets, resolved into the full presets its command line needs.

A shipped preset file holds only what it changes: `inherits` names its parent and `include` names
template files. The slicer's command line does not follow either. Given a shipped file it takes
that file's own keys and its built-in defaults for everything else (a 200 x 200 mm bed, no start
G-code, a filament density of zero), and slices without an error. So this module resolves a preset
the way the slicer's own preset loader does (`PresetBundle::load_vendor_configs_from_json`):

1. start from the parent's resolved settings (`inherits`, recursively);
2. apply each `include`, in order;
3. apply the preset's own keys.

A later value replaces an earlier one whole. That matters for the per-extruder-variant arrays (one
entry per name in `printer_extruder_variant`, `print_extruder_variant` or
`filament_extruder_variant`): a child that lists two entries replaces a parent's single entry, it
is never merged entry by entry. A `nil` entry is kept as written: for the slicer it means "this
filament does not override the printer's value".

The loader applies an include's settings only where they differ from its built-in defaults, which
this module does not know. For the includes the shipped profiles use, that rule comes to "apply
every key": a G-code template (a file with no `type`) holds G-code text, never a default; a
variant template's lists of several entries cannot equal a default, which has one entry; and a
single value that happens to equal a default changes nothing unless the parent set that key to
something else. That last case is the only one where the two rules differ, and
`_include_settings` refuses it instead of guessing. No shipped preset reaches it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# The three preset kinds, with the folder and vendor-index key of each.
KINDS = {"printer": ("machine", "machine_list"), "process": ("process", "process_list"),
         "filament": ("filament", "filament_list")}

# Keys the slicer reads as a preset's description, not as settings (Config.cpp, load_from_json).
DESCRIPTIVE_KEYS = frozenset({"version", "is_custom_defined", "name", "url", "type", "setting_id", "filament_id",
                              "from", "description", "instantiation", "inherits", "include"})

# Per kind, the setting that names the extruder variants its per-variant arrays follow.
VARIANT_KEYS = {"printer": "printer_extruder_variant", "process": "print_extruder_variant",
                "filament": "filament_extruder_variant"}

MAX_PRESET_BYTES = 4 * 1024 * 1024


class PresetError(ValueError):
    """A preset that does not exist or cannot be resolved. The message names the preset."""


class PresetLibrary:
    """The system presets under one profiles folder (`<vendor>.json` beside a `<vendor>/` folder)."""

    def __init__(self, profiles_dir: Path) -> None:
        self._profiles_dir = Path(profiles_dir)
        self._indexes: dict[str, dict[str, dict[str, str]]] = {}
        self._resolved: dict[tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]] = {}

    def vendors(self) -> list[str]:
        """Every vendor that ships presets: an index file with a folder of the same name."""
        return sorted(index.stem for index in self._profiles_dir.glob("*.json")
                      if (self._profiles_dir / index.stem).is_dir())

    def names(self, kind: str, vendor: str) -> list[str]:
        """Every preset of a kind a user can select (`instantiation` is `true`), in index order."""
        return [name for name in self._index(kind, vendor)
                if self._read(kind, vendor, name).get("instantiation") == "true"]

    def full_preset(self, kind: str, vendor: str, name: str) -> dict[str, Any]:
        """The preset with every inherited and included setting, as a file the command line loads."""
        if self._read(kind, vendor, name).get("instantiation") != "true":
            raise PresetError(f"{name} is a base of other {kind} presets, not a preset to slice with")
        settings, description = self._resolve(kind, vendor, name, ())
        full: dict[str, Any] = {"type": KINDS[kind][0], "name": name, "from": "system"}
        for key in ("setting_id", "filament_id"):
            if description.get(key):
                full[key] = description[key]
        full.update(settings)
        return full

    def _resolve(self, kind: str, vendor: str, name: str,
                 chain: tuple[str, ...]) -> tuple[dict[str, Any], dict[str, Any]]:
        """(settings, description) of one preset. `chain` is the path that led here, to stop a loop."""
        cache_key = (kind, vendor, name)
        if cache_key in self._resolved:
            return self._resolved[cache_key]
        if name in chain:
            raise PresetError(f"{kind} preset {name} inherits from itself: {' -> '.join((*chain, name))}")
        raw = self._read(kind, vendor, name)
        settings: dict[str, Any] = {}
        description: dict[str, Any] = {}
        parent = raw.get("inherits")
        if parent:
            parent_settings, parent_description = self._resolve(kind, vendor, parent, (*chain, name))
            settings.update(parent_settings)
            # A filament without an id of its own carries its parent's (the slicer does the same).
            if parent_description.get("filament_id"):
                description["filament_id"] = parent_description["filament_id"]
        for include in _as_list(raw.get("include")):
            settings.update(self._include_settings(kind, vendor, include, name, settings, (*chain, name)))
        for key, value in raw.items():
            if key in DESCRIPTIVE_KEYS:
                description[key] = value
            else:
                settings[key] = value
        self._resolved[cache_key] = (settings, description)
        return settings, description

    def _include_settings(self, kind: str, vendor: str, include: str, included_by: str,
                          so_far: dict[str, Any], chain: tuple[str, ...]) -> dict[str, Any]:
        """The settings an include contributes on top of `so_far` (see the module docstring)."""
        raw = self._read(kind, vendor, include)
        if "type" not in raw:
            return {key: value for key, value in raw.items() if key not in DESCRIPTIVE_KEYS}
        settings, _ = self._resolve(kind, vendor, include, chain)
        undecidable = sorted(key for key, value in settings.items()
                             if (not isinstance(value, list) or len(value) < 2)
                             and key in so_far and so_far[key] != value)
        if undecidable:
            raise PresetError(
                f"{kind} preset {included_by} includes {include}, which sets {', '.join(undecidable)} to a single "
                "value that differs from the inherited one: the slicer applies it only when it also differs from a "
                "built-in default this server does not know, so the preset cannot be resolved reliably")
        return settings

    def _index(self, kind: str, vendor: str) -> dict[str, str]:
        """Preset name -> file path (relative to the vendor folder), from the vendor's index file."""
        if kind not in KINDS:
            raise PresetError(f"kind must be one of {', '.join(KINDS)} (got {kind!r})")
        if vendor not in self._indexes:
            if vendor not in self.vendors():
                raise PresetError(f"no vendor named {vendor!r}: the slicer ships {', '.join(self.vendors())}")
            index = _read_json(self._profiles_dir / f"{vendor}.json")
            self._indexes[vendor] = {
                each_kind: {entry["name"]: entry["sub_path"] for entry in index.get(index_key, [])}
                for each_kind, (_, index_key) in KINDS.items()}
        return self._indexes[vendor][kind]

    def _read(self, kind: str, vendor: str, name: str) -> dict[str, Any]:
        index = self._index(kind, vendor)
        if name not in index:
            raise PresetError(f"vendor {vendor} has no {kind} preset named {name!r}")
        vendor_dir = (self._profiles_dir / vendor).resolve()
        path = (vendor_dir / index[name]).resolve()
        if not path.is_relative_to(vendor_dir):
            raise PresetError(f"{kind} preset {name} points outside the vendor's folder")
        return _read_json(path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        if path.stat().st_size > MAX_PRESET_BYTES:
            raise PresetError(f"{path.name} is larger than a preset file can be")
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        if isinstance(error, PresetError):
            raise
        raise PresetError(f"{path.name} cannot be read as a preset: {error}") from None
    if not isinstance(document, dict):
        raise PresetError(f"{path.name} is not a preset: its top level is not an object")
    return document


def _as_list(value: Any) -> list[str]:
    """`include` is written as one name or as a list of names."""
    if not value:
        return []
    return [value] if isinstance(value, str) else [str(item) for item in value]


def values(preset: dict[str, Any], key: str) -> list[str]:
    """A setting as a list of its entries, whether the preset writes one value or a list."""
    value = preset.get(key)
    if value is None:
        return []
    return [str(item) for item in value] if isinstance(value, list) else [str(value)]


def whole_numbers(preset: dict[str, Any], key: str) -> set[int]:
    """The distinct whole-number entries of a setting; `nil` and anything else non-numeric is left out."""
    numbers = set()
    for entry in values(preset, key):
        try:
            numbers.add(int(float(entry)))
        except ValueError:
            continue
    return numbers
