"""The vision-preview plugin gives the Hermes Webapp a readable copy of an analysed image.

The Webapp reads files only under the Hermes root. `vision_analyze` on a file outside it left the
chat with "Couldn't load <file>". The plugin copies the image under the home's cache and names the
copy in the tool result; everything else must pass through untouched.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "services" / "hermes" / "plugins" / "vision-preview"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
RESULT = json.dumps({"success": True, "analysis": "a harbour at dusk"})


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("vision_preview_under_test", PLUGIN / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "hermes-root"
    home = root / "profiles" / "games"
    home.mkdir(parents=True)
    monkeypatch.setattr(module, "readable_root", lambda: root)
    monkeypatch.setattr(module, "hermes_home", lambda: home)
    module.home, module.root = home, root
    return module


@pytest.fixture
def outside(tmp_path):
    directory = tmp_path / "projects" / "game" / "captures"
    directory.mkdir(parents=True)
    return directory


def transform(plugin, image, result=RESULT, tool_name="vision_analyze"):
    return plugin._on_transform_tool_result(tool_name=tool_name, args={"image_url": str(image), "question": "what is it"},
                                            result=result, session_id="s1", duration_ms=5)


def test_an_image_outside_the_hermes_root_gets_a_copy_the_webapp_can_read(plugin, outside):
    image = outside / "help_window.png"
    image.write_bytes(PNG)
    changed = json.loads(transform(plugin, image))
    preview = Path(changed["image_path"])
    assert preview.read_bytes() == PNG
    assert preview.parent == plugin.home / "cache" / "vision-previews"
    assert plugin.is_under(plugin.root, preview), "the copy must sit inside the Webapp's read boundary"
    assert preview.suffix == ".png"
    assert changed["success"] is True and changed["analysis"] == "a harbour at dusk"


def test_the_webapp_field_order_reaches_the_copy_before_the_original_path(plugin, outside):
    """The Webapp reads these result fields in order, then falls back to the call's arguments."""
    image = outside / "shot.png"
    image.write_bytes(PNG)
    changed = json.loads(transform(plugin, image))
    first = next(changed[field] for field in plugin.WEBAPP_PREVIEW_FIELDS if changed.get(field))
    assert first == changed["image_path"] != str(image)


def test_the_copy_is_named_by_content_so_one_image_is_stored_once(plugin, outside):
    first, second = outside / "a.png", outside / "b.png"
    first.write_bytes(PNG)
    second.write_bytes(PNG)
    assert json.loads(transform(plugin, first))["image_path"] == json.loads(transform(plugin, second))["image_path"]
    assert len(list((plugin.home / "cache" / "vision-previews").iterdir())) == 1


def test_the_extension_follows_the_bytes_not_the_name(plugin, outside):
    image = outside / "capture.dat"
    image.write_bytes(JPEG)
    assert json.loads(transform(plugin, image))["image_path"].endswith(".jpg")


def test_an_image_already_inside_the_hermes_root_is_left_alone(plugin):
    image = plugin.root / "cache" / "screenshots" / "shot.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(PNG)
    assert transform(plugin, image) is None


