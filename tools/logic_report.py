#!/usr/bin/env python3
"""Print the MORS Logic table result row by row: python tools/logic_report.py [-v] [ID_PREFIX]"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tests"))

from logic_table import load_rows, run_row  # noqa: E402


def main():
    verbose = "-v" in sys.argv
    args = [a for a in sys.argv[1:] if a != "-v"]
    prefix = args[0] if args else ""
    defaults, rows = load_rows()
    ok = bad = 0
    for row in rows:
        if not row["id"].startswith(prefix):
            continue
        try:
            probs = run_row(defaults, row)
        except Exception as e:  # report crashes as failures
            probs = [("crash", None, repr(e))]
        if probs:
            bad += 1
            print("FAIL", row["id"], json.dumps(row.get("template"), ensure_ascii=False)[:120])
            if verbose:
                for p in probs:
                    print("    ", p[0], "| expected:", json.dumps(p[1], ensure_ascii=False)[:300], "| got:",
                          json.dumps(p[2], ensure_ascii=False, default=str)[:300])
        else:
            ok += 1
    print("%d rows, %d pass, %d fail" % (ok + bad, ok, bad))


if __name__ == "__main__":
    main()
