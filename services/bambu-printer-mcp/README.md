# bambu-printer-mcp

Lets an agent behind the gateway monitor and control one Bambu Lab 3D printer over the local
network: status, files and print jobs, temperatures, fans, motion, filament and a camera image. No
vendor cloud is involved.

It is opt-in (`default: false`): `plugins: auto` never enables it. **It heats and moves a physical
machine.** Read "Risks" in [SECURITY.md](../../SECURITY.md) before you enable it: by enabling it
you accept them.

## Supported printers

| Model (`BAMBU_MODEL`) | Nozzle maximum | Bed maximum |
|---|---|---|
| `P1P`, `P1S` | 300 °C | 100 °C |
| `A1` | 300 °C | 100 °C |
| `A1MINI` | 300 °C | 80 °C |

These are the two series that share the camera protocol and the SD card path of a print job. The
X1, P2, H2 and later series are not supported: their camera is an RTSP stream and their print
jobs name files differently, and none of that was built or tested here.

## What was verified against a printer, and what was not

The vendor publishes no protocol specification. Observed on a P1S (firmware 01.10.00.00, LAN Only
Mode, Developer Mode on): the MQTT sign-in, the report and request topics, the full status and
version requests, the partial reports that follow, and switching the chamber light with its
acknowledgement and the report that shows the new mode.

