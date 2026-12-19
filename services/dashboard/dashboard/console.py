"""Pure builders for the dashboard's Overview, Services and Models pages.

Every function here takes plain dicts in the shapes the live sources return (control-plane
/status, /services and /registry/models; the dashboard's own hardware stats and throughput
store; ComfyUI's /history; llama-server's /v1/models) and returns what a page
renders. No I/O: routes_console.py fetches, these decide. That split is what lets the rules
that matter (a render borrowing the GPU is not an outage, a finished job is not a failure, an
in-use model file cannot be deleted) be tested without a running stack.
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping
from pathlib import PurePosixPath
from urllib.parse import urlsplit

# Services the control plane refuses to cycle because they serve the request itself. Mirrors
# ordo.control.broker.DockerBackend.SELF_REFERENTIAL (a repo test keeps the two equal); the dashboard
# only uses it to hide buttons that would always be refused.
NOT_CONTROLLABLE = frozenset({"agent", "ops-controller"})

# Audit actions that only read state. They are most of the log (Hermes polls) and none of them
# is something a person would want in an activity feed.
_READ_ONLY_ACTIONS = frozenset({
    "containers.list", "container.logs", "diagnostics.dstate", "logs", "project.logs",
})
# GPU lease calls. The lease history already shows each lease once; its request, heartbeat and
# release calls would repeat it several times over.
_LEASE_ACTIONS = frozenset({"lease.request", "lease.heartbeat", "lease.release"})

_AUDIT_TITLES = {
    "restart": "Restarted {target}",
    "container.restart": "Restarted {target}",
    "start": "Started {target}",
    "stop": "Stopped {target}",
    "recreate": "Recreated {target}",
    "env_set": "Changed {target}",
    "model_config": "Switched model to {target}",
    "model_switch": "Switched model to {target}",
    "pull": "Pulled image {target}",
    "comfyui_pip_install": "Installed requirements for {target}",
    "model_delete": "Deleted model file {target}",
    "plugin.enable": "Enabled {target}",
    "plugin.disable": "Disabled {target}",
    "compose.up": "Compose up {target}",
    "compose.down": "Compose down {target}",
    "compose.restart": "Compose restart {target}",
    "models.download": "Started download of {target}",
}
# How a call that did not succeed reads, by the audit record's `result`.
_AUDIT_OUTCOME_SUFFIX = {"refused": " (refused)", "error": " (failed)"}

_MEDIA_BY_SUFFIX = {
    **dict.fromkeys((".png", ".jpg", ".jpeg", ".webp"), "image"),
    **dict.fromkeys((".mp4", ".webm", ".mov", ".gif", ".mkv"), "video"),
    **dict.fromkeys((".mp3", ".wav", ".flac", ".ogg", ".m4a"), "audio"),
    **dict.fromkeys((".glb", ".obj", ".ply", ".stl"), "3d"),
}

_DISK_WARN_PCT = 80
_DISK_CRITICAL_PCT = 90
_RAM_WARN_PCT = 90
# A rejected GPU job is an event, not a standing condition: it asks for attention for this long
# after the rejection, then lives on only in the Activity timeline. "Up to": the control plane's
# /jobs/history serves its newest 100 jobs, so on a busy day a rejection can scroll out sooner.
REJECTION_ALERT_WINDOW_S = 24 * 3600


# The model-gateway alias every consumer calls for chat (the core chat engine serves it).
CHAT_MODEL = "local-chat"


# ---------------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------------

def short_gpu_name(name: str) -> str:
    """'NVIDIA GeForce RTX 5090' -> 'RTX 5090'. Vendor boilerplate says nothing on a card."""
    return re.sub(r"^(NVIDIA\s+)?(GeForce\s+)?", "", name or "").strip() or (name or "")


def lease_label(job_id: str, names: Mapping[str, str] | None = None) -> str:
    """A gate's lease is named after the service it guards ('gate-comfyui' -> 'comfyui'), shown
    by that service's card name when `names` (service -> card name, `service_names`) has one."""
    service = job_id[len("gate-"):] if job_id.startswith("gate-") else job_id
    return (names or {}).get(service, service)


def service_names(cards: list[dict]) -> dict[str, str]:
    """service -> the name its dashboard card shows, from the catalog cards plugins declare."""
    return {str(c.get("ops_service") or c.get("id")): str(c["name"])
            for c in cards or [] if c.get("name") and (c.get("ops_service") or c.get("id"))}


def _exit_code(status: str) -> int | None:
    m = re.search(r"\((\d+)\)", status or "")
    return int(m.group(1)) if m else None


def classify_container(state: str | None, health: str | None, status: str | None) -> str:
    """One verdict per container: up, starting, unhealthy, done, failed or stopped.

    'done' is exit 0: a one-shot job that finished, which must never read as a failure. 137 and
    143 are SIGKILL and SIGTERM, i.e. someone or something stopped it (an eviction included),
    which is 'stopped', not a crash.
    """
    if state == "running":
        if health == "unhealthy":
            return "unhealthy"
        if health == "starting":
            return "starting"
        return "up"
    if state == "restarting":
        return "failed"
    if state == "exited":
        code = _exit_code(status or "")
        if code == 0:
            return "done"
        if code in (137, 143):
            return "stopped"
        return "failed"
    return "stopped"


