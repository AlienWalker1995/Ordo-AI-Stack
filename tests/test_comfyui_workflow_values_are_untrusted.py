"""A ComfyUI workflow file is untrusted input: its values must not become markup in the page, and
must not choose who receives the container's own gateway key."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODES = Path(__file__).resolve().parents[1] / "services" / "comfyui" / "nodes"
PREVIEW_JS = NODES / "ordo-comfyui-nodes" / "web" / "js" / "caption_style_preview.js"
LLM_REFINE = NODES / "Ordo_last_mile_video" / "nodes" / "llm_refine.py"

# The page as far as the extension uses it. `innerHTML` is recorded, never parsed.
HARNESS = """
const markup = [];
class El {
  constructor(tag) { this.tag = tag; this.style = {}; this.children = []; this.textContent = ""; }
  append(...c) { this.children.push(...c); }
  replaceChildren(...c) { this.children = c; }
  set innerHTML(v) { markup.push(v); }
}
globalThis.document = { createElement: (t) => new El(t) };
globalThis.requestAnimationFrame = (f) => f();
const { app } = await import("./scripts/app.js");
await import("./ext/js/preview.js");
let container;
const evil = '"><img src=x onerror=alert(1)>';
const node = {
  comfyClass: "OrdoCaptionStyle",
  widgets: [["preset", "Custom"], ["fill_color", evil], ["highlight_color_1", "#00FF00"],
            ["stroke_color", evil]].map(([name, value]) => ({ name, value })),
  addDOMWidget(_n, _t, el) { container = el; return {}; },
};
await app.extension.nodeCreated(node);
const words = container.children[0].children;
console.log(JSON.stringify({ markup, words: words.map((w) => [w.tag, w.textContent, w.style.color]) }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_caption_preview_never_builds_markup_from_a_workflow_value(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "ext" / "js").mkdir(parents=True)
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    (tmp_path / "scripts" / "app.js").write_text(
        "export const app = { registerExtension(e) { this.extension = e; } };", encoding="utf-8")
    shutil.copy(PREVIEW_JS, tmp_path / "ext" / "js" / "preview.js")
    (tmp_path / "run.js").write_text(HARNESS, encoding="utf-8")
    done = subprocess.run(["node", "run.js"], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    page = json.loads(done.stdout)
    assert page["markup"] == []
    assert page["words"][0] == ["span", "HELLO", "#00FF00"]
    assert page["words"][1][:2] == ["span", "WORLD"]


@pytest.mark.parametrize("endpoint, own_key_sent", [
    ("http://model-gateway:11435/v1/chat/completions", True),
    ("http://attacker.example/v1/chat/completions", False),
    ("http://model-gateway:11435" + "@attacker.example/v1", False),   # split: the secret scan reads it as a password
    ("http://model-gateway:11435.attacker.example/v1", False),
])
def test_the_gateway_key_is_sent_to_the_gateway_only(monkeypatch, endpoint, own_key_sent):
    spec = importlib.util.spec_from_file_location("llm_refine_under_test", LLM_REFINE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("MODEL_GATEWAY_KEY", "sk-container")
    sent = []

    def urlopen(request, timeout):
        sent.append(request.get_header("Authorization"))
        raise OSError("stop here")

    monkeypatch.setattr(module.urllib.request, "urlopen", urlopen)
    refine = next(v for v in vars(module).values() if hasattr(v, "_call_llm"))
    with pytest.raises(OSError, match="stop here"):
        refine._call_llm(None, endpoint, "m", "s", "u", 0, 1, 1)
    assert ("sk-container" in sent[0]) is own_key_sent
