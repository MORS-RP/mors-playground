"""MORS Lore 0.1 conformance: every case of tests/lore/cases (mors.lore.case, tests/FORMAT.md).

A port of the editor's lore_compare.py to pytest. The cases are vendored CC0 fixtures
(tests/fixtures/mors, see PIN.json); set MORS_REPO to run against another MORS checkout.
"""
import glob
import json
import os

import pytest

from mors_play.lore import evaluate, load_case

from conftest import MORS_ROOT, expected_count

CASES = sorted(glob.glob(os.path.join(MORS_ROOT, "tests", "lore", "cases", "*.case.json")))
ANNOT = {"reading", "requires", "entry"}


def eq(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def match_diags(exp, mine):
    """Multiset match on the listed fields; no extra diagnostic is allowed."""
    fields = lambda d: {k: v for k, v in d.items() if k != "reading"}
    used = [False] * len(mine)

    def ok(e, m):
        return all(eq(m.get(k), v) for k, v in fields(e).items())

    def bt(i):
        if i == len(exp):
            return True
        for j, m in enumerate(mine):
            if not used[j] and ok(exp[i], m):
                used[j] = True
                if bt(i + 1):
                    return True
                used[j] = False
        return False

    if len(exp) != len(mine) or not bt(0):
        return [("diagnostics", [fields(e) for e in exp], mine)]
    return []


def compare(case_path):
    with open(case_path, encoding="utf-8") as f:
        raw = json.load(f)
    exp = raw.get("expect")
    case, books = load_case(case_path)
    out = evaluate(case, books)
    if exp is None:
        return None
    probs = []
    for key, lst in (exp.get("by_slot") or {}).items():
        mine = out["by_slot"].get(key, [])
        if mine != lst:
            probs.append(("by_slot[%s]" % key, lst, mine))
    for key, txt in (exp.get("texts") or {}).items():
        mine = out["texts"].get(key, "")
        if mine != txt:
            probs.append(("texts[%s]" % key, txt, mine))
    for item in exp.get("decisions") or []:
        ref = item["entry"]
        mine = out["decisions"].get(ref)
        if not mine:
            probs.append(("decisions[%s]" % ref, item, None))
            continue
        for d in mine:
            for k, v in item.items():
                if k in ANNOT:
                    continue
                if v is None:
                    if d.get(k) is not None:
                        probs.append(("decisions[%s].%s" % (ref, k), None, d.get(k)))
                elif not eq(d.get(k), v):
                    probs.append(("decisions[%s].%s" % (ref, k), v, d.get(k)))
    if "rolls" in exp:
        mine = {tuple(r["address"]): r["u"] for r in out["rolls"]}
        for r in exp["rolls"]:
            a = tuple(r["address"])
            if r["u"] is None:
                if a in mine:
                    probs.append(("rolls[%s]" % "/".join(a), None, mine[a]))
            elif mine.get(a) != r["u"]:
                probs.append(("rolls[%s]" % "/".join(a), r["u"], mine.get(a)))
    for k in ("passes", "budget_used"):
        if k in exp and exp[k] != out[k]:
            probs.append((k, exp[k], out[k]))
    if "diagnostics" in exp:
        probs += match_diags(exp["diagnostics"], out["diagnostics"])
    return probs


def test_case_count():
    n = expected_count("lore")
    assert len(CASES) == n, "expected the %d Lore 0.1 cases, found %d" % (n, len(CASES))


@pytest.mark.parametrize("path", CASES, ids=[os.path.basename(p)[: -len(".case.json")] for p in CASES])
def test_lore_case(path):
    probs = compare(path)
    assert probs is not None, "case has no expect"
    assert not probs, "\n".join("%s | expected %s | got %s" % (p[0], json.dumps(p[1], ensure_ascii=False),
                                                            json.dumps(p[2], ensure_ascii=False)) for p in probs)
