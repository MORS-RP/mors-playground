"""Trace 0.3 (draft): schema validity of every produced trace, and the Lantern turn against the worked example."""
import glob
import json
import os

import pytest

from mors_play.cases import load_case
from mors_play.trace import case_trace, validate

from conftest import DATA, MORS_ROOT
from trace_compare import compare_docs

CASES = sorted(glob.glob(os.path.join(MORS_ROOT, "tests", "preset", "cases", "*.case.json")))


@pytest.fixture(scope="module")
def lantern():
    case, preset = load_case(os.path.join(DATA, "lantern.case.json"))
    return case_trace(case, preset)


@pytest.fixture(scope="module")
def example():
    with open(os.path.join(DATA, "lantern-turn.trace.json"), encoding="utf-8") as f:
        return json.load(f)


def test_example_is_valid(example):
    assert validate(example) == []


def test_lantern_trace_is_valid(lantern):
    assert validate(lantern) == []


def test_lantern_inputs_equal(lantern, example):
    inputs, _ = compare_docs(lantern, example)
    assert inputs == [], "inputs differ: %s" % inputs


def test_lantern_decisions_equal(lantern, example):
    """Every decision member of the turn equals examples/trace/lantern-turn.json (Trace 0.3 §6)."""
    _, decisions = compare_docs(lantern, example)
    assert decisions == [], "decisions differ: %s" % decisions


def test_lantern_messages_role_content_origin(lantern, example):
    mine = [(m["role"], m["content"], m["origin"]) for m in lantern["turns"][0]["assembly"]["messages"]]
    exp = [(m["role"], m["content"], m["origin"]) for m in example["turns"][0]["assembly"]["messages"]]
    assert mine == exp


def test_lantern_records_are_honest(lantern):
    """`producer.records` names exactly the kinds whose members the turn carries (Trace 0.3 §2.1, §3.1)."""
    rec = set(lantern["producer"]["records"])
    turn = lantern["turns"][0]
    assert "lore" not in rec and "entries" not in turn  # a case's lore input is not a book
    assert ("assembly.units" in rec) == ("budget" in turn["assembly"])
    assert all("units" in m for m in turn["assembly"]["messages"])
    assert {"reads", "transforms", "unmatched", "when_false"} <= set(turn["assembly"])
    assert {"reads", "transforms", "unmatched", "when_false"} <= set(turn["commit"])


@pytest.mark.parametrize("path", CASES, ids=[os.path.basename(p)[: -len(".case.json")] for p in CASES])
def test_case_trace_valid(path):
    case, preset = load_case(path)
    doc = case_trace(case, preset)
    errs = validate(doc)
    assert errs == [], "\n".join(errs[:10])
