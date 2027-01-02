"""MORS State 0.1 (draft of 2026-12-25): chat state as a module of its own.

`state.py` keeps MORS Preset 0.1 §9 (revision 15), which the chat engine and the Preset suite use. This module is
MORS State 0.1 with MORS Preset as its reference host (State §15.1) and MORS Lore 0.2 books (§15.2):

- declarations, types and constraints, static checks and lints (§3), conforming with a base and `max_step` (§3.4,
  §5.4), typed resolution of capture values (§6.3);
- owners, namespaces, dependencies and writers, and the bind diagnostics (§4);
- resolved operations applied by a writer, with locks and migrations (§5.2, §10.4, §11.2);
- captures by source (`reply`, `user`, `greeting`), each all or nothing, with per-capture records, in the preset and
  in lorebooks (§6); lore effects (§15.2); recorded verdict fallbacks (§3.6); agent parts (§15.3);
- commits and the state for a history by replay (§7, §8.1): seeds, opening greetings, start-state manual commits
  (the layers of §9.5), swipes, continues, edits, reprocess, rebuild, forks, deletion folds (§10.3);
- levels S0, S1, S2 and "S2 within window N" with the window form of a requirement (§8.2);
- migrations, normalising a snapshot and version changes (§11); the `mors.state` document (§12);
- the host functions `state_label`, `state_rank` and `state_instructions` (§3.7).

`Chat` holds one chat (its start and its path) with a `Binding` (the documents it binds); each step method changes
it as the user or the story does and reports what State says it reports. `state_cases.py` runs the
`mors.state.case` fixtures on it.
"""
import hashlib
import json
import math
import re

from . import jsregex, logic, transforms
from .captext import convert_as, strip_and_tidy
from .logic import Check, Evaluator, Limit, Unit, as_number, is_num, truthy, values_equal
from .state import OpError, deep_merge, json_patch
from .util import JS_WS, deep_copy, jcs, js_trim, norm_num

ID_RE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
SEG_RE = re.compile(r"[A-Za-z0-9_]{1,64}\Z")
_NAME_AT = re.compile(r"[a-z][a-z0-9_]{0,63}")
_STATE_NS = re.compile(r"state\.([a-z][a-z0-9_]{0,63})\.")
_SEG_AT = re.compile(r"[A-Za-z0-9_]{1,64}")
_DEC = json.JSONDecoder()
RESERVED_KEYS = {"global", "turn", "state", "picks"}
LEVELS = {"S0": 0, "S1": 1, "S2": 2}
LIMIT_VALUE = 1048576  # §3.4: every value, in its RFC 8785 form
NOBASE = object()  # "no base" (§3.4)
NON_STORY = ("card", "user")  # §2: the writers that are not the story's

TYPE_MEMBERS = {
    "text": {"enum", "ordered", "ignore_case", "aliases", "max_length", "labels"},
    "number": {"min", "max", "integer", "max_step", "labels"},
    "bool": set(),
    "list": {"items", "max", "when_full", "unique", "key"},
    "map": {"keys", "aliases", "fields", "values"},
    "any": set(),
}
CONSTRAINTS = set().union(*TYPE_MEMBERS.values())
HOST_SCOPES = {"preset": {"chat", "turn", "global"}, "lore": {"chat"}, "agent": {"chat"}}
LIST_OPS = ("push", "remove", "pop", "shift", "replace")
VALUE_ITEM_OPS = ("push", "remove", "replace", "upsert")


def diag(code, level, id=None, path=None, data=None, message=""):
    d = {"code": code, "level": level, "id": id, "path": path}
    if data is not None:
        d["data"] = data
    if message:
        d["message"] = message
    return d


def json_eq(a, b):
    """JSON equality, numbers by value (State §10.3, FORMAT)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) == type(b) and a == b
    if is_num(a) and is_num(b):
        return float(a) == float(b)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(json_eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(json_eq(a[k], b[k]) for k in a)
    return type(a) == type(b) and a == b


def u16_key(s):
    """Sort key: ascending UTF-16 code units, as RFC 8785 orders member names (§12.1 `locked`)."""
    return s.encode("utf-16-be")


def sha256_text(s):
    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- paths (§5.1, §6.2)


def parse_path(s, templates=False):
    """A path `chat.<name>` or `state.<key>.<name>` with key segments -> (ns, name, segs, name_end).

    A segment is `("k", key)`; with `templates`, a `[<capture template>]` segment is `("t", template)` (§6.2).
    Raises OpError('path')."""
    if not isinstance(s, str):
        raise OpError("path", "not a path")
    if s.startswith("chat."):
        ns, i = "chat", 5
    else:
        m = _STATE_NS.match(s)
        if not m or m.group(1) == "chat":
            raise OpError("path", "not a path: %s" % s)
        ns, i = m.group(1), m.end()
    m = _NAME_AT.match(s, i)
    if not m:
        raise OpError("path", "not a path: %s" % s)
    name, i = m.group(0), m.end()
    name_end = i
    segs = []
    while i < len(s):
        c = s[i]
        if c == ".":
            m = _SEG_AT.match(s, i + 1)
            if not m:
                raise OpError("path", "bad segment in %s" % s)
            segs.append(("k", m.group(0)))
            i = m.end()
        elif c == "[":
            if s.startswith('"', i + 1):
                try:
                    val, j = _DEC.raw_decode(s, i + 1)
                except ValueError:
                    raise OpError("path", "bad segment in %s" % s)
                if not isinstance(val, str) or not val or not s.startswith("]", j):
                    raise OpError("path", "bad segment in %s" % s)
                segs.append(("k", val))
                i = j + 1
            elif templates:
                j = s.find("]", i + 1)
                if j < 0 or j == i + 1 or "[" in s[i + 1:j]:
                    raise OpError("path", "bad segment in %s" % s)
                segs.append(("t", s[i + 1:j]))
                i = j + 1
            else:
                raise OpError("path", "bad segment in %s" % s)
        else:
            raise OpError("path", "bad segment in %s" % s)
    return ns, name, segs, name_end


def var_text(ns, name):
    return "chat." + name if ns == "chat" else "state.%s.%s" % (ns, name)


def bracketed(ns, name, keys):
    """A path with every key segment written as a bracket segment (§14 `data.var` of `state.locked`)."""
    return var_text(ns, name) + "".join("[" + jcs(k) + "]" for k in keys)


def ptr_esc(k):
    return k.replace("~", "~0").replace("/", "~1")


# ---------------------------------------------------------------- types and conforming (§3.2–§3.4)


def type_of(T):
    return (T or {}).get("type") or "any"


def norm_key(T, k):
    """§3.4 step 7: a key as the map type T normalises it (`keys: "lower"`, then `aliases`)."""
    if type_of(T) != "map" or not isinstance(k, str):
        return k
    low = T.get("keys") == "lower"
    if low:
        k = k.lower()
    for a, tgt in (T.get("aliases") or {}).items():
        if (a.lower() if low else a) == k:
            return tgt
    return k


def sub_type(T, k):
    """§5.2: the type at key segment k (normalised): `fields[k]`, else `values`, else `any`; None where the type is
    neither `map` nor `any` (not defined)."""
    if T is None:
        return None
    t = type_of(T)
    if t == "any":
        return {}
    if t != "map":
        return None
    f = T.get("fields") or {}
    if k in f:
        return f[k]
    if "values" in T:
        return T["values"]
    return {}


def item_type(T):
    """The type of an item of a list type (§6.3: the place of a `push` value), `any` when not a list."""
    if T is not None and type_of(T) == "list":
        return T.get("items") or {}
    return None


def enum_index(T, v):
    """The position of text `v` on T's enum, matched as conforming matches it (§3.4 step 3), or None."""
    if not isinstance(v, str):
        return None
    ic = T.get("ignore_case") is True
    enum = T.get("enum") or []

    def eq(a, b):
        return a == b or (ic and a.lower() == b.lower())

    for i, e in enumerate(enum):
        if eq(v, e):
            return i
    for a, tgt in (T.get("aliases") or {}).items():
        if eq(v, a) and tgt in enum:
            return enum.index(tgt)
    return None


def conform(v, T, base=NOBASE, fill=True):
    """§3.4: the value `v` conformed to type T with base `base`. Raises OpError(reason)."""
    r = _conform(v, T or {}, base, fill)
    if r is not None and not isinstance(r, (bool, int, float)) and len(jcs(r).encode("utf-8")) > LIMIT_VALUE:
        raise OpError("size")
    return r


def _conform(v, T, b, fill):
    if v is None:
        return None
    t = type_of(T)
    if t == "any":
        return deep_copy(v)
    if t == "text":
        if not isinstance(v, str):
            raise OpError("not_text")
        if "enum" in T:
            i = enum_index(T, v)
            if i is None:
                raise OpError("not_in_enum")
            return T["enum"][i]
        if "max_length" in T:
            return v[:int(T["max_length"])]
        return v
    if t == "number":
        if isinstance(v, bool):
            raise OpError("not_numeric")
        n = as_number(v)
        if n is None:
            raise OpError("not_numeric")
        if T.get("integer") is True:
            n = logic._round_half_away(logic._double(n), 0)
            if n is None:
                raise OpError("not_numeric")
        s = T.get("max_step")
        if is_num(s) and b is not NOBASE and is_num(b):
            n = min(max(n, b - s), b + s)
        if is_num(T.get("min")):
            n = max(n, T["min"])
        if is_num(T.get("max")):
            n = min(n, T["max"])
        return norm_num(n)
    if t == "bool":
        if not isinstance(v, bool):
            raise OpError("not_bool")
        return v
    if t == "list":
        if not isinstance(v, list):
            raise OpError("not_a_list")
        it = T.get("items") or {}
        items = [_conform(x, it, NOBASE, fill) for x in v]
        k = T.get("key")
        if k is not None:
            out = []
            for x in items:
                if not isinstance(x, dict) or x.get(k) is None:
                    raise OpError("not_keyed")
                if not any(values_equal(y[k], x[k]) for y in out):
                    out.append(x)
            items = out
        if T.get("unique") is True:
            out = []
            for x in items:
                if not any(values_equal(y, x) for y in out):
                    out.append(x)
            items = out
        m = T.get("max")
        if is_num(m) and len(items) > m:
            m = int(m)
            if T.get("when_full", "drop_oldest") == "ignore_new":
                items = items[:m]
            else:
                items = items[len(items) - m:]
        return items
    if t == "map":
        if not isinstance(v, dict):
            raise OpError("not_a_map")
        fields = T.get("fields")
        out = {}
        for k0, x in v.items():
            k = norm_key(T, k0)
            if k in out:
                raise OpError("key_collision")
            if fields is not None and k in fields:
                st = fields[k] or {}
            elif "values" in T:
                st = T["values"] or {}
            elif fields is not None:
                raise OpError("unknown_key")
            else:
                st = {}
            bb = b.get(k, NOBASE) if isinstance(b, dict) else NOBASE
            out[k] = _conform(x, st, bb, fill)
        if fill:
            for fk, ft in (fields or {}).items():
                if fk not in out and (ft or {}).get("default") is not None:
                    out[fk] = _conform(deep_copy(ft["default"]), ft, NOBASE, fill)
        return out
    return deep_copy(v)


def initial_value(decl):
    """§9.1: the default conformed with no base, or as written when that fails."""
    d = deep_copy(decl.get("default"))
    try:
        return conform(d, decl)
    except OpError:
        return d


def type_fits(v, T):
    """§3.2 'fits its type' (MORS Preset §9.2): `null` fits every type."""
    t = type_of(T)
    if v is None or t == "any":
        return True
    return logic.type_name(v) == {"text": "text", "number": "number", "bool": "bool", "list": "list",
                                  "map": "map"}.get(t, t)


# ---------------------------------------------------------------- documents and their static checks (§3.5)


class CaptureDef:
    pass


