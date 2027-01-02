"""MORS Lore 0.1 activation, portable policy (Lore §6), usable turn by turn on a live chat.

The algorithm is an independent evaluator written from the Lore 0.1 text (sections 3, 3.1, 4.2, 5, 5.1, 6,
6.1-6.9, 8), Preset 0.1 §6.3/§6.4/§7.7/§10.4, Trace 0.2 and tests/FORMAT.md (mors.lore.case). It passes the
70 conformance cases of tests/lore/cases (see tests/test_lore_cases.py).

Readings where the text does not decide are marked V-n in comments (the evaluator's original report numbers).

Two entry points:

- `evaluate(case, books)`: one activation from the inputs of a `mors.lore.case` (the conformance form);
- `Lorebooks(books).activate(chat, seed=..., names=..., placed=...)`: the same activation for a live chat,
  returning an `Activation` with the decisions, the deliveries per slot, and the admitted entries that a
  preset engine places (Preset §6.3).
"""
import json
import math
import os
import re
import unicodedata
from decimal import Decimal, ROUND_DOWN

M64 = (1 << 64) - 1
GOLDEN = 0x9E3779B97F4A7C15

# ---------------------------------------------------------------- randomness (§6.7, Preset §7.7)


def fnv1a64(data: bytes) -> int:
    h = 0xCBF29CE484222325
    for b in data:
        h ^= b
        h = (h * 0x100000001B3) & M64
    return h


def mix64(z: int) -> int:
    z &= M64
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & M64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & M64
    return z ^ (z >> 31)


def roll_parts(seed: int, parts):
    addr = "\u0000".join(parts).encode("utf-8")
    h = fnv1a64(addr)
    x = mix64(((seed ^ h) + GOLDEN) & M64)
    u = (x >> 11) / float(1 << 53)
    return h, x, u


def trunc10(u: float) -> float:
    return float(Decimal(u).quantize(Decimal("1e-10"), rounding=ROUND_DOWN))


def parse_seed(s):
    if s is None:
        return 0  # V-42: absent seed -> 0
    s = str(s)
    if s.lower().startswith("0x"):
        return int(s, 16) & M64
    return int(s) & M64


# ---------------------------------------------------------------- text helpers (§6.1)

NOSPACE_RANGES = [
    # Han
    (0x2E80, 0x2E99), (0x2E9B, 0x2EF3), (0x2F00, 0x2FD5), (0x3005, 0x3005), (0x3007, 0x3007),
    (0x3021, 0x3029), (0x3038, 0x303B), (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFA6D),
    (0xFA70, 0xFAD9), (0x16FE2, 0x16FE3), (0x16FF0, 0x16FF1), (0x20000, 0x2A6DF), (0x2A700, 0x2EBEF),
    (0x2EBF0, 0x2EE5F), (0x2F800, 0x2FA1F), (0x30000, 0x3134F), (0x31350, 0x323AF),
    # Hiragana
    (0x3041, 0x3096), (0x309D, 0x309F), (0x1B001, 0x1B11F), (0x1B132, 0x1B132), (0x1B150, 0x1B152),
    (0x1F200, 0x1F200),
    # Katakana
    (0x30A1, 0x30FA), (0x30FD, 0x30FF), (0x31F0, 0x31FF), (0x32D0, 0x32FE), (0x3300, 0x3357),
    (0xFF66, 0xFF6F), (0xFF71, 0xFF9D), (0x1AFF0, 0x1AFFE), (0x1B000, 0x1B000), (0x1B120, 0x1B122),
    (0x1B155, 0x1B155), (0x1B164, 0x1B167),
    # Thai
    (0x0E01, 0x0E3A), (0x0E40, 0x0E5B),
    # Lao
    (0x0E81, 0x0EDF),
    # Khmer
    (0x1780, 0x17FF), (0x19E0, 0x19FF),
    # Myanmar
    (0x1000, 0x109F), (0xA9E0, 0xA9FE), (0xAA60, 0xAA7F), (0x116D0, 0x116E3),
]


def is_nospace(c: str) -> bool:
    o = ord(c)
    for a, b in NOSPACE_RANGES:
        if a <= o <= b:
            return True
    return False


def is_word(c: str) -> bool:
    cat = unicodedata.category(c)
    return cat[0] in ("L", "N", "M") or cat == "Pc"


def blocks(c) -> bool:
    return c is not None and is_word(c) and not is_nospace(c)


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def fold(s: str) -> str:
    # V-35: case-insensitive comparison = NFC(casefold(NFC(x))) on both sides; boundaries read on the folded text
    return nfc(nfc(s).casefold())


def key_spec(k, scan):
    if isinstance(k, str):
        return {"text": k, "case_sensitive": False, "whole_words": scan["whole_words"], "prefix": False}
    return {
        "text": k.get("text", ""),
        "case_sensitive": bool(k.get("case_sensitive", False)),
        "whole_words": k.get("whole_words", scan["whole_words"]),
        "prefix": bool(k.get("prefix", False)),
    }


def key_matches(buf: str, ks) -> bool:
    text = ks["text"]
    if ks["case_sensitive"]:
        b, t = nfc(buf), nfc(text)
    else:
        b, t = fold(buf), fold(text)
    if t == "":
        return False  # V-35: an empty key never matches
    start = 0
    n = len(t)
    while True:
        i = b.find(t, start)
        if i < 0:
            return False
        if not ks["whole_words"]:
            return True
        before = b[i - 1] if i > 0 else None
        after = b[i + n] if i + n < len(b) else None
        if not blocks(before) and (ks["prefix"] or not blocks(after)):
            return True
        start = i + 1


# ---------------------------------------------------------------- regex (§6.2, Preset §10.4)


def flags_allowed(flags) -> bool:
    """Lore §6.9 / L4-8: flags the schema allows (letters of imsu); a repeated letter is regex_pattern, not this."""
    return flags is None or (isinstance(flags, str) and all(f in "imsu" for f in flags))


