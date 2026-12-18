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
# reasoning_effort_gate filters the pin name like local-chat: it reads the name from the environment.
export GPU_MODEL_NAME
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
# reasoning_effort on the OpenAI /v1/chat/completions path (the Anthropic /v1/messages path is handled by
# the reasoning_effort_gate callback, which never sends one): the caller owns the effort, but a value the
# GPU model's chat template does not accept raises a Jinja exception and 400s the request. The chat model's
# catalog `gateway: {reasoning_efforts: [...]}` (GATEWAY_GPU_REASONING_EFFORTS, comma-separated, rendered
# only when set) lists the values it accepts: then reasoning_effort stays out of additional_drop_params and
# reasoning_effort_gate drops only the other values. Unset: every client effort is dropped here and the
# backend uses its own default. LiteLLM's drop_params also removes reasoning_effort for a model name it does
# not know as a reasoning model (every local one), so the GPU entries list it in allowed_openai_params
# when the model accepts efforts. The allowlist is ordo/render/catalog.py REASONING_EFFORTS; anything else is
# a render or manual-edit error.
# The same two options for the smart chat model (GATEWAY_SMART_*), when one is rendered.
check_efforts() {  # <variable name> <comma-separated efforts>
  for effort in $(printf '%s' "$2" | tr ',' ' '); do
    case "${effort}" in
      none|minimal|low|medium|high|xhigh|max) ;;
      *) echo "$1 holds '${effort}', not one of none, minimal, low, medium, high, xhigh, max" >&2; exit 1 ;;
    esac
  done
}
check_drop_tool_strict() {  # <variable name> <value>
  case "$2" in
    true|"") ;;
    *) echo "$1 must be 'true' or unset, not '$2'" >&2; exit 1 ;;
  esac
}
allowed_openai_params() {  # <efforts>
  if [ -n "$1" ]; then echo '["reasoning_effort"]'; else echo '[]'; fi
}
additional_drop_params() {  # <drop_tool_strict> <efforts>
  case "$1:${2:+keep-effort}" in
    true:keep-effort) echo '["tools[*].function.strict"]' ;;
    true:)            echo '["tools[*].function.strict", "reasoning_effort"]' ;;
    :keep-effort)     echo '[]' ;;
    :)                echo '["reasoning_effort"]' ;;
  esac
}
check_efforts GATEWAY_GPU_REASONING_EFFORTS "${GATEWAY_GPU_REASONING_EFFORTS:-}"
check_drop_tool_strict GATEWAY_DROP_TOOL_STRICT "${GATEWAY_DROP_TOOL_STRICT:-}"
GPU_ALLOWED_OPENAI_PARAMS="$(allowed_openai_params "${GATEWAY_GPU_REASONING_EFFORTS:-}")"
GPU_ADDITIONAL_DROP_PARAMS="$(additional_drop_params "${GATEWAY_DROP_TOOL_STRICT:-}" "${GATEWAY_GPU_REASONING_EFFORTS:-}")"

# The smart chat model (ordo.yaml `smart_model:`), rendered with GATEWAY_CHAT_SWITCH_URL: both GPU chat
# models are then reached through chat-switch, which swaps the GPU between them, and local-chat-smart is
# served. Without one the GPU chat entries call the engine directly and local-chat-smart is removed below.
if [ -n "${GATEWAY_CHAT_SWITCH_URL:-}" ]; then
  GPU_API_BASE="${GATEWAY_CHAT_SWITCH_URL}/resident/v1"
  SMART_API_BASE="${GATEWAY_CHAT_SWITCH_URL}/smart/v1"
  SMART_WEIGHTS="${SMART_LLAMACPP_MODEL:?SMART_LLAMACPP_MODEL is missing: it is rendered with GATEWAY_CHAT_SWITCH_URL}"
  SMART_CTX_SIZE="${SMART_LLAMACPP_CTX_SIZE:?SMART_LLAMACPP_CTX_SIZE is missing: it is rendered with GATEWAY_CHAT_SWITCH_URL}"
  SMART_N_PREDICT="${SMART_LLAMACPP_N_PREDICT:?SMART_LLAMACPP_N_PREDICT is missing: it is rendered with GATEWAY_CHAT_SWITCH_URL}"
  if [ "${SMART_LLAMACPP_VISION:-0}" = "1" ]; then SMART_SUPPORTS_VISION=true; else SMART_SUPPORTS_VISION=false; fi
  check_efforts GATEWAY_SMART_REASONING_EFFORTS "${GATEWAY_SMART_REASONING_EFFORTS:-}"
  check_drop_tool_strict GATEWAY_SMART_DROP_TOOL_STRICT "${GATEWAY_SMART_DROP_TOOL_STRICT:-}"
  SMART_ALLOWED_OPENAI_PARAMS="$(allowed_openai_params "${GATEWAY_SMART_REASONING_EFFORTS:-}")"
  SMART_ADDITIONAL_DROP_PARAMS="$(additional_drop_params "${GATEWAY_SMART_DROP_TOOL_STRICT:-}" "${GATEWAY_SMART_REASONING_EFFORTS:-}")"
