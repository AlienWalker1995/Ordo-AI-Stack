"""The tools the slicer MCP server offers, as plain methods (no MCP import: server.py registers them).

`slice_model` is the one that matters. It never returns a file it has not checked: the sliced
G-code is read back and verified (gcode.py) against the presets or the project it was made from,
and a slice that fails that check is an error with the reasons, not a file.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import gcode, project
from .engine import EngineError, SliceJob, SlicerEngine
from .files import SLICED_SUFFIX, FileError, FileStore, default_output_name
from .presets import KINDS, VARIANT_KEYS, PresetError, PresetLibrary, values

TOOL_NAMES = ("inspect_model", "list_presets", "slice_model", "verify_sliced_file")

DEFAULT_VENDOR = "BBL"
MAX_MODEL_FILES = 32
MAX_LISTED_PRESETS = 200
SHARED_FILE_MODE = 0o644
# A slicer run is not started with less time than this left of the call's budget.
MIN_RUN_SECONDS = 5
# What to do when the shared folder takes no writes (README.md, "Enable it").
FOLDER_FIX = ("create <DATA_PATH>/bambu-printer on the host and make it writable by uid 1000 "
              "(`sudo chown 1000:1000 <DATA_PATH>/bambu-printer`), then try again")


class ToolError(Exception):
    """A request the server refuses, or a slice that failed. The message is for the agent."""


class CallDeadline:
    """The one deadline of a whole tool call. The gateway stops waiting for a call after the
    manifest's `timeout`; the server must be done (or have given up) before that, so every wait
    and every slicer run of the call comes out of one budget."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._ends = time.monotonic() + seconds

    def remaining(self) -> float:
        return self._ends - time.monotonic()

    def budget_for(self, what: str) -> float:
        """The time left for one step; a ToolError when too little is left to start it."""
        left = self.remaining()
        if left < MIN_RUN_SECONDS:
            raise ToolError(f"this call's {self.seconds:.0f} second budget is used up before {what}: "
                            "nothing was written, try again")
        return left