def regex_check(pattern: str, flags: str):
    """Return None if allowed, else a short reason."""
    if any(f not in "imsu" for f in flags) or len(set(flags)) != len(flags):
        return "flags"
    if len(pattern.encode("utf-16-le")) // 2 > 1000:
        return "length"
    # scan outside character classes for lookaround / backreferences / big braced quantifiers
    i, n, in_class = 0, len(pattern), False
    while i < n:
        c = pattern[i]
        if c == "\\":
            nxt = pattern[i + 1] if i + 1 < n else ""
            if not in_class and (nxt.isdigit() and nxt != "0"):
                return "backreference"
            if not in_class and nxt == "k":
                return "backreference"
            i += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
        elif c == "[":
            in_class = True
        elif c == "(" and any(pattern.startswith(p, i) for p in ("(?=", "(?!", "(?<=", "(?<!")):
            return "lookaround"
        elif c == "{":
            m = re.match(r"\{(\d+)(,(\d*))?\}", pattern[i:])
            if m:
                nums = [int(m.group(1))] + ([int(m.group(3))] if m.group(3) else [])
                if any(x > 1000 for x in nums):
                    return "quantifier"
        i += 1
    if _count_product(pattern) > 1000:
        return "quantifier"
    try:
        re.compile(_py_pattern(pattern), _py_flags(flags))
    except re.error:
        return "compile"
    return None


def _count_product(p: str) -> int:
    """Largest product of counts along a chain of nested braced quantifiers ({n}, {n,} -> n; {m,n} -> n; 0 -> 1)."""
    stack = [1]          # per open group: the largest product inside it so far
    i, n, in_class, best = 0, len(p), False, 1

    def quant(at):
        m = re.match(r"\{(\d+)(,(\d*))?\}", p[at:])
        if not m:
            return 0, 1
        v = int(m.group(3)) if m.group(3) else int(m.group(1))
        return len(m.group(0)), max(v, 1)
    while i < n:
        c = p[i]
        if c == "\\":
            i += 2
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
        if c == "(":
            stack.append(1)
            i += 1
            continue
        if c == ")":
            inner = stack.pop() if len(stack) > 1 else 1
            ln, cnt = quant(i + 1)
            stack[-1] = max(stack[-1], inner * cnt)
            best = max(best, stack[-1])
            i += 1 + ln
            continue
        ln, cnt = quant(i + 1) if i + 1 <= n else (0, 1)
        if ln:
            stack[-1] = max(stack[-1], cnt)
            best = max(best, stack[-1])
            i += 1 + ln
            continue
        i += 1
    return max([best] + stack)


def _py_pattern(p: str) -> str:
    # ECMAScript named groups (?<name>...) -> Python (?P<name>...)
    return re.sub(r"\(\?<(?![=!])", "(?P<", p)


def _py_flags(flags: str) -> int:
    f = 0
    if "i" in flags:
        f |= re.IGNORECASE
    if "m" in flags:
        f |= re.MULTILINE
    if "s" in flags:
        f |= re.DOTALL
    return f


def regex_matches(buf: str, pattern: str, flags: str) -> bool:
    return re.search(_py_pattern(pattern), nfc(buf), _py_flags(flags)) is not None


# ---------------------------------------------------------------- name substitution (Preset §6.4)


def substitute(text: str, names):
    if not names:
        return text
    ch, us = names.get("char", ""), names.get("user", "")

    def rep(m):
        return ch if m.group(1).lower() == "char" else us

    text = re.sub(r"\{\{(char|user)\}\}", rep, text, flags=re.IGNORECASE | re.ASCII)
    text = text.replace("<BOT>", ch).replace("<CHAR>", ch).replace("<USER>", us)
    return text


# ---------------------------------------------------------------- slots

ORDINARY_SLOTS = [  # LoreAnchor list order (Preset §6.3) for fallback appending, then the rest
    "before_character", "after_character", "before_examples", "after_examples",
    "before_scenario", "after_scenario", "author_note_top", "author_note_bottom",
    "prompt_top", "prompt_bottom", "before_chat", "personality_append", "scenario_append",
]
KEYWORD_SLOTS = {"before_character", "after_character"}


def slot_key(pl):
    if not pl:
        return "after_character"
    s = pl.get("slot", "after_character")
    if s == "at_depth":
        return "at_depth:%d:%s" % (pl.get("depth", 0), pl.get("role", "system"))
    if s == "named":
        return "named:%s" % pl.get("name", "")
    return s


def slot_kind(key):
    if key.startswith("at_depth:"):
        return "at_depth"
    if key.startswith("named:"):
        return "named"
    return key


# ---------------------------------------------------------------- the evaluator

DEFAULT_SCAN = {"depth": 2, "include_names": True, "sources": ["chat"], "whole_words": True, "max_recursion": 3}


# Preset §12 reserved member names; Lore §3.2 checks them at any depth except inside book.state and activation.when
RESERVED_NAMES = {"api_key", "apiKey", "secret_key", "access_token", "password", "proxy", "proxy_password",
                  "reverse_proxy", "endpoint", "custom_url", "api_url", "base_url"}


def has_reserved(v, skip=()):
    """True if a dict key anywhere in v is reserved; skip lists key paths (tuples) not to enter"""
    def walk(x, path):
        if isinstance(x, dict):
            for k, y in x.items():
                if path + (k,) in skip:
                    continue
                if k in RESERVED_NAMES or walk(y, path + (k,)):
                    return True
        elif isinstance(x, list):
            return any(walk(y, path) for y in x)
        return False
    return walk(v, ())


_LORE_VALIDATOR = None


def lore_validator():
    """A JSON Schema validator for the MORS Lore 0.1 book schema (data/schemas/lore-0.1.schema.json)."""
    global _LORE_VALIDATOR
    if _LORE_VALIDATOR is None:
        import jsonschema
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "schemas",
                            "lore-0.1.schema.json")
        with open(path, encoding="utf-8") as f:
            _LORE_VALIDATOR = jsonschema.Draft202012Validator(json.load(f))
    return _LORE_VALIDATOR


def schema_findings(book):
    """Lore §3.1: (whether the book fails the schema outside `entries`, the indexes of the entries that fail it)."""
    whole = False
    bad_entries = set()
    for err in lore_validator().iter_errors(book):
        p = list(err.absolute_path)
        if len(p) >= 2 and p[0] == "entries" and isinstance(p[1], int):
            bad_entries.add(p[1])
        else:
            whole = True
    return whole, bad_entries


class Entry:
    pass


