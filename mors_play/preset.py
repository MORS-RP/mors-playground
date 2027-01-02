"""MORS Preset 0.1 assembly (Preset §3–§8, §10.3 prompt transforms), written from the spec text.

- `load_preset(raw)` -> `Preset`: the schema, the static checks of §3–§10 and the load diagnostics of §14;
- `assemble(preset, inputs)` -> `Assembly`: one generation, Preset §8.1 steps 1–8, recording what MORS Trace 0.3
  §2.5 needs (block reasons, message origins, reads, writes, draws, picks, staged state, removals, transforms).

`inputs` uses the shape of a `mors.preset.case` (tests/FORMAT.md): card, persona, lore (already activated,
per slot), history with commits, options (stored selections), model, gen, seed, clock, budget, ...
"""
import json
import math
import os
from datetime import datetime

import re

from . import chatstate, jsregex, logic, state, transforms
from .logic import Check, Evaluator, Limit, Unit, as_number, parse_expr, parse_template, truthy, values_equal
from .util import deep_copy, is_blank, js_trim, parse_seed, pos_of

DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")

GEN_TYPES = ("normal", "continue", "regenerate", "swipe", "impersonate", "quiet")
LORE_ANCHORS = ["before_character", "after_character", "before_examples", "after_examples", "before_scenario",
                "after_scenario", "author_note_top", "author_note_bottom", "prompt_top", "prompt_bottom",
                "before_chat", "named"]
ORDINARY = [a for a in LORE_ANCHORS if a not in ("named", "author_note_top", "author_note_bottom")]
AN_SLOTS = ("author_note_top", "author_note_bottom")
APPEND_SLOTS = ("personality_append", "scenario_append")
RESERVED_NAMES = {"api_key", "apiKey", "secret_key", "access_token", "password", "proxy", "proxy_password",
                  "reverse_proxy", "endpoint", "custom_url", "api_url", "base_url"}
REASON_ORDER = ["limit", "trimmed", "source_empty", "empty", "override_applied", "override_blocked"]

_SCHEMA = None


def preset_schema():
    global _SCHEMA
    if _SCHEMA is None:
        with open(os.path.join(DATA, "schemas", "preset-0.1.schema.json"), encoding="utf-8") as f:
            _SCHEMA = json.load(f)
    return _SCHEMA


_VALIDATOR = None


def _preset_validator():
    """The Preset schema's validator; since revision 16 the schema `$ref`s the State schema's `$defs` across files, so
    the State schema is registered under its `$id`."""
    global _VALIDATOR
    if _VALIDATOR is None:
        import jsonschema
        from referencing import Registry, Resource
        with open(os.path.join(DATA, "schemas", "state-0.1.schema.json"), encoding="utf-8") as f:
            state = json.load(f)
        reg = Registry().with_resource(state["$id"], Resource.from_contents(state))
        _VALIDATOR = jsonschema.Draft202012Validator(preset_schema(), registry=reg)
    return _VALIDATOR


def substitute_names(text, names):
    """Name substitution in data (Preset §6.4)."""
    if not isinstance(text, str) or not text:
        return text or ""
    import re
    ch, us = names.get("char", ""), names.get("user", "")
    text = re.sub(r"\{\{(char|user)\}\}", lambda m: ch if m.group(1).lower() == "char" else us, text,
                  flags=re.IGNORECASE | re.ASCII)
    return text.replace("<BOT>", ch).replace("<CHAR>", ch).replace("<USER>", us)


def sdiag(d):
    """A MORS State engine diagnostic (`chatstate.diag`) as this module writes diagnostics."""
    return {"code": d["code"], "level": d["level"], "message": d.get("message") or d["code"], "id": d.get("id"),
            "path": d.get("path"), **({"data": d["data"]} if d.get("data") is not None else {})}


def cost_of(text):
    """`codepoints/4` (Trace 0.3 §3.8, tests/FORMAT.md): ceil(code points / 4)."""
    return math.ceil(len(text) / 4)


def diag(code, level, message, id=None, path=None, src=None, index=None, data=None):
    d = {"code": code, "level": level, "message": message}
    if id is not None:
        d["id"] = id
    if path is not None:
        d["path"] = path
    if src is not None and index is not None:
        d["pos"] = pos_of(src, index)
    if data:
        d["data"] = data
    return d


# ---------------------------------------------------------------- loaded preset


class BlockDef:
    def __init__(self, idx, raw):
        self.idx = idx
        self.raw = raw
        self.id = raw.get("id")
        self.valid = True
        self.role = raw.get("role", "system")
        self.source = raw.get("source")
        self.content_src = raw.get("content")
        self.content = None
        self.when_src = raw.get("when")
        self.when = None
        self.on = raw.get("on")
        self.toggle = raw.get("toggle")
        self.evaluate = raw.get("evaluate", "normal")
        self.override = raw.get("override")
        self.keep_empty = bool(raw.get("keep_empty", False))
        self.starts_reply = raw.get("starts_reply") is True  # §9.4 Start of the reply (revision 9)
        self.placement = raw.get("placement") or {"position": "sequence"}
        self.switch_ok = True

    @property
    def source_from(self):
        return (self.source or {}).get("from")

    def source_key(self):
        s = self.source or {}
        f = s.get("from")
        if f == "lore":
            return ("lore", s.get("anchor"), s.get("outlet"))
        if f == "channel":
            return ("channel", s.get("name"))
        return (f,)

    def is_depth_capable(self):
        p = self.placement
        if "by" in p:
            cases = list((p.get("cases") or {}).values()) + ([p["default"]] if p.get("default") else [])
            if not self.switch_ok:
                cases = [p["default"]] if p.get("default") else []
            return any(c.get("position") == "depth" for c in cases)
        return p.get("position") == "depth"


class CaptureDef:
    def __init__(self, idx, raw):
        self.idx = idx
        self.raw = raw
        self.id = raw.get("id")
        self.valid = True
        self.disabled_ops = set()
        self.pattern = raw.get("pattern", "")
        self.flags = raw.get("flags", "") or ""
        self.when_src = raw.get("when")
        self.when = None
        self.ops = raw.get("ops") or []
        self.strip = raw.get("strip", True) is not False


class Preset:
    """A preset after load: `refused` (schema), the item definitions, and the load diagnostics."""

    def __init__(self, raw):
        self.raw = raw
        self.refused = False
        self.load_diags = []
        self.options = []  # option dicts (declared + block toggles), with "_valid", "_when", "_idx"
        self.blocks = []
        self.captures = []
        self.transforms = []
        self.variables = []
        self.chat_vars = {}
        self.turn_vars = {}
        self.option_by_id = {}
        self.state_doc = None  # revision 16: the preset's State members as a MORS State document (owner `chat`)

    @property
    def id(self):
        return self.raw.get("id") if isinstance(self.raw, dict) else None


def _reserved_paths(v, path, skip_case_keys=False, out=None):
    out = [] if out is None else out
    if isinstance(v, dict):
        for k, x in v.items():
            p = path + "/" + k.replace("~", "~0").replace("/", "~1")
            if k in RESERVED_NAMES and not skip_case_keys:
                out.append(p)
            if path.endswith("/placement") and k == "cases" and isinstance(x, dict):
                for ck, cv in x.items():
                    _reserved_paths(cv, p + "/" + ck, False, out)
                continue
            if k == "default" and "/variables/" in path and path.count("/") == 2:
                continue
            _reserved_paths(x, p, False, out)
    elif isinstance(v, list):
        for i, x in enumerate(v):
            _reserved_paths(x, "%s/%d" % (path, i), False, out)
    return out


def _foreign_templates(v, path, out, key=None):
    if isinstance(v, dict):
        for k, x in v.items():
            if path == "" and k in ("native", "extensions"):
                continue
            if k in ("when", "find", "pattern"):
                continue
            _foreign_templates(x, path + "/" + k.replace("~", "~0").replace("/", "~1"), out, k)
    elif isinstance(v, list):
        for i, x in enumerate(v):
            _foreign_templates(x, "%s/%d" % (path, i), out, key)
    elif isinstance(v, str):
        i = v.find("<%")
        if i >= 0 and v.find("%>", i + 2) >= 0:
            out.append((path, v, i))


def _walk_nodes(node):
    """All AST nodes under an expression node."""
    if node is None:
        return
    stack = [node]
    while stack:
        n = stack.pop()
        if not isinstance(n, logic.Node):
            continue
        yield n
        for x in (n.a, n.b, n.c):
            if isinstance(x, logic.Node):
                stack.append(x)
            elif isinstance(x, list):
                for y in x:
                    if isinstance(y, logic.Node):
                        stack.append(y)
                    elif isinstance(y, tuple):
                        for z in y:
                            if isinstance(z, logic.Node):
                                stack.append(z)


def _template_exprs(nodes):
    for n in nodes or []:
        k = n[0]
        if k == "out":
            yield n[1]
        elif k == "if":
            for cond, body in n[1]:
                yield cond
                yield from _template_exprs(body)
            if n[2] is not None:
                yield from _template_exprs(n[2])
        elif k == "each":
            yield n[2]
            yield from _template_exprs(n[3])
        elif k == "set":
            yield n[2]
        elif k == "setblock":
            yield from _template_exprs(n[2])


def load_preset(raw):
    """Load and check a preset (Preset §3–§14). Never raises on a bad preset: problems are diagnostics."""
    P = Preset(raw)
    D = P.load_diags
    if not isinstance(raw, dict) or raw.get("format") != "mors.preset":
        P.refused = True
        # §12: a document that is not a MORS preset gets only a `schema` finding, no reserved-name check
        D.append(diag("preset.invalid", "error", "not a MORS preset", data={"check": "schema"}))
        return P
    errors = list(_preset_validator().iter_errors(raw))
    reserved = _reserved_paths(raw, "")
    if errors:
        P.refused = True
        for e in errors:
            D.append(diag("preset.invalid", "error", "schema: " + e.message[:200], data={"check": "schema"}))
        for p in reserved:
            D.append(diag("preset.invalid", "error", "reserved member name", path=p, data={"check": "reserved_name"}))
        return P
    for p in reserved:
        D.append(diag("preset.invalid", "error", "reserved member name", path=p, data={"check": "reserved_name"}))
    _static_checks(P)
    # the State document's captures follow the preset's checks: one validity, one parsed `when` (§9.4)
    for cd in P.captures:
        if cd.idx < len(P.state_doc.captures):
            scd = P.state_doc.captures[cd.idx]
            scd.valid = cd.valid
            scd.when = cd.when
            scd.when_src = cd.when_src
    return P


