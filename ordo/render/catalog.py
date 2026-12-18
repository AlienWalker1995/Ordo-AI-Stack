"""Curated model catalog + best-fit selection.

Best-fit reserves VRAM headroom on top of a model's weights so the sizer never picks a model
that fills the card — that exact mistake (28GB weights on a 32GB card) caused the
saturation → RAM-spill → 2.4 tok/s incident. The reserve covers KV cache + compute buffers +
the other resident services (embed, a possibly-idle ComfyUI, etc.).
"""
from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

import yaml

from . import llamacpp_backend
from .hardware import HardwareProfile, compute_cap_tuple, normalize_compute_cap

# Tier ordering, smallest → largest, for "force a tier" and best-fit ranking.
TIER_ORDER = ["cpu", "low", "medium", "high", "ultra"]

# VRAM the sizer keeps free for KV cache + compute buffers + other resident services.
# Deliberately generous — headroom is why chat stays fast.
DEFAULT_VRAM_RESERVE_GB = 4.0

# How llama.cpp loads the weights (`load_mode:`). "none" reads the whole model into memory (the default,
# --load-mode none). "mmap-lazy" memory-maps it and reads the rows of very large lookup tensors (a
# per-layer n-gram embedding table) from disk on demand (--load-mode mmap --lazy-mode on), so they
# never occupy RAM or VRAM.
LOAD_MODES = ("none", "mmap-lazy")

# The engines the single GPU chat service (`inference-engine-gpu`) can run. llama.cpp serves GGUF files through
# scripts/llamacpp/run-llama-server.sh; NInfer (services/ninfer) serves one `.ninfer` artifact through
# scripts/llamacpp/run-ninfer-serve.sh; the NInfer-all fork (services/ninfer-all) serves its own
# `ninferall-v4` artifacts through scripts/llamacpp/run-ninfer-all-serve.sh, a separate launcher because
# the fork's ninfer-serve names several options differently. The service name, its network alias, port
# 8080 and the OpenAI-compatible API stay the same, so the gateway, the scheduler and the dashboard see
# one service.
BACKENDS = ("llama.cpp", "ninfer", "ninfer-all")
# The NInfer engines: each needs its own engine image (backend_image) and can load the artifact's vision
# encoder (`vision:`).
NINFER_BACKENDS = ("ninfer", "ninfer-all")

# Where the chat service mounts the models volume: a pinned projector's `file` is rendered as
# LLAMACPP_MMPROJ=<this>/<file>.
CHAT_MODELS_MOUNT = "/models"

# The keys a model's `gateway:` mapping may set: how model-gateway (LiteLLM) adapts client requests to
# this model's server. drop_tool_strict: remove `strict` from every tool definition before the request
# reaches the backend, for a server that refuses strict tools (NInfer answers 400).
# reasoning_efforts: the `reasoning_effort` values this model's chat template accepts. model-gateway passes
# a client's reasoning_effort through when it is one of them and drops any other (a value the template
# refuses 400s the request); without the key it drops every client effort, so the model's default applies.
GATEWAY_KEYS = ("drop_tool_strict", "reasoning_efforts")
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


