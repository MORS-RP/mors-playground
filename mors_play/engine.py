"""A small MORS chat engine for the playground: one chat path, turn by turn.

For each generation: lore activation (Lore §6, portable policy) -> preset assembly (Preset §8) -> the model's
reply (or a recorded one) -> the commit (Preset §9) -> a Trace 0.3 turn. State is history-correct by replay
(S2): the snapshot for a generation is the replay of the commits on the current path.
"""
import json
import os

from . import commit as commit_mod
from .lore import Lorebooks, slot_kind
from .preset import assemble, load_preset, substitute_names
from .trace import build_turn, document, run_inputs
from .util import deep_copy, digest, seed_text

DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")


def load_json(name):
    with open(os.path.join(DATA, name), encoding="utf-8") as f:
        return json.load(f)


class Demo:
    """The demo content: the Lantern preset, Mara's card, the persona and the Sallow Point lorebook."""

    def __init__(self):
        self.preset_raw = load_json("lantern.preset.json")
        cardfile = load_json("mara.card.json")
        self.card = cardfile["card"]
        self.greeting = cardfile["greeting"]
        self.persona = cardfile["persona"]
        self.book = load_json("sallow-point.lore.json")
        self.books = [{"binding": "sallow", "rank": 0, "kind": "chat", "book": self.book}]


