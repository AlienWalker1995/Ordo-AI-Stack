"""What a sliced G-code file will make the printer do, and whether that is safe to send.

`read_gcode` walks the file once and records facts: where it extrudes, which temperatures are in
force when the print starts, which objects it prints, and what the slicer wrote in its header and
settings block. `verify` turns those facts into a pass or a fail with reasons. Nothing here reads
the request that produced the file: a wrong result (a bed of the wrong size, a part left out, a
filament without density) has to be caught from the output itself.

The format is the slicer's (Bambu Studio): a header block, a settings block of `; key = value`
lines, then the commands, with `; MACHINE_START_GCODE_END` and `; MACHINE_END_GCODE_START` around
the print itself. The printer's start and end sequences purge and wipe outside the printable
area on purpose, so only extrusion between those two markers is measured.
"""
from __future__ import annotations

import dataclasses
import math
import re
from collections.abc import Iterable
from typing import Any

from .presets import values

START_SEQUENCE_END = "; MACHINE_START_GCODE_END"
END_SEQUENCE_START = "; MACHINE_END_GCODE_START"

# Bed type (the slicer's `curr_bed_type`) -> the filament setting holding that plate's temperature
# (PrintConfig.hpp, get_bed_temp_1st_layer_key).
BED_TEMPERATURE_KEYS = {
    "Cool Plate": "cool_plate_temp_initial_layer",
    "Engineering Plate": "eng_plate_temp_initial_layer",
    "High Temp Plate": "hot_plate_temp_initial_layer",
    "Textured PEI Plate": "textured_plate_temp_initial_layer",
    "Supertack Plate": "supertack_plate_temp_initial_layer",
    "3D Effect Plate": "effect_plate_temp_initial_layer",
}

# How far outside the printable area an extrusion may be before it counts, in millimetres.
POSITION_TOLERANCE_MM = 0.01
# An arc is measured as straight pieces of at most this many degrees.
ARC_STEP_DEGREES = 5.0

_WORD = re.compile(r"([A-Za-z])([-+]?(?:\d+\.?\d*|\.\d+))")
_OBJECT_ID = re.compile(r"; (?:OBJECT_ID|start printing object, unique label id): (\d+)")
_SETTING = re.compile(r"; ([A-Za-z0-9_]+) = (.*)")
_DURATION_PART = re.compile(r"(\d+)([dhms])")
_SECONDS_PER_UNIT = {"d": 86400, "h": 3600, "m": 60, "s": 1}


@dataclasses.dataclass
class Rectangle:
    min_x: float
    min_y: float
    max_x: float
    max_y: float

    def as_dict(self) -> dict[str, float]:
        return {key: round(value, 3) for key, value in dataclasses.asdict(self).items()}

    def contains(self, other: Rectangle, tolerance: float) -> bool:
        return (other.min_x >= self.min_x - tolerance and other.min_y >= self.min_y - tolerance
                and other.max_x <= self.max_x + tolerance and other.max_y <= self.max_y + tolerance)

    def crossed_by(self, x1: float, y1: float, x2: float, y2: float) -> bool:
        """True when the straight move from (x1, y1) to (x2, y2) passes through the inside of this
        rectangle (touching its edge does not count). Liang-Barsky clipping."""
        entered, left = 0.0, 1.0
        for delta, low, high in ((x2 - x1, self.min_x - x1, self.max_x - x1),
                                 (y2 - y1, self.min_y - y1, self.max_y - y1)):
            if delta == 0:
                if not low < 0 < high:
                    return False
                continue
            near, far = sorted((low / delta, high / delta))
            entered, left = max(entered, near), min(left, far)
        return entered < left