class Doc:
    """A declaring document bound to a chat: the preset (key `chat`), a lorebook (`book.state`) or an agent stub.

    `decl` holds the State members (State `$defs/HostDeclarations` or `BookState`). Static checks and lints run once,
    at load (`load_diags`); the valid declarations are in `vars` (name -> declaration, in declaration order)."""

    def __init__(self, kind, decl, doc_id, key=None, binding=None, rank=0, name=None, entries=None, requires=None,
                 cont=True, raw=None):
        self.kind = kind
        self.decl = decl or {}
        self.doc_id = doc_id
        self.name = name
        self.binding = binding
        self.rank = rank
        self.entries = entries or []
        self.requires = requires
        self.cont = cont
        self.raw = raw
        if kind == "preset":
            self.key, self.prefix, self.invalid = "chat", "", "preset.invalid"
        elif kind == "lore":
            self.key, self.prefix, self.invalid = self.decl.get("namespace"), "/book/state", "lore.invalid"
        else:
            self.key, self.prefix, self.invalid = key, "/declarations", "agent.invalid"
        self.state_version = self.decl.get("state_version", "")
        self._load()

    # ---- identity

    @property
    def writer(self):
        """§4.3 / §14: `preset`, `lore:<key>` (`lore` for a book without a namespace), `agent:<key>`. A book that
        names a namespace but declares no variables has no namespace (§4.1), so it writes as `lore`."""
        if self.kind == "preset":
            return "preset"
        if self.kind == "lore":
            return "lore:%s" % self.key if self.is_owner else "lore"
        return "agent:%s" % self.key

    @property
    def diag_id(self):
        """The id a finding about the whole document carries: a lorebook's binding id (MORS Lore §6.8)."""
        return self.binding if self.kind == "lore" else (self.key if self.kind == "agent" else None)

    @property
    def is_owner(self):
        """§4.1: the preset always; a book or an agent only when it declares chat variables (and names a valid key)."""
        if self.kind == "preset":
            return True
        if not self.decl.get("variables"):
            return False
        return isinstance(self.key, str) and bool(ID_RE.match(self.key)) and self.key not in RESERVED_KEYS \
            and self.key != "chat"

    def dep(self, ns):
        for d in self.decl.get("uses") or []:
            if isinstance(d, dict) and d.get("namespace") == ns:
                return d
        return None

    def reads(self, ns):
        return ns == self.key or self.dep(ns) is not None

    # ---- load

    def _id(self, name):
        return name if self.kind == "preset" else self.diag_id

    def _load(self):
        d = self.decl
        P = self.prefix
        out = self.load_diags = []
        self.vars = {}
        self.var_index = {}

        def invalid(check, path, id_=None):
            out.append(diag(self.invalid, "error", id=id_ if self.kind == "preset" else self.diag_id, path=path,
                            data={"check": check}))

        # §4.1 the key
        if self.kind == "lore" and (d.get("variables") or "namespace" in d):
            k = d.get("namespace")
            if d.get("variables") and k is None:
                invalid("namespace", P)
            elif k is not None and (not isinstance(k, str) or not ID_RE.match(k) or k in RESERVED_KEYS
                                    or k == "chat"):
                invalid("namespace", P + "/namespace")
        if self.kind == "agent" and d.get("variables"):
            k = self.key
            if not isinstance(k, str) or not ID_RE.match(k) or k in RESERVED_KEYS or k == "chat":
                invalid("namespace", P)
        # uses
        seen = set()
        for i, dep in enumerate(d.get("uses") or []):
            ns = (dep or {}).get("namespace")
            if ns == self.key or ns in seen:
                invalid("uses", "%s/uses/%d" % (P, i))
            seen.add(ns)
        # variables
        scopes = HOST_SCOPES[self.kind]
        seen_decl = set()
        self.host_vars = {}  # MORS Preset: valid `turn` and `global` declarations, (scope, name) -> declaration
        for i, v in enumerate(d.get("variables") or []):
            vp = "%s/variables/%d" % (P, i)
            name = v.get("name")
            # §3.5: one name twice in one namespace; a preset's `turn` and `global` variables are in no namespace,
            # and MORS Preset §9.2 counts duplicates per scope
            dkey = (v.get("scope", "chat"), name) if self.kind == "preset" else name
            if dkey in seen_decl:
                invalid("duplicate_variable", vp + "/name", name)
                continue
            seen_decl.add(dkey)
            if v.get("scope", "chat") == "chat":
                self.var_index.setdefault(name, i)
            scope = v.get("scope", "chat")
            if scope not in scopes:
                invalid("scope", vp + "/scope", name)
                continue
            if scope != "chat":
                if (set(v) & CONSTRAINTS) or "writers" in v or "fallback" in v:
                    invalid("scope", vp, name)
                # turn and global variables belong to the host (MORS Preset §9.1), not to a namespace
                if not type_fits(v.get("default"), v):
                    out.append(diag("logic.type", "warning", id=self._id(name), path=vp + "/default"))
                if not ((set(v) & CONSTRAINTS) or "writers" in v or "fallback" in v):
                    self.host_vars[(scope, name)] = v
                continue
            probs = type_problems(v, vp)
            if probs:
                for check, path in probs:
                    invalid(check, path, name)
                continue
            bad = False
            for w in v.get("writers") or []:
                if w == self.writer:
                    invalid("writer", vp + "/writers", name)
                    bad = True
            if "fallback" in v:
                agent_may = self.kind == "agent" or any(w == "agents" or str(w).startswith("agent:")
                                                        for w in v.get("writers") or [])
                fits = True
                try:
                    fits = json_eq(conform(deep_copy(v["fallback"]), v), v["fallback"])
                except OpError:
                    fits = False
                if not agent_may or not fits:
                    invalid("fallback", vp + "/fallback", name)
                    bad = True
            if bad:
                continue
            self.vars[name] = v
            # §3.2 defaults: a type mismatch is logic.type; a constraint mismatch is the `default` lint
            dv = v.get("default")
            if not type_fits(dv, v):
                out.append(diag("logic.type", "warning", id=self._id(name), path=vp + "/default"))
            else:
                try:
                    lint = not json_eq(conform(deep_copy(dv), v, fill=False), dv)
                except OpError:
                    lint = True
                if lint:
                    out.append(diag("state.lint", "warning", id=self._id(name), path=vp + "/default",
                                    data={"check": "default"}))
            # §3.5 lint enum_alias
            if type_of(v) == "text" and v.get("enum") and v.get("aliases"):
                ic = v.get("ignore_case") is True
                for a in v["aliases"]:
                    if any(a == e or (ic and a.lower() == e.lower()) for e in v["enum"]):
                        out.append(diag("state.lint", "warning", id=self._id(name),
                                        path="%s/aliases/%s" % (vp, ptr_esc(a)), data={"check": "enum_alias"}))
        # migrations (§11.1)
        self.migrations = []
        for i, m in enumerate(d.get("migrations") or []):
            mp = "%s/migrations/%d" % (P, i)
            op, var, to, vals = m.get("op"), m.get("var"), m.get("to"), m.get("values")
            ok = True
            if op == "rename":
                ok = var not in self.vars and to in self.vars and vals is None
            elif op == "drop":
                ok = var not in self.vars and to is None and vals is None
            elif op == "map":
                ok = var in self.vars and to is None and isinstance(vals, dict) and bool(vals)
            else:
                ok = False
            if not ok:
                invalid("migration", mp, var)
                continue
            self.migrations.append(m)
            if op == "map":
                decl = self.vars[var]
                for k in vals:
                    if k in (decl.get("enum") or []):
                        out.append(diag("state.lint", "warning", id=self._id(var),
                                        path="%s/values/%s" % (mp, ptr_esc(k)), data={"check": "migration_value"}))
        # captures (§6.1, §3.5)
        self.captures = []
        written = set()  # own list variables that captures or effects write, for the `unbounded` lint
        for i, c in enumerate(d.get("captures") or []):
            cd = CaptureDef()
            cd.doc, cd.idx, cd.id = self, i, c.get("id")
            cd.source = c.get("source", "reply")
            cd.pattern, cd.flags = c.get("pattern", ""), c.get("flags", "")
            cd.matches = c.get("matches", "all")
            cd.ops = c.get("ops") or []
            cd.strip = c.get("strip", True) is not False
            # §10.1: a capture whose tags stay in the text is re-read on an edit unless `on_edit` is false
            cd.reread = not cd.strip and c.get("on_edit", True) is not False
            cd.when = None
            cd.valid = True
            cp = "%s/captures/%d" % (P, i)
            if "on_edit" in c and c.get("strip", True) is not False:
                invalid("on_edit", cp + "/on_edit", cd.id)  # §3.5, §6.1
                cd.valid = False
            try:
                prob = jsregex.portable_problem(cd.pattern, cd.flags)
            except Exception:
                prob = "regex"
            if prob is not None:
                ok_compile = False
                try:
                    ok_compile = jsregex.compiles(cd.pattern, cd.flags)
                except Exception:
                    ok_compile = False
                invalid("capture_not_portable" if ok_compile else "regex_pattern", cp + "/pattern", cd.id)
                cd.valid = False
            if c.get("when") is not None:
                expr, errs = logic.parse_expr(c["when"], Check("capture_when", host_roots={"state"}))
                if errs:
                    out.extend(diag("logic.parse", "error", id=self._id(cd.id), path=cp + "/when") for _ in errs)
                    cd.valid = False
                cd.when = expr
            for j, op in enumerate(cd.ops):
                try:
                    ns, name, segs, _ = parse_path(op.get("var"), templates=True)
                except OpError:
                    invalid("capture_var", "%s/ops/%d/var" % (cp, j), cd.id)
                    cd.valid = False
                    continue
                if ns == self.key and self.is_owner_key():
                    if name not in self.vars:
                        invalid("capture_var", "%s/ops/%d/var" % (cp, j), cd.id)
                        cd.valid = False
                        continue
                    T = self.vars[name]
                    for kind, k in segs:
                        if kind == "t" and T is not None and type_of(T) not in ("map", "any"):
                            invalid("bracket_target", "%s/ops/%d/var" % (cp, j), cd.id)
                            cd.valid = False
                            break
                        # the type at the next place: a literal key names its field; a template key, `values`
                        T = sub_type(T, norm_key(T, k) if kind == "k" else None)
                    if type_of(self.vars[name]) == "list":
                        written.add(name)
                elif self.dep(ns) is None:
                    invalid("capture_var", "%s/ops/%d/var" % (cp, j), cd.id)
                    cd.valid = False
            self.captures.append(cd)
        # lore effects (§15.2, check effect_var)
        self.effects_ok = {}
        for i, e in enumerate(self.entries):
            ok = True
            for j, op in enumerate(e.get("effects") or []):
                try:
                    ns, name, segs, _ = parse_path(op.get("var"))
                except OpError:
                    ok = False
                    break
                if ns == self.key and self.is_owner_key():
                    if name not in self.vars:
                        ok = False
                        break
                    if type_of(self.vars[name]) == "list":
                        written.add(name)
                elif self.dep(ns) is None:
                    ok = False
                    break
            if not ok:
                out.append(diag(self.invalid, "error", id="%s/%s" % (self.binding, e.get("id")),
                                path="/entries/%d/effects" % i, data={"check": "effect_var"}))
            self.effects_ok[e.get("id")] = ok
        # §3.5 lint `unbounded`: once per list chat variable without `max` that a capture or an effect writes
        for name, v in self.vars.items():
            if name in written and "max" not in v:
                out.append(diag("state.lint", "warning", id=self._id(name),
                                path="%s/variables/%d" % (P, self.var_index[name]), data={"check": "unbounded"}))

    def is_owner_key(self):
        return self.kind == "preset" or bool(self.decl.get("variables"))


def type_problems(T, path):
    """§3.2 static rules for a type and its nested types: (check, path) pairs."""
    probs = []
    t = T.get("type")
    allowed = TYPE_MEMBERS.get(t or "any", set())
    for m in sorted(set(T) & CONSTRAINTS):
        if m not in allowed:
            probs.append(("constraint_type", "%s/%s" % (path, m)))
    if probs:
        return probs

    def rng(member):
        probs.append(("constraint_range", "%s/%s" % (path, member)))

    def is_int(x):
        return is_num(x) and float(x).is_integer()

    if t == "number":
        if is_num(T.get("min")) and is_num(T.get("max")) and T["min"] > T["max"]:
            rng("max")
        if "max_step" in T and not (is_num(T["max_step"]) and T["max_step"] > 0):
            rng("max_step")
        if T.get("integer") is True:
            for m in ("min", "max", "max_step"):
                if m in T and not is_int(T[m]):
                    rng(m)
        for i, lb in enumerate(T.get("labels") or []):
            if "value" in lb:
                rng("labels/%d" % i)
    elif t == "text":
        enum = T.get("enum")
        ic = T.get("ignore_case") is True
        if enum is not None:
            norm = [e.lower() if ic else e for e in enum]
            if not enum or len(set(norm)) != len(norm):
                rng("enum")
        for m in ("ordered", "ignore_case"):
            if m in T and enum is None:
                rng(m)
        if "aliases" in T:
            if enum is None or any(tgt not in enum for tgt in T["aliases"].values()):
                rng("aliases")
        if "max_length" in T and (not is_int(T["max_length"]) or T["max_length"] < 0 or enum is not None):
            rng("max_length")
        for i, lb in enumerate(T.get("labels") or []):
            if lb.get("value") not in (enum or []) or "min" in lb or "max" in lb:
                rng("labels/%d" % i)
    elif t == "list":
        if "max" in T and (not is_int(T["max"]) or T["max"] < 0):
            rng("max")
        if "when_full" in T and "max" not in T:
            rng("when_full")
        if "key" in T:
            if not (isinstance(T["key"], str) and SEG_RE.match(T["key"])):
                rng("key")
            if "items" in T and type_of(T["items"]) != "map":
                rng("items")
            if "unique" in T:
                rng("unique")
        if isinstance(T.get("items"), dict):
            probs.extend(type_problems(T["items"], path + "/items"))
    elif t == "map":
        low = T.get("keys") == "lower"
        al = T.get("aliases") or {}
        akeys = {(a.lower() if low else a) for a in al}
        for a, tgt in al.items():
            if (low and tgt != tgt.lower()) or ((tgt.lower() if low else tgt) in akeys):
                rng("aliases")
                break
        for fk, ft in (T.get("fields") or {}).items():
            if not SEG_RE.match(fk):
                rng("fields")
            elif isinstance(ft, dict):
                probs.extend(type_problems(ft, "%s/fields/%s" % (path, ptr_esc(fk))))
        if isinstance(T.get("values"), dict):
            probs.extend(type_problems(T["values"], path + "/values"))
    return probs


