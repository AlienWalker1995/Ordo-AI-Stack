"""Proof that this image slices correctly, run by the Dockerfile (`python -m slicer_mcp.selfcheck`).

An image whose presets resolve wrongly would still slice without an error, for the wrong printer.
So the build itself checks the pinned slicer release and its shipped profiles, and fails when:

- any selectable preset of any shipped vendor cannot be resolved;
- a resolved Bambu Lab preset breaks the rule its per-extruder-variant arrays follow;
- a resolved reference preset lacks the bed, G-code or filament values its base presets hold;
- a cube sliced with resolved presets does not pass verification, alone or re-sliced as a project;
- the same cube sliced with the shipped preset files as they are (the silent failure this server
  exists to prevent) is NOT caught by verification;
- a model larger than the bed is not refused.

It reads the profiles from the image and needs no network and no display.
"""
from __future__ import annotations

import itertools
import os
import sys
import tempfile
from pathlib import Path

from . import gcode, project
from .config import build_tools, load_config
from .engine import SliceJob
from .presets import KINDS, VARIANT_KEYS, PresetLibrary, values
from .tools import ToolError

PRINTER = "Bambu Lab P1S 0.4 nozzle"
PROCESS = "0.20mm Standard @BBL X1C"
FILAMENT = "Bambu PLA Basic @BBL P1S 0.4 nozzle"
SMALL_PRINTER = "Bambu Lab A1 mini 0.4 nozzle"
BED_TYPE = "Textured PEI Plate"

# Settings that hold one entry per extruder variant, checked on every Bambu Lab filament preset.
PER_VARIANT_FILAMENT_SETTINGS = ("nozzle_temperature", "nozzle_temperature_initial_layer", "filament_flow_ratio",
                                 "filament_max_volumetric_speed", "filament_retraction_length")


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def write_cube(path: Path, edge_mm: float) -> None:
    """An ASCII STL of a cube standing on the origin."""
    corners = [(x, y, z) for z in (0, edge_mm) for y in (0, edge_mm) for x in (0, edge_mm)]
    faces = [(0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4), (1, 5, 4),
             (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5)]
    lines = ["solid cube"]
    for face in faces:
        lines += ["facet normal 0 0 0", "outer loop"]
        lines += ["vertex {:g} {:g} {:g}".format(*corners[corner]) for corner in face]
        lines += ["endloop", "endfacet"]
    lines.append("endsolid cube")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def check_every_preset_resolves(library: PresetLibrary) -> int:
    resolved = 0
    for vendor in library.vendors():
        for kind in KINDS:
            for name in library.names(kind, vendor):
                full = library.full_preset(kind, vendor, name)
                resolved += 1
                if vendor != "BBL":
                    continue
                variants = len(values(full, VARIANT_KEYS[kind]))
                check(variants >= 1, f"{kind} preset {name} names no extruder variant")
                if kind == "filament":
                    for setting in PER_VARIANT_FILAMENT_SETTINGS:
                        check(len(values(full, setting)) == variants,
                              f"filament preset {name}: {setting} has {len(values(full, setting))} entries "
                              f"for {variants} extruder variants")
    return resolved


def check_reference_presets(library: PresetLibrary) -> None:
    printer = library.full_preset("printer", "BBL", PRINTER)
    check(values(printer, "printable_area") == ["0x0", "256x0", "256x256", "0x256"], "P1S printable_area")
    check(values(printer, "bed_exclude_area") == ["0x0", "18x0", "18x28", "0x28"], "P1S bed_exclude_area")
    check(printer.get("printer_model") == "Bambu Lab P1S", "P1S printer_model")
    for template in ("machine_start_gcode", "machine_end_gcode", "change_filament_gcode", "layer_change_gcode"):
        check(len(str(printer.get(template, ""))) > 100, f"P1S {template} was not included")
    check("P1S" in printer["machine_start_gcode"].splitlines()[0], "P1S machine_start_gcode is another printer's")

    small = library.full_preset("printer", "BBL", SMALL_PRINTER)
    check(values(small, "printable_area") == ["0x0", "180x0", "180x180", "0x180"], "A1 mini printable_area")

    filament = library.full_preset("filament", "BBL", FILAMENT)
    check(values(filament, "filament_density") == ["1.26"], "PLA Basic filament_density")
    check(values(filament, "filament_type") == ["PLA"], "PLA Basic filament_type")
    check(filament.get("filament_id") == "GFA00", "PLA Basic filament_id (inherited)")
    check(values(filament, "nozzle_temperature_initial_layer") == ["220", "220"], "PLA Basic nozzle temperature")
    check(values(filament, "textured_plate_temp_initial_layer") == ["55"], "PLA Basic textured plate temperature")
    # A `nil` entry is the filament not overriding the printer's value: it must survive as written.
    check("nil" in values(filament, "filament_retraction_length"), "PLA Basic filament_retraction_length lost nil")

    process = library.full_preset("process", "BBL", PROCESS)
    check(process.get("layer_height") == "0.2", "0.20mm Standard layer_height")
    check(PRINTER in values(process, "compatible_printers"), "0.20mm Standard compatible_printers")