@dataclasses.dataclass(frozen=True)
class Model:
    id: str
    name: str
    backend: str
    file: str
    source: str
    sha256: str | None
    vram_gb: float
    ram_gb: float
    cpu_ok: bool
    ctx_default: int
    tier: str
    kv_kb_per_token: float | None = None
    mmproj: str | None = None          # vision projector (multimodal models)
    extra_args: str = ""               # model-specific llama.cpp flags (e.g. MTP spec-decode)
    backend_image: str | None = None   # override the default llama.cpp image (e.g. a patched build)
    # The lowest NVIDIA compute capability `backend_image` has kernels for ("12.0" for the
    # sm_120-only patched build). Required with a backend_image: the sizer only picks the model on a
    # GPU known to meet it. "" = no requirement (the upstream per-backend images).
    min_compute_cap: str = ""
    # The source needs a Hugging Face token (a gated repo). The fetch hands HF_TOKEN to the download
    # only for such a model, so an ungated download never carries the token.
    gated: bool = False
    # Bytes of the weights file, pinned with its sha256. The preflight disk check sums the files
    # still to fetch; None falls back to the vram_gb / ram_gb estimate.
    size_bytes: int | None = None
    # RAM the loaded weights hold, measured, when it differs from the file size (`resident_gb`): a
    # model whose large lookup table is read from disk on demand holds far less than its file.
    # None = the file size.
    resident_gb: float | None = None
    # The vision projector as a downloadable entry of its own, when the catalog pins its source
    # (`mmproj:` as a mapping). A bare `mmproj:` path has no source: it has to be copied in by hand.
    projector: Model | None = None
    # The model's multi-token prediction head as a downloadable entry of its own (`mtp:`), when the
    # model ships it as a separate GGUF: the draft model of `--spec-type draft-mtp`.
    mtp_head: Model | None = None
    # The model's further GGUF shards, each a downloadable entry of its own (`shards:`). `file` is
    # shard 1, the one llama.cpp is pointed at; it finds the others by name in the same directory.
    shards: tuple[Model, ...] = ()
    # MoE expert offload: the expert tensors of the first `n_cpu_moe` layers stay in system RAM
    # (--n-cpu-moe), which is how a model larger than the card fits. 0 = everything on the GPU.
    n_cpu_moe: int = 0
    # CPU threads llama.cpp computes with (--threads); 0 = llama.cpp's default. A model with offloaded
    # experts must set it: those threads are the CPU load it adds, and the host's power budget caps it.
    cpu_threads: int = 0
    load_mode: str = "none"
    # The generation cap the server applies when a request sends no max_tokens (--n-predict).
    # None = the render's default.
    n_predict: int | None = None
    # VRAM the sizer keeps free beside this model, when it differs from DEFAULT_VRAM_RESERVE_GB. Only
    # for a model whose `vram_gb` already includes its compute buffers and CUDA overhead, measured at
    # its placement: the default reserve exists to cover exactly those. None = the default.
    vram_reserve_gb: float | None = None
    # False = pinnable only: `model: auto` never picks it (a restrictive license, or a placement that
    # needs a deliberate choice). A pinned `model:` or a model switch still selects it.
    auto: bool = True
    # `gateway: {drop_tool_strict: true}`: model-gateway strips tools[].function.strict from requests to
    # this model (rendered as GATEWAY_DROP_TOOL_STRICT, see services/model-gateway/entrypoint.sh).
    gateway_drop_tool_strict: bool = False
    # `gateway: {reasoning_efforts: [...]}`: the reasoning_effort values model-gateway passes through to this
    # model (rendered as GATEWAY_GPU_REASONING_EFFORTS). Empty = every client effort is dropped.
    gateway_reasoning_efforts: tuple[str, ...] = ()
    # NInfer only: the artifact carries its vision encoder, loaded with `--vision` (`vision.enabled`, or
    # `overrides.inference-engine-gpu.vision`). It costs VRAM, so the window drops to `vision.max_context`.
    vision: bool = False
    vision_max_context: int | None = None
    # A locally built artifact (`build:`), in place of a download `source`: the name of a conversion
    # recipe in services/ninfer/convert/inputs/ (<build>.sources pins every input, <build>.args the
    # converter arguments). Nothing can download it, so the fetch only verifies the file in the
    # models volume against `sha256`, and a missing or different file refuses the bring-up with the
    # rebuild commands (ordo/host/fetch.py).
    build: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Model:
        req = d.get("requires", {}) or {}
        mmproj = d.get("mmproj") or None
        projector = None
        if isinstance(mmproj, dict):
            projector = _projector(str(d["id"]), str(d.get("name", d["id"])), mmproj)
            mmproj = f"{CHAT_MODELS_MOUNT}/{projector.file}"
        model_id = str(d["id"])
        mtp_head = _mtp_head(model_id, str(d.get("name", model_id)), d["mtp"]) if d.get("mtp") else None
        shards = tuple(_shard(model_id, str(d.get("name", model_id)), n, spec)
                       for n, spec in enumerate(d.get("shards") or [], start=2))
        load_mode = str(d.get("load_mode", "none"))
        if load_mode not in LOAD_MODES:
            raise ValueError(f"{model_id}: load_mode must be one of {', '.join(LOAD_MODES)}, not {load_mode!r}")
        n_cpu_moe = int(d.get("n_cpu_moe", 0))
        cpu_threads = int(d.get("cpu_threads", 0))
        if n_cpu_moe < 0 or cpu_threads < 0:
            raise ValueError(f"{model_id}: n_cpu_moe and cpu_threads cannot be negative")
        backend = str(d.get("backend", "llama.cpp"))
        if backend not in BACKENDS:
            raise ValueError(f"{model_id}: backend must be one of {', '.join(BACKENDS)}, not {backend!r}")
        if backend in NINFER_BACKENDS and not d.get("backend_image"):
            raise ValueError(f"{model_id}: a {backend} model must name its engine image (backend_image)")
        vision = d.get("vision") or {}
        if vision and backend not in NINFER_BACKENDS:
            raise ValueError(f"{model_id}: `vision:` is a ninfer option; a llama.cpp model pins an mmproj instead")
        if n_cpu_moe and not cpu_threads:
            raise ValueError(f"{model_id}: a model with offloaded experts (n_cpu_moe) must set cpu_threads, "
                             "the CPU load it adds")
        gateway = _gateway_options(model_id, d.get("gateway"))
        build = _build_recipe(model_id, d)
        return cls(
            id=model_id, name=str(d.get("name", d["id"])),
            backend=backend, file=str(d.get("file", "")),
            source=str(d.get("source", "")), sha256=(d.get("sha256") or None),
            vram_gb=float(req.get("vram_gb", 0)), ram_gb=float(req.get("ram_gb", 0)),
            cpu_ok=bool(req.get("cpu_ok", False)),
            ctx_default=int(d.get("ctx_default", 8192)), tier=str(d.get("tier", "low")),
            kv_kb_per_token=(float(d["kv_kb_per_token"]) if d.get("kv_kb_per_token") else None),
            mmproj=mmproj, extra_args=str(d.get("extra_args", "")),
            backend_image=(d.get("backend_image") or None),
            min_compute_cap=normalize_compute_cap(req.get("min_compute_cap")),
            gated=bool(d.get("gated", False)),
            size_bytes=(int(d["size_bytes"]) if d.get("size_bytes") else None),
            resident_gb=(float(d["resident_gb"]) if d.get("resident_gb") else None),
            projector=projector, mtp_head=mtp_head,
            shards=shards, n_cpu_moe=n_cpu_moe, cpu_threads=cpu_threads, load_mode=load_mode,
            n_predict=(int(d["n_predict"]) if d.get("n_predict") else None),
            vram_reserve_gb=(float(d["vram_reserve_gb"]) if d.get("vram_reserve_gb") is not None else None),
            auto=bool(d.get("auto", True)),
            gateway_drop_tool_strict=gateway.get("drop_tool_strict", False),
            gateway_reasoning_efforts=tuple(gateway.get("reasoning_efforts", ())),
            vision=bool(vision.get("enabled", False)),
            vision_max_context=(int(vision["max_context"]) if vision.get("max_context") else None),
            build=build,
        )

    def reserve_gb(self, default: float) -> float:
        """The VRAM the sizer keeps free beside this model."""
        return default if self.vram_reserve_gb is None else self.vram_reserve_gb

    def _rank(self) -> tuple[int, float]:
        return (TIER_ORDER.index(self.tier) if self.tier in TIER_ORDER else -1, self.vram_gb)