STATE_KINDS = ("template", "condition", "capture_when", "transform_when", "transform")  # §7.8: they may read state
_DECL_PATH = re.compile(r"(chat|state\.([a-z][a-z0-9_]{0,63}))\.([a-z][a-z0-9_]{0,63})((?:\.[A-Za-z0-9_]{1,64}|\[\])*)\Z")
_VAR_ID = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


def _uses(P):
    return {d.get("namespace"): d for d in (P.state_doc.decl.get("uses") or []) if isinstance(d, dict)} \
        if P.state_doc is not None else {}


def preset_decl_path(P, path):
    """MORS State §3.7 at load: a declaration path the preset may read -> (declaration or None, type or None, has
    segments), or None. A `chat` path must name a declared variable (and its fields); a `state.<key>` path is checked
    against `uses` only: the owner's declarations are known at bind."""
    if not isinstance(path, str):
        return None
    m = _DECL_PATH.match(path)
    if not m:
        return None
    segs = re.findall(r"\.[A-Za-z0-9_]{1,64}|\[\]", m.group(4))
    if m.group(1) != "chat":
        key = m.group(2)
        dep = _uses(P).get(key)
        if key == "chat" or dep is None or (dep.get("variables") is not None and m.group(3) not in dep["variables"]):
            return None
        return None, None, bool(segs)
    decl = P.state_doc.vars.get(m.group(3)) if P.state_doc is not None else None
    if decl is None:
        return None
    T = decl
    for seg in segs:
        tt = chatstate.type_of(T)
        if seg == "[]":
            if tt == "list":
                T = T.get("items") or {}
            elif tt == "map":
                T = T.get("values") or {}
            else:
                return None
        else:
            f = (T.get("fields") or {}) if tt == "map" else None
            if f is None or seg[1:] not in f:
                return None
            T = f[seg[1:]]
    return decl, T, bool(segs)


def state_host_funcs(P):
    """`Check.host_funcs` for `state_label`, `state_rank` and `state_instructions` (§7.5, State §3.7)."""
    def check(name):
        def f(parser, args, tok):
            a0 = args[0]
            if a0.k != "lit" or not isinstance(a0.a, str):
                parser.semantic(logic.start_of(a0), "%s needs a string literal naming a declaration" % name,
                                "state_path_literal")
                return
            r = preset_decl_path(P, a0.a)
            if r is None:
                parser.semantic(a0.pos, "%r names no declaration this may read" % a0.a, "state_path")
            elif name == "state_rank" and r[1] is not None and not (
                    chatstate.type_of(r[1]) == "text" and r[1].get("enum") and r[1].get("ordered") is True):
                parser.semantic(a0.pos, "%r is not an ordered enum" % a0.a, "state_rank_path")
            elif name in ("state_instructions", "state_locked", "state_unlocked_keys") and r[2]:
                parser.semantic(a0.pos, "%r does not name a variable" % a0.a, "%s_path" % name)
        return f
    # revision 18: `state_locked` and `state_unlocked_keys` read the locks (State §3.7)
    return {"state_label": (2, 2, check("state_label")), "state_rank": (2, 2, check("state_rank")),
            "state_instructions": (1, 1, check("state_instructions")),
            "state_locked": (1, None, check("state_locked")),
            "state_unlocked_keys": (1, None, check("state_unlocked_keys"))}


def state_check(P, kind, **kw):
    """A `Check` for an expression kind of §7.8, with the `state` root where the kind may read it (§7.3), its reads
    checked against `uses` (State §4.2, at the root name), `#set state.<key>.<name>` targets (§7.1) and the State host
    functions (§7.5)."""
    if kind not in STATE_KINDS or P.state_doc is None:
        return Check(kind, **kw)
    uses = _uses(P)

    def root_check(parser, base, segs):
        if base.a != "state":
            return
        if not segs or segs[0][0] != "m":
            parser.semantic(base.pos, "the whole state root is not readable; name a namespace in uses", "state_root")
            return
        key = segs[0][1]
        dep = uses.get(key)
        if key == "chat" or dep is None:
            parser.semantic(base.pos, "state.%s: the preset does not list %r in uses" % (key, key), "state_uses")
            return
        if dep.get("variables") is not None and len(segs) > 1 and segs[1][0] == "m" and \
                segs[1][1] not in dep["variables"]:
            parser.semantic(base.pos, "state.%s.%s is not among the variables of the dependency" % (key, segs[1][1]),
                            "state_variables")

    def target(keys):
        key = keys[0]
        dep = uses.get(key)
        if key == "chat":
            return "write chat.<name>, not state.chat.<name>"
        if dep is None:
            return "state.%s: the preset does not list %r in uses" % (key, key)
        if len(keys) < 2 or not _VAR_ID.match(keys[1]):
            return "state.%s names no variable" % key
        if dep.get("variables") is not None and keys[1] not in dep["variables"]:
            return "state.%s.%s is not among the variables of the dependency" % (key, keys[1])
        return None

    return Check(kind, host_roots={"state"}, host_funcs=state_host_funcs(P), host_root_check=root_check,
                 state_target=target if kind == "template" else None, **kw)