Everything else follows community sources and has **not** been run against a printer by this
project: the [OpenBambuAPI](https://github.com/Doridian/OpenBambuAPI) documentation, and the
[ha-bambulab](https://github.com/greghesp/ha-bambulab) and
[bambulabs_api](https://github.com/BambuTools/bambulabs_api) projects. That covers print start,
pause, resume and stop, temperatures, fans, speed, homing and jogging, filament load and unload,
the AMS requests, raw G-code, file listing and upload (FTPS) and the camera frame. Each mutating
tool waits for the printer to confirm, so a request the firmware does not honour fails with a
timeout that names what was awaited, instead of reporting success.

Two points where the sources disagree, so expect to check them first on your printer:

- Temperature targets are sent as `M104` and `M140` (ha-bambulab). bambulabs_api reports that
  newer P1 firmware ignores them. If `set_nozzle_temperature` times out on your firmware, that is
  the cause.
- A plain `.gcode` file is started with the `gcode_file` request and the path `/sdcard/<name>`.
  The `.3mf` path (`project_file`) is the one the sources agree on.

## On the printer, before you enable it

1. **LAN Only Mode: on.** The printer then talks to nothing outside your network.
2. **Developer Mode: on.** Firmware that has Authorization Control (the vendor's 2025 change)
   refuses control requests from third-party software unless Developer Mode is on. It is offered
   once LAN Only Mode is on. Without it, expect the monitoring tools to work and every control
   tool to be refused by the printer (not verified here).
3. **Note the access code** shown in the printer's network settings, and the printer's IP address
   (give it a fixed address in your router). The serial number is on the printer's label and in
   its settings.
4. **Switch automatic firmware updates off.** A firmware update can change the protocol or
   remove Developer Mode. Update deliberately, then check the tools still confirm.

What LAN Only Mode costs you: no vendor cloud, so no vendor phone app, no remote printing through
the cloud and no cloud print history. The vendor's desktop slicer can still reach the printer on
the local network with the access code.

## Enable it

```sh
ordo secrets set BAMBU_ACCESS_CODE --from-stdin
```

In `ordo.yaml`:

```yaml
plugins: [..., bambu-printer-mcp]
site:
  BAMBU_HOST: 192.0.2.10          # the printer's address on your network
  BAMBU_MODEL: P1S                # P1P, P1S, A1 or A1MINI
  BAMBU_SERIAL: 01P00A000000000   # recommended, see "TLS"
```

Then `ordo apply`. Without `BAMBU_HOST` or `BAMBU_MODEL` the render is refused; without the secret
the apply is refused, naming it. Call `get_status` to see whether the printer answered.

| Site key | Required | Meaning |
|---|---|---|
| `BAMBU_HOST` | yes | The printer's IP address or host name |
| `BAMBU_MODEL` | yes | The model, which sets the temperature maximums |
| `BAMBU_SERIAL` | no | The printer's serial number. Unset, it is read from the printer's certificate |
| `BAMBU_CERT_SHA256` | no | The SHA-256 fingerprint of the printer's certificate, to pin it before the first connection |
| `BAMBU_MAX_NOZZLE_TEMP` | no | A lower nozzle maximum, in °C. It cannot raise the model's maximum |
| `BAMBU_MAX_BED_TEMP` | no | A lower bed maximum, in °C. It cannot raise the model's maximum |
| `BAMBU_ALLOWED_TOOLS` | no | The only tools the server offers (comma-separated). Unset, it offers all of them; a value that names no tool stops the server at start |

The access code reaches the `mcp-bambu-printer` container as a read-only file
(`/run/secrets/bambu_access_code`). It is in no rendered file, not in `docker inspect`, never
logged and never part of a tool result.

## Who can use it

Keys with `mcp_servers: all` (Hermes and the edge key) see the server once it is enabled. Tools
reach Hermes as `gateway__bambu_printer-<tool>`.

## Tools

Tools that change nothing:

| Tool | What it returns |
|---|---|
| `get_status` | Whether the printer is reachable (and why not), job state and progress, temperatures, fans, speed level, light, errors (print error and HMS codes), the configured limits |
| `get_full_state` | Everything the printer has reported, under the printer's own field names |
| `get_ams` | AMS units and trays, the external spool, the loaded tray |
| `get_firmware` | Module firmware and hardware versions (asked from the printer), the upgrade state |
| `list_files` | The files in a folder of the SD card |
| `get_camera_frame` | One current camera image (JPEG) |

Tools that change the printer. Each answers with what the printer reported, or fails:

| Tool | What it does | Confirmed by |
|---|---|---|
| `upload_file` | Uploads a `.3mf` or `.gcode` file to the SD card root | The printer's file listing shows the name with the uploaded size |
| `start_print` | Starts a file from the SD card: plate, bed levelling, flow and vibration calibration, timelapse, `use_ams` with `ams_mapping` | The reported job state becomes `PREPARE`, `SLICING` or `RUNNING` |
| `pause_print` | Pauses the running job | The reported job state becomes `PAUSE` |
| `resume_print` | Resumes the paused job | The reported job state becomes `RUNNING` |
| `stop_print` | Cancels the active job | The reported job state becomes `FAILED`, `IDLE` or `FINISH` |
| `set_nozzle_temperature` | Sets the nozzle target, 0 to the maximum | The reported nozzle target equals it |
| `set_bed_temperature` | Sets the bed target, 0 to the maximum | The reported bed target equals it |
| `set_fan_speed` | Sets the part, aux or chamber fan, 0 to 100 percent | The reported fan is at the level the request names, within one step (off for 0) |
| `set_speed_level` | Silent, standard, sport or ludicrous | The reported speed level equals it |
| `set_chamber_light` | Light on or off | The reported light mode equals it |
| `home_axes` | Homes all axes | The printer's acknowledgement of the request |
| `jog_axis` | Moves X, Y or Z by up to 100 mm, relative | The printer's acknowledgement of the request |
| `load_filament` | Loads from an AMS tray or the external spool | The reported target tray becomes that tray |
| `unload_filament` | Unloads the nozzle | The reported target tray becomes 255 (none) |
| `ams_control` | Resume, reset, pause or done | The printer's acknowledgement of the request |
| `set_ams_filament` | Sets a tray's material, color and temperature range | The printer's acknowledgement; the tray as reported is returned |
| `send_gcode` | Sends raw G-code lines, **unchecked** | The printer's acknowledgement that it received them |

"Confirmed" means something the printer sent after the request: its acknowledgement (the request
echoed with `result: success`) or a later status report. A request the printer answers with a
failure is an error carrying its reason. No confirmation within 20 seconds is an error that names
what was awaited. Homing, jogging and filament changes are confirmed as accepted, not as
finished: follow them with `get_status` or `get_ams`.

What the tools refuse before anything is sent:

- A temperature outside 0 to the maximum, a fan outside 0 to 100, a jog of 0 or beyond 100 mm, a
  value outside an enumeration (fan, speed level, axis, AMS action), a number given as text.
- A file name that is not a plain `.3mf` or `.gcode` name (no folders, no `..`, a limited
  character set), an upload source outside the mounted folder, a mounted file over 1 GiB, a
  base64 upload over 4 MiB.
- `start_print`, `home_axes`, `jog_axis`, `load_filament` and `unload_filament` unless the
  printer has reported, since the server last connected, a job state in which no job is active
  (`IDLE`, `FINISH` or `FAILED`). They fail closed: right after a connect they wait up to 20
  seconds for that first report, and refuse without one. `start_print` also refuses an empty
  file. `pause_print`, `resume_print` and
  `stop_print` are refused when there is nothing to act on. Those checks run one at a time on
  one server: the check and the command it authorises are held under a per-server lock, so two
  of these tools issued at once cannot both pass their check on the same reported state (a
  double `start_print`).

`send_gcode` is the exception by design: it is checked for size and printable characters only, so
it bypasses the temperature limits and every other check. Leave it out (below) unless you want it.

### Offering only some of the tools

`BAMBU_ALLOWED_TOOLS` names the only tools the server registers. A tool that is not registered is
not listed and cannot be called. An unknown name stops the server at start, naming it, and so
does a value that names no tool at all (only commas or spaces) - left alone, it would silently
enable every tool. Blank means the same as unset: all tools.

Monitoring only, no control:

```yaml
site:
  BAMBU_ALLOWED_TOOLS: get_status,get_full_state,get_ams,get_firmware,list_files,get_camera_frame
```

Everything except raw G-code:

```yaml
site:
  BAMBU_ALLOWED_TOOLS: get_status,get_full_state,get_ams,get_firmware,list_files,get_camera_frame,upload_file,start_print,pause_print,resume_print,stop_print,set_nozzle_temperature,set_bed_temperature,set_fan_speed,set_speed_level,set_chamber_light,home_axes,jog_axis,load_filament,unload_filament,ams_control,set_ams_filament
```

The same lists work as `allowed_tools` in the manifest's `mcp:` block, which LiteLLM applies at
the gateway. That file is tracked, so it suits a fork; the site key is the switch for an
installation. `tests/substrate/test_bambu_printer_mcp_plugin.py` fails if the monitoring list
above ever holds a tool that changes the printer.

## Print files

`upload_file` takes a file from one of two places:

- `path`: a file in `${DATA_PATH}/bambu-printer/` on the host, mounted read-only at `/files`. The
  agent sees the same folder as `/workspace/data/bambu-printer/`, so it can put a sliced file there
  and upload it by name. This is the way for real print files, up to 1 GiB; the file is streamed
  to the printer, not held in memory.
- `content_base64`: the file itself, at most 4 MiB. For small files only.

The host folder must exist and be writable by the agent before the first `ordo up`: nothing in
the stack creates it, and Docker creates a missing bind folder owned by root (mode 0755), which
the agent's uid 1000 cannot write, so a sliced file may never land where `upload_file` looks for
it. Create it once:

```sh
mkdir -p "${DATA_PATH:?}/bambu-printer" && sudo chown 1000:1000 "${DATA_PATH:?}/bambu-printer"
```

The sibling blender-mcp plugin shares this folder (its tools write it without the `:ro`) and
documents the same one-time step; the slicer and printer plugins use it, so once is enough.

An upload that fails part way (the connection drops, the file cannot be read) can leave a
partial file under its name on the SD card. `start_print` refuses an empty file but cannot tell a
truncated one: upload the file again before printing it.

Files go to the root of the printer's SD card. The server does not slice: upload a sliced
`.3mf` (`.gcode.3mf`) or `.gcode`.

## TLS

The printer serves MQTT, FTPS and the camera over TLS with a certificate issued by the vendor's
own authority, which no public trust store holds; its subject common name is the printer's serial
number. Verification is never switched off. The server pins the printer's certificate:

- **First connection (trust on first use).** The server reads the certificate the printer presents
  (a TLS handshake; nothing else is sent) and records it in the `bambu-printer-state` volume.
  Before recording it:
  - with `BAMBU_SERIAL` set, the certificate's common name must equal it;
  - with `BAMBU_CERT_SHA256` set, the certificate's fingerprint must equal it.
- **Every later connection** is verified against that one certificate by the TLS library. The
  access code is only ever sent over such a connection.

With neither key set, the first connection trusts whatever answers at `BAMBU_HOST`. Set
`BAMBU_SERIAL` at least. To close the first-use gap entirely, set `BAMBU_CERT_SHA256`; read the
fingerprint from a machine on a network you trust:

```sh
openssl s_client -connect 192.0.2.10:8883 </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256
```

A printer that presents another certificate is refused, and `get_status` says so and shows both
fingerprints. If you replaced or reset the printer, set `BAMBU_CERT_SHA256` to the new fingerprint
(or remove the `bambu-printer-state` volume) and `ordo apply`.

Why not the vendor's authority certificates: other projects ship them, and have to ship a new one
for each new printer generation. A pin needs no vendor file and is stricter (one certificate, not
every printer the vendor ever made).

## Network and container

- **The container can reach the network.** The printer is a host on your LAN, so the server joins
  the stack network as well as the internal MCP one (see `SECURITY.md`, "MCP SSRF"). Its tools take
  no host and no URL: the only address it dials is `BAMBU_HOST`, on ports 8883 (MQTT), 990 (FTPS)
  and 6000 (camera).
- `scripts/ssrf-egress-block.sh` drops traffic from the stack network to private address ranges.
  If you run it, the printer is in such a range and this server cannot reach it.
- No published port. The baseline of every MCP server (`no-new-privileges`, 1 CPU, 2 GB), and
  the image runs as uid 1000. It writes only to the `bambu-printer-state` volume.
- **Health.** The default MCP probe: the container is healthy while the server answers on its MCP
  port. A printer that is switched off is normal and does not make the container unhealthy:
  `get_status` reports `connection.connected: false` with the reason, and the server reconnects
  when the printer is back. Tools run in worker threads, so a tool waiting on the printer or an
  upload in progress does not hold up the probe.
- A printer that is starting up or updating refuses the sign-in for a while; the server keeps
  trying and `get_status` says it is waiting.
- A wrong access code is reported by `get_status` and not retried. Store the right one
  (`ordo secrets set BAMBU_ACCESS_CODE --from-stdin`) and `ordo apply`.

## Why this is a first-party server

The open-source Bambu MCP servers were reviewed for this role (a container that holds the
printer's access code and can heat and move it):

| Project | Why it was not adopted |
|---|---|
| [DMontgomery40/bambu-printer-mcp](https://github.com/DMontgomery40/bambu-printer-mcp) | The most mature (releases, many contributors, streamable HTTP). No published container image to pin by digest; dependencies declared as ranges, with install-time patch scripts; TLS verification of the printer switched off; a much wider scope than printer control (slicing, CAD, a vendor network bridge) |
| [schwarztim/bambu-mcp](https://github.com/schwarztim/bambu-mcp) | No release and no tag to pin |
| [synman/bambu-mcp](https://github.com/synman/bambu-mcp) | One maintainer, no licence file, no release |
| [griches/bambu-mcp](https://github.com/griches/bambu-mcp) | One maintainer, no licence file, no release, not updated in months |

None is pinnable by digest, and the best one does not verify the printer's certificate. The
server here is small, and everything vendor-specific is in one file.

## Maintaining it

- `bambu_printer/protocol.py` holds every vendor-specific name, payload and byte layout, with its
  source. A protocol change lands there.
- `bambu_printer/tls.py` is the certificate pin, `link.py` the connection and the confirm-or-fail
  logic, `tools.py` the tools and their validation, `server.py` the MCP registration.
- Dependencies are pinned in `requirements.txt` (`mcp`, `paho-mqtt`). Bump deliberately, then
  `ordo build bambu-printer-mcp` and run `tests/test_bambu_printer_client.py` and
  `tests/test_bambu_printer_tools.py`, which run the client against a fake printer.