def _build_recipe(model_id: str, d: dict[str, Any]) -> str | None:
    """A built entry's recipe name, validated: a plain name (it selects files in one directory), no
    download source beside it, and the bytes pinned, since the pin is the only thing that identifies
    the file the recipe produced."""
    build = d.get("build")
    if build is None:
        return None
    build = str(build)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", build):
        raise ValueError(f"{model_id}: build must be a recipe name in services/ninfer/convert/inputs, not {build!r}")
    if d.get("source"):
        raise ValueError(f"{model_id}: a `build:` entry is built locally and cannot also name a download source")
    for key in ("sha256", "size_bytes"):
        if not d.get(key):
            raise ValueError(f"{model_id}: a `build:` entry must pin its {key}")
    return build


def _gateway_options(model_id: str, spec: Any) -> dict[str, Any]:
    """A model's `gateway:` mapping, validated. drop_tool_strict is a boolean; reasoning_efforts a non-empty
    list of distinct REASONING_EFFORTS. An unknown key or a malformed value is an error rather than a
    silently ignored setting."""
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise ValueError(f"{model_id}: gateway must be a mapping of {', '.join(GATEWAY_KEYS)}")
    unknown = sorted(set(spec) - set(GATEWAY_KEYS))
    if unknown:
        raise ValueError(f"{model_id}: unknown gateway key(s) {', '.join(map(str, unknown))}; "
                         f"supported: {', '.join(GATEWAY_KEYS)}")
    if "drop_tool_strict" in spec and not isinstance(spec["drop_tool_strict"], bool):
        raise ValueError(f"{model_id}: gateway.drop_tool_strict must be true or false, "
                         f"not {spec['drop_tool_strict']!r}")
    if "reasoning_efforts" in spec:
        efforts = spec["reasoning_efforts"]
        if not isinstance(efforts, list) or not efforts or len(set(map(str, efforts))) != len(efforts):
            raise ValueError(f"{model_id}: gateway.reasoning_efforts must be a non-empty list of distinct values")
        for effort in efforts:
            if effort not in REASONING_EFFORTS:
                raise ValueError(f"{model_id}: gateway.reasoning_efforts values must be among "
                                 f"{', '.join(REASONING_EFFORTS)}, not {effort!r}")
    return dict(spec)


