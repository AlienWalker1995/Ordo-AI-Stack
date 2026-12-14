"""The blender-mcp image, end to end: built from this checkout (the build itself runs every tool
against the pinned Blender, blender_mcp/selfcheck.py), started with the container options the
render gives it and no network at all, and driven over MCP the way the gateway drives it. A script makes a
model, the model is measured, exported and rendered, and the container's limits hold for a script.

tests/test_blender_mcp_tools.py replaces Blender with a fake; this runs the real one.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import struct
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
SERVICE_DIR = REPO_ROOT / "services" / "blender-mcp"

# A 30 x 20 x 10 mm box standing on the bed.
MAKE_BOX = """
import bpy
bpy.ops.mesh.primitive_cube_add(size=1, location=(0, 0, 5), scale=(30, 20, 10))
bpy.ops.wm.stl_export(filepath="box.stl")
print("box written, unit scale", round(bpy.context.scene.unit_settings.scale_length, 6))
"""

# What a script can and cannot do in the container, printed as one JSON line.
PROBE = """
import json, os, socket
def attempt(action):
    try:
        action()
        return "allowed"
    except Exception as error:
        return type(error).__name__
print("PROBE " + json.dumps({
    "uid": os.getuid(),
    "write_image": attempt(lambda: open("/app/x", "w")),
    "write_blender": attempt(lambda: open("/opt/blender/x", "w")),
    "write_tmp": attempt(lambda: open("/tmp/x", "w").close()),
    "write_files": attempt(lambda: open("probe.txt", "w").close()),
    "resolve": attempt(lambda: socket.getaddrinfo("example.com", 443)),
    "connect": attempt(lambda: socket.create_connection(("192.0.2.1", 443), timeout=3)),
    "environment": sorted(os.environ),
}))
"""

HEALTHZ_PROBE = "import urllib.request; urllib.request.urlopen('http://localhost:9000/healthz', timeout=5)"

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
            print(json.dumps({"tools": {tool.name: bool(tool.annotations and tool.annotations.readOnlyHint)
                                        for tool in listed.tools}}))
            for name, arguments in calls:
                answer = await session.call_tool(name, arguments)
                item = answer.content[0]
                print(json.dumps({"error": answer.isError, "type": item.type,
                                  "text": getattr(item, "text", ""), "data": getattr(item, "data", ""),
                                  "mime": getattr(item, "mimeType", "")}))

asyncio.run(main())
"""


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
                               "plugins": ["blender-mcp"], "site": {"DATA_PATH": "/srv/ordo/data"}})
    return render(source, catalog, registry).compose_dict()["services"]["mcp-blender"]


def _run_options(service: dict) -> list[str]:
    """`docker run` options equal to the rendered service's limits and security options."""
    limits = service["deploy"]["resources"]["limits"]
    options = ["--cpus", limits["cpus"], "--memory", limits["memory"]]
    for option in service["security_opt"]:
        options += ["--security-opt", option]
    return options


@pytest.fixture(scope="module")
def blender(tmp_path_factory):
    """(container name, shared files folder on the host) of a running, healthy blender-mcp."""
    if not _docker_available():
        pytest.skip("no docker daemon")
    tag = f"ordo-test/blender-mcp:{uuid.uuid4().hex[:12]}"
    name = f"ordo-test-blender-mcp-{uuid.uuid4().hex[:8]}"
    # The build downloads the pinned Blender release and runs the selfcheck against it.
    build = _docker("build", "-t", tag, str(SERVICE_DIR), timeout=1800)
    assert build.returncode == 0, f"the image did not build:\n{build.stdout[-3000:]}\n{build.stderr[-3000:]}"
    files = tmp_path_factory.mktemp("blender-files")
    os.chmod(files, 0o777)                    # the server is uid 1000, the test runner another user
    try:
        started = _docker("run", "-d", "--name", name, "--network", "none", *_run_options(_rendered_service()),
                          "-v", f"{files}:/files", tag)
        assert started.returncode == 0, started.stderr
        deadline = time.monotonic() + 90
        while True:
            # The rendered probe (the default MCP probe), then the server's own /healthz: Blender
            # and both writable folders are in place.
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


def test_the_server_offers_its_four_tools_and_marks_the_reading_ones(blender):
    container, _ = blender
    tools, _ = _call(container)
    assert tools == {"run_script": False, "inspect_model": True, "export_model": False, "render_preview": True}


