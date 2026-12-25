"""MORS Preset 0.1 conformance: every case of tests/preset/cases (mors.preset.case, tests/FORMAT.md)."""
import glob
import json
import os

import pytest

from mors_play.cases import compare, load_case, match_diagnostics, run_case

from conftest import MORS_ROOT, expected_count

CASES = sorted(glob.glob(os.path.join(MORS_ROOT, "tests", "preset", "cases", "*.case.json")))


def test_case_count():
    n = expected_count("preset")
    assert len(CASES) == n, "expected the %d Preset 0.1 cases, found %d" % (n, len(CASES))


@pytest.mark.parametrize("path", CASES, ids=[os.path.basename(p)[: -len(".case.json")] for p in CASES])
def test_preset_case(path):
    case, preset = load_case(path)
    assert "expect" in case, "a case without expect is not a test"
    res, *_ = run_case(case, preset)
    probs = compare(case["expect"], res)
    assert not probs, "\n".join("%s\n  expected %s\n  got      %s" % (
        p[0], json.dumps(p[1], ensure_ascii=False)[:800], json.dumps(p[2], ensure_ascii=False, default=str)[:800])
        for p in probs)


def test_lantern_must_pass():
    """The task's hard requirement, kept separate so a failure is obvious."""
    path = os.path.join(MORS_ROOT, "tests", "preset", "cases", "lantern.case.json")
    case, preset = load_case(path)
    res, *_ = run_case(case, preset)
    assert compare(case["expect"], res) == []


def test_comparator_refuses_extra_diagnostics():
    """The comparator is strict: an extra diagnostic or a missing one fails (tests/FORMAT.md)."""
    got = [{"code": "logic.type", "level": "warning"}]
    assert not match_diagnostics([], got)
    assert not match_diagnostics([{"code": "logic.type"}, {"code": "logic.type"}], got)
    assert match_diagnostics([{"code": "logic.type"}], got)
