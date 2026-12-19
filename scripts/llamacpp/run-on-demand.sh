#!/bin/bash
set -euo pipefail

# Entrypoint of an on-demand GPU chat engine (inference-engine-smart): load the model only while this
# engine has the chat slot on the card, then hand over to the engine's own launcher.
#
#   run-on-demand.sh <launcher>     e.g. run-ninfer-all-serve.sh, in this directory
#
# Only ops-controller should start this container: when a resident swap gives this engine the slot
# (or a job that evicted it ends) it brings the service up, after stopping the engine that had the
# slot. Anything else that starts it (a whole-stack `ordo up`, a manual `docker start`) would load a
# second chat model beside the one on the card; that has crashed this kind of host before. So before
# loading, this asks ops-controller's unauthenticated GET /lease which residents have their place on
# the card now, and exits without touching the GPU unless ORDO_ON_DEMAND_RESIDENT is one of them: 0
# when it is simply not loaded (a stray start), 1 when the state cannot be read.

launcher="${1:?usage: run-on-demand.sh <launcher script>}"
resident="${ORDO_ON_DEMAND_RESIDENT:?ORDO_ON_DEMAND_RESIDENT is missing: it is rendered by ordo render}"
host="${ORDO_LEASE_HOST:-ops-controller}"
port="${ORDO_LEASE_PORT:-9000}"

# bash's /dev/tcp: the engine images have bash and no curl.
if ! exec 3<>"/dev/tcp/${host}/${port}"; then
  echo "run-on-demand: cannot reach ${host}:${port} to read the GPU state; not loading the model" >&2
  exit 1
fi
printf 'GET /lease HTTP/1.0\r\nHost: %s\r\n\r\n' "${host}" >&3
response="$(cat <&3)"
exec 3<&-

pattern='"loaded_residents"[[:space:]]*:[[:space:]]*\[([^]]*)\]'
if [[ ! "${response}" =~ ${pattern} ]]; then
  echo "run-on-demand: ${host}:${port}/lease did not report loaded_residents; not loading the model" >&2
  exit 1
fi
if [[ "${BASH_REMATCH[1]}" != *"\"${resident}\""* ]]; then
  echo "run-on-demand: '${resident}' does not have the chat slot (loaded: [${BASH_REMATCH[1]}]); exiting without loading the model"
  exit 0
fi

echo "run-on-demand: '${resident}' has the chat slot; starting ${launcher}"
exec /bin/sh "/llamacpp-scripts/${launcher}"