@dataclasses.dataclass
class GcodeFacts:
    """Everything `read_gcode` learned from one file."""
    settings: dict[str, str]
    has_print_markers: bool = False
    extrusion_box: Rectangle | None = None
    extrusion_in_excluded_area: bool = False
    object_ids: set[int] = dataclasses.field(default_factory=set)
    layer_changes: int = 0
    header_layers: int | None = None
    print_seconds: int | None = None
    filament_mm: float | None = None
    filament_g: float | None = None
    max_z_mm: float | None = None
    # The highest Z of any extrusion between the start and end sequences, from the moves themselves.
    extrusion_max_z_mm: float | None = None
    nozzle_at_first_extrusion: int | None = None
    bed_at_first_extrusion: int | None = None
    nozzle_commanded: list[int] = dataclasses.field(default_factory=list)
    # The nozzle temperatures commanded between the start and end sequences: the print itself.
    nozzle_commanded_in_print: list[int] = dataclasses.field(default_factory=list)
    bed_commanded: list[int] = dataclasses.field(default_factory=list)

    @property
    def printer_model(self) -> str:
        return self.settings.get("printer_model", "")

    @property
    def bed_type(self) -> str:
        return self.settings.get("curr_bed_type", "")

    @property
    def printable_area(self) -> Rectangle | None:
        return bounding_rectangle(parse_points(self.settings.get("printable_area", "")))

    @property
    def excluded_areas(self) -> list[Rectangle]:
        return excluded_rectangles(parse_points(self.settings.get("bed_exclude_area", "")))


@dataclasses.dataclass
class Expectation:
    """What the output must show, taken from the presets or the project that were sliced."""
    printer_model: str = ""
    printable_area: Rectangle | None = None
    printable_height: float | None = None
    nozzle_temperatures: set[int] = dataclasses.field(default_factory=set)
    # The filament's nozzle_temperature_range_high: no nozzle command of the print may exceed it. The
    # printer's own start sequence may (a P1S cleans its nozzle at 250 °C whatever the filament).
    max_nozzle_temperature: int | None = None
    bed_temperatures: set[int] = dataclasses.field(default_factory=set)
    # identify id -> object name, for every object that must be printed.
    objects: dict[int, str] = dataclasses.field(default_factory=dict)


def parse_points(text: str | Iterable[str]) -> list[tuple[float, float]]:
    """`0x0,256x0,256x256,0x256` (or the same as a list) -> [(0, 0), (256, 0), ...]."""
    parts = text.split(",") if isinstance(text, str) else list(text)
    points = []
    for part in parts:
        x, separator, y = part.strip().partition("x")
        if not separator:
            continue
        try:
            points.append((float(x), float(y)))
        except ValueError:
            continue
    return points


def bounding_rectangle(points: list[tuple[float, float]]) -> Rectangle | None:
    if not points:
        return None
    return Rectangle(min(x for x, _ in points), min(y for _, y in points),
                     max(x for x, _ in points), max(y for _, y in points))


def excluded_rectangles(points: list[tuple[float, float]]) -> list[Rectangle]:
    """The slicer writes excluded areas as groups of four corner points, one rectangle per group."""
    rectangles = (bounding_rectangle(points[start:start + 4]) for start in range(0, len(points), 4))
    return [r for r in rectangles if r is not None and r.max_x > r.min_x and r.max_y > r.min_y]


def expectation_from_settings(settings: dict[str, Any], objects: dict[int, str] | None = None) -> Expectation:
    """The expectation a set of slicer settings implies: full presets merged into one mapping, a
    project's embedded settings, or the settings block of the G-code itself."""
    bed_key = BED_TEMPERATURE_KEYS.get(str(settings.get("curr_bed_type", "")), "")
    return Expectation(
        printer_model=str(settings.get("printer_model", "")),
        printable_area=bounding_rectangle(parse_points(",".join(values(settings, "printable_area")))),
        printable_height=_lowest_number(settings, "printable_height"),
        nozzle_temperatures=_temperatures(settings, "nozzle_temperature_initial_layer"),
        max_nozzle_temperature=min(_temperatures(settings, "nozzle_temperature_range_high"), default=None),
        bed_temperatures=_temperatures(settings, bed_key) if bed_key else set(),
        objects=dict(objects or {}),
    )


def _temperatures(settings: dict[str, Any], key: str) -> set[int]:
    """A temperature setting's distinct values. The G-code settings block joins a list with commas."""
    numbers = set()
    for entry in values(settings, key):
        for part in entry.split(","):
            try:
                numbers.add(int(float(part)))
            except ValueError:
                continue
    return numbers


