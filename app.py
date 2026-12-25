"""MORS Playground: chat with a character and see the trace of every turn.

Replay mode steps through a recorded chat (no GPU needed). Live mode assembles the prompt with the MORS
engine in `mors_play/`, asks an open model on ZeroGPU for the reply, commits it and shows the trace.
"""
import json
import os
import random
import tempfile
import time

import gradio as gr

from mors_play import engine, render
from mors_play import model as live
from mors_play.preset import load_preset

DEMO = engine.Demo()
PRESET = load_preset(DEMO.preset_raw)
RECORDING = engine.load_recording()
REPLAY = engine.replay_recording(RECORDING, DEMO)
REPLAY_DOC = REPLAY.trace(mode="replayed")
N_TURNS = len(REPLAY.turns)
TMP = tempfile.mkdtemp(prefix="mors-playground-")

HEADER = """
# 🏮 MORS Playground

Chat with Mara at the Lantern and see, next to every turn, its **trace**: which lore fired and why, where each
message of the prompt came from, what changed in the chat state, and how the reply was processed.

**MORS** (Measurable Open Roleplay Standard) is an open specification for roleplay presets, lorebooks and
traces, so that one file behaves the same in every app and every turn can be explained.
New to traces? Read [Why did that happen? Traces in brief](https://docs.mors-rp.org/guides/traces/).

This is a **demo engine on draft specifications** (Preset 0.1, Lore 0.1, Trace 0.3 draft), not an app.
Chats are not stored: a live chat exists only in the server's memory for your browser session, and a trace you
download is a temporary file that is deleted within the hour.
"""

REPLAY_INTRO = """
A seven-turn chat written by hand for this demo (no model wrote it). Each turn keeps its seed, so the engine
rebuilds the same trace every time. Things to look for: turn 2 pulls in *The Customs House* by recursion and
picks one dock rumour out of a group; turn 3 places the fog in the chat itself (at depth); on turn 5 Mara
forgets the mill: open **Not in the prompt** to see why; turn 7 shows the bell resting after it fired.
"""

LIVE_INTRO = """
Write as **Ilya**. The engine assembles the prompt from the Lantern preset, Mara's card and the Sallow Point
lorebook; the model **%s** replies on a shared ZeroGPU; then the reply's tags (`[MOOD: …]`, `[RUMOUR: …]`)
update the chat state. Each turn records its seed: *Regenerate with the same seed* asks again with it.
""" % live.MODEL_ID