def test_a_script_makes_a_model_that_is_measured_exported_and_rendered(blender):
    container, files = blender
    _, (made, measured, exported, measured_3mf, preview) = _call(
        container,
        ("run_script", {"script": MAKE_BOX}),
        ("inspect_model", {"path": "box.stl"}),
        ("export_model", {"path": "box.stl", "format": "3mf"}),
        ("inspect_model", {"path": "box.3mf"}),
        ("render_preview", {"path": "box.3mf", "width": 320, "height": 240}))

    assert not made["error"], made["text"]
    result = json.loads(made["text"])
    assert "box written, unit scale 0.001" in result["output"]         # one unit is one millimetre
    assert result["files"] == [{"path": "box.stl", "bytes": (files / "box.stl").stat().st_size}]

    assert not measured["error"], measured["text"]
    report = json.loads(measured["text"])
    assert report["size_mm"] == [30.0, 20.0, 10.0] and report["min_mm"] == [-15.0, -10.0, 0.0]
    assert report["triangles"] == 12 and report["watertight"] is True
    assert report["objects"][0]["volume_mm3"] == pytest.approx(6000, abs=0.5)
    assert report["objects"][0]["surface_area_mm2"] == pytest.approx(2200, abs=0.5)

    assert not exported["error"], exported["text"]
    export = json.loads(exported["text"])
    assert export["path"] == "box.3mf" and export["bytes"] == (files / "box.3mf").stat().st_size
    # Readable by the other users of the folder (this test runs as one: not the server's uid).
    assert stat.S_IMODE((files / "box.3mf").stat().st_mode) & 0o044 == 0o044
    with zipfile.ZipFile(files / "box.3mf") as archive:                # a 3MF, in millimetres
        model = archive.read("3D/3dmodel.model").decode()
    assert 'unit="millimeter"' in model

    assert not measured_3mf["error"], measured_3mf["text"]
    assert json.loads(measured_3mf["text"])["size_mm"] == pytest.approx([30.0, 20.0, 10.0], abs=0.001)

    assert not preview["error"], preview["text"]
    assert preview["type"] == "image" and preview["mime"] == "image/png"   # an image, not text
    picture = base64.b64decode(preview["data"])
    assert picture[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", picture[16:24]) == (320, 240)
    assert len(picture) > 2000


def test_a_script_is_held_by_the_container(blender):
    container, files = blender
    _, (answer,) = _call(container, ("run_script", {"script": PROBE}))
    assert not answer["error"], answer["text"]
    output = json.loads(answer["text"])["output"]
    probe = json.loads(next(line for line in output.splitlines() if line.startswith("PROBE ")).removeprefix("PROBE "))
    assert probe["uid"] == 1000
    # The server's code and Blender belong to root: the script's user cannot change them.
    assert probe["write_image"] == "PermissionError" and probe["write_blender"] == "PermissionError"
    assert probe["write_tmp"] == "allowed" and probe["write_files"] == "allowed"
    assert probe["resolve"] != "allowed" and probe["connect"] != "allowed"                  # no network
    # Blender's own variables and the four the server sets: nothing of the server's environment.
    assert {"HOME", "TMPDIR", "BLENDER_USER_RESOURCES", "PATH"} <= set(probe["environment"])
    assert not [name for name in probe["environment"] if "KEY" in name or "TOKEN" in name or "SECRET" in name]
    assert (files / "probe.txt").exists()


def test_a_script_is_stopped_at_its_time_limit_and_a_failing_one_reports_its_error(blender):
    container, _ = blender
    started = time.monotonic()
    _, (stopped, failed) = _call(
        container,
        ("run_script", {"script": "while True:\n    pass\n", "timeout_seconds": 3}),
        ("run_script", {"script": "print('before')\nraise RuntimeError('boom')\n"}))
    assert stopped["error"] is True and "was stopped after 3 seconds" in stopped["text"]
    assert time.monotonic() - started < 120
    assert failed["error"] is True and "exit code 1" in failed["text"]
    assert "RuntimeError: boom" in failed["text"] and "before" in failed["text"]
    # Nothing of the stopped Blender is left running.
    processes = _docker("exec", container, "sh", "-c", "cat /proc/[0-9]*/comm").stdout.split()
    assert "blender" not in processes


def test_a_path_outside_the_shared_folder_is_refused(blender):
    container, _ = blender
    _, (answer,) = _call(container, ("inspect_model", {"path": "../etc/passwd"}))
    assert answer["error"] is True and "outside the shared files folder" in answer["text"]
