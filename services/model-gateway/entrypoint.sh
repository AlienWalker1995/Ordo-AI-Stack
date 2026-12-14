#!/bin/sh
set -eu

# Every secret arrives as a file under /run/secrets with <NAME>_FILE pointing at it (the rendered
# delivery, ordo/render/compose.py MODEL_GATEWAY_SECRET_FILES), so no value is in the container config.
# Export each one for LiteLLM (and the one-shot command below) from its file. DATABASE_PASSWORD is
# what LiteLLM builds DATABASE_URL from, with DATABASE_HOST/USERNAME/NAME. The consumer keys the
# model-gateway-keys one-shot provisions are read by bootstrap_keys.py itself.
. /app/secret-env.sh
ordo_secret_file_env LITELLM_MASTER_KEY LITELLM_SALT_KEY DATABASE_PASSWORD THROUGHPUT_RECORD_TOKEN \
    LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET
# The credential LiteLLM presents to each MCP server that declares `auth:` (the rendered
# mcp_servers.yaml reads it as `os.environ/<NAME>`). The render names them, space-separated, in
# MCP_AUTH_SECRET_NAMES (ordo/render/compose.py); unset means no server declares one.
# shellcheck disable=SC2086
ordo_secret_file_env ${MCP_AUTH_SECRET_NAMES:-}

# Fail loud: LITELLM_MASTER_KEY is the ONLY auth on the SSO-bypassing /llm + /mcp edge routes.
# Refuse a missing OR weak key (`local` ran for months). Shape: sk- followed by >= 32 chars.
: "${LITELLM_MASTER_KEY:?LITELLM_MASTER_KEY must be set (SOPS/secrets.env) - refusing to start with a guessable default}"
case "${LITELLM_MASTER_KEY}" in
  sk-????????????????????????????????*) ;;
  *) echo "LITELLM_MASTER_KEY must look like sk-<32+ chars> (run the wizard generator); refusing to start" >&2; exit 1 ;;
esac

# A compose `command:` (the model-gateway-keys one-shot) runs INSTEAD of the proxy, after the
# key guard so a weak/missing master key fails there too. No command -> template + run LiteLLM.
if [ "$#" -gt 0 ]; then
  exec "$@"
fi

# model_info documentation values, sourced from the SAME rendered .env keys the backend llama-server
# containers read (each service declares the keys it reads, see MODEL_GATEWAY_DERIVED_ENV in
# ordo/render/compose.py), so the gateway's advertised metadata cannot drift from the running deployment.
# The two context windows have no default: a missing one would advertise a window the render never
# chose, so the gateway refuses to start instead.
CTX_SIZE="${LLAMACPP_CTX_SIZE:?LLAMACPP_CTX_SIZE is missing: it is rendered into out/.env by ordo render}"
N_PREDICT="${LLAMACPP_N_PREDICT:-65536}"
CPU_CTX_SIZE="${LLAMACPP_CPU_CTX:?LLAMACPP_CPU_CTX is missing: it is rendered into out/.env by ordo render}"
GPU_WEIGHTS="${LLAMACPP_MODEL:-model.gguf}"
CPU_WEIGHTS="${LLAMACPP_CPU_MODEL:-Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf}"
EMBED_WEIGHTS="${LLAMACPP_EMBED_MODEL:-embeddinggemma-2-Q8_0.gguf}"
GPU_IMAGE="${LLAMACPP_IMAGE:-llama.cpp}"

# Electricity-derived per-token cost for the local models (ordo.yaml `cost:`; see
# ordo/render/engine.py local_token_costs). Defaults to "0" so a pre-cost .env still boots with the
# historical $0/token pricing instead of failing to start.
LOCAL_INPUT_COST_PER_TOKEN="${LOCAL_INPUT_COST_PER_TOKEN:-0}"
LOCAL_OUTPUT_COST_PER_TOKEN="${LOCAL_OUTPUT_COST_PER_TOKEN:-0}"

# The pickable pin-alias NAMES derive from the deployed weights (basename, lowercased,
# .gguf stripped) — a model swap renames them automatically, so the template never
# hardcodes a model generation. `local-chat`/`local-embed` stay stable by contract.
# The pin alias is the weights file without its extension: a GGUF, or a NInfer .ninfer artifact.
GPU_MODEL_NAME="$(basename "${GPU_WEIGHTS}" | sed -e 's/\.gguf$//' -e 's/\.ninfer$//' | tr '[:upper:]' '[:lower:]')"
CPU_MODEL_NAME="$(basename "${CPU_WEIGHTS}" .gguf | tr '[:upper:]' '[:lower:]')-cpu"