def uptime_from_status(status: str | None) -> str | None:
    m = re.match(r"^Up (.+?)(?: \(.*\))?$", status or "")
    return m.group(1) if m else None


def actions_for(verdict: str) -> list[str]:
    if verdict in ("up", "starting", "unhealthy"):
        return ["restart", "stop"]
    return ["start"]


def _verdict(row: dict | None) -> str:
    if not row:
        return "stopped"
    return classify_container(row.get("state"), row.get("health"), row.get("status"))


# ---------------------------------------------------------------------------------------------
# GPUs and the model engines
# ---------------------------------------------------------------------------------------------

def _slotted(status_gpu: dict | None) -> set[str]:
    """The residents that have a slot on the card: loaded, or evicted for a lease and due back."""
    status_gpu = status_gpu or {}
    return set(status_gpu.get("idle_cached") or {}) | set(status_gpu.get("evicted_residents") or {})


def _slot_holders(registry: dict | None, status_gpu: dict | None) -> list[str]:
    """The registry's GPU chat models that have a slot on the card now."""
    slotted = _slotted(status_gpu)
    return [model_id for model_id, entry in (registry or {}).items()
            if entry.get("kind") == "chat" and entry.get("device") == "gpu" and entry.get("service") in slotted]


def _resident_services(status_gpu: dict | None) -> set[str]:
    """The GPU residents the scheduler knows: loaded (idle_cached) or stopped for a lease (evicted)."""
    status_gpu = status_gpu or {}
    return set(status_gpu.get("idle_cached") or {}) | set(status_gpu.get("evicted_residents") or {})


def gpu_cards(hardware_gpus: list[dict], registry: dict, status_gpu: dict | None,
              names: Mapping[str, str] | None = None) -> list[dict]:
    """One card per GPU, biggest first: the models that live on it, and who has borrowed it now.

    A card can be borrowed when a scheduled resident lives on it; leases in /status `running` are
    the borrowers. Tenants are the registry's model ids, so any engine a plugin adds is listed.
    """
    residents = _resident_services(status_gpu)
    borrowable = {e.get("gpu_uuid") for e in (registry or {}).values() if e.get("service") in residents}
    borrowers = [lease_label(j.get("id", ""), names) for j in (status_gpu or {}).get("running", [])]
    cards = []
    for gpu in hardware_gpus or []:
        uuid = gpu.get("uuid")
        tenants = sorted(model_id for model_id, e in (registry or {}).items() if e.get("gpu_uuid") == uuid)
        cards.append({
            "uuid": uuid,
            "name": short_gpu_name(gpu.get("name", "")),
            "vram_used_gb": gpu.get("vram_used_gb"),
            "vram_total_gb": gpu.get("vram_total_gb"),
            "util_pct": gpu.get("utilization_pct"),
            "temp_c": gpu.get("temp_c"),
            "tenants": tenants,
            "borrowed_by": borrowers if uuid and uuid in borrowable else [],
        })
    cards.sort(key=lambda c: -(c.get("vram_total_gb") or 0))
    return cards


# What a model engine is doing, from its container and the scheduler.
#   serving   running and answering
#   starting  running, its health check not passed yet
#   lent      stopped on purpose: a GPU lease borrowed its card
#   stopped   not running, and nothing says it should be
#   down      crashed, restarting or unhealthy
_ENGINE_STATE = {"up": "serving", "starting": "starting", "unhealthy": "down", "failed": "down",
                 "done": "stopped", "stopped": "stopped"}

# The order engines are listed in: what people talk to first.
_KIND_ORDER = {"chat": 0, "embedding": 1, "image": 2, "stt": 3, "tts": 4}


