"""Runner for the MORS Logic table, tests/logic/logic-cases.json (format `mors.logic.cases`, tests/FORMAT.md).

It follows the FORMAT section `mors.logic.cases` on its own: the reference-host fixture (roots, declarations,
choice options, pick store, limits, the six kinds) and the comparison rules of "What passes means" (a row
without `diagnostics` expects none at all; JSON equality with numbers by value; record lists compared item by
item on the listed fields, with equal lengths; a row that breaks a rule of the format is a case error).
Older MORS checkouts keep the table as tests/preset/logic-cases.json (`mors.preset.logic-cases`).
"""
import json
import os

from mors_play import logic
from mors_play.util import parse_seed, pos_of, splitmix_x, draw_u

from conftest import MORS_ROOT

# MORS Logic 0.1 moved the table to tests/logic/ (format mors.logic.cases); older checkouts keep tests/preset/
PATH = os.path.join(MORS_ROOT, "tests", "logic", "logic-cases.json")
if not os.path.exists(PATH):
    PATH = os.path.join(MORS_ROOT, "tests", "preset", "logic-cases.json")

# the members FORMAT defines for `expect`
EXPECT_MEMBERS = {"output", "output_length", "value", "diagnostics", "limit", "draws", "run_draws", "writes",
                  "picks", "picks_after", "turn_after", "chat_after", "reads", "x", "u"}
KINDS = {"template", "condition", "option_when", "capture_when", "transform_when", "transform"}
EXPR_KINDS = {"condition", "option_when", "capture_when", "transform_when"}


class CaseError(Exception):
    """A row that breaks a rule of the format: reported with the rule, neither passed nor failed."""


def expand(v):
    if isinstance(v, dict):
        if set(v) == {"$range"}:
            return list(range(v["$range"]))
        if set(v) == {"$repeat"}:
            s, n = v["$repeat"]
            return s * n
        return {k: expand(x) for k, x in v.items()}
    if isinstance(v, list):
        return [expand(x) for x in v]
    return v


def load_rows():
    with open(PATH, encoding="utf-8") as f:
        d = json.load(f)
    return d["defaults"], d["rows"]


