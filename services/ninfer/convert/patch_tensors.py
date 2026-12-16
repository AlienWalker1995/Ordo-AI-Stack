"""Replace selected tensors of one safetensors shard with the same tensors from another shard.

Usage: patch_tensors.py <base> <donor> <tensor name prefix> <out>

The two shards must have byte-identical headers (the same tensor names, dtypes, shapes and data
offsets), which is what a model repository that re-publishes a modified copy of another keeps. The
output is the base shard with the data of every tensor whose name starts with the prefix copied from
the donor. Nothing is decoded or re-encoded: tensor bytes are copied as they are.

After writing, the output is read back and checked tensor by tensor (each replaced tensor equals the
donor's bytes, every other tensor and the header equal the base's), then renamed into place, so a
partial or wrong file is never left at <out>. Standard library only: it runs in the converter image
before any converter dependency is involved.
"""
from __future__ import annotations

import json
import os
import struct
import sys
from pathlib import Path

COPY_CHUNK_BYTES = 64 * 1024 * 1024


def read_header(path: Path) -> tuple[bytes, dict]:
    """The raw header bytes (length prefix included) and the parsed header of one shard."""
    with path.open("rb") as handle:
        length_bytes = handle.read(8)
        if len(length_bytes) != 8:
            raise ValueError(f"{path}: too short to be a safetensors file")
        (header_length,) = struct.unpack("<Q", length_bytes)
        header_bytes = handle.read(header_length)
    if len(header_bytes) != header_length:
        raise ValueError(f"{path}: header is truncated")
    return length_bytes + header_bytes, json.loads(header_bytes)


def tensor_ranges(header: dict, header_size: int, prefix: str) -> list[tuple[str, int, int, bool]]:
    """(name, absolute start, absolute end, replaced) for every tensor, in file order."""
    ranges = []
    for name, entry in header.items():
        if name == "__metadata__":
            continue
        begin, end = entry["data_offsets"]
        ranges.append((name, header_size + begin, header_size + end, name.startswith(prefix)))
    ranges.sort(key=lambda item: item[1])
    return ranges


def copy_range(source, target, start: int, end: int) -> None:
    source.seek(start)
    remaining = end - start
    while remaining:
        chunk = source.read(min(COPY_CHUNK_BYTES, remaining))
        if not chunk:
            raise ValueError("unexpected end of file while copying tensor data")
        target.write(chunk)
        remaining -= len(chunk)


def ranges_equal(left, right, start: int, end: int) -> bool:
    left.seek(start)
    right.seek(start)
    remaining = end - start
    while remaining:
        size = min(COPY_CHUNK_BYTES, remaining)
        if left.read(size) != right.read(size):
            return False
        remaining -= size
    return True


def patch(base: Path, donor: Path, prefix: str, out: Path) -> int:
    """Write the patched shard to <out>; returns how many tensors were replaced."""
    base_header_bytes, base_header = read_header(base)
    donor_header_bytes, _ = read_header(donor)
    if base_header_bytes != donor_header_bytes:
        raise ValueError(f"{base} and {donor} have different headers: tensors cannot be swapped byte for byte")
    if base.stat().st_size != donor.stat().st_size:
        raise ValueError(f"{base} and {donor} differ in size despite identical headers")

    header_size = len(base_header_bytes)
    ranges = tensor_ranges(base_header, header_size, prefix)
    replaced = [name for name, _start, _end, swap in ranges if swap]
    if not replaced:
        raise ValueError(f"no tensor in {base} starts with {prefix!r}")

    partial = out.with_name(out.name + ".part")
    with base.open("rb") as base_file, donor.open("rb") as donor_file, partial.open("wb") as target:
        target.write(base_header_bytes)
        position = header_size
        for _name, start, end, swap in ranges:
            if start != position:
                raise ValueError(f"{base}: tensor data is not contiguous at byte {position}")
            copy_range(donor_file if swap else base_file, target, start, end)
            position = end
        if position != base.stat().st_size:
            raise ValueError(f"{base}: {base.stat().st_size - position} trailing bytes after the last tensor")

    with base.open("rb") as base_file, donor.open("rb") as donor_file, partial.open("rb") as written:
        if written.read(header_size) != base_header_bytes:
            raise ValueError(f"{partial}: header differs from the base after writing")
        for name, start, end, swap in ranges:
            expected = donor_file if swap else base_file
            if not ranges_equal(written, expected, start, end):
                raise ValueError(f"{partial}: tensor {name} does not match its {'donor' if swap else 'base'}")

    os.replace(partial, out)
    return len(replaced)


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print("usage: patch_tensors.py <base> <donor> <tensor name prefix> <out>", file=sys.stderr)
        return 2
    base, donor, prefix, out = Path(argv[1]), Path(argv[2]), argv[3], Path(argv[4])
    count = patch(base, donor, prefix, out)
    print(f"patched {out}: {count} tensor(s) named {prefix}* taken from {donor}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
