"""The control plane probes the GPUs once, not on every render.

`GET /status` renders the stack, and with `hardware: auto` a render detects the machine by running
`nvidia-smi`. That probe takes seconds while a model loads on the card (measured: 1 to 5 s a call, and
`/status` up to 28 s), which is longer than the 15 s the host's deploy gate waits for the lease state:
deploys stalled on "a gate could not be read", and a probe that timed out made the render fail with
"needs an NVIDIA primary GPU". The cards a container can see are fixed when it is created, so one
successful probe serves the life of the process.
"""
from __future__ import annotations

import json
from pathlib import Path

from ordo.control.source import StackSource
from ordo.render import engine
from ordo.render.catalog import Catalog
from ordo.render.hardware import GPU, HardwareProfile
from ordo.render.plugins import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
MACHINE = HardwareProfile(gpus=(GPU(name="Test card", vram_gb=31.8, uuid="GPU-aaaa", compute_cap="12.0"),),
                          ram_gb=128.0, cpu_cores=16, platform="linux", arch="x86_64")


def _source(tmp_path: Path, hardware) -> StackSource:
    out = tmp_path / "out"
    out.mkdir()
    path = out / "ordo.yaml"
    path.write_text(json.dumps({"hardware": hardware, "model": "auto", "plugins": []}), encoding="utf-8")
    return StackSource(path, CATALOG, REGISTRY, out, "digest")


def _count_probes(monkeypatch, results: list[HardwareProfile]) -> list[int]:
    calls = [0]

    def detect() -> HardwareProfile:
        calls[0] += 1
        return results[min(calls[0], len(results)) - 1]

    monkeypatch.setattr(engine, "detect", detect)
    return calls


def test_the_machine_is_probed_once_for_every_render(tmp_path, monkeypatch):
    probes = _count_probes(monkeypatch, [MACHINE])
    source = _source(tmp_path, "auto")
    for _ in range(5):
        assert source.render().hardware.primary_gpu.uuid == "GPU-aaaa"
    assert probes == [1]


def test_a_probe_that_found_no_gpu_is_not_kept(tmp_path, monkeypatch):
    """A probe that timed out reports no cards. Keeping that would leave the control plane CPU-only
    until it restarts, so it is asked again at the next render."""
    no_gpu = HardwareProfile(gpus=(), ram_gb=128.0, cpu_cores=16, platform="linux", arch="x86_64")
    probes = _count_probes(monkeypatch, [no_gpu, MACHINE])
    source = _source(tmp_path, "auto")
    assert not source.render().hardware.has_gpu
    assert source.render().hardware.has_gpu and source.render().hardware.has_gpu
    assert probes == [2]


def test_an_amd_only_probe_is_not_kept(tmp_path, monkeypatch):
    """A timed-out nvidia-smi reports no NVIDIA cards while detect() still concatenates the AMD
    ones, so a partial probe comes back AMD-only. Kept, it would pin a mixed-vendor host to AMD
    and fail every smart-model render until restart; the next render must ask again."""
    amd_only = HardwareProfile(gpus=(GPU(name="AMD card", vram_gb=16.0, vendor="amd"),),
                               ram_gb=128.0, cpu_cores=16, platform="linux", arch="x86_64")
    probes = _count_probes(monkeypatch, [amd_only, MACHINE])
    source = _source(tmp_path, "auto")
    assert not source.render().hardware.primary_is_nvidia
    assert source.render().hardware.primary_gpu.uuid == "GPU-aaaa"
    assert source.render().hardware.primary_gpu.uuid == "GPU-aaaa"
    assert probes == [2]


def test_declared_hardware_is_never_probed(tmp_path, monkeypatch):
    probes = _count_probes(monkeypatch, [MACHINE])
    declared = {"gpus": [{"name": "Declared", "vram_gb": 24.0, "uuid": "GPU-bbbb"}], "ram_gb": 64}
    source = _source(tmp_path, declared)
    assert source.render().hardware.primary_gpu.uuid == "GPU-bbbb"
    assert probes == [0]