def writer_listed(writers, writer):
    """§4.3: whether a declaration's `writers` names `writer`."""
    if writer == "preset":
        return "preset" in writers
    if writer.startswith("lore"):
        return "lore" in writers or writer in writers
    if writer.startswith("agent:"):
        return "agents" in writers or writer in writers
    return False


def meets(engine, req):
    """§8.2: whether an engine's level meets a document's requirement."""
    if req is None:
        return True
    if isinstance(req, dict):
        rl, rw = req.get("level", "S2"), req.get("window")
    else:
        rl, rw = req, None
    el, ew = engine.get("level", "S2"), engine.get("window")
    if el == "S2" and ew is not None:
        if rl == "S2":
            return rw is not None and ew >= rw
        return True
    return LEVELS.get(el, 0) >= LEVELS.get(rl, 2)


# ---------------------------------------------------------------- binding (§4.1–§4.5)


class Binding:
    """The documents a chat binds and what bind resolves: owners in owner order, conflicts, dependencies and write
    targets (items they disable), and the bind diagnostics with `state.level` (§4.5)."""

    def __init__(self, preset, books, agents, engine):
        self.engine = engine
        self.preset = preset
        self.books = sorted(books, key=lambda b: (b.rank, b.binding))  # MORS Lore §6.5: rank, then binding id
        self.agents = list(agents)
        self.docs = [preset] + self.books + self.agents
        self.owners = []
        self.by_key = {}
        self.refused = set()
        self.diags = []
        self.book_by_binding = {b.binding: b for b in self.books}
        self.agent_by_key = {a.key: a for a in self.agents}
        for doc in self.docs:
            if not doc.is_owner:
                continue
            if doc.key in self.by_key:
                self.refused.add(id(doc))
                self.diags.append(diag("state.namespace_conflict", "error", id=doc.key,
                                       path=(doc.prefix + "/namespace") if doc.kind == "lore" else doc.prefix or None,
                                       data={"namespace": doc.key}))
                continue
            self.by_key[doc.key] = doc
            self.owners.append(doc)
        self.disabled_captures = set()
        self.disabled_entries = set()
        for doc in self.active_docs():
            self._check_deps(doc)
            self._check_targets(doc)
        for doc in self.active_docs():
            req = doc.requires
            if req is not None and not meets(engine, req):
                self.diags.append(diag("state.level", "warning", id=doc.binding if doc.kind == "lore" else None))

    def active_docs(self):
        return [d for d in self.docs if id(d) not in self.refused]

    def is_refused(self, doc):
        return id(doc) in self.refused

    def _check_deps(self, doc):
        for i, dep in enumerate(doc.decl.get("uses") or []):
            ns = dep.get("namespace")
            owner = self.by_key.get(ns)
            dp = "%s/uses/%d" % (doc.prefix, i)
            if owner is None:
                if not dep.get("optional"):
                    self.diags.append(diag("state.missing_dependency", "warning", id=ns, path=dp,
                                           data={"namespace": ns}))
                continue
            for j, name in enumerate(dep.get("variables") or []):
                if name not in owner.vars:
                    self.diags.append(diag("state.missing_dependency", "warning", id=ns,
                                           path="%s/variables/%d" % (dp, j), data={"namespace": ns, "var": name}))

    def target_problem(self, doc, writer, ns, name):
        """§4.3 at bind: None, 'missing' (the owner does not declare it) or 'denied'."""
        owner = self.by_key.get(ns)
        if owner is None:
            return None
        if name not in owner.vars:
            return "missing"
        if not self.may_write(doc, writer, ns, name):
            return "denied"
        return None

    def _report_target(self, doc, prob, ns, var, path):
        if prob == "missing":
            self.diags.append(diag("state.missing_dependency", "warning", id=ns, path=path,
                                   data={"namespace": ns, "var": var}))
        else:
            self.diags.append(diag("state.denied", "warning", id=ns, path=path, data={"var": var, "writer": doc.writer}))

    def _check_targets(self, doc):
        for cd in doc.captures:
            if not cd.valid:
                continue
            for j, op in enumerate(cd.ops):
                try:
                    ns, name, _, _ = parse_path(op.get("var"), templates=True)
                except OpError:
                    continue
                if ns == doc.key and doc.is_owner:
                    continue
                prob = self.target_problem(doc, doc.writer, ns, name)
                if prob:
                    self._report_target(doc, prob, ns, op.get("var"), "%s/captures/%d/ops/%d" % (doc.prefix, cd.idx, j))
                    self.disabled_captures.add((id(doc), cd.idx))
        for i, e in enumerate(doc.entries):
            if not doc.effects_ok.get(e.get("id"), True):
                continue
            for j, op in enumerate(e.get("effects") or []):
                try:
                    ns, name, _, _ = parse_path(op.get("var"))
                except OpError:
                    continue
                if ns == doc.key and doc.is_owner:
                    continue
                prob = self.target_problem(doc, doc.writer, ns, name)
                if prob:
                    self._report_target(doc, prob, ns, op.get("var"), "/entries/%d/effects/%d" % (i, j))
                    self.disabled_entries.add((id(doc), e.get("id")))

    def may_write(self, wdoc, writer, ns, name):
        """§4.3: a document writes its own namespace, and another's variable through `uses` and `writers`. Card
        seeds, recorded fallbacks and manual commits are not limited by `writers`."""
        if writer in ("card", "user", "fallback"):
            return True
        owner = self.by_key.get(ns)
        if owner is None:
            return True
        if wdoc is not None and wdoc is owner:
            return True
        if wdoc is None:
            return False
        dep = wdoc.dep(ns)
        if dep is None:
            return False
        if dep.get("variables") is not None and name not in dep["variables"]:
            return False
        return writer_listed(owner.vars[name].get("writers") or [], writer)

    def capture_docs(self):
        """§6.6: the documents whose captures run, in owner order: the preset, then the books in binding order."""
        return [d for d in [self.preset] + self.books if not self.is_refused(d)]

    def verdicts(self):
        """§3.6: (owner, name, declaration) of every verdict, in owner order then declaration order."""
        return [(o, n, v) for o in self.owners for n, v in o.vars.items() if "fallback" in v]

    def agent_may_write(self, ns, name):
        return any(self.may_write(a, a.writer, ns, name) for a in self.agents)

    def var_decl(self, ns, name):
        owner = self.by_key.get(ns)
        return owner.vars.get(name) if owner else None


# ---------------------------------------------------------------- the state


class St:
    """A state (§2): the namespaces of bound owners (`ns`: key -> {name: value}), the pick map, the locked set."""

    __slots__ = ("ns", "picks", "locked")

    def __init__(self, ns=None, picks=None, locked=None):
        self.ns = ns if ns is not None else {}
        self.picks = picks if picks is not None else {}
        self.locked = locked if locked is not None else set()

    def copy(self):
        return St({k: dict(v) for k, v in self.ns.items()}, dict(self.picks), set(self.locked))

    def head(self, binding):
        """As the `head` of a `mors.state` document (§12.1)."""
        return {"chat": deep_copy(self.ns.get("chat", {})), "picks": deep_copy(self.picks),
                "namespaces": {o.key: deep_copy(self.ns.get(o.key, {})) for o in binding.owners if o.key != "chat"},
                "locked": sorted(self.locked, key=u16_key)}

    def roots(self):
        """The `chat` and `state` roots an expression reads (§4.2)."""
        return {"chat": self.ns.get("chat", {}), "state": {k: v for k, v in self.ns.items() if k != "chat"}}


class Ctx:
    """One run of operations: whether they are being made (`state.locked` is reported) or replayed, the
    diagnostics, and the `state.migrate` reports already made for the derived state (§11.2: once per migration)."""

    def __init__(self, making=False, diags=None, mig_seen=None):
        self.making = making
        self.diags = diags if diags is not None else []
        self.mig_seen = mig_seen if mig_seen is not None else set()


def _lookup(v, keys):
    """(present, value) at `keys` under `v`; a value in the way that is not a map holds nothing (§5.2 step 5)."""
    for k in keys:
        if not isinstance(v, dict) or k not in v:
            return False, None
        v = v[k]
    return True, v


_LOCK_CACHE = {}


def lock_parts(p):
    """A lock path (§10.4) -> (namespace, variable, keys), or None when it does not parse."""
    r = _LOCK_CACHE.get(p)
    if r is None:
        try:
            ns, name, segs, _ = parse_path(p)
            r = (ns, name, tuple(k for _, k in segs))
        except OpError:
            r = False
        if len(_LOCK_CACHE) < 100000:
            _LOCK_CACHE[p] = r
    return r or None


def locks_of(locked, ns, name):
    """The lock paths on one variable: [(lock path, keys)], in the order `locked` uses (§12.1)."""
    out = []
    for p in sorted(locked, key=u16_key):
        r = lock_parts(p)
        if r is not None and r[0] == ns and r[1] == name:
            out.append((p, r[2]))
    return out


def is_locked_at(locked, ns, name, keys):
    """§3.7 `state_locked`, §5.2 step 2: the variable, a key path between it and `keys`, or `keys` itself is a lock
    path."""
    keys = tuple(keys)
    return any(lk == keys[:len(lk)] for _, lk in locks_of(locked, ns, name))


def resolve_name(T, M, k):
    """§5.5: the normalised key `k` of a map of type T with `names`, resolved against its value M ->
    (key, by, to_or_candidates); `by` is None for a key of M or a new key that nothing fitted."""
    if not isinstance(M, dict) or not isinstance(k, str):
        return k, None, None
    if k in M:  # 1. key
        return k, None, None
    n = (T.get("names") or {}).get("nicknames")
    if n is not None:  # 2. nickname
        found = [K for K, v in M.items() if isinstance(v, dict) and isinstance(v.get(n), list)
                 and any(isinstance(t, str) and norm_key(T, t) == k for t in v[n])]
        if len(found) == 1:
            return found[0], "nickname", found[0]
        if len(found) > 1:
            return k, "ambiguous", sorted(found, key=u16_key)

    def prefix(a, b):  # `a` starts with `b` followed by whitespace (MORS Logic §2)
        return len(a) > len(b) and a.startswith(b) and a[len(b)] in JS_WS

    found = [K for K in M if isinstance(K, str) and (prefix(K, k) or prefix(k, K))]  # 3. prefix
    if len(found) == 1:
        return found[0], "prefix", found[0]
    if len(found) > 1:
        return k, "ambiguous", sorted(found, key=u16_key)
    return k, None, None  # 4. new


def is_message_scope(mc):
    return isinstance(mc, dict) and mc.get("scope") == "message"


def manual_seq(m, swipe=None):
    """§10.2, §8.1 step 5: a message's manual commits in replay order, as [(record pointer, manual commit)]: those of
    scope `message` in the order made, then the active swipe's (scope `swipe`, or none) in the order made.

    A message's own commits of scope `message` are in `m["manual"]` (record pointers in `m["mptrs"]`, else under
    `m["mwhere"]`). A message without swipes keeps all its manual commits on its one version, as MORS Chat and FORMAT
    write it, and keeps them there when it gets its first alternative, so a commit of scope `message` can also be in
    a swipe's list; wherever it is, it holds for every swipe."""
    own, rest = [], []
    ptrs = m.get("mptrs") or []
    for j, mc in enumerate(m.get("manual") or []):
        own.append((ptrs[j] if j < len(ptrs) else "%s/%d" % (m.get("mwhere", "/step/manual"), j), mc))
    act = m.get("active", 0) if swipe is None else swipe
    for si, sw in enumerate(m.get("swipes") or []):
        for j, mc in enumerate(sw.get("manual") or []):
            p = "%s/manual/%d" % (sw.get("where", "/step"), j)
            if is_message_scope(mc):
                own.append((p, mc))
            elif si == act:
                rest.append((p, mc))
    return own + rest