def _lowest_number(settings: dict[str, Any], key: str) -> float | None:
    """The lowest number a setting holds (the strictest, when it has one entry per variant), or
    None when it holds none."""
    numbers = []
    for entry in values(settings, key):
        for part in entry.split(","):
            try:
                numbers.append(float(part))
            except ValueError:
                continue
    return min(numbers, default=None)


def read_gcode(lines: Iterable[str]) -> GcodeFacts:
    return _Reader().read(lines)


class _Reader:
    """The state of one pass over a G-code file."""

    def __init__(self) -> None:
        self.facts = GcodeFacts(settings={})
        self.x = self.y = self.z = 0.0
        self.e = 0.0
        self.absolute_moves = True
        self.absolute_extrusion = True
        self.in_print = False
        self.tool = 0
        self.nozzle_by_tool: dict[int, int] = {}
        self.bed: int | None = None
        self.excluded: list[Rectangle] = []

    def read(self, lines: Iterable[str]) -> GcodeFacts:
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(";"):
                self._comment(line)
            else:
                self._command(line.split(";", 1)[0].strip())
        return self.facts

    def _comment(self, line: str) -> None:
        facts = self.facts
        if line == START_SEQUENCE_END:
            self.in_print = True
            facts.has_print_markers = True
            self.excluded = facts.excluded_areas
        elif line == END_SEQUENCE_START:
            self.in_print = False
        elif line == "; CHANGE_LAYER":
            facts.layer_changes += 1
        elif (object_id := _OBJECT_ID.fullmatch(line)) and self.in_print:
            facts.object_ids.add(int(object_id.group(1)))
        elif line.startswith("; total layer number:"):
            facts.header_layers = _number(line, int)
        elif line.startswith("; total filament length [mm]"):
            facts.filament_mm = _number(line, float)
        elif line.startswith("; total filament weight [g]"):
            facts.filament_g = _number(line, float)
        elif line.startswith("; max_z_height:"):
            facts.max_z_mm = _number(line, float)
        elif line.startswith("; model printing time:"):
            facts.print_seconds = _seconds(line.rsplit("total estimated time:", 1)[-1])
        elif setting := _SETTING.fullmatch(line):
            # The settings block comes before the commands; a later comment of the same shape
            # (inside custom G-code) must not replace it.
            facts.settings.setdefault(setting.group(1), setting.group(2))

    def _command(self, command: str) -> None:
        if not command:
            return
        name, _, rest = command.partition(" ")
        name = name.upper()
        words = {letter.upper(): float(number) for letter, number in _WORD.findall(rest)}
        if name in ("G0", "G1", "G2", "G3"):
            self._move(name, words)
        elif name == "G90":
            self.absolute_moves = True
        elif name == "G91":
            self.absolute_moves = False
        elif name == "M82":
            self.absolute_extrusion = True
        elif name == "M83":
            self.absolute_extrusion = False
        elif name == "G92":
            self.x, self.y, self.e = words.get("X", self.x), words.get("Y", self.y), words.get("E", self.e)
            self.z = words.get("Z", self.z)
        elif name in ("M104", "M109") and "S" in words:
            temperature = int(words["S"])
            self.nozzle_by_tool[int(words.get("T", self.tool))] = temperature
            self.facts.nozzle_commanded.append(temperature)
            if self.in_print:
                self.facts.nozzle_commanded_in_print.append(temperature)
        elif name in ("M140", "M190") and "S" in words:
            self.bed = int(words["S"])
            self.facts.bed_commanded.append(self.bed)
        elif re.fullmatch(r"T\d{1,2}", name):
            self.tool = int(name[1:])

    def _move(self, name: str, words: dict[str, float]) -> None:
        start_x, start_y = self.x, self.y
        if self.absolute_moves:
            end_x, end_y = words.get("X", start_x), words.get("Y", start_y)
            self.z = words.get("Z", self.z)
        else:
            end_x, end_y = start_x + words.get("X", 0.0), start_y + words.get("Y", 0.0)
            self.z += words.get("Z", 0.0)
        extruded = 0.0
        if "E" in words:
            extruded = words["E"] - self.e if self.absolute_extrusion else words["E"]
            if self.absolute_extrusion:
                self.e = words["E"]
        self.x, self.y = end_x, end_y
        if not self.in_print or extruded <= 0:
            return
        is_arc = name in ("G2", "G3")
        # A straight move that ends where it starts extrudes in place. An arc that does is a full
        # circle, and is measured like any other arc.
        if not is_arc and (end_x, end_y) == (start_x, start_y):
            return
        if is_arc:
            path = _arc_points(start_x, start_y, end_x, end_y, words.get("I", 0.0), words.get("J", 0.0),
                               clockwise=name == "G2")
        else:
            path = [(start_x, start_y), (end_x, end_y)]
        self._record_extrusion(path)

    def _record_extrusion(self, path: list[tuple[float, float]]) -> None:
        facts = self.facts
        if facts.nozzle_at_first_extrusion is None:
            facts.nozzle_at_first_extrusion = self.nozzle_by_tool.get(self.tool, self.nozzle_by_tool.get(0))
            facts.bed_at_first_extrusion = self.bed
        if facts.extrusion_max_z_mm is None or self.z > facts.extrusion_max_z_mm:
            facts.extrusion_max_z_mm = self.z
        box = facts.extrusion_box or Rectangle(path[0][0], path[0][1], path[0][0], path[0][1])
        for x, y in path:
            box.min_x, box.max_x = min(box.min_x, x), max(box.max_x, x)
            box.min_y, box.max_y = min(box.min_y, y), max(box.max_y, y)
        facts.extrusion_box = box
        if not facts.extrusion_in_excluded_area:
            facts.extrusion_in_excluded_area = any(
                area.crossed_by(x1, y1, x2, y2)
                for area in self.excluded for (x1, y1), (x2, y2) in zip(path, path[1:], strict=False))