def _projector(model_id: str, model_name: str, spec: dict[str, Any]) -> Model:
    """A pinned `mmproj:` mapping as a downloadable entry, id `<model id>-mmproj`.

    Its `file` is the name it gets in the models volume. Upstream projectors are nearly all named
    mmproj-F16.gguf, so the source's own name would collide between models."""
    missing = [key for key in ("file", "source", "sha256") if not spec.get(key)]
    if missing:
        raise ValueError(f"{model_id}: the mmproj entry must pin {', '.join(missing)} "
                         "(or be a bare path to a projector copied in by hand)")
    return Model.from_dict({
        "id": f"{model_id}-mmproj", "name": f"{model_name}, vision projector", "backend": "llama.cpp",
        "file": spec["file"], "source": spec["source"], "sha256": spec["sha256"],
        "size_bytes": spec.get("size_bytes"), "gated": spec.get("gated", False),
        "requires": {"vram_gb": 0, "ram_gb": 0, "cpu_ok": True}, "tier": "projector",
    })


def _mtp_head(model_id: str, model_name: str, spec: dict[str, Any]) -> Model:
    """A pinned `mtp:` mapping as a downloadable entry, id `<model id>-mtp`.

    Its `file` is the name it gets in the models volume, model-specific for the same reason a
    projector's is."""
    missing = [key for key in ("file", "source", "sha256") if not spec.get(key)]
    if missing:
        raise ValueError(f"{model_id}: the mtp entry must pin {', '.join(missing)}")
    return Model.from_dict({
        "id": f"{model_id}-mtp", "name": f"{model_name}, MTP head", "backend": "llama.cpp",
        "file": spec["file"], "source": spec["source"], "sha256": spec["sha256"],
        "size_bytes": spec.get("size_bytes"), "gated": spec.get("gated", False),
        "requires": {"vram_gb": 0, "ram_gb": 0, "cpu_ok": True}, "tier": "mtp",
    })


