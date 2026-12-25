"""Runner for `mors.preset.case` 0.1 files (tests/FORMAT.md): run one generation and compare with `expect`."""
import json
import os

from .commit import commit_reply
from .preset import assemble, load_preset
from .util import pos_of


def load_case(path):
    with open(path, encoding="utf-8") as f:
        case = json.load(f)
    src = case.get("preset") or {}
    if "inline" in src:
        preset = src["inline"]
    else:
        with open(os.path.join(os.path.dirname(os.path.abspath(path)), src["path"]), encoding="utf-8") as f:
            preset = json.load(f)
    return case, preset


def _clean_diag(d):
    out = {"code": d["code"], "level": d["level"]}
    for k in ("id", "path", "pos", "data", "message"):
        if k in d:
            out[k] = d[k]
    return out


def run_case(case, preset_raw, P=None):
    """Run a case. Returns (result dict in the case's `expect` vocabulary, preset, assembly, commit)."""
    P = P or load_preset(preset_raw)
    load = [_clean_diag(d) for d in P.load_diags]
    if P.refused:
        return {"diagnostics": load, "refused": True}, P, None, None
    A = assemble(P, case)
    C = commit_reply(P, A, case) if case.get("reply") is not None else None
    res = {
        "options": A.options,
        "snapshot": A.snapshot,
        "blocks": A.blocks,
        "messages": [{"role": m["role"], "content": m["content"]} for m in A.messages],
        "writes": [{"block": w["unit"].owner_id, "target": w["target"], "value": w["value"], "staged": w["staged"],
                    "pos": pos_of(w["unit"].src, w["pos_index"])} for w in A.writes],
        "draws": [{"index": d["index"], "fn": d["fn"], "block": d["unit"].owner_id, "u": d["u"],
                   "result": d["result"], "pos": pos_of(d["unit"].src, d["pos_index"])} for d in A.draws],
        "picks": [{"block": p["unit"].owner_id, "key": p["key"], "value": p["value"],
                   "pos": pos_of(p["unit"].src, p["pos_index"])} for p in A.picks],
        "staged": A.staged,
        "removed": [{k: v for k, v in r.items() if k != "units"} for r in A.removed],
        "diagnostics": load + [_clean_diag(d) for d in A.diagnostics],
    }
    if C is not None:
        res["diagnostics"] += [_clean_diag(d) for d in C.diagnostics]
        res.update({"captures": C.captures, "commit": C.commit, "state_after": C.state_after,
                    "stored": C.stored, "display": C.display})
    return res, P, A, C


# ---------------------------------------------------------------- comparison (tests/FORMAT.md)


def _eq(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def _item_matches(exp, got):
    for k, v in exp.items():
        if k == "reading":
            continue
        if v is None:
            if got.get(k) is not None and k != "reason":
                return False
            if k == "reason" and got.get(k) is not None:
                return False
            continue
        if k == "pos":
            gp = got.get("pos") or {}
            if any(gp.get(pk) != pv for pk, pv in v.items()):
                return False
            continue
        if not _eq(got.get(k), v):
            return False
    return True


NORMATIVE_DATA = {
    "option.invalid_selection": ("reason",),
    "capture.error": ("reason", "capture", "match", "op"),
    "logic.limit": ("limit",),
    "lore.unbound_anchor": ("slot", "fallback"),
    "preset.invalid": ("check",),
}


def _diag_matches(exp, got):
    if exp.get("code") != got.get("code"):
        return False
    for k in ("level", "id", "path"):
        if k in exp and exp[k] != got.get(k):
            return False
    if "pos" in exp:
        gp = got.get("pos") or {}
        if any(gp.get(pk) != pv for pk, pv in exp["pos"].items()):
            return False
    if "data" in exp:
        norm = NORMATIVE_DATA.get(exp["code"], ())
        for k, v in exp["data"].items():
            if k in norm and not _eq((got.get("data") or {}).get(k), v):
                return False
    if "message" in exp and exp["message"] != got.get("message"):
        return False
    return True


def match_diagnostics(exp, got, refused=False):
    """Multiset match; no extra diagnostic, except extra `schema` items of a refused preset."""
    used = [False] * len(got)

    def bt(i):
        if i == len(exp):
            return True
        for j, g in enumerate(got):
            if not used[j] and _diag_matches(exp[i], g):
                used[j] = True
                if bt(i + 1):
                    return True
                used[j] = False
        return False

    if not bt(0):
        return False
    extra = [g for j, g in enumerate(got) if not used[j]]
    if refused:
        extra = [g for g in extra if not (g["code"] == "preset.invalid" and (g.get("data") or {}).get("check") == "schema")]
    return not extra


def compare(expect, res):
    """Problems between a case's `expect` and a run result, by the rules of tests/FORMAT.md."""
    probs = []
    refused = res.get("refused", False)
    for key, exp in expect.items():
        if key == "diagnostics":
            if not match_diagnostics(exp, res.get("diagnostics", []), refused):
                probs.append((key, exp, res.get("diagnostics")))
            continue
        if refused:
            probs.append((key, exp, "preset refused"))
            continue
        got = res.get(key)
        if key == "messages":
            if not _eq(exp, got):
                probs.append((key, exp, got))
        elif key == "blocks":
            by_id = {b["id"]: b for b in got or []}
            for e in exp:
                g = by_id.get(e["id"])
                if g is None or not _item_matches(e, g):
                    probs.append(("blocks[%s]" % e["id"], e, g))
        elif key in ("draws", "writes", "picks", "removed", "captures"):
            got = got or []
            if len(exp) != len(got):
                probs.append((key, exp, got))
            else:
                for i, (e, g) in enumerate(zip(exp, got)):
                    if not _item_matches(e, g):
                        probs.append(("%s[%d]" % (key, i), e, g))
        elif key == "commit":
            if exp is None:
                if got is not None:
                    probs.append((key, None, got))
                continue
            if got is None:
                probs.append((key, exp, None))
                continue
            # FORMAT (Preset revision 15): JSON equality except `capture_errors`, which compares item by item, in
            # order, on the members each expected item lists; an expected commit without it asserts no failure
            e2 = {k: v for k, v in exp.items() if k != "capture_errors"}
            g2 = {k: v for k, v in got.items() if k != "capture_errors"}
            if not _eq(e2, g2):
                probs.append((key, exp, got))
            ee, ge = exp.get("capture_errors") or [], got.get("capture_errors") or []
            if len(ee) != len(ge):
                probs.append(("commit.capture_errors", ee, ge))
            else:
                for i, (e, g) in enumerate(zip(ee, ge)):
                    for k, v in e.items():
                        if not _eq(g.get(k), v):
                            probs.append(("commit.capture_errors[%d].%s" % (i, k), v, g.get(k)))
        elif key == "turn":
            continue  # compared by the trace tests
        else:
            if not _eq(exp, got):
                probs.append((key, exp, got))
    return probs