def _arc_points(start_x: float, start_y: float, end_x: float, end_y: float, offset_i: float, offset_j: float,
                *, clockwise: bool) -> list[tuple[float, float]]:
    """An arc move as straight pieces: the centre is the start plus (I, J)."""
    centre_x, centre_y = start_x + offset_i, start_y + offset_j
    radius = math.hypot(offset_i, offset_j)
    start_angle = math.atan2(start_y - centre_y, start_x - centre_x)
    sweep = math.atan2(end_y - centre_y, end_x - centre_x) - start_angle
    if clockwise and sweep >= 0:
        sweep -= 2 * math.pi
    elif not clockwise and sweep <= 0:
        sweep += 2 * math.pi
    steps = max(1, math.ceil(abs(math.degrees(sweep)) / ARC_STEP_DEGREES))
    points = [(centre_x + radius * math.cos(start_angle + sweep * step / steps),
               centre_y + radius * math.sin(start_angle + sweep * step / steps)) for step in range(steps)]
    return [*points, (end_x, end_y)]


def _number(line: str, convert: type) -> Any:
    try:
        return convert(line.rsplit(":", 1)[-1].strip())
    except ValueError:
        return None


def _seconds(text: str) -> int | None:
    """`1h 14m 54s` -> 4494."""
    parts = _DURATION_PART.findall(text)
    return sum(int(amount) * _SECONDS_PER_UNIT[unit] for amount, unit in parts) if parts else None