def _shard(model_id: str, model_name: str, number: int, spec: dict[str, Any]) -> Model:
    """A further GGUF shard as a downloadable entry, id `<model id>-shard<number>` (shard 1 is the
    model's own `file`). Pinned like the weights: file, source and sha256."""
    missing = [key for key in ("file", "source", "sha256") if not spec.get(key)]
    if missing:
        raise ValueError(f"{model_id}: shard {number} must pin {', '.join(missing)}")
    return Model.from_dict({
        "id": f"{model_id}-shard{number}", "name": f"{model_name}, shard {number}", "backend": "llama.cpp",
        "file": spec["file"], "source": spec["source"], "sha256": spec["sha256"],
        "size_bytes": spec.get("size_bytes"), "gated": spec.get("gated", False),
        "requires": {"vram_gb": 0, "ram_gb": 0, "cpu_ok": True}, "tier": "shard",
    })


def compute_blocker(m: Model, hw: HardwareProfile) -> str:
    """Why this host cannot run the special build `m` pins ("" when it can, or m pins none).

    The build targets `m.min_compute_cap` and up, on CUDA only. An NVIDIA GPU whose capability is
    unknown does not qualify: handing an sm_120-only build to an unknown card is how a 48GB L40S
    got an LLM that cannot start."""
    if not m.min_compute_cap:
        return ""
    backend, _notes = llamacpp_backend.select(hw)
    gpu = hw.primary_gpu
    if backend.name != "cuda" or gpu is None:
        return (f"needs its CUDA build {m.backend_image} (compute capability {m.min_compute_cap}+), "
                f"and this host's llama.cpp backend is {backend.name}")
    have = compute_cap_tuple(gpu.compute_cap)
    if have is None:
        return (f"needs compute capability {m.min_compute_cap}+ ({m.backend_image}) and the compute "
                f"capability of {gpu.name} is unknown; declare it as hardware.gpus[].compute_cap "
                "(nvidia-smi --query-gpu=compute_cap --format=csv)")
    if have < compute_cap_tuple(m.min_compute_cap):
        return (f"needs compute capability {m.min_compute_cap}+ ({m.backend_image}); "
                f"{gpu.name} is {gpu.compute_cap}")
    return ""