class Turn:
    """One generation as the session keeps it."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


class Session:
    """One chat path. `history` holds case-shaped messages: {id, role, name, content, raw?, commit?, activated?}."""

    def __init__(self, demo=None, selections=None, model=None, context_limit=6000, state_level="S2",
                 clock_zone="Europe/London"):
        self.demo = demo or Demo()
        self.P = load_preset(self.demo.preset_raw)
        self.lore = Lorebooks(self.demo.books)
        self.selections = dict(selections or {})
        self.model = model or {"id": "recorded", "context": 8192, "prefill": True, "system_role": True,
                               "reasoning": False}
        self.context_limit = context_limit
        self.state_level = state_level
        self.clock_zone = clock_zone
        self.counter = 0
        self.history = []
        self.turns = []
        greeting = {"id": self._new_id(), "role": "assistant", "kind": "greeting", "name": self.demo.card["name"],
                    "content": self.demo.greeting}
        self.history.append(greeting)

    def _new_id(self):
        i = "m%d" % self.counter
        self.counter += 1
        return i

    @property
    def names(self):
        return {"char": self.demo.card["name"], "user": self.demo.persona["name"]}

    # ---- inputs

    def placed(self):
        """The slots and outlets the preset places (Lore case `placed`, Preset §6.3)."""
        slots, outlets = [], []
        for bd in self.P.blocks:
            if bd.valid and bd.source_from == "lore":
                a = bd.source.get("anchor")
                if a == "named":
                    outlets.append(bd.source.get("outlet"))
                elif a not in ("author_note_top", "author_note_bottom"):
                    slots.append(a)
        return {"slots": slots, "outlets": outlets}

    def lore_sources(self):
        """The texts of Lore's extra scan sources (Lore §6 step 1), after name substitution: `character` is the card
        description, then the personality; `persona` the persona description; `scenario` the card scenario."""
        c, p, n = self.demo.card, self.demo.persona, self.names
        return {"character": substitute_names(c.get("description", ""), n) + "\n"
                + substitute_names(c.get("personality", ""), n),
                "persona": substitute_names(p.get("description", "") or "", n),
                "scenario": substitute_names(c.get("scenario", ""), n)}

    def lore_chat(self, history):
        out = []
        for m in history:
            item = {"id": m["id"], "name": m.get("name") or (self.names["char"] if m["role"] == "assistant"
                                                             else self.names["user"]),
                    "role": m["role"], "text": m.get("content", "")}
            if "activated" in m:
                item["activated"] = m["activated"]
            out.append(item)
        return out

    def gen_input(self, history, seed, gen_type="normal", target=None, clock=None, lore_input=None, reply=None):
        inp = {
            "engine": {"state_level": self.state_level, "allow_overrides": True},
            "options": deep_copy(self.selections),
            "global": {},
            "card": self.demo.card,
            "persona": self.demo.persona,
            "group": None,
            "lore": lore_input or {"anchors": {}, "named": {}, "at_depth": [], "joiner": "\n"},
            "channels": {"summary": ""},
            "author_note": None,
            "memory": "",
            "history": history,
            "model": self.model,
            "gen": {"type": gen_type, "group": False, "speaker": self.names["char"], "target": target},
            "seed": seed_text(seed),
            "clock": clock,
            "budget": {"limit_tokens": self.context_limit, "tokenizer": "codepoints/4"},
        }
        if reply is not None:
            inp["reply"] = reply
        return inp

    # ---- one generation

    def add_user(self, text):
        """A user message as the host stores it (Preset §10.1 stored transforms with input `user`)."""
        snapshot_chat = self.current_state()["chat"]
        opts = self.effective_options()
        stored, recs = commit_mod.stored_user_text(self.P, text, opts, snapshot_chat, self.names)
        msg = {"id": self._new_id(), "role": "user", "name": self.names["user"], "content": stored}
        self.history.append(msg)
        return msg, recs

    def effective_options(self):
        from .preset import resolve_options
        vals, _ = resolve_options(self.P, self.selections, [])
        return vals

    def current_state(self):
        from . import state
        start, states, _ = state.replay(self.P.variables, None, self.history)
        return states[-1] if states else start

    def prepare(self, seed, gen_type="normal", clock=None):
        """Lore and assembly for the next generation (no model call). Returns a pending generation."""
        history = list(self.history)
        target = None
        if gen_type in ("regenerate", "swipe") and history and history[-1]["role"] == "assistant":
            target = history[-1]["id"]
        hist_for_lore = history[:-1] if target else history
        act = self.lore.activate(self.lore_chat(hist_for_lore), seed=seed_text(seed), names=self.names,
                                 placed=self.placed(), author_note=False, greeting=0, sources=self.lore_sources())
        lore_input = act.preset_lore_input()
        inp = self.gen_input(history, seed, gen_type, target, clock, lore_input)
        A = assemble(self.P, inp)
        lore_diags = [d for d in act.diagnostics if d["code"] != "lore.unbound_anchor"]
        return {"inp": inp, "A": A, "act": act, "seed": seed_text(seed), "target": target,
                "lore_diags": lore_diags}

    def complete(self, pending, reply_text, *, status="completed", includes_prefill=False, model_id=None):
        """Commit a reply for a prepared generation, append it to the path and record the trace turn."""
        inp = pending["inp"]
        A = pending["A"]
        rid = self._new_id()
        inp["reply"] = {"id": rid, "text": reply_text, "includes_prefill": includes_prefill, "status": status,
                        "reasoning": None}
        C = commit_mod.commit_reply(self.P, A, inp)
        turn = build_turn(self.P, A, C, inp, seq=len(self.turns) + 1, turn_id="t%d" % (len(self.turns) + 1),
                          act=pending["act"], lore_diags=[_lore_diag(d) for d in pending["lore_diags"]])
        if model_id:
            turn.setdefault("info", {})["model"] = model_id
        if pending["target"]:
            # a regeneration replaces the target on the path
            self.history = [m for m in self.history if m["id"] != pending["target"]]
            self.turns = [t for t in self.turns if (t["turn"].get("reply") or {}).get("message_id")
                          != pending["target"]]
            turn["seq"] = len(self.turns) + 1
        if C.status != "discarded":
            msg = {"id": rid, "role": "assistant", "name": self.names["char"], "content": C.stored,
                   "raw": C.R, "activated": pending["act"].admitted_refs()}
            if C.commit is not None:
                msg["commit"] = C.commit
            self.history.append(msg)
        record = {"turn": turn, "A": A, "C": C, "act": pending["act"], "prefill": A.prefill}
        self.turns.append(record)
        return record

    def preview_turn(self, pending):
        """A `preview` turn (Trace 0.3 §3.3): what would be sent, with no reply and no commit stage."""
        turn = build_turn(self.P, pending["A"], None, pending["inp"], seq=len(self.turns) + 1,
                          turn_id="p%d" % (len(self.turns) + 1), act=pending["act"],
                          lore_diags=[_lore_diag(d) for d in pending["lore_diags"]])
        turn["mode"] = "preview"
        return {"turn": turn, "A": pending["A"], "C": None, "act": pending["act"], "prefill": pending["A"].prefill}

    def drop_trailing_user(self):
        """Remove an unanswered user message at the end of the path (after a preview)."""
        if self.history and self.history[-1]["role"] == "user":
            self.history.pop()

    # ---- documents

    def trace(self, mode="recorded", preview=None):
        """The whole path as one Trace 0.3 document (a final preview turn may end it, Trace 0.3 §3.3)."""
        book = self.demo.book
        books = [{"binding": "sallow", "name": book["book"]["name"], "scope": "chat",
                  "entries": len(book["entries"]), "digest": digest(book)}]
        settings = {"state_level": self.state_level, "allow_overrides": True, "context_limit": self.context_limit,
                    "window": self.model.get("context"), "budget": {}}  # Trace 0.3 §3.4: {} without a lore budget, never null
        start = self.turns[0]["A"].start_state if self.turns else {"chat": {}, "picks": {}}
        inputs = {"card": digest(self.demo.card), "persona": digest(self.demo.persona),
                  "chat": digest(self.history)}
        seed = self.turns[0]["turn"]["seed"] if self.turns else "0"
        turns = [deep_copy(t["turn"]) for t in self.turns]
        if preview is not None:
            turns.append(deep_copy(preview["turn"]))
            seed = seed if self.turns else preview["turn"]["seed"]
            start = preview["A"].start_state if not self.turns else start
        return document(self.P, turns, mode=mode, seed=seed, settings=settings, start_state=start, books=books,
                        with_lore=True, inputs=inputs)


def _lore_diag(d):
    out = {"code": d["code"], "level": d["level"]}
    if "ref" in d and isinstance(d["ref"], str) and "/" in d["ref"]:
        b, _, e = d["ref"].partition("/")
        out["ref"] = {"binding": b, "entry": e}
    data = {k: v for k, v in d.items() if k not in ("code", "level", "ref")}
    if data:
        out["data"] = data
    return out


# ---------------------------------------------------------------- the recorded chat


def load_recording():
    return load_json("recorded-chat.json")


def replay_recording(rec=None, demo=None):
    """Rebuild every turn of the recorded chat from its inputs (seeds, user messages, replies)."""
    rec = rec or load_recording()
    s = Session(demo, selections=rec.get("selections"), model=rec.get("model"),
                context_limit=rec.get("context_limit", 6000))
    for t in rec["turns"]:
        s.add_user(t["user"])
        pending = s.prepare(t["seed"], clock=t.get("clock"))
        s.complete(pending, t["reply"])
    return s