def model_engines(registry: dict, containers_by_id: dict, status_gpu: dict | None,
                  rates: dict[str, dict] | None, names: Mapping[str, str] | None = None) -> list[dict]:
    """Every engine the registry lists, with its state and, where it is measured, its speed.

    `rates` is engine (service) -> the ordo_engine_* figures the dashboard reads from Prometheus
    (routes_console._engine_rates); None when they could not be read. An engine that stands in for
    another (`fallback_for`) is marked `standing_in` while the one it covers is not serving.

    A GPU engine stopped to make room is `lent` when other work has the card (it is evicted for a
    lease), and `swapped` when another chat model of the registry has its slot on the card (the
    scheduler lists it in `displaced_residents`; that is a resident swap, not a lease): nothing
    stands in for a swapped model, its requests wait for the swap back.
    """
    evicted = set((status_gpu or {}).get("evicted_residents") or {})
    running = (status_gpu or {}).get("running", [])
    borrowers = [lease_label(j.get("id", ""), names) for j in running]
    displaced = set((status_gpu or {}).get("displaced_residents") or [])
    chat_holders = _slot_holders(registry, status_gpu)
    engines = []
    for model_id, entry in (registry or {}).items():
        service = entry.get("service", "")
        if service in displaced:
            state = "swapped"
            reason = f"GPU with {', '.join(chat_holders)}" if chat_holders else "GPU with another chat model"
        elif service in evicted:
            state = "lent"
            reason = f"GPU lent to {', '.join(borrowers)}" if borrowers else "GPU lent for a lease"
        else:
            state = _ENGINE_STATE.get(_verdict(containers_by_id.get(service)), "stopped")
            reason = ""
        measured = ((entry.get("metrics") or {}).get("format") or "none") != "none"
        engines.append({
            "model": model_id,
            "engine": service,
            "kind": entry.get("kind"),
            "device": entry.get("device"),
            "file": (entry.get("source") or {}).get("file"),
            "ctx": (entry.get("config") or {}).get("ctx"),
            "fallback_for": entry.get("fallback_for"),
            "state": state,
            "reason": reason,
            "measured": measured,
            "speeds": (rates or {}).get(service) if measured and rates is not None else None,
        })
    answering = {e["model"] for e in engines if e["state"] in ("serving", "swapped")}
    for e in engines:
        e["standing_in"] = bool(e["fallback_for"]) and e["state"] == "serving" and e["fallback_for"] not in answering
    engines.sort(key=lambda e: (_KIND_ORDER.get(e["kind"], 9), bool(e["fallback_for"]), e["model"]))
    return engines


def chat_summary(engines: list[dict], status_gpu: dict | None) -> dict:
    """Who answers `local-chat`, the model every consumer calls, right now: its own engine, an
    engine standing in for it, its own engine still starting (after a restart or a model switch:
    nobody answers yet, but nothing is wrong), another chat model that has the GPU for now
    (`swapped`: local-chat's next request swaps it back), or nobody. `model` is the engine record
    answering, the one starting, the chat model on the GPU, or None."""
    if status_gpu is None:
        return {"state": "unknown", "model": None, "reason": "The control plane did not answer"}
    primary = next((e for e in engines if e["model"] == CHAT_MODEL), None)
    if primary and primary["state"] == "serving":
        return {"state": "primary", "model": primary, "reason": ""}
    if primary and primary["state"] == "swapped":
        holder = next((e for e in engines if e["kind"] == "chat" and e["device"] == "gpu"
                       and e["engine"] in _slotted(status_gpu)), None)
        return {"state": "swapped", "model": holder,
                "reason": f"{CHAT_MODEL} takes the GPU back on its next request"}
    reason = (primary or {}).get("reason") or f"{CHAT_MODEL} is not serving"
    stand_in = next((e for e in engines if e["standing_in"] and e["fallback_for"] == CHAT_MODEL), None)
    if stand_in:
        return {"state": "fallback", "model": stand_in, "reason": reason}
    if primary and primary["state"] == "starting":
        return {"state": "starting", "model": primary, "reason": (primary.get("reason") or "")}
    return {"state": "none", "model": None, "reason": reason}


# ---------------------------------------------------------------------------------------------
# attention
# ---------------------------------------------------------------------------------------------

