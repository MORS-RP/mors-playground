#!/usr/bin/env python3
"""Copy the MORS files this Space uses from a MORS checkout, at a pinned commit.

Everything copied is CC0 1.0 in the MORS repository (schemas/, tests/, examples/).

    python tools/sync_mors_fixtures.py /path/to/mors [MAIN_COMMIT] [TRACE_COMMIT]

MAIN_COMMIT (default: the pin below) provides the Lore and Preset conformance cases, the preset
and lore schemas and the Lantern preset. TRACE_COMMIT (default: the pin below) is the Trace 0.3
draft (branch `trace-0.3`): its schema, the Lantern turn example and its version of the Lantern
case (which adds `reply.id`). Files are read with `git show`, so the checkout's working tree is
never touched.
"""
import json
import os
import subprocess
import sys

MAIN_COMMIT = "4fbbc5c80fc415edf68a163ff3ebceab78d0f847"
TRACE_COMMIT = "aba2f60211c8bc58e80ea600283bc4581061ed26"

HERE = os.path.dirname(os.path.abspath(__file__))
SPACE = os.path.dirname(HERE)
FIXTURES = os.path.join(SPACE, "tests", "fixtures", "mors")
DATA = os.path.join(SPACE, "data")


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True).stdout


def ls(repo, commit, path):
    out = git(repo, "ls-tree", "-r", "--name-only", commit, path).decode()
    return [p for p in out.splitlines() if p]


def copy(repo, commit, path, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(git(repo, "show", "%s:%s" % (commit, path)))


def main():
    repo = sys.argv[1]
    main_c = sys.argv[2] if len(sys.argv) > 2 else MAIN_COMMIT
    trace_c = sys.argv[3] if len(sys.argv) > 3 else TRACE_COMMIT
    n = 0
    # conformance fixtures keep their repository layout, so relative preset/book paths resolve
    for prefix in ("tests/lore/", "tests/preset/", "examples/preset/", "examples/lore/"):
        for p in ls(repo, main_c, prefix):
            if p.endswith(".json"):
                copy(repo, main_c, p, os.path.join(FIXTURES, p))
                n += 1
    copy(repo, main_c, "tests/FORMAT.md", os.path.join(FIXTURES, "tests", "FORMAT.md"))
    # schemas and demo data used at run time
    copy(repo, main_c, "schemas/preset/0.1/schema.json", os.path.join(DATA, "schemas", "preset-0.1.schema.json"))
    copy(repo, main_c, "schemas/lore/0.1/schema.json", os.path.join(DATA, "schemas", "lore-0.1.schema.json"))
    copy(repo, trace_c, "schemas/trace/0.3/schema.json", os.path.join(DATA, "schemas", "trace-0.3.schema.json"))
    copy(repo, main_c, "examples/preset/lantern.json", os.path.join(DATA, "lantern.preset.json"))
    copy(repo, trace_c, "tests/preset/cases/lantern.case.json", os.path.join(DATA, "lantern.case.json"))
    # in the Space the case sits next to its preset
    p = os.path.join(DATA, "lantern.case.json")
    with open(p, encoding="utf-8") as f:
        text = f.read()
    with open(p, "w", encoding="utf-8") as f:
        f.write(text.replace('"../../../examples/preset/lantern.json"', '"lantern.preset.json"'))
    copy(repo, trace_c, "examples/trace/lantern-turn.json", os.path.join(DATA, "lantern-turn.trace.json"))
    with open(os.path.join(FIXTURES, "PIN.json"), "w", encoding="utf-8") as f:
        json.dump({"repository": "https://github.com/MORS-RP/mors", "main": main_c, "trace-0.3": trace_c,
                   "licence": "CC0-1.0"}, f, indent=2)
        f.write("\n")
    print("copied %d fixture files plus schemas and demo data" % n)


if __name__ == "__main__":
    main()