def check_slices(files_dir: Path, work_dir: Path) -> None:
    tools = build_tools(load_config({**os.environ, "SLICER_FILES_DIR": str(files_dir),
                                     "SLICER_WORK_DIR": str(work_dir)}))
    write_cube(files_dir / "cube.stl", 20)
    write_cube(files_dir / "too-big.stl", 200)

    meshes = tools.inspect_model("cube.stl")["meshes"]
    check(len(meshes) == 1 and meshes[0]["size_mm"] == {"x": 20.0, "y": 20.0, "z": 20.0}, f"cube measured as {meshes}")

    sliced = tools.slice_model(["cube.stl"], printer=PRINTER, process=PROCESS, filament=FILAMENT, bed_type=BED_TYPE)
    summary = sliced["verification"]
    check(summary["passed"], f"the cube did not pass verification: {summary['failures']}")
    check(summary["printer_model"] == "Bambu Lab P1S", "the cube was sliced for another printer")
    check(summary["printable_area"] == {"min_x": 0.0, "min_y": 0.0, "max_x": 256.0, "max_y": 256.0}, "bed size")
    check(summary["nozzle_temperature_at_start_c"] == 220 and summary["bed_temperature_at_start_c"] == 55,
          "temperatures at the start of the print")
    check(summary["layers"] == 100 and summary["filament_weight_g"] > 0, "layers and filament weight")
    check(summary["printable_height_mm"] and summary["max_nozzle_temperature_c"],
          "the printer's printable_height or the filament's nozzle maximum was not checked")
    with project.open_archive(files_dir / sliced["path"]) as archive:
        start = "".join(itertools.takewhile(lambda line: not line.startswith(gcode.START_SEQUENCE_END),
                                            project.gcode_lines(archive, 1)))
    check("machine: P1S" in start, "the G-code does not start with the P1S start sequence")

    again = tools.slice_model([sliced["path"]], plate=1, output_name="project.gcode.3mf")
    check(again["verification"]["passed"], f"the project re-slice failed: {again['verification']['failures']}")
    check(tools.verify_sliced_file("project.gcode.3mf")["verification"]["passed"], "verify_sliced_file")

    try:
        tools.slice_model(["too-big.stl"], printer=SMALL_PRINTER, process="0.20mm Standard @BBL A1M",
                          filament="Bambu PLA Basic @BBL A1M", bed_type=BED_TYPE)
    except ToolError:
        pass
    else:
        raise AssertionError("a 200 mm cube was sliced for a 180 mm bed")


def check_unresolved_presets_are_caught(library: PresetLibrary, profiles_dir: Path, files_dir: Path,
                                        work_dir: Path) -> None:
    """The shipped preset files, given to the slicer as they are, slice without an error and with
    the wrong bed. Verification against the resolved presets must fail that file."""
    tools = build_tools(load_config({**os.environ, "SLICER_FILES_DIR": str(files_dir),
                                     "SLICER_WORK_DIR": str(work_dir)}))
    shipped = profiles_dir / "BBL"
    job = SliceJob(inputs=[files_dir / "cube.stl"], work_dir=work_dir, output_name="unresolved.gcode.3mf", plate=0,
                   settings_files=[shipped / "machine" / f"{PRINTER}.json", shipped / "process" / f"{PROCESS}.json"],
                   filament_files=[shipped / "filament" / f"{FILAMENT}.json"], bed_type=BED_TYPE, arrange=True)
    tools._engine.slice(job)
    expected = gcode.expectation_from_settings({**library.full_preset("printer", "BBL", PRINTER),
                                                **library.full_preset("filament", "BBL", FILAMENT),
                                                "curr_bed_type": BED_TYPE})
    summary = tools._verify(work_dir / "unresolved.gcode.3mf", 1, expected, object_count=1)
    check(not summary["passed"], "a slice made with unresolved presets passed verification")
    check(any("printable area" in failure for failure in summary["failures"]),
          f"the wrong bed size was not among the failures: {summary['failures']}")


def main() -> int:
    config = load_config(os.environ)
    library = PresetLibrary(config.profiles_dir)
    resolved = check_every_preset_resolves(library)
    check_reference_presets(library)
    with tempfile.TemporaryDirectory() as files, tempfile.TemporaryDirectory() as work:
        check_slices(Path(files), Path(work))
        with tempfile.TemporaryDirectory() as scratch:
            check_unresolved_presets_are_caught(library, config.profiles_dir, Path(files), Path(scratch))
    print(f"selfcheck passed: {resolved} presets resolved, reference presets and slices verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