def build_attention(cards: list[dict], containers_by_id: dict, hardware: dict,
                    status_gpu: dict | None, host_rows: list[dict] | None = None,
                    leases: list[dict] | None = None, now: float | None = None) -> list[dict]:
    """What needs a person, most severe first. Finished jobs and stopped services are not
    problems; a failing health probe, an unhealthy or crashed container, a nearly full disk and
    a rejected GPU job are. A chat model stopped on purpose — evicted so a render can borrow its
    GPU, or swapped out for another chat model that holds its slot — is not answering by failure,
    so its failing probe is not a problem either. `host_rows` are the Services table's
    rows outside the ordo project: a crashed one is critical and an unhealthy one a warning,
    each naming its project; stopping or finishing one is a choice, not a problem.

    Every item carries a stable `id` naming the condition, so a person can dismiss it until the
    condition clears (split_dismissed). `leases` is the control plane's lease history: a job it
    rejected is listed for REJECTION_ALERT_WINDOW_S after the rejection.

    The failing probe of an `external` card (a service outside the stack, from the operator's
    `extra_service_catalogs`) is a warning: the stack does not run that service."""
    items: list[dict] = []
    # A resident stopped on purpose reads quiet in both ways it can be stopped: evicted for a
    # lease, or displaced because another chat model holds its slot on the card.
    gpu_status = status_gpu or {}
    away = set(gpu_status.get("evicted_residents") or {}) | set(gpu_status.get("displaced_residents") or [])
    for card in cards or []:
        if card.get("ok") is False and (card.get("ops_service") or card.get("id")) not in away:
            items.append({"id": f"probe-down:{card.get('id')}",
                          "severity": "warning" if card.get("external") else "critical",
                          "title": f"{card.get('name')} is not responding",
                          "detail": card.get("error") or "", "service": card.get("id")})
    for sid, row in sorted((containers_by_id or {}).items()):
        verdict = _verdict(row)
        if verdict == "unhealthy":
            items.append({"id": f"unhealthy:{sid}", "severity": "critical", "title": f"{sid} is unhealthy",
                          "detail": row.get("status", ""), "service": sid})
        elif verdict == "failed":
            items.append({"id": f"failed:{sid}", "severity": "critical", "title": f"{sid} exited with an error",
                          "detail": row.get("status", ""), "service": sid})
    for row in sorted(host_rows or [], key=lambda r: str(r.get("name") or "").lower()):
        verdict = row.get("verdict")
        if verdict not in ("failed", "unhealthy"):
            continue
        detail = f"{row.get('project') or 'no project'}: {row.get('status') or ''}"
        if verdict == "failed":
            items.append({"id": f"host-failed:{row.get('name')}", "severity": "critical",
                          "title": f"{row.get('name')} exited with an error",
                          "detail": detail, "service": row.get("name")})
        else:
            items.append({"id": f"host-unhealthy:{row.get('name')}", "severity": "warning",
                          "title": f"{row.get('name')} is unhealthy",
                          "detail": detail, "service": row.get("name")})
    disk = (hardware or {}).get("disk_pct")
    if isinstance(disk, int | float) and disk >= _DISK_WARN_PCT:
        detail = ""
        if hardware.get("disk_used_gb") is not None and hardware.get("disk_total_gb") is not None:
            detail = f"{hardware['disk_used_gb']:,.1f} of {hardware['disk_total_gb']:,.1f} GB"
        severity = "critical" if disk >= _DISK_CRITICAL_PCT else "warning"
        # The severity is part of the id: dismissing the warning must not hide the escalation.
        items.append({"id": f"disk:{severity}", "severity": severity,
                      "title": f"Disk {round(disk)}% full", "detail": detail, "service": None})
    ram = (hardware or {}).get("ram_pct")
    if isinstance(ram, int | float) and ram >= _RAM_WARN_PCT:
        items.append({"id": "memory", "severity": "warning", "title": f"Memory {round(ram)}% used", "detail": "",
                      "service": None})
    # A job is rejected only when it asks for more VRAM than the card has
    # (ordo/control/scheduler.py). The history stamps the rejection, so an old one ages out
    # instead of standing in the list for the life of the scheduler's snapshot.
    now = time.time() if now is None else now
    for lease in leases or []:
        ended = lease.get("ended")
        if lease.get("outcome") != "rejected" or not isinstance(ended, int | float):
            continue
        if now - ended > REJECTION_ALERT_WINDOW_S:
            continue
        job_id = lease.get("id", "")
        items.append({"id": f"gpu-rejected:{job_id}:{int(ended)}", "severity": "warning",
                      "title": f"GPU job {job_id} was rejected",
                      "detail": "it needs more VRAM than the GPU has", "service": None})
    items.sort(key=lambda i: 0 if i["severity"] == "critical" else 1)
    return items


def split_dismissed(items: list[dict], dismissed: dict) -> tuple[list[dict], list[dict]]:
    """(still shown, dismissed) for the attention items: a dismissed item stays out of the list
    and the status line until its condition clears (prune_dismissals forgets it then)."""
    shown = [i for i in items if i["id"] not in dismissed]
    hidden = [i for i in items if i["id"] in dismissed]
    return shown, hidden


# The source each attention id's condition is read from, by the id's prefix. A dismissal is
# forgotten only when its own source was read and no longer reports the condition.
ATTENTION_SOURCES = {
    "probe-down": "cards", "failed": "services", "unhealthy": "services",
    "host-failed": "host", "host-unhealthy": "host",
    "disk": "disk", "memory": "memory", "gpu-rejected": "history",
}


def prune_dismissals(dismissed: dict, items: list[dict], read: set[str]) -> dict:
    """Keep only the dismissals whose condition still holds. Forgetting the rest is what makes a
    dismissal last "until it clears": if the same container fails again later, it is listed again.

    `read` names the sources (ATTENTION_SOURCES values) this poll actually read. A condition whose
    source failed is not seen this poll, which is not the same as cleared, so its dismissal is
    kept; so is one whose id has no known source."""
    current = {i["id"] for i in items}
    return {k: v for k, v in dismissed.items()
            if k in current or ATTENTION_SOURCES.get(k.split(":", 1)[0]) not in read}


def drift(doctor: dict | None) -> dict:
    """ops-controller's GET /doctor as the Overview's Drift callout: the checks `ordo doctor` would
    flag. `available` is False when the control plane did not answer, so an unanswered check never
    reads as "no drift"."""
    if not isinstance(doctor, dict):
        return {"available": False, "findings": []}
    findings = [{"check": str(check.get("check") or ""), "detail": str(check.get("detail") or "")}
                for check in doctor.get("checks") or [] if isinstance(check, dict) and check.get("ok") is False]
    return {"available": True, "findings": findings}


# ---------------------------------------------------------------------------------------------
# renders, media, activity
# ---------------------------------------------------------------------------------------------