# Vision support is a fact about the deployment (is an mmproj loaded?), not the template.
# Vision: a llama.cpp model's mmproj, or a NInfer model rendered with its vision encoder on.
if [ -n "${LLAMACPP_MMPROJ:-}" ] || [ "${LLAMACPP_VISION:-0}" = "1" ]; then
  GPU_SUPPORTS_VISION=true
else
  GPU_SUPPORTS_VISION=false
fi

# The chat model's catalog `gateway: {drop_tool_strict: true}` (rendered only for such a model): LiteLLM
# removes `strict` from every tool definition before the request reaches the GPU chat server, which
# refuses strict tools. Anything but "true" or unset is a render/manual-edit error: refuse to start.
# reasoning_effort is also dropped on the OpenAI /v1/chat/completions path (the Anthropic
# /v1/messages path is handled by the reasoning_effort_gate callback): LiteLLM maps an
# Anthropic `thinking` budget to an OpenAI-style reasoning_effort ("high"/"minimal"/...), but
# the GPU model's Qwen3.8 chat template on NInfer (re-checked 2026-11-09) only accepts none/low/medium/xhigh, so "high"/"minimal"/"max" raise a Jinja
# exception and 400 the request. Dropping the field lets the backend use its own default.
case "${GATEWAY_DROP_TOOL_STRICT:-}" in
  true) GPU_ADDITIONAL_DROP_PARAMS='["tools[*].function.strict", "reasoning_effort"]' ;;
  "") GPU_ADDITIONAL_DROP_PARAMS='["reasoning_effort"]' ;;
  *) echo "GATEWAY_DROP_TOOL_STRICT must be 'true' or unset, not '${GATEWAY_DROP_TOOL_STRICT}'" >&2; exit 1 ;;
esac

sed -e "s|__CTX_SIZE__|${CTX_SIZE}|g" \
    -e "s|__N_PREDICT__|${N_PREDICT}|g" \
    -e "s|__CPU_CTX_SIZE__|${CPU_CTX_SIZE}|g" \
    -e "s|__GPU_WEIGHTS__|${GPU_WEIGHTS}|g" \
    -e "s|__CPU_WEIGHTS__|${CPU_WEIGHTS}|g" \
    -e "s|__EMBED_WEIGHTS__|${EMBED_WEIGHTS}|g" \
    -e "s|__GPU_IMAGE__|${GPU_IMAGE}|g" \
    -e "s|__GPU_MODEL_NAME__|${GPU_MODEL_NAME}|g" \
    -e "s|__CPU_MODEL_NAME__|${CPU_MODEL_NAME}|g" \
    -e "s|__GPU_SUPPORTS_VISION__|${GPU_SUPPORTS_VISION}|g" \
    -e "s|__GPU_ADDITIONAL_DROP_PARAMS__|${GPU_ADDITIONAL_DROP_PARAMS}|g" \
    -e "s|__LOCAL_INPUT_COST_PER_TOKEN__|${LOCAL_INPUT_COST_PER_TOKEN}|g" \
    -e "s|__LOCAL_OUTPUT_COST_PER_TOKEN__|${LOCAL_OUTPUT_COST_PER_TOKEN}|g" /app/config.template.yaml > /tmp/config.yaml

# LiteLLM resolves `callbacks:` module paths relative to the CONFIG FILE's directory, and the
# config lives in /tmp (read_only container + tmpfs). Co-locate the callback with it.
cp /app/throughput_callback.py /tmp/throughput_callback.py
cp /app/gpu_lease_fallback_gate.py /tmp/gpu_lease_fallback_gate.py
cp /app/reasoning_effort_gate.py /tmp/reasoning_effort_gate.py

# Merge the render-emitted MCP server fragment (out/model-gateway/mcp_servers.yaml, mounted at
# /config). Required: a missing fragment means the mount or the render is wrong; never boot with
# a silently empty tool set. Exits 2 on a missing/invalid fragment.
python3 /app/merge_mcp_config.py /tmp/config.yaml "${MCP_SERVERS_FILE:-/config/mcp_servers.yaml}"

# Plugin-dependent logging callbacks (e.g. `langfuse_otel` when the langfuse plugin is enabled).
# The renderer sets LITELLM_EXTRA_CALLBACKS only when the plugin is on; unset/empty is a no-op.
# Fail-open: a callback whose credentials are missing is skipped with a warning, never fatal.
python3 /app/add_callbacks.py /tmp/config.yaml "${LITELLM_EXTRA_CALLBACKS:-}"

exec litellm --config /tmp/config.yaml --host 0.0.0.0 --port 11435
