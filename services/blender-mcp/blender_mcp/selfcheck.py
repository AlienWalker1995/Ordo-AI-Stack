"""Build-time proof that the tools work with the pinned Blender and the pinned 3MF add-on.

The Dockerfile runs `python -m blender_mcp.selfcheck` as the run-time user. Blender's Python API
and its importers change between releases, and the unit tests replace Blender with a fake: this
is where the real one is exercised. A release that breaks any tool fails the image build.
"""
from __future__ import annotations

import struct
import sys
import tempfile
from pathlib import Path

from .config import build_tools, load_config
from .tools import BlenderTools, ToolError

# A 20 mm cube standing on the bed, written as STL and as GLB. Blender's glTF exporter writes
# scene units as metres, so that file holds a cube of 20 metres.
MAKE_MODELS = """
import bpy
bpy.ops.mesh.primitive_cube_add(size=20, location=(0, 0, 10))
bpy.ops.wm.stl_export(filepath="cube.stl")
bpy.ops.export_scene.gltf(filepath="cube-in-units.glb")
bpy.data.batch_remove(list(bpy.data.objects))
bpy.ops.mesh.primitive_plane_add(size=10)
bpy.ops.wm.stl_export(filepath="plane.stl")
print("models written")
"""

# 10 x 20 x 30 mm, the long side along Z: an OBJ is read as written, Z up.
TALL_BOX_OBJ = """
v 0 0 0
v 10 0 0
v 10 20 0
v 0 20 0
v 0 0 30
v 10 0 30
v 10 20 30
v 0 20 30
f 1 4 3 2
f 5 6 7 8
f 1 2 6 5
f 2 3 7 6
f 3 4 8 7
f 4 1 5 8
"""


def check(condition: bool, what: str) -> None:
    if not condition:
        raise SystemExit(f"selfcheck failed: {what}")


def close(measured: list[float], expected: list[float]) -> bool:
    return all(abs(a - b) < 0.01 for a, b in zip(measured, expected, strict=True))


def fails(call, *arguments, **named) -> str:
    try:
        call(*arguments, **named)
    except ToolError as error:
        return str(error)
    raise SystemExit(f"selfcheck failed: {call.__name__} was expected to fail")


def check_tools(tools: BlenderTools, files: Path) -> None:
    made = tools.run_script(MAKE_MODELS)
    check("models written" in made["output"], f"the script's output is returned: {made['output'][-300:]}")
    check({entry["path"] for entry in made["files"]} == {"cube.stl", "cube-in-units.glb", "plane.stl"},
          f"the script's files are reported: {made['files']}")

    cube = tools.inspect_model("cube.stl")
    check(close(cube["size_mm"], [20, 20, 20]) and close(cube["min_mm"], [-10, -10, 0]), f"STL size: {cube}")
    check(cube["triangles"] == 12 and cube["watertight"], f"STL mesh: {cube}")
    check(abs(cube["objects"][0]["volume_mm3"] - 8000) < 1, f"STL volume: {cube['objects'][0]}")
    check(abs(cube["objects"][0]["surface_area_mm2"] - 2400) < 1, f"STL area: {cube['objects'][0]}")

    plane = tools.inspect_model("plane.stl")["objects"][0]
    check(not plane["watertight"] and plane["volume_mm3"] is None and plane["open_edges"] > 0, f"open mesh: {plane}")

    as_3mf = tools.export_model("cube.stl", "3mf")
    check(as_3mf["path"] == "cube.3mf" and close(as_3mf["size_mm"], [20, 20, 20]), f"3MF export: {as_3mf}")
    back = tools.inspect_model("cube.3mf")
    check(close(back["size_mm"], [20, 20, 20]) and close(back["min_mm"], [-10, -10, 0]) and back["watertight"],
          f"the exported 3MF read back: {back}")
    as_stl = tools.export_model("cube.3mf", "stl", "from-3mf.stl")
    check(close(tools.inspect_model(as_stl["path"])["size_mm"], [20, 20, 20]), "3MF to STL keeps the size")

    in_metres = tools.inspect_model("cube-in-units.glb")
    check(close(in_metres["size_mm"], [20000, 20000, 20000]), f"glTF is read as metres: {in_metres['size_mm']}")

    (files / "tall.obj").write_text(TALL_BOX_OBJ, encoding="ascii")
    tall = tools.inspect_model("tall.obj")
    check(close(tall["size_mm"], [10, 20, 30]) and tall["watertight"], f"OBJ is read Z up: {tall}")

    picture = tools.render_preview("cube.stl", width=320, height=240)
    check(picture[:8] == b"\x89PNG\r\n\x1a\n", "the preview is a PNG")
    check(struct.unpack(">II", picture[16:24]) == (320, 240), "the preview has the size asked for")
    check(len(picture) > 2000, f"the preview shows something ({len(picture)} bytes)")

    stopped = fails(tools.run_script, "while True:\n    pass\n", timeout_seconds=2)
    check("stopped after 2 seconds" in stopped, f"a script is stopped at its time limit: {stopped[:200]}")
    raised = fails(tools.run_script, "print('before')\nraise RuntimeError('boom')\n")
    check("exit code 1" in raised and "RuntimeError: boom" in raised and "before" in raised,
          f"a failing script reports its error: {raised[-300:]}")
    (files / "broken.stl").write_bytes(b"")
    refused = fails(tools.inspect_model, "broken.stl")
    check("could not process broken.stl" in refused and "STL" in refused, f"an empty model is refused: {refused}")


def main() -> None:
    config = load_config({})
    with tempfile.TemporaryDirectory() as files, tempfile.TemporaryDirectory() as work:
        environment = {"BLENDER_FILES_DIR": files, "BLENDER_WORK_DIR": work}
        check_tools(build_tools(load_config(environment)), Path(files))
    print(f"selfcheck passed: {config.binary} runs scripts, imports, exports and renders", file=sys.stderr)


if __name__ == "__main__":
    main()