def _media_kind(filename: str) -> str:
    return _MEDIA_BY_SUFFIX.get(PurePosixPath(filename or "").suffix.lower(), "file")


def summarise_renders(history: dict, limit: int) -> list[dict]:
    """ComfyUI /history as a newest-first list: when, whether it worked, what it made."""
    renders = []
    for prompt_id, item in (history or {}).items():
        status = item.get("status") or {}
        stamps = [m[1].get("timestamp") for m in status.get("messages", [])
                  if isinstance(m, list) and len(m) > 1 and isinstance(m[1], dict) and m[1].get("timestamp")]
        outputs = []
        for node in (item.get("outputs") or {}).values():
            for files in node.values():
                if not isinstance(files, list):
                    continue
                for f in files:
                    if isinstance(f, dict) and f.get("filename"):
                        outputs.append({"filename": f["filename"], "subfolder": f.get("subfolder", ""),
                                        "type": f.get("type", "output"), "media": _media_kind(f["filename"])})
        renders.append({
            "prompt_id": prompt_id,
            "ok": status.get("status_str") == "success",
            "ts": max(stamps) / 1000.0 if stamps else None,
            "kind": outputs[0]["media"] if outputs else "unknown",
            "outputs": outputs,
        })
    renders.sort(key=lambda r: r["ts"] or 0, reverse=True)
    return renders[:limit]


def merge_activity(leases: list[dict], audit: list[dict], renders: list[dict], limit: int,
                   names: Mapping[str, str] | None = None) -> list[dict]:
    """Renders, GPU leases and operator actions in one newest-first feed.

    Every item carries the same keys; the lease fields (holder, started, ended, duration_s,
    evicted) are null/empty on non-lease items. Gate leases are kept: the render they admitted
    stands beside them as its own item, and the lease says who held the GPU, for how long, and
    which residents were stopped while it ran (the broker records the evicted residents on the
    lease as it starts; an older record without them reads as none), by their card names.
    Read-only audit entries are dropped.
    """
    items: list[dict] = []
    for r in renders or []:
        if r.get("ts") is None:
            continue
        title = f"Render finished · {r['kind']}" if r.get("ok") else "Render failed"
        items.append({"ts": r["ts"], "kind": "render", "title": title,
                      "severity": "ok" if r.get("ok") else "critical",
                      "holder": None, "started": None, "ended": None, "duration_s": None,
                      "evicted": []})
    for lease in leases or []:
        job_id = lease.get("id", "")
        ts = lease.get("ended") or lease.get("started")
        if ts is None:
            continue
        holder = lease_label(job_id, names)
        started, ended = lease.get("started"), lease.get("ended")
        duration = round(ended - started) if isinstance(started, int | float) \
            and isinstance(ended, int | float) and ended >= started else None
        outcome = lease.get("outcome", "")
        if job_id.startswith("gate-"):
            title = f"GPU lent to {holder}" + (" (rejected)" if outcome == "rejected" else "")
        else:
            title = f"GPU lease {holder} {outcome}".strip()
        items.append({"ts": float(ts), "kind": "gpu", "title": title,
                      "severity": "ok" if outcome == "completed" else "warning",
                      "holder": holder, "started": started, "ended": ended, "duration_s": duration,
                      "evicted": [lease_label(s, names) for s in lease.get("evicted") or []]})
    for entry in audit or []:
        action = entry.get("action", "")
        if action in _READ_ONLY_ACTIONS or action in _LEASE_ACTIONS or entry.get("ts") is None:
            continue
        target = entry.get("target") or ""
        title = _AUDIT_TITLES.get(action, "{action} {target}").format(action=action, target=target).strip()
        ok = entry.get("result") in ("ok", None)
        if not ok:
            title += _AUDIT_OUTCOME_SUFFIX.get(entry.get("result"), " (failed)")
        elif entry.get("dry_run"):
            title += " (dry run)"
        items.append({"ts": float(entry["ts"]), "kind": "action", "title": title,
                      "severity": "info" if ok else "warning",
                      "holder": None, "started": None, "ended": None, "duration_s": None,
                      "evicted": []})
    items.sort(key=lambda i: i["ts"], reverse=True)
    return items[:limit]


# ---------------------------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------------------------

# The model files the GPU chat service can load: llama.cpp GGUFs and NInfer artifacts. One list, so the
# disk scan, the gateway pin alias and the delete guard agree.
CHAT_MODEL_SUFFIXES = (".gguf", ".ninfer")


def served_file(v1_models: dict | None) -> str | None:
    """The file the GPU chat server actually loaded, from its /v1/models: llama.cpp's id is the model
    path, NInfer's is the artifact file (its --model-id, run-ninfer-serve.sh)."""
    data = (v1_models or {}).get("data") or []
    if not data or not data[0].get("id"):
        return None
    return PurePosixPath(str(data[0]["id"])).name


