"""Regex transforms (Preset 0.1 §10) and capture patterns (§9.4).

`TransformDef` is a transform checked at load: its `find` split into literal pattern text and tags (§10.3,
a tag may stand only where an atom may), its `replace` split into literal text, `$` sequences, `{{match}}`,
name tokens and output tags, plus the portable check of §10.4. `run_transform` applies it to one text.
"""
import re

from . import jsregex, logic
from .util import js_trim

NAME_TOKEN_RE = re.compile(r"\{\{(char|user)\}\}", re.IGNORECASE | re.ASCII)
MATCH_HEAD = "match"
# Preset §10.4: every transform per message and effect, and every capture's matching, runs under a time
# budget (at least 50 ms is recommended). A run over it raises TimeoutError.
TIME_BUDGET_S = 0.2


def _tag_atoms(src, errors):
    """Tags of a transform string, without standalone or `~` processing (§10.3: `~` trims nothing)."""
    atoms = logic.scan_tags(src, errors)
    for a in atoms:
        if a[0] == "tag" and a[1].kind == "pending":
            t = a[1]
            head = src[t.hs:t.he]
            if head.startswith(("#", "/")):
                t.kind = "control"
            else:
                t.kind = "out"
        elif a[0] == "tag" and a[1].kind == "raw":
            a[1].kind = "control"
    return atoms


def parse_replace(src, check):
    """Split a `replace` (§10.3) into parts. Returns (parts, errors)."""
    errors = []
    atoms = _tag_atoms(src, errors)
    parts = []
    for a in atoms:
        if a[0] == "t":
            parts.append(("lit", a[1]))
            continue
        t = a[1]
        if t.kind == "comment":
            continue
        if t.kind in ("control", "error"):
            if t.kind == "control":
                errors.append(logic.LoadError(t.start, "only output tags and comments are allowed here"))
            continue
        raw = src[t.start:t.end]
        head = src[t.hs:t.he]
        if NAME_TOKEN_RE.fullmatch(raw):
            parts.append(("name", raw[2:-2].lower()))
            continue
        if head == MATCH_HEAD:
            parts.append(("match",))
            continue
        node, errs = logic.parse_expr(src, check, t.hs, t.he)
        if errs:
            errors.extend(errs)
            continue
        parts.append(("expr", node, t.start))
    return parts, errors


def _escape_len(p, i):
    """Length of the escape starting at p[i] == '\\' and whether a tag may not start inside it."""
    n = p[i + 1] if i + 1 < len(p) else ""
    if n == "c":
        return 3
    if n == "x":
        return 4
    if n == "u":
        if i + 2 < len(p) and p[i + 2] == "{":
            j = p.find("}", i + 3)
            return (j - i + 1) if j >= 0 else len(p) - i
        return 6
    if n in ("p", "P"):
        j = p.find("}", i + 2)
        return (j - i + 1) if j >= 0 else len(p) - i
    if n == "k":
        j = p.find(">", i + 2)
        return (j - i + 1) if j >= 0 else len(p) - i
    return 2


def parse_find(src, check):
    """Split a `find` (§10.3) into ('lit', text) and ('tag', node or None, start) parts. Returns
    (parts, errors). A tag must stand where an atom may: not in a class, an escape, a group opener or braces."""
    errors = []
    atoms = _tag_atoms(src, errors)
    tag_at = {}
    for a in atoms:
        if a[0] == "tag":
            tag_at[a[1].start] = a[1]
    # walk the pattern, checking where each tag stands
    i = 0
    in_class = False
    n = len(src)
    bad = set()
    while i < n:
        if i in tag_at:
            t = tag_at[i]
            if in_class:
                bad.add(t.start)
            i = t.end
            continue
        c = src[i]
        if c == "\\":
            ln = _escape_len(src, i)
            for j in range(i + 1, min(i + ln, n)):
                if j in tag_at:
                    bad.add(j)
            i += ln
            continue
        if in_class:
            if c == "]":
                in_class = False
            i += 1
            continue
        if c == "[":
            in_class = True
            i += 1
            continue
        if c == "(" and i + 1 < n and src[i + 1] == "?":
            j = i + 2
            while j < n and src[j] not in ":=!>":
                if j in tag_at:
                    bad.add(j)
                    j = tag_at[j].end
                    continue
                j += 1
            if src.startswith("(?<=", i) or src.startswith("(?<!", i):
                j = i + 4
            i = j + 1 if j < n and j > i + 1 else i + 2
            continue
        if c == "{":
            j = i + 1
            while j < n and src[j] != "}":
                if j in tag_at:
                    bad.add(j)
                    j = tag_at[j].end
                    continue
                j += 1
            i = j + 1
            continue
        i += 1
    for b in sorted(bad):
        errors.append(logic.LoadError(b, "a tag may stand only where an atom may"))
    parts = []
    for a in atoms:
        if a[0] == "t":
            parts.append(("lit", a[1]))
            continue
        t = a[1]
        if t.start in bad:
            continue
        if t.kind == "comment":
            parts.append(("comment", None, t.start))
            continue
        if t.kind in ("control", "error"):
            if t.kind == "control":
                errors.append(logic.LoadError(t.start, "only output tags and comments are allowed here"))
            continue
        node, errs = logic.parse_expr(src, check, t.hs, t.he)
        if errs:
            errors.extend(errs)
            continue
        parts.append(("tag", node, t.start))
    errors.sort(key=lambda e: e.pos)
    return parts, errors