def eq(a, b):
    """JSON equality (FORMAT): numbers by value (`4` equals `4.0`), maps with the same key set; a boolean is
    not a number."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(eq(a[k], b[k]) for k in a)
    return False


def diag_matches(exp, got):
    """FORMAT: an item compares `code`, the members of `pos` it lists, and `data.limit`; `level`, `data.check`,
    `data.reason` and `message` are annotations."""
    if exp.get("code") != got.get("code"):
        return False
    for k, v in (exp.get("pos") or {}).items():
        if (got.get("pos") or {}).get(k) != v:
            return False
    if "limit" in (exp.get("data") or {}):
        if (got.get("data") or {}).get("limit") != exp["data"]["limit"]:
            return False
    return True


def multiset(exp, got):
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


def records_match(exp, got):
    """Lists of records compare item by item, in order, on the fields each expected item lists."""
    return len(exp) == len(got) and all(all(eq(g.get(k), v) for k, v in e.items()) for e, g in zip(exp, got))


def case_errors(row):
    """The format rules this runner can check without running the row."""
    exp = row.get("expect")
    if not isinstance(exp, dict):
        raise CaseError("a row has `expect`")
    extra = set(exp) - EXPECT_MEMBERS
    if extra:
        raise CaseError("`expect` lists only the members FORMAT defines (found %s)" % ", ".join(sorted(extra)))
    if row.get("kind") == "rng":
        if "seed" not in row or "k" not in row:
            raise CaseError("an rng row has `seed` and `k`")
        return
    if not isinstance(row.get("template"), str):
        raise CaseError("a row has its source in `template`")
    kind = (row.get("check") or {}).get("kind")
    if kind is not None and kind not in KINDS:
        raise CaseError("`check.kind` is one of the fixture's kinds (found %r)" % kind)
    if "limit" in exp:
        lims = [d for d in exp.get("diagnostics") or [] if d.get("code") == "logic.limit"
                and (d.get("data") or {}).get("limit") == exp["limit"]]
        if not lims:
            raise CaseError("`limit` is the data.limit of a logic.limit diagnostic that `diagnostics` lists too")
    inputs = row.get("inputs") or {}
    for r in ("turn", "chat"):
        if r in inputs and not isinstance(inputs[r], dict):
            raise CaseError("`%s` must be a map" % r)


def fixture_roots(defaults, inputs):
    """FORMAT fixture: a root in `inputs` replaces the default; `defaults.roots` gives `char` and `user`; every
    other root except `source` is an empty map; `source` is `null`."""
    roots = dict(defaults.get("roots") or {})
    for k in logic.ROOTS:
        if k in inputs:
            roots[k] = inputs[k]
        elif k not in roots:
            roots[k] = None if k == "source" else {}
    roots["turn"] = dict(roots["turn"])
    roots["chat"] = dict(roots["chat"])
    return roots


def key_path_lints(targets, inputs):
    """FORMAT fixture (MORS Preset §7.1): a `#set` with key segments into a variable declared other than `map` or
    `any` warns at load, at its target, also when it does not run, and also in an item that has load errors.
    `targets` are the valid `#set` targets `logic.parse_template` collected."""
    out = []
    chat_t, turn_t = inputs.get("chatTypes") or {}, inputs.get("turnTypes") or {}
    for target, tpos in targets:
        root, keys = target[0], target[1]
        if len(keys) > 1:
            t = (chat_t if root == "chat" else turn_t).get(keys[0])
            if t not in (None, "any", "map"):
                out.append((tpos, "key path into a variable declared %s" % t))
    return out


def run_row(defaults, row):
    """Returns a list of problems (empty when the row passes). Raises CaseError for a row that breaks the format."""
    case_errors(row)
    exp = row["expect"]
    seed = parse_seed(row.get("seed", defaults.get("seed", "42")))
    if row.get("kind") == "rng":
        x = splitmix_x(seed, row["k"])
        u = draw_u(seed, row["k"])
        probs = []
        if "x" in exp and int(exp["x"], 16) != x:
            probs.append(("x", exp["x"], hex(x)))
        if "u" in exp and exp["u"] != u:
            probs.append(("u", exp["u"], u))
        return probs
    inputs = expand(row.get("inputs") or {})
    chk = row.get("check") or {}
    is_expr = row.get("kind") == "expr"
    kind = chk.get("kind") or ("condition" if is_expr else "template")
    check = logic.Check(kind, wrapper=chk.get("wrapper", False), chat_vars=chk.get("chatVars"),
                        choice_options=chk.get("choiceOptions"))
    src = row["template"]
    roots = fixture_roots(defaults, inputs)
    options = {}
    for oid, decl in (inputs.get("choices") or {}).items():
        d = dict(decl)
        d.setdefault("id", oid)
        options[oid] = {"decl": d, "value": (roots.get("opt") or {}).get(oid), "active": True}
    ev = logic.Evaluator(roots, seed=seed, picks=dict(inputs.get("picks") or {}),
                         chat_types=inputs.get("chatTypes"), turn_types=inputs.get("turnTypes"),
                         options=options, draws_before=inputs.get("draws_before", 0),
                         loops_before=inputs.get("loops_before", 0))
    diags = []
    output = None
    value = None
    limit = None
    if is_expr or kind in EXPR_KINDS:
        node, errs = logic.parse_expr(src, check)
        if errs:
            diags = [{"code": "logic.parse", "level": "error", "pos": pos_of(src, e.pos)} for e in errs]
        else:
            ev.unit = logic.Unit("block", "row", "when", src, "/when")
            try:
                value = ev.eval(node)
            except logic.Limit as lim:
                limit = lim.name
                value = False  # FORMAT: an expr row over a limit has the value false, as a Preset `when`
    else:
        targets = []
        tmpl, errs = logic.parse_template(src, check, targets)
        diags = [{"code": "logic.parse", "level": "error", "pos": pos_of(src, e.pos)} for e in errs]
        for tpos, msg in key_path_lints(targets, inputs):
            diags.append({"code": "logic.type", "level": "warning", "pos": pos_of(src, tpos), "message": msg})
        if not errs:
            unit = logic.Unit("block", "row", "content", src, "/content")
            snap_turn, snap_chat, snap_picks = dict(roots["turn"]), dict(roots["chat"]), dict(ev.picks)
            try:
                output = ev.render(tmpl, unit)
            except logic.Limit as lim:
                limit = lim.name
                output = ""
                roots["turn"].clear()
                roots["turn"].update(snap_turn)
                roots["chat"].clear()
                roots["chat"].update(snap_chat)
                ev.picks.clear()
                ev.picks.update(snap_picks)
                ev.writes = []
                ev.pick_records = []
                ev.staged_picks = {}
    for d in ev.diags:
        diags.append({"code": d["code"], "level": d["level"], "pos": pos_of(src, d["pos_index"]),
                      "data": d.get("data")})
    if limit:
        diags.append({"code": "logic.limit", "level": "error", "data": {"limit": limit}})
    probs = []
    if "output" in exp and exp["output"] != output:
        probs.append(("output", exp["output"], output))
    if "output_length" in exp:
        n = None if output is None else len(output.encode("utf-8"))  # UTF-8 bytes, the unit of `output`
        if n != exp["output_length"]:
            probs.append(("output_length", exp["output_length"], n))
    if "value" in exp and not eq(exp["value"], value):
        probs.append(("value", exp["value"], value))
    if "limit" in exp and exp["limit"] != limit:
        probs.append(("limit", exp["limit"], limit))
    # D11: a row without `diagnostics` expects none at all, warnings included
    if not multiset(exp.get("diagnostics") or [], diags):
        probs.append(("diagnostics", exp.get("diagnostics") or [], diags))
    if "draws" in exp:
        d = exp["draws"]
        if isinstance(d, int):
            if len(ev.draw_records) != d:
                probs.append(("draws", d, len(ev.draw_records)))
        elif not records_match(d, ev.draw_records):
            probs.append(("draws", d, [{k: g[k] for k in ("index", "fn", "u", "result")} for g in ev.draw_records]))
    if "run_draws" in exp and exp["run_draws"] != ev.draws:
        probs.append(("run_draws", exp["run_draws"], ev.draws))
    if "writes" in exp and not records_match(exp["writes"], ev.writes):
        probs.append(("writes", exp["writes"], [{k: x[k] for k in ("target", "value", "staged")} for x in ev.writes]))
    if "reads" in exp:
        # MORS Logic §4 read records: `path` (or `pick` for a pick the store answers), `value`, `count`
        got = []
        for x in ev.reads:
            rec = {"pick": x["pick"]} if x.get("pick") is not None else {"path": x["path"]}
            rec["value"] = x["value"]
            rec["count"] = x.get("count", 1)
            got.append(rec)
        if not records_match(exp["reads"], got):
            probs.append(("reads", exp["reads"], got))
    if "picks" in exp:
        got = [{"key": x["key"], "value": x["value"]} for x in ev.pick_records]
        if not records_match(exp["picks"], got):
            probs.append(("picks", exp["picks"], got))
    if "picks_after" in exp and not eq(exp["picks_after"], ev.picks):
        probs.append(("picks_after", exp["picks_after"], ev.picks))
    if "turn_after" in exp and not eq(exp["turn_after"], roots["turn"]):
        probs.append(("turn_after", exp["turn_after"], roots["turn"]))
    if "chat_after" in exp and not eq(exp["chat_after"], roots["chat"]):
        probs.append(("chat_after", exp["chat_after"], roots["chat"]))
    return probs
