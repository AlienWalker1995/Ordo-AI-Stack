# NInfer engine image

This build context produces the first-party image `ordo/ninfer`: the
[NInfer](https://github.com/Neroued/ninfer) inference engine (Apache-2.0), the `ninfer` CLI and the
OpenAI-compatible `ninfer-serve` server, at `/usr/local/bin`. A catalog model that runs on NInfer
names it untagged as its `backend_image`, and render fills in the tag `ordo build` recorded.

## Pins
- **Engine:** upstream commit `10fed7e83b7c219f5c94af41de441cf2ad24c608` (2026-12-14), fetched by
  sha inside the build (`NINFER_COMMIT`); the build checks that the fetched commit is exactly this
  sha. The weight converter (`convert/`) pins the same commit. The previous pins were `77c2e5e2`
  (2026-11-07) and `d44ab584` (2026-09-29); artifacts are v3 under all three.
- **Base images:** `nvidia/cuda:13.0.2-devel-ubuntu24.04` and `-runtime-ubuntu24.04`, each pinned by
  its index digest.
- **GPU:** sm_120a only (RTX 50 series). Upstream's CMakeLists refuses any other architecture.

## Deviation from upstream: CUDA 13.0, not 13.1
Upstream validates CUDA 13.1 (its Dockerfile uses `nvidia/cuda:13.1.2-*`). This image uses 13.0.2
because the host driver stays on the 581.x branch on purpose, and 581.x supports CUDA 13.0 at most:
a 13.1 container does not start on it. Upstream sets no CUDA version floor at this commit, and the
eval built and served it under 13.0.2. Move to upstream's toolkit when the driver branch moves.

The other differences from upstream's Dockerfile: the source is fetched by commit instead of
`COPY . .`, and the compile runs at most `NINFER_BUILD_JOBS` (8) parallel jobs to keep the build
host's power draw modest.

## Build
From the repo root:
```
ordo build ninfer
```
That builds `ordo/ninfer:<sha12>` (the commit that last changed this folder), moves
`ordo/ninfer:current` and records the tag in `out/images.json`. A full compile takes a while (it
is a CUDA build). `ordo up` and `ordo apply` also build it when the rendered compose names a tag
Docker lacks. Never `docker build` it by hand: a hand tag is invisible to the stack.

## Converting weights
`convert/` converts a source checkpoint into a `.ninfer` artifact with upstream's own converter, or (a `<name>.upgrade` recipe) upgrades a published v2 artifact to v3 with upstream's offline upgrade tool,
(`python -m tools.convert`, [docs/weight-conversion.md](https://github.com/Neroued/ninfer/blob/10fed7e83b7c219f5c94af41de441cf2ad24c608/docs/weight-conversion.md))
at the same engine commit this image serves, on the CPU or on a leased GPU. Each artifact is two files in
`convert/inputs/`:
- `<name>.sources`: every input file with its sha256 and its source: a URL at a pinned revision, a
  file tracked beside the recipe (`inputs:<file>`), or a shard derived from two earlier inputs by
  swapping named tensors byte for byte (`patch:<base>,<donor>,<prefix>`, `convert/patch_tensors.py`);
- `<name>.args`: the converter arguments, one per line.

```
services/ninfer/convert/run.sh <name> <work volume> <out dir>
```
`run.sh` builds `ordo/ninfer-convert:<engine sha12>` (Python 3.11, CUDA 13.0 PyTorch and the CUDA
13.0 toolkit for the converter's JIT-compiled encoders, every package pinned in
`convert/requirements.txt`), fetches the inputs into the Docker volume `<work volume>` inside that
image (`convert/fetch.sh`: resumable, and nothing is converted unless every file matches its sha256),
then runs the converter over the volume, read-only, with at most `CONVERT_CPUS` (12) CPUs.

`CONVERT_DEVICE` picks where it quantizes. `cpu` (the default) attaches no GPU. `cuda` is upstream's
default and hours faster: the CPU grouped-integer encoder is a single-threaded Python loop, and
Qwen4-35B-A3B had not finished after 10 hours on the CPU; on the 5090 it converted in 11.4 minutes. Both give the same codes
(upstream: exact FP64 error and deterministic ties on both paths). A CUDA conversion always runs
under an ops-controller lease taken inside the container by `assets/lease-exec.py` (the whole card;
the resident chat model is evicted and restored after, as for any lease), so it needs the running
stack, `CONVERT_GPU` (the leased card), `OPS_CONTROLLER_TOKEN_FILE` (the token file under
`out/secrets/`) and `CONVERT_NETWORK` (default `ordo-net`).
The artifact and its `.sha256` land in `<out dir>`. The inputs live in a volume, not a host folder,
because a BF16 source is 56-125 GB: on Docker's own disk a container reads it at full speed. Remove
the volume (`docker volume rm <work volume>`) once the artifact is installed.

Install the result into the models volume, which checks it against the catalog pin:
```
ordo fetch <catalog id> --from <out dir>/<file>
```
A catalog entry for a converted artifact names its recipe with `build: <name>` instead of a download
`source:`, and pins `sha256` and `size_bytes`. Nothing downloads it: `ordo fetch`, `ordo up` and
`ordo apply` verify the file in the volume and refuse, printing these two commands, when it is
missing or different. The converter writes a random artifact id into every file, so a re-run
produces the same weights under a different sha256: validate the new file, then pin its sha256 and
size_bytes in the catalog before installing it.

| Artifact | Source | Recipe | Notes |
|---|---|---|---|
| `qwen3.8-27b-heretic-ara` | `heretic-org/Qwen3.8-27B-heretic-ara` | `qwen3_8_27b` (groupwise-int) | Text, Vision, MTP and the proposal head; official `Qwen/Qwen3.8-27B` frontend. |
| `qwen3.8-27b-heretic-ara-nvfp4` | `catplusplus/Qwen3.8-27B-heretic-ara-NVFP4-MTP` (base and `quantized`) | `qwen3_8_27b_nvfp4` | Same components and frontend; its MTP head is unsloth's, byte-identical to heretic-org's.
| `qwen3.8-27b-huihui-abliterated-nvfp4` | `lyf/Qwen3.8-27B-Huihui-Abliterated-NInfer-NVFP4` (a published v2 `.ninfer`) | `.upgrade`: upstream `tools/upgrade_ninfer_v2_to_v3.py` | Huihui's abliteration in the official FP8 + NVFP4 allocation with its own vision and MTP tensors; weight bytes unchanged by the upgrade. | A tensor index generated from the two pinned headers is tracked in `inputs/`. |
| `qwen4-35b-a3b-openuncensored` | `OpenUncensored/Qwen4-35B-A3B-Uncensored`, its MTP tensors swapped for Qwen's 2026-12-07 ones (`patch:`), and `RadixArk/Qwen4-35B-A3B-Dflash2` | `qwen4_35b_a3b_a16` | Text, Vision, MTP, DFlash2 and the proposal head in the official Qwen4 allocation; W4A16 experts, as the official W4A4 calibration tool is unpublished. One file (`--max-file-bytes`): the default cap would split it. |

Why the first Heretic build was groupwise-int: upstream's NVFP4 recipe imports
pre-quantized NVFP4/FP8 weights (`--source quantized`, compressed-tensors in the mixed layout of
`unsloth/Qwen3.8-27B-NVFP4`), and no such quantization of these weights exists. The published
Heretic `.ninfer` files do not load on this engine: both are v2 files, which it refuses, and
upstream's v2-to-v3 upgrade refuses both (a custom model identity, and an object inventory that
matches no official artifact).
