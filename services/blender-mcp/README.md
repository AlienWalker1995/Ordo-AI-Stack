# blender-mcp

Headless Blender for an agent behind the gateway: it runs a Python script in Blender, measures a
3D model, converts a model to STL or 3MF, and renders a preview picture. It is opt-in
(`default: false`): `plugins: auto` never enables it.

It needs no secret, no site key and no network: its container sits on the internal MCP network
like the other MCP servers, with no route to the stack, your LAN or the internet.

**Its `run_script` tool is arbitrary code execution.** The script is Python an agent wrote, and
Blender's Python can do anything a program can do in the container. What keeps that small is the
container, described under [Containment](#containment). Read it before enabling the plugin.

## Enable it

List it in `ordo.yaml` and build its image (the build downloads the pinned Blender release, about
385 MB, and the image is about 2.4 GB):

```yaml
plugins: [blender-mcp]        # plus whatever else you run
```

```sh
ordo render && ordo build && ordo up
```

Then grant the `blender` server to the keys that should see its tools, like any MCP server
([services/model-gateway/README.md](../model-gateway/README.md)). Grant it only to keys you would
let run code in that container.

The server reads and writes one host folder, `<DATA_PATH>/bambu-printer`, as uid 1000 (the uid the
stack's data folders use). **Nothing in the stack creates it**: Docker creates a missing bind
folder owned by root, which uid 1000 cannot write. Create it before the first `ordo up`, and on
Linux make it writable by that uid (the slicer and printer plugins use the same folder, so once is
enough):

```sh
mkdir -p "$DATA_PATH/bambu-printer" && sudo chown 1000:1000 "$DATA_PATH/bambu-printer"
```

Until it is writable, `run_script` and `export_model` refuse before starting Blender with a
message that names the folder and this fix, and the server logs the same at start. Its `/healthz`
answers 503 and names the problem
(`docker exec <container> python3 -c "import urllib.request;
print(urllib.request.urlopen('http://localhost:9000/healthz').read())"`); the container's own
health probe is the default MCP probe, which checks only that the server answers (the stack
gives a plugin no probe of its own).

## Tools

| Tool | What it does | Writes |
|---|---|---|
| `run_script` | Runs a Python script in a fresh headless Blender, with a time limit (default 120 seconds, at most 600). Returns what it printed and the files it created or changed | whatever the script writes |
| `inspect_model` | Imports a model and reports, per object and in millimetres: bounding box, size, vertex, edge, face and triangle counts, surface area, whether the mesh is watertight and, if so, its volume | nothing |
| `export_model` | Imports a model and writes it as `stl` or `3mf`, with placement and modifiers applied; returns the file's path, size, SHA-256 and measurements | one model file |
| `render_preview` | Imports a model and returns a PNG picture of it (64 to 1024 pixels a side), as an image | nothing |

The model tools read `.stl`, `.obj`, `.ply`, `.3mf`, `.glb` and `.gltf`.

Every call starts its own Blender on factory settings, and that Blender ends with the call. No
scene, setting or variable carries over; only files do. One Blender runs at a time. A whole call,
waiting for another one included, gets 14 minutes (`BLENDER_CALL_SECONDS`, 840), inside the
gateway's 15 minute timeout for the call: a run gets what it asked for or what is left of that,
whichever is less, and an export that ends after the deadline is not written.

### Units

One Blender unit is one millimetre in every session the server starts.

- STL, OBJ and PLY carry no unit: their numbers are read and written as millimetres, the way a
  slicer reads them. An OBJ is read as written, Z up.
- 3MF carries its unit; the add-on converts it.
- glTF is in metres by its specification. Blender's importer converts it, so a 0.02 unit glTF cube
  is a 20 mm cube. Blender's glTF *exporter* does not convert: a script that exports glTF writes
  scene units as metres.

### What a script gets

- An empty scene (no cube, camera or light), in millimetres, with the 3MF add-on enabled
  (`bpy.ops.export_mesh.threemf`, `bpy.ops.import_mesh.threemf`).
- The shared files folder as its working directory, so `filepath="part.stl"` lands there.
- No display and no GPU. Render with Cycles on the CPU (`scene.render.engine = "CYCLES"`); the
  other engines need a display.
- One CPU, 2 GB of memory and the time limit. At the
  limit Blender is stopped with everything it started.

A script that raises, exits with an error or is stopped is returned as an error that carries its
output. Files it wrote before that stay in the folder.

## Files, and the handoff to the slicer plugin

Every path a model tool takes is relative to the one shared folder. A path that leaves it (`..`,
an absolute path, a link that points outside) is refused, and so is a model file larger than
256 MiB. These checks bind the three model tools. They do not bind a script: a script can open any
path the container lets it.

The folder is the one the other printing plugins use, so a model needs no copy between them:

| Who | Where it sees the folder | Access |
|---|---|---|
| The agent | `/workspace/data/bambu-printer` | read and write |
| `blender-mcp` | `/files` | read and write: models in, models and script output out |
| `slicer-mcp` | `/files` | read and write: models in, sliced files out |
| `bambu-printer-mcp` | `/files` | read-only: sends a sliced file to the printer |

`export_model` writes at the top of the folder under a plain file name and returns its `path`,
which the slicer plugin's `inspect_model` and `slice_model` take as it is. Those plugins are
separate and optional.

## Blender, pinned

The image holds the unmodified Linux release of [Blender](https://www.blender.org) `5.2.5` (the
5.2 LTS series), downloaded from `download.blender.org` at build time and checked against a pinned
SHA-256 before it is unpacked ([Dockerfile](Dockerfile)). Blender is licensed GPL-3.0-or-later.

Blender reads and writes no 3MF on its own. The image adds the
[3MF Import/Export](https://extensions.blender.org/add-ons/threemf-io/) add-on `2.7.8`
(GPL-3.0-or-later) from Blender's extensions platform, pinned by the SHA-256 the platform serves
it under. Neither is stored in this repository.

Every image build runs `blender_mcp/selfcheck.py` against that Blender, as the run-time user: a
script writes models, they are measured, converted STL to 3MF and back, a glTF and an OBJ are read
with the expected size, a preview is rendered, and a script is stopped at its time limit. A
release that breaks a tool fails the build.

### Why a first-party server

Blender's own MCP project ([lab/blender_mcp](https://projects.blender.org/lab/blender_mcp)) is an
add-on inside a running Blender plus a server that talks to an MCP client over stdio. Most of its
tools drive a live session and its window (screenshots, viewport navigation); the ones that work
without a window run code or summarise a `.blend` file. It has no import-and-measure, export or
preview tool for model files, and it would need a stdio bridge and a long-lived Blender whose state
carries from one call to the next. The widely used community servers drive a live Blender window
the same way.

What this stack needs is narrower: a fresh, time-limited, headless Blender per call, files in one
folder, and no session state to leak between agents. That is a small server around
`blender --background`, which is what this is.

## Containment

`run_script` is arbitrary code execution inside the `mcp-blender` container, by design. A script
can read every file in the image, read, change and delete everything in the shared files folder,
and use the container's CPU, memory and time. Assume any agent with this tool, and anything that
can steer that agent (a web page, a file, a chat message), can do all of that.

What bounds it:

- **No egress.** The container is on the internal MCP network (`network: internal`, like the
  other MCP servers): no route to the stack's services, the LAN or the internet.
- **No secret.** Nothing is mounted or passed in but the shared folder. Blender is started with a
  fresh environment.
- **What every MCP server gets:** `no-new-privileges`, 1 CPU, 2 GB of memory. It runs as uid 1000,
  which cannot write to the server's code or to Blender. No GPU and no device.
- **A time limit** on every Blender run, enforced by the server on Blender's whole process group.
  Blender runs with `--offline-mode` and `--disable-autoexec` (a file's embedded scripts are not
  run when it is loaded).

What remains:

- **The other MCP servers.** They share the internal MCP network, and each answers there without
  the gateway's key. A script can call their tools directly (a web fetch tool, the notes vault,
  whatever else is enabled). Enable this plugin only in a stack whose other MCP servers you would
  let an agent's script use.
- **The shared folder.** A script can replace a model another plugin later slices, or a sliced
  file another plugin later sends to a printer, and it can fill the disk the folder is on. Keep
  nothing in that folder you are not prepared to lose.
- **No lockdown beyond the defaults.** The root filesystem is writable where uid 1000 may write
  (`/tmp` among them), Docker's default capability set is not dropped (a non-root process under
  `no-new-privileges` holds none of them in effect), and there is no process ceiling: a script can
  start processes until memory runs out.
- **A process that outlives its call.** The time limit stops Blender's process group. A script
  that moves a process out of that group can keep it running in the container until the container
  restarts. The server stops waiting for such a process's output a few seconds after the limit, so
  it does not hold up the next call, and `/healthz` reports a job that holds the server long past
  its limit.
- **The server in the same container.** A script runs as the same user as the MCP server and can
  interfere with it (signal it, answer in its place after a restart). Treat every answer of this
  server as untrusted input to the agent, like the content of any file an agent reads.
- **Container escape.** The usual residual risk of running untrusted code in a container: a kernel
  or runtime flaw.

Model files are untrusted input too: `inspect_model`, `export_model` and `render_preview` parse
them with Blender's importers and the 3MF add-on. A file that exploits one runs code with the same
reach as a script.

## What was checked, and what was not

Checked against the real Blender, in the image, with the render's limits and no network: each tool over MCP; a script's files reported; STL, 3MF, OBJ and glTF
read with the expected size; STL and 3MF written and read back; a preview returned as an image and
looked at; a script stopped at its limit; a script refused the network and a write to the
server's code or to Blender. A model exported here as STL and as 3MF was sliced and verified by the slicer
plugin's image.

Not checked:

- The server behind the real gateway (it was driven by the MCP SDK's client, not through LiteLLM),
  including how an image result reaches an agent through it.
- The three plugins running together in one stack.
- Large or complex models: time and memory at 1 CPU and 2 GB were measured on small parts only.
- `.ply` input, and 3MF files with several objects, components or materials.
- A Linux host's folder permissions (the commands above follow from the uid; they were not run).