def in_use_files(served: dict, model_config: dict) -> set[str]:
    """Every model file a server depends on: what each server has loaded now, plus every file the
    current render loads (ops-controller /model-config `model_files`: the chat model and its
    projector, the CPU fallback's model, the embedding model). The render matters because a
    stopped, evicted or restarting server reports nothing loaded, and loads the render's file
    when it comes back."""
    used = {f for f in (served or {}).values() if f}
    for entry in (model_config or {}).get("model_files") or []:
        if entry.get("file"):
            used.add(entry["file"])
    if (model_config or {}).get("active_file"):
        used.add(model_config["active_file"])
    return used


def model_files(model_config: dict, served: dict, disk_files: list[dict]) -> dict:
    """The Models page's catalog and files. What each engine runs is the registry's engines list
    (model_engines), the same one the Overview shows; this adds what only this page needs: which
    catalog model is active, which catalog models are downloaded, and which files any engine uses."""
    on_disk = {f.get("name") for f in disk_files or []}
    used = in_use_files(served, model_config)
    active_id = (model_config or {}).get("active_model")
    return {
        "active_model": active_id,
        "catalog": [
            {"id": m.get("id"), "tier": m.get("tier"), "vram_gb": m.get("vram_gb"),
             "file": m.get("file"), "installed": m.get("file") in on_disk,
             "active": m.get("id") == active_id}
            for m in (model_config or {}).get("available", [])
        ],
        "files": [{"name": f.get("name"), "size": f.get("size"), "in_use": f.get("name") in used}
                  for f in disk_files or []],
    }


# ---------------------------------------------------------------------------------------------
# services table
# ---------------------------------------------------------------------------------------------

# ordo/render/config.py ORDO_PROJECT: the compose project the stack runs as (a test holds them equal).
ORDO_PROJECT = "ordo"
# The verdicts a managed-project restart is offered for: ops-controller restarts a container that
# runs; starting a stopped one is a lifecycle verb its managed-project routes do not have yet.
_RESTARTABLE = frozenset({"up", "starting", "unhealthy"})


def _table_row(*, row_id: str, name: str, project: str | None, container: str | None, compose: str | None,
               card_id: str | None, verdict: str, status: str | None, open_url: str | None, error: str | None,
               lent: bool, actions: list[str], control: str, reason: str | None = None) -> dict:
    """One Services row. `control` says which routes act on it: "ordo" (the lifecycle routes),
    "managed" (a managed project's logs and restart), "host" (only the host can cycle it), "link"
    (a probe-only card), "group" (a row standing for several containers, with no controls of its
    own) or "none" (read-only, `reason` says why).

    `parent` is the id of the row a container is listed under (_nest_groups), and `group_verdict`
    the worst state across a row and the rows listed under it; both None for a row not in a group."""
    return {
        "id": row_id, "name": name, "project": project, "container": container, "compose": compose,
        "card_id": card_id, "verdict": verdict, "uptime": uptime_from_status(status), "status": status,
        "open_url": open_url, "error": error, "lent": lent, "actions": actions, "control": control,
        "reason": reason, "parent": None, "group_verdict": None,
    }


def _ordo_row(compose: str | None, name: str, container: dict | None, open_url=None, error=None,
              card_id: str | None = None, probe_ok: bool | None = None, lent: bool = False,
              control_plane_up: bool = True) -> dict:
    if compose is None:
        # A probe-only card: a link and a health check, not one container, so its state is the
        # probe's and it offers no lifecycle controls.
        verdict = {True: "up", False: "unhealthy"}.get(probe_ok, "unknown")
        control = "link"
    elif not control_plane_up:
        # No container list to read: its state is unknown, not stopped, and a Start offered on a
        # guess could put a second copy of a running service on the stack.
        verdict = "unknown"
        control = "host" if compose in NOT_CONTROLLABLE else "ordo"
    else:
        verdict = _verdict(container)
        if verdict == "up" and error:
            verdict = "unhealthy"  # the container runs but its HTTP probe fails
        control = "host" if compose in NOT_CONTROLLABLE else "ordo"
    # A resident stopped on purpose must not be started from here: evicted for a lease, that would
    # put a second tenant on the leased card; displaced, the control plane refuses the start while
    # another chat model holds the slot. It comes back when the lease is released, or on the next
    # request that swaps it back.
    actions = actions_for(verdict) if control == "ordo" and not lent and verdict != "unknown" else []
    return _table_row(
        row_id=f"ordo:{compose}" if compose else f"link:{card_id}", name=name, project=ORDO_PROJECT,
        container=(container or {}).get("name"), compose=compose, card_id=card_id, verdict=verdict,
        status=(container or {}).get("status"), open_url=open_url, error=error, lent=lent, actions=actions,
        control=control,
    )


