"""MORS Preset 0.1 revision 16: the preset as the host of MORS State 0.1 (State §15.1, Preset §9).

The Preset engine (`preset.py`, `commit.py`) keeps its assembly and its trace records and takes its state from
`chatstate.py`, the MORS State engine, instead of the revision 15 model in `state.py`:

- `preset_doc(raw)`: the preset's State members as a State document (owner `chat`), with State's static checks;
- `Host(P, inp)`: the binding (the preset and the case's `books`), the chat (its `start` and its history) and the
  engine's level; the snapshot for a generation (§8.1 step 2, §8.2), the lore part (§8.1 step 3), the write hook for
  `#set` (§9.2, §9.3), the reply's commit and the state after it (§9.4, §9.5).
"""
import os
import json

from . import chatstate
from .chatstate import Binding, Chat, Ctx, Doc, OpError, St, conform, initial_value, parse_path, var_text
from .util import deep_copy

STATE_MEMBERS = ("state_version", "variables", "captures", "uses", "migrations")


def preset_doc(raw):
    decl = {k: raw[k] for k in STATE_MEMBERS if k in raw}
    return Doc("preset", decl, doc_id=raw.get("id"), name=raw.get("name"),
               requires=(raw.get("requires") or {}).get("state"), raw=raw)


def book_doc(b, case_dir=None):
    """A case's bound book (FORMAT `books`): `{binding, kind, rank, book: {path} | {inline}}`."""
    ref = b.get("book") or {}
    if "inline" in ref:
        bk = deep_copy(ref["inline"])
    else:
        with open(os.path.join(case_dir or ".", ref["path"]), encoding="utf-8") as f:
            bk = json.load(f)
    meta = bk.get("book") or {}
    decl = meta.get("state") or {}
    return Doc("lore", decl, doc_id=meta.get("id") or meta.get("name"), binding=b["binding"], rank=b.get("rank", 0),
               name=meta.get("name"), entries=bk.get("entries") or [], requires=decl.get("level"), raw=bk)


def messages_from(history):
    """The case's history as the State chat holds it; each swipe knows where its record is in the case file."""
    out = []
    for i, h in enumerate(history or []):
        if "swipes" in h:
            sws = [{"content": s.get("content"), "raw": s.get("raw"), "commit": deep_copy(s.get("commit") or {}),
                    "manual": deep_copy(s.get("manual") or []), "where": "/history/%d/swipes/%d" % (i, j)}
                   for j, s in enumerate(h["swipes"])]
            has = True
            own = deep_copy(h.get("manual") or [])  # the message's own manual commits, of scope `message`
        else:
            sws = [{"content": h.get("content"), "raw": h.get("raw"), "commit": deep_copy(h.get("commit") or {}),
                    "manual": deep_copy(h.get("manual") or []), "where": "/history/%d" % i}]
            has = False
            own = []
        role = h.get("role", "assistant")
        out.append({"id": h["id"], "role": role, "greeting": h.get("kind") == "greeting", "name": h.get("name"),
                    "active": h.get("active", 0), "has_swipes": has, "swipes": sws, "manual": own,
                    "mwhere": "/history/%d/manual" % i})
    return out


class CaseChat(Chat):
    """A chat whose initial values may be given by the case (FORMAT `state`: taken as given, not conformed)."""

    given = None

    def initial(self, ctx):
        st = St()
        g = self.given or {}
        for o in self.b.owners:
            vals = {n: initial_value(v) for n, v in o.vars.items()}
            src = g.get("chat") if o.key == "chat" else (g.get("namespaces") or {}).get(o.key)
            for n, v in (src or {}).items():
                vals[n] = deep_copy(v)
            st.ns[o.key] = vals
        st.picks = deep_copy(g.get("picks") or {})
        st.locked = set(g.get("locked") or [])
        return st