def _static_checks(P):
    raw = P.raw
    D = P.load_diags

    def invalid(check, message, id=None, path=None):
        D.append(diag("preset.invalid", "error", message, id=id, path=path, data={"check": check}))

    # ---- groups
    groups = raw.get("groups") or []
    gids = {}
    for i, g in enumerate(groups):
        if g["id"] in gids:
            invalid("duplicate_group", "duplicate group id", path="/groups/%d/id" % i)
        else:
            gids[g["id"]] = g
    for i, g in enumerate(groups):
        if "parent" in g and g["parent"] not in gids:
            invalid("unknown_group", "unknown parent group", path="/groups/%d/parent" % i)
    # cycles
    for i, g in enumerate(groups):
        seen = set()
        cur = g.get("parent")
        while cur in gids and cur not in seen:
            seen.add(cur)
            if cur == g["id"]:
                invalid("group_cycle", "group parents form a cycle", path="/groups/%d/parent" % i)
                break
            cur = gids[cur].get("parent")

    def check_group(item, path, iid):
        if "group" in item and item["group"] not in gids:
            invalid("unknown_group", "unknown group", id=iid, path=path + "/group")

    # ---- variables (revision 16, §9.2): MORS State variables with State's static checks and lints (State §3.5)
    from .presetstate import preset_doc
    sdoc = P.state_doc = preset_doc(raw)
    state_bad_captures = set()
    for d in sdoc.load_diags:
        dpath = d.get("path") or ""
        if dpath.startswith("/captures/"):
            # regex, portability and `when` are checked with the captures below (§9.4, §10.4); State's target checks
            # disable a capture (State §3.5)
            if (d.get("data") or {}).get("check") in ("capture_var", "bracket_target", "on_edit"):
                D.append(diag(d["code"], d["level"], "a capture target: %s" % d["data"]["check"], id=d.get("id"),
                              path=dpath, data=d.get("data")))
                state_bad_captures.add(int(dpath.split("/")[2]))
            continue
        D.append(diag(d["code"], d["level"], d["code"], id=d.get("id"), path=d.get("path"), data=d.get("data")))
    for i, v in enumerate(raw.get("variables") or []):
        sc, name = v.get("scope", "chat"), v.get("name")
        if sc == "chat" and sdoc.vars.get(name) is v:
            P.variables.append(v)
            P.chat_vars[name] = v.get("type", "any")
        elif sdoc.host_vars.get((sc, name)) is v:
            P.variables.append(v)
            if sc == "turn":
                P.turn_vars[name] = v
    P.state_bad_captures = state_bad_captures
    # ---- ids across options, blocks, captures, transforms
    seen_ids = {}

    def claim(iid, path, owner):
        if iid in seen_ids:
            invalid("duplicate_id", "duplicate id", id=iid, path=path)
            return False
        seen_ids[iid] = owner
        return True

    options = raw.get("options") or []
    opt_valid = {}
    for i, o in enumerate(options):
        opt_valid[i] = claim(o["id"], "/options/%d/id" % i, "option")
        check_group(o, "/options/%d" % i, o["id"])
    blocks_raw = raw.get("blocks") or []
    for i, b in enumerate(blocks_raw):
        bd = BlockDef(i, b)
        if not claim(b["id"], "/blocks/%d/id" % i, "block"):
            bd.valid = False
            bd.dup_id = True
        check_group(b, "/blocks/%d" % i, b["id"])
        P.blocks.append(bd)
    for i, c in enumerate(raw.get("captures") or []):
        cd = CaptureDef(i, c)
        if not claim(c["id"], "/captures/%d/id" % i, "capture"):
            cd.valid = False
        P.captures.append(cd)
    for i, t in enumerate(raw.get("transforms") or []):
        td = transforms.TransformDef(i, t)
        if not claim(t["id"], "/transforms/%d/id" % i, "transform"):
            td.valid = False
        check_group(t, "/transforms/%d" % i, t["id"])
        P.transforms.append(td)

    # ---- options (declared first, then block toggles)
    for i, o in enumerate(options):
        od = dict(o)
        od["_idx"] = i
        od["_path"] = "/options/%d" % i
        od["_valid"] = opt_valid[i]
        od["_toggle_of"] = None
        _check_option(od, invalid, D)
        P.options.append(od)
    for bd in P.blocks:
        if bd.toggle is not None and not getattr(bd, "dup_id", False):
            od = {"id": bd.id, "type": "toggle", "label": bd.toggle.get("label") or bd.raw.get("title") or bd.id,
                  "default": bool(bd.toggle.get("default", False)), "_idx": None,
                  "_path": "/blocks/%d" % bd.idx, "_valid": True, "_toggle_of": bd.idx}
            if "group" in bd.raw:
                od["group"] = bd.raw["group"]
            P.options.append(od)
    P.option_by_id = {}
    for od in P.options:
        if od["_valid"] and od["id"] not in P.option_by_id:
            P.option_by_id[od["id"]] = od
    choice_ids = {o["id"] for o in P.options if o.get("type") == "choice" and o["_valid"]}
    multi_choice = {o["id"] for o in P.options if o.get("type") == "choice" and _choice_max(o) > 1}

    def parse_err(errs, src, iid, path):
        for e in errs:
            data = {"check": e.check} if e.check else None
            D.append(diag("logic.parse", "error", e.message, id=iid, path=path, src=src, index=e.pos, data=data))

    def multi_lint(node, src, iid, path):
        """§4.1: == / != between a multi-select opt.<id> and a string literal."""
        for n in _walk_nodes(node):
            if n.k == "cmp" and n.a in ("==", "!="):
                for x, y in ((n.b, n.c), (n.c, n.b)):
                    if x.k == "chain" and x.a == "opt" and len(x.b) == 1 and x.b[0][0] == "m" and \
                            x.b[0][1] in multi_choice and y.k == "lit" and isinstance(y.a, str):
                        D.append(diag("logic.type", "warning", "a multi-select is a list; use 'x' in opt.%s"
                                      % x.b[0][1], id=iid, path=path, src=src, index=n.pos))
                        break

    # option when (reads opt.<id> only), dependency order, cycles
    deps = {}
    for od in P.options:
        if od.get("when") is None:
            continue
        src = od["when"]
        node, errs = parse_expr(src, Check("option_when"))
        if errs:
            parse_err(errs, src, od["id"], od["_path"] + "/when")
            od["_when_invalid"] = True
            continue
        od["_when"] = node
        multi_lint(node, src, od["id"], od["_path"] + "/when")
        reads = set()
        for n in _walk_nodes(node):
            if n.k == "chain" and n.a == "opt" and n.b and n.b[0][0] == "m":
                reads.add(n.b[0][1])
        deps[od["id"]] = reads
    # cycles
    on_cycle = set()
    for start in deps:
        stack = [(start, [start])]
        while stack:
            cur, path = stack.pop()
            for nx in deps.get(cur, ()):
                if nx == start:
                    on_cycle.update(path)
                elif nx not in path and nx in deps:
                    stack.append((nx, path + [nx]))
    for od in P.options:
        if od["id"] in on_cycle:
            od["_cycle"] = True
            invalid("option_cycle", "option conditions form a cycle", id=od["id"], path=od["_path"] + "/when")

    # ---- blocks
    chat_names = set(P.chat_vars)
    has_history = False
    seen_sources = {}
    for bd in P.blocks:
        b = bd.raw
        path = "/blocks/%d" % bd.idx
        if bd.source is not None:
            key = bd.source_key()
            if key in seen_sources:
                bd.valid = False
                invalid("history_blocks" if bd.source_from == "history" else "duplicate_source",
                        "a second block for the same source", id=bd.id, path=path + "/source")
            else:
                seen_sources[key] = bd
        if bd.source_from == "history" and bd.override:
            D.append(diag("block.override_ignored", "warning", "override is ignored on the history block",
                          id=bd.id, path=path + "/override"))
        p = bd.placement
        if "by" in p:
            o = P.option_by_id.get(p["by"])
            if not o or o.get("type") != "choice" or _choice_max(o) != 1:
                bd.switch_ok = False
                invalid("placement_switch", "a placement switch needs a single choice option", id=bd.id,
                        path=path + "/placement/by")
            else:
                values = {c["value"] for c in o.get("choices", [])}
                for ck in (p.get("cases") or {}):
                    if ck not in values:
                        invalid("placement_switch", "a case that is not a value of %s" % p["by"], id=bd.id,
                                path=path + "/placement/cases/" + ck)
        if bd.when_src is not None:
            node, errs = parse_expr(bd.when_src, state_check(P, "condition", choice_options=choice_ids))
            if errs:
                parse_err(errs, bd.when_src, bd.id, path + "/when")
                bd.valid = False
            else:
                bd.when = node
                multi_lint(node, bd.when_src, bd.id, path + "/when")
        if bd.content_src is not None:
            wrapper = bd.source is not None
            targets = []
            tmpl, errs = parse_template(bd.content_src, state_check(P, "template", wrapper=wrapper,
                                                                    chat_vars=chat_names, choice_options=choice_ids),
                                        targets)
            if errs:
                parse_err(errs, bd.content_src, bd.id, path + "/content")
                bd.valid = False
            else:
                bd.content = tmpl
                for e in _template_exprs(tmpl.nodes):
                    multi_lint(e, bd.content_src, bd.id, path + "/content")
            # 7.1: the key-path lint, at the target of each such `#set`, also one that does not run and one in an
            # item that has load errors (`targets` holds the valid targets even then)
            for target, tpos in targets:
                root, keys = target[0], target[1]
                if root in ("turn", "chat") and len(keys) > 1:
                    t = P.chat_vars.get(keys[0]) if root == "chat" else \
                        (P.turn_vars.get(keys[0]) or {}).get("type", "any")
                    if t not in (None, "any", "map"):
                        D.append(diag("logic.type", "warning", "key path into a variable not declared map",
                                      id=bd.id, path=path + "/content", src=bd.content_src, index=tpos))
        if bd.valid and bd.source_from == "history":
            has_history = True
    P.has_history = has_history
    if not has_history:
        for bd in P.blocks:
            if bd.is_depth_capable():
                D.append(diag("block.depth_without_history", "warning",
                              "a depth placement in a preset without a valid history block", id=bd.id,
                              path="/blocks/%d/placement" % bd.idx))
    placed = {bd.source.get("anchor") for bd in P.blocks if bd.valid and bd.source_from == "lore"}
    if "before_character" not in placed and "after_character" not in placed:
        D.append(diag("lore.unbound_anchor", "warning", "the preset places neither character anchor",
                      path="/blocks"))

    # ---- captures
    for cd in P.captures:
        path = "/captures/%d" % cd.idx
        if cd.idx in state_bad_captures:
            cd.valid = False  # capture_var, bracket_target or on_edit (State §3.5), reported above
        for j, op in enumerate(cd.ops):
            try:
                ns, name, segs, _ = chatstate.parse_path(op.get("var"), templates=True)
            except chatstate.OpError:
                continue
            # 7.1: a dotted key path into a variable not declared map or any (a bracket segment there is
            # bracket_target, State §3.5)
            if ns == "chat" and name in P.chat_vars and segs and segs[0][0] == "k" and \
                    P.chat_vars.get(name) not in (None, "any", "map"):
                D.append(diag("logic.type", "warning", "key path into a variable not declared map", id=cd.id,
                              path="%s/ops/%d/var" % (path, j)))
        flags_ok = len(set(cd.flags)) == len(cd.flags)
        if not flags_ok or not jsregex.compiles(cd.pattern, cd.flags):
            cd.valid = False
            invalid("regex_pattern", "the pattern does not compile", id=cd.id, path=path + "/pattern")
        elif jsregex.portable_problem(cd.pattern, cd.flags):
            cd.valid = False
            invalid("capture_not_portable", "captures must be portable", id=cd.id, path=path + "/pattern")
        if cd.when_src is not None:
            node, errs = parse_expr(cd.when_src, state_check(P, "capture_when"))
            if errs:
                parse_err(errs, cd.when_src, cd.id, path + "/when")
                cd.valid = False
            else:
                cd.when = node
                multi_lint(node, cd.when_src, cd.id, path + "/when")

    # ---- transforms
    requires_portable = (raw.get("requires") or {}).get("transforms") == "portable"
    bad_valid_transform = False
    for td in P.transforms:
        path = "/transforms/%d" % td.idx
        checkable = True
        if td.when_src is not None:
            node, errs = parse_expr(td.when_src, state_check(P, "transform_when"))
            if errs:
                parse_err(errs, td.when_src, td.id, path + "/when")
                td.valid = False
            else:
                td.when = node
                multi_lint(node, td.when_src, td.id, path + "/when")
        parts, errs = transforms.parse_find(td.find_src, state_check(P, "transform", part="find"))
        if errs:
            parse_err(errs, td.find_src, td.id, path + "/find")
            td.valid = False
            checkable = False
        td.find_parts = parts
        rparts, rerrs = transforms.parse_replace(td.replace_src, state_check(P, "transform", part="replace"))
        if rerrs:
            parse_err(rerrs, td.replace_src, td.id, path + "/replace")
            td.valid = False
        td.replace_parts = rparts
        flags = td.flags
        if checkable:
            ph = transforms.placeholder_pattern(parts)
            if len(set(flags)) != len(flags) or not jsregex.compiles(ph, flags.replace("g", "")):
                td.valid = False
                invalid("regex_pattern", "the pattern does not compile", id=td.id, path=path + "/find")
                checkable = False
        if checkable:
            prob = jsregex.portable_problem(ph, flags)
            td.portable = prob
            if prob:
                D.append(diag("transform.not_portable", "warning", "not portable: %s" % prob, id=td.id,
                              path=path + "/find"))
                if td.valid:
                    bad_valid_transform = True
            elif td.raw.get("profile") == "native":
                D.append(diag("transform.not_portable", "info", "declared native but portable", id=td.id,
                              path=path + "/profile"))
    if requires_portable and bad_valid_transform:
        D.append(diag("transform.not_portable", "warning", "requires.transforms says portable",
                      path="/requires/transforms"))

    # ---- foreign templates (§11)
    found = []
    _foreign_templates(raw, "", found)
    for path, s, i in found:
        parts = path.split("/")
        owner = None
        if len(parts) > 2 and parts[1] in ("blocks", "options", "captures", "transforms") and parts[2].isdigit():
            arr = raw.get(parts[1]) or []
            if int(parts[2]) < len(arr):
                owner = arr[int(parts[2])].get("id")
        D.append(diag("foreign_template", "warning", "<% ... %> is literal text in MORS", id=owner, path=path,
                      src=s, index=i))
    # ---- profiles (§13)
    declared = (raw.get("requires") or {}).get("profiles")
    if declared is not None:
        used = _derive_profiles(P)
        if not used.issubset(set(declared)):
            D.append(diag("preset.profiles", "warning", "requires.profiles leaves out %s"
                          % ", ".join(sorted(used - set(declared))), path="/requires/profiles"))


