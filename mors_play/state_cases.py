"""MORS State 0.1 conformance: the `mors.state.case` 0.1 runner and comparator (tests/FORMAT.md).

`run_state_case(case)` binds the case's documents, builds the chat (its start and its path), applies the one step and
returns what `expect` may list: `state`, `commit`, `stored`, `path`, `start`, `output`, `export` and `diagnostics`.
`compare_state(expect, result)` applies FORMAT's rules for each member.
"""
import copy
import json
import os

from .chatstate import Binding, Chat, Ctx, Doc, is_message_scope, json_eq, manual_seq
from .util import deep_copy

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_SCHEMA = os.path.join(os.path.dirname(HERE), "data", "schemas", "state-0.1.schema.json")
_VALIDATOR = None


def state_validator():
    global _VALIDATOR
    if _VALIDATOR is None:
        import jsonschema
        with open(STATE_SCHEMA, encoding="utf-8") as f:
            _VALIDATOR = jsonschema.Draft202012Validator(json.load(f))
    return _VALIDATOR


def _ref(ref, case_dir):
    """`{path}` (relative to the case file) or `{inline}`."""
    if ref is None:
        return None
    if "inline" in ref:
        return copy.deepcopy(ref["inline"])
    with open(os.path.join(case_dir, ref["path"]), encoding="utf-8") as f:
        return json.load(f)


def load_state_case(path):
    """A case with its documents read: `_preset`, `_books`, and for a `bind` or `import` step its documents."""
    with open(path, encoding="utf-8") as f:
        case = json.load(f)
    d = os.path.dirname(os.path.abspath(path))
    case["_preset"] = _ref(case["preset"], d)
    case["_books"] = [dict(b, _book=_ref(b["book"], d)) for b in case.get("books") or []]
    step = case["step"]
    if step["kind"] == "bind":
        if "preset" in step:
            step["_preset"] = _ref(step["preset"], d)
        if "books" in step:
            step["_books"] = [dict(b, _book=_ref(b["book"], d)) for b in step["books"]]
    if step["kind"] == "import":
        step["_document"] = _ref(step["document"], d)
    return case


def make_preset(doc):
    return Doc("preset", doc, doc_id=doc.get("id"), name=doc.get("name"),
               requires=(doc.get("requires") or {}).get("state"), raw=doc)


def make_book(b):
    bk = b["_book"]
    meta = bk.get("book") or {}
    decl = meta.get("state") or {}
    return Doc("lore", decl, doc_id=meta.get("id") or meta.get("name"), binding=b["binding"], rank=b.get("rank", 0),
               name=meta.get("name"), entries=bk.get("entries") or [], requires=decl.get("level"), raw=bk)


def make_agent(a):
    return Doc("agent", a.get("declarations") or {}, doc_id=a["key"], key=a["key"], cont=a.get("continue", True),
               raw=a)


def messages_from(history):
    """The case's path as the chat holds it; each swipe knows where its record is in the case file. A message
    without `commit` has an empty commit (FORMAT); only a stopped generation holds none (`None`)."""
    out = []
    for i, h in enumerate(history or []):
        if "swipes" in h:
            sws = [{"content": s.get("content"), "raw": s.get("raw"), "commit": deep_copy(s.get("commit") or {}),
                    "manual": deep_copy(s.get("manual") or []),
                    "card_greeting": s.get("card_greeting", h.get("card_greeting")),
                    "where": "/history/%d/swipes/%d" % (i, j)} for j, s in enumerate(h["swipes"])]
            has = True
            own = deep_copy(h.get("manual") or [])  # the message's own manual commits, of scope `message` (FORMAT)
        else:
            sws = [{"content": h.get("content"), "raw": h.get("raw"), "commit": deep_copy(h.get("commit") or {}),
                    "manual": deep_copy(h.get("manual") or []), "card_greeting": h.get("card_greeting"),
                    "where": "/history/%d" % i}]
            has = False
            own = []  # a message without swipes keeps every manual commit on its one version (chatstate.manual_seq)
        out.append({"id": h["id"], "role": h["role"], "greeting": h.get("kind") == "greeting", "name": h.get("name"),
                    "active": h.get("active", 0), "has_swipes": has, "swipes": sws, "manual": own,
                    "mwhere": "/history/%d/manual" % i})
    return out


def path_item(chat, m):
    """A path item (FORMAT): for its active swipe `commit`, `manual` and `stored`; `message_manual`, the message's own
    manual commits of scope `message`. A message without swipes has one version, which holds every manual commit."""
    seq = [mc for _, mc in manual_seq(m)]
    own = [mc for mc in seq if is_message_scope(mc)]
    sw = chat.active(m)
    return {"id": m["id"], "active": m.get("active", 0), "commit": deep_copy(sw.get("commit")),
            "manual": deep_copy(seq if not m.get("has_swipes") else [mc for mc in seq if not is_message_scope(mc)]),
            "message_manual": deep_copy(own), "stored": sw.get("content")}


