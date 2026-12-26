"""Capture text helpers shared by the Preset commit stage and the MORS State engine: `as` conversions (Preset §9.4)
and stripping with tidying (Preset §9.4 step 4)."""
import json
import re

from . import logic, state
from .util import js_trim

BOOL_TRUE = {"true", "yes", "on", "1"}
BOOL_FALSE = {"false", "no", "off", "0"}


def convert_as(text, kind):
    """`as` conversion of §9.4. Raises state.OpError(reason)."""
    if kind is None or kind == "text":
        return text
    if kind == "number":
        n = logic.as_number(text)
        if n is None:
            raise state.OpError("not_numeric")
        return n
    if kind == "bool":
        t = js_trim(text)
        low = t.lower() if t.isascii() else None
        if low in BOOL_TRUE:
            return True
        if low in BOOL_FALSE:
            return False
        raise state.OpError("not_bool")
    if kind == "json":
        try:
            return json.loads(text)
        except ValueError:
            raise state.OpError("json")
    return text


def strip_and_tidy(R, ranges):
    """§9.4 step 4: remove the union of the ranges (code point indexes), then tidy if anything was removed."""
    if not ranges:
        return R
    merged = []
    for a, b in sorted(ranges):
        if a == b:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    if not merged:
        return R
    out = []
    points = []
    last = 0
    for a, b in merged:
        out.append(R[last:a])
        points.append(sum(len(x) for x in out))
        last = b
    out.append(R[last:])
    text = "".join(out)
    # trailing spaces and tabs on the lines that held a removed range
    lines = re.split(r"(\r\n|\n|\r)", text)
    pos = 0
    res = []
    for k in range(0, len(lines), 2):
        line = lines[k]
        start, end = pos, pos + len(line)
        if any(start <= p <= end for p in points):
            line = line.rstrip(" \t")
        res.append(line)
        pos = end
        if k + 1 < len(lines):
            res.append(lines[k + 1])
            pos += len(lines[k + 1])
    text = "".join(res)
    text = re.sub(r"(?:\r\n|\n|\r){3,}", lambda m: _first_two_breaks(m.group(0)), text)
    return js_trim(text)


def _first_two_breaks(s):
    br = re.findall(r"\r\n|\n|\r", s)
    return br[0] + br[1]
