#!/usr/bin/env python3
"""Copy the MORS files this Space uses from a MORS checkout, at a pinned commit.

Everything copied is CC0 1.0 in the MORS repository (schemas/, tests/, examples/).

    python tools/sync_mors_fixtures.py /path/to/mors [COMMIT] [TAG]

COMMIT (default: the checkout's origin/main; tests/fixtures/mors/PIN.json records the one used) provides everything: the Lore, Preset and State conformance cases and the
Logic table with their documents, tests/FORMAT.md and tests/README.md, the examples the tests read, the
preset, lore, state and trace schemas, the Lantern preset and case and the Lantern turn trace. The Trace 0.3
draft is on main since preview-2026-12, so there is no separate trace commit any more. Files are read with
`git show`, so the checkout's working tree is never touched. The vendored directories are replaced whole,
so a file removed upstream goes here too.
"""
import json
import os
import shutil
import subprocess
import sys

TAG = None

HERE = os.path.dirname(os.path.abspath(__file__))
SPACE = os.path.dirname(HERE)
FIXTURES = os.path.join(SPACE, "tests", "fixtures", "mors")
DATA = os.path.join(SPACE, "data")

# directories mirrored whole, in the repository layout, so relative preset/book paths resolve
TREES = ("tests/lore", "tests/preset", "tests/state", "tests/logic",
         "examples/preset", "examples/lore", "examples/state", "examples/chat", "examples/trace")
FILES = ("tests/FORMAT.md", "tests/README.md")
SCHEMAS = {
    "schemas/preset/0.1/schema.json": "preset-0.1.schema.json",
    "schemas/lore/0.1/schema.json": "lore-0.1.schema.json",
    "schemas/state/0.1/schema.json": "state-0.1.schema.json",
    "schemas/trace/0.3/schema.json": "trace-0.3.schema.json",
}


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
    commit = sys.argv[2] if len(sys.argv) > 2 else "origin/main"
    tag = sys.argv[3] if len(sys.argv) > 3 else TAG
    commit = git(repo, "rev-parse", commit + "^{commit}").decode().strip()
    n = 0
    for tree in TREES:
        dest = os.path.join(FIXTURES, tree)
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        for p in ls(repo, commit, tree):
            copy(repo, commit, p, os.path.join(FIXTURES, p))
            n += 1
    for p in FILES:
        copy(repo, commit, p, os.path.join(FIXTURES, p))
        n += 1
    # schemas and demo data used at run time
    for src, name in SCHEMAS.items():
        copy(repo, commit, src, os.path.join(DATA, "schemas", name))
    copy(repo, commit, "examples/preset/lantern.json", os.path.join(DATA, "lantern.preset.json"))
    copy(repo, commit, "tests/preset/cases/lantern.case.json", os.path.join(DATA, "lantern.case.json"))
    # in the Space the case sits next to its preset
    p = os.path.join(DATA, "lantern.case.json")
    with open(p, encoding="utf-8") as f:
        text = f.read()
    with open(p, "w", encoding="utf-8") as f:
        f.write(text.replace('"../../../examples/preset/lantern.json"', '"lantern.preset.json"'))
    copy(repo, commit, "examples/trace/lantern-turn.json", os.path.join(DATA, "lantern-turn.trace.json"))
    pin = {"repository": "https://github.com/MORS-RP/mors", "main": commit, "licence": "CC0-1.0"}
    if tag:
        pin["tag"] = tag
    with open(os.path.join(FIXTURES, "PIN.json"), "w", encoding="utf-8") as f:
        json.dump(pin, f, indent=2)
        f.write("\n")
    print("copied %d fixture files at %s plus schemas and demo data" % (n, commit[:7]))


if __name__ == "__main__":
    main()
