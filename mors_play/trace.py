"""MORS Trace 0.3 (draft) documents: the lore part (Trace 0.2 shape), `assembly` and `commit` (Trace 0.3 §2.4–§2.6).

`build_turn(...)` turns an assembly (`preset.assemble`), a commit (`commit.commit_reply`) and optionally a lore
activation (`lore.Activation`) into one trace turn. `case_trace(case, preset)` builds the whole document for a
`mors.preset.case`, as Trace 0.3 Annex A maps case inputs to trace inputs.
"""
import json
import os

from .preset import cost_of
from .util import deep_copy, digest, pos_of, seed_text

PRODUCER_NAME = "mors-playground"
PRODUCER_VERSION = "0.1.0"
SCHEMA_URL = "https://mors-rp.org/schemas/trace/0.3/schema.json"
DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")

PRESET_IMPLEMENTS = {"profiles": ["core", "logic", "state", "transforms"], "state": "S2", "transforms": "portable"}
RECORDS_ASSEMBLY = ["assembly", "assembly.reads", "assembly.transforms", "assembly.units",
                    "commit", "commit.reads", "commit.transforms"]


def producer(with_lore):
    p = {"name": PRODUCER_NAME, "version": PRODUCER_VERSION,
         "implements": {"preset": dict(PRESET_IMPLEMENTS)},
         "records": (["lore"] if with_lore else []) + list(RECORDS_ASSEMBLY)}
    if with_lore:
        p["policy"] = "portable"
        p["capabilities"] = ["via.regex", "via.tag"]
        p["implements"]["lore"] = {"profile": "extended"}
    return p


def tdiag(d):
    """A diagnostic in trace form: `level` becomes `severity` (Trace 0.3 Annex A)."""
    out = {"code": d["code"], "severity": d["level"]}
    for k in ("message", "data", "id", "path", "pos"):
        if k in d and d[k] is not None:
            out[k] = d[k]
    if "ref" in d:
        out["ref"] = d["ref"]
    return out


def _read(r):
    u = r["unit"]
    pos = pos_of(u.src, r["pos_index"])
    if u.owner_kind == "block":
        if r.get("pick") is not None:
            rec = {"block": u.owner_id, "unit": "content", "pick": r["pick"], "value": r["value"], "pos": pos}
        else:
            rec = {"block": u.owner_id, "unit": u.unit, "path": r["path"], "value": r["value"], "pos": pos}
    elif u.owner_kind == "capture":
        rec = {"capture": u.owner_id, "unit": "when", "path": r["path"], "value": r["value"], "pos": pos}
    else:
        rec = {"transform": u.owner_id, "effect": u.effect, "on": u.on, "unit": u.unit, "path": r["path"],
               "value": r["value"], "pos": pos}
    if r.get("count", 1) > 1:
        rec["count"] = r["count"]
    return deep_copy(rec)


def assembly_part(P, A):
    """Trace 0.3 §2.5 from an Assembly."""
    blocks = []
    for b in A.blocks:
        rec = {"id": b["id"], "ran": b["ran"], "reason": b["reason"]}
        if b["ran"]:
            rec["phase"] = b.get("phase", "normal")
            rec["placement"] = b.get("placement", {"position": "sequence"})
            rec["messages"] = b.get("messages", [])
            rec["units"] = b.get("units", 0)
        blocks.append(rec)
    reads = [_read(r) for r in A.when_reads] + [_read(r) for r in A.reads_content]
    for key, rs, removed in A.transform_reads_by_target:
        if removed:
            continue
        reads += [_read(r) for r in rs]
    part = {
        "options": deep_copy(A.options),
        "snapshot": deep_copy(A.snapshot),
        "blocks": blocks,
        "messages": [deep_copy(m) for m in A.messages],
        "reads": reads,
        "writes": [{"block": w["unit"].owner_id, "target": w["target"], "value": deep_copy(w["value"]),
                    "staged": w["staged"], "pos": pos_of(w["unit"].src, w["pos_index"])} for w in A.writes],
        "draws": [{"index": d["index"], "fn": d["fn"], "block": d["unit"].owner_id, "u": d["u"],
                   "result": deep_copy(d["result"]), "pos": pos_of(d["unit"].src, d["pos_index"])} for d in A.draws],
        "picks": [{"block": p["unit"].owner_id, "key": p["key"], "value": deep_copy(p["value"]),
                   "pos": pos_of(p["unit"].src, p["pos_index"])} for p in A.picks],
        "staged": deep_copy(A.staged),
        "removed": deep_copy(A.removed),
        "transforms": deep_copy(A.transform_records),
        "unmatched": deep_copy(A.unmatched),
        "when_false": deep_copy(A.when_false),
        "budget": dict(A.budget),
        "diagnostics": [tdiag(d) for d in A.diagnostics if d["code"] != "state.replay" or True],
    }
    return part


