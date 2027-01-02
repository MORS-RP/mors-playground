---
title: MORS Playground
emoji: 🏮
colorFrom: yellow
colorTo: indigo
sdk: gradio
sdk_version: 6.34.0
python_version: "3.12"
app_file: app.py
license: apache-2.0
short_description: Chat with a character; see the MORS trace of every turn
models:
  - mistralai/Mistral-Nemo-Instruct-2407
pinned: false
---

# MORS Playground

Chat with Mara, the barkeep of the Lantern, and see the **trace** of every turn next to it: which lore fired
and why, where each message of the prompt came from, what changed in the chat state, and how the reply was
processed.

"The model is random" is the usual answer when a reply goes wrong. The reply is random; what the app sent to
the model is not. A trace makes that part visible. Read
[Why did that happen? Traces in brief](https://docs.mors-rp.org/guides/traces/) for the idea.

**MORS** (Measurable Open Roleplay Standard) is an open specification for roleplay presets, lorebooks and
traces: one file should behave the same in every app, and every turn should be explainable.
Specifications and conformance tests: <https://github.com/MORS-RP/mors>.

> This is a small **demo engine on draft specifications** (MORS Preset 0.1, Lore 0.1 and the Trace 0.3
> draft), not an app to play in. It shows what a trace can tell you.

## The two modes

**Replay a recorded chat** (the default; no GPU needed). Step through seven turns of a chat that was written by
hand for this demo. Each turn keeps its seed, so the engine rebuilds the same trace every time, from the same
files. On turn 5 Mara forgets that the old mill burned down: the trace shows that the lore entry's key was
further back than the four messages the app scans.

**Live chat.** You write as Ilya. The engine assembles the prompt, the open model
[Mistral-Nemo-Instruct-2407](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407) (Apache-2.0) replies
on a shared ZeroGPU, the engine commits the reply (the `[MOOD: …]` and `[RUMOUR: …]` tags update the chat
state; a `<sign>` becomes a card in the chat) and the trace appears. Every turn records its seed;
*Regenerate with the same seed* asks again with it, and the trace notes whether the reply came back the same.
The preset's options (point of view, muses, trackers…) are a small form, applied on the next turn.
GPU time comes from the visitor's ZeroGPU quota.

## The trace panel

- **Prompt**: every message the model received, with an origin chip: "block main", "history m2",
  "lore Sallow Point". Below it, the lore that reached the prompt and why ("the chat mentioned «docks»",
  "pulled in by another entry").
- **Not in the prompt**: one sentence for each preset block that did not run and each lore entry that did not
  reach the model, for example "its key didn't match in the last 4 messages the app scanned".
- **State**: the chat state before and after the turn, and who wrote each change; a lock next to its value, and
  the writes a lock stopped, when a trace carries them.
- **Reply**: the model's text with the capture matches highlighted and the stripped ranges struck through,
  then the stored text and the display text.
- **Raw JSON**: the turn as a MORS Trace 0.3 (draft) record, and a download of the whole chat's trace.

## What is inside

- `mors_play/`: the engine, in plain Python, with docstrings that point at the spec sections. Lore activation
  (portable policy), preset assembly with MORS Logic, captures and the state commit (history-correct by
  replaying commits), regex transforms, and Trace 0.3 documents. It passes the 83 MORS Lore 0.1 conformance
  cases, all 135 MORS Preset cases (Preset 0.1 revision 19), the 94 MORS State 0.1 cases (draft) and the 775 rows of
  the MORS Logic table (`pytest`), at MORS main `91201a0` (2026-12-28, after the tag `preview-2026-12`). It is one of
  three independent implementations
  that run the same MORS conformance cases. State 0.1 runs as a library and in the case runner; the live chat in the
  app still uses the Preset's own chat state. MORS Lore 0.2 and MORS Chat 0.1 (drafts) are not implemented here yet.
- `data/`: the Lantern preset (the MORS example), Mara's card, the Sallow Point lorebook, the recorded chat
  and its trace. All synthetic, CC0.
- `NOTES.md`: what works, what is out of scope, the model candidates.

## Run it locally

Python 3.12 or newer:

```sh
git clone https://github.com/MORS-RP/mors-playground
cd mors-playground
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python app.py        # replay mode works offline; live mode shows the assembled prompt as a preview without a GPU
pytest -q            # the engine against the vendored MORS conformance cases (tests/fixtures/mors)
```

To run the tests against another MORS checkout, point `MORS_REPO` at it:
`MORS_REPO=../mors pytest -q`. The expected case counts are in `tests/conftest.py`; `MORS_EXPECT_COUNTS` overrides
them. For live mode with a model, install `requirements.txt` as well (torch and transformers).

## Privacy

Chats are not stored. A live chat exists only in the server's memory for your browser session and is gone
when you close it; nothing is logged. The model runs inside this Space, so your messages are not sent to
any other service. A trace you download is written to a temporary file for the download and deleted
within the hour. A trace contains the whole conversation, so think before you share one.

## Links

- MORS specifications and tests: <https://github.com/MORS-RP/mors>
- Documentation: <https://docs.mors-rp.org/>
- Traces in brief: <https://docs.mors-rp.org/guides/traces/>
- Trace 0.3 draft, under discussion: <https://github.com/MORS-RP/mors/pull/10>

Engine: Apache-2.0. Demo content: CC0. See `NOTICE` for what was copied from where.
