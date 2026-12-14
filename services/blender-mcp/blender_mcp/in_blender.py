"""Runs INSIDE Blender (`blender --background --python in_blender.py -- job.json`), once per call.

It reads one job, does it in a fresh scene, and writes a report as JSON. The server (runner.py)
starts it and reads the report; nothing here is imported by the server, and `bpy` exists only
inside Blender.

Units: one Blender unit is one millimetre in every scene this file prepares. STL, OBJ and PLY
carry no unit and are read as millimetres, the way a slicer reads them. 3MF carries its unit and
is converted by the add-on. glTF is in metres by its specification, and Blender's importer
converts it to the scene's unit.
"""
from __future__ import annotations

import json
import math
import os
import runpy
import sys
from pathlib import Path

import bmesh
import bpy
from mathutils import Vector

MILLIMETRES_PER_METRE = 1000.0
PREVIEW_SAMPLES = 32
PREVIEW_MARGIN = 0.08                                  # of the model's size, kept free around it
PREVIEW_BACKGROUND = (0.85, 0.87, 0.9, 1.0)            # a light neutral grey
PREVIEW_MODEL_COLOUR = (0.25, 0.42, 0.62, 1.0)         # a mid blue that stands out from it


def main() -> None:
    job = json.loads(Path(sys.argv[sys.argv.index("--") + 1]).read_text(encoding="utf-8"))
    prepare_scene()
    if job["action"] == "script":
        # The script's own output is the result: it prints, and the server returns what it printed.
        os.chdir(job["working_directory"])
        runpy.run_path(job["script_file"], run_name="__main__")
        return
    try:
        report = process_model(job)
    except Exception as error:
        # Say why in the report: Blender's own output ends with unrelated lines.
        report = {"error": f"{type(error).__name__}: {error}"}
    Path(job["result_file"]).write_text(json.dumps(report), encoding="utf-8")


def process_model(job: dict) -> dict:
    import_model(Path(job["model"]))
    report = describe_scene()
    action = job["action"]
    if action == "export":
        export_model(Path(job["output"]), job["format"])
    elif action == "render":
        render_preview(Path(job["output"]), job["width"], job["height"])
    elif action != "inspect":
        raise ValueError(f"unknown action {action!r}")
    return report


def prepare_scene() -> None:
    """An empty scene in millimetres (factory settings start with a cube, a camera and a light)."""
    bpy.data.batch_remove(list(bpy.data.objects))
    units = bpy.context.scene.unit_settings
    units.system = "METRIC"
    units.scale_length = 1.0 / MILLIMETRES_PER_METRE
    units.length_unit = "MILLIMETERS"


# --- import and export -----------------------------------------------------------------------------

def import_model(path: Path) -> None:
    suffix = path.suffix.lower()
    file = str(path)
    if suffix == ".stl":
        bpy.ops.wm.stl_import(filepath=file)
    elif suffix == ".ply":
        bpy.ops.wm.ply_import(filepath=file)
    elif suffix == ".obj":
        # As written, Z up: the way a slicer reads an OBJ (Blender's default assumes Y up).
        bpy.ops.wm.obj_import(filepath=file, forward_axis="Y", up_axis="Z")
    elif suffix == ".3mf":
        bpy.ops.import_mesh.threemf(filepath=file)
    elif suffix in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=file)
    else:
        raise ValueError(f"no importer for {suffix}")
    if not mesh_objects():
        raise ValueError(f"{path.name} holds no mesh")


def export_model(path: Path, model_format: str) -> None:
    file = str(path)
    if model_format == "stl":
        bpy.ops.wm.stl_export(filepath=file, apply_modifiers=True)
    elif model_format == "3mf":
        # The plain 3MF core format, without a thumbnail (drawing one needs a display).
        bpy.ops.export_mesh.threemf(filepath=file, use_orca_format="STANDARD", thumbnail_mode="NONE",
                                    use_mesh_modifiers=True)
    else:
        raise ValueError(f"no exporter for {model_format}")
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"Blender wrote no {path.name}")


# --- measuring -------------------------------------------------------------------------------------

def mesh_objects() -> list:
    return [item for item in bpy.context.scene.objects if item.type == "MESH"]


def describe_scene() -> dict:
    """Each mesh object as it will be exported (modifiers and its placement applied), in millimetres."""
    graph = bpy.context.evaluated_depsgraph_get()
    objects = []
    low = Vector((math.inf, math.inf, math.inf))
    high = Vector((-math.inf, -math.inf, -math.inf))
    for item in mesh_objects():
        evaluated = item.evaluated_get(graph)
        mesh = bmesh.new()
        mesh.from_mesh(evaluated.to_mesh())
        mesh.transform(evaluated.matrix_world)
        evaluated.to_mesh_clear()
        described = describe_mesh(item.name, mesh)
        mesh.free()
        objects.append(described)
        if described["vertices"]:
            low = Vector(min(a, b) for a, b in zip(low, described["min_mm"], strict=True))
            high = Vector(max(a, b) for a, b in zip(high, described["max_mm"], strict=True))
    return {
        "objects": objects,
        "min_mm": rounded(low), "max_mm": rounded(high), "size_mm": rounded(high - low),
        "triangles": sum(item["triangles"] for item in objects),
        "watertight": all(item["watertight"] for item in objects),
    }