def verify(facts: GcodeFacts, expected: Expectation) -> dict[str, Any]:
    """The verification summary of a sliced file: what the G-code does, `passed`, and every reason
    it did not pass."""
    failures: list[str] = []
    area = facts.printable_area
    box = facts.extrusion_box

    if not facts.has_print_markers:
        failures.append(f"the G-code has no `{START_SEQUENCE_END}` marker, so the print cannot be told apart from "
                        "the printer's start sequence")
    if box is None:
        failures.append("the G-code extrudes nothing between the start and end sequences")
    if area is None:
        failures.append("the G-code's settings block has no printable_area")
    if box is not None and area is not None and not area.contains(box, POSITION_TOLERANCE_MM):
        failures.append(f"extrusion reaches outside the printable area: {box.as_dict()} is not inside {area.as_dict()}")
    if facts.extrusion_in_excluded_area:
        failures.append(f"extrusion crosses an excluded area of the bed: {[r.as_dict() for r in facts.excluded_areas]}")

    if expected.printable_area is not None and area is not None and expected.printable_area != area:
        failures.append(f"the G-code was made for a printable area of {area.as_dict()}, "
                        f"the selected printer has {expected.printable_area.as_dict()}")
    heights = [height for height in (facts.max_z_mm, facts.extrusion_max_z_mm) if height is not None]
    if expected.printable_height is None:
        failures.append("the printer's printable_height is unknown, so the height of the print cannot be checked")
    elif heights and max(heights) > expected.printable_height + POSITION_TOLERANCE_MM:
        failures.append(f"the print is taller than the printer: it reaches Z {max(heights)} mm, "
                        f"the printable_height is {expected.printable_height} mm")
    if expected.printer_model and facts.printer_model != expected.printer_model:
        failures.append(f"the G-code is for printer model {facts.printer_model!r}, "
                        f"the selected printer is {expected.printer_model!r}")

    for what, commanded, wanted in (
            ("nozzle", facts.nozzle_at_first_extrusion, expected.nozzle_temperatures),
            ("bed", facts.bed_at_first_extrusion, expected.bed_temperatures)):
        if commanded is None:
            failures.append(f"no {what} temperature is set before the first extrusion")
        elif not wanted:
            failures.append(f"the expected {what} temperature is unknown, so {commanded} °C cannot be checked")
        elif commanded not in wanted:
            failures.append(f"the {what} is at {commanded} °C when the print starts, "
                            f"the filament's first-layer setting is {sorted(wanted)} °C")

    if expected.max_nozzle_temperature is None:
        failures.append("the filament's nozzle_temperature_range_high is unknown, so the nozzle temperatures "
                        "commanded cannot be checked")
    else:
        too_hot = sorted({t for t in facts.nozzle_commanded_in_print if t > expected.max_nozzle_temperature})
        if too_hot:
            failures.append(f"the print heats the nozzle to {too_hot} °C, above the filament's "
                            f"nozzle_temperature_range_high of {expected.max_nozzle_temperature} °C")

    missing = {identify_id: name for identify_id, name in expected.objects.items()
               if identify_id not in facts.object_ids}
    if len(expected.objects) == 1 and not facts.object_ids and box is not None:
        # The slicer writes no object marker for a plate that holds a single object: the
        # extrusion itself is the evidence for that one object.
        missing = {}
    if missing:
        failures.append(f"objects missing from the G-code: {sorted(missing.values())}")

    if not facts.layer_changes:
        failures.append("the G-code has no layer")
    elif facts.header_layers is not None and facts.header_layers != facts.layer_changes:
        failures.append(f"the header announces {facts.header_layers} layers, the G-code has {facts.layer_changes}")
    if not facts.filament_mm:
        failures.append("the slicer reports no filament length")
    if not facts.filament_g:
        failures.append("the slicer reports a filament weight of zero (a filament preset without density)")
    if not facts.print_seconds:
        failures.append("the slicer reports no print time")

    return {
        "passed": not failures,
        "failures": failures,
        "printer_model": facts.printer_model,
        "bed_type": facts.bed_type,
        "printable_area": area.as_dict() if area else None,
        "excluded_areas": [r.as_dict() for r in facts.excluded_areas],
        "extrusion_bounding_box": box.as_dict() if box else None,
        "objects_expected": sorted(expected.objects.values()),
        "objects_missing": sorted(missing.values()),
        "object_ids_in_gcode": sorted(facts.object_ids),
        "nozzle_temperature_at_start_c": facts.nozzle_at_first_extrusion,
        "bed_temperature_at_start_c": facts.bed_at_first_extrusion,
        "nozzle_temperatures_commanded_c": sorted(set(facts.nozzle_commanded)),
        "nozzle_temperatures_commanded_in_print_c": sorted(set(facts.nozzle_commanded_in_print)),
        "bed_temperatures_commanded_c": sorted(set(facts.bed_commanded)),
        "layers": facts.layer_changes,
        "max_z_mm": facts.max_z_mm,
        "extrusion_max_z_mm": facts.extrusion_max_z_mm,
        "printable_height_mm": expected.printable_height,
        "max_nozzle_temperature_c": expected.max_nozzle_temperature,
        "print_time_seconds": facts.print_seconds,
        "filament_length_mm": facts.filament_mm,
        "filament_weight_g": facts.filament_g,
    }