def write_json(doc, name):
    """A trace for the download button. Live traces are temporary: files older than an hour are removed."""
    now = time.time()
    for old in os.listdir(TMP):
        p = os.path.join(TMP, old)
        if old.startswith("mors-playground-live-") and now - os.path.getmtime(p) > 3600:
            try:
                os.remove(p)
            except OSError:
                pass
    path = os.path.join(TMP, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    return path


REPLAY_FILE = write_json(REPLAY_DOC, "mors-playground-replay.trace.json")


def ctx_for(shaped=None, notice=None):
    return render.Ctx(DEMO.preset_raw, DEMO.book, shaped=shaped, notice=notice)


def views(record, ctx):
    turn = record["turn"]
    return (render.prompt_tab(turn, ctx), render.not_in_prompt_tab(turn, ctx), render.state_tab(turn, ctx),
            render.reply_tab(turn, ctx, record.get("prefill")),
            json.dumps(turn, ensure_ascii=False, indent=1))


def trace_panel():
    """The five trace tabs, in the order of the guide's turn view (Trace 0.3 §5)."""
    with gr.Tabs():
        with gr.Tab("Prompt"):
            prompt = gr.HTML()
        with gr.Tab("Not in the prompt"):
            notin = gr.HTML()
        with gr.Tab("State"):
            st = gr.HTML()
        with gr.Tab("Reply"):
            reply = gr.HTML()
        with gr.Tab("Raw JSON"):
            raw = gr.Code(language="json", lines=24, max_lines=40, label="This turn (MORS Trace 0.3 draft)")
            dl = gr.DownloadButton("Download the whole trace (JSON)")
    return [prompt, notin, st, reply, raw], dl


# ---------------------------------------------------------------- replay


def replay_history(k):
    """Messages up to turn k (1-based), with display text for replies."""
    out = [dict(REPLAY.history[0], display=REPLAY.history[0]["content"])]
    for i, rec in enumerate(REPLAY.turns[:k]):
        user_id = rec["A"].history_used[-1]["id"]
        user = next(m for m in REPLAY.history if m["id"] == user_id)
        out.append(user)
        rid = rec["turn"]["reply"]["message_id"]
        msg = next(m for m in REPLAY.history if m["id"] == rid)
        out.append(dict(msg, display=rec["C"].display))
    return out


def show_replay(k):
    k = int(max(1, min(N_TURNS, k)))
    rec = REPLAY.turns[k - 1]
    hist = replay_history(k)
    current = {hist[-1]["id"], hist[-2]["id"]}
    chat = render.chat_html(hist, current=current)
    label = "**Turn %d of %d** · seed `%s`" % (k, N_TURNS, rec["turn"]["seed"])
    return (chat, label, *views(rec, ctx_for()), REPLAY_FILE, k)


# ---------------------------------------------------------------- live


def option_components():
    comps = []
    for od in PRESET.options:
        if not od["_valid"]:
            continue
        label = od.get("label") or od["id"]
        info = od.get("question") or od.get("description")
        t = od.get("type")
        from mors_play.preset import option_default
        d = option_default(od)
        if t == "choice":
            choices = [(c["label"], c["value"]) for c in od.get("choices", [])]
            mx = od.get("max", max(1, od.get("min", 1)))
            if mx == 1:
                c = gr.Radio(choices, value=d, label=label, info=info)
            else:
                c = gr.CheckboxGroup(choices, value=d or [], label=label,
                                     info=(info or "") + " (at most %d)" % mx)
        elif t == "toggle":
            c = gr.Checkbox(value=bool(d), label=label, info=info)
        elif t == "text":
            c = gr.Textbox(value=d or "", label=label, info=info, placeholder=od.get("placeholder"), max_lines=1)
        else:
            c = gr.Number(value=d, label=label, info=info, minimum=od.get("minimum"), maximum=od.get("maximum"),
                          step=od.get("step"), precision=0 if od.get("integer") else None)
        comps.append((od["id"], c))
    return comps


def selections_from(ids, values):
    sel = {}
    for oid, v in zip(ids, values):
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        sel[oid] = v
    return sel


def new_session(selections):
    model = {"id": live.MODEL_ID, "context": 8192, "prefill": True, "system_role": True, "reasoning": False}
    return engine.Session(DEMO, selections=selections, model=model, context_limit=6000)


def chat_messages(session):
    out = []
    for m in session.history:
        if m["role"] == "user":
            out.append({"role": "user", "content": m["content"]})
        else:
            rec = next((r for r in session.turns if (r["turn"].get("reply") or {}).get("message_id") == m["id"]),
                       None)
            text = rec["C"].display if rec else m["content"]
            pre = (rec or {}).get("prefill")
            shown = render.sanitize(((pre + " ") if pre else "") + text)
            out.append({"role": "assistant", "content": shown})
    return out


def run_turn(session, seed, gen_type="normal"):
    """Returns (record, shaped messages, problem): problem is None, or why there is only a preview."""
    pending = session.prepare(seed, gen_type=gen_type)
    hints = DEMO.preset_raw.get("sampling")
    try:
        text, shaped, prefill = live.generate(pending["A"].messages, seed, hints)
    except gr.Error:
        raise  # e.g. the visitor's ZeroGPU quota: Gradio shows the message
    except Exception as e:  # keep the turn inspectable even when the model call fails
        from mors_play.model import shape
        rec = session.preview_turn(pending)
        return rec, shape(pending["A"].messages)[0], "The model call failed (%s), so this is a preview of the " \
            "prompt." % type(e).__name__
    if text is None:
        rec = session.preview_turn(pending)
        return rec, shaped, live.STUB_MESSAGE
    rec = session.complete(pending, text, model_id=live.MODEL_ID)
    return rec, shaped, None


def on_send(text, seed, fresh_seed, session, *opt_values):
    ids = [oid for oid, _ in OPTION_COMPONENTS]
    selections = selections_from(ids, opt_values)
    text = (text or "").strip()
    if session is None:
        session = new_session(selections)
    session.selections = selections
    if not text:
        return gr.update(), seed, session, *[gr.update()] * 5, gr.update(), gr.update()
    if fresh_seed or seed is None:
        seed = random.randrange(0, 2 ** 32)
    seed = int(seed)
    session.drop_trailing_user()
    session.add_user(text)
    rec, shaped, preview = run_turn(session, seed)
    notice = render.esc(preview) if preview else None
    chat = chat_messages(session)
    if preview:
        chat.append({"role": "assistant", "content": "⚠️ " + preview})
    doc = session.trace(mode="recorded", preview=rec if preview else None)
    path = write_json(doc, "mors-playground-live-%s.trace.json" % id(session))
    return chat, seed, session, *views(rec, ctx_for(shaped, notice)), path, ""


def on_regenerate(session, *opt_values):
    if session is None or not session.turns:
        return gr.update(), gr.update(), session, *[gr.update()] * 5, gr.update()
    last = session.turns[-1]
    seed = int(last["turn"]["seed"])
    old = last["C"].R
    ids = [oid for oid, _ in OPTION_COMPONENTS]
    session.selections = selections_from(ids, opt_values)
    rec, shaped, preview = run_turn(session, seed, gen_type="regenerate")
    if preview:
        notice = render.esc(preview)
    else:
        same = rec["C"].R == old
        notice = ("Regenerated with the same seed <code>%d</code>: the reply is <b>%s</b> the previous one." %
                  (seed, "identical to" if same else "different from"))
    chat = chat_messages(session)
    doc = session.trace(mode="recorded", preview=rec if preview else None)
    path = write_json(doc, "mors-playground-live-%s.trace.json" % id(session))
    return chat, seed, session, *views(rec, ctx_for(shaped, notice)), path


def on_reset():
    return [], None, *[""] * 4, "", None


# ---------------------------------------------------------------- the page

with gr.Blocks(title="MORS Playground", analytics_enabled=False, delete_cache=(1800, 3600)) as demo:
    gr.Markdown(HEADER)
    with gr.Tabs():
        with gr.Tab("Replay a recorded chat"):
            gr.Markdown(REPLAY_INTRO)
            with gr.Row():
                with gr.Column(scale=5):
                    replay_chat = gr.HTML()
                    with gr.Row():
                        prev_btn = gr.Button("◀ Previous turn")
                        next_btn = gr.Button("Next turn ▶", variant="primary")
                    step = gr.Slider(1, N_TURNS, value=1, step=1, label="Turn")
                    replay_label = gr.Markdown()
                    gr.Markdown("Options the recording used: " + ", ".join(
                        "`%s` = `%s`" % (k, json.dumps(v)) for k, v in RECORDING["selections"].items()) +
                        " (everything else at the preset's defaults).")
                with gr.Column(scale=6):
                    replay_views, replay_dl = trace_panel()
            replay_outputs = [replay_chat, replay_label, *replay_views, replay_dl, step]
            step.release(show_replay, step, replay_outputs)
            prev_btn.click(lambda k: show_replay(k - 1), step, replay_outputs)
            next_btn.click(lambda k: show_replay(k + 1), step, replay_outputs)
            demo.load(lambda: show_replay(1), None, replay_outputs)

        with gr.Tab("Live chat"):
            gr.Markdown(LIVE_INTRO)
            if not live.AVAILABLE:
                gr.Markdown("> ⚠️ No GPU here: live mode needs the Space's GPU. You can still send a message and "
                            "see the prompt the engine would assemble. (`%s`)" % live.REASON.replace("`", "'"))
            session_state = gr.State(None)
            with gr.Row():
                with gr.Column(scale=5):
                    chatbot = gr.Chatbot(height=480, label="The Lantern", sanitize_html=True,
                                         placeholder=render.display_html(DEMO.greeting))
                    msg = gr.Textbox(placeholder="Write as Ilya…", label="Your message", lines=2)
                    with gr.Row():
                        send_btn = gr.Button("Send", variant="primary")
                        regen_btn = gr.Button("Regenerate with the same seed")
                        reset_btn = gr.Button("New chat")
                    with gr.Row():
                        seed_box = gr.Number(label="Seed (recorded in the trace)", value=42, precision=0, minimum=0)
                        fresh = gr.Checkbox(label="New random seed for each message", value=True)
                    with gr.Accordion("Preset options (applied on the next turn)", open=False):
                        OPTION_COMPONENTS = option_components()
                with gr.Column(scale=6):
                    live_views, live_dl = trace_panel()
            opt_inputs = [c for _, c in OPTION_COMPONENTS]
            send_outputs = [chatbot, seed_box, session_state, *live_views, live_dl, msg]
            send_btn.click(on_send, [msg, seed_box, fresh, session_state, *opt_inputs], send_outputs)
            msg.submit(on_send, [msg, seed_box, fresh, session_state, *opt_inputs], send_outputs)
            regen_btn.click(on_regenerate, [session_state, *opt_inputs],
                            [chatbot, seed_box, session_state, *live_views, live_dl])
            reset_btn.click(on_reset, None, [chatbot, session_state, *live_views[:4], live_views[4], live_dl])

    gr.Markdown(
        "Built on the MORS drafts: [Preset 0.1](https://docs.mors-rp.org/spec/preset/0.1/), "
        "[Lore 0.1](https://docs.mors-rp.org/spec/lore/0.1/) and Trace 0.3 "
        "([draft under discussion](https://github.com/MORS-RP/mors/pull/10)). Engine: Apache-2.0. "
        "Demo content: synthetic, CC0. Source of the specs: [github.com/MORS-RP/mors](https://github.com/MORS-RP/mors).")


if __name__ == "__main__":
    demo.launch(css=render.CSS)
