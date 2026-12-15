"""slicer-mcp's verification of a sliced file, computed from the G-code alone.

A slice can succeed and still be wrong: made for another bed, missing a part, heating to the
wrong temperature, or carrying a filament without density. These tests hold that the reader
measures what the G-code does (and not the printer's own purge moves), and that each wrong result
fails with a reason. The G-code is built by tests/slicer_mcp_fixtures.py in the slicer's layout.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "services" / "slicer-mcp"
sys.path.insert(0, str(SERVICE))

from slicer_mcp import gcode  # noqa: E402

from slicer_mcp_fixtures import BED_TYPE, gcode_text  # noqa: E402

SETTINGS = {"printer_model": "Test Printer", "printable_area": ["0x0", "256x0", "256x256", "0x256"],
            "curr_bed_type": BED_TYPE, "nozzle_temperature_initial_layer": ["220", "220"],
            "textured_plate_temp_initial_layer": ["55"], "printable_height": "250",
            "nozzle_temperature_range_high": ["240"]}


def _verify(text: str, objects: dict[int, str] | None = None, **settings) -> dict:
    expected = gcode.expectation_from_settings({**SETTINGS, **settings}, objects={15: "cube.stl"}
                                               if objects is None else objects)
    return gcode.verify(gcode.read_gcode(text.splitlines()), expected)


def _failures(text: str, objects: dict[int, str] | None = None, **settings) -> str:
    summary = _verify(text, objects, **settings)
    assert summary["passed"] is False
    return " | ".join(summary["failures"])


# --- a good file ----------------------------------------------------------------------------------

def test_a_good_file_passes_and_the_summary_reports_what_the_gcode_does():
    summary = _verify(gcode_text())
    assert summary["passed"] is True and summary["failures"] == []
    assert summary["printer_model"] == "Test Printer"
    assert summary["bed_type"] == BED_TYPE
    assert summary["printable_area"] == {"min_x": 0.0, "min_y": 0.0, "max_x": 256.0, "max_y": 256.0}
    assert summary["excluded_areas"] == [{"min_x": 0.0, "min_y": 0.0, "max_x": 18.0, "max_y": 28.0}]
    assert summary["extrusion_bounding_box"] == {"min_x": 118.0, "min_y": 118.0, "max_x": 138.0, "max_y": 138.0}
    assert summary["object_ids_in_gcode"] == [15] and summary["objects_missing"] == []
    assert summary["nozzle_temperature_at_start_c"] == 220 and summary["bed_temperature_at_start_c"] == 55
    assert summary["nozzle_temperatures_commanded_c"] == [0, 75, 220, 250]
    assert summary["bed_temperatures_commanded_c"] == [0, 55]
    assert summary["layers"] == 2
    assert summary["print_time_seconds"] == 14 * 60 + 54
    assert summary["filament_length_mm"] == 1237.85 and summary["filament_weight_g"] == 3.75
    assert summary["max_z_mm"] == 20.0


def test_the_printers_own_purge_outside_the_bed_is_not_measured():
    # The start sequence extrudes at Y-3, off the printable area, on purpose. Only extrusion
    # between the two sequence markers counts.
    facts = gcode.read_gcode(gcode_text().splitlines())
    assert facts.extrusion_box.min_y == 118.0


# --- inside and outside the bed -------------------------------------------------------------------

def test_extrusion_outside_the_printable_area_fails():
    reason = _failures(gcode_text(objects={15: (240.0, 118.0, 20.0)}))        # reaches X 260 on a 256 mm bed
    assert "outside the printable area" in reason


def test_extrusion_that_only_touches_the_bed_edge_passes():
    assert _verify(gcode_text(objects={15: (236.0, 236.0, 20.0)}))["passed"] is True


def test_a_file_made_for_a_smaller_bed_than_the_selected_printer_fails():
    # What an unresolved printer preset produces: the slicer's default 200 x 200 mm bed.
    reason = _failures(gcode_text(printable_area="0x0,200x0,200x200,0x200", objects={15: (90.0, 90.0, 20.0)}))
    assert "printable area" in reason and "200.0" in reason and "256.0" in reason


def test_a_file_for_another_printer_model_fails():
    assert "printer model" in _failures(gcode_text(printer_model="Other Printer"))


# --- the excluded corner --------------------------------------------------------------------------

def test_extrusion_inside_the_excluded_corner_fails():
    assert "excluded area" in _failures(gcode_text(objects={15: (2.0, 2.0, 10.0)}))


def test_a_move_that_crosses_the_excluded_corner_fails_although_both_ends_are_outside():
    crossing = ("G1 X30 Y5 F9000", "G1 X5 Y30 E1")                            # cuts the 18 x 28 mm corner
    assert "excluded area" in _failures(gcode_text(extra_body=crossing))


def test_extrusion_beside_the_excluded_corner_passes():
    assert _verify(gcode_text(objects={15: (18.0, 28.0, 20.0)}))["passed"] is True


def test_an_arc_is_measured_along_its_curve_not_between_its_ends():
    # A counter-clockwise half circle from (100, 100) to (140, 100) around (120, 100): it passes
    # through (120, 80), which measuring its two ends alone would miss.
    arc = ("G1 X100 Y100 F9000", "G3 X140 Y100 I20 J0 E2")
    facts = gcode.read_gcode(gcode_text(objects={}, extra_body=arc).splitlines())
    assert facts.extrusion_box.min_y == pytest.approx(80.0, abs=0.1)
    assert facts.extrusion_box.max_y == pytest.approx(100.0, abs=0.1)


def test_a_clockwise_arc_bulges_the_other_way():
    arc = ("G1 X100 Y100 F9000", "G2 X140 Y100 I20 J0 E2")
    facts = gcode.read_gcode(gcode_text(objects={}, extra_body=arc).splitlines())
    assert facts.extrusion_box.max_y == pytest.approx(120.0, abs=0.1)
    assert facts.extrusion_box.min_y == pytest.approx(100.0, abs=0.1)


def test_a_full_circle_arc_is_measured_although_it_ends_where_it_starts():
    # A counter-clockwise full circle around (120, 100) from (100, 100) back to (100, 100).
    arc = ("G1 X100 Y100 F9000", "G3 X100 Y100 I20 J0 E5")
    facts = gcode.read_gcode(gcode_text(objects={}, extra_body=arc).splitlines())
    assert facts.extrusion_box.as_dict() == pytest.approx(
        {"min_x": 100.0, "min_y": 80.0, "max_x": 140.0, "max_y": 120.0}, abs=0.1)


def test_a_full_circle_that_leaves_the_printable_area_fails():
    # A circle of radius 20 around (250, 128): it reaches X 270 on a 256 mm bed, yet starts and
    # ends at (230, 128), inside it.
    arc = ("G1 X230 Y128 F9000", "G2 X230 Y128 I20 J0 E5")
    assert "outside the printable area" in _failures(gcode_text(extra_body=arc))


def test_a_full_circle_through_the_excluded_corner_fails():
    arc = ("G1 X40 Y14 F9000", "G3 X40 Y14 I-20 J0 E5")         # reaches X 0 at Y 14
    assert "excluded area" in _failures(gcode_text(extra_body=arc))


def test_relative_moves_and_absolute_extrusion_are_followed():
    moves = ("G1 X100 Y100 F9000", "M82", "G92 E0", "G91", "G1 X10 E1", "G1 Y10 E2", "G1 X5 E2", "G90", "M83")
    facts = gcode.read_gcode(gcode_text(objects={}, extra_body=moves).splitlines())
    # The third move repeats the extruder position (E2 again): a travel, so X stops at 110.
    assert facts.extrusion_box.as_dict() == {"min_x": 100.0, "min_y": 100.0, "max_x": 110.0, "max_y": 110.0}


# --- temperatures ---------------------------------------------------------------------------------

def test_a_wrong_nozzle_temperature_fails():
    reason = _failures(gcode_text(nozzle=200))
    assert "nozzle is at 200" in reason and "[220]" in reason


def test_a_wrong_bed_temperature_fails():
    # What a wrong plate type produces: the cool plate's 35 °C on a textured plate that needs 55.
    reason = _failures(gcode_text(bed=35))
    assert "bed is at 35" in reason and "[55]" in reason


def test_the_bed_temperature_is_the_selected_plates():
    assert _verify(gcode_text(bed=35), curr_bed_type="Cool Plate", cool_plate_temp_initial_layer=["35"])["passed"]


def test_a_print_that_never_heats_fails():
    text = "\n".join(line for line in gcode_text().splitlines() if not line.startswith(("M104", "M109", "M140", "M190")))
    reason = _failures(text)
    assert "no nozzle temperature" in reason and "no bed temperature" in reason


def test_the_start_temperature_is_the_last_one_set_before_the_print_not_the_highest():
    facts = gcode.read_gcode(gcode_text().splitlines())
    assert max(facts.nozzle_commanded) == 250                 # the purge temperature of the start sequence
    assert facts.nozzle_at_first_extrusion == 220


def test_a_temperature_for_another_tool_is_not_the_printing_tools():
    lines = gcode_text().replace("; MACHINE_START_GCODE_END", "M104 T1 S150\n; MACHINE_START_GCODE_END")
    assert gcode.read_gcode(lines.splitlines()).nozzle_at_first_extrusion == 220


def test_a_nozzle_temperature_above_the_filaments_maximum_fails_anywhere_in_the_print():
    # The print starts at the right temperature, then a command half way raises it to 320 °C.
    summary = _verify(gcode_text(extra_body=("M104 S320",)))
    reason = " | ".join(summary["failures"])
    assert summary["passed"] is False
    assert "320" in reason and "nozzle_temperature_range_high" in reason and "240" in reason
    assert summary["nozzle_temperatures_commanded_in_print_c"] == [320]


def test_a_nozzle_temperature_at_the_filaments_maximum_passes():
    assert _verify(gcode_text(extra_body=("M104 S240",)))["passed"] is True


def test_the_printers_start_sequence_may_heat_above_the_filaments_maximum():
    # The start sequence heats to 250 °C to clean the nozzle (as the P1S's does), above the
    # filament's 240: that is the printer's own routine, not the print.
    summary = _verify(gcode_text())
    assert summary["passed"] is True and 250 in summary["nozzle_temperatures_commanded_c"]


def test_an_unknown_nozzle_maximum_fails():
    reason = _failures(gcode_text(), nozzle_temperature_range_high=[])
    assert "nozzle_temperature_range_high" in reason and "cannot be checked" in reason


def test_the_nozzle_maximum_is_the_lowest_of_its_entries():
    expected = gcode.expectation_from_settings({**SETTINGS, "nozzle_temperature_range_high": ["260", "nil", "240"]})
    assert expected.max_nozzle_temperature == 240


# --- height ---------------------------------------------------------------------------------------

def test_a_print_taller_than_the_printer_fails():
    reason = _failures(gcode_text(), printable_height="15")        # the header says 20 mm
    assert "taller than the printer" in reason and "15" in reason


def test_extrusion_above_the_printable_height_fails_whatever_the_header_says():
    body = ("G1 Z260 F600", "G1 X120 Y120 F9000", "G1 X130 Y120 E.5")
    facts = gcode.read_gcode(gcode_text(extra_body=body).splitlines())
    assert facts.extrusion_max_z_mm == 260.0
    assert "taller than the printer" in _failures(gcode_text(extra_body=body))


def test_relative_z_moves_are_followed():
    body = ("G1 Z200 F600", "G91", "G1 Z30", "G1 Z30", "G90", "G1 X120 Y120 F9000", "G1 X130 Y120 E.5")
    assert gcode.read_gcode(gcode_text(extra_body=body).splitlines()).extrusion_max_z_mm == 260.0


def test_an_unknown_printable_height_fails():
    reason = _failures(gcode_text(), printable_height="")
    assert "printable_height" in reason and "cannot be checked" in reason


# --- objects --------------------------------------------------------------------------------------

def test_every_expected_object_must_be_in_the_gcode():
    both = {15: "cube.stl", 26: "clip.stl"}
    printed = {15: (118.0, 118.0, 20.0), 26: (60.0, 60.0, 10.0)}
    assert _verify(gcode_text(objects=printed), both)["passed"] is True
    summary = _verify(gcode_text(), both)                       # the G-code prints object 15 only
    assert summary["passed"] is False and summary["objects_missing"] == ["clip.stl"]
    assert "objects missing from the G-code: ['clip.stl']" in " | ".join(summary["failures"])


def test_a_single_object_plate_carries_no_object_marker():
    assert _verify(gcode_text(object_markers=False))["passed"] is True
    two = {15: "cube.stl", 26: "clip.stl"}
    assert _verify(gcode_text(object_markers=False), two)["passed"] is False


# --- what the slicer reports ----------------------------------------------------------------------

def test_a_filament_weight_of_zero_fails():
    # What an unresolved filament preset produces: a density of zero.
    assert "filament weight of zero" in _failures(gcode_text(weight_g=0.0))


def test_an_empty_print_fails():
    reason = _failures(gcode_text(objects={}, layers=0))
    assert "extrudes nothing" in reason and "no layer" in reason


def test_a_layer_count_that_differs_from_the_header_fails():
    assert "announces 5 layers" in _failures(gcode_text(header_layers=5))


def test_a_file_without_the_sequence_markers_fails():
    assert "MACHINE_START_GCODE_END" in _failures(gcode_text(markers=False))


def test_a_comment_inside_the_commands_cannot_replace_a_setting():
    text = gcode_text(extra_body=("; printable_area = 0x0,999x0,999x999,0x999",))
    assert gcode.read_gcode(text.splitlines()).printable_area.max_x == 256.0


# --- the expectation ------------------------------------------------------------------------------

def test_the_expectation_reads_presets_a_project_and_the_gcode_settings_block_alike():
    from_lists = gcode.expectation_from_settings(SETTINGS)
    from_text = gcode.expectation_from_settings({
        "printer_model": "Test Printer", "printable_area": "0x0,256x0,256x256,0x256", "curr_bed_type": BED_TYPE,
        "nozzle_temperature_initial_layer": "220,220", "textured_plate_temp_initial_layer": "55",
        "printable_height": "250", "nozzle_temperature_range_high": "240"})
    assert from_lists == from_text
    assert from_lists.nozzle_temperatures == {220} and from_lists.bed_temperatures == {55}
    assert from_lists.printable_height == 250.0 and from_lists.max_nozzle_temperature == 240


def test_a_nil_temperature_entry_is_ignored():
    expected = gcode.expectation_from_settings({**SETTINGS, "nozzle_temperature_initial_layer": ["nil", "220"]})
    assert expected.nozzle_temperatures == {220}


def test_an_unknown_bed_type_leaves_the_bed_temperature_unchecked_and_fails():
    assert "expected bed temperature is unknown" in _failures(gcode_text(), curr_bed_type="Glass")


def test_excluded_areas_are_groups_of_four_points():
    points = gcode.parse_points("0x0,28x0,28x28,0x28,0x28,8x28,8x256,0x256")
    assert [area.as_dict() for area in gcode.excluded_rectangles(points)] == [
        {"min_x": 0.0, "min_y": 0.0, "max_x": 28.0, "max_y": 28.0},
        {"min_x": 0.0, "min_y": 28.0, "max_x": 8.0, "max_y": 256.0}]
    assert gcode.excluded_rectangles(gcode.parse_points("")) == []