def _choice_max(o):
    mn = o.get("min", 1)
    return o.get("max", max(1, mn))


def _check_option(od, invalid, D):
    t = od.get("type")
    iid = od["id"]
    path = od["_path"]
    if t == "choice":
        values = []
        for j, c in enumerate(od.get("choices", [])):
            if c["value"] in values:
                invalid("duplicate_choice", "duplicate choice value", id=iid, path="%s/choices/%d/value" % (path, j))
            values.append(c["value"])
        mn = od.get("min", 1)
        mx = od.get("max", max(1, mn))
        n = len(od.get("choices", []))
        range_ok = 0 <= mn <= mx <= n and mx >= 1
        if not range_ok:
            invalid("choice_range", "min/max cannot be met", id=iid, path=path)
        if "default" in od:
            d = od["default"]
            lst = d if isinstance(d, list) else [d]
            ok = (isinstance(d, list) or mx == 1 or True) and all(v in values for v in lst) and \
                len(set(lst)) == len(lst) and mn <= len(lst) <= mx
            if isinstance(d, list) and mx == 1 and len(lst) != 1:
                ok = False
            if not ok:
                invalid("option_default", "the default does not fit the option", id=iid, path=path + "/default")
                od["_default_bad"] = True
    elif t == "number":
        lo, hi = od.get("minimum"), od.get("maximum")
        integer = od.get("integer", False)
        range_bad = (lo is not None and hi is not None and lo > hi) or \
            (integer and lo is not None and hi is not None and math.floor(hi) < math.ceil(lo))
        if range_bad:
            invalid("number_range", "the range allows no value", id=iid, path=path)
        if "default" in od:
            d = od["default"]
            if not range_bad and not _number_ok(d, od):
                invalid("option_default", "the default does not fit the option", id=iid, path=path + "/default")
                od["_default_bad"] = True
        else:
            implicit = lo if lo is not None else 0
            if not range_bad and not _number_ok(implicit, od):
                invalid("option_default", "the implicit default does not fit; declare one", id=iid, path=path)
    elif t == "text":
        if "default" in od and od.get("max_length") is not None and len(od["default"]) > od["max_length"]:
            invalid("option_default", "the default is too long", id=iid, path=path + "/default")
            od["_default_bad"] = True


def _number_ok(v, od):
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    lo, hi = od.get("minimum"), od.get("maximum")
    if lo is not None and v < lo:
        return False
    if hi is not None and v > hi:
        return False
    if od.get("integer") and not float(v).is_integer():
        return False
    return True


def _reads_state_root(s):
    """Whether a template or expression reads or writes the `state` root (`state.<key>`), as opposed to calling a State
    host function, whose path argument is a string (§13: a call of `state_label`, `state_rank` or
    `state_instructions` is not a use). A call of `state_locked` or `state_unlocked_keys` reads state and is a use
    (revision 18)."""
    import re
    # drop string literals so 'state.reach.river' inside a call does not count
    bare = re.sub(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"", "''", s)
    if re.search(r"(?<![A-Za-z0-9_.])state_(?:locked|unlocked_keys)\s*\(", bare):
        return True
    return re.search(r"(?<![A-Za-z0-9_.])state\s*[.\[]", bare) is not None


def _derive_profiles(P):
    """Preset §13: the profiles a preset uses (a used profile brings the ones it builds on)."""
    raw = P.raw
    used = {"core"}
    logic_used = state_used = False
    req_state = (raw.get("requires") or {}).get("state")
    # revision 16: `requires.state` above S0 counts, and the object form always does; so do a non-empty `uses` or
    # `migrations` (`state_version` alone does not)
    if req_state in ("S1", "S2") or isinstance(req_state, dict):
        state_used = True
    if raw.get("captures") or raw.get("uses") or raw.get("migrations"):
        state_used = True
    for v in raw.get("variables") or []:
        if v.get("scope") == "chat":
            state_used = True
    for bd in P.blocks:
        if bd.evaluate != "normal":
            logic_used = True
        srcs = [bd.content_src, bd.when_src]
        for s in srcs:
            if not s:
                continue
            if any(w in s for w in ("#set", "#each")):
                if "#set turn." in s or "#each" in s:
                    logic_used = True
            for fn in ("random(", "weighted(", "randint(", "roll("):
                if fn in s:
                    logic_used = True
            if "pick(" in s:
                state_used = True
            if "chat." in s or "chat[" in s or _reads_state_root(s):
                state_used = True
    for od in P.options:
        if od.get("when") and "chat" in od["when"]:
            state_used = True
    for cd in P.captures:
        if cd.when_src and ("chat" in cd.when_src or _reads_state_root(cd.when_src)):
            state_used = True
    for td in P.transforms:
        for s in (td.when_src, td.find_src, td.replace_src):
            if s and ("chat." in s or _reads_state_root(s)):
                state_used = True
    if raw.get("transforms"):
        used.add("transforms")
    if state_used:
        used.update({"state", "logic"})
    if logic_used:
        used.add("logic")
    return used


# ---------------------------------------------------------------- options (§4, §8.1 step 1)


def option_default(od):
    t = od.get("type")
    if t == "toggle":
        d = od.get("default", False)
        return bool(d) if not od.get("_default_bad") else False
    if t == "text":
        return od.get("default", "") if not od.get("_default_bad") else ""
    if t == "number":
        if "default" in od and not od.get("_default_bad"):
            return od["default"]
        return od.get("minimum") if od.get("minimum") is not None else 0
    if t == "choice":
        mn = od.get("min", 1)
        mx = _choice_max(od)
        values = [c["value"] for c in od.get("choices", [])]
        if "default" in od and not od.get("_default_bad"):
            d = od["default"]
            lst = d if isinstance(d, list) else [d]
        else:
            lst = values[:mn]
        lst = [v for v in values if v in lst]
        if mx == 1:
            return lst[0] if lst else None
        return lst
    return None


def validate_selection(od, sel):
    """None if a stored selection is valid (§4.2), else the reason."""
    t = od.get("type")
    if t == "toggle":
        return None if isinstance(sel, bool) else "type"
    if t == "text":
        if not isinstance(sel, str):
            return "type"
        if od.get("max_length") is not None and len(sel) > od["max_length"]:
            return "range"
        return None
    if t == "number":
        if not isinstance(sel, (int, float)) or isinstance(sel, bool):
            return "type"
        return None if _number_ok(sel, od) else "range"
    if t == "choice":
        mn = od.get("min", 1)
        mx = _choice_max(od)
        values = [c["value"] for c in od.get("choices", [])]
        if mx == 1:
            if sel is None:
                return None if mn == 0 else "count"
            if isinstance(sel, list) or not isinstance(sel, str):
                return "type"
            return None if sel in values else "unknown"
        if not isinstance(sel, list) or not all(isinstance(x, str) for x in sel):
            return "type"
        if len(set(sel)) != len(sel):
            return "duplicate"
        if any(x not in values for x in sel):
            return "unknown"
        if not (mn <= len(sel) <= mx):
            return "count"
        return None
    return "type"


def resolve_options(P, selections, diags, evaluator_roots=None):
    """Effective option values (§4.1–§4.4), in dependency order. Returns {id: value} and info per option."""
    values = {}
    info = {}
    pending = [od for od in P.options if od["_valid"]]
    order = []
    done = set()
    # dependency order: options whose `when` reads only resolved options first
    while pending:
        progressed = False
        for od in list(pending):
            reads = set()
            if od.get("_when") is not None:
                for n in _walk_nodes(od["_when"]):
                    if n.k == "chain" and n.a == "opt" and n.b and n.b[0][0] == "m":
                        reads.add(n.b[0][1])
            if od.get("_cycle") or all(r in done or r not in P.option_by_id or r == od["id"] for r in reads):
                order.append(od)
                done.add(od["id"])
                pending.remove(od)
                progressed = True
        if not progressed:
            order.extend(pending)
            break
    for od in order:
        oid = od["id"]
        active = True
        if od.get("_cycle") or od.get("_when_invalid"):
            active = False
        elif od.get("_when") is not None:
            ev = Evaluator({"opt": dict(values)}, record_reads=False)
            ev.unit = Unit("option", oid, "when", od["when"], od["_path"] + "/when")
            try:
                active = truthy(ev.eval(od["_when"]))
            except Limit:
                active = False
            for d in ev.diags:
                diags.append(diag(d["code"], d["level"], d["message"], id=oid, path=od["_path"] + "/when",
                                  src=od["when"], index=d["pos_index"], data=d.get("data")))
        if not active:
            values[oid] = False if od.get("type") == "toggle" else None
            info[oid] = {"decl": od, "value": values[oid], "active": False}
            continue
        if oid in selections:
            sel = selections[oid]
            reason = validate_selection(od, sel)
            if reason:
                diags.append(diag("option.invalid_selection", "warning", "invalid stored selection: %s" % reason,
                                  id=oid, path=od["_path"], data={"reason": reason}))
                v = option_default(od)
            else:
                v = sel
                if od.get("type") == "choice" and isinstance(sel, list):
                    vals = [c["value"] for c in od.get("choices", [])]
                    v = [x for x in vals if x in sel]
        else:
            v = option_default(od)
        values[oid] = deep_copy(v)
        info[oid] = {"decl": od, "value": values[oid], "active": True}
    # effective values listed in declaration order (declared options, then block toggles)
    ordered = {}
    for od in P.options:
        if od["_valid"] and od["id"] in values and od["id"] not in ordered:
            ordered[od["id"]] = values[od["id"]]
    return ordered, info


# ---------------------------------------------------------------- assembly


class Assembly:
    """The result of one assembly, with the members of Trace 0.3 `assembly` plus what the commit needs."""
    pass


