"""LiteLLM custom callback: strip Anthropic `thinking` before the Qwen backend.

Wired in `litellm_config.yaml` as:
    litellm_settings:
      callbacks: ["reasoning_effort_gate.reasoning_effort_gate_instance"]

Why: Claude Code (and other Anthropic-API clients) send a `thinking` budget on
/v1/messages. For a non-Claude target model LiteLLM's Anthropic adapter translates
that budget into an OpenAI-style `reasoning_effort` ("high"/"medium"/"low"/
"minimal"). A GPU chat template accepts only some of those (each model's catalog
`gateway: {reasoning_efforts: [...]}` lists them; Qwen4 none/low/medium/high), and any
other value raises a Jinja `raise_exception` and 400s the whole request.

`additional_drop_params: [reasoning_effort]` does NOT fix it: that filter runs in
the OpenAI provider's get_optional_params, but the adapter re-injects
reasoning_effort into the request AFTER that filter, so the value survives to the
backend. The `async_pre_request_hook` runs earlier — inside the Anthropic
/v1/messages handler, before the thinking->reasoning_effort translation — and its
return value replaces the request kwargs. Nulling `thinking` there means the
adapter has nothing to translate, so no reasoning_effort is ever sent. The backend
then uses its own default reasoning effort.

This hook only fires on the Anthropic /v1/messages path, so OpenAI-compatible
clients (which send no `thinking` param) are unaffected.
"""
from __future__ import annotations

import logging
import os

from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger("reasoning_effort_gate")


class ReasoningEffortGate(CustomLogger):
    """LiteLLM CustomLogger: drops the Anthropic `thinking` param (and any
    pre-translated `reasoning_effort`) before the request reaches the Qwen
    backend, so the chat template never sees an effort value it rejects."""

    async def async_pre_request_hook(
        self, model: str, messages: list, kwargs: dict
    ) -> dict | None:
        if not isinstance(kwargs, dict):
            return None
        # Null out `thinking` so the adapter's thinking->reasoning_effort
        # translation has nothing to act on. The handler pops this key after the
        # hook, so None overrides the request's original thinking budget and the
        # adapter (which only translates a non-None thinking) sends no
        # reasoning_effort at all.
        kwargs["thinking"] = None
        # Belt and braces: drop a reasoning_effort that an earlier stage already
        # injected, in case a future LiteLLM version translates before the hook.
        kwargs.pop("reasoning_effort", None)
        # Strip tool types the local backends cannot execute. Claude Code offers
        # built-in tools such as `web_search_preview` (and `computer_use`); NInfer
        # 400s on them ("requires a non-function output contract that NInfer does
        # not provide") and llama.cpp 500s ("Unsupported tool type"), so a request
        # carrying one would fail on BOTH the GPU model and the CPU fallback. The
        # local Qwen models only understand `function` tools, so keeping just those
        # makes the request valid for both backends. A dropped built-in tool is a
        # no-op here anyway (there is no real Claude upstream to execute it).
        tools = kwargs.get("tools")
        if isinstance(tools, list):
            kept = [
                t for t in tools
                if isinstance(t, dict) and t.get("type", "function") == "function"
            ]
            if len(kept) != len(tools):
                kwargs["tools"] = kept
        return kwargs

    async def async_pre_call_hook(self, user_api_key_dict, cache, data: dict, call_type):
        """Every proxy route: keep a client's reasoning_effort for a GPU chat alias only when that alias's
        model's template accepts it (EFFORT_LISTS). The caller owns the effort; a value the template
        refuses would 400 the request, so it is dropped and the model's default applies. The CPU fallback
        entries drop reasoning_effort on their own."""
        if isinstance(data, dict):
            accepted = accepted_efforts(str(data.get("model", "")))
            if accepted is not None:
                filter_reasoning_effort(data, accepted)
        return data


# The GPU chat aliases (litellm_config.yaml) and the rendered list of the efforts each one's model accepts
# (the catalog's `gateway: {reasoning_efforts: [...]}`, comma-separated): the resident GPU chat model's,
# and the smart chat model's (`smart_model:`).
EFFORT_LISTS = {
    "local-chat": "GATEWAY_GPU_REASONING_EFFORTS",
    "local-chat-fast": "GATEWAY_GPU_REASONING_EFFORTS",
    "local-chat-gpu": "GATEWAY_GPU_REASONING_EFFORTS",
    "local-chat-smart": "GATEWAY_SMART_REASONING_EFFORTS",
}


def accepted_efforts(model: str) -> frozenset[str] | None:
    """The reasoning_effort values `model`'s chat template accepts, or None when `model` is not a GPU chat
    alias. Empty when the model lists none: then entrypoint.sh drops reasoning_effort for it outright. The
    resident GPU deployment's pin name (entrypoint.sh exports it as GPU_MODEL_NAME, derived from the weights
    file) is that deployment too, so it reads the GPU list."""
    variable = EFFORT_LISTS.get(model)
    if variable is None and model and model == os.environ.get("GPU_MODEL_NAME"):
        variable = "GATEWAY_GPU_REASONING_EFFORTS"
    if variable is None:
        return None
    raw = os.environ.get(variable, "")
    return frozenset(value.strip() for value in raw.split(",") if value.strip())


def filter_reasoning_effort(data: dict, accepted: frozenset[str]) -> None:
    """Drop data's reasoning_effort when its value is outside `accepted`."""
    if "reasoning_effort" not in data:
        return
    effort = data["reasoning_effort"]
    if effort not in accepted:
        logger.info("dropping reasoning_effort %r for %s: the model accepts %s",
                    effort, data.get("model"), sorted(accepted) or "none")
        del data["reasoning_effort"]


# Module-level singleton, referenced from litellm_config.yaml (litellm_settings.callbacks).
reasoning_effort_gate_instance = ReasoningEffortGate()