def _foreign_row(project: str | None, name: str, host_row: dict | None, managed_row: dict | None,
                 managed_projects: set[str] | None) -> dict:
    """A container outside the ordo project, named by its container name (unique on the host). A
    managed project's own row (state plus docker's Status text) wins over the host-wide list's,
    whose `status` is docker's State."""
    if managed_row:
        state, health, status = managed_row.get("state"), managed_row.get("health"), managed_row.get("status")
    else:
        state, health, status = host_row.get("status"), host_row.get("health"), host_row.get("status_text")
    verdict = classify_container(state, health, status)
    actions: list[str] = []
    reason = None
    if not project:
        control, reason = "none", "not started by compose, so no managed project can include it"
    elif managed_projects is None:
        control, reason = "none", "the control plane did not say which projects it manages"
    elif project in managed_projects:
        control = "managed"
        actions = ["restart"] if verdict in _RESTARTABLE else []
    else:
        control, reason = "none", f"add {project} to managed_projects in ordo.yaml"
    return _table_row(
        row_id=f"host:{name}", name=name, project=project, container=name, compose=None,
        card_id=None, verdict=verdict, status=status, open_url=None, error=None, lent=False,
        actions=actions, control=control, reason=reason,
    )


def _card_container(card: dict, containers_by_id: dict) -> str | None:
    """The compose service a card controls: its declared ops_service; else the container it declares
    it runs in (`runs_in`); else a container with the card's own id, which is unambiguous; else none,
    and the card is probe-only."""
    if card.get("ops_service"):
        return card["ops_service"]
    if card.get("runs_in"):
        return card["runs_in"]
    if card.get("id") in containers_by_id:
        return card["id"]
    return None


# Worst first: the state a group shows is the worst of its containers'. A finished one-shot job is
# no problem, and a resident lent to a render is away on purpose, so neither darkens its group.
_GROUP_VERDICT_RANK = ("failed", "unhealthy", "starting", "stopped", "unknown", "up", "done")


def _group_verdict(rows: list[dict]) -> str:
    verdicts = ["up" if row["lent"] else row["verdict"] for row in rows]
    return min(verdicts, key=lambda v: _GROUP_VERDICT_RANK.index(v) if v in _GROUP_VERDICT_RANK else 4)


def _nest_groups(rows: list[dict], groups: list[dict], cards: list[dict]) -> list[dict]:
    """List each group's containers under one row: the group's dashboard card when exactly one card
    stands for it (a card whose `plugin`, or for a core card its id, is the group's id), else a row
    of its own named after the group. The listed rows stay in the table with `parent` set, so
    everything that reads one container (counts, action confirmation) still finds it; the main
    row's `group_verdict` carries the worst state, so a failed part is never hidden."""
    owner_of_card = {card.get("id"): card.get("plugin") or card.get("id") for card in cards or []}
    by_compose = {row["compose"]: row for row in rows if row["compose"]}
    out = list(rows)
    for group in groups or []:
        gid = group.get("id")
        members = [by_compose[s] for s in group.get("services") or [] if s in by_compose]
        card_rows = [row for row in rows if row["card_id"] and owner_of_card.get(row["card_id"]) == gid]
        if len(card_rows) == 1:
            main = card_rows[0]
        else:
            main = _table_row(
                row_id=f"group:{gid}", name=group.get("name") or gid, project=ORDO_PROJECT, container=None,
                compose=None, card_id=None, verdict="unknown", status=None, open_url=None, error=None,
                lent=False, actions=[], control="group",
            )
        children = []
        for row in [*card_rows, *members]:
            if row is not main and row not in children:
                children.append(row)
        if not children:
            continue
        if main["id"].startswith("group:"):
            out.append(main)
        for row in children:
            row["parent"] = main["id"]
        main["group_verdict"] = _group_verdict(
            children if main["control"] == "group" else [main, *children])
        if main["control"] == "group":
            main["verdict"] = main["group_verdict"]
    return out


def _sort_key(row: dict) -> tuple:
    """Ordo first, then the other projects alphabetically, then containers compose did not start."""
    project = row["project"]
    rank = 0 if project == ORDO_PROJECT else 1 if project else 2
    return rank, project or "", row["name"].lower(), row["id"]


