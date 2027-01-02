"""MORS State 0.1 conformance: every case of tests/state/cases (mors.state.case, tests/FORMAT.md).

The vendored copy in fixtures/mors has the 94 cases of MORS main 91201a0; the module is skipped only with a MORS_REPO
checkout that lacks tests/state/cases.
"""
import glob
import json
import os

import pytest

from mors_play.state_cases import compare_state, load_state_case, match_diagnostics, run_state_case

from conftest import MORS_ROOT, expected_count

CASE_DIR = os.path.join(MORS_ROOT, "tests", "state", "cases")
CASES = sorted(glob.glob(os.path.join(CASE_DIR, "*.case.json")))

needs_cases = pytest.mark.skipif(not os.path.isdir(CASE_DIR), reason="no tests/state/cases in %s" % MORS_ROOT)

# Cases whose expectation the State text leaves open: id -> the question for the editors. Each stays failing
# (strict xfail) until the text settles it.
XFAIL = {}


@needs_cases
def test_case_count():
    n = expected_count("state")
    assert len(CASES) == n, "expected the %d State 0.1 cases, found %d" % (n, len(CASES))


@needs_cases
@pytest.mark.parametrize("path", CASES, ids=[os.path.basename(p)[: -len(".case.json")] for p in CASES])
def test_state_case(path):
    cid = os.path.basename(path)[: -len(".case.json")]
    if cid in XFAIL:
        pytest.xfail(XFAIL[cid])
    case = load_state_case(path)
    assert "expect" in case, "a case without expect is not a test"
    res = run_state_case(case)
    probs = compare_state(case["expect"], res)
    assert not probs, "\n".join("%s\n  expected %s\n  got      %s" % (
        p[0], json.dumps(p[1], ensure_ascii=False)[:1500], json.dumps(p[2], ensure_ascii=False, default=str)[:1500])
        for p in probs)


def test_comparator_refuses_extra_diagnostics():
    """The comparator is strict: an extra diagnostic or a missing one fails (tests/FORMAT.md)."""
    got = [{"code": "state.lint", "level": "warning", "id": "cargo", "path": "/variables/3"}]
    assert not match_diagnostics([], got)
    assert not match_diagnostics([{"code": "state.lint"}, {"code": "state.lint"}], got)
    assert match_diagnostics([{"code": "state.lint", "path": "/variables/3"}], got)
    assert not match_diagnostics([{"code": "state.lint", "path": None}], got)