def state_view(st, binding, s0_defaults=None):
    """A state as a case writes it (FORMAT): {chat, picks}, with `namespaces` and `locked` only when present."""
    out = {"chat": deep_copy(st.ns.get("chat", {})), "picks": deep_copy(st.picks)}
    ns = {o.key: deep_copy(st.ns.get(o.key, {})) for o in binding.owners if o.key != "chat"}
    if ns:
        out["namespaces"] = ns
    if st.locked:
        out["locked"] = sorted(st.locked, key=chatstate.u16_key)
    return out


class Host:
    """The State side of one generation of a preset case (or of the live chat)."""

    def __init__(self, P, inp, case_dir=None):
        self.P = P
        engine_in = inp.get("engine") or {}
        level = engine_in.get("state_level", "S2")
        self.engine = {"level": level}
        if engine_in.get("state_window") is not None:
            self.engine["window"] = engine_in["state_window"]
        self.level = level
        self.s0 = level == "S0"
        self.books = [book_doc(b, case_dir) for b in inp.get("books") or []]
        self.binding = Binding(P.state_doc, self.books, [], self.engine)
        self.chat = CaseChat(self.binding, self.engine, inp.get("start"), messages_from(inp.get("history")))
        self.chat.given = inp.get("state")
        self.load_diags = []
        for b in self.books:
            self.load_diags.extend(b.load_diags)
        self.bind_diags = list(self.binding.diags)

    # ---- states

    def derive(self, upto, ctx=None):
        return self.chat.derive(upto=upto, ctx=ctx or Ctx())

    def snapshot(self, upto, cont_target=None, ctx=None):
        """§8.1 step 2: the state for the history before `upto`; for a continue, the target's template part and picks
        and then its manual commits on top (§8.2)."""
        ctx = ctx or Ctx()
        st = self.derive(upto, ctx)
        if cont_target is not None and not self.s0:
            m = self.chat.msgs[cont_target]
            sw = Chat.active(m)
            c = sw.get("commit") or {}
            base = st.copy()
            self.chat.replay_one_by_one(st, c.get("template"), "preset", self.binding.preset, base, ctx,
                                        sw["where"] + "/commit/template", m["id"])
            for k, v in (c.get("picks") or {}).items():
                st.picks[k] = deep_copy(v)
            self.chat.apply_message_manuals(st, m, ctx)
        return st

    def view(self, st):
        return state_view(st, self.binding)

    def start_state(self):
        """The state before the first message (MORS Trace 0.3 `run.start_state`): the initial values and the start
        seeds; the start-state manual commits replay after the opening greetings' commits (State §8.1)."""
        if self.s0:
            return self.derive(0)
        ctx = Ctx()
        st = self.chat.initial(ctx)
        self.chat.replay_one_by_one(st, self.chat.start.get("seeds"), "card", None, None, ctx, "/start/seeds", None)
        return st

    # ---- lore part (§8.1 step 3)

    def lore_refs(self, lore_in):
        refs = []
        for slot_list in list((lore_in.get("anchors") or {}).values()) + list((lore_in.get("named") or {}).values()) + \
                [lore_in.get("at_depth") or []]:
            for e in slot_list or []:
                b = e.get("binding")
                doc = self.binding.book_by_binding.get(b) if b else None
                if doc is not None and any(x.get("id") == e.get("id") for x in doc.entries):
                    refs.append("%s/%s" % (b, e["id"]))
        return list(dict.fromkeys(refs))

    def stage_lore(self, refs, work, base, ctx):
        return self.chat.make_lore(refs, work, base, ctx)

    # ---- reads (§7.3)

    def roots(self, st):
        """The `chat` and `state` roots of an expression: the preset's namespace, and one member per key in `uses`
        (an empty map for a key no bound owner holds, so its variables read `null`, State §4.2). The maps are the
        state's own, so writes made through the hook are seen at once."""
        chat = st.ns.setdefault("chat", {})
        state = {}
        for dep in self.P.state_doc.decl.get("uses") or []:
            k = dep.get("namespace")
            if k and k != "chat":
                state[k] = st.ns[k] if k in st.ns else {}
        return chat, state
