import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SPACE = os.path.dirname(HERE)
if SPACE not in sys.path:
    sys.path.insert(0, SPACE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# The MORS files the tests read: the vendored CC0 copy, or another checkout via MORS_REPO.
VENDORED = os.path.join(HERE, "fixtures", "mors")
MORS_ROOT = os.environ.get("MORS_REPO") or VENDORED
DATA = os.path.join(SPACE, "data")

# How many cases each suite must find, so that a wrong path or a lost file fails loudly.
# The vendored copy is pinned in fixtures/mors/PIN.json; a MORS_REPO checkout is expected at MORS Preset 0.1
# revision 15 (branch preset-rev15-captures: per-capture records, two new cases on main's 121).
# MORS State 0.1 has 81 cases (tests/state/cases, branch state-0.1); the vendored copy has none yet, so
# tests/test_state_cases.py is skipped there and with a checkout that lacks the directory.
# MORS_EXPECT_COUNTS="lore=81,preset=105,logic=775,state=81" overrides.
COUNTS_VENDORED = {"lore": 83, "preset": 135, "logic": 775, "state": 81}
COUNTS_REPO = {"lore": 83, "preset": 135, "logic": 775, "state": 81}


def expected_count(suite):
    env = os.environ.get("MORS_EXPECT_COUNTS")
    if env:
        pairs = dict(p.split("=", 1) for p in env.split(",") if "=" in p)
        if suite in pairs:
            return int(pairs[suite])
    if os.path.realpath(MORS_ROOT) == os.path.realpath(VENDORED):
        return COUNTS_VENDORED[suite]
    return COUNTS_REPO[suite]
