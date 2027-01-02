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
# The vendored copy is pinned in fixtures/mors/PIN.json (MORS main 91201a0, 2026-12-28); a MORS_REPO checkout is
# expected at the same counts: 83 Lore 0.1 cases, 135 Preset cases (Preset 0.1 revision 19), the 775 Logic rows and
# 94 State 0.1 cases (tests/state/cases). MORS_EXPECT_COUNTS="lore=83,preset=135,logic=775,state=94" overrides.
COUNTS_VENDORED = {"lore": 83, "preset": 135, "logic": 775, "state": 94}
COUNTS_REPO = {"lore": 83, "preset": 135, "logic": 775, "state": 94}


def expected_count(suite):
    env = os.environ.get("MORS_EXPECT_COUNTS")
    if env:
        pairs = dict(p.split("=", 1) for p in env.split(",") if "=" in p)
        if suite in pairs:
            return int(pairs[suite])
    if os.path.realpath(MORS_ROOT) == os.path.realpath(VENDORED):
        return COUNTS_VENDORED[suite]
    return COUNTS_REPO[suite]