def build_service_table(cards: list[dict], containers_by_id: dict,
                        status_gpu: dict | None = None, control_plane_up: bool = True,
                        host_containers: list[dict] | None = None, managed: dict | None = None,
                        groups: list[dict] | None = None) -> list[dict]:
    """Every container on the host as one flat, sorted list. Ordo's rows come from its catalog cards
    (friendly names, Open links, probe-only cards) and ops-controller's /services; every other
    container from the host-wide /containers, enriched by the managed projects' /projects. With the
    control plane down, a row bound to a container is `unknown` and offers no actions. `groups`
    (the manifest's service_groups) nests the containers of one service under one row."""
    # A resident stopped on purpose is away on purpose either way it is stopped: evicted for a
    # lease, or displaced because another chat model holds its slot. Both read as lent (no start
    # action, no darkened group): the control plane refuses a start in either state.
    gpu_status = status_gpu or {}
    away = set(gpu_status.get("evicted_residents") or {}) | set(gpu_status.get("displaced_residents") or [])
    containers_by_id = containers_by_id or {}
    rows: list[dict] = []
    claimed: set[str] = set()
    for card in cards or []:
        compose = _card_container(card, containers_by_id)
        if compose:
            claimed.add(compose)
        rows.append(_ordo_row(compose, card.get("name") or card.get("id"),
                              containers_by_id.get(compose) if compose else None, card.get("open_url"),
                              card.get("error") if card.get("ok") is False else None,
                              card_id=card.get("id"), probe_ok=card.get("ok"), lent=compose in away,
                              control_plane_up=control_plane_up))
    for sid, container in sorted(containers_by_id.items()):
        if sid not in claimed:
            rows.append(_ordo_row(sid, sid, container, lent=sid in away))
    rows = _nest_groups(rows, groups or [], cards or [])

    ordo_names = {c.get("name") for c in containers_by_id.values() if c.get("name")}
    managed_projects = None if managed is None else {p.get("project") for p in managed.get("projects") or []}
    foreign: dict[str, dict] = {}  # container name -> its project and its host-wide and managed rows
    for row in host_containers or []:
        name, project = row.get("name"), row.get("project") or None
        if name and project != ORDO_PROJECT and name not in ordo_names:
            foreign[name] = {"project": project, "host": row, "managed": None}
    for entry in (managed or {}).get("projects") or []:
        for row in entry.get("containers") or []:
            if row.get("name"):
                seen = foreign.setdefault(row["name"], {"project": entry.get("project"), "host": None})
                seen["managed"] = row
    for name, seen in foreign.items():
        rows.append(_foreign_row(seen["project"], name, seen["host"], seen["managed"], managed_projects))
    rows.sort(key=_sort_key)
    return rows


# ---------------------------------------------------------------------------------------------
# apps (the Overview's launcher)
# ---------------------------------------------------------------------------------------------

# The group Ordo's own service UIs list under; a labelled container names its own.
ORDO_APPS_GROUP = "Ordo"
# The group for an app with no group of its own: a labelled container that names neither a group
# nor a compose project, and a card for a service outside the stack.
OTHER_APPS_GROUP = "Other"


def _app_status(row: dict) -> str:
    """up, down or unknown for a labelled container, from the same verdict the Services table uses."""
    verdict = classify_container(row.get("status"), row.get("health"), row.get("status_text"))
    if verdict == "up":
        return "up"
    if verdict in ("failed", "unhealthy", "stopped"):
        return "down"
    return "unknown"


def _openable(url: str | None) -> bool:
    """Only an http(s) URL becomes a link: a label is free text, and `javascript:` in an href
    would run in the dashboard's origin when clicked."""
    return urlsplit(url or "").scheme.lower() in ("http", "https")


def launcher_apps(cards: list[dict], host_containers: list[dict] | None) -> list[dict]:
    """Every web UI a person can open, for the Overview's launcher and the command palette.

    Two sources, no list kept in code: each catalog card with an Open link (its plugin's
    catalog.json), and each host container labelled the Homepage way (`homepage.href`, plus
    optional name, description and group; ops-controller passes them through as `link`). Ordo's
    own group comes first, then the others by name; within a group, apps sort by name. Group
    names compare without case, and every app in a group carries its first spelling, so `Media`
    and `media` are one group. A URL that is not http(s) is left out."""
    apps = []
    for card in cards or []:
        if not _openable(card.get("open_url")) or card.get("background"):
            continue
        ok = card.get("ok")
        apps.append({"name": card.get("name") or card.get("id"), "url": card["open_url"],
                     "description": card.get("description") or "",
                     "group": OTHER_APPS_GROUP if card.get("external") else ORDO_APPS_GROUP,
                     "status": "up" if ok else "down" if ok is False else "unknown"})
    for row in host_containers or []:
        link = row.get("link")
        if not link or not _openable(link.get("href")):
            continue
        apps.append({"name": link.get("name") or row.get("name"), "url": link["href"],
                     "description": link.get("description") or "",
                     "group": link.get("group") or row.get("project") or OTHER_APPS_GROUP,
                     "status": _app_status(row)})
    spelling: dict[str, str] = {}
    for app in apps:
        app["group"] = spelling.setdefault(app["group"].lower(), app["group"])
    apps.sort(key=lambda a: (a["group"] != ORDO_APPS_GROUP, a["group"].lower(), a["name"].lower()))
    return apps


def service_counts(rows: list[dict]) -> dict:
    """The Overview's container counts from the Services table's rows: every container on the
    host, in total and per project. A finished one-shot job ('done') is not a service that
    should be up, so it leaves the totals; a probe-only card is not a container at all, and with
    the control plane down an ordo row carries no container either, so the counts keep only what
    was read."""
    by_project: dict[str, dict] = {}
    up = 0
    total = 0
    for row in rows or []:
        if not row.get("container") or row["verdict"] == "done":
            continue
        total += 1
        stats = by_project.setdefault(row.get("project") or "", {"total": 0, "up": 0, "failed": 0,
                                                                 "unhealthy": 0})
        stats["total"] += 1
        if row["verdict"] == "up":
            up += 1
            stats["up"] += 1
        elif row["verdict"] in ("failed", "unhealthy"):
            stats[row["verdict"]] += 1
    return {"up": up, "total": total, "by_project": by_project}
