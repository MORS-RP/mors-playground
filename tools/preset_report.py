#!/usr/bin/env python3
"""Run the Preset 0.1 conformance cases and print a per-case report: python tools/preset_report.py [-v] [PREFIX]"""
import glob
import json
import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
SPACE = os.path.dirname(HERE)
sys.path.insert(0, SPACE)

from mors_play.cases import compare, load_case, run_case  # noqa: E402

ROOT = os.environ.get("MORS_REPO") or os.path.join(SPACE, "tests", "fixtures", "mors")


def main():
    verbose = "-v" in sys.argv
    args = [a for a in sys.argv[1:] if a != "-v"]
    prefix = args[0] if args else ""
    ok = bad = 0
    for path in sorted(glob.glob(os.path.join(ROOT, "tests", "preset", "cases", "*.case.json"))):
        name = os.path.basename(path)[:-len(".case.json")]
        if not name.startswith(prefix):
            continue
        case, preset = load_case(path)
        try:
            res, *_ = run_case(case, preset)
            probs = compare(case.get("expect") or {}, res)
        except Exception:
            probs = [("crash", None, traceback.format_exc()[-1500:])]
        if probs:
            bad += 1
            print("FAIL", name)
            if verbose:
                for p in probs:
                    print("   ", p[0], "| expected:", json.dumps(p[1], ensure_ascii=False)[:700])
                    print("   ", " " * len(p[0]), "| got:     ", json.dumps(p[2], ensure_ascii=False, default=str)[:700]
                          if not isinstance(p[2], str) else p[2])
        else:
            ok += 1
            print("ok  ", name)
    print("%d cases, %d pass, %d fail" % (ok + bad, ok, bad))


if __name__ == "__main__":
    main()