def placeholder_pattern(parts):
    """The pattern with each output tag replaced by one literal character and comments removed (§10.4)."""
    return "".join(p[1] if p[0] == "lit" else ("x" if p[0] == "tag" else "") for p in parts)


def find_only_tags(parts):
    return all(p[0] in ("tag", "comment") for p in parts)


# ---------------------------------------------------------------- substitution


def expand_dollars(template, m, ngroups, named, whole, capture_mode):
    """GetSubstitution as Preset §10.3 (transforms) / §9.4 (captures) adapt it."""
    out = []
    i = 0
    n = len(template)
    while i < n:
        c = template[i]
        if c != "$" or i + 1 >= n:
            out.append(c)
            i += 1
            continue
        d = template[i + 1]
        if d == "$":
            out.append("$")
            i += 2
            continue
        if d == "&" and not capture_mode:
            out.append(whole)
            i += 2
            continue
        if d.isdigit():
            two = template[i + 1:i + 3]
            if len(two) == 2 and two.isdigit():
                k = int(two)
                if k == 0:
                    out.append(whole)
                    i += 3
                    continue
                if 1 <= k <= ngroups:
                    out.append(m.group(k) or "")
                    i += 3
                    continue
            k = int(d)
            if k == 0:
                out.append(whole)
                i += 2
                continue
            if 1 <= k <= ngroups:
                out.append(m.group(k) or "")
                i += 2
                continue
            out.append("$")
            i += 1
            continue
        if d == "<":
            j = template.find(">", i + 2)
            if j >= 0 and (named or capture_mode):
                name = template[i + 2:j]
                try:
                    out.append(m.group(name) or "")
                except (IndexError, KeyError, Exception):
                    out.append("")
                i = j + 1
                continue
            out.append("$")
            i += 1
            continue
        out.append("$")
        i += 1
    return "".join(out)


class TransformDef:
    """A transform after load (§10). `valid` is False for a transform skipped at load (7.8)."""

    def __init__(self, idx, raw):
        self.idx = idx
        self.raw = raw
        self.id = raw.get("id")
        self.valid = True
        self.enabled = raw.get("enabled", True) is not False
        self.inputs = raw.get("inputs") or []
        self.effects = raw.get("effects") or []
        self.depth = raw.get("depth") or {}
        self.on_edit = raw.get("on_edit", True) is not False
        self.flags = raw.get("flags", "g")
        self.trim = [t for t in (raw.get("trim") or []) if t]
        self.when_src = raw.get("when")
        self.when = None
        self.find_src = raw.get("find", "")
        self.find_parts = []
        self.replace_src = raw.get("replace", "")
        self.replace_parts = []
        self.portable = None  # reason or None

    def applies(self, effect, input_kind, distance=None, on_edit=False):
        if not self.valid or not self.enabled or effect not in self.effects or input_kind not in self.inputs:
            return False
        if on_edit and not self.on_edit:
            return False
        if effect in ("prompt", "display") and input_kind != "lore" and distance is not None:
            lo = self.depth.get("min")
            hi = self.depth.get("max")
            if lo is not None and distance < lo:
                return False
            if hi is not None and distance > hi:
                return False
        return True


def build_pattern(td, tag_values):
    """The runnable pattern for one message: literal text plus each tag value as one escaped atom."""
    out = []
    vi = 0
    for p in td.find_parts:
        if p[0] == "lit":
            out.append(p[1])
        elif p[0] == "tag":
            out.append(jsregex.escape_literal(logic.output_text(tag_values[vi])))
            vi += 1
    return "".join(out)


def run_transform(td, text, find_values, replace_values, names):
    """Apply one transform to `text`. Returns (new_text, matches) or raises (re.error / RegexSyntaxError)."""
    pattern = build_pattern(td, find_values)
    flags = td.flags.replace("g", "")
    rx = jsregex.compile_js(pattern, flags)
    ngroups = rx.groups
    named = bool(rx.groupindex)
    glob = "g" in td.flags
    out = []
    last = 0
    count = 0
    found = list(rx.finditer(text, timeout=TIME_BUDGET_S)) if glob else \
        [m for m in [rx.search(text, timeout=TIME_BUDGET_S)] if m is not None]
    for m in found:
        whole = m.group(0)
        for t in td.trim:
            whole = whole.replace(t, "")
        rep = []
        vi = 0
        for part in td.replace_parts:
            k = part[0]
            if k == "lit":
                rep.append(expand_dollars(part[1], m, ngroups, named, whole, False))
            elif k == "match":
                rep.append(whole)
            elif k == "name":
                rep.append(names.get(part[1], ""))
            elif k == "expr":
                rep.append(logic.output_text(replace_values[vi]))
                vi += 1
        out.append(text[last:m.start()])
        out.append("".join(rep))
        last = m.end()
        count += 1
        if not glob:
            break
    if count == 0:
        return text, 0
    out.append(text[last:])
    return "".join(out), count
