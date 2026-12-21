"""Prometheus and Grafana measure every model engine the same way, and name none of them.

Model performance comes from ops-controller's `ordo_engine_*` family (ordo/control/engine_metrics.py),
which reads each engine its own way (llama.cpp's /metrics, NInfer's request log) and labels it by
engine, model and device. The dashboard picks engines with an `$engine` variable, so a host with no
GPU, two GPUs or a plugin's engine needs no edit here. Before this, the GPU panels read the model
gateway (which counts prefix-cache hits as prompt work, 64% high on 2026-10-30) and the CPU panels
read llama.cpp, side by side as if comparable.
"""
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROM = yaml.safe_load((ROOT / "monitoring" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
DASH = json.loads((ROOT / "monitoring" / "grafana" / "dashboards" / "ordo-llm-gpu.json").read_text(encoding="utf-8"))


def _jobs():
    return {j["job_name"]: j for j in PROM["scrape_configs"]}


def _panels():
    return [p for p in DASH["panels"] if p["type"] != "row"]


def _exprs():
    return [t.get("expr", "") for p in _panels() for t in p.get("targets", [])]


def _engine_exprs():
    return [e for e in _exprs() if "ordo_engine_" in e]


def test_container_series_keep_their_own_service_label():
    """Without honor_labels the target's `service: ops-controller` replaced every container's name, so
    each container alert named ops-controller instead of the service that failed (2026-10-30)."""
    assert _jobs()["ops-controller"].get("honor_labels") is True


def test_no_engine_is_scraped_by_name():
    """Engines are read by ops-controller from the registry; a per-engine job is a list to keep in sync
    (and NInfer's target was down by design: its /metrics has no per-phase time, so ops-controller reads
    its request log instead)."""
    targets = [t for j in PROM["scrape_configs"] for c in j.get("static_configs", []) for t in c["targets"]]
    assert not [t for t in targets if t.startswith("inference-engine")]


def test_no_panel_names_an_engine():
    leaks = [e for e in _exprs() if "inference-engine" in e or "api_base=" in e or "llamacpp:" in e]
    assert not leaks, f"these panels hardcode an engine: {leaks}"


def test_every_engine_panel_follows_the_engine_variable():
    names = [v["name"] for v in DASH["templating"]["list"]]
    assert "engine" in names
    variable = next(v for v in DASH["templating"]["list"] if v["name"] == "engine")
    assert "ordo_engine_up" in variable["query"]["query"], "the engine list must come from the engines measured"
    assert '(?<value>' in variable["regex"] and '(?<text>' in variable["regex"]
    assert variable["regex"].index("engine=") < variable["regex"].index("(?<value>") < variable["regex"].index("model=")
    assert _engine_exprs()
    assert all('engine=~"$engine"' in e for e in _engine_exprs())


def test_prompt_work_excludes_cache_hits():
    computed = [e for e in _engine_exprs() if "prompt_tokens_" in e]
    assert computed and all("prompt_tokens_processed" in e for e in computed)


def test_speeds_are_measured_while_working_not_per_request():
    """A queued request is not a slow model: speeds divide tokens by the time spent on them."""
    assert any("output_tokens" in e and "output_seconds" in e for e in _engine_exprs())
    assert any("prompt_tokens_processed" in e and "prompt_seconds" in e for e in _engine_exprs())
    assert not [e for e in _exprs() if "litellm_llm_api_latency" in e or "latency_per_output_token" in e]


def test_measured_speeds_leave_a_gap_when_there_is_nothing_to_measure():
    """An idle engine divides 0 by 0, and an evicted one has no counters. Joining across that
    draws a speed nobody measured."""
    measured = [p for p in DASH["panels"] if p["type"] == "timeseries"
                and any("rate(ordo_engine_" in t["expr"] for t in p.get("targets", []))]
    assert measured
    assert not [p["title"] for p in measured if p["fieldConfig"]["defaults"]["custom"]["spanNulls"]]


def test_stat_tiles_show_only_their_value():
    """A background sparkline draws over the number the tile exists to show."""
    tiles = [p for p in DASH["panels"] if p["type"] == "stat"]
    assert tiles
    assert all(p["options"].get("graphMode") == "none" for p in tiles)


def test_the_dashboard_shows_why_requests_moved_to_a_fallback():
    assert any("litellm_deployment_successful_fallbacks_total" in e and "exception_class" in e for e in _exprs())


def test_panels_do_not_overlap():
    boxes = [(p["title"], p["gridPos"]) for p in DASH["panels"]]
    for i, (a_title, a) in enumerate(boxes):
        for b_title, b in boxes[i + 1:]:
            overlap = (a["x"] < b["x"] + b["w"] and b["x"] < a["x"] + a["w"]
                       and a["y"] < b["y"] + b["h"] and b["y"] < a["y"] + a["h"])
            assert not overlap, f"{a_title!r} overlaps {b_title!r}"


def test_the_embed_uid_is_stable():
    """The Ordo dashboard embeds /grafana/d/ordo-llm-gpu; renaming the uid breaks its Performance page."""
    assert DASH["uid"] == "ordo-llm-gpu"


def test_the_dashboard_shows_replies_cut_for_repetition():
    """A model can be fast and still loop: on 2026-12-16 a new local-chat model cut 53 of 3,897 long
    agent calls for repetition where the one before it cut none, and no panel showed it. The cut is
    Hermes's (its repetition guard logs it); the engine only sees a cancelled request."""
    cuts = [t for p in _panels() for t in p.get("targets", [])
            if "turned into a runaway repetition loop" in t.get("expr", "")]
    assert cuts and all(t["datasource"]["uid"] == "loki" for t in cuts)
    assert any("ordo_engine_requests_total" in e and "stop" in e for e in _engine_exprs())


def test_the_dashboard_shows_the_gpu_chat_swaps():
    """With a smart model, chat-switch swaps the GPU between the two chat models, and every swap is
    time no request is answered. On 2026-12-18 a bug swapped it 51 times in 30 minutes and no panel showed
    it. The swaps are chat-switch's log lines (services/gpu-gate/chat_switch.py), read from Loki."""
    swaps = [t for p in _panels() for t in p.get("targets", []) if "holds the GPU" in t.get("expr", "")]
    assert swaps and all(t["datasource"]["uid"] == "loki" for t in swaps)
    assert any("unwrap seconds" in t["expr"] for t in swaps), "no panel shows how long a swap takes"
    assert any("other GPU work is queued" in t.get("expr", "") for p in _panels() for t in p.get("targets", []))


def test_the_tiles_show_each_engine_as_it_is_now():
    """A tile that takes the last value in the time range keeps showing the speed of an engine that
    was stopped an hour ago. Each tile asks for one reading as of now, keeps a line for every engine,
    and names them by model, sorted, so the four tiles list the engines in the same order."""
    tiles = [p for p in DASH["panels"] if p["type"] == "stat"]
    for tile in tiles:
        target, = tile["targets"]
        assert target["instant"] and not target["range"], tile["title"]
        assert "ordo_engine_up" in target["expr"], f"{tile['title']} drops an engine that reports nothing"
        assert tile["transformations"] == [{"id": "sortBy", "options": {"sort": [{"field": "model"}]}}]


def test_engines_are_named_by_the_model_they_serve():
    """Container names (`{{engine}}`) tell the operator less than the model name every client uses."""
    legends = [t.get("legendFormat", "") for p in _panels() for t in p.get("targets", [])
               if "ordo_engine_" in t.get("expr", "")]
    assert not [legend for legend in legends if "{{engine}}" in legend]


def test_one_panel_shows_which_engine_is_loaded():
    timelines = [p for p in DASH["panels"] if p["type"] == "state-timeline"]
    assert len(timelines) == 1
    assert "ordo_engine_up" in timelines[0]["targets"][0]["expr"]