def lock_host_fns(decl_path, locks):
    """§3.7 `state_locked(path, key…)` and `state_unlocked_keys(path, key…)`, as MORS Logic host functions.

    `decl_path(path)` gives (declaration, type, has segments) or None (the load check already refused a bad path);
    `locks` is the set of lock paths of the state the expression reads, or a callable returning it. Keys are
    normalised as §5.2 step 1 normalises them (names are not resolved: that is for the story's writers' writes).
    Each call is recorded as a read of the variable at `path`."""

    def lockset():
        return (locks() if callable(locks) else locks) or set()

    def walk(ev, a, pos, fname):
        path = a[0]
        r = decl_path(path)
        if r is None:
            return None
        ns, name, _, _ = parse_path(path)
        roots = ev.roots or {}
        if ns == "chat":
            value = (roots.get("chat") or {}).get(name)
        else:
            value = ((roots.get("state") or {}).get(ns) or {}).get(name)
        ev.add_read(path, value, pos)
        T = r[0]
        keys = []
        for k in a[1:]:
            if not isinstance(k, str):
                ev.type_warn(pos, "%s: a key is not a string" % fname)
                return None
            if type_of(T) not in ("map", "any"):
                ev.type_warn(pos, "%s: a key path through a type that is not map or any" % fname)
                return None
            k = norm_key(T, k)
            keys.append(k)
            T = sub_type(T, k)
        return ns, name, keys, T, value

    def locked(ev, a, pos, node):
        w = walk(ev, a, pos, "state_locked")
        if w is None:
            return None
        ns, name, keys, _, _ = w
        return is_locked_at(lockset(), ns, name, keys)

    def unlocked_keys(ev, a, pos, node):
        w = walk(ev, a, pos, "state_unlocked_keys")
        if w is None:
            return None
        ns, name, keys, T, value = w
        ls = lockset()
        if is_locked_at(ls, ns, name, keys):
            return []
        present, M = _lookup(value, keys)
        if not present or M is None:
            return []
        if not isinstance(M, dict):
            ev.type_warn(pos, "state_unlocked_keys: the value there is not a map")
            return None
        entry_locks = {lk for _, lk in locks_of(ls, ns, name)}
        return [k for k in sorted(M, key=u16_key) if tuple(keys) + (k,) not in entry_locks]

    return {"state_locked": locked, "state_unlocked_keys": unlocked_keys}


def _get_in(v, keys):
    for k in keys:
        if v is None:
            return None
        if not isinstance(v, dict):
            raise OpError("path", "a value in the way is not a map")
        v = v.get(k)
    return v


def _set_in(root, keys, value):
    """`root` with `value` at `keys`; a null or absent value in the way becomes {} (§5.2 step 1)."""
    if not keys:
        return value
    if root is None:
        root = {}
    elif not isinstance(root, dict):
        raise OpError("path", "a value in the way is not a map")
    out = dict(root)
    out[keys[0]] = _set_in(out.get(keys[0]), keys[1:], value)
    return out


def _effect(kind, cur, op, T):
    """§5.2 step 3: the new value at the path."""
    v = deep_copy(op.get("value"))
    tt = type_of(T) if T is not None else None
    if kind == "set":
        return v
    if kind == "unset":
        return None
    if kind == "add":
        if T is not None and tt == "text" and T.get("ordered") is True and T.get("enum"):
            if not is_num(v) or not float(v).is_integer():
                raise OpError("not_numeric")
            enum = T["enum"]
            if cur is None:
                d = T.get("default")
                pos = enum_index(T, d) if isinstance(d, str) else None
                pos = 0 if pos is None else pos
            else:
                pos = enum_index(T, cur)
                if pos is None:
                    raise OpError("not_in_enum")
            return enum[max(0, min(len(enum) - 1, pos + int(v)))]
        if not is_num(v):
            raise OpError("not_numeric")
        c = 0 if cur is None else cur
        if not is_num(c):
            raise OpError("not_numeric")
        r = float(c) + float(v)
        if math.isinf(r) or math.isnan(r):
            raise OpError("not_numeric")
        return norm_num(r)
    if kind == "append":
        c = "" if cur is None else cur
        if not isinstance(c, str) or not isinstance(v, str):
            raise OpError("not_text")
        return c + v
    if kind in LIST_OPS:
        c = [] if cur is None else cur
        if not isinstance(c, list):
            raise OpError("not_a_list")
        if kind == "push":
            return list(c) + [v]
        if kind == "remove":
            return [x for x in c if not values_equal(x, v)]
        if kind == "pop":
            return list(c[:-1])
        if kind == "shift":
            return list(c[1:])
        w = op.get("with")
        return [deep_copy(w) if values_equal(x, v) else x for x in c]
    if kind == "upsert":
        k = T.get("key") if (T is not None and tt == "list") else None
        if k is None or not isinstance(v, dict) or v.get(k) is None:
            raise OpError("not_keyed")
        c = [] if cur is None else cur
        if not isinstance(c, list):
            raise OpError("not_a_list")
        out = list(c)
        for i, item in enumerate(out):
            if isinstance(item, dict) and values_equal(item.get(k), v[k]):
                new = dict(item)
                new.update(v)
                out[i] = new
                break
        else:
            out.append(v)
        return out
    if kind == "delete":
        if cur is None:
            return None
        if isinstance(cur, dict) and (T is None or tt in ("map", "any")):
            key = norm_key(T, v) if T is not None else v
            out = dict(cur)
            out.pop(key, None)
            return out
        k = T.get("key") if (T is not None and tt == "list") else None
        if isinstance(cur, list) and k is not None:
            return [x for x in cur if not (isinstance(x, dict) and values_equal(x.get(k), v))]
        raise OpError("not_keyed")
    if kind == "merge":
        c = {} if cur is None else cur
        if v is None:
            v = {}
        if not isinstance(c, dict) or not isinstance(v, dict):
            raise OpError("not_a_map")
        return deep_merge(c, v, op.get("key"))
    if kind == "patch":
        return json_patch(cur, v)
    raise OpError("path", "unknown operation %s" % kind)


def type_at(decl, keys):
    T = decl
    for k in keys:
        T = sub_type(T, k)
    return T


# ---------------------------------------------------------------- the chat


