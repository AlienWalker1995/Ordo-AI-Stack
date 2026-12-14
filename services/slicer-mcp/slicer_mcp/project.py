"""Reading a `.3mf` file: a Bambu Studio project (objects, plates, embedded settings) or its
sliced form (`.gcode.3mf`, which adds `Metadata/plate_<n>.gcode`).

A 3MF file is a zip archive. The parts read here:

- `Metadata/model_settings.config` (XML): each object's id and name, and one `<plate>` block per
  plate with its number (`plater_id`) and its objects (`model_instance`: `object_id`, and the
  `identify_id` the G-code labels the object with);
- `3D/3dmodel.model` (XML): the `<build>` items, one per placed object, with its position;
- `Metadata/project_settings.config` (JSON): every slicer setting of the project;
- `Metadata/plate_<n>.json`: a plate's layout after arranging (plate-relative bounding boxes);
- `Metadata/slice_info.config` (XML, sliced files): per plate, the objects and whether each was
  skipped.

The file comes from an agent or from the internet, so every part is read with a size ceiling and
XML that declares a document type (the vehicle of entity-expansion attacks) is refused.
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

MODEL_SETTINGS = "Metadata/model_settings.config"
PROJECT_SETTINGS = "Metadata/project_settings.config"
SLICE_INFO = "Metadata/slice_info.config"
BUILD_MODEL = "3D/3dmodel.model"

MAX_METADATA_BYTES = 16 * 1024 * 1024
MAX_GCODE_BYTES = 1024 * 1024 * 1024

# The project settings worth showing an agent that decides how to slice.
SETTINGS_SUMMARY_KEYS = (
    "printer_settings_id", "printer_model", "print_settings_id", "filament_settings_id", "filament_type",
    "curr_bed_type", "printable_area", "printable_height", "bed_exclude_area", "nozzle_diameter", "layer_height",
    "nozzle_temperature", "nozzle_temperature_initial_layer", "enable_support", "sparse_infill_density",
)

_CORE_NAMESPACE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"


class ProjectError(ValueError):
    """A file that is not a readable 3MF, or lacks the part that was asked for."""


def open_archive(path: Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as error:
        raise ProjectError(f"{path.name} is not a 3MF archive: {error}") from None


def read_part(archive: zipfile.ZipFile, name: str, limit: int = MAX_METADATA_BYTES) -> bytes:
    """One part of the archive, refused when missing or larger than `limit` once unpacked."""
    try:
        info = archive.getinfo(name)
    except KeyError:
        raise ProjectError(f"the file has no {name}") from None
    if info.file_size > limit:
        raise ProjectError(f"{name} unpacks to {info.file_size} bytes, more than the {limit} allowed")
    with archive.open(info) as part:
        data = part.read(limit + 1)
    if len(data) > limit:
        raise ProjectError(f"{name} unpacks to more than the {limit} bytes allowed")
    return data


def _xml(archive: zipfile.ZipFile, name: str) -> ElementTree.Element:
    data = read_part(archive, name)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ProjectError(f"{name} declares a document type, which a 3MF part has no use for")
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as error:
        raise ProjectError(f"{name} is not well-formed XML: {error}") from None


def is_project(archive: zipfile.ZipFile) -> bool:
    """A Bambu Studio project carries its plates and settings; a plain 3MF model has neither."""
    names = set(archive.namelist())
    return MODEL_SETTINGS in names and PROJECT_SETTINGS in names


def read_settings(archive: zipfile.ZipFile) -> dict[str, Any]:
    try:
        settings = json.loads(read_part(archive, PROJECT_SETTINGS))
    except ValueError as error:
        raise ProjectError(f"{PROJECT_SETTINGS} is not valid JSON: {error}") from None
    if not isinstance(settings, dict):
        raise ProjectError(f"{PROJECT_SETTINGS} is not a settings object")
    return settings


def _metadata(element: ElementTree.Element) -> dict[str, str]:
    """The `<metadata key=... value=.../>` children of an element."""
    return {child.get("key", ""): child.get("value", "") for child in element.findall("metadata") if child.get("key")}


def read_plates(archive: zipfile.ZipFile) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
    """(objects by id, plates). A plate lists its objects as {object_id, identify_id, name}."""
    root = _xml(archive, MODEL_SETTINGS)
    objects: dict[int, dict[str, Any]] = {}
    for element in root.findall("object"):
        object_id = int(element.get("id", "0"))
        metadata = _metadata(element)
        faces = [child.get("face_count") for child in element.findall("metadata") if child.get("face_count")]
        objects[object_id] = {"id": object_id, "name": metadata.get("name", ""),
                              "extruder": metadata.get("extruder", ""),
                              "face_count": int(faces[0]) if faces else None}
    plates = []
    for element in root.findall("plate"):
        metadata = _metadata(element)
        instances = []
        for instance in element.findall("model_instance"):
            fields = _metadata(instance)
            object_id = int(fields.get("object_id", "0"))
            instances.append({"object_id": object_id, "identify_id": int(fields.get("identify_id", "0")),
                              "name": objects.get(object_id, {}).get("name", "")})
        plates.append({"plate": int(metadata.get("plater_id", "0")), "name": metadata.get("plater_name", ""),
                       "objects": instances})
    return objects, plates


def read_placements(archive: zipfile.ZipFile) -> dict[int, dict[str, Any]]:
    """Object id -> where the `<build>` section of the model places it (its translation, in mm)."""
    root = _xml(archive, BUILD_MODEL)
    placements: dict[int, dict[str, Any]] = {}
    for item in root.findall(f"{_CORE_NAMESPACE}build/{_CORE_NAMESPACE}item"):
        numbers = [float(number) for number in item.get("transform", "").split()]
        position = numbers[9:12] if len(numbers) == 12 else [0.0, 0.0, 0.0]
        placements[int(item.get("objectid", "0"))] = {
            "position_mm": {"x": position[0], "y": position[1], "z": position[2]},
            "printable": item.get("printable", "1") != "0"}
    return placements


def read_plate_layout(archive: zipfile.ZipFile, plate: int) -> dict[str, Any] | None:
    """`Metadata/plate_<n>.json` (bounding boxes relative to the plate), when the file has one."""
    name = f"Metadata/plate_{plate}.json"
    if name not in archive.namelist():
        return None
    try:
        layout = json.loads(read_part(archive, name))
    except ValueError:
        return None
    return {"bounding_box_all": layout.get("bbox_all"),
            "objects": [{"name": entry.get("name"), "bounding_box": entry.get("bbox")}
                        for entry in layout.get("bbox_objects", [])]}


def sliced_plates(archive: zipfile.ZipFile) -> list[int]:
    """The plate numbers the file holds G-code for."""
    numbers = []
    for name in archive.namelist():
        if name.startswith("Metadata/plate_") and name.endswith(".gcode"):
            number = name[len("Metadata/plate_"):-len(".gcode")]
            if number.isdigit():
                numbers.append(int(number))
    return sorted(numbers)


def read_gcode_text(archive: zipfile.ZipFile, plate: int) -> str:
    return read_part(archive, f"Metadata/plate_{plate}.gcode", MAX_GCODE_BYTES).decode("utf-8", "replace")


def printed_objects(archive: zipfile.ZipFile, plate: int) -> dict[int, str]:
    """identify id -> name of every object the sliced plate prints (skipped ones left out), from
    `Metadata/slice_info.config`."""
    root = _xml(archive, SLICE_INFO)
    for element in root.findall("plate"):
        if _metadata(element).get("index") != str(plate):
            continue
        return {int(item.get("identify_id", "0")): item.get("name", "")
                for item in element.findall("object") if item.get("skipped", "false") != "true"}
    raise ProjectError(f"{SLICE_INFO} does not describe plate {plate}")


def describe(path: Path) -> dict[str, Any]:
    """What `inspect_model` reports about a `.3mf` file."""
    with open_archive(path) as archive:
        if not is_project(archive):
            return {"kind": "model", "detail": "a 3MF model without plates or slicer settings"}
        settings = read_settings(archive)
        objects, plates = read_plates(archive)
        placements = read_placements(archive) if BUILD_MODEL in archive.namelist() else {}
        for object_id, entry in objects.items():
            entry.update(placements.get(object_id, {}))
        for plate in plates:
            plate["layout"] = read_plate_layout(archive, plate["plate"])
        return {
            "kind": "project",
            "objects": list(objects.values()),
            "plates": plates,
            "sliced_plates": sliced_plates(archive),
            "settings": {key: settings[key] for key in SETTINGS_SUMMARY_KEYS if key in settings},
        }
