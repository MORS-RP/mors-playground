"""MORS Logic 0.1: every row of tests/logic/logic-cases.json (format mors.logic.cases, tests/FORMAT.md)."""
import json

import pytest

from conftest import expected_count
from logic_table import CaseError, load_rows, run_row

DEFAULTS, ROWS = load_rows()


def test_row_count():
    n = expected_count("logic")
    assert len(ROWS) == n, "expected the %d rows of the MORS Logic table, found %d" % (n, len(ROWS))
    assert len({r["id"] for r in ROWS}) == len(ROWS), "row ids are unique"


@pytest.mark.parametrize("row", ROWS, ids=[r["id"] for r in ROWS])
def test_logic_row(row):
    try:
        probs = run_row(DEFAULTS, row)
    except CaseError as e:
        # FORMAT: a row that breaks a rule of the format is reported with the rule and counted neither as
        # passed nor as failed
        pytest.skip("case error: %s" % e)
    assert not probs, "\n".join("%s | expected %s | got %s" % (
        p[0], json.dumps(p[1], ensure_ascii=False)[:400], json.dumps(p[2], ensure_ascii=False, default=str)[:400])
        for p in probs)