def describe_mesh(name: str, mesh) -> dict:
    """`watertight`: every edge joins exactly two faces, so the mesh encloses a volume. The volume
    is reported only then (it means nothing for an open mesh)."""
    open_edges = sum(1 for edge in mesh.edges if not edge.is_manifold)
    watertight = bool(mesh.faces) and open_edges == 0
    points = [vertex.co for vertex in mesh.verts]
    low = Vector(min(point[axis] for point in points) for axis in range(3)) if points else Vector()
    high = Vector(max(point[axis] for point in points) for axis in range(3)) if points else Vector()
    return {
        "name": name,
        "vertices": len(mesh.verts), "edges": len(mesh.edges), "faces": len(mesh.faces),
        "triangles": len(mesh.calc_loop_triangles()),
        "min_mm": rounded(low), "max_mm": rounded(high), "size_mm": rounded(high - low),
        "surface_area_mm2": round(sum(face.calc_area() for face in mesh.faces), 3),
        "watertight": watertight,
        "open_edges": open_edges,
        "volume_mm3": round(abs(mesh.calc_volume(signed=True)), 3) if watertight else None,
    }


def rounded(vector) -> list[float]:
    return [round(value, 4) for value in vector]


# --- preview ---------------------------------------------------------------------------------------

def render_preview(path: Path, width: int, height: int) -> None:
    """A picture of the model from the front right, above, with the whole model in view. Rendered
    on the CPU with Cycles, the one render engine that needs no display and no GPU."""
    scene = bpy.context.scene
    scene.render.resolution_x = width
    scene.render.resolution_y = height
    scene.render.resolution_percentage = 100

    camera = bpy.data.objects.new("preview", bpy.data.cameras.new("preview"))
    scene.collection.objects.link(camera)
    scene.camera = camera
    toward_camera = Vector((1.0, -1.0, 0.8)).normalized()
    camera.rotation_euler = (-toward_camera).to_track_quat("-Z", "Y").to_euler()
    bpy.context.view_layer.update()
    # Blender places the camera so that every corner of the model's bounding box is in the picture.
    report = describe_scene()
    corners = [value
               for x in (report["min_mm"][0], report["max_mm"][0])
               for y in (report["min_mm"][1], report["max_mm"][1])
               for z in (report["min_mm"][2], report["max_mm"][2])
               for value in (x, y, z)]
    location, _ = camera.camera_fit_coords(bpy.context.evaluated_depsgraph_get(), corners)
    size = max((Vector(report["max_mm"]) - Vector(report["min_mm"])).length, 0.001)
    camera.location = Vector(location) + toward_camera * size * PREVIEW_MARGIN
    distance = (camera.location - (Vector(report["min_mm"]) + Vector(report["max_mm"])) / 2).length
    camera.data.clip_start = distance / 1000
    camera.data.clip_end = distance + size * 2

    sun = bpy.data.objects.new("preview-sun", bpy.data.lights.new("preview-sun", "SUN"))
    sun.data.energy = 2.0
    sun.data.angle = math.radians(10)                      # soft shadow edges
    sun.rotation_euler = Vector((-0.3, -0.5, 1.0)).to_track_quat("Z", "Y").to_euler()
    scene.collection.objects.link(sun)
    scene.world = bpy.data.worlds.new("preview")
    background = next(node for node in scene.world.node_tree.nodes if node.type == "BACKGROUND")
    background.inputs["Color"].default_value = PREVIEW_BACKGROUND
    background.inputs["Strength"].default_value = 0.7

    # One plain material and flat faces for every object, so the shape reads the same whatever
    # materials and normals the file carries.
    material = bpy.data.materials.new("preview")
    material.diffuse_color = PREVIEW_MODEL_COLOUR
    shader = next(node for node in material.node_tree.nodes if node.type == "BSDF_PRINCIPLED")
    shader.inputs["Base Color"].default_value = PREVIEW_MODEL_COLOUR
    shader.inputs["Roughness"].default_value = 0.6
    bpy.context.view_layer.material_override = material
    for item in mesh_objects():
        item.data.shade_flat()

    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = PREVIEW_SAMPLES
    scene.cycles.use_denoising = True
    scene.view_settings.view_transform = "Standard"       # colours as set, no film-like tone curve
    scene.render.image_settings.file_format = "PNG"
    scene.render.filepath = str(path)
    bpy.ops.render.render(write_still=True)
    if not path.is_file():
        raise ValueError("Blender wrote no picture")


main()