def _clock_root(clock):
    if not clock:
        return {"date": None, "time": None, "weekday": None, "zone": None}
    from zoneinfo import ZoneInfo
    inst = datetime.fromisoformat(clock["instant"].replace("Z", "+00:00"))
    local = inst.astimezone(ZoneInfo(clock["zone"]))
    return {"date": local.strftime("%Y-%m-%d"), "time": local.strftime("%H:%M"),
            "weekday": local.strftime("%A"), "zone": clock["zone"]}


def resolve_target(inp):
    """(target id or None, index of the target in history or None) per Preset §8.2."""
    gen = inp.get("gen") or {}
    gtype = gen.get("type", "normal")
    hist = inp.get("history") or []
    if gtype not in ("regenerate", "swipe", "continue"):
        return None, None
    t = gen.get("target")
    if t is not None:
        for i, m in enumerate(hist):
            if m.get("id") == t:
                return t, i
        return None, None
    if hist and _msg_role(hist[-1]) == "assistant":
        return hist[-1].get("id"), len(hist) - 1
    return None, None


def _msg_role(m):
    return m.get("role", "user")


def msg_content(m):
    if "swipes" in m:
        i = m.get("active", 0)
        sw = m["swipes"][i] if 0 <= i < len(m["swipes"]) else {}
        return sw.get("content", "")
    return m.get("content", "")


def msg_raw(m):
    if "swipes" in m:
        i = m.get("active", 0)
        sw = m["swipes"][i] if 0 <= i < len(m["swipes"]) else {}
        return sw.get("raw", sw.get("content", ""))
    return m.get("raw", m.get("content", ""))


class _Msg:
    __slots__ = ("role", "content", "origin", "block", "hist", "dialogue", "depth", "tier", "order", "doc",
                 "lore_refs")

    def __init__(self, role, content, origin, block=None):
        self.role = role
        self.content = content
        self.origin = origin
        self.block = block
        self.hist = None
        self.dialogue = None
        self.lore_refs = None


