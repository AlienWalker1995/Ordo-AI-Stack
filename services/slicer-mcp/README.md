# slicer-mcp

Turns a 3D model into a print file for an agent behind the gateway: it slices `.stl`, `.obj`,
`.step` and `.3mf` models, or one plate of a Bambu Studio project, with Bambu Studio's command
line, and checks every file it produces against the G-code inside it. It is opt-in
(`default: false`): `plugins: auto` never enables it.

It needs no secret, no site key and no network: its container sits on the internal MCP network
like the other MCP servers, with no route to the stack, your LAN or the internet.

## Enable it

List it in `ordo.yaml` and build its image (the build downloads the pinned slicer release, about
280 MB, and the image is about 1.8 GB):

```yaml
plugins: [slicer-mcp]        # plus whatever else you run
```

```sh
ordo render && ordo build && ordo up
```

Then grant the `slicer` server to the keys that should see its tools, like any MCP server
([services/model-gateway/README.md](../model-gateway/README.md)).

The server reads and writes one host folder, `<DATA_PATH>/bambu-printer`, as uid 1000 (the uid the
stack's data folders use). Create it, and on Linux make it writable by that uid:

```sh
mkdir -p "$DATA_PATH/bambu-printer" && sudo chown 1000:1000 "$DATA_PATH/bambu-printer"
```

Until it is writable, `slice_model` refuses before slicing with a message that names the folder
and this fix, and the server logs the same at start. Its `/healthz` answers 503 and names the
problem (`docker exec <container> python3 -c "import urllib.request;
print(urllib.request.urlopen('http://localhost:9000/healthz').read())"`); the container's own
health probe is the default MCP probe, which checks only that the server answers (the stack
gives a plugin no probe of its own).

## Files, and the handoff to the printer plugin

Every path a tool takes is relative to that one folder. A path that leaves it (`..`, an absolute
path, a link that points outside) is refused, and so is a model file larger than 256 MiB.

Three things see the same folder, so a sliced file needs no copy between them:

| Who | Where it sees the folder | Access |
|---|---|---|
| The agent | `/workspace/data/bambu-printer` | read and write: it puts models here |
| `slicer-mcp` | `/files` | read and write: models in, sliced files out |
| `bambu-printer-mcp` | `/files` | read-only: its `upload_file` sends a file from here to the printer |

`slice_model` writes `<name>.gcode.3mf` at the top of the folder and returns its `path` and
`filename`. Those are what the printer plugin's `upload_file(filename, path)` takes, and the name
always satisfies that plugin's file-name rule. The printer plugin is separate and optional: without
it, collect the file from the folder.

## Tools

| Tool | What it does | Writes |
|---|---|---|
| `inspect_model` | Describes a model or project: mesh dimensions as the slicer measures them and, for a project, its objects, plates, sliced plates and a summary of its settings | nothing |
| `list_presets` | Lists the slicer's printer, process or filament presets, optionally only those made for one printer | nothing |
| `slice_model` | Slices models (with a printer, process and filament preset and a bed type; optional arrange and orient) or one plate of a project (optionally only some of its objects) and verifies the result | one `.gcode.3mf` |
| `verify_sliced_file` | Runs the same verification on an existing sliced file, optionally against a printer preset | nothing |

One slice runs at a time. A whole call, waiting for another slice included, gets 14 minutes
(`SLICER_CALL_SECONDS`, 840), inside the gateway's 15 minute timeout for the call; each run of
the slicer gets what is left of that, and at most 10 minutes (`SLICER_TIMEOUT_SECONDS`). A call
that cannot start in time, or a slice that ends after the deadline, is an error and writes no
file. All models of one call must fit one plate and print with one filament.

A project is verified against the settings it carries. A project that declares a larger bed than
the real printer's passes that check; give `slice_model` a `printer` preset to hold the result to
that printer's model, printable area and height instead (it does not change the slice).

### Verification

A slicer run can exit successfully and still produce a file that is wrong for the printer.
`slice_model` therefore reads the G-code it just produced and returns a `verification` summary
computed from it, not from the request:

- the objects it prints, against the objects that were asked for;
- the bounds of everything it extrudes during the print (the printer's own start and end
  sequences are left out), against the printer's printable area and its excluded areas, move by
  move and along arcs;
- the nozzle and bed temperatures in force when printing starts, against the filament preset and
  the chosen bed type;
- every nozzle temperature commanded during the print, against the filament's
  `nozzle_temperature_range_high` (the printer's own start sequence is left out: a P1S's heats
  the nozzle above a PLA's maximum to clean it);
- the height of the print (the slicer's `max_z_height` and the highest extruding move), against
  the printer's `printable_height`;
- the printer model, layer count, height, estimated time, filament length and weight.

`passed` is false, with the reasons, when anything disagrees: extrusion outside the printable area
or inside an excluded area, a print taller than the printer, a file made for another printable
area or printer model, a missing object, a wrong start temperature, a nozzle temperature above the
filament's maximum, a filament weight of zero, no layers. A limit the settings do not state (no
`printable_height`, no `nozzle_temperature_range_high`) is a failure too, since it cannot be
checked. **A slice that fails
verification is returned as an error and no file is written.** `verify_sliced_file` reports the
same summary for a file that already exists, and does not raise on a failing one.

Verification reads G-code; it does not simulate a print. It does not check supports, adhesion,
collisions between the tool head and tall parts, or whether the settings suit the material.

## The slicer: Bambu Studio, pinned

The image holds the unmodified Linux release of
[Bambu Studio](https://github.com/bambulab/BambuStudio) `v02.09.02.65`, downloaded from its GitHub
release at build time and checked against a pinned SHA-256 before it is unpacked
([Dockerfile](Dockerfile)). Bambu Studio is licensed AGPL-3.0; its source is at that repository
under the same tag. Nothing of it is stored in this repository, and this server only runs its
command line.

Why Bambu Studio and not OrcaSlicer: both publish checksummed Linux releases, slice without a
display and carry the same licence. Bambu Studio is the vendor's own slicer for the printers the
printer plugin drives (P1 and A1 series), so its presets and start sequences for them are the
reference, and its command line is the one the vendor maintains.

It runs with no display server. The command line then cannot draw plate thumbnails, so a sliced
file carries none (a printer's screen shows no preview picture for it).

### Presets are resolved before the slicer sees them

The release ships each preset as a small file that names a parent (`inherits`) and sometimes
templates (`include`), and holds only what it changes. The command line does not follow either
reference. Given a shipped preset it slices anyway, with built-in defaults for everything the file
does not state: a 200 x 200 mm printable area, no start sequence, a filament density of zero, the
wrong bed temperature. The run exits successfully.

So the server builds the full preset itself (`slicer_mcp/presets.py`) and hands the slicer that:
the parent's settings first (recursively), then each include, then the preset's own keys. A value
replaces the inherited one whole, including the arrays that hold one entry per extruder variant,
and `nil` entries are kept as written (they mean "use the printer's value"). `slice_model` also
refuses a process or filament preset that is not made for the chosen printer
(`compatible_printers`), which the command line accepts without complaint.

That resolution is checked against the pinned release every time the image is built
(`slicer_mcp/selfcheck.py`, run by the Dockerfile as the run-time user): every selectable preset of
every vendor resolves; reference presets have the known printable area, excluded area, start
sequence, density and temperatures; a cube slices and verifies; and the same cube sliced with the
shipped, unresolved presets fails verification. A release whose presets no longer resolve this
way fails the build.

Presets for 12 vendors ship in the release (`list_presets` takes `vendor`). Only Bambu Lab (`BBL`)
presets have been sliced and verified.

## Containment

- **No egress.** The container is on the internal MCP network (`network: internal`, like the other
  MCP servers): no route to the stack, the LAN or the internet. The other MCP servers share that
  network, so code running in this container could reach them directly, without the gateway's
  key. No tool takes a host or a URL.
- **What every MCP server gets:** `no-new-privileges`, 1 CPU, 2 GB of memory. It runs as uid 1000,
  and that user cannot write to the server's code or the slicer.
- **Writable paths:** the shared files folder, and `/tmp` (one slice's scratch files).
- **The slicer is a child process** with a fresh environment (nothing of the server's), stopped
  with its whole process group at the time limit.
- **Model files are untrusted input** to a large C++ program. A file that exploits the slicer runs
  code in this container as uid 1000: it can read and change the shared files folder and call the
  other MCP servers on the internal network. What the tools return about a file (object names,
  settings) is untrusted input to the agent.
- **G-code is read line by line** from a sliced file, so a G-code part that unpacks far larger than
  the container's memory cannot exhaust it; a line longer than 1 MiB is refused.

A model that needs more than 2 GB, or more time than the call's budget leaves, fails with an error. Both ceilings are
deliberate; raising the memory one means changing the render's MCP limit for every server.

## What was checked, and what was not

Checked against the real slicer, in the image, with no network: listing presets, inspecting, slicing STL cubes on P1S and A1 mini
presets, slicing a project plate with and without `only_objects`, refusing an oversized model, and
the verification of each result. The image build and `tests/test_slicer_mcp_image.py` repeat the
core of that.

Not checked:

- **A printer accepting and printing a sliced file.** No file from this server has been sent to a
  printer. Besides the missing thumbnails, the file's `printer_model_id` field is empty, because
  the command line fills it from data the release does not ship.
- Printers with more than one nozzle or extruder, and prints with more than one filament.
- Presets of vendors other than Bambu Lab, beyond resolving without error.
- `.step` and `.obj` input (the slicer reads them; only `.stl` and `.3mf` were exercised).
- A Linux host's folder permissions (the commands above follow from the uid; they were not run).