def _dedupe(diags):
    """A replay report (`state.replay`, `state.migrate`) is expected once (FORMAT)."""
    out, seen = [], []
    for d in diags:
        if d["code"] in ("state.replay", "state.migrate"):
            key = json.dumps({k: d.get(k) for k in ("code", "id", "path", "data")}, sort_keys=True)
            if key in seen:
                continue
            seen.append(key)
        out.append(d)
    return out


def run_state_case(case):
    engine = case["engine"]
    preset = make_preset(case["_preset"])
    books = [make_book(b) for b in case["_books"]]
    agents = [make_agent(a) for a in case.get("agents") or []]
    binding = Binding(preset, books, agents, engine)
    diags = []
    for doc in binding.docs:
        diags.extend(doc.load_diags)
    diags.extend(binding.diags)
    chat = Chat(binding, engine, case.get("start"), messages_from(case.get("history")), card=case.get("card"),
                cards=case.get("cards"))
    step = case["step"]
    kind = step["kind"]
    res = {}
    target = None  # the step's message (FORMAT `commit`, `stored`)
    no_commit = False
    if kind == "send":
        target = chat.step_send(step)
    elif kind == "greeting":
        target = chat.step_greeting(step)
    elif kind == "reply":
        i, _, _ = chat.step_reply(step)
        if step.get("status") == "failed":
            no_commit = True
        else:
            target = i
    elif kind == "select_swipe":
        target = chat.step_select_swipe(step)
    elif kind == "edit":
        target = chat.step_edit(step)
    elif kind == "reprocess":
        target = chat.step_reprocess(step)
    elif kind == "manual":
        chat.step_manual(step)
    elif kind == "delete":
        chat.step_delete(step)
    elif kind == "fork":
        chat.step_fork(step)
    elif kind == "rebuild":
        chat.step_rebuild(step)
    elif kind == "bind":
        np = make_preset(step["_preset"]) if "_preset" in step else binding.preset
        nb = [make_book(b) for b in step["_books"]] if "_books" in step else binding.books
        na = [make_agent(a) for a in step["agents"]] if "agents" in step else binding.agents
        for doc, brought in ((np, "_preset" in step),):
            if brought:
                diags.extend(doc.load_diags)
        if "_books" in step:
            for doc in nb:
                diags.extend(doc.load_diags)
        if "agents" in step:
            for doc in na:
                diags.extend(doc.load_diags)
        nbind = Binding(np, nb, na, engine)
        chat.rebind(nbind, dict(chat.recorded))
        diags.extend(nbind.diags)
        if "card" in step:
            chat.card, chat.cards = step["card"], None
        if "cards" in step:
            chat.cards, chat.card = step["cards"], None
    elif kind == "import":
        doc = step["_document"]
        ok = not list(state_validator().iter_errors(doc))
        chat.import_doc(doc, ok)
    elif kind == "export":
        res["export"] = chat.export()
    elif kind == "read":
        res["output"] = chat.read(step["template"])
    else:
        raise ValueError("unknown step kind %r" % kind)
    replay = Ctx()
    head = chat.derive(ctx=replay)
    res["state"] = head.head(chat.b)
    if target is not None and target < len(chat.msgs):
        sw = chat.active(chat.msgs[target])
        res["commit"] = deep_copy(sw.get("commit"))
        res["stored"] = sw.get("content")
    elif no_commit:
        res["commit"] = None
    res["path"] = [path_item(chat, m) for m in chat.msgs]
    res["start"] = deep_copy(chat.start)
    res["diagnostics"] = _dedupe(diags + chat.diags + replay.diags)
    res["_chat"] = chat
    return res


# ---------------------------------------------------------------- comparison (tests/FORMAT.md, mors.state.case)

PART_EMPTY = {"seeds": [], "lore": [], "template": [], "picks": {}, "captures": [], "fallbacks": [], "agents": []}


def state_eq(exp, got):
    """`state` (and a `base`, an export's `head`): each listed member as a whole."""
    if not isinstance(got, dict):
        return False
    for k, v in exp.items():
        g = got.get(k)
        if k == "locked":
            if list(v or []) != list(g or []):
                return False
        elif k == "namespaces":
            if not json_eq(v or {}, g or {}):
                return False
        elif not json_eq(v, g):
            return False
    return True


def _item_eq(exp, got):
    """An expected record item: each listed member; `null` means absent."""
    for k, v in exp.items():
        if k == "reading":
            continue
        if v is None:
            if got.get(k) is not None:
                return False
        elif not json_eq(v, got.get(k)):
            return False
    return True


def commit_eq(exp, got):
    """FORMAT `commit`: `null` means no commit; otherwise parts one by one, an absent part equal to an empty one."""
    if exp is None or got is None:
        return exp is None and got is None
    for part in (set(exp) | set(got)) - {"capture_errors", "reading"}:
        empty = PART_EMPTY.get(part, [])
        e = exp.get(part)
        g = got.get(part)
        if not json_eq(empty if e is None else e, empty if g is None else g):
            return False
    e = exp.get("capture_errors")
    g = got.get("capture_errors") or []
    if e is None:
        return not g
    return len(e) == len(g) and all(_item_eq(x, y) for x, y in zip(e, g))