def load_case(path):
    with open(path, encoding="utf-8") as f:
        case = json.load(f)
    for k in ("expect", "readings"):
        case.pop(k, None)
    base = os.path.dirname(os.path.abspath(path))
    books = []
    for b in case.get("books", []):
        src = b.get("book", {})
        if "inline" in src:
            book = src["inline"]
        else:
            with open(os.path.join(base, src["path"]), encoding="utf-8") as f:
                book = json.load(f)
        books.append({"binding": b["binding"], "rank": b.get("rank"), "kind": b.get("kind"), "book": book})
    return case, books


KIND_ORDER = {"chat": 0, "persona": 1, "character": 2, "card": 2, "global": 3}


def ranked(books):
    """§6.5 (revision 10): books without an explicit rank take as their rank their position in the usual order
    (kind: chat, persona, character, global; then the order bound) among all bound books, counted from 0; explicit
    ranks stay as given. Books of equal rank are ordered by binding id (code point order)."""
    usual = sorted(range(len(books)), key=lambda i: (KIND_ORDER.get(books[i].get("kind"), 4), i))
    pos = {i: n for n, i in enumerate(usual)}
    out = []
    for i, b in enumerate(books):
        r = b.get("rank")
        out.append(dict(b, rank=r if isinstance(r, int) and not isinstance(r, bool) else pos[i]))
    return sorted(out, key=lambda b: (b["rank"], b["binding"]))


