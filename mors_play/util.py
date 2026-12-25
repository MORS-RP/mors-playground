"""Small shared helpers: seeded randomness, UTF-16 positions, canonical JSON, ECMAScript number text.

Spec references:
- Preset 0.1 §7.7 (SplitMix64 draws), Lore 0.1 §6.7 (addressed rolls);
- Preset 0.1 §14 (positions: 1-based line and column, 0-based offset, all in UTF-16 code units);
- Preset 0.1 §7.6 and RFC 8785 (number output, canonical JSON);
- Preset 0.1 §5.2 (whitespace is what ECMAScript String.prototype.trim removes).
"""
import hashlib
import json
import math
from decimal import Decimal

M64 = (1 << 64) - 1
GOLDEN = 0x9E3779B97F4A7C15
U64_MAX = M64

# ---------------------------------------------------------------- randomness


def mix64(z: int) -> int:
    """SplitMix64 mixing function (Preset §7.7)."""
    z &= M64
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & M64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & M64
    return z ^ (z >> 31)


def splitmix_x(seed: int, k: int) -> int:
    """x_k, the k-th (0-based) SplitMix64 output for `seed` (Preset §7.7)."""
    return mix64((seed + (k + 1) * GOLDEN) & M64)


def draw_u(seed: int, k: int) -> float:
    """Draw k as a double in [0, 1) (Preset §7.7)."""
    return (splitmix_x(seed, k) >> 11) / float(1 << 53)


def fnv1a64(data: bytes) -> int:
    h = 0xCBF29CE484222325
    for b in data:
        h ^= b
        h = (h * 0x100000001B3) & M64
    return h


def parse_seed(s) -> int:
    """A seed as carried in JSON: decimal string up to 2^64-1 or a 0x string (Preset §7.7)."""
    if s is None:
        return 0
    if isinstance(s, int):
        return s & M64
    s = str(s).strip()
    if s.lower().startswith("0x"):
        return int(s, 16) & M64
    return int(s) & M64


def seed_text(s) -> str:
    """Decimal without leading zeros, as Trace 0.3 §3.3 writes seeds."""
    return str(parse_seed(s))


# ---------------------------------------------------------------- text positions


def utf16_len(s: str) -> int:
    return sum(2 if ord(c) > 0xFFFF else 1 for c in s)


def u16_offset(s: str, i: int) -> int:
    """UTF-16 offset of code point index i in s."""
    return utf16_len(s[:i])


def pos_of(s: str, i: int) -> dict:
    """Preset §14 position of code point index i in s: line/col 1-based, offset 0-based, UTF-16 units.

    Lines end at LF, CRLF or CR.
    """
    line = 1
    col_start = 0
    j = 0
    while j < i and j < len(s):
        c = s[j]
        if c == "\r":
            if j + 1 < len(s) and s[j + 1] == "\n" and j + 1 < i:
                j += 1
            line += 1
            col_start = j + 1
        elif c == "\n":
            line += 1
            col_start = j + 1
        j += 1
    return {"line": line, "col": utf16_len(s[col_start:i]) + 1, "offset": utf16_len(s[:i])}


# ECMAScript WhiteSpace + LineTerminator (what String.prototype.trim removes)
JS_WS = set("\u0009\u000A\u000B\u000C\u000D          "
            "        　﻿")


def js_trim(s: str) -> str:
    a, b = 0, len(s)
    while a < b and s[a] in JS_WS:
        a += 1
    while b > a and s[b - 1] in JS_WS:
        b -= 1
    return s[a:b]


def is_blank(s: str) -> bool:
    return js_trim(s) == ""


# ---------------------------------------------------------------- numbers and canonical JSON


def num_text(x) -> str:
    """ECMAScript Number::toString (Preset §7.6; agrees with RFC 8785)."""
    if isinstance(x, bool):
        return "true" if x else "false"
    if isinstance(x, int):
        if abs(x) < 10 ** 21:
            return str(x)
        x = float(x)
    if x != x:
        return "NaN"
    if math.isinf(x):
        return "Infinity" if x > 0 else "-Infinity"
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    d = Decimal(repr(abs(x)))
    t = d.as_tuple()
    digits = list(t.digits)
    exp = t.exponent
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exp += 1
    ds = "".join(str(c) for c in digits)
    k = len(ds)
    n = exp + k
    if k <= n <= 21:
        out = ds + "0" * (n - k)
    elif 0 < n <= 21:
        out = ds[:n] + "." + ds[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + ds
    else:
        e = n - 1
        es = ("+" if e >= 0 else "-") + str(abs(e))
        out = (ds if k == 1 else ds[0] + "." + ds[1:]) + "e" + es
    return sign + out


def norm_num(x):
    """Keep integral doubles as ints so JSON output reads 3, not 3.0."""
    if isinstance(x, float) and x.is_integer() and abs(x) < 2 ** 53:
        return int(x)
    return x


def _jcs_key(k: str):
    return k.encode("utf-16-be")


def jcs(v) -> str:
    """RFC 8785 canonical JSON text of a JSON value."""
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, (int, float)):
        return num_text(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(jcs(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + jcs(v[k])
                              for k in sorted(v, key=_jcs_key)) + "}"
    raise TypeError("not a JSON value: %r" % (v,))


def digest(v) -> str:
    """`sha256:<hex>` over the RFC 8785 form of a JSON value (Trace 0.3 §2.2)."""
    return "sha256:" + hashlib.sha256(jcs(v).encode("utf-8")).hexdigest()


def deep_copy(v):
    return json.loads(json.dumps(v))