def assemble(P, inp):
    """Preset §8.1 for one generation. Returns an Assembly (see the attributes set at the end)."""
    A = Assembly()
    A.diagnostics = []
    diags = A.diagnostics
    raw = P.raw
    engine = inp.get("engine") or {}
    state_level = engine.get("state_level", "S2")
    allow_overrides = engine.get("allow_overrides", True) is not False
    card = dict(inp.get("card") or {})
    # revision 17 (6.4): the text members of the `card` root are trimmed before name substitution, as SillyTavern
    # does; not the depth prompt (6.2: whitespace is text), the persona's description, examples or lore text
    for f_ in ("description", "personality", "scenario", "system_prompt", "post_history_instructions"):
        if isinstance(card.get(f_), str):
            card[f_] = js_trim(card[f_])
    persona = inp.get("persona") or {}
    names = {"char": card.get("name", ""), "user": persona.get("name", "")}
    gen = inp.get("gen") or {}
    gtype = gen.get("type", "normal")
    gen_group = bool(gen.get("group", False))
    seed = parse_seed(inp.get("seed"))
    model = inp.get("model") or {}
    lore_in = inp.get("lore") or {}
    joiner = lore_in.get("joiner", "\n")

    # ---- step 1: options
    opts, opt_info = resolve_options(P, inp.get("options") or {}, diags)
    A.options = opts

    # ---- step 2: state snapshot (§9.6, §8.2)
    history_all = inp.get("history") or []
    target_id, target_idx = resolve_target(inp)
    A.target = target_id
    hist = history_all[:target_idx] if target_idx is not None else list(history_all)
    # revision 16: the state is MORS State's (§9.6, State §8.1): the binding (the preset and the case's books), the
    # chat start and the history's commits, replayed by writer
    from .presetstate import Host
    H = Host(P, inp, case_dir=inp.get("_case_dir"))
    A.host = H
    for d in H.load_diags + H.bind_diags:
        diags.append(sdiag(d))
    is_cont = gtype == "continue" and target_idx is not None
    upto = len(hist)
    rctx = chatstate.Ctx()
    snap_st = H.snapshot(upto, cont_target=target_idx if is_cont else None, ctx=rctx)
    for d in rctx.diags:
        diags.append(sdiag(d))
    base_st = H.derive(upto) if is_cont else snap_st.copy()  # the message's baseline: the base of max_step (§5.4)
    prefix_sts = [H.derive(i + 1) for i in range(len(hist))]
    partial_st = H.derive(target_idx + 1) if is_cont else None
    A.start_state = H.view(H.start_state())
    A.prefix_states = [H.view(x) for x in prefix_sts]
    A.snapshot = H.view(snap_st)
    A.snapshot_st = snap_st
    A.base_st = base_st
    A.history_used = hist
    A.target_idx = target_idx
    snap = A.snapshot
    turn_vars = {name: deep_copy(v.get("default")) for name, v in P.turn_vars.items()}

    # ---- lore entries per slot (§6.3)
    def lore_entries(lst):
        out = []
        for e in lst or []:
            out.append({"id": e["id"], "binding": e.get("binding", "input"), "content": e.get("content", ""),
                        "order": e.get("order", 100), "depth": e.get("depth", 0), "role": e.get("role", "system")})
        return out

    anchors_in = {k: lore_entries(v) for k, v in (lore_in.get("anchors") or {}).items()}
    named_in = {k: lore_entries(v) for k, v in (lore_in.get("named") or {}).items()}
    at_depth_in = lore_entries(lore_in.get("at_depth"))
    valid_lore_blocks = [bd for bd in P.blocks if bd.valid and bd.source_from == "lore"]
    placed_anchors = {bd.source.get("anchor") for bd in valid_lore_blocks if bd.source.get("anchor") != "named"}
    placed_outlets = {bd.source.get("outlet") for bd in valid_lore_blocks if bd.source.get("anchor") == "named"}
    note_text = inp.get("author_note")
    note_in = note_text is not None

    # slot -> list of entries (after fallback), with drops
    slot_entries = {}
    dropped_entries = []
    fallback_slot = None
    for t in ("after_character", "before_character"):
        if t in placed_anchors:
            fallback_slot = t
            break
    for a in ORDINARY:
        es = anchors_in.get(a) or []
        if a in placed_anchors:
            slot_entries.setdefault(a, []).extend(es)
    for a in ORDINARY:
        es = anchors_in.get(a) or []
        if a in placed_anchors or not es:
            continue
        diags.append(diag("lore.unbound_anchor", "warning", "anchor %s is not placed" % a,
                          data={"slot": a, "fallback": fallback_slot}))
        if fallback_slot:
            slot_entries.setdefault(fallback_slot, []).extend(es)
        else:
            dropped_entries.extend(es)
    for outlet in sorted(named_in):
        es = named_in[outlet]
        if outlet in placed_outlets:
            slot_entries["named:" + outlet] = es
        elif es:
            dropped_entries.extend(es)
            diags.append(diag("lore.unbound_anchor", "warning", "outlet %s is not placed" % outlet,
                              data={"slot": "named:" + outlet, "fallback": None}))
    for a in AN_SLOTS:
        es = anchors_in.get(a) or []
        if not note_in:
            dropped_entries.extend(es)
            continue
        slot_entries[a] = es
    for a in APPEND_SLOTS:
        slot_entries[a] = anchors_in.get(a) or []
    A.dropped_lore = dropped_entries

    # ---- roots for templates
    card_fields = {}
    for f in ("description", "personality", "scenario"):
        card_fields[f] = substitute_names(card.get(f, ""), names)

    history_root = {
        "count": len(hist),
        "user_count": sum(1 for m in hist if _msg_role(m) == "user"),
        "assistant_count": sum(1 for m in hist if _msg_role(m) == "assistant"),
        "last_user": next((msg_content(m) for m in reversed(hist) if _msg_role(m) == "user"), None),
        "last_assistant": next((msg_content(m) for m in reversed(hist) if _msg_role(m) == "assistant"), None),
    }
    group_in = inp.get("group") or {}
    # §8.1 step 3 and §9.3: the lore part, staged before any block runs; block content reads the snapshot (for a
    # continue, the target's baseline), then the lore part (then, for a continue, the target's template part, picks
    # and manual commits), then the template writes staged so far; block `when` reads the snapshot
    work_st = base_st.copy()
    lctx = chatstate.Ctx(making=True)
    A.lore_part = H.stage_lore(H.lore_refs(lore_in), work_st, base_st, lctx)
    for d in lctx.diags:
        diags.append(sdiag(d))
    if is_cont and not H.s0:
        tm_ = H.chat.msgs[target_idx]
        sw_ = chatstate.Chat.active(tm_)
        c_ = sw_.get("commit") or {}
        scratch = chatstate.Ctx()
        H.chat.replay_one_by_one(work_st, c_.get("template"), "preset", P.state_doc, base_st, scratch, "", tm_["id"])
        for k_, v_ in (c_.get("picks") or {}).items():
            work_st.picks[k_] = deep_copy(v_)
        H.chat.apply_message_manuals(work_st, tm_, scratch)
    working_chat, working_state = H.roots(work_st)
    picks_map = deep_copy(work_st.picks)
    host_fns = H.chat.host_fns(P.state_doc, lambda: work_st.locked)
    roots = {
        "opt": opts, "turn": turn_vars, "chat": working_chat, "state": working_state, "global": inp.get("global") or {},
        "char": names["char"], "user": names["user"],
        "card": None,  # filled after the append slots
        "persona": {"name": persona.get("name"), "description": substitute_names(persona.get("description", ""),
                                                                                  names),
                    "pronouns": persona.get("pronouns")},
        "gen": {"type": gtype, "group": gen_group, "speaker": gen.get("speaker", names["char"])},
        "model": {"id": model.get("id"), "context": model.get("context"), "prefill": model.get("prefill", False),
                  "system_role": model.get("system_role", True), "reasoning": model.get("reasoning", False)},
        "history": history_root,
        "time": _clock_root(inp.get("clock")),
        "group": {"members": group_in.get("members", []), "active": group_in.get("active", [])},
    }
    ev = Evaluator(roots, seed=seed, state_level=state_level, picks=picks_map, chat_types=P.chat_vars,
                   turn_types={k: v.get("type", "any") for k, v in P.turn_vars.items()}, options=opt_info)
    ev.host_fns = host_fns
    staged_ns = {}  # (namespace, name) -> its value after the last write (State §5.2: conformed)
    wctx = chatstate.Ctx(making=True)
    s0_tried = []

    def host_write(ev_, root, keys, v, pos, text):
        """§9.2, §9.3: a `#set`, conformed to its declaration and staged with the snapshot as its base; a write that
        does not fit is refused (`logic.type`, State §5.3). Returns whether the write was made."""
        if root == "turn":
            name = keys[0]
            cur = turn_vars.get(name)
            try:
                newv = chatstate._set_in(cur, keys[1:], v) if len(keys) > 1 else v
            except chatstate.OpError:
                ev_.type_warn(pos, "a non-map is in the way of %s" % text, "path")
                return False
            decl = P.turn_vars.get(name)
            if decl is not None and decl.get("type", "any") != "any":
                try:
                    newv = chatstate.conform(newv, {"type": decl["type"]})
                except chatstate.OpError as e:
                    ev_.type_warn(pos, "%s is declared %s" % (text, decl["type"]), e.reason)
                    return False
            turn_vars[name] = newv
            ev_.check_built(newv)
            return True
        blk = ev_.unit.owner_id if ev_.unit is not None else None
        if H.s0:
            # §9.6 (State §8.2): at S0 writes are ignored, once per block that tried
            if blk not in s0_tried:
                s0_tried.append(blk)
                diags.append(diag("state.unsupported", "warning", "S0: writes are ignored", id=blk))
            return False
        ns, name, rest = ("chat", keys[0], keys[1:]) if root == "chat" else (keys[0], keys[1], keys[2:])
        var = chatstate.var_text(ns, name) + "".join("." + k for k in rest)
        try:
            r = H.chat.apply_op(work_st, {"op": "set", "var": var, "value": deep_copy(v)}, "preset", P.state_doc,
                                base_st, wctx, blk)
        except chatstate.OpError as e:
            if e.reason == "denied":
                # a template write's denial is a run-time problem of its block (Preset §7.8, §14): the block's id, at
                # the target (not a bind diagnostic, so not the namespace key of State §14)
                ev_.diag("state.denied", pos, "%s does not allow the writer preset" % var,
                         {"var": var, "writer": "preset"})
            else:
                ev_.type_warn(pos, "%s: the write does not fit (%s)" % (text, e.reason), e.reason)
            return False
        if r in ("applied", "skipped"):
            # a write that a lock skips is a write of the assembly; the staged value stays (§9.3, State §5.2 step 2)
            staged_ns[(ns, name)] = work_st.ns[ns][name]
            ev_.check_built(work_st.ns[ns][name])
        return True

    ev.host_write = host_write

    # ---- prompt transforms on lore entries (§6.3, §10)
    A.transform_records = []
    A.transform_reads_by_target = []  # (target key, [reads]) in target order
    when_false = {}
    ran_somewhere = {}
    tx_prompt = [td for td in P.transforms if td.valid and "prompt" in td.effects]
    def run_prompt_transforms(text, input_kind, distance, on, tstate, removed_ok=True):
        """Prompt transforms on one target; returns the new text. `tstate` is the State state they read (§10.3)."""
        tchat_, tstate_ = H.roots(tstate.copy())
        troots = {"opt": opts, "chat": tchat_, "state": tstate_, "global": roots["global"], "char": names["char"],
                  "user": names["user"]}
        tev = Evaluator(troots, seed=seed, state_level=state_level, options=opt_info)
        tev.host_fns = host_fns
        recs = []
        for td in tx_prompt:
            if not td.applies("prompt", input_kind, distance):
                continue
            path = "/transforms/%d" % td.idx
            if td.when is not None:
                tev.unit = Unit("transform", td.id, "when", td.when_src, path + "/when", "prompt", on)
                try:
                    ok = truthy(tev.eval(td.when))
                except Limit as lim:
                    diags.append(diag("logic.limit", "error", "limit", id=td.id, path=path + "/when",
                                      data={"limit": lim.name}))
                    ok = False
                if not ok:
                    when_false.setdefault(td.id, (td.idx, []))[1].append(on)
                    continue
            ran_somewhere.setdefault(td.id, td.idx)
            fvals, rvals = [], []
            try:
                # 7.8: `size` also bounds the text of each transform tag
                tev.unit = Unit("transform", td.id, "find", td.find_src, path + "/find", "prompt", on)
                for p in td.find_parts:
                    if p[0] == "tag":
                        fvals.append(tev.check_size(tev.eval(p[1])))
                if transforms.find_only_tags(td.find_parts) and all(logic.output_text(v) == "" for v in fvals):
                    continue
                tev.unit = Unit("transform", td.id, "replace", td.replace_src, path + "/replace", "prompt", on)
                for p in td.replace_parts:
                    if p[0] == "expr":
                        rvals.append(tev.check_size(tev.eval(p[1])))
            except Limit as lim:
                diags.append(diag("logic.limit", "error", "limit", id=td.id, data={"limit": lim.name}))
                recs.append({"transform": td.id, "effect": "prompt", "input": input_kind, "on": on,
                             "result": "skipped", "reason": "limit"})
                continue
            try:
                new, n = transforms.run_transform(td, text, fvals, rvals, names)
            except TimeoutError:
                diags.append(diag("transform.timeout", "warning", "transform ran over its time budget", id=td.id,
                                  path=path + "/find"))
                recs.append({"transform": td.id, "effect": "prompt", "input": input_kind, "on": on,
                             "result": "skipped", "reason": "timeout"})
                continue
            except Exception:
                diags.append(diag("transform.error", "warning", "transform could not run", id=td.id,
                                  path=path + "/find"))
                recs.append({"transform": td.id, "effect": "prompt", "input": input_kind, "on": on,
                             "result": "skipped", "reason": "error"})
                continue
            if n:
                recs.append({"transform": td.id, "effect": "prompt", "input": input_kind, "on": on,
                             "result": "matched", "matches": n})
                text = new
        for d in tev.diags:
            u = d["unit"]
            diags.append(diag(d["code"], d["level"], d["message"], id=u.owner_id, path=u.path, src=u.src,
                              index=d["pos_index"], data=d.get("data")))
        return text, recs, tev.reads

    lore_text_of = {}  # (binding, id) -> text after substitution + transforms
    lore_order_keys = []
    slot_seq = []
    for a in LORE_ANCHORS:
        if a == "named":
            for outlet in sorted(named_in):
                slot_seq.append("named:" + outlet)
        else:
            slot_seq.append(a)
    slot_seq += list(APPEND_SLOTS)
    for sk in slot_seq:
        for e in slot_entries.get(sk, []):
            lore_order_keys.append((sk, e))
    for e in at_depth_in:
        lore_order_keys.append(("at_depth", e))
    for sk, e in lore_order_keys:
        ref = {"binding": e["binding"], "entry": e["id"]}
        text = substitute_names(e["content"], names)
        text, recs, reads = run_prompt_transforms(text, "lore", None, {"lore": ref}, snap_st)
        lore_text_of[(e["binding"], e["id"])] = text
        A.transform_records.extend(recs)
        A.transform_reads_by_target.append((("lore", e["binding"], e["id"]), reads, False))
    A.lore_text_of = lore_text_of

    def slot_text(sk):
        parts = []
        refs = []
        for e in slot_entries.get(sk, []):
            t = lore_text_of[(e["binding"], e["id"])]
            if t == "":
                continue
            parts.append(t)
            refs.append({"binding": e["binding"], "entry": e["id"]})
        return joiner.join(parts), refs

    # append slots into the card fields (§6.3)
    append_refs = {}
    for field, sk in (("personality", "personality_append"), ("scenario", "scenario_append")):
        t, refs = slot_text(sk)
        append_refs[field] = refs if not is_blank(t) else []
        if is_blank(t):
            continue
        if is_blank(card_fields[field]):
            card_fields[field] = t
        else:
            card_fields[field] = card_fields[field] + "\n\n" + t
    # the card's own prompts (§7.3, revision 14): name-substituted, `{{original}}` left as written; "" when the
    # host has turned overrides off (§5.3)
    def card_prompt(field):
        v = card.get(field)
        return substitute_names(v, names) if allow_overrides and isinstance(v, str) else ""
    roots["card"] = {"name": card.get("name"), "description": card_fields["description"],
                     "personality": card_fields["personality"], "scenario": card_fields["scenario"],
                     "system_prompt": card_prompt("system_prompt"),
                     "post_history": card_prompt("post_history_instructions"),
                     "tags": card.get("tags", [])}

    # ---- history messages (§6.2) with prompt transforms
    hist_msgs = []
    n_hist = len(hist)
    for i, m in enumerate(hist):
        if m.get("hidden"):
            continue
        role = _msg_role(m)
        prole = role if role in ("user", "assistant") else "system"
        distance = n_hist - 1 - i
        content = msg_content(m)
        on = {"message": m["id"]}
        if "swipes" in m:
            on["swipe"] = m.get("active", 0)
        tchat = prefix_sts[i] if state_level == "S2" else snap_st
        if prole in ("user", "assistant"):
            content, recs, reads = run_prompt_transforms(content, role, distance, on, tchat)
        else:
            recs, reads = [], []
        hm = {"id": m["id"], "role": prole, "content": content, "name": m.get("name"), "records": recs,
              "reads": reads, "on": on, "swipe": on.get("swipe")}
        hist_msgs.append(hm)
    # continue partial text (§8.2)
    partial = None
    if gtype == "continue" and target_idx is not None:
        tm = history_all[target_idx]
        content = msg_content(tm)
        on = {"message": tm["id"]}
        content, recs, reads = run_prompt_transforms(content, "assistant", 0, on,
                                                     partial_st if state_level == "S2" else snap_st)
        partial = {"id": tm["id"], "content": content, "name": tm.get("name"), "records": recs, "reads": reads,
                   "on": on}

    # ---- step 4: which blocks run (§5.1)
    A.blocks = []
    brec = {}
    when_reads = []
    for bd in P.blocks:
        r = {"id": bd.id, "ran": False, "reason": None}
        if not bd.valid:
            r["reason"] = "invalid"
        elif bd.on is not None and gtype not in bd.on:
            r["reason"] = "generation_type"
        elif bd.toggle is not None and not opts.get(bd.id, False):
            r["reason"] = "toggle_off"
        elif bd.when is not None:
            wroots = dict(roots)
            wroots["chat"], wroots["state"] = H.roots(snap_st.copy())
            wev = Evaluator(wroots, seed=seed, state_level=state_level, options=opt_info)
            wev.host_fns = host_fns
            wev.unit = Unit("block", bd.id, "when", bd.when_src, "/blocks/%d/when" % bd.idx)
            try:
                ok = truthy(wev.eval(bd.when))
            except Limit as lim:
                diags.append(diag("logic.limit", "error", "limit", id=bd.id, path="/blocks/%d/when" % bd.idx,
                                  data={"limit": lim.name}))
                ok = False
            when_reads.extend(wev.reads)
            for d in wev.diags:
                diags.append(diag(d["code"], d["level"], d["message"], id=bd.id, path="/blocks/%d/when" % bd.idx,
                                  src=bd.when_src, index=d["pos_index"], data=d.get("data")))
            if not ok:
                r["reason"] = "when_false"
            else:
                r["ran"] = True
        else:
            r["ran"] = True
        A.blocks.append(r)
        brec[bd.idx] = r

    # ---- step 5: evaluate running blocks (§8.1 step 5)
    out_msgs = {}  # block idx -> list of _Msg (for sequence/depth); history handled separately
    examples_units = []  # (dialogue index, [messages])
    examples_block = None
    history_block = None
    phases = {"early": 0, "normal": 1, "late": 2}
    running = [bd for bd in P.blocks if brec[bd.idx]["ran"]]
    running.sort(key=lambda b: (phases.get(b.evaluate, 1), b.idx))
    card_override = {"card.system_prompt": card.get("system_prompt"),
                     "card.post_history": card.get("post_history_instructions")}

    def source_text(bd):
        """(text, lore refs or None, extra) for a block's source (§6)."""
        s = bd.source
        f = s.get("from")
        if f in ("card.description", "card.personality", "card.scenario"):
            field = f.split(".")[1]
            refs = append_refs.get(field) if field in append_refs else None
            return card_fields[field], refs
        if f == "persona.description":
            return roots["persona"]["description"] or "", None
        if f == "memory":
            return inp.get("memory") or "", None
        if f == "author_note":
            if not note_in:
                return "", None
            parts, refs = [], []
            top_placed = "author_note_top" in placed_anchors
            bot_placed = "author_note_bottom" in placed_anchors
            if not top_placed:
                t, r = slot_text("author_note_top")
                if not is_blank(t):
                    parts.append(t)
                    refs += r
            if not is_blank(note_text or ""):
                parts.append(note_text)
            if not bot_placed:
                t, r = slot_text("author_note_bottom")
                if not is_blank(t):
                    parts.append(t)
                    refs += r
            return "\n".join(parts), refs
        if f == "lore":
            a = s.get("anchor")
            sk = "named:" + s.get("outlet", "") if a == "named" else a
            return slot_text(sk)
        if f == "channel":
            chans = inp.get("channels") or {}
            if s.get("name") not in chans:
                diags.append(diag("source.unknown_channel", "info", "unknown channel %s" % s.get("name"), id=bd.id))
                return "", None
            return chans.get(s.get("name")) or "", None
        return "", None

    def example_messages(bd):
        s = bd.source
        sep = s.get("separator")
        mode = s.get("names", "group")
        units = []
        for di, dlg in enumerate(card.get("examples") or []):
            msgs = []
            if sep:
                msgs.append(_Msg("system", sep, {"examples": bd.id, "dialogue": di, "separator": True}, bd.idx))
            for mi, em in enumerate(dlg):
                text = substitute_names(em.get("content", ""), names)
                role = em.get("role", "user")
                if role in ("user", "assistant") and (mode == "always" or (mode == "group" and gen_group)):
                    text = (names["user"] if role == "user" else names["char"]) + ": " + text
                prole = role if role in ("user", "assistant") else "system"
                msgs.append(_Msg(prole, text, {"examples": bd.id, "dialogue": di, "message": mi}, bd.idx))
            units.append((di, msgs))
        return units

    snapshots = {}
    for bd in running:
        r = brec[bd.idx]
        r["phase"] = bd.evaluate
        f = bd.source_from
        role = bd.role
        if f == "history":
            history_block = bd
            out_msgs[bd.idx] = None
            continue
        snap_turn, snap_chat = deep_copy(turn_vars), deep_copy(working_chat)
        snap_picks, snap_sp, snap_sc = deep_copy(picks_map), deep_copy(ev.staged_picks), deep_copy(ev.staged_chat)
        snap_work, snap_staged_ns = work_st.copy(), dict(staged_ns)
        n_writes, n_picks = len(ev.writes), len(ev.pick_records)
        n_ev_diags = len(ev.diags)
        try:
            msgs, reason = _eval_block(bd, ev, source_text, example_messages, card_override, allow_overrides,
                                       names, role)
        except Limit as lim:
            diags.append(diag("logic.limit", "error", "limit exceeded", id=bd.id, path="/blocks/%d/content" % bd.idx,
                              data={"limit": lim.name}))
            turn_vars.clear()
            turn_vars.update(snap_turn)
            working_chat.clear()
            working_chat.update(snap_chat)
            picks_map.clear()
            picks_map.update(snap_picks)
            ev.staged_picks = snap_sp
            ev.staged_chat = snap_sc
            for k_ in list(work_st.ns):
                if k_ != "chat" and k_ in snap_work.ns:
                    work_st.ns[k_].clear()
                    work_st.ns[k_].update(snap_work.ns[k_])
            work_st.locked = snap_work.locked
            staged_ns.clear()
            staged_ns.update(snap_staged_ns)
            del ev.writes[n_writes:]
            del ev.pick_records[n_picks:]
            msgs, reason = [], "limit"
        # run-time problems of the block's content and of its wrapper (§7.8, §14): a template write refused by its
        # type (`logic.type`, §9.2) or by its target's owner (`state.denied`, §9.3), each with the block's id
        for d in ev.diags[n_ev_diags:]:
            u = d.get("unit")
            data = dict(d.get("data") or {})
            did = data.pop("_id", None)
            diags.append(diag(d["code"], d["level"], d["message"],
                              id=did if did is not None else (u.owner_id if u is not None else bd.id),
                              path=u.path if u is not None else "/blocks/%d/content" % bd.idx,
                              src=u.src if u is not None else bd.content_src, index=d["pos_index"], data=data))
        if f == "examples" and isinstance(msgs, tuple):
            examples_block = bd
            examples_units = msgs[0]
            msgs = []
            reason = None if examples_units else reason
        r["reason"] = reason
        out_msgs[bd.idx] = msgs
    A.reads_content = list(ev.reads)
    A.when_reads = when_reads

    # ---- step 6: layout (§5.4) and step 7: budget (§8.3)
    def placement_of(bd):
        p = bd.placement
        if "by" in p:
            if bd.switch_ok:
                v = opts.get(p["by"])
                case = (p.get("cases") or {}).get(v) if v is not None else None
                if case is not None:
                    return case
            return p.get("default") or {"position": "sequence"}
        return p

    depth_items = []  # (depth, tier, order, doc, _Msg)
    for bd in running:
        r = brec[bd.idx]
        pl = placement_of(bd)
        if bd.source_from == "history":
            r["placement"] = {"position": "sequence"}
            continue
        if pl.get("position") == "depth":
            r["placement"] = {"position": "depth", "depth": pl.get("depth", 0), "order": pl.get("order", 100)}
            for m in out_msgs.get(bd.idx) or []:
                if pl.get("role"):
                    m.role = pl["role"]
                depth_items.append((pl.get("depth", 0), 0, pl.get("order", 100), bd.idx, m))
        else:
            r["placement"] = {"position": "sequence"}
    dp = card.get("depth_prompt")
    if dp:
        t = substitute_names(dp.get("prompt", ""), names)
        if t != "":
            depth_items.append((dp.get("depth", 0), 1, dp.get("order", 100), 0,
                                _Msg(dp.get("role", "system"), t, {"depth_prompt": True})))
    for li, e in enumerate(at_depth_in):
        t = lore_text_of[(e["binding"], e["id"])]
        if t == "":
            continue
        m = _Msg(e.get("role", "system"), t, {"lore": {"binding": e["binding"], "entry": e["id"]}})
        depth_items.append((e.get("depth", 0), 2, e.get("order", 100), li, m))

    valid_history = next((bd for bd in P.blocks if bd.valid and bd.source_from == "history"), None)
    budget_in = inp.get("budget") or {}
    limit = budget_in.get("limit_tokens")
    bcfg = raw.get("budget") or {}
    keep_min = (bcfg.get("history") or {}).get("keep_min_messages", 2)
    trim_order = bcfg.get("trim_order", ["history", "examples"])
    removed_hist = 0
    removed_examples = []
    removal_log = []  # "history" / dialogue index, in removal order
    hist_name_mode = (history_block.source or {}).get("names", "group") if history_block else "group"

    def hist_out():
        out = []
        for hm in hist_msgs[removed_hist:]:
            text = hm["content"]
            if hm["role"] in ("user", "assistant") and (hist_name_mode == "always" or
                                                        (hist_name_mode == "group" and gen_group)):
                nm = hm["name"] or (names["user"] if hm["role"] == "user" else names["char"])
                text = nm + ": " + text
            origin = {"history": hm["id"]}
            if hm.get("swipe") is not None:
                origin["swipe"] = hm["swipe"]
            msg = _Msg(hm["role"], text, origin, history_block.idx if history_block else None)
            msg.hist = hm["id"]
            out.append(msg)
        return out

    def layout():
        """Preset §5.4: sequence blocks in document order; depth insertions (depth, tier, order, doc, message)
        sorted deepest first, then by order, then preset blocks / depth prompt / lore, then document order."""
        seq = []
        hmsgs = hist_out() if history_block is not None else []
        n_h = len(hmsgs)
        for bd in P.blocks:
            if bd.idx in out_msgs or (bd.valid and bd.source_from == "history"):
                if bd.source_from == "history" and bd.valid:
                    if history_block is not None and bd is history_block:
                        # interleave depth insertions
                        for p in range(n_h + 1):
                            here = [x for x in depth_items if max(n_h - x[0], 0) == p]
                            here.sort(key=lambda x: (-x[0], x[2], x[1], x[3]))
                            seq.extend(x[4] for x in here)
                            if p < n_h:
                                seq.append(hmsgs[p])
                    elif valid_history is not None and bd is valid_history:
                        run = sorted(depth_items, key=lambda x: (-x[0], x[2], x[1], x[3]))
                        seq.extend(x[4] for x in run)
                    continue
                if brec[bd.idx].get("placement", {}).get("position") == "depth":
                    continue
                if bd is examples_block:
                    for di, msgs in examples_units:
                        if di in removed_examples:
                            continue
                        seq.extend(msgs)
                    continue
                seq.extend(out_msgs.get(bd.idx) or [])
        if valid_history is None and depth_items:
            run = [x[4] for x in sorted(depth_items, key=lambda x: (-x[0], x[2], x[1], x[3]))]
            j = len(seq)
            while j > 0 and seq[j - 1].role == "assistant":
                j -= 1
            seq[j:j] = run
        if partial is not None:
            # §8.2: the partial text as the history would render it (name prefix included)
            ptext = partial["content"]
            # the prefix of the valid history block's `names`, whether or not that block runs, else "group"
            pmode = (valid_history.source or {}).get("names", "group") if valid_history is not None else "group"
            if pmode == "always" or (pmode == "group" and gen_group):
                ptext = (partial["name"] or names["char"]) + ": " + ptext
            pm = _Msg("assistant", ptext, {"continue": partial["id"]})
            seq.append(pm)
        return seq

    msgs = layout()
    overflow = False
    if valid_history is None and depth_items:
        diags.append(diag("block.depth_without_history", "warning", "depth insertions without a history block"))
    if limit is not None:
        def total(ms):
            return sum(cost_of(m.content) for m in ms)
        while total(msgs) > limit:
            did = False
            for kind in trim_order:
                if kind == "history" and history_block is not None:
                    if len(hist_msgs) - removed_hist > keep_min:
                        removed_hist += 1
                        if "history" not in removal_log:
                            removal_log.append("history")
                        did = True
                        break
                elif kind == "examples" and examples_block is not None:
                    left = [di for di, _ in examples_units if di not in removed_examples]
                    if left:
                        removed_examples.append(left[-1])
                        removal_log.append(left[-1])
                        did = True
                        break
            if not did:
                overflow = True
                break
            msgs = layout()
        if overflow:
            diags.append(diag("budget.overflow", "warning", "the list exceeds the limit after trimming"))
    A.overflow = overflow
    A.limit = limit
    # removals
    A.removed = []
    for item in removal_log:
        if item == "history":
            rem = hist_msgs[:removed_hist]
            A.removed.append({"kind": "history", "from": rem[0]["id"], "to": rem[-1]["id"],
                              "count": removed_hist, "units": sum(cost_of(h["content"]) for h in rem)})
        else:
            units = next(ms for d, ms in examples_units if d == item)
            A.removed.append({"kind": "examples", "index": item, "units": sum(cost_of(m.content) for m in units)})
    # messages, indexes per block
    A.messages = []
    for i, m in enumerate(msgs):
        rec = {"index": i, "role": m.role, "content": m.content, "origin": m.origin, "units": cost_of(m.content)}
        A.messages.append(rec)
        if m.block is not None and "block" in m.origin or "examples" in m.origin or "history" in m.origin:
            brec[m.block].setdefault("messages", []).append(i)
    for bd in running:
        r = brec[bd.idx]
        r.setdefault("messages", [])
        r["units"] = sum(A.messages[i]["units"] for i in r["messages"])
        if bd is history_block:
            if hist_msgs and removed_hist == len(hist_msgs) and removed_hist > 0:
                r["reason"] = "trimmed"
        if bd is examples_block:
            if examples_units and len(removed_examples) == len(examples_units):
                r["reason"] = "trimmed"
            elif not examples_units and r["reason"] is None:
                r["reason"] = "source_empty"
    A.budget = {"limit": limit, "used": sum(m["units"] for m in A.messages), "overflowed": overflow}

    # ---- transform records, reads and when_false in target order (Trace 0.3 §2.5)
    kept_hist = {hm["id"] for hm in hist_msgs[removed_hist:]} if history_block is not None else set()
    if history_block is None:
        kept_hist = set()
    for hm in hist_msgs:
        keep = hm["id"] in kept_hist
        A.transform_reads_by_target.append((("message", hm["id"]), hm["reads"], not keep))
        if keep:
            A.transform_records.extend(hm["records"])
    if partial is not None:
        A.transform_records.extend(partial["records"])
        A.transform_reads_by_target.append((("continue", partial["id"]), partial["reads"], False))
    removed_ids = {hm["id"] for hm in hist_msgs if hm["id"] not in kept_hist}
    A.when_false = []
    for tid, (tidx, ons) in sorted(when_false.items(), key=lambda kv: kv[1][0]):
        ons2 = [o for o in ons if not ("message" in o and o["message"] in removed_ids)]
        if ons2:
            A.when_false.append({"transform": tid, "effect": "prompt", "on": ons2})
    matched_ids = {r["transform"] for r in A.transform_records}
    A.unmatched = []
    for td in P.transforms:
        if td.id in ran_somewhere and td.id not in matched_ids:
            A.unmatched.append({"transform": td.id, "effect": "prompt"})

    # ---- staged state, writes, draws, picks
    A.evaluator = ev
    A.writes = ev.writes
    A.draws = ev.draw_records
    A.picks = ev.pick_records
    A.staged = {"chat": {n: deep_copy(v) for (k, n), v in staged_ns.items() if k == "chat"},
                "picks": deep_copy(ev.staged_picks)}
    other = {}
    for (k, n), v in staged_ns.items():
        if k != "chat":
            other.setdefault(k, {})[n] = deep_copy(v)
    if other:
        A.staged["namespaces"] = other
    if state_level == "S0":
        A.staged = {"chat": {}, "picks": {}}
    for d in wctx.diags:
        diags.append(sdiag(d))
    A.work_st = work_st
    A.working_chat = working_chat
    A.names = names
    A.opt_info = opt_info
    A.roots = roots
    A.state_level = state_level
    A.gen_type = gtype
    A.seed = seed
    A.slot_entries = slot_entries
    A.at_depth = at_depth_in
    A.placed_anchors = placed_anchors
    A.prefill = A.messages[-1]["content"] if A.messages and A.messages[-1]["role"] == "assistant" and \
        "block" in A.messages[-1]["origin"] else None
    # §9.4 Start of the reply: the last message, an assistant prefill from a `starts_reply` block, sent as a prefill
    last_block = next((bd for bd in P.blocks if A.prefill is not None and bd.id == A.messages[-1]["origin"].get("block")),
                      None)
    A.starts_reply = bool(last_block is not None and last_block.starts_reply and model.get("prefill", False)
                          and gtype != "continue")
    return A