def test_no_copy_is_made_where_the_operator_widened_what_the_webapp_reads(tmp_path, outside, monkeypatch):
    spec = importlib.util.spec_from_file_location("vision_preview_widened", PLUGIN / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    home = tmp_path / "hermes-root"
    home.mkdir()
    monkeypatch.setattr(module, "hermes_home", lambda: home)
    monkeypatch.setenv("HERMES_DASHBOARD_FILES_ROOT", str(tmp_path))
    image = outside / "shot.png"
    image.write_bytes(PNG)
    assert module.readable_root() == tmp_path
    assert transform(module, image) is None, "the Webapp already reads the original"
    assert not (home / "cache").exists()


@pytest.mark.parametrize("reference", ["https://example.com/cat.png", "data:image/png;base64,AAAA", "", "   "])
def test_a_reference_that_is_not_a_local_file_is_left_alone(plugin, reference):
    assert transform(plugin, reference) is None


def test_a_missing_file_a_directory_and_a_non_image_are_left_alone(plugin, outside):
    assert transform(plugin, outside / "gone.png") is None
    assert transform(plugin, outside) is None
    secret = outside / "notes.png"
    secret.write_text("not an image at all", encoding="utf-8")
    assert transform(plugin, secret) is None
    assert not (plugin.home / "cache").exists(), "nothing is copied for a file that is not an image"


def test_an_oversized_image_is_left_alone(plugin, outside, monkeypatch):
    monkeypatch.setattr(plugin, "MAX_IMAGE_BYTES", 16)
    image = outside / "big.png"
    image.write_bytes(PNG)
    assert transform(plugin, image) is None


def test_other_tools_and_non_string_results_are_left_alone(plugin, outside):
    image = outside / "shot.png"
    image.write_bytes(PNG)
    assert transform(plugin, image, tool_name="read_file") is None
    multimodal = {"_multimodal": True, "content": [], "text_summary": "attached"}
    assert transform(plugin, image, result=multimodal) is None
    assert transform(plugin, image, result="plain text, not JSON") is None
    assert transform(plugin, image, result=json.dumps(["a", "list"])) is None


def test_a_result_that_already_names_an_image_is_left_alone(plugin, outside):
    image = outside / "shot.png"
    image.write_bytes(PNG)
    assert transform(plugin, image, result=json.dumps({"success": True, "path": "/somewhere/else.png"})) is None


def test_a_file_uri_is_read_as_a_local_path(plugin, outside):
    image = outside / "shot.png"
    image.write_bytes(PNG)
    assert "image_path" in json.loads(transform(plugin, "file://" + str(image)))


def test_only_the_newest_previews_are_kept(plugin, outside, monkeypatch):
    monkeypatch.setattr(plugin, "MAX_PREVIEWS", 3)
    directory = plugin.home / "cache" / "vision-previews"
    paths = []
    for index in range(5):
        image = outside / f"shot{index}.png"
        image.write_bytes(PNG + bytes([index]))
        stored = plugin.store_preview(image, directory)
        os.utime(stored, (1_000_000 + index, 1_000_000 + index))
        paths.append(stored)
    plugin.prune_previews(directory, keep=plugin.MAX_PREVIEWS)
    assert sorted(entry.name for entry in directory.iterdir()) == sorted(path.name for path in paths[2:])


def test_an_abandoned_temporary_file_is_swept_and_a_fresh_one_is_kept(plugin, outside):
    directory = plugin.home / "cache" / "vision-previews"
    image = outside / "shot.png"
    image.write_bytes(PNG)
    stored = plugin.store_preview(image, directory)
    abandoned, in_progress = directory / "killed-mid-write.tmp", directory / "being-written.tmp"
    abandoned.write_bytes(b"half")
    in_progress.write_bytes(b"half")
    long_ago = abandoned.stat().st_mtime - plugin.STALE_TEMPORARY_SECONDS - 60
    os.utime(abandoned, (long_ago, long_ago))
    plugin.prune_previews(directory)
    assert sorted(entry.name for entry in directory.iterdir()) == sorted([stored.name, in_progress.name])


def test_an_image_that_grows_past_the_limit_before_the_copy_is_not_stored(plugin, outside, monkeypatch):
    image = outside / "growing.png"
    image.write_bytes(PNG)
    measured = plugin.local_image

    def measure_then_grow(reference):
        path = measured(reference)
        image.write_bytes(PNG + b"\x00" * plugin.MAX_IMAGE_BYTES)
        return path

    monkeypatch.setattr(plugin, "MAX_IMAGE_BYTES", 64)
    monkeypatch.setattr(plugin, "local_image", measure_then_grow)
    assert transform(plugin, image) is None
    directory = plugin.home / "cache" / "vision-previews"
    assert not directory.exists() or not list(directory.iterdir())


def test_a_failed_copy_returns_the_result_unchanged(plugin, outside, monkeypatch):
    image = outside / "shot.png"
    image.write_bytes(PNG)

    def refuse(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(plugin, "store_preview", refuse)
    assert transform(plugin, image) is None


def test_register_adds_only_the_result_hook(plugin):
    calls = []

    class Context:
        def register_hook(self, name, callback):
            calls.append((name, callback))

    plugin.register(Context())
    assert calls == [("transform_tool_result", plugin._on_transform_tool_result)]
    manifest = (PLUGIN / "plugin.yaml").read_text(encoding="utf-8")
    assert "name: vision-preview" in manifest and "- transform_tool_result" in manifest