class Catalog:
    """`models` are the chat models the sizer picks from. `support_models` are the other weights the
    rendered stack reads from the same models-gguf volume (the CPU fallback, the embedder): pinned
    here so `ordo fetch` can provision them, and never candidates for the chat model."""

    def __init__(self, models: list[Model], support_models: list[Model] | None = None):
        self.models = models
        self.support_models = list(support_models or [])
        self._by_id = {m.id: m for m in models}

    @classmethod
    def load(cls, path: str | Path) -> Catalog:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return cls([Model.from_dict(m) for m in (data.get("models") or [])],
                   [Model.from_dict(m) for m in (data.get("support_models") or [])])

    def get(self, model_id: str) -> Model | None:
        """A chat model by id (support models are not chat models)."""
        return self._by_id.get(model_id)

    def entries(self) -> list[Model]:
        """Every downloadable entry: chat models, then support models, then their further shards, then
        pinned projectors, then pinned MTP heads."""
        owners = self.models + self.support_models
        shards = [shard for m in owners for shard in m.shards]
        projectors = [m.projector for m in owners if m.projector]
        mtp_heads = [m.mtp_head for m in owners if m.mtp_head]
        return owners + shards + projectors + mtp_heads

    @staticmethod
    def files_of(model: Model) -> list[Model]:
        """The entries a model needs in the volume: its weights (every shard), then its pinned projector
        and MTP head."""
        sidecars = [entry for entry in (model.projector, model.mtp_head) if entry]
        return [model, *model.shards, *sidecars]

    def get_entry(self, model_id: str) -> Model | None:
        """Any downloadable entry by id, chat or support."""
        return next((m for m in self.entries() if m.id == model_id), None)

    def by_file(self, file: str) -> Model | None:
        """The entry whose weights file is `file` (the name it has in the models volume)."""
        return next((m for m in self.entries() if m.file == file), None)

    def fits(self, m: Model, hw: HardwareProfile, reserve_gb: float = DEFAULT_VRAM_RESERVE_GB) -> bool:
        return not compute_blocker(m, hw) and self._fits_budget(m, hw, m.reserve_gb(reserve_gb))

    @staticmethod
    def _fits_budget(m: Model, hw: HardwareProfile, reserve_gb: float) -> bool:
        """VRAM (GPU backend) or RAM + cpu_ok (CPU backend), ignoring which build the model needs."""
        backend, _notes = llamacpp_backend.select(hw)
        if backend.accelerated and m.vram_gb > 0:
            return m.vram_gb <= (hw.primary_vram_gb - reserve_gb)
        # CPU path: model must support CPU and fit in RAM
        return m.cpu_ok and m.ram_gb <= hw.ram_gb if hw.ram_gb else m.cpu_ok

    def best_fit(
        self, hw: HardwareProfile, tier: str | None = None,
        reserve_gb: float = DEFAULT_VRAM_RESERVE_GB,
    ) -> tuple[Model, list[str]]:
        """Return (chosen model, warnings). Never raises — always yields a runnable choice."""
        warnings: list[str] = []
        candidates = [m for m in self.models if m.auto and self.fits(m, hw, reserve_gb)]
        # Models the budget allows but whose special build cannot run on this GPU. Reported below
        # when one outranks the pick, so a big non-Blackwell card says why it got a smaller model.
        build_blocked = [m for m in self.models if m.auto
                         and self._fits_budget(m, hw, m.reserve_gb(reserve_gb)) and compute_blocker(m, hw)]

        if tier and tier != "auto":
            tier_c = [m for m in candidates if m.tier == tier]
            if tier_c:
                candidates = tier_c
            elif tier in TIER_ORDER:
                # requested tier doesn't fit → fall back to what does, and say so
                warnings.append(
                    f"tier '{tier}' does not fit this hardware; falling back to best-fit"
                )

        if not candidates:
            # Nothing fits (tiny hardware) → smallest CPU-capable model as the floor
            cpu_models = sorted((m for m in self.models if m.cpu_ok), key=lambda m: m.vram_gb)
            if not cpu_models:
                raise ValueError("catalog has no CPU-capable model to serve as the floor")
            warnings.append(
                "no model fits within VRAM/RAM budget; using smallest CPU-capable model"
            )
            return cpu_models[0], warnings

        chosen = max(candidates, key=Model._rank)
        skipped_by_reason: dict[str, list[str]] = {}
        for m in build_blocked:
            if m._rank() > chosen._rank():
                skipped_by_reason.setdefault(compute_blocker(m, hw), []).append(m.id)
        for reason, ids in skipped_by_reason.items():
            warnings.append(f"skipped {', '.join(ids)}: {reason}")
        return chosen, warnings

    def resolve(
        self, hw: HardwareProfile, model_id: str = "auto", tier: str | None = "auto",
        reserve_gb: float = DEFAULT_VRAM_RESERVE_GB,
    ) -> tuple[Model, list[str]]:
        """Top-level selection honoring an explicit model override (warn-but-allow)."""
        if model_id and model_id != "auto":
            m = self.get(model_id)
            if not m:
                raise ValueError(f"model '{model_id}' not in catalog")
            warnings: list[str] = []
            blocker = compute_blocker(m, hw)
            if blocker:
                warnings.append(f"'{m.id}' {blocker} (override honored anyway; expect llama.cpp to fail "
                                "to load it)")
            if not self._fits_budget(m, hw, m.reserve_gb(reserve_gb)):
                warnings.append(
                    f"'{m.id}' needs ~{m.vram_gb:.0f}GB VRAM but only "
                    f"~{max(hw.primary_vram_gb - m.reserve_gb(reserve_gb), 0):.0f}GB is usable; "
                    "expect CPU-offload/OOM (override honored anyway)"
                )
            return m, warnings
        return self.best_fit(hw, tier, reserve_gb)
