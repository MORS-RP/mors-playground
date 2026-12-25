"""The Gradio app builds without a GPU; live mode falls back to a preview; the renderers are safe."""
import importlib
import json
import sys
import types

import pytest

from mors_play import model, render
from mors_play.trace import validate


@pytest.fixture(scope="module")
def app():
    sys.modules.pop("spaces", None)
    return importlib.import_module("app")


def test_blocks_build_without_gpu(app):
    import gradio as gr
    assert isinstance(app.demo, gr.Blocks)
    assert app.live.AVAILABLE is False


def test_model_falls_back_with_a_fake_spaces_module(monkeypatch):
    """With `spaces` mocked but no torch/transformers, generation is the stub."""
    fake = types.ModuleType("spaces")
    fake.GPU = lambda *a, **k: (lambda f: f)
    monkeypatch.setitem(sys.modules, "spaces", fake)
    m = importlib.reload(model)
    try:
        assert m.AVAILABLE is False
        text, shaped, prefill = m.generate([{"role": "system", "content": "s"}, {"role": "user", "content": "u"}], 1)
        assert text is None and "GPU" in m.STUB_MESSAGE
    finally:
        monkeypatch.delitem(sys.modules, "spaces")
        importlib.reload(model)


def test_replay_views_every_turn(app):
    for k in range(1, app.N_TURNS + 1):
        out = app.show_replay(k)
        assert "Turn %d of %d" % (k, app.N_TURNS) in out[1]
        json.loads(out[6])  # raw JSON tab


def test_live_send_without_gpu_gives_a_preview(app):
    vals = [c.value for _, c in app.OPTION_COMPONENTS]
    res = app.on_send("Is the stew any good tonight?", 11, False, None, *vals)
    chat, seed, session = res[0], res[1], res[2]
    assert seed == 11 and "GPU" in chat[-1]["content"]
    assert "block main" in res[3]
    with open(res[8], encoding="utf-8") as f:
        doc = json.load(f)
    assert validate(doc) == [] and doc["turns"][-1]["mode"] == "preview"


def test_invalid_option_selection_is_reported(app):
    """Three muses where the preset allows two: the engine falls back and the trace says why (Preset §4.2)."""
    ids = [oid for oid, _ in app.OPTION_COMPONENTS]
    vals = [c.value for _, c in app.OPTION_COMPONENTS]
    vals[ids.index("muses")] = ["cartographer", "cook", "liar"]
    res = app.on_send("Hello", 3, False, None, *vals)
    doc = json.loads(res[7])
    codes = [d["code"] for d in doc["assembly"]["diagnostics"]]
    assert "option.invalid_selection" in codes
    assert doc["assembly"]["options"]["muses"] == ["cook"]


def test_live_turn_with_a_mocked_model(app, monkeypatch):
    """The live path end to end with a fake model: commit, display text, then regenerate with the same seed."""
    def fake_generate(messages, seed, hints=None, max_new_tokens=None):
        chat, prefill = model.shape(messages)
        return ("Mara slides a bowl across. <sign>Soup: 1 coin</sign>\n[MOOD: busy] [RUMOUR: seed %d]" % seed,
                chat, prefill)
    monkeypatch.setattr(app.live, "generate", fake_generate)
    vals = [c.value for _, c in app.OPTION_COMPONENTS]
    res = app.on_send("A bowl of soup, please.", 77, False, None, *vals)
    chat, session = res[0], res[2]
    assert '<div class="sign"' in chat[-1]["content"] and "[MOOD" not in chat[-1]["content"]
    turn = json.loads(res[7])
    assert turn["commit"]["state_after"]["chat"]["mood"] == "busy"
    assert turn["seed"] == "77"
    again = app.on_regenerate(session, *vals)
    assert "identical to" in again[3]
    rturn = json.loads(again[7])
    assert rturn["generation"] == "regenerate" and rturn["seed"] == "77"
    with open(again[8], encoding="utf-8") as f:
        assert validate(json.load(f)) == []


def test_shape_for_strict_chat_templates():
    msgs = [{"role": "system", "content": "a"}, {"role": "system", "content": "b"},
            {"role": "assistant", "content": "greeting"}, {"role": "user", "content": "hi"},
            {"role": "system", "content": "note"}, {"role": "assistant", "content": "Pre"}]
    chat, prefill = model.shape(msgs)
    assert chat[0] == {"role": "system", "content": "a\n\nb"}
    roles = [m["role"] for m in chat[1:]]
    assert roles == ["user", "assistant", "user", "assistant"] and prefill == "Pre"
    assert chat[3]["content"] == "hi\n\n[note]"


def test_sanitizer_drops_scripts_and_handlers():
    out = render.sanitize('<div class="sign" onclick="x()">ok</div><script>alert(1)</script><a href="javascript:1">l</a>')
    assert "<script>" not in out and "onclick" not in out and "<a " not in out
    assert '<div class="sign">ok</div>' in out
