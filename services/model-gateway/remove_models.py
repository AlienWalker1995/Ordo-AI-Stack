#!/usr/bin/env python3
"""Remove model entries from the templated LiteLLM proxy config, by model_name.

entrypoint.sh calls this for a model the render did not deploy (today: local-chat-smart, served only
when ordo.yaml sets `smart_model:`), so the gateway never lists a model it has no backend for. A name
the config does not hold is an error: the template and the entrypoint must agree on the names.

    remove_models.py <config.yaml> <model_name>...

Kept as a pure function + CLI (like merge_mcp_config.py) so the substrate tests run it without LiteLLM.
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml


def remove_models(config: dict, names: list[str]) -> dict:
    """`config` without the model_list entries named in `names`. Raises ValueError for an unknown name."""
    models = config.get("model_list") or []
    present = {entry.get("model_name") for entry in models}
    unknown = [name for name in names if name not in present]
    if unknown:
        raise ValueError(f"model_list has no entry named {unknown}")
    config["model_list"] = [entry for entry in models if entry.get("model_name") not in names]
    return config


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("usage: remove_models.py <config.yaml> <model_name>...", file=sys.stderr)
        return 2
    path = Path(argv[1])
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    try:
        remove_models(config, argv[2:])
    except ValueError as e:
        print(f"remove_models: {e}", file=sys.stderr)
        return 2
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