def evaluate(case, books):
    profile = case.get("profile", "extended")  # V-42: absent profile -> extended
    extended = profile == "extended"
    chat = case.get("chat", [])
    msg_count = case.get("message_count", len(chat))
    greeting = case.get("greeting")
    sources_text = case.get("sources", {}) or {}
    evidence = {(e["binding"], e["entry"]) for e in case.get("evidence", []) or []}
    seed = parse_seed(case.get("seed"))
    names = case.get("names")
    cost_fn = case.get("cost") or {"kind": "codepoints/4"}
    merged_budget = case.get("budget")
    context = case.get("context") or {}
    placed = case.get("placed") or {}
    author_note = case.get("author_note", True)

    diagnostics = []
    rolls = {}

    # ---- build entries
    entries = []
    noid = []  # entries without a usable id: no ref and no decision, but static checks, lints and group membership (L3-13)
    for bi, b in enumerate(ranked(books)):
        book = b["book"]
        # §3.1: a book that fails the schema outside `entries` is invalid as a whole and not bound; it gets one
        # `reserved_name` too if it holds a reserved name anywhere, its entries included (§3.2), and its entries
        # get no finding of their own
        book_bad, bad_entries = schema_findings(book)
        if book_bad:
            diagnostics.append({"code": "lore.invalid", "level": "error", "ref": b["binding"], "check": "schema"})
            if isinstance(book, dict):
                ents = book.get("entries") if isinstance(book.get("entries"), list) else []
                if has_reserved({k: v for k, v in book.items() if k != "entries"}, skip={("book", "state")}) or \
                        any(has_reserved(x, skip={("activation", "when")}) for x in ents):
                    diagnostics.append({"code": "lore.invalid", "level": "error", "ref": b["binding"],
                                        "check": "reserved_name"})
            continue
        bscan = dict(DEFAULT_SCAN)
        for k, v in (book.get("scan") or {}).items():
            if k != "budget":
                bscan[k] = v
        ns = (book.get("book") or {}).get("namespace")
        # §3.2: a reserved name outside entries (and outside book.state) makes the whole book invalid; it is not bound
        if has_reserved({k: v for k, v in book.items() if k != "entries"}, skip={("book", "state")}):
            diagnostics.append({"code": "lore.invalid", "level": "error", "ref": b["binding"], "check": "reserved_name"})
            continue
        for ei, raw in enumerate(book.get("entries", [])):
            e = Entry()
            e.noid = not isinstance(raw.get("id"), str) or raw.get("id") == ""
            if e.noid:  # §3.1: no usable id
                diagnostics.append({"code": "lore.invalid", "level": "error", "ref": b["binding"], "check": "schema", "index": ei})
            e.raw = raw
            e.binding = b["binding"]
            e.rank = b["rank"]
            e.book = book
            e.book_pos = bi
            e.pos = ei
            e.id = raw.get("id", "") if not e.noid else ""
            e.ref = "%s/%s" % (e.binding, e.id) if not e.noid else None
            e.ns = ns
            e.joiner = book.get("joiner", "\n")
            e.act = raw.get("activation")
            a = e.act or {}
            scan = dict(bscan)
            for k, v in (a.get("scan") or {}).items():
                if k != "budget":
                    scan[k] = v
            e.scan = scan
            e.mode = a.get("mode")
            e.enabled = raw.get("enabled", True) is not False
            e.order = raw.get("order", 100)
            e.priority = raw.get("priority", 0)
            e.exempt = bool(a.get("budget_exempt", False))
            e.content = substitute(raw.get("content", ""), names)
            e.slot = slot_key(raw.get("placement"))
            rec = a.get("recursion") or {}
            e.can_trigger = rec.get("can_trigger", True) is not False
            e.triggerable = rec.get("triggerable_by_lore", True) is not False
            e.emits = list(a.get("emits") or [])
            e.triggers = list(a.get("triggers") or [])
            # §6.6: group names compare by code points after NFC
            e.groups = [nfc(g) if isinstance(g, str) else g for g in ((a.get("group") or {}).get("names") or [])]
            w = (a.get("group") or {}).get("weight", 100)
            e.gweight = w if isinstance(w, (int, float)) and not isinstance(w, bool) else 100  # L4-9
            e.gselect = (a.get("group") or {}).get("select", "weight")
            e.dec = None  # final decision dict
            e.invalid = []  # static check names
            e.lint = []  # lore.lint checks; the entry stays valid (LS-46)
            e.unsupported = []
            if ei in bad_entries and not e.noid:
                e.invalid.append("schema")  # §3.1: one finding per entry however many violations
            if isinstance(raw, dict) and has_reserved(raw, skip={("activation", "when")}):
                e.invalid.append("reserved_name")  # §3.2: once per entry
            (noid if e.noid else entries).append(e)

    def who(e):
        # how a finding names its entry: the ref, or the binding and the index (§3.1)
        return {"ref": e.binding, "index": e.pos} if e.noid else {"ref": e.ref}

    def space(e):
        # tags and groups are local to their book unless the book has a namespace (§6.6)
        return ("ns", e.ns) if e.ns is not None else ("local", e.binding)

    # ---- static checks (§3.1)
    by_book = {}
    for e in sorted(entries + noid, key=lambda x: (x.book_pos, x.pos)):
        by_book.setdefault(e.binding, []).append(e)
    for bnd, es in by_book.items():
        ids = {}
        for e in es:
            if not e.noid:
                ids.setdefault(e.id, []).append(e)
        for i, group in ids.items():
            if len(group) > 1:
                for e in group:  # V-1: every entry sharing a duplicated id is invalid
                    e.invalid.append("duplicate_id")
        idset = set(ids)
        for e in es:
            p = e.raw.get("parent")
            if p is not None and p not in idset:
                e.lint.append("unknown_parent")
        # parent cycles: entries that lie on a cycle (V-38)
        parent_of = {}
        for e in es:
            if not e.noid and e.raw.get("parent") is not None and len(ids.get(e.id, [])) == 1:
                parent_of[e.id] = e.raw.get("parent")
        for e in es:
            if e.noid or e.id not in parent_of:
                continue
            seen = set()
            cur = e.id
            on_cycle = False
            while cur in parent_of and cur not in seen:
                seen.add(cur)
                cur = parent_of[cur]
                if cur == e.id:
                    on_cycle = True
                    break
            if on_cycle:
                e.lint.append("parent_cycle")
        for e in es:
            for t in e.triggers:
                if t.get("type") == "regex" and not flags_allowed(t.get("flags")):
                    if "schema" not in e.invalid:
                        e.invalid.append("schema")  # L4-8: the schema refuses the flags; no regex_pattern for them
                    # Lore revision 7 §3.1, §6.2: the trigger's pattern is still checked, under `u` alone
                    if regex_check(t.get("pattern", ""), "") is not None and "regex_pattern" not in e.invalid:
                        e.invalid.append("regex_pattern")
                    continue
                if t.get("type") == "regex":
                    if regex_check(t.get("pattern", ""), t.get("flags", "") or "") is not None:
                        if "regex_pattern" not in e.invalid:
                            e.invalid.append("regex_pattern")
                        break
            w = (e.act or {}).get("window") or {}
            if "min_messages" in w and "max_messages" in w and w["min_messages"] > w["max_messages"]:
                e.invalid.append("window_range")
    # groups (step 6, L3-10/L3-12): members are the entries whose names list the group, valid or not, id-less ones
    # included. A group's select is that of its first member in (binding rank, id) order that is valid apart from
    # zero_weights; a group with no such member has no select (no group_select, no zero_weights)
    gmembers = {}
    for e in entries + noid:
        for g in e.groups:
            if isinstance(g, str):
                gmembers.setdefault((space(e), g), []).append(e)
    gkey = lambda m: (m.rank, m.book_pos, m.id, m.pos)
    gsel = {}
    for g, ms in gmembers.items():
        valid = sorted([m for m in ms if not m.invalid and not m.noid], key=gkey)
        gsel[g] = valid[0].gselect if valid else None
    # zero_weights (§3.1, L3-11 A): every member counts, valid or not; one finding per entry
    for g, ms in gmembers.items():
        if g[0][0] == "local" and gsel[g] == "weight" and all(m.gweight == 0 for m in ms):
            for m in ms:
                if "zero_weights" not in m.invalid:
                    m.invalid.append("zero_weights")
    for e in sorted(entries + noid, key=lambda x: (x.book_pos, x.pos)):
        for chk in e.invalid:  # V-2: one diagnostic per invalid entry and check
            diagnostics.append({"code": "lore.invalid", "level": "error", **who(e), "check": chk})
        for chk in e.lint:
            diagnostics.append({"code": "lore.lint", "level": "warning", **who(e), "check": chk})
    # group_select: once per entry, however many of its groups it differs from (L3-10)
    differs = []
    for g, ms in gmembers.items():
        if gsel[g] is None:
            continue
        for m in ms:
            if m.gselect != gsel[g] and m not in differs:
                differs.append(m)
    for m in sorted(differs, key=gkey):
        diagnostics.append({"code": "lore.lint", "level": "warning", **who(m), "check": "group_select"})
    # empty_match (§6.2, L3-15): a trigger whose own pattern and flags are allowed and that matches ""; the entry
    # stays valid; one per entry, whatever its other triggers fail
    for e in entries + noid:
        for t in e.triggers:
            p = t.get("pattern")
            if t.get("type") == "regex" and isinstance(p, str) and flags_allowed(t.get("flags")) \
                    and regex_check(p, t.get("flags", "") or "") is None \
                    and regex_matches("", p, t.get("flags", "") or ""):
                diagnostics.append({"code": "lore.lint", "level": "warning", **who(e), "check": "empty_match"})
                break

    # ---- unsupported conditions (§4.2): only for entries the engine suppresses, so not for invalid or disabled ones
    # (L3-19 A; precedence invalid > disabled > suppressed)
    fallback_slot = {}
    for e in entries:
        if e.invalid or not e.enabled or not e.act:
            continue
        a = e.act
        feats = []
        if not extended:
            if "probability" in a:
                feats.append("probability")
            if "group" in a:
                feats.append("group")
            if "timing" in a:
                feats.append("timing")
            for t in e.triggers:
                ty = t.get("type")
                if ty in ("regex", "tag") and ty not in feats:
                    feats.append(ty)  # V-6: feature names "regex" / "tag"
            kind = slot_kind(e.slot)
            if kind in ("at_depth", "named"):
                feats.append("slot")
            elif kind not in KEYWORD_SLOTS:
                fallback_slot[e.ref] = True  # V-5: ordinary slot unsupported -> after_character via 5.1
        e.unsupported = feats
        for f in feats:
            diagnostics.append({"code": "lore.unsupported", "level": "warning", "ref": e.ref, "feature": f})

    # ---- timers from the activation history (§6.4, V-10)
    gens = [m.get("activated") for m in chat if m.get("role") == "assistant" and "activated" in m]
    cur_gen = len(gens) + 1
    timer = {}
    timers_left = {}  # Trace `timers`, informative: generations left after this one
    for e in entries:
        tm = (e.act or {}).get("timing") or {}
        s, c = tm.get("sticky", 0) or 0, tm.get("cooldown", 0) or 0
        last_fresh = None
        for gi, act in enumerate(gens, start=1):
            if e.ref in (act or []):
                if last_fresh is not None and gi <= last_fresh + s:
                    continue  # carried by stickiness, not a fresh activation
                last_fresh = gi
        sticky_now = cooling = False
        if last_fresh is not None:
            d = cur_gen - last_fresh
            if 1 <= d <= s:
                sticky_now = True
                timers_left[e.ref] = {"sticky_left": s - d}
            elif s < d <= s + c:
                cooling = True
                timers_left[e.ref] = {"cooldown_left": s + c - d}
        timer[e.ref] = (sticky_now and extended, cooling and extended)

    def mk(e, result, stage=None, reason=None, **kw):
        d = {"entry": e.ref, "result": result}
        if stage:
            d["stage"] = stage
            d["reason"] = reason
        d.update({k: v for k, v in kw.items() if v is not None})
        return d

    # ---- pre-candidate eligibility (step 3 conditions)
    evaluable = []
    for e in entries:
        if e.invalid:  # L2-10 A: an entry both disabled and invalid is reported invalid
            e.dec = mk(e, "stopped", "eligibility", "invalid")
            if "regex_pattern" in e.invalid:
                e.dec["regex_errors"] = [t.get("pattern") for t in e.triggers if t.get("type") == "regex"
                                         and regex_check(t.get("pattern", ""), (t.get("flags", "") or "")
                                                         if flags_allowed(t.get("flags")) else "") is not None]
        elif not e.enabled:
            e.dec = mk(e, "stopped", "eligibility", "disabled")
        elif e.unsupported:
            e.dec = mk(e, "stopped", "eligibility", "unsupported_condition")
        elif not e.act:
            e.dec = mk(e, "stopped", "match", "no_key_match", **{"pass": 0, "matched_keys": []})  # V-7
        elif e.mode == "manual" and not timer[e.ref][0]:
            e.dec = mk(e, "stopped", "eligibility", "manual_not_requested")
        else:
            evaluable.append(e)
    for e in entries:
        if e.dec is not None:
            e.dec.pop("pass_", None)

    # ---- scan buffer (step 1)
    def chat_part(scan):
        depth = scan["depth"]
        if depth == "all":
            msgs = chat
        elif isinstance(depth, int) and depth > 0:
            msgs = chat[-depth:]
        else:
            msgs = []
        lines = [("%s: %s" % (m.get("name", ""), m.get("text", ""))) if scan["include_names"] else m.get("text", "")
                 for m in msgs]
        return lines

    def buffer(e, lore_text):
        parts = chat_part(e.scan)
        for src in e.scan["sources"]:
            if src in ("chat", "lore"):  # LS-18 A: `lore` in sources has no effect in 0.1
                continue
            parts.append(sources_text.get(src, "") or "")
        if lore_text and extended:  # passes >= 1: the lore buffer, whatever sources lists
            parts.append(lore_text)
        return "\n".join(parts)

    def match_triggers(e, buf):
        """keys/regex triggers matched in buf -> (matched_keys list, score, any_regex, any_key)"""
        keys, score, any_regex, any_key = [], 0, False, False
        for t in e.triggers:
            ty = t.get("type")
            if ty == "keyword":
                for k in t.get("keys", []):
                    ks = key_spec(k, e.scan)
                    if key_matches(buf, ks):
                        if ks["text"] not in keys:
                            keys.append(ks["text"])
                        score += 1
                        any_key = True
            elif ty == "regex" and extended:
                if regex_matches(buf, t.get("pattern", ""), t.get("flags", "") or ""):
                    keys.append(t.get("pattern", ""))
                    score += 1
                    any_regex = True
        return keys, score, any_regex, any_key

    def secondary_ok(e, buf):
        sec = (e.act or {}).get("secondary")
        if not sec:
            return True, False
        res = [key_matches(buf, key_spec(k, e.scan)) for k in sec.get("keys", [])]
        logic = sec.get("logic", "and_any")
        if logic == "and_any":
            ok = any(res)
        elif logic == "and_all":
            ok = all(res)
        elif logic == "not_any":
            ok = not any(res)
        elif logic == "not_all":
            ok = not all(res)
        else:
            ok = False
        return ok, True

    def window_ok(e):
        w = (e.act or {}).get("window") or {}
        lo = w.get("min_messages", -math.inf)
        hi = w.get("max_messages", math.inf)
        return lo <= msg_count <= hi

    def greetings_ok(e):
        g = (e.act or {}).get("greetings")
        if g is None:
            return True
        return greeting is not None and greeting in g

    def maxrec(e):
        m = e.scan.get("max_recursion", 3)
        return math.inf if m == "unlimited" else int(m)

    # ---- passes (steps 3-7)
    activated = []  # entries in activation order
    act_pass = {}
    considered = set()
    pending = {}  # ref -> decision for entries never candidates (no_key_match / exclude_recursion / recursion_limit)
    group_winner = {}  # (space, name) -> winner entry (earlier passes)
    rank_of = lambda e: (e.rank, e.book_pos, e.id, e.pos)
    L = max([maxrec(e) for e in entries] + [0]) if extended else 0
    k = 0
    passes = 0
    cand_info = {}

    def tag_wakers(e):
        emitted = []
        for t in e.triggers:
            if t.get("type") != "tag":
                continue
            tag = t.get("tag")
            for a in activated:
                if space(a) == space(e) and tag in a.emits and a not in emitted:
                    emitted.append(a)
        return emitted

    def lore_text():
        return "\n".join(a.content for a in activated if a.can_trigger)

    def would_wake(e, kpass):
        """In pass kpass>=1: (via, keys, score, woken_by) or ('exclude', keys) or None."""
        w = tag_wakers(e)
        if w:
            return ("tag", [], 1, w)
        if any(t.get("type") in ("keyword", "regex") for t in e.triggers):  # LS-18 A: independent of sources
            buf = buffer(e, lore_text())
            keys, score, _, _ = match_triggers(e, buf)
            if keys:
                if not e.triggerable:
                    return ("exclude", keys, score, [])
                woken = []
                for a in activated:
                    if not a.can_trigger:
                        continue
                    ks2, _, _, _ = match_triggers(e, a.content)
                    if ks2:
                        woken.append(a)
                return ("recursion", keys, score, woken)
        return None

    while True:
        cands = []
        for e in evaluable:
            if e in considered:
                continue
            if k == 0:
                sticky_now = timer[e.ref][0]
                buf = buffer(e, "")
                keys, score, any_regex, any_key = match_triggers(e, buf)
                if sticky_now:
                    cands.append((e, "sticky", [], score, [], buf))  # Trace §2.4: sticky candidates list no keys
                elif e.mode == "always":
                    cands.append((e, "constant", [], 0, [], buf))
                elif e.mode == "triggered" and keys:
                    cands.append((e, "regex" if (any_regex and not any_key) else "key", keys, score, [], buf))
                elif (e.act or {}).get("retrieval") and (e.binding, e.id) in evidence and e.mode != "manual":
                    cands.append((e, "semantic", [], 0, [], buf))
                else:
                    pending[e.ref] = mk(e, "stopped", "match", "no_key_match", **{"pass": 0, "matched_keys": keys})
            else:
                if e.mode not in ("triggered",):
                    continue
                r = would_wake(e, k)
                if r is None:
                    continue
                via, keys, score, woken = r
                if via == "exclude":
                    if pending.get(e.ref, {}).get("reason") == "no_key_match":
                        pending[e.ref] = mk(e, "stopped", "match", "exclude_recursion",
                                            **{"pass": k, "matched_keys": keys})
                    continue
                if k > maxrec(e):
                    if pending.get(e.ref, {}).get("reason") in ("no_key_match", "exclude_recursion"):
                        pending[e.ref] = mk(e, "stopped", "match", "recursion_limit",
                                            **{"pass": k, "matched_keys": keys})
                    continue
                cands.append((e, via, keys, score, woken, buffer(e, lore_text())))
        survivors = []
        for (e, via, keys, score, woken, buf) in cands:
            considered.add(e)
            pending.pop(e.ref, None)
            info = {"pass": k, "via": via, "matched_keys": keys, "score": score,
                    "woken_by": [a.ref for a in woken] if via in ("tag", "recursion") else None}
            cand_info[e.ref] = info
            base = {"pass": k, "matched_keys": keys}
            if via == "sticky":
                survivors.append(e)
                continue
            # step 4 filters
            if via in ("key", "regex", "recursion"):
                ok, has = secondary_ok(e, buf)
                if not ok:
                    e.dec = mk(e, "stopped", "match", "secondary_logic", **base)
                    continue
                if has and via in ("key", "regex"):
                    info["via"] = "secondary"  # V-12
            if not window_ok(e):
                e.dec = mk(e, "stopped", "eligibility", "window")  # V-33
                continue
            if not greetings_ok(e):
                e.dec = mk(e, "stopped", "eligibility", "greeting")
                continue
            if timer[e.ref][1]:
                e.dec = mk(e, "stopped", "eligibility", "cooldown")
                if e.ref in timers_left:
                    e.dec["timers"] = dict(timers_left[e.ref])
                continue
            # step 5 probability (Extended)
            if extended and "probability" in (e.act or {}):
                p = e.act["probability"]
                if p <= 0:
                    e.dec = mk(e, "stopped", "selection", "chance", via=info["via"], **base)
                    continue
                if p < 1:
                    parts = ["prob", e.binding, e.id, str(k)]
                    _, _, u = roll_parts(seed, parts)
                    rolls[tuple(parts)] = trunc10(u)
                    info["roll"] = {"value": trunc10(u), "needed": p}
                    if not (u < p):
                        e.dec = mk(e, "stopped", "selection", "chance", via=info["via"],
                                   roll={"value": trunc10(u), "needed": p}, **base)
                        continue
            survivors.append(e)
        # step 6 groups (Extended)
        if extended:
            gm = {}
            gname_of = lambda m, key: space(m) == key[0] and key[1] in m.groups
            for e in survivors:
                for g in e.groups:
                    gm.setdefault((space(e), g), []).append(e)

            def gsort(key):
                (sp, name) = key
                nsname = sp[1] if sp[0] == "ns" else ""  # V-14
                rank = -1 if sp[0] == "ns" else min(x.rank for x in entries if x.binding == sp[1])
                return (nsname, name, rank)

            removed, won = set(), set()
            for gkey in sorted(gm, key=gsort):
                sp, name = gkey
                members = sorted([m for m in gm[gkey] if m.ref not in removed and m.ref not in won], key=rank_of)
                if not members:
                    continue
                nsname = sp[1] if sp[0] == "ns" else ""
                if gkey in group_winner:  # V-16
                    winner = group_winner[gkey]
                else:
                    # L3-12: the run-time select is the load-time one: the first member valid apart from zero_weights
                    mode = gsel.get(gkey) or members[0].gselect or "weight"
                    if len(members) == 1:
                        winner = members[0]  # V-13: no draw for a single member
                    elif mode == "order":
                        best = max(m.order for m in members)
                        winner = [m for m in members if m.order == best][0]
                    else:
                        pool = members
                        if mode == "score":
                            best = max(cand_info[m.ref]["score"] for m in members)
                            pool = [m for m in members if cand_info[m.ref]["score"] == best]  # V-15
                        if len(pool) == 1:
                            winner = pool[0]
                        else:
                            # §6.7: "group" ␀ namespace ␀ name ␀ pass, or "lgroup" ␀ binding ␀ name ␀ pass without one
                            parts = ["group", nsname, name, str(k)] if sp[0] == "ns" else ["lgroup", sp[1], name, str(k)]
                            total = sum(m.gweight for m in pool)
                            winner = pool[0]
                            if total == 0:  # L4-10: no value is drawn; the first survivor wins
                                u = None
                            else:
                                _, _, u = roll_parts(seed, parts)
                                rolls[tuple(parts)] = trunc10(u)
                            cum = 0
                            for m in pool if u is not None else []:
                                cum += m.gweight
                                if cum > u * total:
                                    winner = m
                                    break
                    group_winner[gkey] = winner
                for m in members:
                    if m is winner:
                        won.add(m.ref)
                    else:
                        removed.add(m.ref)
                        info = cand_info[m.ref]
                        m.dec = mk(m, "stopped", "selection", "group_lost", via=info["via"],
                                   group={"name": name, "winner": winner.ref},
                                   **{"pass": info["pass"], "matched_keys": info["matched_keys"]})
                        if "roll" in info:
                            m.dec["roll"] = info["roll"]
            survivors = [e for e in survivors if e.ref not in removed]
        for e in survivors:
            activated.append(e)
            act_pass[e.ref] = k
        passes = k + 1
        if not survivors:
            break

        def can_wake(e, kp):
            # L2-18 A: not yet a candidate, triggered, a route that works in a later pass, max_recursion allows it
            if e in considered or e.mode != "triggered" or maxrec(e) < kp:
                return False
            return any(t.get("type") == "tag" for t in e.triggers) or (
                e.triggerable and any(t.get("type") in ("keyword", "regex") for t in e.triggers))
        if k + 1 <= L and not any(can_wake(e, k + 1) for e in evaluable):
            break
        if k + 1 > L:
            # entries the next pass would have woken
            if extended:
                for e in evaluable:
                    if e in considered or e.mode != "triggered":
                        continue
                    r = would_wake(e, k + 1)
                    if r and r[0] != "exclude" and pending.get(e.ref, {}).get("reason") in ("no_key_match", "exclude_recursion"):
                        pending[e.ref] = mk(e, "stopped", "match", "recursion_limit",
                                            **{"pass": k + 1, "matched_keys": r[1]})
            break
        k += 1

    for e in entries:
        if e.dec is None and e.ref in pending and e not in activated:
            e.dec = pending[e.ref]

    # ---- cost
    def cost_of(e):
        if cost_fn.get("kind") == "fixed":
            costs = cost_fn.get("costs", {})
            if e.ref not in costs:  # L2-1: FORMAT lists every entry; a case that leaves one out is invalid
                raise ValueError(f"case lists no fixed cost for {e.ref}")
            return costs[e.ref]
        return math.ceil(len(e.content) / 4)

    # ---- budget (step 8)
    def bsort(e):
        return (0 if e.exempt else 1, 0 if e.mode == "always" else 1, -e.priority, e.order, e.rank, e.book_pos, e.id, e.pos)

    def limit_of(bud):
        if not bud:
            return None, None
        tok = bud.get("tokens")
        if tok is None and bud.get("context_fraction") is not None:
            ct = context.get("tokens")
            tok = math.floor(bud["context_fraction"] * ct) if ct is not None else None  # V-30
        return tok, bud.get("max_entries")

    admitted = set()
    cut = {}

    def walk(seq, bud):
        tok, mx = limit_of(bud)
        left = tok
        count = 0
        used = 0
        for e in seq:
            c = cost_of(e)
            if e.exempt:
                used += c
                if left is not None:
                    left -= c  # V-27: exempt entries are charged
                continue
            fits = (left is None or c <= left) and (mx is None or count < mx)
            if fits:
                used += c
                count += 1
                if left is not None:
                    left -= c
            else:
                cut[e.ref] = (c, None if left is None else max(left, 0))
        return used

    act_sorted = sorted(activated, key=bsort)
    for bnd in by_book:
        book = by_book[bnd][0].book
        bud = (book.get("scan") or {}).get("budget")
        if bud:
            walk([e for e in act_sorted if e.binding == bnd and e.ref not in cut], bud)
    remaining = [e for e in act_sorted if e.ref not in cut]
    budget_used = walk(remaining, merged_budget) if merged_budget else sum(cost_of(e) for e in remaining)
    admitted_list = [e for e in act_sorted if e.ref not in cut]

    # ---- placement (step 9)
    placed_slots = placed.get("slots")
    placed_outlets = placed.get("outlets")

    def is_placed(key):
        kind = slot_kind(key)
        if kind == "at_depth":  # §5: placed as Preset §5.4 says; never falls back (§5.1)
            return True
        if kind == "named":
            return placed_outlets is None or key[len("named:"):] in placed_outlets
        if placed_slots is None:
            return True
        return kind in placed_slots

    by_slot = {}
    for e in admitted_list:
        by_slot.setdefault(e.slot, []).append(e)
    psort = lambda e: (e.order, e.rank, e.book_pos, e.id, e.pos)
    for key in by_slot:
        by_slot[key].sort(key=psort)
    final = {}
    remapped = {}
    fallbacks = []  # (slot key, entries)
    dropped = {}
    for key, es in by_slot.items():
        if slot_kind(key) in ("author_note_top", "author_note_bottom") and author_note is False:
            for e in es:  # V-32: dropped, no fallback, no diagnostic
                dropped[e.ref] = "unbound_slot"
            continue
        forced = any(fallback_slot.get(e.ref) for e in es)
        if is_placed(key) and not forced:
            final.setdefault(key, []).extend(es)
        else:
            fallbacks.append((key, es))
    # keyword-profile unsupported ordinary slots: only the affected entries move
    order_idx = {s: i for i, s in enumerate(ORDINARY_SLOTS)}
    fallbacks.sort(key=lambda kv: (order_idx.get(slot_kind(kv[0]), 99), kv[0]))
    for key, es in fallbacks:
        kind = slot_kind(key)
        if kind == "named":
            for e in es:
                dropped[e.ref] = "unbound_outlet"
            diagnostics.append({"code": "lore.unbound_anchor", "level": "warning", "slot": key, "fallback": None})
            continue
        target = None
        for t in ("after_character", "before_character"):
            if is_placed(t) and (extended or t in KEYWORD_SLOTS):
                target = t
                break
        if target is None:
            for e in es:
                dropped[e.ref] = "unbound_slot"
        else:
            final.setdefault(target, []).extend(es)  # V-31: appended after the target's own entries
            for e in es:
                remapped[e.ref] = {"requested": {"anchor": slot_kind(key)}, "status": "remapped"}
        diagnostics.append({"code": "lore.unbound_anchor", "level": "warning", "slot": key, "fallback": target})

    def requested(e):
        # the placement the book asks for, defaults written (Trace §2, L3-24/L3-26)
        pl = e.raw.get("placement") or {}
        kind = slot_kind(e.slot)
        if kind == "at_depth":
            return {"anchor": "at_depth", "depth": pl.get("depth", 0), "role": pl.get("role", "system")}
        if kind == "named":
            return {"anchor": "named", "outlet": e.slot[len("named:"):]}
        return {"anchor": kind}

    texts = {}
    out_by_slot = {}
    for key, es in final.items():
        refs = [e.ref for e in es if e.content != ""]  # L3-27 A: by_slot lists delivered entries, not fired_empty
        if refs:
            out_by_slot[key] = refs
        t = ""
        first = True
        for e in es:
            if e.content == "":  # §5: an empty entry is not joined (an empty at_depth entry gives no message)
                continue
            if not first:
                t += e.joiner
            t += e.content
            first = False
        texts[key] = t

    # ---- decisions for activated entries
    for e in activated:
        info = cand_info[e.ref]
        base = {"pass": info["pass"], "via": info["via"], "matched_keys": info["matched_keys"]}
        if info["via"] == "sticky" and e.ref in timers_left:
            base["timers"] = dict(timers_left[e.ref])
        if info.get("woken_by") is not None:
            base["woken_by"] = info["woken_by"]
        if "roll" in info:
            base["roll"] = info["roll"]
        c = cost_of(e)
        if e.ref in cut:
            cc, left = cut[e.ref]
            cost = {"units": cc}
            if left is not None:
                cost["left"] = left
            e.dec = mk(e, "stopped", "admission", "budget_cut", cost=cost, **base)
        elif e.ref in dropped:
            e.dec = mk(e, "stopped", "placement", dropped[e.ref], cost={"units": c}, **base)
            e.dec["placement"] = {"requested": requested(e), "status": "unbound"}
        else:
            e.dec = mk(e, "fired_empty" if e.content == "" else "delivered", cost={"units": c}, **base)
            # Trace §2 placement (L3-24): empty for fired_empty wherever placed; remapped when it fell back; else bound
            status = "empty" if e.content == "" else "remapped" if e.ref in remapped else "bound"
            e.dec["placement"] = {"requested": requested(e), "status": status}

    decisions = {}
    for e in entries:
        if e.dec is None:
            e.dec = mk(e, "stopped", "match", "no_key_match", **{"pass": 0, "matched_keys": []})
        decisions.setdefault(e.ref, []).append(e.dec)

    # entry details for the bridge to a preset engine and for traces (not part of the conformance output)
    entry_info = []
    for e in sorted(entries, key=lambda x: (x.book_pos, x.pos)):
        pl = e.raw.get("placement") or {}
        entry_info.append({
            "ref": e.ref, "binding": e.binding, "id": e.id, "title": e.raw.get("title"),
            "content": e.content, "slot": e.slot, "requested": requested(e),
            "order": e.order, "depth": pl.get("depth", 0), "role": pl.get("role", "system"),
            "joiner": e.joiner, "sort": [e.rank, e.book_pos, e.id, e.pos],
            "admitted": e in admitted_list or e.ref in dropped,
            "cost": cost_of(e),
        })

    return {
        "by_slot": out_by_slot,
        "texts": texts,
        "decisions": decisions,
        "rolls": [{"address": list(a), "u": u} for a, u in rolls.items()],
        "passes": passes,
        "budget_used": budget_used,
        "budget_limit": limit_of(merged_budget)[0] if merged_budget else None,
        "diagnostics": diagnostics,
        "entries": entry_info,
    }


