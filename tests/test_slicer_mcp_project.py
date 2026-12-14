"""slicer-mcp reads a Bambu Studio project file (.3mf): its objects, plates, placements, embedded
settings and, for a sliced file, the G-code and the objects it prints.

The project is built by tests/slicer_mcp_fixtures.py with the parts and layout the slicer writes.
The file comes from an agent, so the reader's limits are tested too.
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "services" / "slicer-mcp"
sys.path.insert(0, str(SERVICE))

from slicer_mcp import project  # noqa: E402

from slicer_mcp_fixtures import BED_TYPE, PRINTER, gcode_text, write_project  # noqa: E402


def test_a_project_lists_its_objects_with_their_placement(tmp_path):
    report = project.describe(write_project(tmp_path / "parts.3mf"))
    assert report["kind"] == "project"
    assert [(entry["id"], entry["name"], entry["face_count"]) for entry in report["objects"]] == [
        (2, "bracket.stl", 12), (4, "clip.stl", 12), (6, "lid.stl", 12)]
    assert report["objects"][0]["position_mm"] == {"x": 118.0, "y": 124.0, "z": 0.0}
    assert report["objects"][0]["printable"] is True


def test_a_project_lists_each_plate_with_the_objects_on_it(tmp_path):
    report = project.describe(write_project(tmp_path / "parts.3mf"))
    assert [plate["plate"] for plate in report["plates"]] == [1, 2]
    assert report["plates"][0]["objects"] == [
        {"object_id": 2, "identify_id": 47, "name": "bracket.stl"},
        {"object_id": 4, "identify_id": 58, "name": "clip.stl"}]
    assert report["plates"][1]["objects"] == [{"object_id": 6, "identify_id": 69, "name": "lid.stl"}]


def test_a_project_reports_a_summary_of_its_embedded_settings(tmp_path):
    settings = project.describe(write_project(tmp_path / "parts.3mf"))["settings"]
    assert settings["printer_settings_id"] == PRINTER
    assert settings["printer_model"] == "Test Printer"
    assert settings["curr_bed_type"] == BED_TYPE
    assert settings["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert settings["nozzle_temperature_initial_layer"] == ["220", "220"]
    assert "textured_plate_temp_initial_layer" not in settings        # a summary, not all of them


def test_an_unsliced_project_has_no_sliced_plate_and_no_layout(tmp_path):
    report = project.describe(write_project(tmp_path / "parts.3mf"))
    assert report["sliced_plates"] == []
    assert [plate["layout"] for plate in report["plates"]] == [None, None]


def test_a_sliced_file_reports_its_sliced_plates_and_their_layout(tmp_path):
    report = project.describe(write_project(tmp_path / "parts.gcode.3mf", gcode_by_plate={1: gcode_text()}))
    assert report["sliced_plates"] == [1]
    layout = report["plates"][0]["layout"]
    assert layout["bounding_box_all"] == [118, 112, 138, 144]
    assert [entry["name"] for entry in layout["objects"]] == ["bracket.stl", "clip.stl"]
    assert report["plates"][1]["layout"] is None


def test_the_printed_objects_of_a_sliced_plate_leave_out_the_skipped_ones(tmp_path):
    path = write_project(tmp_path / "parts.gcode.3mf", gcode_by_plate={1: gcode_text()}, skipped=(58,))
    with project.open_archive(path) as archive:
        assert project.printed_objects(archive, 1) == {47: "bracket.stl"}
        assert "".join(project.gcode_lines(archive, 1)) == gcode_text()
        with pytest.raises(project.ProjectError, match="does not describe plate 2"):
            project.printed_objects(archive, 2)


def test_a_plain_3mf_model_is_not_a_project(tmp_path):
    path = tmp_path / "model.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("3D/3dmodel.model", "<model/>")
    assert project.describe(path)["kind"] == "model"


def test_a_file_that_is_not_an_archive_is_refused(tmp_path):
    path = tmp_path / "broken.3mf"
    path.write_bytes(b"solid not-a-zip")
    with pytest.raises(project.ProjectError, match="not a 3MF archive"):
        project.describe(path)


def test_a_part_larger_than_its_ceiling_is_refused(tmp_path):
    path = write_project(tmp_path / "parts.3mf")
    with project.open_archive(path) as archive, pytest.raises(project.ProjectError, match="more than the 64"):
        project.read_part(archive, project.PROJECT_SETTINGS, limit=64)


def test_xml_that_declares_a_document_type_is_refused(tmp_path):
    bomb = b'<?xml version="1.0"?><!DOCTYPE config [<!ENTITY a "aaaa">]><config>&a;</config>'
    path = write_project(tmp_path / "parts.3mf", extra_parts={project.MODEL_SETTINGS: bomb})
    with pytest.raises(project.ProjectError, match="document type"):
        project.describe(path)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-32"])
def test_xml_in_an_encoding_the_document_type_guard_cannot_read_is_refused(tmp_path, encoding):
    # The guard looks for the ASCII bytes of `<!DOCTYPE`; in UTF-16 they are not there, and the
    # XML parser would read the part anyway.
    bomb = '<?xml version="1.0"?><!DOCTYPE config [<!ENTITY a "aaaa">]><config>&a;</config>'.encode(encoding)
    path = write_project(tmp_path / "parts.3mf", extra_parts={project.MODEL_SETTINGS: bomb})
    with pytest.raises(project.ProjectError, match="does not start with"):
        project.describe(path)


def test_xml_with_a_utf8_byte_order_mark_or_leading_whitespace_is_read(tmp_path):
    settings = b'\xef\xbb\xbf\n  <config><object id="2"><metadata key="name" value="a.stl"/></object></config>'
    path = write_project(tmp_path / "parts.3mf", extra_parts={project.MODEL_SETTINGS: settings})
    with project.open_archive(path) as archive:
        objects, _ = project.read_plates(archive)
    assert objects[2]["name"] == "a.stl"


def _write_large_gcode(path: Path, size: int, line: bytes) -> None:
    """A sliced file whose G-code part unpacks to about `size` bytes (it compresses to little)."""
    write_project(path, gcode_by_plate={1: gcode_text()})
    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive, \
            archive.open("Metadata/plate_2.gcode", "w", force_zip64=True) as part:
        for _ in range(size // len(line)):
            part.write(line)


def test_the_gcode_is_read_line_by_line_not_whole(tmp_path):
    # A file below the input ceiling can hold a G-code part that unpacks far beyond the
    # container's memory. Reading it must not hold the part, or a list of its lines, in memory.
    import tracemalloc

    path = tmp_path / "large.gcode.3mf"
    _write_large_gcode(path, 24 * 1024 * 1024, b"; " + b"x" * 97 + b"\n")
    with project.open_archive(path) as archive:
        tracemalloc.start()
        try:
            count = sum(1 for _ in project.gcode_lines(archive, 2))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert count == 24 * 1024 * 1024 // 100
    assert peak < 4 * 1024 * 1024, peak


def test_a_gcode_line_longer_than_its_ceiling_is_refused(tmp_path):
    path = tmp_path / "long-line.gcode.3mf"
    _write_large_gcode(path, project.MAX_GCODE_LINE_BYTES * 4, b"x" * 1000)
    with project.open_archive(path) as archive, pytest.raises(project.ProjectError, match="longer than"):
        for _ in project.gcode_lines(archive, 2):
            pass


@pytest.mark.parametrize("part, xml", [
    (project.MODEL_SETTINGS, b'<config><object id="x"><metadata key="name" value="a.stl"/></object></config>'),
    (project.MODEL_SETTINGS, b'<config><object id="2"><metadata face_count="many"/></object></config>'),
    (project.MODEL_SETTINGS, b'<config><plate><metadata key="plater_id" value="one"/></plate></config>'),
    (project.MODEL_SETTINGS, b'<config><plate><metadata key="plater_id" value="1"/><model_instance>'
                             b'<metadata key="object_id" value="2"/><metadata key="identify_id" value="?"/>'
                             b'</model_instance></plate></config>'),
    (project.BUILD_MODEL, b'<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><build>'
                          b'<item objectid="2" transform="1 0 0 0 1 0 0 0 1 x y z"/></build></model>'),
    (project.BUILD_MODEL, b'<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><build>'
                          b'<item objectid="two"/></build></model>'),
])
def test_a_number_in_the_xml_that_is_not_a_number_is_refused_as_a_bad_file(tmp_path, part, xml):
    path = write_project(tmp_path / "parts.3mf", extra_parts={part: xml})
    with pytest.raises(project.ProjectError, match="not a number"):
        project.describe(path)


def test_settings_that_are_not_json_are_refused(tmp_path):
    path = write_project(tmp_path / "parts.3mf", extra_parts={project.PROJECT_SETTINGS: b"not json"})
    with pytest.raises(project.ProjectError, match="not valid JSON"):
        project.describe(path)
