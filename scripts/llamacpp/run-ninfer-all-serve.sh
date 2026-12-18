#!/bin/sh
set -eu

# Launcher for the GPU chat service when the active catalog model has `backend: ninfer-all`: the
# NInfer-all fork (services/ninfer-all, image ordo/ninfer-all). The render picks this script over
# run-ninfer-serve.sh; same service, network alias, port and models volume. It turns the rendered
# LLAMACPP_* env into the fork's `ninfer-serve` argv, whose options differ from upstream NInfer's in name:
#
#   LLAMACPP_MODEL            the .ninfer artifact in /models; also the public model id, so
#                             /v1/models names the file and the gateway's requests match it exactly
#   LLAMACPP_CTX_SIZE         the per-request window (--max-context)
#   LLAMACPP_N_PREDICT        the output limit when a request sends no max_tokens (--default-max-tokens;
#                             upstream NInfer's --max-tokens)
#   LLAMACPP_REASONING_BUDGET the default thinking-token cap (--default-thinking-budget; upstream's
#                             --thinking-budget)
#   LLAMACPP_VISION           "1" loads the artifact's vision encoder
#   LLAMACPP_EXTRA_ARGS       the model's catalog flags (placement, MTP, concurrency, queue), in the
#                             fork's own names
#
# The llama.cpp-only keys the service also receives (GPU layers, flash-attn, RoPE, KV cache types,
# parallel slots, mmproj, MoE placement) have no meaning here and are ignored.

MODEL="${LLAMACPP_MODEL:?LLAMACPP_MODEL is missing: it is rendered into out/.env by ordo render}"
CTX="${LLAMACPP_CTX_SIZE:?LLAMACPP_CTX_SIZE is missing: it is rendered into out/.env by ordo render}"

set -- "/models/${MODEL}" \
  --host 0.0.0.0 \
  --port 8080 \
  --model-id "${MODEL}" \
  --max-context "${CTX}" \
  --default-max-tokens "${LLAMACPP_N_PREDICT:-65536}" \
  --default-thinking-budget "${LLAMACPP_REASONING_BUDGET:-32768}"

if [ "${LLAMACPP_VISION:-0}" = "1" ]; then
  set -- "$@" --vision
fi

if [ -n "${LLAMACPP_EXTRA_ARGS:-}" ]; then
  # Split on whitespace on purpose: the catalog's flags string.
  # shellcheck disable=SC2086
  set -- "$@" ${LLAMACPP_EXTRA_ARGS}
fi

echo "ninfer-serve (NInfer-all) args: $*"
exec /usr/local/bin/ninfer-serve "$@"
