"""slicer-mcp resolves a shipped preset into the full preset the slicer's command line needs.

The slicer's command line does not follow `inherits` or `include`: given a shipped preset file it
silently slices with built-in defaults (a 200 x 200 mm bed, no start G-code, a filament density of
zero). These tests hold the resolution rules on a small profiles folder shaped like the shipped
one (tests/slicer_mcp_fixtures.py). The shipped profiles of the pinned release are checked when
the image is built (slicer_mcp/selfcheck.py) and in the docker job (tests/test_slicer_mcp_image.py).
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "services" / "slicer-mcp"
sys.path.insert(0, str(SERVICE))

from slicer_mcp.presets import PresetError, PresetLibrary, values, whole_numbers  # noqa: E402

from slicer_mcp_fixtures import FILAMENT, PRINTER, PROCESS, PROFILE_FILES, START_GCODE, write_profiles  # noqa: E402


@pytest.fixture
def library(tmp_path) -> PresetLibrary:
    return PresetLibrary(write_profiles(tmp_path))


def _library_with(tmp_path, changes: dict[str, dict]) -> PresetLibrary:
    files = copy.deepcopy(PROFILE_FILES)
    for sub_path, content in changes.items():
        files.setdefault(sub_path, {}).update(content)
    return PresetLibrary(write_profiles(tmp_path, files))


# --- inherits -------------------------------------------------------------------------------------

def test_a_printer_gets_its_bed_from_the_presets_it_inherits_from(library):
    full = library.full_preset("printer", "BBL", PRINTER)
    # Not the 200 x 200 mm of the root preset, and not absent: the middle preset's 256 x 256 mm.
    assert full["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert full["bed_exclude_area"] == ["0x0", "18x0", "18x28", "0x28"]
    assert full["printable_height"] == "250"
    assert full["printer_model"] == "Test Printer"


def test_the_nearest_preset_wins_over_its_ancestors(library):
    full = library.full_preset("filament", "BBL", FILAMENT)
    assert full["filament_density"] == ["1.26"]                       # the parent's, not the root's 0
    assert full["textured_plate_temp_initial_layer"] == ["55"]        # the parent's, not the root's 45
    assert full["cool_plate_temp_initial_layer"] == ["35"]            # only the root sets it
    assert full["nozzle_temperature_initial_layer"] == ["220", "220"]  # the preset's own


def test_a_full_preset_is_a_file_the_command_line_accepts(library):
    full = library.full_preset("process", "BBL", PROCESS)
    assert (full["type"], full["name"], full["from"]) == ("process", PROCESS, "system")
    assert full["setting_id"] == "GP900"
    assert "inherits" not in full and "include" not in full and "instantiation" not in full


def test_a_filament_without_an_id_carries_its_parents(library):
    full = library.full_preset("filament", "BBL", FILAMENT)
    assert full["filament_id"] == "GFT00"
    assert full["setting_id"] == "GFSA900"


# --- include --------------------------------------------------------------------------------------

def test_a_gcode_template_is_included(library):
    assert library.full_preset("printer", "BBL", PRINTER)["machine_start_gcode"] == START_GCODE


def test_a_variant_template_is_applied_after_the_parent_and_before_the_presets_own_keys(library):
    full = library.full_preset("filament", "BBL", FILAMENT)
    assert full["filament_extruder_variant"] == ["Direct Drive Standard", "Direct Drive High Flow"]
    # The template widened it to two entries; the preset's own value then replaced the template's.
    assert full["nozzle_temperature"] == ["220", "220"]
    assert full["filament_retraction_length"] == ["nil", "0.4"]


def test_an_include_whose_single_value_contradicts_the_inherited_one_is_refused(tmp_path):
    # The slicer applies such a value only when it differs from a built-in default, which this
    # server does not know: it refuses instead of guessing.
    library = _library_with(tmp_path, {"filament/fdm_filament_template_direct_dual.json": {"filament_density": ["1.1"]}})
    with pytest.raises(PresetError, match="filament_density"):
        library.full_preset("filament", "BBL", FILAMENT)


def test_an_include_may_repeat_a_single_value_the_parent_does_not_set(tmp_path):
    library = _library_with(tmp_path, {"filament/fdm_filament_template_direct_dual.json": {"min_temperature": ["0"]}})
    assert library.full_preset("filament", "BBL", FILAMENT)["min_temperature"] == ["0"]


# --- per-extruder-variant arrays and nil ----------------------------------------------------------

def test_a_per_variant_array_replaces_the_parents_whole(library):
    printer = library.full_preset("printer", "BBL", PRINTER)
    assert printer["printer_extruder_variant"] == ["Direct Drive Standard", "Direct Drive High Flow"]
    assert printer["retraction_length"] == ["0.8", "0.8"]            # two entries, not the root's one
    process = library.full_preset("process", "BBL", PROCESS)
    assert process["outer_wall_speed"] == ["200", "350"]
    assert len(process["outer_wall_speed"]) == len(process["print_extruder_variant"])


def test_a_nil_entry_is_kept_as_written(library):
    # `nil` tells the slicer the filament does not override the printer's value for that variant.
    full = library.full_preset("filament", "BBL", FILAMENT)
    assert full["filament_retraction_length"][0] == "nil"
    assert whole_numbers({"nozzle_temperature": ["nil", "220"]}, "nozzle_temperature") == {220}  # nil is no number


# --- listing and refusals -------------------------------------------------------------------------

def test_only_selectable_presets_are_listed(library):
    assert library.names("printer", "BBL") == [PRINTER]
    assert library.names("process", "BBL") == [PROCESS]
    assert library.names("filament", "BBL") == [FILAMENT]
    assert library.vendors() == ["BBL"]


def test_a_base_preset_cannot_be_sliced_with(library):
    with pytest.raises(PresetError, match="base of other"):
        library.full_preset("filament", "BBL", "fdm_filament_pla")


@pytest.mark.parametrize("kind, vendor, name, message", [
    ("printer", "BBL", "No Such Printer", "no printer preset named"),
    ("printer", "Nobody", PRINTER, "no vendor named"),
    ("nozzle", "BBL", PRINTER, "kind must be one of"),
])
def test_an_unknown_preset_vendor_or_kind_is_refused_by_name(library, kind, vendor, name, message):
    with pytest.raises(PresetError, match=message):
        library.full_preset(kind, vendor, name)


def test_a_missing_parent_is_refused(tmp_path):
    library = _library_with(tmp_path, {f"machine/{PRINTER}.json": {"inherits": "fdm_gone"}})
    with pytest.raises(PresetError, match="fdm_gone"):
        library.full_preset("printer", "BBL", PRINTER)


def test_a_preset_that_inherits_from_itself_is_refused(tmp_path):
    library = _library_with(tmp_path, {"machine/fdm_machine_common.json": {"inherits": "fdm_test_common"}})
    with pytest.raises(PresetError, match="inherits from itself"):
        library.full_preset("printer", "BBL", PRINTER)


def test_an_index_entry_cannot_point_outside_the_vendor_folder(tmp_path):
    root = write_profiles(tmp_path)
    (tmp_path / "outside.json").write_text('{"type": "machine", "name": "x", "instantiation": "true"}', encoding="utf-8")
    index = root / "BBL.json"
    index.write_text(index.read_text(encoding="utf-8").replace(f"machine/{PRINTER}.json", "../outside.json"),
                     encoding="utf-8")
    with pytest.raises(PresetError, match="outside the vendor's folder"):
        PresetLibrary(root).full_preset("printer", "BBL", PRINTER)


def test_values_reads_a_single_value_and_a_list_alike():
    assert values({"a": "1", "b": ["2", "3"]}, "a") == ["1"]
    assert values({"a": "1", "b": ["2", "3"]}, "b") == ["2", "3"]
    assert values({}, "a") == []