def manual_eq(exp, got):
    def norm(lst):
        return [dict({"picks": {}}, **mc) for mc in (lst or [])]
    return json_eq(norm(exp), norm(got))


def start_eq(exp, got):
    for k, v in exp.items():
        if k == "base":
            if v is None:
                if got.get("base") is not None:
                    return False
            elif not state_eq(v, got.get("base")):
                return False
        elif k in ("seeds", "manual"):
            f = manual_eq if k == "manual" else json_eq
            if not f(v or [], got.get(k) or []):
                return False
    return True


def path_eq(exp, got):
    if [x["id"] for x in exp] != [x["id"] for x in got]:
        return False
    for e, g in zip(exp, got):
        if "active" in e and e["active"] != g.get("active", 0):
            return False
        if "commit" in e and not commit_eq(e["commit"], g.get("commit")):
            return False
        if "manual" in e and not manual_eq(e["manual"], g.get("manual")):
            return False
        if "message_manual" in e and not manual_eq(e["message_manual"], g.get("message_manual")):
            return False
        if "stored" in e and e["stored"] != g.get("stored"):
            return False
    return True


def log_eq(exp, got):
    if exp is None:
        return got is None
    if got is None:
        return False
    if "start" in exp and not start_eq(exp["start"] or {}, got.get("start") or {}):
        return False
    if "messages" in exp:
        em, gm = exp["messages"], got.get("messages") or []
        if len(em) != len(gm):
            return False
        for e, g in zip(em, gm):
            for k in ("id", "role"):
                if k in e and e[k] != g.get(k):
                    return False
            if "greeting" in e and bool(e["greeting"]) != bool(g.get("greeting", False)):
                return False
            if "active" in e and (e["active"] or 0) != g.get("active", 0):
                return False
            if "swipes" in e:
                es, gs = e["swipes"], g.get("swipes") or []
                if len(es) != len(gs):
                    return False
                for x, y in zip(es, gs):
                    if x is None or y is None:
                        if x is not y:
                            return False
                        continue
                    if "commit" in x and not commit_eq(x["commit"] if x["commit"] is not None else {},
                                                       y.get("commit") or {}):
                        return False
                    if "manual" in x and not manual_eq(x["manual"], y.get("manual")):
                        return False
                    if "sha256" in x and x["sha256"] != y.get("sha256"):
                        return False
    return True


def export_eq(exp, got):
    for k, v in exp.items():
        if k in ("format", "version", "level", "window"):
            if v is None:
                if got.get(k) is not None:
                    return False
            elif v != got.get(k):
                return False
        elif k == "log":
            if not log_eq(v, got.get("log")):
                return False
        elif k == "head":
            if not state_eq(v, got.get("head")):
                return False
        elif k == "owners":
            g = got.get("owners") or []
            if len(v) != len(g) or not all(_item_eq(x, y) for x, y in zip(v, g)):
                return False
        elif k == "position":
            g = got.get("position") or {}
            for pk, pv in v.items():
                if pk == "last":
                    gl = g.get("last") or {}
                    if any(gl.get(lk) != lv for lk, lv in pv.items()):
                        return False
                elif g.get(pk) != pv:
                    return False
    return True


def diag_matches(exp, got):
    for k in ("code", "level", "id", "path"):
        if k in exp and exp[k] != got.get(k):
            return False
    if "data" in exp:
        gd = got.get("data") or {}
        for dk, dv in (exp["data"] or {}).items():
            if dv is None:
                if gd.get(dk) is not None:
                    return False
            elif not json_eq(dv, gd.get(dk)):
                return False
    return True


def match_diagnostics(exp, got):
    """A multiset: every expected item matches a distinct diagnostic, and no diagnostic is left over."""
    used = [False] * len(got)

    def bt(i):
        if i == len(exp):
            return True
        for j, g in enumerate(got):
            if not used[j] and diag_matches(exp[i], g):
                used[j] = True
                if bt(i + 1):
                    return True
                used[j] = False
        return False

    return len(exp) == len(got) and bt(0)


def compare_state(expect, res):
    """Problems between a case's `expect` and a run result: (member, expected, got)."""
    probs = []
    for key, exp in expect.items():
        got = res.get(key)
        if key == "state":
            ok = state_eq(exp, got)
        elif key == "commit":
            ok = "commit" in res and commit_eq(exp, got)
        elif key == "stored":
            ok = exp == got
        elif key == "path":
            ok = path_eq(exp, got or [])
        elif key == "start":
            ok = start_eq(exp, got or {})
        elif key == "output":
            ok = exp == got
        elif key == "export":
            ok = isinstance(got, dict) and export_eq(exp, got)
        elif key == "diagnostics":
            ok = match_diagnostics(exp, got or [])
        else:
            ok = False
        if not ok:
            probs.append((key, exp, got))
    return probs
