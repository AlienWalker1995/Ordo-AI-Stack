"""services/ninfer/convert/patch_tensors.py: swapping named tensors between two safetensors shards that
share a header, byte for byte, with every tensor of the result checked before it is put in place."""
from __future__ import annotations

import importlib.util
import json
import struct
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "patch_tensors", ROOT / "services" / "ninfer" / "convert" / "patch_tensors.py")
patch_tensors = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(patch_tensors)


def write_shard(path: Path, tensors: dict[str, bytes]) -> None:
    """A minimal safetensors file: one U8 tensor per entry, laid out in the order given."""
    header, offset = {}, 0
    for name, data in tensors.items():
        header[name] = {"dtype": "U8", "shape": [len(data)], "data_offsets": [offset, offset + len(data)]}
        offset += len(data)
    header_bytes = json.dumps(header, separators=(",", ":")).encode()
    path.write_bytes(struct.pack("<Q", len(header_bytes)) + header_bytes + b"".join(tensors.values()))


def read_tensors(path: Path) -> dict[str, bytes]:
    raw = path.read_bytes()
    (length,) = struct.unpack("<Q", raw[:8])
    header = json.loads(raw[8:8 + length])
    start = 8 + length
    return {name: raw[start + entry["data_offsets"][0]:start + entry["data_offsets"][1]]
            for name, entry in header.items() if name != "__metadata__"}


@pytest.fixture
def shards(tmp_path):
    base = tmp_path / "base.safetensors"
    donor = tmp_path / "donor.safetensors"
    write_shard(base, {"model.layers.0.w": b"edited--", "mtp.fc": b"old-mtp", "mtp.norm": b"o"})
    write_shard(donor, {"model.layers.0.w": b"original", "mtp.fc": b"new-mtp", "mtp.norm": b"n"})
    return base, donor, tmp_path / "out.safetensors"


def test_replaces_only_the_prefixed_tensors(shards):
    base, donor, out = shards
    assert patch_tensors.patch(base, donor, "mtp.", out) == 2
    assert read_tensors(out) == {"model.layers.0.w": b"edited--", "mtp.fc": b"new-mtp", "mtp.norm": b"n"}
    assert not out.with_name(out.name + ".part").exists()


def test_refuses_shards_whose_headers_differ(shards, tmp_path):
    base, _donor, out = shards
    other = tmp_path / "other.safetensors"
    write_shard(other, {"model.layers.0.w": b"original", "mtp.fc": b"new-mtp!", "mtp.norm": b""})
    with pytest.raises(ValueError, match="different headers"):
        patch_tensors.patch(base, other, "mtp.", out)
    assert not out.exists()


def test_refuses_a_prefix_that_matches_nothing(shards):
    base, donor, out = shards
    with pytest.raises(ValueError, match="no tensor"):
        patch_tensors.patch(base, donor, "vision.", out)
    assert not out.exists()


def test_the_cli_reports_what_it_replaced(shards, capsys):
    base, donor, out = shards
    assert patch_tensors.main(["patch_tensors.py", str(base), str(donor), "mtp.", str(out)]) == 0
    assert "2 tensor(s) named mtp.*" in capsys.readouterr().out
    assert patch_tensors.main(["patch_tensors.py", str(base)]) == 2
