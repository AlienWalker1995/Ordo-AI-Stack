#!/bin/bash
set -euo pipefail

# Entrypoint of an on-demand GPU chat engine (inference-engine-smart): load the model only while the GPU
# lease that started it is admitted, then hand over to the engine's own launcher.
#
#   run-on-demand.sh <launcher>     e.g. run-ninfer-all-serve.sh, in this directory
#
# Only ops-controller should start this container: when it admits the lease whose job id is
# ORDO_ON_DEMAND_JOB_ID it brings the service up, after evicting the resident chat engine. Anything
# else that starts it (a whole-stack `ordo up`, a manual `docker start`) would load a second chat model
# beside the resident one; that has crashed this kind of host before. So before loading, this asks
# ops-controller's unauthenticated GET /lease whether the job is running, and exits without touching
# the GPU unless it is: 0 when the lease is simply not admitted (a stray start), 1 when the lease state
# cannot be read.

launcher="${1:?usage: run-on-demand.sh <launcher script>}"
job="${ORDO_ON_DEMAND_JOB_ID:?ORDO_ON_DEMAND_JOB_ID is missing: it is rendered by ordo render}"
host="${ORDO_LEASE_HOST:-ops-controller}"
port="${ORDO_LEASE_PORT:-9000}"

# bash's /dev/tcp: the engine images have bash and no curl.
if ! exec 3<>"/dev/tcp/${host}/${port}"; then
  echo "run-on-demand: cannot reach ${host}:${port} to read the GPU lease; not loading the model" >&2
  exit 1
fi
printf 'GET /lease HTTP/1.0\r\nHost: %s\r\n\r\n' "${host}" >&3
response="$(cat <&3)"
exec 3<&-

pattern='"running_jobs"[[:space:]]*:[[:space:]]*\[([^]]*)\]'
if [[ ! "${response}" =~ ${pattern} ]]; then
  echo "run-on-demand: ${host}:${port}/lease did not report running_jobs; not loading the model" >&2
  exit 1
fi
if [[ "${BASH_REMATCH[1]}" != *"\"${job}\""* ]]; then
  echo "run-on-demand: GPU lease '${job}' is not admitted (running: [${BASH_REMATCH[1]}]); exiting without loading the model"
  exit 0
fi

echo "run-on-demand: GPU lease '${job}' is admitted; starting ${launcher}"
exec /bin/sh "/llamacpp-scripts/${launcher}"
