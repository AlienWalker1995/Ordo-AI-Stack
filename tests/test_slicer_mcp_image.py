"""The slicer-mcp image, end to end: built from this checkout (the build itself checks the pinned
slicer's shipped profiles, slicer_mcp/selfcheck.py), started with the container options the render
gives it and no network at all, and driven over MCP the way the gateway drives it. A cube goes in as an
STL and comes out as a verified print file in the shared folder.

The other slicer-mcp tests replace the slicer with a fake; this one runs the real one.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import time
import uuid
import zipfile
from pathlib import Path

import pytest

from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render
from ordo.render.plugins import PluginRegistry

pytestmark = pytest.mark.docker

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICE_DIR = REPO_ROOT / "services" / "slicer-mcp"

PRINTER = "Bambu Lab P1S 0.4 nozzle"
SMALL_PRINTER = "Bambu Lab A1 mini 0.4 nozzle"
MODEL_REQUEST = {"printer": PRINTER, "process": "0.20mm Standard @BBL X1C",
                 "filament": "Bambu PLA Basic @BBL P1S 0.4 nozzle", "bed_type": "Textured PEI Plate"}

# Run inside the container, where the MCP SDK is installed: one MCP session over streamable HTTP,
# the calls given on stdin, each answer printed as a JSON line.
MCP_CLIENT = """
import asyncio, json, sys
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async def main():
    calls = json.load(sys.stdin)
    async with streamablehttp_client("http://localhost:9000/mcp") as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            print(json.dumps({"tools": {tool.name: tool.annotations.readOnlyHint for tool in listed.tools}}))
            for name, arguments in calls:
                answer = await session.call_tool(name, arguments)
                print(json.dumps({"error": answer.isError, "text": answer.content[0].text}))

asyncio.run(main())
"""


HEALTHZ_PROBE = "import urllib.request; urllib.request.urlopen('http://localhost:9000/healthz', timeout=5)"


def _docker(*args: str, timeout: int = 120, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, input=stdin)


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return _docker("info", "--format", "{{.ServerVersion}}", timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _rendered_service() -> dict:
    """The compose service the render produces for the plugin: the source of the run options."""
    registry = PluginRegistry.load(REPO_ROOT / "services")
    catalog = Catalog.load(REPO_ROOT / "catalog" / "models.yaml")
    source = Source.from_dict({"hardware": {"gpus": [], "ram_gb": 16}, "tier": "auto", "model": "auto",
                               "plugins": ["slicer-mcp"], "site": {"DATA_PATH": "/srv/ordo/data"}})
    return render(source, catalog, registry).compose_dict()["services"]["mcp-slicer"]


def _run_options(service: dict) -> list[str]:
    """`docker run` options equal to the rendered service's limits and security options."""
    limits = service["deploy"]["resources"]["limits"]
    options = ["--cpus", limits["cpus"], "--memory", limits["memory"]]
    for option in service["security_opt"]:
        options += ["--security-opt", option]
    return options


def _write_cube(path: Path, edge_mm: float) -> None:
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


@pytest.fixture(scope="module")
def slicer(tmp_path_factory):
    """(container name, shared files folder on the host) of a running, healthy slicer-mcp."""
    if not _docker_available():
        pytest.skip("no docker daemon")
    tag = f"ordo-test/slicer-mcp:{uuid.uuid4().hex[:12]}"
    name = f"ordo-test-slicer-mcp-{uuid.uuid4().hex[:8]}"
    # The build downloads the pinned slicer release and runs the selfcheck against its profiles.
    build = _docker("build", "-t", tag, str(SERVICE_DIR), timeout=1800)
    assert build.returncode == 0, f"the image did not build:\n{build.stdout[-3000:]}\n{build.stderr[-3000:]}"
    files = tmp_path_factory.mktemp("slicer-files")
    os.chmod(files, 0o777)                    # the server is uid 1000, the test runner another user
    _write_cube(files / "cube.stl", 20)
    _write_cube(files / "too-big.stl", 200)
    try:
        started = _docker("run", "-d", "--name", name, "--network", "none", *_run_options(_rendered_service()),
                          "-v", f"{files}:/files", tag)
        assert started.returncode == 0, started.stderr
        deadline = time.monotonic() + 90
        while True:
            # The rendered probe (the default MCP probe), then the server's own /healthz: the
            # slicer, its presets and both writable folders are in place.
            probe = _docker("exec", name, *_rendered_service()["healthcheck"]["test"][1:])
            if probe.returncode == 0:
                probe = _docker("exec", name, "python3", "-c", HEALTHZ_PROBE)
            if probe.returncode == 0:
                break
            assert time.monotonic() < deadline, f"never healthy: {probe.stderr}\n{_docker('logs', name).stderr[-2000:]}"
            time.sleep(1)
        yield name, files
    finally:
        _docker("rm", "-f", name)
        _docker("rmi", "-f", tag)


