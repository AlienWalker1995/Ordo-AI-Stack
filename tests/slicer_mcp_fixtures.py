"""Fixtures for the slicer-mcp tests, built in code: a small profiles folder shaped like the
slicer's shipped one, a G-code file shaped like the slicer's output, and a 3MF project.

The shipped profiles themselves are not copied into this repository (they carry the slicer's own
licence); the image build checks the server against them (services/slicer-mcp/slicer_mcp/selfcheck.py).
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

PRINTER = "Test Printer 0.4 nozzle"
PROCESS = "0.20mm Standard @Test"
FILAMENT = "Test PLA @Test Printer"
BED_TYPE = "Textured PEI Plate"

START_GCODE = "; start of Test Printer\nM140 S[bed_temperature_initial_layer_single]"

# One file per preset, as the slicer ships them: each holds only what it changes.
PROFILE_FILES = {
    "machine/fdm_machine_common.json": {
        "type": "machine", "name": "fdm_machine_common", "from": "system", "instantiation": "false",
        "printable_area": ["0x0", "200x0", "200x200", "0x200"], "printable_height": "100",
        "retraction_length": ["0.8"], "printer_extruder_variant": ["Direct Drive Standard"]},
    "machine/fdm_test_common.json": {
        "type": "machine", "name": "fdm_test_common", "inherits": "fdm_machine_common", "from": "system",
        "instantiation": "false", "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "bed_exclude_area": ["0x0", "18x0", "18x28", "0x28"], "printable_height": "250"},
    "machine/Test Printer 0.4 nozzle template machine_start_gcode.json": {
        "name": "Test Printer 0.4 nozzle template machine_start_gcode", "instantiation": "false",
        "machine_start_gcode": START_GCODE},
    f"machine/{PRINTER}.json": {
        "type": "machine", "name": PRINTER, "inherits": "fdm_test_common", "from": "system", "setting_id": "GM900",
        "instantiation": "true", "printer_model": "Test Printer", "nozzle_diameter": ["0.4"],
        "include": ["Test Printer 0.4 nozzle template machine_start_gcode"],
        "printer_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"],
        "retraction_length": ["0.8", "0.8"]},
    "process/fdm_process_common.json": {
        "type": "process", "name": "fdm_process_common", "from": "system", "instantiation": "false",
        "layer_height": "0.3", "wall_loops": "2", "outer_wall_speed": ["120"],
        "print_extruder_variant": ["Direct Drive Standard"]},
    f"process/{PROCESS}.json": {
        "type": "process", "name": PROCESS, "inherits": "fdm_process_common", "from": "system",
        "setting_id": "GP900", "instantiation": "true", "layer_height": "0.2",
        "outer_wall_speed": ["200", "350"], "print_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"],
        "compatible_printers": [PRINTER]},
    "filament/fdm_filament_common.json": {
        "type": "filament", "name": "fdm_filament_common", "from": "system", "instantiation": "false",
        "filament_density": ["0"], "nozzle_temperature": ["200"], "nozzle_temperature_initial_layer": ["200"],
        "nozzle_temperature_range_high": ["240"],
        "textured_plate_temp_initial_layer": ["45"], "cool_plate_temp_initial_layer": ["35"],
        "filament_retraction_length": ["nil"], "filament_extruder_variant": ["Direct Drive Standard"]},
    "filament/fdm_filament_pla.json": {
        "type": "filament", "name": "fdm_filament_pla", "inherits": "fdm_filament_common", "from": "system",
        "instantiation": "false", "filament_id": "GFT00", "filament_type": ["PLA"], "filament_density": ["1.26"],
        "textured_plate_temp_initial_layer": ["55"]},
    "filament/fdm_filament_template_direct_dual.json": {
        "type": "filament", "name": "fdm_filament_template_direct_dual", "from": "system", "instantiation": "false",
        "filament_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"],
        "filament_retraction_length": ["nil", "nil"], "nozzle_temperature": ["200", "200"]},
    f"filament/{FILAMENT}.json": {
        "type": "filament", "name": FILAMENT, "inherits": "fdm_filament_pla", "from": "system",
        "setting_id": "GFSA900", "instantiation": "true", "include": "fdm_filament_template_direct_dual",
        "nozzle_temperature": ["220", "220"], "nozzle_temperature_initial_layer": ["220", "220"],
        "filament_retraction_length": ["nil", "0.4"], "compatible_printers": [PRINTER]},
}


def write_profiles(root: Path, files: dict[str, dict] | None = None, vendor: str = "BBL") -> Path:
    """Write a profiles folder (`<vendor>.json` index plus `<vendor>/<kind>/<file>.json`)."""
    files = PROFILE_FILES if files is None else files
    index: dict[str, list] = {"machine_list": [], "process_list": [], "filament_list": []}
    for sub_path, content in files.items():
        target = root / vendor / sub_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(content), encoding="utf-8")
        index[f"{sub_path.split('/')[0]}_list"].append({"name": content["name"], "sub_path": sub_path})
    (root / f"{vendor}.json").write_text(json.dumps({"name": vendor, **index}), encoding="utf-8")
    return root


def square(x: float, y: float, size: float) -> list[str]:
    """Extrusion moves around a square whose lower left corner is (x, y)."""
    return [f"G1 X{x} Y{y} F9000", f"G1 X{x + size} Y{y} E.5", f"G1 X{x + size} Y{y + size} E.5",
            f"G1 X{x} Y{y + size} E.5", f"G1 X{x} Y{y} E.5"]


def gcode_text(*, printable_area: str = "0x0,256x0,256x256,0x256", exclude_area: str = "0x0,18x0,18x28,0x28",
               printer_model: str = "Test Printer", bed_type: str = BED_TYPE, nozzle: int = 220, bed: int = 55,
               objects: dict[int, tuple[float, float, float]] | None = None, layers: int = 2,
               header_layers: int | None = None, weight_g: float = 3.75, length_mm: float = 1237.85,
               markers: bool = True, object_markers: bool = True, extra_body: tuple[str, ...] = ()) -> str:
    """G-code shaped like the slicer's output. `objects` maps an identify id to the square
    (x, y, size) that object extrudes on every layer."""
    objects = {15: (118.0, 118.0, 20.0)} if objects is None else objects
    lines = [
        "; HEADER_BLOCK_START", "; BambuStudio 02.09.02.65",
        "; model printing time: 8m 39s; total estimated time: 14m 54s",
        f"; total layer number: {layers if header_layers is None else header_layers}",
        f"; total filament length [mm] : {length_mm}", f"; total filament weight [g] : {weight_g}",
        "; max_z_height: 20.00", "; HEADER_BLOCK_END", "",
        "; CONFIG_BLOCK_START", f"; bed_exclude_area = {exclude_area}", f"; curr_bed_type = {bed_type}",
        f"; nozzle_temperature_initial_layer = {nozzle}", f"; printable_area = {printable_area}",
        f"; printer_model = {printer_model}", f"; textured_plate_temp_initial_layer = {bed}",
        "; cool_plate_temp_initial_layer = 35", "; CONFIG_BLOCK_END", "",
        "; EXECUTABLE_BLOCK_START", "M83", "G90",
        # The start sequence heats, then purges along the front edge, outside the printable area.
        "M104 S75", f"M140 S{bed}", f"M190 S{bed}", "M109 S250", f"M104 S{nozzle}", f"M109 S{nozzle}",
        "G1 X-13.5 Y-3 F9000", "G1 X60 Y-3 E12 F600",
    ]
    if markers:
        lines.append("; MACHINE_START_GCODE_END")
    for _ in range(layers):
        lines.append("; CHANGE_LAYER")
        for identify_id, (x, y, size) in objects.items():
            if object_markers:
                lines.append(f"; start printing object, unique label id: {identify_id}")
            lines += square(x, y, size)
            if object_markers:
                lines.append(f"; stop printing object, unique label id: {identify_id}")
    lines += list(extra_body)
    if markers:
        lines.append("; MACHINE_END_GCODE_START")
    lines += ["G1 X65 Y265 F12000", "M140 S0", "M104 S0", "; EXECUTABLE_BLOCK_END"]
    return "\n".join(lines) + "\n"


PROJECT_SETTINGS = {
    "printer_settings_id": PRINTER, "printer_model": "Test Printer", "print_settings_id": PROCESS,
    "filament_settings_id": [FILAMENT], "filament_type": ["PLA"], "curr_bed_type": BED_TYPE,
    "printable_area": ["0x0", "256x0", "256x256", "0x256"], "bed_exclude_area": ["0x0", "18x0", "18x28", "0x28"],
    "printable_height": "250", "nozzle_temperature_range_high": ["240"],
    "nozzle_temperature_initial_layer": ["220", "220"], "textured_plate_temp_initial_layer": ["55"],
    "layer_height": "0.2",
}

# (object id, name, identify id, plate number, x, y)
PROJECT_OBJECTS = [(2, "bracket.stl", 47, 1, 118.0, 124.0), (4, "clip.stl", 58, 1, 123.0, 112.0),
                   (6, "lid.stl", 69, 2, 100.0, 100.0)]


def write_project(path: Path, *, objects: list[tuple] | None = None, settings: dict | None = None,
                  gcode_by_plate: dict[int, str] | None = None, skipped: tuple[int, ...] = (),
                  extra_parts: dict[str, bytes] | None = None) -> Path:
    """Write a 3MF shaped like a Bambu Studio project; with `gcode_by_plate` it is a sliced file."""
    objects = PROJECT_OBJECTS if objects is None else objects
    plates = sorted({plate for _, _, _, plate, _, _ in objects})
    model_settings = ['<?xml version="1.0" encoding="UTF-8"?>', "<config>"]
    for object_id, name, _, _, _, _ in objects:
        model_settings += [f'  <object id="{object_id}">', f'    <metadata key="name" value="{name}"/>',
                           '    <metadata key="extruder" value="1"/>', '    <metadata face_count="12"/>',
                           "  </object>"]
    for plate in plates:
        model_settings += ["  <plate>", f'    <metadata key="plater_id" value="{plate}"/>',
                           '    <metadata key="plater_name" value=""/>']
        for object_id, _, identify_id, object_plate, _, _ in objects:
            if object_plate == plate:
                model_settings += ["    <model_instance>", f'      <metadata key="object_id" value="{object_id}"/>',
                                   '      <metadata key="instance_id" value="0"/>',
                                   f'      <metadata key="identify_id" value="{identify_id}"/>',
                                   "    </model_instance>"]
        model_settings.append("  </plate>")
    model_settings.append("</config>")
    build = "".join(f'<item objectid="{object_id}" transform="1 0 0 0 1 0 0 0 1 {x} {y} 0" printable="1"/>'
                    for object_id, _, _, _, x, y in objects)
    model = ('<?xml version="1.0" encoding="UTF-8"?>'
             '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
             f"<resources/><build>{build}</build></model>")
    parts: dict[str, bytes] = {
        "Metadata/model_settings.config": "\n".join(model_settings).encode(),
        "Metadata/project_settings.config": json.dumps(PROJECT_SETTINGS if settings is None else settings).encode(),
        "3D/3dmodel.model": model.encode(),
    }
    if gcode_by_plate:
        slice_info = ["<config>"]
        for plate, text in gcode_by_plate.items():
            parts[f"Metadata/plate_{plate}.gcode"] = text.encode()
            layout = {"bbox_all": [118, 112, 138, 144],
                      "bbox_objects": [{"name": name, "bbox": [x, y, x + 20, y + 20]}
                                       for _, name, _, object_plate, x, y in objects if object_plate == plate]}
            parts[f"Metadata/plate_{plate}.json"] = json.dumps(layout).encode()
            slice_info += ["  <plate>", f'    <metadata key="index" value="{plate}"/>']
            slice_info += [f'    <object identify_id="{identify_id}" name="{name}" '
                           f'skipped="{"true" if identify_id in skipped else "false"}" />'
                           for _, name, identify_id, object_plate, _, _ in objects if object_plate == plate]
            slice_info.append("  </plate>")
        slice_info.append("</config>")
        parts["Metadata/slice_info.config"] = "\n".join(slice_info).encode()
    parts.update(extra_parts or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return path