class SlicerTools:
    def __init__(self, library: PresetLibrary, engine: SlicerEngine, files: FileStore, work_root: Path,
                 call_seconds: float = 840) -> None:
        self._library = library
        self._engine = engine
        self._files = files
        self._work_root = Path(work_root)
        self._call_seconds = call_seconds
        # One slicer process at a time: the container has one CPU and a fixed memory ceiling.
        self._one_job = threading.Lock()

    @contextlib.contextmanager
    def _job(self, deadline: CallDeadline):
        """Hold the slicer for one call, waiting for it no longer than the call's budget allows."""
        if not self._one_job.acquire(timeout=max(0.0, deadline.remaining())):
            raise ToolError(f"another job held the slicer for this call's whole {deadline.seconds:.0f} second "
                            "budget: try again later")
        try:
            yield
        finally:
            self._one_job.release()

    # --- inspect ------------------------------------------------------------------------------------

    def inspect_model(self, path: str) -> dict:
        """Describe a model or project file in the shared files folder (`path` is relative to it):
        .stl, .obj, .step or .3mf. Reports each mesh's dimensions as the slicer measures them and,
        for a Bambu Studio project (.3mf with plates), its objects, plates (with the plate numbers
        slice_model takes), which plates are already sliced, and a summary of its embedded
        settings. Changes nothing."""
        deadline = CallDeadline(self._call_seconds)
        model = self._input(path)
        report: dict[str, Any] = {"path": self._files.relative(model), "bytes": model.stat().st_size}
        if model.name.lower().endswith(".3mf"):
            report.update(self._guarded(project.describe, model))
        else:
            report["kind"] = "model"
        with self._job(deadline), tempfile.TemporaryDirectory(dir=self._work_root) as work_dir:
            report["meshes"] = self._guarded(self._engine.mesh_info, model, Path(work_dir),
                                             deadline.budget_for("measuring the model"))
        return report

    # --- presets ------------------------------------------------------------------------------------

    def list_presets(self, kind: str, printer: str = "", search: str = "", vendor: str = DEFAULT_VENDOR) -> dict:
        """List the slicer's system presets of one `kind`: `printer`, `process` or `filament`.
        For process and filament presets give `printer` (a printer preset name) to list only the
        ones made for it: slice_model refuses a preset that is not. `search` keeps names that
        contain it (case-insensitive). `vendor` is the profile set (default BBL, Bambu Lab).
        Changes nothing."""
        if kind not in KINDS:
            raise ToolError(f"kind must be one of {', '.join(KINDS)}")
        if printer and kind != "printer":
            self._guarded(self._library.full_preset, "printer", vendor, printer)
        presets = []
        for name in self._guarded(self._library.names, kind, vendor):
            if search and search.lower() not in name.lower():
                continue
            full = self._guarded(self._library.full_preset, kind, vendor, name)
            if printer and kind != "printer" and printer not in values(full, "compatible_printers"):
                continue
            presets.append(_preset_summary(kind, name, full))
        return {"vendor": vendor, "vendors": self._library.vendors(), "kind": kind, "count": len(presets),
                "truncated": len(presets) > MAX_LISTED_PRESETS, "presets": presets[:MAX_LISTED_PRESETS],
                "bed_types": sorted(gcode.BED_TEMPERATURE_KEYS)}

    # --- slice --------------------------------------------------------------------------------------

    def slice_model(self, files: list[str], printer: str = "", process: str = "", filament: str = "",
                    bed_type: str = "", plate: int = 1, arrange: bool = True, orient: bool = False,
                    only_objects: list[str] | None = None, output_name: str = "",
                    vendor: str = DEFAULT_VENDOR) -> dict:
        """Slice into a print file (`<name>.gcode.3mf`) in the shared files folder and verify it.

        Two forms. Models: `files` lists one or more .stl/.obj/.step/.3mf models, and `printer`,
        `process`, `filament` (preset names from list_presets) and `bed_type` are all required;
        `arrange` places the models on the plate and `orient` lets the slicer turn them; all
        models must fit one plate and print with the one filament. Project: `files` is one Bambu
        Studio project (.3mf with plates), sliced with the settings it carries; give `plate` (see
        inspect_model) and optionally `only_objects` (names of the plate's objects to print, the
        rest are skipped); process, filament, bed_type, arrange and orient are refused. A project
        is verified against the settings it carries, so a project that declares a larger bed than
        the real printer's passes; give `printer` (a printer preset name) to hold the result to
        that printer's model, printable area and height instead (it does not change the slice).

        The result holds the file's path and a `verification` summary computed from the G-code
        itself: objects, extrusion bounds against the printable and excluded areas, temperatures,
        printer model, layers, time, filament. A slice that fails verification is an error that
        lists the reasons, and no file is written. The printer plugin's upload_file takes the
        returned `path` and `filename` as they are. The whole call has one time budget, inside the
        gateway's timeout: a slice that would end after it is stopped or not written."""
        deadline = CallDeadline(self._call_seconds)
        if not isinstance(files, list) or not files or len(files) > MAX_MODEL_FILES:
            raise ToolError(f"files must list 1 to {MAX_MODEL_FILES} paths in the shared files folder")
        inputs = [self._input(path) for path in files]
        output = self._guarded(self._files.output_file, output_name or default_output_name(inputs[0]))
        is_project = self._is_project(inputs)
        if is_project and (process or filament or bed_type):
            raise ToolError("a project is sliced with the settings it carries: leave process, filament and "
                            "bed_type empty (to use other presets, slice its models instead)")
        folder_problem = self._files.writable_problem()
        if folder_problem:
            raise ToolError(f"{folder_problem}: {FOLDER_FIX}")
        with self._job(deadline), tempfile.TemporaryDirectory(dir=self._work_root) as work_dir:
            work = Path(work_dir)
            object_count = None
            if is_project:
                job, expected, plate_number = self._project_job(inputs[0], plate, only_objects, work, output.name)
                if printer:
                    self._hold_to_printer(expected, vendor, printer)
            else:
                if only_objects:
                    raise ToolError("only_objects selects objects of a project plate; for models, list only the "
                                    "files to print")
                job, expected = self._models_job(inputs, vendor, printer, process, filament, bed_type,
                                                 arrange, orient, work, output.name)
                plate_number = 1
                # What the slicer itself counts in the inputs: a part it drops while slicing
                # shows up as a difference.
                object_count = sum(len(self._guarded(self._engine.mesh_info, model, work,
                                                     deadline.budget_for(f"measuring {model.name}")))
                                   for model in inputs)
            self._guarded(self._engine.slice, job, deadline.budget_for("slicing"))
            sliced = work / output.name
            summary = self._verify(sliced, plate_number, expected, object_count=object_count)
            if not summary["passed"]:
                raise ToolError("the slice failed verification and no file was written: "
                                + json.dumps({"failures": summary["failures"], "verification": summary}))
            if deadline.remaining() <= 0:
                raise ToolError(f"the slice finished after this call's {deadline.seconds:.0f} second budget, when "
                                "the gateway had stopped waiting for it, so it was not written: try again")
            self._publish(sliced, output)
        return {"path": self._files.relative(output), "filename": output.name, "plate": plate_number,
                "bytes": output.stat().st_size, "sha256": _sha256(output), "verification": summary}

    def _is_project(self, inputs: list[Path]) -> bool:
        if len(inputs) != 1 or not inputs[0].name.lower().endswith(".3mf"):
            return False
        with self._guarded(project.open_archive, inputs[0]) as archive:
            return project.is_project(archive)

    def _models_job(self, inputs: list[Path], vendor: str, printer: str, process: str, filament: str,
                    bed_type: str, arrange: bool, orient: bool, work: Path,
                    output_name: str) -> tuple[SliceJob, gcode.Expectation]:
        if not (printer and process and filament and bed_type):
            raise ToolError("slicing models needs printer, process, filament and bed_type (see list_presets)")
        if bed_type not in gcode.BED_TEMPERATURE_KEYS:
            raise ToolError(f"bed_type must be one of {', '.join(sorted(gcode.BED_TEMPERATURE_KEYS))}")
        full = {kind: self._guarded(self._library.full_preset, kind, vendor, name)
                for kind, name in (("printer", printer), ("process", process), ("filament", filament))}
        for kind in ("process", "filament"):
            if printer not in values(full[kind], "compatible_printers"):
                raise ToolError(f"{kind} preset {full[kind]['name']!r} is not made for printer {printer!r}: "
                                f"list_presets(kind={kind!r}, printer={printer!r}) lists the ones that are")
        paths = {}
        for kind, preset in full.items():
            paths[kind] = work / f"{kind}.json"
            paths[kind].write_text(json.dumps(preset), encoding="utf-8")
        job = SliceJob(inputs=inputs, work_dir=work, output_name=output_name, plate=0,
                       settings_files=[paths["printer"], paths["process"]], filament_files=[paths["filament"]],
                       bed_type=bed_type, arrange=arrange, orient=orient)
        expected = gcode.expectation_from_settings({**full["printer"], **full["filament"], "curr_bed_type": bed_type})
        return job, expected

    def _project_job(self, source: Path, plate: int, only_objects: list[str] | None, work: Path,
                     output_name: str) -> tuple[SliceJob, gcode.Expectation, int]:
        with self._guarded(project.open_archive, source) as archive:
            settings = self._guarded(project.read_settings, archive)
            _, plates = self._guarded(project.read_plates, archive)
        by_number = {entry["plate"]: entry for entry in plates}
        if isinstance(plate, bool) or not isinstance(plate, int) or plate not in by_number:
            raise ToolError(f"plate must be one of the project's plates: {sorted(by_number)}")
        on_plate = by_number[plate]["objects"]
        if not on_plate:
            raise ToolError(f"plate {plate} holds no object")
        wanted = on_plate
        if only_objects:
            names = {entry["name"] for entry in on_plate}
            unknown = sorted(set(only_objects) - names)
            if unknown:
                raise ToolError(f"plate {plate} has no object named {unknown}: it holds {sorted(names)}")
            wanted = [entry for entry in on_plate if entry["name"] in only_objects]
        printed = {entry["identify_id"] for entry in wanted}
        job = SliceJob(inputs=[source], work_dir=work, output_name=output_name, plate=plate,
                       skip_objects=[entry["identify_id"] for entry in on_plate
                                     if entry["identify_id"] not in printed])
        expected = gcode.expectation_from_settings(
            settings, objects={entry["identify_id"]: entry["name"] for entry in wanted})
        return job, expected, plate

    # --- verify -------------------------------------------------------------------------------------

    def verify_sliced_file(self, path: str, plate: int = 0, printer: str = "", vendor: str = DEFAULT_VENDOR) -> dict:
        """Check an existing sliced file (`.gcode.3mf`) in the shared files folder: read its G-code
        and report the same verification summary slice_model returns, with `passed` and the
        reasons when it did not pass. `plate` picks a plate of a file that holds several (0: the
        only one). The checks compare the G-code with the settings stored in the same file; give
        `printer` (a printer preset name) to also require that the file was made for that
        printer's model and printable area. Changes nothing."""
        sliced = self._input(path, (SLICED_SUFFIX,))
        with self._guarded(project.open_archive, sliced) as archive:
            available = project.sliced_plates(archive)
            settings = self._guarded(project.read_settings, archive)
        if not available:
            raise ToolError(f"{path} holds no G-code: it is not a sliced file")
        if plate == 0 and len(available) == 1:
            plate = available[0]
        if isinstance(plate, bool) or plate not in available:
            raise ToolError(f"plate must be one of the sliced plates: {available}")
        expected = gcode.expectation_from_settings(settings)
        if printer:
            self._hold_to_printer(expected, vendor, printer)
        return {"path": self._files.relative(sliced), "plate": plate,
                "verification": self._verify(sliced, plate, expected)}

    def _hold_to_printer(self, expected: gcode.Expectation, vendor: str, printer: str) -> None:
        """Verify against a printer preset's model, printable area and height instead of the
        settings stored in the file."""
        selected = gcode.expectation_from_settings(self._guarded(self._library.full_preset, "printer", vendor, printer))
        expected.printer_model, expected.printable_area = selected.printer_model, selected.printable_area
        expected.printable_height = selected.printable_height

    def _verify(self, sliced: Path, plate: int, expected: gcode.Expectation,
                object_count: int | None = None) -> dict:
        """Read one plate's G-code back out of a sliced file and verify it. The objects to look
        for are the ones the file itself says it prints, unless the caller knows them already.
        `object_count` is how many objects the sliced models held: they must all be on this one
        plate."""
        with self._guarded(project.open_archive, sliced) as archive:
            available = project.sliced_plates(archive)
            if plate not in available:
                raise ToolError(f"the slicer wrote no G-code for plate {plate} (it wrote {available})")
            if not expected.objects:
                expected.objects = self._guarded(project.printed_objects, archive, plate)
            # Read while the archive is open: the G-code streams out of it line by line.
            facts = self._guarded(lambda: gcode.read_gcode(project.gcode_lines(archive, plate)))
        summary = gcode.verify(facts, expected)
        if object_count is not None:
            if len(available) > 1:
                summary["failures"].append(f"the models needed {len(available)} plates: they must fit one")
            if len(expected.objects) != object_count:
                summary["failures"].append(f"the models hold {object_count} objects, the sliced plate prints "
                                           f"{len(expected.objects)}")
            summary["passed"] = not summary["failures"]
        return summary

    # --- helpers ------------------------------------------------------------------------------------

    def _input(self, path: str, suffixes: tuple[str, ...] | None = None) -> Path:
        if suffixes is None:
            return self._guarded(self._files.input_file, path)
        return self._guarded(self._files.input_file, path, suffixes)

    def _publish(self, sliced: Path, output: Path) -> Path:
        """Put the verified file in the shared folder under its final name in one step, so the
        printer plugin never sees a half-written file."""
        handle, partial = tempfile.mkstemp(dir=output.parent, prefix=".slicing-", suffix=".part")
        os.close(handle)
        try:
            shutil.copyfile(sliced, partial)
            # The temporary file is private to this user. The agent and the printer plugin read
            # the folder as other users, so the finished file is made readable by all.
            os.chmod(partial, SHARED_FILE_MODE)
            os.replace(partial, output)
        except OSError as error:
            Path(partial).unlink(missing_ok=True)
            raise ToolError(f"the sliced file could not be written to the shared files folder: "
                            f"{error.strerror}") from None
        return output

    @staticmethod
    def _guarded(function, *arguments):
        """Run a step and turn its own refusal into the tool's error."""
        try:
            return function(*arguments)
        except (FileError, PresetError, project.ProjectError, EngineError) as error:
            raise ToolError(str(error)) from None


def _preset_summary(kind: str, name: str, full: dict[str, Any]) -> dict[str, Any]:
    """The few settings that tell presets of a kind apart."""
    keys = {"printer": ("printer_model", "nozzle_diameter", "printable_area", "printable_height", "bed_exclude_area",
                        "default_print_profile", "default_filament_profile"),
            "process": ("layer_height", "sparse_infill_density", "wall_loops", "enable_support"),
            "filament": ("filament_type", "filament_vendor", "nozzle_temperature", "nozzle_temperature_range_low",
                         "nozzle_temperature_range_high", "filament_density")}[kind]
    summary: dict[str, Any] = {"name": name}
    summary.update({key: full[key] for key in keys if key in full})
    summary["extruder_variants"] = values(full, VARIANT_KEYS[kind])
    return summary


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