def commit_part(C):
    """Trace 0.3 §2.6 from a CommitResult."""
    part = {"status": C.status}
    if C.status == "discarded":
        part["reason"] = C.reason
    part.update({
        "R": C.R,
        "captures": deep_copy(C.captures) if C.status == "committed" else [],
        "stripped": deep_copy(C.stripped),
        "commit": deep_copy(C.commit),
        "state_after": deep_copy(C.state_after),
        "stored": C.stored,
        "display": C.display,
        "reasoning": deep_copy(C.reasoning),
        "reads": [_read(r) for r in C.reads],
        "transforms": deep_copy(C.transforms),
        "unmatched": deep_copy(C.unmatched),
        "when_false": deep_copy(C.when_false),
        "diagnostics": [tdiag(d) for d in C.diagnostics],
    })
    return part


# ---------------------------------------------------------------- the lore part


def _ref(s):
    b, _, e = s.partition("/")
    return {"binding": b, "entry": e}


def lore_part(act, A, titles=True):
    """Decisions (Trace 0.2 shape), deliveries and budget, reconciled with what the assembly carried.

    The lore engine decides each entry's fate up to placement; the assembly then says whether the slot's text
    reached a message (Trace 0.3 §2.4: `fired_empty` when a prompt transform emptied the text, `dropped`
    when the text was lost while the request was built).
    """
    # where each entry ended in the canonical list
    delivered_at = {}  # ref string -> delivery index
    deliveries = []
    slot_of_block = {}
    for m in A.messages:
        o = m["origin"]
        if "lore" in o and isinstance(o["lore"], dict):
            ref = o["lore"]
            e = next((x for x in A.at_depth if x["binding"] == ref["binding"] and x["id"] == ref["entry"]), None)
            at = {"anchor": "at_depth", "depth": e["depth"] if e else 0, "role": m["role"]}
            deliveries.append({"index": len(deliveries), "at": at, "message": m["index"], "entries": [ref],
                               "units": cost_of(m["content"])})
            delivered_at["%s/%s" % (ref["binding"], ref["entry"])] = deliveries[-1]["index"]
        elif "block" in o and o.get("lore"):
            groups = {}
            order = []
            for ref in o["lore"]:
                slot = _slot_for(A, ref)
                if slot not in groups:
                    groups[slot] = []
                    order.append(slot)
                groups[slot].append(ref)
            for slot in order:
                refs = groups[slot]
                text = "\n".join(A.lore_text_of.get((r["binding"], r["entry"]), "") for r in refs)
                at = {"anchor": slot, "role": m["role"]} if not slot.startswith("named:") else \
                    {"anchor": "named", "outlet": slot[6:], "role": m["role"]}
                deliveries.append({"index": len(deliveries), "at": at, "message": m["index"], "entries": refs,
                                   "units": cost_of(text)})
                for r in refs:
                    delivered_at["%s/%s" % (r["binding"], r["entry"])] = deliveries[-1]["index"]
    entries = []
    info_by_ref = {e["ref"]: e for e in act.entries}
    for e in act.entries:
        d = deep_copy(act.decisions[e["ref"]])
        rec = {"ref": _ref(d.pop("entry"))}
        if titles and e.get("title"):
            rec["title"] = e["title"]
        stage = d.pop("stage", None)
        result = d.pop("result")
        reason = d.pop("reason", None)
        if result in ("delivered", "fired_empty"):
            text = A.lore_text_of.get((e["binding"], e["id"]))
            if e["ref"] in delivered_at:
                result = "delivered"
                d.setdefault("placement", {})["delivery"] = delivered_at[e["ref"]]
            elif text == "" or result == "fired_empty":
                result = "fired_empty"
                d.setdefault("placement", {})["status"] = "empty"
            else:
                result, stage, reason = "stopped", "placement", "dropped"
                d.setdefault("placement", {})["status"] = "dropped"
        rec["result"] = result
        if result == "stopped":
            rec["stopped_at"] = stage
            rec["reason"] = reason
        for k in ("via", "matched_keys", "pass", "roll", "cost", "timers", "placement", "regex_errors"):
            if k in d:
                rec[k] = d[k]
        if "woken_by" in d:
            rec["woken_by"] = [_ref(x) for x in d["woken_by"]]
        if "group" in d:
            g = dict(d["group"])
            if "winner" in g:
                g["winner"] = _ref(g["winner"])
            rec["group"] = g
        entries.append(rec)
    return {
        "passes": act.passes,
        "budget": {"limit": act.budget_limit, "used": act.budget_used,
                   "overflowed": any(x.get("reason") == "budget_cut" for x in act.decisions.values())},
        "entries": entries,
        "deliveries": deliveries,
    }


def _slot_for(A, ref):
    for sk, es in A.slot_entries.items():
        for e in es:
            if e["binding"] == ref["binding"] and e["id"] == ref["entry"]:
                return sk
    return "after_character"


# ---------------------------------------------------------------- turns and documents