class Chat:
    """One chat: its start (`base`, `seeds`, `manual`), its path of messages, the documents it binds, the
    engine's level and the `state_version` each owner was last derived under (§11.4)."""

    def __init__(self, binding, engine, start=None, messages=None, card=None, cards=None, recorded=None):
        self.b = binding
        self.engine = engine
        start = start or {}
        self.start = {"base": deep_copy(start.get("base")), "seeds": deep_copy(start.get("seeds") or []),
                      "manual": deep_copy(start.get("manual") or [])}
        self.msgs = messages or []
        self.card = card
        self.cards = cards
        self.recorded = dict(recorded) if recorded is not None else \
            {o.key: o.state_version for o in binding.owners}
        self.diags = []  # what the current step reports

    # ---- level

    @property
    def level(self):
        return self.engine.get("level", "S2")

    @property
    def s0(self):
        return self.level == "S0"

    # ---- messages

    def index(self, mid):
        for i, m in enumerate(self.msgs):
            if m["id"] == mid:
                return i
        raise KeyError("no message %r on the path" % mid)

    @staticmethod
    def active(m):
        return m["swipes"][m.get("active", 0)]

    def source_of(self, m):
        if m["role"] == "user":
            return "user"
        if m["role"] == "assistant":
            return "greeting" if m.get("greeting") else "reply"
        return None

    def opening(self, msgs):
        k = 0
        while k < len(msgs) and msgs[k].get("greeting"):
            k += 1
        return k

    # ---- applying operations (§5.2)

    def migrate(self, op, owner, ctx):
        """§11.2: the operation through its owner's migrations, in list order; None when one drops it."""
        ns, name, _, end = parse_path(op["var"])
        suffix = op["var"][end:]
        for mi, m in enumerate(owner.migrations):
            if m["var"] != name:
                continue
            kind = m["op"]
            key = (owner.key, mi)
            if kind == "rename":
                self._mig(ctx, key, owner, {"namespace": owner.key, "kind": "rename", "var": var_text(ns, name),
                                            "to": var_text(ns, m["to"])})
                name = m["to"]
                op = dict(op, var=var_text(ns, name) + suffix)
            elif kind == "drop":
                self._mig(ctx, key, owner, {"namespace": owner.key, "kind": "drop", "var": var_text(ns, name)})
                return None
            elif kind == "map" and op["op"] in ("set", "push", "remove", "replace"):
                changed = False
                new = dict(op)
                for member in ("value", "with"):
                    if member not in op:
                        continue
                    x = op[member]
                    if isinstance(x, str) and x in m["values"]:
                        new[member] = deep_copy(m["values"][x])
                        changed = True
                    elif isinstance(x, list):
                        nl = [deep_copy(m["values"][y]) if isinstance(y, str) and y in m["values"] else y for y in x]
                        if any(isinstance(y, str) and y in m["values"] for y in x):
                            new[member] = nl
                            changed = True
                if changed:
                    self._mig(ctx, key, owner, {"namespace": owner.key, "kind": "map", "var": var_text(ns, name)})
                    op = new
        return op

    def _mig(self, ctx, key, owner, data):
        if key in ctx.mig_seen:
            return
        ctx.mig_seen.add(key)
        ctx.diags.append(diag("state.migrate", "info", id=owner.key, data=data))

    def apply_op(self, st, op, writer, wdoc, base, ctx, item_id=None):
        """§5.2: apply one resolved operation to `st` (changed in place). Returns 'applied', 'skipped' (a lock) or
        'none' (no bound owner holds the namespace); raises OpError(reason) and leaves `st` unchanged."""
        ns, name, segs, _ = parse_path(op.get("var"))
        owner = self.b.by_key.get(ns)
        if owner is None:
            return "none"
        op = self.migrate(op, owner, ctx)
        if op is None:
            return "none"
        ns, name, segs, _ = parse_path(op["var"])
        decl = owner.vars.get(name)
        if decl is None:
            raise OpError("undeclared")
        if not self.b.may_write(wdoc, writer, ns, name):
            raise OpError("denied")
        kind = op.get("op")
        if kind in ("lock", "unlock"):
            # §10.4: a lock path is a variable or a key path into maps under it, each key normalised; each path is
            # switched on its own
            if writer != "user":
                raise OpError("denied")
            T = decl
            keys = []
            for _, k in segs:
                if type_of(T) not in ("map", "any"):
                    raise OpError("path")
                k = norm_key(T, k)
                keys.append(k)
                T = sub_type(T, k)
            lp = bracketed(ns, name, keys)
            if kind == "lock":
                st.locked.add(lp)
            else:
                st.locked.discard(lp)
            return "applied"
        story = writer not in NON_STORY
        root = st.ns[ns].get(name)
        T = decl
        keys = []
        at = root  # the value at the place, for name resolution (§5.5)
        for _, k in segs:
            k = norm_key(T, k)
            if story and T is not None and type_of(T) == "map" and T.get("names") is not None:
                k, by, found = resolve_name(T, at if isinstance(at, dict) else {}, k)
                if by is not None and ctx.making:
                    data = {"var": bracketed(ns, name, keys), "key": norm_key(T, segs[len(keys)][1]), "by": by}
                    data["candidates" if by == "ambiguous" else "to"] = found
                    ctx.diags.append(diag("state.name", "info", id=item_id, data=data))
            keys.append(k)
            T = sub_type(T, k)
            at = at.get(k) if isinstance(at, dict) else None
        cur = _get_in(root, keys)  # step 1: a value in the way that is not a map fails
        if kind == "delete" and story and T is not None and type_of(T) == "map" and T.get("names") is not None \
                and isinstance(op.get("value"), str):
            # §5.2 `delete` removes the key `value`, "normalised as in step 1", so it resolves as a name (§5.5 step 4:
            # a new key deletes nothing)
            k0 = norm_key(T, op["value"])
            k, by, found = resolve_name(T, cur if isinstance(cur, dict) else {}, k0)
            if by is not None and ctx.making:
                data = {"var": bracketed(ns, name, keys), "key": k0, "by": by}
                data["candidates" if by == "ambiguous" else "to"] = found
                ctx.diags.append(diag("state.name", "info", id=item_id, data=data))
            op = dict(op, value=k)
        mine = locks_of(st.locked, ns, name) if story else []
        kt = tuple(keys)
        if any(lk == kt[:len(lk)] for _, lk in mine):  # step 2
            if ctx.making:
                ctx.diags.append(diag("state.locked", "info", id=item_id,
                                      data={"var": bracketed(ns, name, keys), "writer": writer}))
            return "skipped"
        new_root = _set_in(root, keys, _effect(kind, cur, op, T))  # step 3
        b = NOBASE if base is None else base.ns.get(ns, {}).get(name)
        new_root = conform(new_root, decl, b)  # step 4
        for lp, lk in mine:  # step 5: a lock below that the operation would change
            if len(lk) > len(kt) and lk[:len(kt)] == kt:
                p0, v0 = _lookup(root, lk)
                p1, v1 = _lookup(new_root, lk)
                if p0 != p1 or (p0 and not json_eq(v0, v1)):
                    if ctx.making:
                        ctx.diags.append(diag("state.locked", "info", id=item_id, data={
                            "var": bracketed(ns, name, keys), "writer": writer, "lock": lp}))
                    return "skipped"
        st.ns[ns][name] = new_root
        return "applied"

    def apply_whole(self, st, ops, writer, wdoc, base, ctx, item_id=None):
        """All or nothing: (index, reason) of the first failing operation, or None (`st` then holds the result)."""
        trial = st.copy()
        sub = Ctx(ctx.making, [], ctx.mig_seen)
        for j, op in enumerate(ops):
            try:
                self.apply_op(trial, op, writer, wdoc, base, sub, item_id)
            except OpError as e:
                return j, e.reason, [d for d in sub.diags if d["code"] == "state.migrate"]
        st.ns, st.picks, st.locked = trial.ns, trial.picks, trial.locked
        ctx.diags.extend(sub.diags)
        return None

    def _replay_fail(self, ctx, msg_id, path, reason):
        ctx.diags.append(diag("state.replay", "warning", id=msg_id, path=path, data={"reason": reason}))

    def replay_one_by_one(self, st, ops, writer, wdoc, base, ctx, where, msg_id, item_id=None):
        for j, op in enumerate(ops or []):
            try:
                self.apply_op(st, op, writer, wdoc, base, ctx, item_id)
            except OpError as e:
                self._replay_fail(ctx, msg_id, "%s/%d" % (where, j), e.reason)

    def replay_whole(self, st, ops, writer, wdoc, base, ctx, where, msg_id, item_id=None):
        r = self.apply_whole(st, ops or [], writer, wdoc, base, ctx, item_id)
        if r is not None:
            ctx.diags.extend(r[2])
            self._replay_fail(ctx, msg_id, "%s/%d" % (where, r[0]), r[1])

    def book_writer(self, binding):
        doc = self.b.book_by_binding.get(binding)
        return (doc.writer, doc) if doc is not None else ("lore", None)

    def apply_commit(self, st, commit, where, msg_id, base, ctx):
        """A message's commit, in the part order of §7.1."""
        if not commit:
            return
        self.replay_one_by_one(st, commit.get("seeds"), "card", None, None, ctx, where + "/seeds", msg_id)
        for i, item in enumerate(commit.get("lore") or []):
            ref = item.get("ref") or {}
            w, doc = self.book_writer(ref.get("binding"))
            self.replay_whole(st, item.get("ops"), w, doc, base, ctx, "%s/lore/%d/ops" % (where, i), msg_id)
        self.replay_one_by_one(st, commit.get("template"), "preset", self.b.preset, base, ctx, where + "/template",
                               msg_id)
        for k, v in (commit.get("picks") or {}).items():
            st.picks[k] = deep_copy(v)
        for i, rec in enumerate(commit.get("captures") or []):
            if rec.get("binding") is not None:
                w, doc = self.book_writer(rec["binding"])
            else:
                w, doc = "preset", self.b.preset
            self.replay_whole(st, rec.get("ops"), w, doc, base, ctx, "%s/captures/%d/ops" % (where, i), msg_id)
        self.replay_one_by_one(st, commit.get("fallbacks"), "fallback", None, base, ctx, where + "/fallbacks", msg_id)
        for i, part in enumerate(commit.get("agents") or []):
            # §8.1: an agent part replays operation by operation; a `seed` part conforms with no base (§5.4)
            doc = self.b.agent_by_key.get(part.get("agent"))
            self.replay_one_by_one(st, part.get("ops"), "agent:%s" % part.get("agent"), doc,
                                   None if part.get("seed") is True else base, ctx, "%s/agents/%d/ops" % (where, i),
                                   msg_id)

    def apply_manuals(self, st, manuals, where, msg_id, ctx):
        for i, mc in enumerate(manuals or []):
            self.replay_whole(st, mc.get("ops"), "user", None, None, ctx, "%s/%d/ops" % (where, i), msg_id)
            for k, v in (mc.get("picks") or {}).items():
                st.picks[k] = deep_copy(v)

    def apply_message_manuals(self, st, m, ctx):
        """A message's manual commits in the order of §10.2 (scope `message`, then the active swipe's)."""
        for ptr, mc in manual_seq(m):
            self.replay_whole(st, mc.get("ops"), "user", None, None, ctx, ptr + "/ops", m["id"])
            for k, v in (mc.get("picks") or {}).items():
                st.picks[k] = deep_copy(v)

    # ---- the state for a history (§8.1)

    def initial(self, ctx):
        """§8.1 step 1: defaults, or the start's `base` normalised against the current declarations (§11.3)."""
        st = St()
        for o in self.b.owners:
            st.ns[o.key] = {n: initial_value(v) for n, v in o.vars.items()}
        base = self.start.get("base")
        if base is not None:
            st.picks = deep_copy(base.get("picks") or {})
            locks = list(base.get("locked") or [])
            for o in self.b.owners:
                src = base.get("chat") if o.key == "chat" else (base.get("namespaces") or {}).get(o.key)
                vals, lk = self.normalise(o, src or {}, locks, ctx)
                st.ns[o.key] = vals
                st.locked |= lk
        return st

    def normalise(self, owner, src, locks, ctx):
        """§11.3: one owner's values of a snapshot against the current declarations -> (values, locked paths)."""
        vals = deep_copy(src)
        # the owner's lock paths as (variable, keys): a lock on a key path follows its variable (§11.3 step 3)
        mine = set()
        for p in locks:
            r = lock_parts(p)
            if r is not None and r[0] == owner.key:
                mine.add((r[1], r[2]))
        ns = owner.key
        for m in owner.migrations:
            var = m["var"]
            if m["op"] == "rename":
                if var in vals and m["to"] not in vals:
                    vals[m["to"]] = vals.pop(var)
                    mine = {(m["to"], lk) if n == var else (n, lk) for n, lk in mine}
                    ctx.diags.append(diag("state.migrate", "info", id=ns, data={
                        "namespace": ns, "kind": "rename", "var": var_text(ns, var), "to": var_text(ns, m["to"])}))
            elif m["op"] == "drop":
                if var in vals:
                    del vals[var]
                    mine = {(n, lk) for n, lk in mine if n != var}
                    ctx.diags.append(diag("state.migrate", "info", id=ns,
                                          data={"namespace": ns, "kind": "drop", "var": var_text(ns, var)}))
            elif m["op"] == "map" and var in vals:
                x = vals[var]
                mv = m["values"]
                if isinstance(x, str) and x in mv:
                    vals[var] = deep_copy(mv[x])
                elif isinstance(x, list) and any(isinstance(y, str) and y in mv for y in x):
                    vals[var] = [deep_copy(mv[y]) if isinstance(y, str) and y in mv else y for y in x]
                else:
                    continue
                ctx.diags.append(diag("state.migrate", "info", id=ns,
                                      data={"namespace": ns, "kind": "map", "var": var_text(ns, var)}))
        out = {}
        for name, decl in owner.vars.items():
            if name in vals:
                try:
                    v = conform(deep_copy(vals[name]), decl)
                    if not json_eq(v, vals[name]):
                        ctx.diags.append(diag("state.migrate", "info", id=ns, data={
                            "namespace": ns, "kind": "normalise", "var": var_text(ns, name)}))
                except OpError:
                    v = initial_value(decl)
                    ctx.diags.append(diag("state.migrate", "info", id=ns, data={
                        "namespace": ns, "kind": "default", "var": var_text(ns, name)}))
                out[name] = v
            else:
                out[name] = initial_value(decl)
        return out, {bracketed(ns, n, lk) for n, lk in mine if n in owner.vars}

    def derive(self, upto=None, until_opening=False, ctx=None, msgs=None):
        """§8.1: the state for the history `msgs[:upto]` with the documents bound now. With `until_opening`, the
        state after step 3 (the opening greetings' commits), which the fold of deleted opening greetings uses
        (§10.3)."""
        ctx = ctx or Ctx()
        msgs = self.msgs if msgs is None else msgs
        if self.s0:
            st = St()
            for o in self.b.owners:
                st.ns[o.key] = {n: initial_value(v) for n, v in o.vars.items()}
            return st
        st = self.initial(ctx)
        self.replay_one_by_one(st, self.start.get("seeds"), "card", None, None, ctx, "/start/seeds", None)
        path = msgs[:upto] if upto is not None else msgs
        k = self.opening(path)
        for m in path[:k]:
            sw = self.active(m)
            self.apply_commit(st, sw.get("commit"), sw["where"] + "/commit", m["id"], None, ctx)
        if until_opening:
            return st
        self.apply_manuals(st, self.start.get("manual"), "/start/manual", None, ctx)
        for m in path[:k]:
            self.apply_message_manuals(st, m, ctx)
        for m in path[k:]:
            sw = self.active(m)
            if m["role"] in ("user", "assistant"):
                base = None if m.get("greeting") else st.copy()
                self.apply_commit(st, sw.get("commit"), sw["where"] + "/commit", m["id"], base, ctx)
            self.apply_message_manuals(st, m, ctx)
        return st

    def baseline(self, i, greeting=False):
        """The state a message's automatic parts start from: the state for the history before it (§2, §5.4). A
        greeting's is the same, like any message's (§6.4): the earlier greetings and the chat start's manual commits
        included, although its commit replays before those manual commits (§8.1 step 3)."""
        return self.derive(upto=i)

    # ---- captures (§6)

    def resolve(self, op, m, rx, doc):
        """§6.3: a capture operation of one applying match, resolved. Raises OpError(reason)."""
        kind = op["op"]
        ns, name, segs, _ = parse_path(op["var"], templates=True)
        named = bool(rx.groupindex)
        groups = rx.groups

        def expand(t):
            return transforms.expand_dollars(t, m, groups, named, m.group(0), True)

        var = var_text(ns, name)
        keys = []
        for sk, sv in segs:
            if sk == "t":
                key = js_trim(expand(sv))
                if not key or len(key) > 256:
                    raise OpError("path")
                keys.append(key)
                var += "[" + jcs(key) + "]"
            else:
                keys.append(sv)
                var += ("." + sv) if SEG_RE.match(sv) else "[" + jcs(sv) + "]"
        out = {"op": kind, "var": var}
        if kind in ("unset", "pop", "shift"):
            return out
        held = ns in self.b.by_key
        decl = self.b.var_decl(ns, name)
        T = None
        if held and decl is not None:
            T = decl
            for k in keys:
                T = sub_type(T, norm_key(T, k))
        place = T if kind in ("set", "merge") else item_type(T)

        def typed(x, P):
            if isinstance(x, str):
                t = expand(x)
                if not held or P is None:
                    return t
                pt = type_of(P)
                if pt == "number":
                    n = as_number(t)
                    if n is None:
                        raise OpError("not_numeric")
                    return n
                if pt == "bool":
                    return convert_as(t, "bool")
                return t
            if isinstance(x, list):
                return [typed(y, item_type(P)) for y in x]
            if isinstance(x, dict):
                r = {}
                for k0, y in x.items():
                    k = expand(k0) if isinstance(k0, str) else k0
                    if k in r:
                        raise OpError("key_collision")  # §6.3: two keys that expand to the same text
                    r[k] = typed(y, sub_type(P, norm_key(P, k)) if P is not None else None)
                return r
            return deep_copy(x)

        def value_of(x, P):
            if kind == "add":
                n = as_number(expand(x)) if isinstance(x, str) else (x if is_num(x) else None)
                if n is None:
                    raise OpError("not_numeric")
                return n
            if kind in ("append", "delete"):
                return expand(x) if isinstance(x, str) else x
            if kind in ("merge", "patch") and isinstance(x, str):
                try:
                    return json.loads(expand(x))
                except ValueError:
                    raise OpError("json")
            if "as" in op and isinstance(x, str) and kind in ("set",) + VALUE_ITEM_OPS:
                return convert_as(expand(x), op["as"])
            return typed(x, P)

        out["value"] = value_of(op.get("value"), place)
        if kind == "replace":
            out["with"] = value_of(op.get("with"), place)
        if kind == "merge" and "key" in op:
            out["key"] = op["key"]
        return out

    def run_captures(self, source, text, work, base, ctx, info=None, select=None):
        """§6.5 steps 1–4 over `text` for the captures of `source` (§6.6 capture order). `work` is the state the
        `when`s read and the captures apply to (changed in place). Returns (records, errors, stripped text).

        `info` (MORS Preset host, its trace): `opt` (the options a `when` reads), `ev` (an Evaluator that evaluates
        the `when`s and records their reads), and on return `trace` (one record per capture of every capture
        document, in capture order: id, binding, ran, no_match, matches, ranges in UTF-16 code units, ops) and
        `stripped` (the merged stripped ranges, UTF-16)."""
        entries = []
        roots = work.roots()
        trace = [] if info is not None else None
        tr_by = {}
        for doc in self.b.capture_docs():
            for cd in doc.captures:
                if trace is not None:
                    rec = {"id": cd.id}
                    if doc.kind == "lore":
                        rec["binding"] = doc.binding
                    rec.update({"ran": False, "no_match": True, "matches": [], "ranges": [], "ops": []})
                    trace.append(rec)
                    tr_by[(id(doc), cd.idx)] = rec
                if cd.source != source or not cd.valid or (id(doc), cd.idx) in self.b.disabled_captures:
                    continue
                if select is not None and not select(cd):
                    continue
                if cd.when is not None:
                    if info is not None and info.get("ev") is not None:
                        ev = info["ev"]
                        ev.roots = dict(roots, opt=info.get("opt") or {}, **{"global": info.get("global") or {}})
                        src = getattr(cd, "when_src", "") or ""
                    else:
                        ev = Evaluator(dict(roots, opt={}, **{"global": {}}), record_reads=False)
                        src = ""
                    ev.unit = Unit("capture", cd.id, "when", src, "%s/captures/%d/when" % (doc.prefix, cd.idx))
                    try:
                        ok = truthy(ev.eval(cd.when))
                    except Limit:
                        ok = False
                    if not ok:
                        continue
                if trace is not None:
                    tr_by[(id(doc), cd.idx)]["ran"] = True
                try:
                    rx = jsregex.compile_js(cd.pattern, cd.flags)
                    ms = list(rx.finditer(text, timeout=transforms.TIME_BUDGET_S))
                    entries.append((doc, cd, rx, ms, None))
                    if trace is not None:
                        tr = tr_by[(id(doc), cd.idx)]
                        tr["matches"] = [m.group(0) for m in ms]
                        tr["ranges"] = [[jsregex.utf16_index(text, m.start()), jsregex.utf16_index(text, m.end())]
                                        for m in ms]
                        tr["no_match"] = not ms
                except TimeoutError:
                    entries.append((doc, cd, None, [], "timeout"))
                except Exception:
                    entries.append((doc, cd, None, [], "regex_error"))
        records, errors, failed = [], [], set()
        for doc, cd, rx, ms, merr in entries:
            book = doc.kind == "lore"
            cid = cd.doc.binding if book else cd.id
            if merr is not None:
                err = {"capture": cd.id, "reason": merr}
                if book:
                    err["binding"] = doc.binding
                errors.append(err)
                ctx.diags.append(diag("capture.error", "error", id=cid, path="%s/captures/%d/pattern" % (
                    doc.prefix, cd.idx), data=dict(err)))
                failed.add((id(doc), cd.idx))
                continue
            if not ms:
                continue
            idxs = list(range(len(ms)))
            if cd.matches == "first":
                idxs = idxs[:1]
            elif cd.matches == "last":
                idxs = idxs[-1:]
            if self.s0:
                if idxs and cd.ops:
                    ctx.diags.append(diag("state.unsupported", "warning", id=cid))
                continue
            trial = work.copy()
            sub = Ctx(True, [], ctx.mig_seen)
            rops, ferr = [], None
            for mi in idxs:
                for oi, op in enumerate(cd.ops):
                    try:
                        rop = self.resolve(op, ms[mi], rx, doc)
                        self.apply_op(trial, rop, doc.writer, doc, base, sub, cid)
                    except OpError as e:
                        ferr = {"capture": cd.id, "match": mi, "op": oi, "reason": e.reason}
                        break
                    rops.append(rop)
                if ferr:
                    break
            if ferr:
                if book:
                    ferr["binding"] = doc.binding
                errors.append(ferr)
                data = {k: ferr[k] for k in ("capture", "match", "op", "reason", "binding") if k in ferr}
                ctx.diags.append(diag("capture.error", "error", id=cid, path="%s/captures/%d/ops/%d" % (
                    doc.prefix, cd.idx, ferr["op"]), data=data))
                failed.add((id(doc), cd.idx))
                continue
            work.ns, work.picks, work.locked = trial.ns, trial.picks, trial.locked
            ctx.diags.extend(sub.diags)
            if trace is not None:
                tr_by[(id(doc), cd.idx)]["ops"] = deep_copy(rops)
            if rops:
                rec = {"capture": cd.id}
                if book:
                    rec["binding"] = doc.binding
                rec["ops"] = rops
                records.append(rec)
        # step 4: strip the matches of the captures that applied, except ranges overlapping a failed capture's match
        failed_ranges = [(m.start(), m.end()) for doc, cd, rx, ms, merr in entries if (id(doc), cd.idx) in failed
                         for m in ms]
        ranges = []
        for doc, cd, rx, ms, merr in entries:
            if (id(doc), cd.idx) in failed or not cd.strip:
                continue
            for m in ms:
                a, b = m.start(), m.end()
                if any(a < fb and fa < b for fa, fb in failed_ranges):
                    continue
                ranges.append((a, b))
        if info is not None:
            merged = []
            for a, b in sorted(ranges):
                if a == b:
                    continue
                if merged and a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            info["trace"] = trace
            info["stripped"] = [[jsregex.utf16_index(text, a), jsregex.utf16_index(text, b)] for a, b in merged]
        return records, errors, strip_and_tidy(text, ranges)

    # ---- making the parts of a commit

    def make_lore(self, refs, work, base, ctx):
        """§15.2 item 2: the effects of the admitted entries, staged in binding order, then by entry id."""
        items = []
        found = []
        for ref in refs or []:
            binding, _, entry = ref.partition("/")
            doc = self.b.book_by_binding.get(binding)
            if doc is None:
                raise KeyError("no bound book %r" % binding)
            idx = next((i for i, e in enumerate(doc.entries) if e.get("id") == entry), None)
            if idx is None:
                raise KeyError("no entry %r" % ref)
            found.append((doc.rank, doc.binding, entry, doc, idx))
        found.sort(key=lambda x: (x[0], x[1], x[2]))
        for _, binding, entry, doc, idx in found:
            effects = doc.entries[idx].get("effects") or []
            ref = "%s/%s" % (binding, entry)
            if not effects or self.b.is_refused(doc) or not doc.effects_ok.get(entry, True) or \
                    (id(doc), entry) in self.b.disabled_entries:
                continue
            if self.s0:
                ctx.diags.append(diag("state.unsupported", "warning", id=ref))
                continue
            sub = Ctx(True, [], ctx.mig_seen)
            r = self.apply_whole(work, effects, doc.writer, doc, base, sub, ref)
            if r is not None:
                ctx.diags.append(diag("state.effect_error", "warning", id=ref,
                                      path="/entries/%d/effects/%d" % (idx, r[0]),
                                      data={"op": r[0], "reason": r[1]}))
                continue
            ctx.diags.extend(sub.diags)
            items.append({"ref": {"binding": binding, "entry": entry}, "ops": deep_copy(effects)})
        return items

    def make_template(self, writes, work, base, ctx):
        """MORS Preset §9.3 with State §5.3: each write staged as one `set` of the computed value; one that fails is
        skipped and not recorded."""
        ops = []
        if self.s0:
            for blk in dict.fromkeys(w.get("block") for w in writes or []):
                ctx.diags.append(diag("state.unsupported", "warning", id=blk))
            return ops
        for w in writes or []:
            op = {"op": "set", "var": w["target"], "value": deep_copy(w.get("value"))}
            try:
                self.apply_op(work, op, "preset", self.b.preset, base, ctx, w.get("block"))
            except OpError as e:
                if e.reason == "denied":
                    ns = parse_path(w["target"])[0]
                    ctx.diags.append(diag("state.denied", "warning", id=ns,
                                          data={"var": w["target"], "writer": "preset"}))
                elif e.reason == "size":
                    ctx.diags.append(diag("logic.limit", "error", id=w.get("block"), data={"limit": "size"}))
                else:
                    ctx.diags.append(diag("logic.type", "warning", id=w.get("block"), data={"reason": e.reason}))
                continue
            ops.append(op)
        return ops

    def make_fallbacks(self, work, base, ctx):
        """§3.6: one `set` per verdict that no enabled agent may write, owner order then declaration order."""
        ops = [{"op": "set", "var": var_text(o.key, n), "value": deep_copy(v["fallback"])}
               for o, n, v in self.b.verdicts() if not self.b.agent_may_write(o.key, n)]
        if self.s0:
            if ops:
                ctx.diags.append(diag("state.unsupported", "warning"))
            return []
        for op in ops:
            try:
                self.apply_op(work, op, "fallback", None, base, ctx)
            except OpError:
                pass  # §5.3: skipped with state.replay, which deriving the head reports at the recorded op
        return ops

    def apply_agent_part(self, work, p, doc, base, ctx):
        """§5.3: an agent part applies operation by operation; an operation that fails is skipped alone and is not
        recorded (its diagnostic is MORS Agents', State reports nothing of its own); one that a lock stops is
        recorded. A part marked `seed` conforms with no base (§5.4). Returns the part as recorded."""
        b = None if p.get("seed") is True else base
        kept = []
        for op in p.get("ops") or []:
            try:
                self.apply_op(work, op, doc.writer, doc, b, ctx, doc.key)
            except OpError:
                continue
            kept.append(deep_copy(op))
        rec = deep_copy(p)
        rec["ops"] = kept
        return rec

    def make_agents(self, parts, work, base, ctx):
        """§5.3, §7.1: the agent parts in the order they were made. A part none of whose operations applied or
        was stopped by a lock records nothing and is left out (an engine choice: NOTES.md)."""
        out = []
        for p in parts or []:
            key = p.get("agent")
            doc = self.b.agent_by_key.get(key)
            if doc is None:
                raise KeyError("agent %r is not enabled" % key)
            if self.s0:
                continue
            rec = self.apply_agent_part(work, p, doc, base, ctx)
            if rec["ops"] or not p.get("ops"):
                out.append(rec)
        return out

    @staticmethod
    def compact(commit):
        """A commit without empty parts (State §7.1: an absent part is an empty one)."""
        return {k: v for k, v in commit.items() if v not in ([], {}, None)}

    S0_COMMIT = {"template": [], "picks": {}, "captures": []}

    # ---- steps

    def step_send(self, step):
        """A user message accepted (§6.4 source `user`)."""
        text = step["text"]
        base = self.derive()
        work = base.copy()
        records, errors, stored = self.run_captures("user", text, work, base, Ctx(True, self.diags))
        commit = dict(self.S0_COMMIT) if self.s0 else self.compact({"captures": records})
        if errors:
            commit["capture_errors"] = errors
        self.msgs.append({"id": step["id"], "role": "user", "greeting": False, "active": 0, "has_swipes": False,
                          "swipes": [{"content": stored, "raw": text, "commit": commit, "manual": [],
                                      "where": "/step"}]})
        return len(self.msgs) - 1

    def step_greeting(self, step):
        """A greeting swipe created (§9.3): its seed part, its capture part (source `greeting`), its fallbacks."""
        text = step["text"]
        gi = step.get("card_greeting", 0)
        seeds = ((self.card or {}).get("mors_state") or {}).get("greetings", {}).get(str(gi), [])
        seed_ops = [{"op": "set", "var": s["var"], "value": deep_copy(s.get("value"))} for s in seeds]
        if step.get("target"):
            i = self.index(step["target"])
        else:
            i = len(self.msgs)
        st = self.baseline(i, greeting=True)
        ctx = Ctx(True, self.diags)
        if self.s0:
            if seed_ops:
                self.diags.append(diag("state.unsupported", "warning"))
            seed_ops = []
        for op in seed_ops:
            try:
                self.apply_op(st, op, "card", None, None, ctx)
            except OpError:
                pass  # §9.2: skipped with state.replay, which deriving the head reports at the recorded op
        records, errors, stored = self.run_captures("greeting", text, st, None, ctx)
        fallbacks = self.make_fallbacks(st, None, ctx)
        if self.s0:
            commit = dict(self.S0_COMMIT)
        else:
            commit = self.compact({"seeds": seed_ops, "captures": records, "fallbacks": fallbacks})
        if errors:
            commit["capture_errors"] = errors
        sw = {"content": stored, "raw": text, "commit": commit, "manual": [], "card_greeting": gi, "where": "/step"}
        if step.get("target"):
            m = self.msgs[i]
            m["swipes"].append(sw)
            m["active"] = len(m["swipes"]) - 1
            m["has_swipes"] = True
        else:
            self.msgs.append({"id": step["id"], "role": "assistant", "greeting": True, "active": 0,
                              "has_swipes": False, "swipes": [sw]})
        return i

    def step_reply(self, step):
        """A generation ends (MORS Preset §9.3, State §7.2, §7.3)."""
        typ = step.get("type", "normal")
        status = step.get("status", "completed")
        text = step.get("text") or ""
        if typ == "normal":
            i = len(self.msgs)
        else:
            i = self.index(step["target"]) if step.get("target") else len(self.msgs) - 1
        if status == "failed":
            return i, None, None  # §7.2: a failed generation leaves the chat as it was
        if typ == "continue":
            return self._continue(i, step, status)
        if status == "stopped":
            sw = {"content": text, "raw": text, "commit": None, "manual": [], "where": "/step"}
            self._place_reply(i, typ, step, sw)
            return i, None, text
        base = self.derive(upto=i)
        work = base.copy()
        ctx = Ctx(True, self.diags)
        lore = self.make_lore(step.get("lore"), work, base, ctx)
        template = self.make_template(step.get("writes"), work, base, ctx)
        picks = {} if self.s0 else deep_copy(step.get("picks") or {})
        work.picks.update(picks)
        records, errors, stored = self.run_captures("reply", text, work, base, ctx)
        fallbacks = self.make_fallbacks(work, base, ctx)
        agents = self.make_agents(step.get("agents"), work, base, ctx)
        if self.s0:
            commit = dict(self.S0_COMMIT)
        else:
            commit = self.compact({"lore": lore, "template": template, "picks": picks, "captures": records,
                                   "fallbacks": fallbacks, "agents": agents})
        if errors:
            commit["capture_errors"] = errors
        sw = {"content": stored, "raw": text, "commit": commit, "manual": [], "where": "/step"}
        self._place_reply(i, typ, step, sw)
        return i, commit, stored

    def _place_reply(self, i, typ, step, sw):
        if typ == "normal":
            self.msgs.append({"id": step["id"], "role": "assistant", "greeting": False, "active": 0,
                              "has_swipes": False, "swipes": [sw]})
        else:
            m = self.msgs[i]
            if m["role"] != "assistant":
                raise ValueError("a %s of a %s message" % (typ, m["role"]))
            m["swipes"].append(sw)
            m["active"] = len(m["swipes"]) - 1
            m["has_swipes"] = True

    def _continue(self, i, step, status):
        """§7.3, §15.1 item 5: a continue replaces the lore part and the capture part, and the agent parts of the
        agents that run again; it keeps the template part and picks (appending its own), the fallbacks and the
        manual commits."""
        m = self.msgs[i]
        sw = self.active(m)
        R = step.get("text") or ""
        if status == "stopped":
            sw["content"] = (sw.get("content") or "") + R
            return i, sw.get("commit"), sw["content"]
        tc = sw.get("commit") or {}
        base = self.derive(upto=i)
        work = base.copy()
        ctx = Ctx(True, self.diags)
        lore = self.make_lore(step.get("lore"), work, base, ctx)
        scratch = Ctx()
        self.replay_one_by_one(work, tc.get("template"), "preset", self.b.preset, base, scratch, "", m["id"])
        for k, v in (tc.get("picks") or {}).items():
            work.picks[k] = deep_copy(v)
        new_template = self.make_template(step.get("writes"), work, base, ctx)
        picks = deep_copy(tc.get("picks") or {})
        if not self.s0:
            picks.update(deep_copy(step.get("picks") or {}))
            work.picks.update(step.get("picks") or {})
        raw = sw.get("raw") if sw.get("raw") is not None else (sw.get("content") or "")
        text = raw + R
        records, errors, stored = self.run_captures("reply", text, work, base, ctx)
        self.replay_one_by_one(work, tc.get("fallbacks"), "fallback", None, base, scratch, "", m["id"])
        agents = deep_copy(tc.get("agents") or [])
        for p in step.get("agents") or []:
            doc = self.b.agent_by_key.get(p.get("agent"))
            if doc is None:
                raise KeyError("agent %r is not enabled" % p.get("agent"))
            pos = next((j for j, a in enumerate(agents) if a.get("agent") == p.get("agent")
                        and a.get("phase") == p.get("phase")), None)
            trial = work.copy()
            for a in agents[:pos] if pos is not None else agents:
                d = self.b.agent_by_key.get(a.get("agent"))
                self.replay_one_by_one(trial, a.get("ops") or [], "agent:%s" % a.get("agent"), d,
                                       None if a.get("seed") is True else base, Ctx(), "", m["id"])
            rec = self.apply_agent_part(trial, p, doc, base, ctx)
            if not rec["ops"] and p.get("ops"):
                continue
            if pos is None:
                agents.append(rec)
            else:
                agents[pos] = rec
        if self.s0:
            commit = dict(self.S0_COMMIT)
        else:
            commit = self.compact({"lore": lore, "template": deep_copy(tc.get("template") or []) + new_template,
                                   "picks": picks, "captures": records, "fallbacks": deep_copy(tc.get("fallbacks")),
                                   "agents": agents})
        if errors:
            commit["capture_errors"] = errors
        sw["raw"] = text
        sw["content"] = stored
        sw["commit"] = commit
        return i, commit, stored

    def step_select_swipe(self, step):
        i = self.index(step["target"])
        m = self.msgs[i]
        if not 0 <= step["swipe"] < len(m["swipes"]):
            raise ValueError("no swipe %r" % step["swipe"])
        m["active"] = step["swipe"]
        return i

    def step_edit(self, step):
        """§10.1: editing a message's text does not change its commit, except through its re-read captures: at S2,
        the captures of the message's source with `strip: false` (and `on_edit` not false) run again over the edited
        text, as reprocess runs them, and replace only their own entries in the capture part. Nothing is stripped."""
        i = self.index(step["target"])
        m = self.msgs[i]
        sw = self.active(m)
        sw["content"] = step["text"]
        if self.level != "S2" or sw.get("commit") is None or self.source_of(m) is None:
            return i
        source = self.source_of(m)
        rereads = [(doc, cd) for doc in self.b.capture_docs() for cd in doc.captures
                   if cd.reread and cd.source == source]
        if not rereads:
            return i
        records, errors, _ = self._captures_again(i, step["text"], Ctx(True, self.diags),
                                                  select=lambda cd: cd.reread)
        self.reread_merge(sw, records, errors, rereads)
        return i

    def reread_merge(self, sw, records, errors, rereads):
        """§10.1: each re-read capture's record and its item of `capture_errors` are removed, and its new record or
        item takes its place in capture order; every other record and part is kept."""
        order = {}
        for doc in self.b.capture_docs():
            for cd in doc.captures:
                order.setdefault((doc.binding if doc.kind == "lore" else None, cd.id), len(order))
        again = {(doc.binding if doc.kind == "lore" else None, cd.id) for doc, cd in rereads}

        def key(x):
            return x.get("binding"), x.get("capture")

        def merged(old, new):
            kept = [x for x in old or [] if key(x) not in again]
            return sorted(kept + list(new), key=lambda x: order.get(key(x), len(order)))

        c = sw.get("commit") or {}
        caps = merged(c.get("captures"), records)
        errs = merged(c.get("capture_errors"), errors)
        if json_eq(caps, c.get("captures") or []) and json_eq(errs, c.get("capture_errors") or []):
            return  # an edit that changes no re-read capture's result leaves the commit as it was
        c = dict(c)
        c.pop("captures", None)
        c.pop("capture_errors", None)
        if caps:
            c["captures"] = caps
        if errs:
            c["capture_errors"] = errs
        sw["commit"] = c

    def _captures_again(self, i, text, ctx, select=None):
        """Run the captures of message i's source over `text` against its baseline and its parts before the capture
        part (§10.1, §9.4 step 2). Returns (records, errors)."""
        m = self.msgs[i]
        source = self.source_of(m)
        sw = self.active(m)
        c = sw.get("commit") or {}
        greeting = source == "greeting"
        st = self.baseline(i, greeting=greeting)
        base = None if greeting else st.copy()
        scratch = Ctx()
        if greeting:
            self.replay_one_by_one(st, c.get("seeds"), "card", None, None, scratch, "", m["id"])
        elif source == "reply":
            for item in c.get("lore") or []:
                w, doc = self.book_writer((item.get("ref") or {}).get("binding"))
                self.apply_whole(st, item.get("ops") or [], w, doc, base, scratch)
            self.replay_one_by_one(st, c.get("template"), "preset", self.b.preset, base, scratch, "", m["id"])
            for k, v in (c.get("picks") or {}).items():
                st.picks[k] = deep_copy(v)
        if source is None:
            return [], [], text
        return self.run_captures(source, text, st, base, ctx, select=select)

    def _replace_captures(self, sw, records, errors):
        c = dict(sw.get("commit") or {})
        c.pop("captures", None)
        c.pop("capture_errors", None)
        if self.s0:
            c = dict(self.S0_COMMIT)
        elif records:
            c["captures"] = records
        if errors:
            c["capture_errors"] = errors
        sw["commit"] = c

    def step_reprocess(self, step):
        """§10.1: the captures of the message's source over its stored text replace the capture part whole; no text
        is stripped."""
        i = self.index(step["target"])
        sw = self.active(self.msgs[i])
        records, errors, _ = self._captures_again(i, sw.get("content") or "", Ctx(True, self.diags))
        self._replace_captures(sw, [] if self.s0 else records, errors)
        return i

    def step_manual(self, step):
        """§10.2: a manual commit, all or nothing, attached to the last message with its scope (`message`: the
        message itself; `swipe` or none: its active swipe), or, without a scope, to the chat's start."""
        ops = step.get("ops") or []
        scope = step.get("scope")
        if self.s0:
            self.diags.append(diag("state.unsupported", "warning"))
            return None
        head = self.derive()
        trial = head.copy()
        for j, op in enumerate(ops):
            try:
                self.apply_op(trial, op, "user", None, None, Ctx())
            except OpError as e:
                self.diags.append(diag("state.manual_refused", "warning", data={"op": j, "reason": e.reason}))
                return None
        mc = {"ops": deep_copy(ops)}
        if self.msgs:
            if scope in ("message", "swipe"):
                mc["scope"] = scope
            m = self.msgs[-1]
            if scope == "message":
                own = m.setdefault("manual", [])
                ptrs = m.setdefault("mptrs", ["%s/%d" % (m.get("mwhere", "/step/manual"), j)
                                              for j in range(len(own))])
                own.append(mc)
                ptrs.append("/step/manual")
            else:
                self.active(m).setdefault("manual", []).append(mc)
            return len(self.msgs) - 1
        self.start["manual"].append(mc)  # the chat's start takes no scope (§10.2)
        return None

    def _fold_ops(self, T, U, deleted_swipes):
        """§10.3 step 3: the ops and picks of a fold from T (before) and U (after)."""
        ops = []
        for o in self.b.owners:
            for n in o.vars:
                tv, uv = T.ns.get(o.key, {}).get(n), U.ns.get(o.key, {}).get(n)
                if not json_eq(tv, uv):
                    ops.append({"op": "unset", "var": var_text(o.key, n)} if tv is None else
                               {"op": "set", "var": var_text(o.key, n), "value": deep_copy(tv)})
        for p in sorted(T.locked ^ U.locked, key=u16_key):
            ops.append({"op": "lock" if p in T.locked else "unlock", "var": p})
        for sw in deleted_swipes:
            c = sw.get("commit") or {}
            seq = list(c.get("seeds") or [])
            for item in c.get("lore") or []:
                seq += item.get("ops") or []
            seq += c.get("template") or []
            for rec in c.get("captures") or []:
                seq += rec.get("ops") or []
            seq += c.get("fallbacks") or []
            for p in c.get("agents") or []:
                seq += p.get("ops") or []
            for mc in sw.get("manual") or []:
                seq += mc.get("ops") or []
            for op in seq:
                try:
                    ns = parse_path(op.get("var"))[0]
                except OpError:
                    continue
                if ns not in self.b.by_key:
                    ops.append(deep_copy(op))
        picks = {k: deep_copy(v) for k, v in T.picks.items() if k not in U.picks or not json_eq(U.picks[k], v)}
        fold = {"ops": ops}
        if picks:
            fold["picks"] = picks
        return fold

    def step_delete(self, step):
        """§10.3: the run that ends the path rolls back; every other run of deleted messages folds its commit into
        the manual commits of the message before it (or of the chat's start)."""
        ids = set(step["ids"])
        for mid in ids:
            self.index(mid)
        while True:
            idxs = [i for i, m in enumerate(self.msgs) if m["id"] in ids]
            if not idxs:
                break
            # the first run of consecutive deleted messages
            a = idxs[0]
            b = a
            while b + 1 < len(self.msgs) and self.msgs[b + 1]["id"] in ids:
                b += 1
            run = self.msgs[a:b + 1]
            if b == len(self.msgs) - 1:
                del self.msgs[a:b + 1]  # rollback
                ids -= {m["id"] for m in run}
                continue
            follower = self.msgs[b + 1]
            k = self.opening(self.msgs)
            # each deleted message's active swipe with every manual commit that replays on it (§10.2)
            deleted_swipes = [dict(self.active(m), manual=[mc for _, mc in manual_seq(m)]) for m in run]
            if follower.get("greeting") and b + 1 < k:
                # among the opening greetings: T and U after §8.1 step 3; the fold goes first among the start's
                # manual commits; the deleted greetings' manual commits move to the greeting before the run
                T = self.derive(until_opening=True)
                kept = self.msgs[:a] + self.msgs[b + 1:]
                U = self.derive(until_opening=True, msgs=kept)
                fold = self._fold_ops(T, U, [dict(sw, manual=[]) for sw in deleted_swipes])
                moved = [deep_copy(mc) for sw in deleted_swipes for mc in sw.get("manual") or []]
                self.msgs = kept
                self.start["manual"].insert(0, fold)
                if a == 0:
                    self.start["manual"].extend({k_: v for k_, v in mc.items() if k_ != "scope"} for mc in moved)
                else:
                    self.active(self.msgs[a - 1]).setdefault("manual", []).extend(moved)
            else:
                T = self.derive(upto=b + 1)
                kept = self.msgs[:a] + self.msgs[b + 1:]
                U = self.derive(upto=a, msgs=kept)
                fold = self._fold_ops(T, U, deleted_swipes)
                self.msgs = kept
                if a == 0:
                    self.start["manual"].append(fold)
                else:
                    self.active(self.msgs[a - 1]).setdefault("manual", []).append(fold)
            ids -= {m["id"] for m in run}
        return None

    def step_fork(self, step):
        """A fork's path is the source path up to the fork point, with its commits (§8.1)."""
        i = self.index(step["at"])
        self.msgs = self.msgs[:i + 1]
        return i

    def card_seeds(self):
        """§9.2: the start seeds from the current card, or in a group chat from the members' cards in member
        order, the first member's seed kept where two cards seed the same path."""
        cards = self.cards if self.cards is not None else ([self.card] if self.card is not None else [])
        out, seen = [], []
        for c in cards:
            for s in ((c or {}).get("mors_state") or {}).get("seeds") or []:
                try:
                    ns, name, segs, _ = parse_path(s["var"])
                    key = (ns, name, tuple(k for _, k in segs))
                except OpError:
                    key = ("?", s.get("var"))
                if key in seen:
                    continue
                seen.append(key)
                out.append({"op": "set", "var": s["var"], "value": deep_copy(s.get("value"))})
        return out

    def step_rebuild(self, step):
        """§9.4: remove the base, record the start seeds again, then for each message of the path re-record a
        greeting's seed part and run its source's captures over its raw (else stored) text."""
        self.start["base"] = None
        self.start["seeds"] = self.card_seeds()
        ctx = Ctx(True, self.diags)
        for i, m in enumerate(self.msgs):
            sw = self.active(m)
            if m.get("greeting") and self.cards is None and sw.get("card_greeting") is not None:
                seeds = ((self.card or {}).get("mors_state") or {}).get("greetings", {}).get(
                    str(sw["card_greeting"]), [])
                c = dict(sw.get("commit") or {})
                c.pop("seeds", None)
                ops = [{"op": "set", "var": s["var"], "value": deep_copy(s.get("value"))} for s in seeds]
                if ops:
                    c = dict({"seeds": ops}, **c)
                sw["commit"] = c
            text = sw.get("raw") if sw.get("raw") is not None else (sw.get("content") or "")
            records, errors, _ = self._captures_again(i, text, ctx)
            self._replace_captures(sw, records, errors)
        return None

    def rebind(self, binding, recorded_before):
        """A `bind` step: the documents from now on; a bound owner whose `state_version` differs from the recorded
        one reports a version change (§11.4); an owner bound for the first time reports none."""
        for o in binding.owners:
            if o.key in recorded_before and recorded_before[o.key] != o.state_version:
                binding.diags.append(diag("state.migrate", "info", id=o.key, data={
                    "namespace": o.key, "kind": "version", "from": recorded_before[o.key], "to": o.state_version}))
        self.b = binding
        for o in binding.owners:
            self.recorded[o.key] = o.state_version

    # ---- import and export (§12)

    def export(self):
        """§12.2: `head` always; `log` at S2 (and S2 within a window, holding every commit here)."""
        head = self.derive()
        doc = {"format": "mors.state", "version": "0.1",
               "owners": [self.owner_entry(o) for o in self.b.owners],
               "level": self.level}
        if self.level == "S2" and self.engine.get("window") is not None:
            doc["window"] = self.engine["window"]
        pos = {"messages": len(self.msgs)}
        if self.msgs:
            last = self.msgs[-1]
            pos["last"] = {"id": last["id"], "swipe": last.get("active", 0),
                           "sha256": sha256_text(self.active(last).get("content"))}
        doc["position"] = pos
        doc["head"] = head.head(self.b)
        if self.level == "S2":
            start = {}
            if self.start.get("base") is not None:
                start["base"] = deep_copy(self.start["base"])
            start["seeds"] = deep_copy(self.start["seeds"])
            start["manual"] = deep_copy(self.start["manual"])
            msgs = []
            for m in self.msgs:
                lm = {"id": m["id"], "role": m["role"]}
                if m.get("greeting"):
                    lm["greeting"] = True
                if m.get("active", 0):
                    lm["active"] = m["active"]
                # §12.1: a message's manual commits of scope `message` are in its `manual`
                own = [deep_copy(mc) for _, mc in manual_seq(m) if is_message_scope(mc)]
                if own:
                    lm["manual"] = own
                lm["swipes"] = []
                for sw in m["swipes"]:
                    e = {}
                    if sw.get("commit"):
                        e["commit"] = deep_copy(sw["commit"])
                    mine = [deep_copy(mc) for mc in sw.get("manual") or [] if not is_message_scope(mc)]
                    if mine:
                        e["manual"] = mine
                    e["sha256"] = sha256_text(sw.get("content"))
                    lm["swipes"].append(e)
                msgs.append(lm)
            doc["log"] = {"start": start, "messages": msgs}
        doc["producer"] = {"name": "MORS Playground"}
        return doc

    def owner_entry(self, o):
        e = {"key": o.key, "kind": o.kind, "id": o.doc_id}
        if o.name:
            e["name"] = o.name
        e["state_version"] = o.state_version
        return e

    def import_doc(self, doc, schema_ok):
        """§12.3: use the log when it is present and the counts, the last swipe and every hash agree; else record
        the head as it came as the start's `base`."""
        if not schema_ok:
            self.diags.append(diag("state.import", "warning", data={"reason": "format"}))
            return
        head = doc["head"]
        owners = doc.get("owners") or []
        other = {o["key"] for o in owners if o.get("key") != "chat"}
        has_chat = any(o.get("key") == "chat" for o in owners)
        if set((head.get("namespaces") or {}).keys()) != other or (not has_chat and head.get("chat")):
            self.diags.append(diag("state.import", "warning", data={"reason": "owners"}))
            return
        pos = doc.get("position") or {}
        problems = []
        if pos.get("messages") != len(self.msgs):
            problems.append("count")
        else:
            last = pos.get("last") or {}
            if self.msgs and "swipe" in last and last["swipe"] != self.msgs[-1].get("active", 0):
                problems.append("swipe")
            hashes_ok = True
            if self.msgs and last.get("sha256") is not None and \
                    last["sha256"] != sha256_text(self.active(self.msgs[-1]).get("content")):
                hashes_ok = False
            for lm, m in zip((doc.get("log") or {}).get("messages") or [], self.msgs):
                for si, e in enumerate(lm.get("swipes") or []):
                    if e is None or e.get("sha256") is None or si >= len(m["swipes"]):
                        continue
                    if e["sha256"] != sha256_text(m["swipes"][si].get("content")):
                        hashes_ok = False
            if not hashes_ok:
                problems.append("hash")
        for p in problems:
            self.diags.append(diag("state.import", "warning", data={"reason": p}))
        log = doc.get("log")
        if log is not None and not problems and self.level == "S2":
            st = log.get("start") or {}
            self.start = {"base": deep_copy(st.get("base")), "seeds": deep_copy(st.get("seeds") or []),
                          "manual": deep_copy(st.get("manual") or [])}
            for lm, m in zip(log.get("messages") or [], self.msgs):
                for si, e in enumerate(lm.get("swipes") or []):
                    if e is None or si >= len(m["swipes"]):
                        continue
                    m["swipes"][si]["commit"] = deep_copy(e.get("commit") or {})
                    m["swipes"][si]["manual"] = deep_copy(e.get("manual") or [])
                # §12.1: the message's own manual commits of scope `message`
                for sw in m["swipes"]:
                    sw["manual"] = [mc for mc in sw.get("manual") or [] if not is_message_scope(mc)]
                m["manual"] = deep_copy(lm.get("manual") or [])
                m.pop("mptrs", None)
        else:
            base = deep_copy(head)
            if not base.get("locked"):
                base.pop("locked", None)
            if not base.get("namespaces"):
                base.pop("namespaces", None)
            self.start = {"base": base, "seeds": [], "manual": []}
            for m in self.msgs:
                m["manual"] = []
                m.pop("mptrs", None)
                for sw in m["swipes"]:
                    sw["commit"] = {}
                    sw["manual"] = []
        # §12.3: an import records the document's versions (an owner listed without one: "")
        for o in owners:
            self.recorded[o["key"]] = o.get("state_version", "")
        for o in self.b.owners:
            if o.key in {x["key"] for x in owners} and self.recorded[o.key] != o.state_version:
                self.diags.append(diag("state.migrate", "info", id=o.key, data={
                    "namespace": o.key, "kind": "version", "from": self.recorded[o.key], "to": o.state_version}))
                self.recorded[o.key] = o.state_version

    # ---- host functions (§3.7)

    def decl_path(self, path, reader):
        """A declaration path of §3.7 -> (variable declaration, type at the path, has segments), or None."""
        if not isinstance(path, str):
            return None
        m = re.match(r"(chat|state\.([a-z][a-z0-9_]{0,63}))\.([a-z][a-z0-9_]{0,63})((?:\.[A-Za-z0-9_]{1,64}|\[\])*)\Z",
                     path)
        if not m:
            return None
        ns = "chat" if m.group(1) == "chat" else m.group(2)
        if ns == "chat" and m.group(1) != "chat":
            return None
        if reader is not None and not reader.reads(ns):
            return None
        decl = self.b.var_decl(ns, m.group(3))
        if decl is None:
            return None
        T = decl
        for seg in re.findall(r"\.[A-Za-z0-9_]{1,64}|\[\]", m.group(4)):
            if seg == "[]":
                tt = type_of(T)
                if tt == "list":
                    T = T.get("items") or {}
                elif tt == "map":
                    T = T.get("values") or {}
                else:
                    return None
            else:
                f = (T.get("fields") or {}) if type_of(T) == "map" else None
                if f is None or seg[1:] not in f:
                    return None
                T = f[seg[1:]]
        return decl, T, bool(m.group(4))

    def host_funcs(self, reader):
        """`Check.host_funcs` for State's three functions, with their load checks (§3.7)."""
        chat = self

        def check(name):
            def f(parser, args, tok):
                a0 = args[0]
                if a0.k != "lit" or not isinstance(a0.a, str):
                    parser.semantic(logic.start_of(a0), "%s needs a string literal naming a declaration" % name,
                                    "state_path_literal")
                    return
                r = chat.decl_path(a0.a, reader)
                if r is None:
                    parser.semantic(a0.pos, "%r names no declaration this may read" % a0.a, "state_path")
                elif name == "state_rank" and not (type_of(r[1]) == "text" and r[1].get("enum")
                                                    and r[1].get("ordered") is True):
                    parser.semantic(a0.pos, "%r is not an ordered enum" % a0.a, "state_rank_path")
                elif name in ("state_instructions", "state_locked", "state_unlocked_keys") and r[2]:
                    parser.semantic(a0.pos, "%r does not name a variable" % a0.a, "%s_path" % name)
            return f

        return {"state_label": (2, 2, check("state_label")), "state_rank": (2, 2, check("state_rank")),
                "state_instructions": (1, 1, check("state_instructions")),
                "state_locked": (1, None, check("state_locked")),
                "state_unlocked_keys": (1, None, check("state_unlocked_keys"))}

    def host_fns(self, reader, locks=None):
        """The State host functions (§3.7). `locks`: the lock paths of the state the expression reads (a set, or a
        callable that returns one), for `state_locked` and `state_unlocked_keys`; the values come from the
        evaluator's `chat` and `state` roots."""
        chat = self
        lock_fns = lock_host_fns(lambda p: chat.decl_path(p, reader), locks)

        def label(ev, a, pos, node):
            r = chat.decl_path(a[0], reader)
            v = a[1]
            if r is None or v is None:
                return None
            T = r[1]
            t = type_of(T)
            if (t == "text" and not isinstance(v, str)) or (t == "number" and not is_num(v)):
                ev.type_warn(pos, "state_label: the value does not fit %s" % a[0])
                return None
            for lb in T.get("labels") or []:
                if t == "number":
                    if (lb.get("min") is None or lb["min"] <= v) and (lb.get("max") is None or v <= lb["max"]):
                        return lb.get("label")
                elif lb.get("value") == v:
                    return lb.get("label")
            return None

        def rank(ev, a, pos, node):
            r = chat.decl_path(a[0], reader)
            v = a[1]
            if r is None or v is None:
                return None
            if not isinstance(v, str):
                ev.type_warn(pos, "state_rank needs a text")
                return None
            return enum_index(r[1], v)

        def instructions(ev, a, pos, node):
            r = chat.decl_path(a[0], reader)
            if r is None:
                return None
            decl = r[0]
            return {"instructions": decl.get("instructions", ""), "examples": list(decl.get("examples") or [])}

        return dict({"state_label": label, "state_rank": rank, "state_instructions": instructions}, **lock_fns)

    def read(self, template):
        """A template evaluated as a preset block's content in the next normal generation, nothing staged."""
        head = self.derive()
        reader = self.b.preset
        check = Check("template", host_roots={"state"}, host_funcs=self.host_funcs(reader))
        tmpl, errs = logic.parse_template(template, check)
        if errs:
            self.diags.extend(diag("logic.parse", "error", id="read") for _ in errs)
            return ""
        roots = dict(head.roots(), opt={}, turn={}, **{"global": {}})
        ev = Evaluator(roots, record_reads=False)
        ev.host_fns = self.host_fns(reader, head.locked)
        try:
            out = ev.render(tmpl, Unit("block", "read", "content", template, "/step/template"))
        except Limit as lim:
            self.diags.append(diag("logic.limit", "error", id="read", data={"limit": lim.name}))
            out = ""
        for d in ev.diags:
            self.diags.append(diag(d["code"], d["level"], id="read", data=d.get("data")))
        return out