else
  GPU_API_BASE="http://inference-engine-gpu:8080/v1"
  # Placeholders for the entry removed below, so the templated config parses until then.
  SMART_API_BASE="unset"; SMART_WEIGHTS="unset"; SMART_CTX_SIZE=0; SMART_N_PREDICT=0
  SMART_SUPPORTS_VISION=false; SMART_ALLOWED_OPENAI_PARAMS='[]'; SMART_ADDITIONAL_DROP_PARAMS='[]'
fi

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
    -e "s|__GPU_ALLOWED_OPENAI_PARAMS__|${GPU_ALLOWED_OPENAI_PARAMS}|g" \
    -e "s|__GPU_API_BASE__|${GPU_API_BASE}|g" \
    -e "s|__SMART_API_BASE__|${SMART_API_BASE}|g" \
    -e "s|__SMART_WEIGHTS__|${SMART_WEIGHTS}|g" \
    -e "s|__SMART_CTX_SIZE__|${SMART_CTX_SIZE}|g" \
    -e "s|__SMART_N_PREDICT__|${SMART_N_PREDICT}|g" \
    -e "s|__SMART_SUPPORTS_VISION__|${SMART_SUPPORTS_VISION}|g" \
    -e "s|__SMART_ALLOWED_OPENAI_PARAMS__|${SMART_ALLOWED_OPENAI_PARAMS}|g" \
    -e "s|__SMART_ADDITIONAL_DROP_PARAMS__|${SMART_ADDITIONAL_DROP_PARAMS}|g" \
    -e "s|__LOCAL_INPUT_COST_PER_TOKEN__|${LOCAL_INPUT_COST_PER_TOKEN}|g" \
    -e "s|__LOCAL_OUTPUT_COST_PER_TOKEN__|${LOCAL_OUTPUT_COST_PER_TOKEN}|g" /app/config.template.yaml > /tmp/config.yaml

# LiteLLM resolves `callbacks:` module paths relative to the CONFIG FILE's directory, and the
# config lives in /tmp (read_only container + tmpfs). Co-locate the callback with it.
cp /app/throughput_callback.py /tmp/throughput_callback.py
cp /app/gpu_lease_fallback_gate.py /tmp/gpu_lease_fallback_gate.py
cp /app/reasoning_effort_gate.py /tmp/reasoning_effort_gate.py

# No smart chat model rendered: local-chat-smart has no engine, so the gateway does not serve it.
if [ -z "${GATEWAY_CHAT_SWITCH_URL:-}" ]; then
  python3 /app/remove_models.py /tmp/config.yaml local-chat-smart
fi

# Merge the render-emitted MCP server fragment (out/model-gateway/mcp_servers.yaml, mounted at
# /config). Required: a missing fragment means the mount or the render is wrong; never boot with
# a silently empty tool set. Exits 2 on a missing/invalid fragment.
python3 /app/merge_mcp_config.py /tmp/config.yaml "${MCP_SERVERS_FILE:-/config/mcp_servers.yaml}"

# Plugin-dependent logging callbacks (e.g. `langfuse_otel` when the langfuse plugin is enabled).
# The renderer sets LITELLM_EXTRA_CALLBACKS only when the plugin is on; unset/empty is a no-op.
# Fail-open: a callback whose credentials are missing is skipped with a warning, never fatal.
python3 /app/add_callbacks.py /tmp/config.yaml "${LITELLM_EXTRA_CALLBACKS:-}"

exec litellm --config /tmp/config.yaml --host 0.0.0.0 --port 11435