# ---------------------------------------------------------------- live-chat API

class Activation:
    """The result of one lore activation (Lore §6) for one generation.

    - `decisions`: ref string -> Trace 0.2 decision (one per entry with an id);
    - `by_slot` / `texts`: delivered refs and joined text per slot key, after the fallback of Lore §5.1;
    - `entries`: per-entry details in book order (content after name substitution, requested slot, order);
    - `passes`, `budget_used`, `budget_limit`, `rolls`, `diagnostics`.
    """

    def __init__(self, out):
        self.raw = out
        self.decisions = {ref: ds[0] for ref, ds in out["decisions"].items()}
        self.by_slot = out["by_slot"]
        self.texts = out["texts"]
        self.entries = out["entries"]
        self.passes = out["passes"]
        self.budget_used = out["budget_used"]
        self.budget_limit = out["budget_limit"]
        self.rolls = out["rolls"]
        self.diagnostics = out["diagnostics"]

    def admitted_refs(self):
        """The generation's activation history (Lore §6.4): every entry that passed admission,
        including entries then stopped at placement. Stored on the reply as `activated`."""
        return [e["ref"] for e in self.entries if e["admitted"]]

    def preset_lore_input(self):
        """Admitted entries in their requested slots, in the lore engine's order, in the shape a
        `mors.preset.case` gives lore to a preset engine (tests/FORMAT.md): the preset applies
        Preset §6.3 (fallback, unplaced outlets, the Author's Note) itself."""
        anchors, named, at_depth = {}, {}, []
        joiner = "\n"
        adm = [e for e in self.entries if e["admitted"]]
        adm.sort(key=lambda e: (e["order"], e["sort"][0], e["sort"][1], e["sort"][2], e["sort"][3]))
        for e in adm:
            joiner = e["joiner"]
            item = {"id": e["id"], "binding": e["binding"], "content": e["content"], "order": e["order"]}
            kind = slot_kind(e["slot"])
            if kind == "at_depth":
                item.update({"depth": e["depth"], "role": e["role"]})
                at_depth.append(item)
            elif kind == "named":
                named.setdefault(e["slot"][len("named:"):], []).append(item)
            else:
                anchors.setdefault(kind, []).append(item)
        return {"anchors": anchors, "named": named, "at_depth": at_depth, "joiner": joiner}


class Lorebooks:
    """Bound lorebooks for a chat: `[{"binding", "rank", "kind", "book"}]` (Lore §3, §6.5)."""

    def __init__(self, books):
        self.books = books

    def activate(self, chat, *, seed, names=None, placed=None, author_note=True, sources=None,
                 profile="extended", budget=None, context=None, greeting=None, message_count=None,
                 evidence=None):
        """Run Lore §6 for the next generation.

        `chat` is the current path before the generation, oldest first: `{id, name, role, text,
        activated?}`; `activated` is the activation history of an accepted generation (Lore §6.4).
        `seed` is the generation seed (Preset §7.7, Lore §6.7).
        """
        case = {"profile": profile, "chat": chat, "seed": str(seed), "names": names,
                "placed": placed or {}, "author_note": author_note, "sources": sources or {},
                "budget": budget, "context": context or {}, "evidence": evidence or []}
        if greeting is not None:
            case["greeting"] = greeting
        if message_count is not None:
            case["message_count"] = message_count
        return Activation(evaluate(case, self.books))
