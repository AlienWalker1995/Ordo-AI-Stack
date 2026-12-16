#!/usr/bin/env bash
# Convert one artifact with the official NInfer converter, on the CPU or on a leased GPU.
# Usage: services/ninfer/convert/run.sh <artifact name> <work volume> <out dir>
#   <artifact name>  a pair of files in inputs/: <name>.sources (pinned inputs) and either <name>.args
#                    (a conversion) or <name>.upgrade (a published v2 artifact upgraded to v3)
#   <work volume>    a Docker volume that receives the inputs (created when missing; resumable). It is
#                    a volume, not a host directory: the inputs (about 56 GB for a 27B BF16 source,
#                    125 GB for Qwen4-35B-A3B) stay on Docker's own disk, and a container reads and
#                    writes a volume at full speed where a Docker Desktop bind mount is several times
#                    slower. Remove it with `docker volume rm` once the artifact is installed.
#   <out dir>        receives the .ninfer file and its .sha256
# CONVERT_CPUS caps the converter's CPUs (default 12, the host's sustained-load budget).
# CONVERT_DEVICE=cpu (default) converts with no GPU attached. CONVERT_DEVICE=cuda converts on the GPU,
# upstream's default and many times faster (CPU and CUDA give the same file), always under an
# ops-controller lease taken inside the container (assets/lease-exec.py: the whole card, released on
# exit), so it needs the running stack and:
#   CONVERT_GPU                the card to attach (an nvidia-smi index or UUID; the leased one)
#   OPS_CONTROLLER_TOKEN_FILE  the host file holding the ops-controller token (out/secrets/...)
#   CONVERT_NETWORK            the stack's Docker network, where ops-controller answers (default ordo-net)
set -euo pipefail

name="${1:?usage: run.sh <artifact name> <work volume> <out dir>}"
work="${2:?usage: run.sh <artifact name> <work volume> <out dir>}"
out="${3:?usage: run.sh <artifact name> <work volume> <out dir>}"
here="$(cd "$(dirname "$0")" && pwd)"
sources="$here/inputs/$name.sources"
[ -f "$sources" ] && { [ -f "$here/inputs/$name.args" ] || [ -f "$here/inputs/$name.upgrade" ]; } \
    || { echo "no inputs named $name in $here/inputs" >&2; exit 2; }
[[ "$work" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] \
    || { echo "<work volume> must be a Docker volume name, not a path: $work" >&2; exit 2; }

commit="$(sed -n 's/^ARG NINFER_COMMIT=//p' "$here/Dockerfile")"
serving="$(sed -n 's/^ARG NINFER_COMMIT=//p' "$here/../Dockerfile")"
if [ -z "$commit" ] || [ "$commit" != "$serving" ]; then
    echo "the converter's NINFER_COMMIT ($commit) must equal services/ninfer's ($serving)" >&2
    exit 2
fi
image="ordo/ninfer-convert:${commit:0:12}"

# The directory as Docker on this host spells it: `pwd -W` gives C:/... under Git Bash on Windows,
# and plain `pwd` is the path everywhere else.
mkdir -p "$out"
host_path() { (cd "$1" && { pwd -W 2>/dev/null || pwd; }); }

docker build -t "$image" "$here"
docker volume create "$work" >/dev/null

# Every input into the volume, each checked against its pin (fetch.sh), then the conversion over the
# volume mounted read-only.
MSYS_NO_PATHCONV=1 docker run --rm --entrypoint /bin/sh \
    --mount "type=volume,src=$work,dst=/work" \
    "$image" /usr/local/bin/fetch.sh "$name"
device="${CONVERT_DEVICE:-cpu}"
gpu_args=()
case "$device" in
    cpu) ;;
    cuda)
        : "${CONVERT_GPU:?CONVERT_DEVICE=cuda needs CONVERT_GPU, the card to attach}"
        token_file="${OPS_CONTROLLER_TOKEN_FILE:?CONVERT_DEVICE=cuda needs OPS_CONTROLLER_TOKEN_FILE}"
        [ -f "$token_file" ] || { echo "no ops-controller token at $token_file" >&2; exit 2; }
        lease_exec="$here/../../../assets/lease-exec.py"
        gpu_args=(
            --gpus "device=$CONVERT_GPU"
            # Docker Desktop's WSL2 backend exposes every card whatever --gpus names: pin CUDA too.
            -e "CUDA_VISIBLE_DEVICES=$CONVERT_GPU"
            --network "${CONVERT_NETWORK:-ordo-net}"
            --mount "type=bind,src=$(host_path "$(dirname "$lease_exec")")/lease-exec.py,dst=/ordo/lease-exec.py,readonly"
            --mount "type=bind,src=$(host_path "$(dirname "$token_file")")/$(basename "$token_file"),dst=/run/secrets/ops_controller_token,readonly"
            -e OPS_CONTROLLER_URL=http://ops-controller:9000
            -e ORDO_LEASE_VRAM_GB=31.8
            -e ORDO_LEASE_KIND=convert
            -e "ORDO_LEASE_JOB_ID=convert-$name"
        )
        ;;
    *) echo "CONVERT_DEVICE must be cpu or cuda, not $device" >&2; exit 2 ;;
esac
MSYS_NO_PATHCONV=1 docker run --rm --cpus "${CONVERT_CPUS:-12}" \
    -e "CONVERT_DEVICE=$device" "${gpu_args[@]}" \
    --mount "type=volume,src=$work,dst=/work,readonly" \
    --mount "type=bind,src=$(host_path "$out"),dst=/out" \
    "$image" "$name"