def _call(container: str, *calls: tuple[str, dict]) -> tuple[dict, list[dict]]:
    """Call tools over MCP from inside the container. Returns (tools listed, one answer per call)."""
    ran = _docker("exec", "-i", container, "python", "-c", MCP_CLIENT, stdin=json.dumps(calls), timeout=900)
    assert ran.returncode == 0, ran.stderr[-3000:]
    lines = [json.loads(line) for line in ran.stdout.splitlines() if line.startswith("{")]
    return lines[0]["tools"], lines[1:]


def test_the_server_offers_its_four_tools_and_marks_the_reading_ones(slicer):
    container, _ = slicer
    tools, _ = _call(container)
    assert tools == {"inspect_model": True, "list_presets": True, "slice_model": False, "verify_sliced_file": True}


def test_a_cube_is_sliced_into_a_verified_print_file(slicer):
    container, files = slicer
    _, (inspected, sliced, verified) = _call(
        container,
        ("inspect_model", {"path": "cube.stl"}),
        ("slice_model", {"files": ["cube.stl"], **MODEL_REQUEST}),
        ("verify_sliced_file", {"path": "cube.gcode.3mf", "printer": PRINTER}))
    assert not inspected["error"], inspected["text"]
    assert json.loads(inspected["text"])["meshes"][0]["size_mm"] == {"x": 20.0, "y": 20.0, "z": 20.0}

    assert not sliced["error"], sliced["text"]
    result = json.loads(sliced["text"])
    summary = result["verification"]
    assert result["path"] == "cube.gcode.3mf" and summary["passed"] is True
    # The values an unresolved preset gets wrong (a 200 mm bed, the cool plate's 35 °C, no weight).
    assert summary["printer_model"] == "Bambu Lab P1S"
    assert summary["printable_area"] == {"min_x": 0.0, "min_y": 0.0, "max_x": 256.0, "max_y": 256.0}
    assert summary["excluded_areas"] == [{"min_x": 0.0, "min_y": 0.0, "max_x": 18.0, "max_y": 28.0}]
    assert summary["nozzle_temperature_at_start_c"] == 220 and summary["bed_temperature_at_start_c"] == 55
    assert summary["layers"] == 100 and summary["filament_weight_g"] > 1 and summary["print_time_seconds"] > 60
    box = summary["extrusion_bounding_box"]
    assert 19 < box["max_x"] - box["min_x"] < 21 and 19 < box["max_y"] - box["min_y"] < 21

    # The file is in the shared folder, where the printer plugin reads it.
    with zipfile.ZipFile(files / "cube.gcode.3mf") as archive:
        gcode = archive.read("Metadata/plate_1.gcode").decode()
    assert "; printable_area = 0x0,256x0,256x256,0x256" in gcode
    assert "machine: P1S" in gcode.split("; MACHINE_START_GCODE_END")[0]
    assert result["bytes"] == (files / "cube.gcode.3mf").stat().st_size
    # Readable by the other users of the folder (this test runs as one: not the server's uid).
    assert stat.S_IMODE((files / "cube.gcode.3mf").stat().st_mode) & 0o044 == 0o044

    assert not verified["error"], verified["text"]
    assert json.loads(verified["text"])["verification"]["passed"] is True


def test_a_model_larger_than_the_bed_is_an_error_and_leaves_no_file(slicer):
    container, files = slicer
    request = {"files": ["too-big.stl"], "printer": SMALL_PRINTER, "process": "0.20mm Standard @BBL A1M",
               "filament": "Bambu PLA Basic @BBL A1M", "bed_type": "Textured PEI Plate"}
    _, (answer,) = _call(container, ("slice_model", request))
    assert answer["error"] is True and "the slicer failed" in answer["text"]
    assert not (files / "too-big.gcode.3mf").exists()


def test_a_path_outside_the_shared_folder_is_refused(slicer):
    container, _ = slicer
    _, (answer,) = _call(container, ("inspect_model", {"path": "../etc/passwd"}))
    assert answer["error"] is True and "outside the shared files folder" in answer["text"]


def test_the_server_user_cannot_write_to_the_server_or_the_slicer(slicer):
    container, _ = slicer
    assert _docker("exec", container, "touch", "/app/x").returncode != 0
    assert _docker("exec", container, "touch", "/opt/bambustudio/x").returncode != 0
    assert _docker("exec", container, "touch", "/tmp/x", "/files/x").returncode == 0
    assert _docker("exec", container, "id", "-u").stdout.strip() == "1000"
