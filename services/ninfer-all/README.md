# NInfer-all engine image

This build context produces the first-party image `ordo/ninfer-all`: the
[NInfer-all](https://github.com/iamwavecut/ninfer-all) community fork of NInfer (Apache-2.0), with the
`ninfer` CLI and the OpenAI-compatible `ninfer-serve` server at `/usr/local/bin`.

It exists beside `ordo/ninfer` (services/ninfer) because the fork serves model families upstream NInfer
does not, Mistral 5 (NemoChonk) among them, and reads its own artifact format (`ninferall-v4`). Its
models are catalog `backend: ninfer-all` with `backend_image: ordo/ninfer-all`. The fork's `ninfer-serve`
names several options differently from upstream's (`--default-max-tokens`, `--default-thinking-budget`,
`--pending-timeout-ms`), so it has its own launcher, `scripts/llamacpp/run-ninfer-all-serve.sh`, and a
catalog entry's `extra_args` use the fork's names.

## Pins
- **Engine:** fork commit `dd1533c3feeccc8ee14a91c37e4576544b78dfe0` (release `2026-12-18.9`), fetched
  by sha inside the build (`NINFER_ALL_COMMIT`); the build checks that the fetched commit is exactly this
  sha. The fork releases several times a day: bump deliberately and re-run the eval.
- **Base images:** `nvidia/cuda:13.4.3-devel-ubuntu26.04` (the fork's default toolchain) to build, plain
  `ubuntu:26.04` to run, each pinned by its index digest. The runtime's CUDA libraries (cuBLAS, the CUDA
  runtime) are installed from NVIDIA's apt repository at the exact versions the build linked.
- **GPU:** sm_120a only (RTX 50 series); the fork's default builds five architectures.

## CUDA 13.4 on a CUDA 13.0 driver
The fork refuses to build sm_120a below CUDA 13.1: CUDA 12.8 and 12.9 miscompile its Blackwell kernels
(its CMakeLists.txt). The host driver stays on the 581.x branch, which supports CUDA 13.0 at most. The
image runs there through CUDA minor-version compatibility, as the fork's own image does: the binary
carries sm_120a SASS (nothing is JIT-compiled at load), and the runtime stage is not a CUDA base image, so
no `NVIDIA_REQUIRE_CUDA=cuda>=13.4` stops the container from starting. `services/ninfer` cannot do the
same: its CUDA runtime base image carries that requirement.

## Build
From the repo root:
```
ordo build ninfer-all
```
That builds `ordo/ninfer-all:<sha12>`, moves `ordo/ninfer-all:current` and records the tag in
`out/images.json`. Never `docker build` it by hand: a hand tag is invisible to the stack.