def build_turn(P, A, C, inp, *, seq, turn_id, act=None, titles=True, lore_diags=None):
    gen = inp.get("gen") or {}
    model = inp.get("model") or {}
    hist = A.history_used
    turn = {
        "id": turn_id, "seq": seq,
        "index": A.target_idx if A.target_idx is not None else len(hist),
        "chat_length": len(hist),
        "generation": A.gen_type,
        "seed": seed_text(inp.get("seed")),
        "target": A.target,
        "requested_target": gen.get("target"),
    }
    if C is not None:
        if C.status == "discarded":
            turn["reply"] = None
        else:
            rid = (inp.get("reply") or {}).get("id") or "reply"
            if A.gen_type == "continue" and A.target is not None:
                rid = A.target
            turn["reply"] = {"message_id": rid}
    turn["gen"] = {"group": bool(gen.get("group", False)), "speaker": gen.get("speaker", A.names["char"])}
    turn["clock"] = deep_copy(inp.get("clock")) if inp.get("clock") else None
    turn["model"] = {"id": model.get("id"), "context": model.get("context"), "prefill": model.get("prefill", False),
                     "system_role": model.get("system_role", True), "reasoning": model.get("reasoning", False)}
    turn["selections"] = deep_copy(inp.get("options") or {})
    if act is not None:
        lp = lore_part(act, A, titles)
        turn["passes"] = lp["passes"]
        turn["budget"] = lp["budget"]
        turn["entries"] = lp["entries"]
        turn["deliveries"] = lp["deliveries"]
        turn["diagnostics"] = [tdiag(d) for d in (lore_diags or [])]
    turn["assembly"] = assembly_part(P, A)
    if C is not None:
        turn["commit"] = commit_part(C)
    return turn


def run_inputs(inp):
    names = ["card", "persona", "lore", "global", "author_note", "memory", "channels", "group"]
    out = {}
    for n in names:
        if n == "lore":
            out[n] = digest(inp.get("lore"))
        elif n in ("author_note", "memory"):
            out[n] = digest(inp.get(n))
        elif n in inp:
            out[n] = digest(inp.get(n))
    out["chat"] = digest(inp.get("history") or [])
    order = ["card", "persona", "chat", "lore", "global", "author_note", "memory", "channels", "group"]
    return {k: out[k] for k in order if k in out}


def document(P, turns, *, mode, seed, settings, start_state, books=None, with_lore=False, inputs=None,
             replayable=True, extensions=None):
    raw = P.raw
    run = {"mode": mode, "seed": seed_text(seed), "books": books or [],
           "cost": {"method": "tokenizer", "tokenizer": "codepoints/4"},
           "settings": settings, "includes_text": True, "includes_titles": True,
           "diagnostics": [tdiag(d) for d in P.load_diags]}
    if not P.refused:
        run["preset"] = {"id": raw.get("id"), "digest": digest(raw)}
        if raw.get("preset_version"):
            run["preset"] = {"id": raw.get("id"), "preset_version": raw["preset_version"], "digest": digest(raw)}
    if inputs:
        run["inputs"] = inputs
    if start_state is not None:
        run["start_state"] = deep_copy(start_state)
    run["replayable"] = replayable
    run["narrator"] = "marked"
    doc = {"$schema": SCHEMA_URL, "format": "mors.trace", "version": "0.3", "producer": producer(with_lore),
           "run": run, "turns": turns}
    if extensions:
        doc["extensions"] = extensions
    return doc


def case_trace(case, preset_raw):
    """A Trace 0.3 document for one `mors.preset.case` (Trace 0.3 Annex A)."""
    from .cases import run_case
    res, P, A, C = run_case(case, preset_raw)
    engine = case.get("engine") or {}
    budget = case.get("budget") or {}
    settings = {"state_level": engine.get("state_level", "S2"),
                "allow_overrides": engine.get("allow_overrides", True) is not False,
                "context_limit": budget.get("limit_tokens")}
    if P.refused:
        # Trace 0.3 §3.2: nothing runs; no assembly or commit is claimed; the file's digest is an input
        doc = document(P, [], mode="replayed", seed=case.get("seed"), settings=settings, start_state=None,
                       inputs={"preset": digest(preset_raw)})
        doc["producer"]["records"] = []
        return doc
    turn = build_turn(P, A, C, case, seq=1, turn_id="g1")
    return document(P, [turn], mode="replayed", seed=case.get("seed"), settings=settings,
                    start_state=A.start_state, inputs=run_inputs(case))


_TRACE_SCHEMA = None


def trace_schema():
    global _TRACE_SCHEMA
    if _TRACE_SCHEMA is None:
        with open(os.path.join(DATA, "schemas", "trace-0.3.schema.json"), encoding="utf-8") as f:
            _TRACE_SCHEMA = json.load(f)
    return _TRACE_SCHEMA


def validate(doc):
    """Schema errors of a trace document (list of messages; empty when valid)."""
    import jsonschema
    v = jsonschema.Draft202012Validator(trace_schema())
    return ["%s at /%s" % (e.message[:300], "/".join(str(p) for p in e.absolute_path)) for e in v.iter_errors(doc)]