def _eval_block(bd, ev, source_text, example_messages, card_override, allow_overrides, names, role):
    """Evaluate one running block. Returns (messages, reason); examples return ((units,), reason)."""
    f = bd.source_from
    unit = Unit("block", bd.id, "content", bd.content_src, "/blocks/%d/content" % bd.idx)
    ov = card_override.get(bd.override) if bd.override else None
    ov_on = isinstance(ov, str) and ov != ""

    def apply_override(text, reason):
        if not ov_on:
            return text, reason
        if not allow_overrides:
            return text, reason or "override_blocked"
        t = substitute_names(ov, names).replace("{{original}}", text)
        t = js_trim(t)
        return t, "override_applied"

    def finish(text, origin, reason=None):
        text = js_trim(text)
        text, oreason = apply_override(text, None)
        if text == "" and not bd.keep_empty:
            return [], "empty"
        return [_Msg(role, text, origin, bd.idx)], oreason

    if f == "examples":
        units = example_messages(bd)
        if bd.content_src is not None or ov_on:
            joined = "\n".join(m.content for _, ms in units for m in ms)
            if js_trim(joined) == "":
                if bd.keep_empty:
                    return [_Msg(role, "", {"block": bd.id}, bd.idx)], None
                return [], "source_empty"
            if bd.content_src is not None:
                out = _render_wrapper(ev, bd, unit, joined)
            else:
                out = joined
            return finish(out, {"block": bd.id})
        if not units:
            if bd.keep_empty:
                return [_Msg(role, "", {"block": bd.id}, bd.idx)], None
            return [], "source_empty"
        return (units,), None
    if f is not None:
        text, refs = source_text(bd)
        if is_blank(text):
            if bd.keep_empty:
                return [_Msg(role, "", {"block": bd.id}, bd.idx)], None
            # an override still applies to a block whose source is empty (5.3)
            if ov_on and allow_overrides:
                t, reason = apply_override("", None)
                if t != "":
                    return [_Msg(role, t, {"block": bd.id}, bd.idx)], "source_empty"
            return [], "source_empty"
        if bd.content_src is not None:
            out = _render_wrapper(ev, bd, unit, text)
            reads_source = "source" in bd.content_src
        else:
            out = text
            reads_source = True
        origin = {"block": bd.id}
        msgs, reason = finish(out, origin)
        if msgs and refs and reads_source and msgs[0].content != "" and \
                not (reason == "override_applied" and "{{original}}" not in (card_override.get(bd.override) or "")):
            msgs[0].origin = {"block": bd.id, "lore": refs}
        return msgs, reason
    out = ev.render(bd.content, unit) if bd.content is not None else ""
    return finish(out, {"block": bd.id})


def _render_wrapper(ev, bd, unit, source_value):
    ev.roots["source"] = source_value
    try:
        return ev.render(bd.content, unit)
    finally:
        ev.roots.pop("source", None)
