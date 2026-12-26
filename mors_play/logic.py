"""MORS Logic (Preset 0.1 §7): templates and expressions.

- `parse_template(src, check)` -> `Template` (or load errors), §7.1 tags, standalone lines and `~`;
- `parse_expr(src, check)` -> `Expr` (or load errors), the grammar of §7.2;
- `Evaluator` evaluates them against the roots of §7.3, with the values, truthiness and comparisons of §7.4,
  the functions of §7.5, output of §7.6, seeded draws of §7.7 and the limits of §7.8. It records what a
  MORS Trace 0.3 assembly needs (§2.5): reads, writes, draws, picks and run-time diagnostics.

Positions are code point indexes into the source string internally; `util.pos_of` turns them into Preset §14
positions (UTF-16 line/column/offset) when a record is written.
"""
import math
import re

from . import jsregex
from .util import JS_WS, draw_u, jcs, js_trim, norm_num, num_text

ROOTS = ("opt", "turn", "chat", "global", "char", "user", "card", "persona", "gen", "model", "history", "time",
         "group", "source")
RESERVED = {"and", "or", "not", "in", "true", "false", "null"}
RANDOM_FNS = {"random", "weighted", "randint", "roll", "pick"}
# name -> (min args, max args or None)
FUNCS = {
    "len": (1, 1), "has": (1, 1), "default": (2, 2), "lower": (1, 1), "upper": (1, 1), "trim": (1, 1),
    "contains": (2, 2), "starts_with": (2, 2), "ends_with": (2, 2), "replace": (3, 3), "matches": (2, 2),
    "split": (2, 2), "join": (2, 2), "number": (1, 1), "text": (1, 1), "round": (1, 2), "min": (1, None),
    "max": (1, None), "abs": (1, 1), "push": (2, 2), "remove": (2, 2), "slice": (2, 3), "keys": (1, 1),
    "get": (2, 3), "choice_label": (2, 2), "choice_text": (1, 1), "random": (0, None), "weighted": (2, 2),
    "randint": (2, 2), "roll": (1, 1), "pick": (2, 2),
}

LIMIT_LOOPS = 10000
LIMIT_DRAWS = 10000
LIMIT_DEPTH = 64
LIMIT_BYTES = 1048576
LIMIT_WORK = 64 * 1024 * 1024

# which roots each kind of expression may read (Preset §7.8)
ALLOWED_ROOTS = {
    "template": set(ROOTS),
    "condition": set(ROOTS) - {"turn", "source"},
    "option_when": {"opt"},
    "capture_when": {"opt", "chat"},
    "transform_when": {"opt", "chat"},
    "transform": {"opt", "chat", "global", "char", "user"},
}


class LoadError(Exception):
    """One load-time error (`logic.parse`, Preset §7.8) at code point index `pos`."""

    def __init__(self, pos, message, check=None):
        super().__init__(message)
        self.pos = pos
        self.message = message
        self.check = check


class Limit(Exception):
    """A limit of Preset §7.8 was exceeded; `name` is `data.limit`."""

    def __init__(self, name):
        super().__init__(name)
        self.name = name


class Check:
    """The load-time context an expression or template is checked in (Preset §7.8 table)."""

    def __init__(self, kind="template", wrapper=False, chat_vars=None, choice_options=None, part="replace",
                 host_roots=(), host_funcs=None, host_root_check=None, state_target=None):
        self.kind = kind
        self.wrapper = wrapper
        self.chat_vars = set(chat_vars) if chat_vars is not None else None
        self.choice_options = set(choice_options) if choice_options is not None else None
        self.part = part
        # MORS Logic §11: roots and functions a host adds (MORS State §4.2 `state`, §3.7 `state_label`…).
        # host_funcs: name -> (min args, max args or None, load check `f(parser, args, name_token)` or None)
        self.host_roots = frozenset(host_roots or ())
        self.host_funcs = dict(host_funcs or {})
        # MORS Preset 0.1 revision 16 (State §4.2, Preset §7.1): `host_root_check(parser, root_node, segs)` checks a
        # read of a host root where it stands; `state_target(keys)` says whether `#set state.<keys>` may be written
        # (None: allowed; a string: the load error's message). Without it, `state` is no target.
        self.host_root_check = host_root_check
        self.state_target = state_target

    @property
    def is_when(self):
        return self.kind in ("condition", "option_when", "capture_when", "transform_when")


# ---------------------------------------------------------------- expression lexer


class Tok:
    __slots__ = ("t", "v", "s", "e")

    def __init__(self, t, v, s, e):
        self.t, self.v, self.s, self.e = t, v, s, e

    def __repr__(self):
        return "Tok(%s,%r,%d)" % (self.t, self.v, self.s)


TWO_OPS = ("==", "!=", "<=", ">=")
ONE_OPS = set("<>~+-*/%()[],.?:")


class Lexer:
    def __init__(self, src, start, end):
        self.src = src
        self.i = start
        self.end = end

    def skip_ws(self):
        while self.i < self.end and self.src[self.i] in JS_WS:
            self.i += 1

    def last_nonws_end(self, upto):
        j = upto
        while j > 0 and self.src[j - 1] in JS_WS:
            j -= 1
        return j

    def next(self):
        self.skip_ws()
        src, i = self.src, self.i
        if i >= self.end:
            return Tok("eof", None, i, i)
        c = src[i]
        if c.isascii() and c.isalpha():
            j = i + 1
            while j < self.end and (src[j].isascii() and (src[j].isalnum() or src[j] == "_")):
                j += 1
            self.i = j
            w = src[i:j]
            if w in RESERVED:
                return Tok("kw", w, i, j)
            return Tok("name", w, i, j)
        if c.isascii() and c.isdigit():
            j = i
            while j < self.end and src[j].isascii() and src[j].isdigit():
                j += 1
            if j < self.end and src[j] == ".":
                k = j + 1
                if k < self.end and src[k].isascii() and src[k].isdigit():
                    while k < self.end and src[k].isascii() and src[k].isdigit():
                        k += 1
                    j = k
                # `1.` / `1.x`: the '.' is lexed as postfix on a literal, which the parser refuses
            text = src[i:j]
            v = float(text)
            if math.isinf(v):
                raise LoadError(i, "number too large")
            self.i = j
            return Tok("num", norm_num(v) if "." not in text else v, i, j)
        if c in ("'", '"'):
            return self.string(c)
        if src.startswith(TWO_OPS, i) and i + 2 <= self.end:
            self.i = i + 2
            return Tok("op", src[i:i + 2], i, i + 2)
        if c in ONE_OPS:
            self.i = i + 1
            return Tok("op", c, i, i + 1)
        raise LoadError(i, "unexpected character %r" % c)

    def string(self, q):
        src = self.src
        i = self.i
        j = i + 1
        out = []
        while True:
            if j >= self.end:
                raise LoadError(i, "unterminated string")
            c = src[j]
            if c == q:
                j += 1
                break
            if c == "\\":
                n = src[j + 1] if j + 1 < self.end else ""
                if n in ("\\", "'", '"'):
                    out.append(n)
                    j += 2
                elif n == "n":
                    out.append("\n")
                    j += 2
                elif n == "t":
                    out.append("\t")
                    j += 2
                elif n == "u":
                    m = re.match(r"u\{([0-9A-Fa-f]{1,6})\}", src[j + 1:self.end])
                    if not m:
                        raise LoadError(j, "bad \\u escape")
                    cp = int(m.group(1), 16)
                    if cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
                        raise LoadError(j, "bad code point")
                    out.append(chr(cp))
                    j += 1 + len(m.group(0))
                else:
                    raise LoadError(j, "unknown escape")
                continue
            out.append(c)
            j += 1
        self.i = j
        return Tok("str", "".join(out), i, j)


# ---------------------------------------------------------------- AST


class Node:
    __slots__ = ("k", "pos", "a", "b", "c", "lvl")

    def __init__(self, k, pos, a=None, b=None, c=None, lvl=0):
        self.k, self.pos, self.a, self.b, self.c, self.lvl = k, pos, a, b, c, lvl

    def __repr__(self):
        return "Node(%s,%r,%r,%r)" % (self.k, self.a, self.b, self.c)


class Parser:
    """Recursive descent over Preset §7.2. Syntax errors stop the expression; semantic errors
    (unknown roots, arity, roots the context may not read...) are collected and parsing goes on."""

    def __init__(self, src, start, end, check, scope=()):
        self.lx = Lexer(src, start, end)
        self.src = src
        self.start = start
        self.end = end
        self.check = check
        self.scope = set(scope)
        self.errors = []
        self.tok = None
        self.advance()

    def advance(self):
        try:
            self.tok = self.lx.next()
        except LoadError as e:
            # a token that cannot be lexed fails only when the parser looks at it
            self.tok = Tok("err", e, e.pos, e.pos)

    def end_pos(self):
        """§14: an error at the end points just after the last character that is not whitespace."""
        j = self.end
        while j > self.start and self.src[j - 1] in JS_WS:
            j -= 1
        return j

    def fail(self, tok=None):
        tok = tok or self.tok
        if tok.t == "err":
            raise tok.v
        if tok.t == "eof":
            raise LoadError(self.end_pos(), "unexpected end of expression")
        raise LoadError(tok.s, "unexpected %r" % (tok.v,))

    def semantic(self, pos, msg, check=None):
        self.errors.append(LoadError(pos, msg, check))

    def is_op(self, v):
        return self.tok.t == "op" and self.tok.v == v

    def is_kw(self, v):
        return self.tok.t == "kw" and self.tok.v == v

    def parse(self):
        node = self.expr(0)
        if self.tok.t != "eof":
            self.fail()
        return node

    def expr(self, lvl):
        return self.ternary(lvl)

    def ternary(self, lvl):
        c = self.or_(lvl)
        if self.is_op("?"):
            self.advance()
            a = self.expr(lvl + 1)
            if not self.is_op(":"):
                self.fail()
            self.advance()
            b = self.expr(lvl + 1)
            return Node("tern", c.pos, c, a, b, lvl)
        return c

    def or_(self, lvl):
        left = self.and_(lvl)
        while self.is_kw("or"):
            p = self.tok.s
            self.advance()
            left = Node("or", p, left, self.and_(lvl), lvl=lvl)
        return left

    def and_(self, lvl):
        left = self.not_(lvl)
        while self.is_kw("and"):
            p = self.tok.s
            self.advance()
            left = Node("and", p, left, self.not_(lvl), lvl=lvl)
        return left

    def not_(self, lvl):
        if self.is_kw("not"):
            p = self.tok.s
            self.advance()
            return Node("not", p, self.not_(lvl + 1), lvl=lvl)
        return self.cmp(lvl)

    CMP = ("==", "!=", "<", "<=", ">", ">=")

    def at_cmp(self):
        if self.tok.t == "op" and self.tok.v in self.CMP:
            return True
        if self.is_kw("in"):
            return True
        if self.is_kw("not"):
            return True
        return False

    def cmp(self, lvl):
        left = self.concat(lvl)
        if self.tok.t == "op" and self.tok.v in self.CMP:
            op, p = self.tok.v, self.tok.s
            self.advance()
        elif self.is_kw("in"):
            op, p = "in", self.tok.s
            self.advance()
        elif self.is_kw("not"):
            p = self.tok.s
            save = (self.lx.i, self.tok)
            self.advance()
            if not self.is_kw("in"):
                self.fail()
            op = "notin"
            self.advance()
        else:
            return left
        right = self.concat(lvl)
        node = Node("cmp", p, op, left, right, lvl)
        if self.tok.t == "op" and self.tok.v in self.CMP or self.is_kw("in"):
            self.fail()  # comparisons do not chain
        return node

    def concat(self, lvl):
        left = self.sum(lvl)
        while self.is_op("~"):
            p = self.tok.s
            self.advance()
            left = Node("bin", p, "~", left, self.sum(lvl), lvl)
        return left

    def sum(self, lvl):
        left = self.product(lvl)
        while self.tok.t == "op" and self.tok.v in ("+", "-"):
            op, p = self.tok.v, self.tok.s
            self.advance()
            left = Node("bin", p, op, left, self.product(lvl), lvl)
        return left

    def product(self, lvl):
        left = self.unary(lvl)
        while self.tok.t == "op" and self.tok.v in ("*", "/", "%"):
            op, p = self.tok.v, self.tok.s
            self.advance()
            left = Node("bin", p, op, left, self.unary(lvl), lvl)
        return left

    def unary(self, lvl):
        if self.is_op("-"):
            p = self.tok.s
            self.advance()
            return Node("neg", p, self.unary(lvl + 1), lvl=lvl)
        return self.postfix(lvl)

    def postfix(self, lvl):
        t = self.tok
        if t.t in ("num", "str") or (t.t == "kw" and t.v in ("true", "false", "null")):
            self.advance()
            v = t.v if t.t in ("num", "str") else {"true": True, "false": False, "null": None}[t.v]
            node = Node("lit", t.s, v, lvl=lvl)
            node.c = t  # keep the token: string literals are checked by some functions
            if self.is_op("."):
                # MORS Logic §3: postfix does not apply to literals, so the error is at the '.'; only a '.'
                # right after a number literal with nothing but whitespace after it is an unfinished number,
                # which follows the end-of-input rule (`{{ 1. }}`; `{{ 1. + 2 }}` and `{{ [1.] }}` point at it)
                dot = self.tok
                self.advance()
                if t.t == "num" and dot.s == t.e and self.tok.t == "eof":
                    self.fail()
                self.fail(dot)
            if self.is_op("["):
                self.fail()
            return node
        if t.t == "name":
            self.advance()
            if self.is_op("("):
                base = self.call(t, lvl)
            else:
                base = self.name_ref(t, lvl)
        elif self.is_op("["):
            p = t.s
            self.advance()
            items = []
            if not self.is_op("]"):
                items.append(self.expr(lvl + 1))
                while self.is_op(","):
                    self.advance()
                    items.append(self.expr(lvl + 1))
            if not self.is_op("]"):
                self.fail()
            self.advance()
            base = Node("list", p, items, lvl=lvl + 1)
        elif self.is_op("("):
            p = t.s
            self.advance()
            inner = self.expr(lvl + 1)
            if not self.is_op(")"):
                self.fail()
            self.advance()
            base = Node("paren", p, inner, lvl=lvl + 1)
        else:
            self.fail()
        return self.chain(base, lvl)

    def chain(self, base, lvl):
        segs = []
        while True:
            if self.is_op("."):
                p = self.tok.s
                self.advance()
                if self.tok.t not in ("name", "kw"):
                    self.fail()
                segs.append(("m", self.tok.v, p))
                self.advance()
            elif self.is_op("["):
                p = self.tok.s
                self.advance()
                e = self.expr(lvl + 1)
                if not self.is_op("]"):
                    self.fail()
                self.advance()
                segs.append(("i", e, p))
            else:
                break
        if base.k == "root":
            if base.a in self.check.host_roots and self.check.host_root_check is not None:
                self.check.host_root_check(self, base, segs)
            if self.check.kind == "option_when" and base.a == "opt":
                if not segs or segs[0][0] != "m":
                    # `opt` alone or `opt[x]`: points at the token after `opt`
                    at = segs[0][2] if segs else (self.tok.s if self.tok.t != "eof" else base.pos + 3)
                    self.semantic(at, "an option when reads opt only as opt.<id>", "bare_opt")
            return Node("chain", base.pos, base.a, segs, lvl=lvl)
        if base.k == "var":
            return Node("vchain", base.pos, base.a, segs, lvl=lvl)
        node = base
        for s in segs:
            node = Node("member" if s[0] == "m" else "index", s[2], node, s[1], lvl=lvl)
        return node

    def name_ref(self, t, lvl):
        name = t.v
        if name in self.scope:
            return Node("var", t.s, name, lvl=lvl)
        if name in self.check.host_roots:
            return Node("root", t.s, name, lvl=lvl)
        if name not in ROOTS:
            self.semantic(t.s, "unknown root %r" % name, "unknown_root")
            return Node("root", t.s, name, lvl=lvl)
        allowed = ALLOWED_ROOTS[self.check.kind]
        if name == "source" and self.check.kind == "template" and not self.check.wrapper:
            self.semantic(t.s, "source is readable only in a wrapper", "source_outside_wrapper")
        elif name not in allowed:
            chk = "turn_in_condition" if (name == "turn" and self.check.kind == "condition") else "root_not_allowed"
            self.semantic(t.s, "%s may not be read here" % name, chk)
        return Node("root", t.s, name, lvl=lvl)

    def call(self, t, lvl):
        name = t.v
        # MORS Logic §10: a name is checked where it stands, and a call's arity at its closing `)`; each violation
        # is an error of its own (`roll()` in a condition: a call the item may not make, and a wrong arity, both
        # at `roll`), so an unknown or forbidden function is reported even when a syntax error follows in its
        # arguments (`{{ foo(1 +) }}`: at `foo` and at `)`)
        host = self.check.host_funcs.get(name)
        if name not in FUNCS and host is None:
            self.semantic(t.s, "unknown function %r" % name, "unknown_function")
        elif name in RANDOM_FNS and (self.check.is_when or self.check.kind == "transform"):
            self.semantic(t.s, "%s is not allowed here" % name, "random_in_condition")
        self.advance()  # (
        args = []
        if not self.is_op(")"):
            args.append(self.expr(lvl + 1))
            while self.is_op(","):
                self.advance()
                args.append(self.expr(lvl + 1))
        if not self.is_op(")"):
            self.fail()
        self.advance()
        if host is not None and name not in FUNCS:
            lo, hi, host_check = host
            if len(args) < lo or (hi is not None and len(args) > hi):
                self.semantic(t.s, "wrong number of arguments to %s" % name, "arity")
            elif host_check is not None:
                host_check(self, args, t)
            return Node("call", t.s, name, args, lvl=lvl + 1)
        if name in FUNCS:
            lo, hi = FUNCS[name]
            if len(args) < lo or (hi is not None and len(args) > hi):
                self.semantic(t.s, "wrong number of arguments to %s" % name, "arity")
            elif name in ("choice_label", "choice_text"):
                a0 = args[0]
                if a0.k != "lit" or not isinstance(a0.a, str):
                    self.semantic(start_of(a0), "%s needs a string literal naming a choice option" % name,
                                  "choice_option_literal")
                elif self.check.choice_options is not None and a0.a not in self.check.choice_options:
                    self.semantic(a0.pos, "%r is not a choice option" % a0.a, "not_a_choice_option")
            elif name == "matches":
                a1 = args[1]
                if a1.k == "lit" and isinstance(a1.a, str) and jsregex.matches_problem(a1.a):
                    self.semantic(a1.pos, "pattern not allowed in matches()", "matches_pattern")
        return Node("call", t.s, name, args, lvl=lvl + 1)


def start_of(node):
    """Code point index of the first character of an expression."""
    k = node.k
    if k in ("bin", "cmp"):
        return start_of(node.b)
    if k in ("and", "or", "tern"):
        return start_of(node.a)
    if k in ("member", "index"):
        return start_of(node.a)
    return node.pos


def parse_expr(src, check=None, start=0, end=None, scope=()):
    """Parse an expression. Returns (node or None, [LoadError])."""
    check = check or Check("condition")
    end = len(src) if end is None else end
    try:
        p = Parser(src, start, end, check, scope)
    except LoadError as e:
        return None, [e]
    try:
        node = p.parse()
    except LoadError as e:
        return None, p.errors + [e]
    return (node if not p.errors else None), p.errors


# ---------------------------------------------------------------- templates


class Tag:
    __slots__ = ("kind", "start", "end", "ltrim", "rtrim", "hs", "he", "node", "target", "name", "body_end",
                 "raw_text", "close_start", "close_end", "close_rtrim", "err")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))


NON_OUTPUT = {"if", "elif", "else", "endif", "each", "endeach", "set", "setblock", "endset", "comment"}
RAW_CLOSE = re.compile(r"\{\{~?[" + "".join(sorted(JS_WS)).replace("\\", "\\\\") + r"]*/raw[" +
                       "".join(sorted(JS_WS)).replace("\\", "\\\\") + r"]*~?\}\}")
# MORS Logic §2 targets: the run of characters after `#set` up to the first whitespace or `=` (`_target_end`);
# `<root>.<name>` with a name (§3) of at most 64 characters, then `.<key>` segments of 1 to 64 [A-Za-z0-9_]
TARGET_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z")
TARGET_KEY = re.compile(r"[A-Za-z0-9_]{1,64}\Z")


def _ws_end(src, i, end):
    while i < end and src[i] in JS_WS:
        i += 1
    return i


def _target_end(src, i, end):
    """MORS Logic §2: a `#set` target is the run of characters up to the first whitespace or `=`."""
    while i < end and src[i] not in JS_WS and src[i] != "=":
        i += 1
    return i


def _ws_back(src, j, start):
    while j > start and src[j - 1] in JS_WS:
        j -= 1
    return j


class Template:
    """A parsed template: `nodes` is a tree of ("text", s) / ("out", expr, pos) / ("if", [(cond, body)], else)
    / ("each", name, expr, body, pos) / ("set", target, expr, pos) / ("setblock", target, body, pos)."""

    def __init__(self, src, nodes, kind="template"):
        self.src = src
        self.nodes = nodes
        self.kind = kind  # the Check kind it was parsed for (`transform`: MORS Preset §7.8, each tag is bounded)


def scan_tags(src, errors):
    """Split a template into text and tags (Preset §7.1 tag syntax). Returns a list of atoms."""
    atoms = []
    i = 0
    n = len(src)
    text_start = 0
    while True:
        j = src.find("{{", i)
        if j < 0:
            break
        if j > text_start:
            atoms.append(("t", src[text_start:j], text_start))
        k = j + 2
        ltrim = False
        if k < n and src[k] == "~":
            ltrim = True
            k += 1
        hs = _ws_end(src, k, n)
        if src.startswith("//", hs):
            m = src.find("}}", hs)
            if m < 0:
                errors.append(LoadError(j, "unterminated tag"))
                return atoms
            rtrim = m - 1 >= hs + 2 and src[m - 1] == "~"
            atoms.append(("tag", Tag(kind="comment", start=j, end=m + 2, ltrim=ltrim, rtrim=rtrim)))
            i = text_start = m + 2
            continue
        m = hs
        unterminated = False
        while True:
            if m >= n:
                unterminated = True
                break
            c = src[m]
            if c in ("'", '"'):
                q = c
                m += 1
                while m < n and src[m] != q:
                    if src[m] == "\\":
                        m += 1
                    m += 1
                if m >= n:
                    unterminated = True
                    break
                m += 1
                continue
            if src.startswith("}}", m):
                break
            m += 1
        if unterminated:
            errors.append(LoadError(j, "unterminated tag"))
            return atoms
        rtrim = m > hs and src[m - 1] == "~"
        he = m - 1 if rtrim else m
        he = _ws_back(src, he, hs)
        tag = Tag(start=j, end=m + 2, ltrim=ltrim, rtrim=rtrim, hs=hs, he=he)
        head = src[hs:he]
        i = text_start = m + 2
        if head == "":
            tag.kind = "error"
            errors.append(LoadError(j, "empty tag"))
        elif head.startswith("#raw") and (len(head) == 4 or not (head[4].isascii() and (head[4].isalnum() or head[4] == "_"))):
            if head.strip() != "#raw":
                tag.kind = "error"
                errors.append(LoadError(j, "#raw takes nothing"))
            else:
                mm = RAW_CLOSE.search(src, m + 2)
                if not mm:
                    errors.append(LoadError(j, "#raw is never closed"))
                    return atoms
                tag.kind = "raw"
                tag.raw_text = src[m + 2:mm.start()]
                tag.close_start = mm.start()
                tag.close_end = mm.end()
                tag.close_rtrim = mm.group(0).endswith("~}}")
                i = text_start = mm.end()
        else:
            tag.kind = "pending"
        atoms.append(("tag", tag))
    if text_start < n:
        atoms.append(("t", src[text_start:], text_start))
    return atoms


def _classify(src, tag, check, errors):
    """Fill in a tag's kind from its head (the inside, trimmed)."""
    hs, he = tag.hs, tag.he
    head = src[hs:he]

    def word_after(prefix):
        if not head.startswith(prefix):
            return False
        rest = head[len(prefix):]
        return rest == "" or not (rest[0].isascii() and (rest[0].isalnum() or rest[0] == "_"))

    if head.startswith("#"):
        for kw, kind in (("#if", "if"), ("#elif", "elif"), ("#else", "else"), ("#each", "each"), ("#set", "set")):
            if word_after(kw):
                tag.kind = kind
                tag.name = len(kw)
                if kind == "else" and head != "#else":
                    errors.append(LoadError(tag.start, "#else takes nothing"))
                    tag.kind = "error"
                return
        errors.append(LoadError(tag.start, "unknown tag"))
        tag.kind = "error"
        return
    if head.startswith("/"):
        name = head[1:]
        kinds = {"if": "endif", "each": "endeach", "set": "endset"}
        if name in kinds:
            tag.kind = kinds[name]
        else:
            errors.append(LoadError(tag.start, "unknown closing tag"))
            tag.kind = "error"
        return
    tag.kind = "out"


def _standalone(atoms):
    """The standalone-line rule of Preset §7.1: remove lines holding only whitespace and non-output tags."""
    # split text atoms into pieces and line breaks
    seq = []
    for a in atoms:
        if a[0] == "t":
            s, base = a[1], a[2]
            i = 0
            buf_start = 0
            while i < len(s):
                c = s[i]
                if c in "\r\n":
                    if i > buf_start:
                        seq.append(["t", s[buf_start:i]])
                    nl = "\r\n" if (c == "\r" and i + 1 < len(s) and s[i + 1] == "\n") else c
                    seq.append(["nl", nl])
                    i += len(nl)
                    buf_start = i
                else:
                    i += 1
            if buf_start < len(s):
                seq.append(["t", s[buf_start:]])
        else:
            seq.append(["tag", a[1]])
    out = []
    line = []

    def flush(nl_item):
        tags = [x for x in line if x[0] == "tag"]
        texts = [x for x in line if x[0] == "t"]
        standalone = bool(tags) and all(x[1].kind in NON_OUTPUT for x in tags) and \
            all(js_trim(x[1]) == "" for x in texts)
        if standalone:
            out.extend(x for x in line if x[0] == "tag")
        else:
            out.extend(line)
            if nl_item is not None:
                out.append(nl_item)

    for x in seq:
        if x[0] == "nl":
            flush(x)
            line = []
        else:
            line.append(x)
    flush(None)
    # merge text back
    merged = []
    for x in out:
        if x[0] in ("t", "nl"):
            if merged and merged[-1][0] == "t":
                merged[-1] = ["t", merged[-1][1] + x[1]]
            else:
                merged.append(["t", x[1]])
        else:
            merged.append(x)
    return merged


def _tilde(seq):
    """`~` trims whitespace (line breaks included) on its side up to non-whitespace or the next tag."""
    for idx, x in enumerate(seq):
        if x[0] != "tag":
            continue
        tag = x[1]
        if tag.ltrim and idx > 0 and seq[idx - 1][0] == "t":
            s = seq[idx - 1][1]
            j = len(s)
            while j > 0 and s[j - 1] in JS_WS:
                j -= 1
            seq[idx - 1][1] = s[:j]
        rt = tag.close_rtrim if tag.kind == "raw" else tag.rtrim
        if rt and idx + 1 < len(seq) and seq[idx + 1][0] == "t":
            s = seq[idx + 1][1]
            j = 0
            while j < len(s) and s[j] in JS_WS:
                j += 1
            seq[idx + 1][1] = s[j:]
    return seq


def parse_template(src, check=None, targets=None):
    """Parse a template (Preset §7.1). Returns (Template or None, [LoadError]).

    `targets`, when a list, receives `(target, pos)` for every valid `#set` target, in source order, also when the
    template has load errors: the key-path lint of MORS Preset §7.1 is reported in an item that has load errors
    (FORMAT, declarations)."""
    check = check or Check("template")
    errors = []
    atoms = scan_tags(src, errors)
    for a in atoms:
        if a[0] == "tag" and a[1].kind == "pending":
            _classify(src, a[1], check, errors)
    if check.kind == "transform":
        for a in atoms:
            if a[0] == "tag" and a[1].kind not in ("out", "comment", "error"):
                errors.append(LoadError(a[1].start, "only output tags and comments are allowed here"))
                a[1].kind = "error"
        # MORS Preset §10.3: in a transform's `replace`, `~` is accepted and trims nothing; the text around a
        # tag is part of the replacement, as in transforms.parse_replace (no standalone-line rule either)
        seq = [["t", a[1]] if a[0] == "t" else ["tag", a[1]] for a in atoms]
    else:
        seq = _standalone(atoms)
        seq = _tilde(seq)
    nodes = _build(src, seq, check, errors, targets)
    if errors:
        errors.sort(key=lambda e: e.pos)
        return None, errors
    tmpl = Template(src, nodes)
    tmpl.kind = check.kind
    return tmpl, []


def _build(src, seq, check, errors, targets=None):
    """Nest tags into a tree, checking structure (Preset §7.1) and parsing the expressions."""
    root = []
    stack = []  # frames: {"kind", "tag", "body", ...}
    scope = []

    def cur():
        return stack[-1]["body"] if stack else root

    def expr_of(tag, start):
        end = tag.he
        node, errs = parse_expr(src, check, start, end, scope)
        if errs:
            errors.extend(errs)
        return node

    for x in seq:
        if x[0] == "t":
            if x[1]:
                cur().append(("text", x[1]))
            continue
        tag = x[1]
        k = tag.kind
        if k in ("comment", "error"):
            continue
        if k == "raw":
            cur().append(("text", tag.raw_text))
            continue
        if k == "out":
            node = expr_of(tag, tag.hs)
            cur().append(("out", node, tag.start))
            continue
        if k == "if":
            start = tag.hs + tag.name
            node = expr_of(tag, start)
            frame = {"kind": "if", "tag": tag, "branches": [[node, []]], "else": None, "body": None}
            frame["body"] = frame["branches"][0][1]
            stack.append(frame)
            continue
        if k == "elif":
            if not stack or stack[-1]["kind"] != "if" or stack[-1]["else"] is not None:
                errors.append(LoadError(tag.start, "#elif outside #if or after #else"))
                expr_of(tag, tag.hs + tag.name)
                continue
            node = expr_of(tag, tag.hs + tag.name)
            br = [node, []]
            stack[-1]["branches"].append(br)
            stack[-1]["body"] = br[1]
            continue
        if k == "else":
            if not stack or stack[-1]["kind"] != "if" or stack[-1]["else"] is not None:
                errors.append(LoadError(tag.start, "#else outside #if"))
                continue
            stack[-1]["else"] = []
            stack[-1]["body"] = stack[-1]["else"]
            continue
        if k == "endif":
            if not stack or stack[-1]["kind"] != "if":
                errors.append(LoadError(tag.start, "/if without #if"))
                continue
            f = stack.pop()
            cur().append(("if", f["branches"], f["else"], f["tag"].start))
            continue
        if k == "each":
            start = tag.hs + tag.name
            ws = re.escape("".join(JS_WS))
            # MORS Logic §10 Recovery: a header that does not begin with a word of the form of a name (a
            # reserved word included) followed by `in` is one error, just after `#each`; the block is kept and
            # its first word, if it is a valid loop name, is bound inside it
            m = re.match(r"[" + ws + r"]*([A-Za-z][A-Za-z0-9_]*)[" + ws + r"]+in(?![A-Za-z0-9_])", src[start:tag.he])
            name = None
            node = None
            if not m:
                errors.append(LoadError(start, "expected '#each name in list'"))
                w = re.match(r"[" + ws + r"]*([A-Za-z0-9_]+)", src[start:tag.he])
                first = w.group(1) if w else None
                if first and first[0].isalpha() and first not in RESERVED and first not in ROOTS \
                        and first != "loop":
                    name = first
            else:
                name = m.group(1)
                npos = start + m.start(1)
                if name in RESERVED or name in ROOTS or name == "loop" or not name[0].isalpha():
                    errors.append(LoadError(npos, "%r cannot be a loop name" % name))
                node = expr_of(tag, start + m.end())
            stack.append({"kind": "each", "tag": tag, "name": name, "expr": node, "body": []})
            scope.append(name)
            scope.append("loop")
            continue
        if k == "endeach":
            if not stack or stack[-1]["kind"] != "each":
                errors.append(LoadError(tag.start, "/each without #each"))
                continue
            f = stack.pop()
            scope.pop()
            scope.pop()
            cur().append(("each", f["name"], f["expr"], f["body"], f["tag"].start))
            continue
        if k == "set":
            start = tag.hs + tag.name
            ts = _ws_end(src, start, tag.he)
            if ts >= tag.he:
                errors.append(LoadError(_ws_back(src, tag.he, tag.hs), "#set needs a target"))
                stack.append({"kind": "set", "tag": tag, "target": None, "body": []})
                continue
            te = _target_end(src, ts, tag.he)
            target = None
            if te == ts:
                errors.append(LoadError(ts, "bad #set target"))
                stack.append({"kind": "set", "tag": tag, "target": None, "body": []})
                continue
            # MORS Logic §2: the target runs to the first whitespace or `=`, and an invalid target is one load error,
            # at its first character, whatever characters it holds (`turn.x-y`, `turn.é`, `turn.x[0]`)
            parts = src[ts:te].split(".")
            root_name, keys = parts[0], parts[1:]
            bad = False
            if root_name in scope:
                errors.append(LoadError(ts, "a loop variable cannot be assigned"))
                bad = True
            elif root_name == "state" and check.state_target is not None and keys:
                msg = check.state_target(keys) if all(TARGET_KEY.match(kk) for kk in keys) else \
                    "a key is 1 to 64 characters of [A-Za-z0-9_]"
                if msg:
                    errors.append(LoadError(ts, msg))
                    bad = True
            elif root_name not in ("turn", "chat") or not keys:
                errors.append(LoadError(ts, "#set writes turn.<name> or chat.<name>"))
                bad = True
            elif not TARGET_NAME.match(keys[0]):
                errors.append(LoadError(ts, "a variable name is a name of at most 64 characters"))
                bad = True
            elif not all(TARGET_KEY.match(kk) for kk in keys[1:]):
                errors.append(LoadError(ts, "a key is 1 to 64 characters of [A-Za-z0-9_]"))
                bad = True
            elif root_name == "chat" and check.chat_vars is not None and keys[0] not in check.chat_vars:
                errors.append(LoadError(ts, "chat.%s is not declared" % keys[0], "undeclared_chat_variable"))
                bad = True
            if check.kind != "template":
                bad = True
            target = None if bad else (root_name, keys, src[ts:te], ts)
            if target is not None and targets is not None:
                targets.append((target, ts))
            after = _ws_end(src, te, tag.he)
            if after >= tag.he:
                stack.append({"kind": "set", "tag": tag, "target": target, "body": []})
                continue
            if src[after] == "=" and not src.startswith("==", after):
                vs = after + 1
                if _ws_end(src, vs, tag.he) >= tag.he:
                    errors.append(LoadError(_ws_back(src, tag.he, tag.hs), "#set needs a value"))
                    continue
                node = expr_of(tag, vs)
                cur().append(("set", target, node, ts))
                continue
            errors.append(LoadError(after, "expected '=' or the end of the tag"))
            # read as the block form, so that its /set still closes it
            stack.append({"kind": "set", "tag": tag, "target": None, "body": []})
            continue
        if k == "endset":
            if not stack or stack[-1]["kind"] != "set":
                errors.append(LoadError(tag.start, "/set without #set"))
                continue
            f = stack.pop()
            ts = f["target"][3] if f["target"] else f["tag"].start
            cur().append(("setblock", f["target"], f["body"], ts))
            continue
    for f in stack:
        errors.append(LoadError(f["tag"].start, "#%s is never closed" % f["kind"]))
    return root


# ---------------------------------------------------------------- values (§7.4, §7.6)

NUMERIC_RE = re.compile(r"[+-]?[0-9]+(\.[0-9]+)?\Z")


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def as_number(v):
    """A number from a number or a numeric string (§7.4), else None."""
    if is_num(v):
        return v
    if isinstance(v, str) and NUMERIC_RE.match(v):
        x = float(v)
        if math.isinf(x):
            return None
        return norm_num(x)
    return None


def truthy(v):
    if v is None or v is False:
        return False
    if is_num(v):
        return v != 0
    if isinstance(v, str):
        return not (v == "" or v == "0" or v.lower() == "false" and v.isascii())
    if isinstance(v, (list, dict)):
        return len(v) > 0
    return True


def values_equal(a, b):
    na, nb = as_number(a), as_number(b)
    if na is not None and nb is not None:
        return float(na) == float(nb)
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(values_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(values_equal(a[k], b[k]) for k in a)
    return False


def output_text(v):
    if v is None:
        return ""
    if v is True:
        return "true"
    if v is False:
        return "false"
    if is_num(v):
        return num_text(v)
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return ", ".join(output_text(x) for x in v)
    if isinstance(v, dict):
        return jcs(v)
    return str(v)


def u16len(s):
    return sum(2 if ord(c) > 0xFFFF else 1 for c in s)


def value_size(v, memo=None):
    """UTF-8 length of a value's output form (§7.8 `size`), without building it (shared parts counted once
    per occurrence, computed once)."""
    if isinstance(v, str):
        return len(v.encode("utf-8")) if len(v) * 4 > 64 else len(v.encode("utf-8"))
    if isinstance(v, list):
        memo = {} if memo is None else memo
        key = id(v)
        hit = memo.get(key)
        if hit is not None and hit[0] is v:
            return hit[1]
        total = 0
        for x in v:
            total += value_size(x, memo)
            if total > 4 * LIMIT_BYTES:
                break
        total += 2 * max(len(v) - 1, 0)
        memo[key] = (v, total)  # the reference keeps the id from being reused
        return total
    if isinstance(v, dict):
        if memo is None:
            return len(jcs(v).encode("utf-8"))
        key = id(v)
        hit = memo.get(key)
        if hit is not None and hit[0] is v:
            return hit[1]
        total = len(jcs(v).encode("utf-8"))
        memo[key] = (v, total)
        return total
    return len(output_text(v).encode("utf-8"))


def value_depth(v, memo):
    """Nesting depth of a value (MORS Logic §10: `[]` is one level, `[[]]` two; a scalar is 0), computed without
    recursion and memoised by identity (values are never mutated in place, and the memo keeps them alive)."""
    if not isinstance(v, (list, dict)):
        return 0
    hit = memo.get(id(v))
    if hit is not None and hit[0] is v:
        return hit[1]

    def kids(x):
        return x if isinstance(x, list) else x.values()

    def known(x):
        h = memo.get(id(x))
        return h is not None and h[0] is x

    stack = [(v, False)]
    while stack:
        x, done = stack.pop()
        if done:
            d = 0
            for c in kids(x):
                if isinstance(c, (list, dict)):
                    d = max(d, memo[id(c)][1])
            memo[id(x)] = (x, d + 1)
            continue
        if known(x):
            continue
        stack.append((x, True))
        for c in kids(x):
            if isinstance(c, (list, dict)) and not known(c):
                stack.append((c, False))
    return memo[id(v)][1]


def value_key(v, memo=None):
    """A key for 'the same value (JSON equality)' when merging identical reads (MORS Logic §4): numbers by value
    (`1` and `1.0` are one value, a boolean is not a number), lists and maps by their RFC 8785 text; a large list
    or map by a digest of that text, computed once per value (values are never mutated in place)."""
    if v is None or isinstance(v, bool):
        return ("b", v)
    if isinstance(v, (int, float)):
        try:
            return ("n", float(v))
        except OverflowError:
            return ("n", v)
    if isinstance(v, str):
        return ("s", v)
    if value_size(v) < 4096:
        return ("j", jcs(v))
    if memo is not None:
        hit = memo.get(id(v))
        if hit is not None and hit[0] is v:
            return hit[1]
    import hashlib
    key = ("h", hashlib.sha256(jcs(v).encode("utf-8")).hexdigest())
    if memo is not None:
        memo[id(v)] = (v, key)  # the reference keeps the id from being reused
    return key


def work_size(v):
    if isinstance(v, str):
        return u16len(v)
    if isinstance(v, list):
        return sum(work_size(x) for x in v) + len(v)
    if isinstance(v, dict):
        return sum(u16len(k) + work_size(x) for k, x in v.items())
    return 1


def type_name(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if is_num(v):
        return "number"
    if isinstance(v, str):
        return "text"
    if isinstance(v, list):
        return "list"
    return "map"


def fits_type(v, t):
    if t in (None, "any") or v is None:
        return True
    return type_name(v) == t


def keys_sorted(m):
    return sorted(m, key=lambda k: k.encode("utf-16-be"))


def path_key_text(k):
    """MORS Logic §4: the evaluated key of an index in a read `path`, in its RFC 8785 form (a number as §8 writes
    it, a string as its JSON string, `null`, and any other value as its canonical JSON)."""
    return jcs(k)


# ---------------------------------------------------------------- evaluator


class Unit:
    """Where an evaluation happens, for records and diagnostics: a block's `when` or `content`, a capture's
    `when`, a transform's `when` / `find` / `replace`."""

    def __init__(self, owner_kind, owner_id, unit, src, path, effect=None, on=None):
        self.owner_kind = owner_kind  # "block" | "capture" | "transform" | "option"
        self.owner_id = owner_id
        self.unit = unit
        self.src = src
        self.path = path
        self.effect = effect
        self.on = on


class Evaluator:
    """Evaluates expressions and templates for one assembly (shared counters: draws, loops, work)."""

    def __init__(self, roots, seed=0, state_level="S2", picks=None, chat_types=None, turn_types=None,
                 options=None, draws_before=0, loops_before=0, record_reads=True):
        self.roots = roots  # dict: name -> value (chat is the working copy)
        self.seed = seed
        self.state_level = state_level
        self.picks = picks if picks is not None else {}
        self.chat_types = chat_types or {}
        self.turn_types = turn_types or {}
        self.options = options or {}  # option id -> {"decl": option, "value": v, "active": bool}
        self.draws = draws_before
        self.loops = loops_before
        self.work = 0
        self.record_reads = record_reads
        self.reads = []
        self._read_index = {}
        self.writes = []
        self.draw_records = []
        self.pick_records = []
        self.diags = []
        self.staged_chat = {}  # var -> value after its last write
        self.staged_picks = {}
        self.unit = None
        self.tag_depth = 0
        self.host_fns = {}  # MORS Logic §11: functions a host adds (see Check.host_funcs)
        self.host_write = None  # MORS Preset 0.1 revision 16: `f(ev, root, keys, value, pos, text) -> made`

    # ---- records

    def diag(self, code, pos, message, data=None, level="warning"):
        d = {"code": code, "level": level, "message": message, "unit": self.unit, "pos_index": pos}
        if data:
            d["data"] = data
        self.diags.append(d)

    def type_warn(self, pos, message, reason=None):
        self.diag("logic.type", pos, message, {"reason": reason} if reason else None)

    def add_read(self, path, value, pos, pick=None):
        if not self.record_reads or self.unit is None:
            return
        # MORS Logic §4: identical reads (same `path` or `pick`, same `pos`, same value by JSON equality) are listed
        # once, at the first, with `count`
        memo = getattr(self, "_key_memo", None)
        if memo is None or len(memo) > 10000:
            memo = self._key_memo = {}
        key = (id(self.unit), path, pick, pos, value_key(value, memo))
        rec = self._read_index.get(key)
        if rec is not None:
            rec["count"] = rec.get("count", 1) + 1
            return
        # values are never mutated in place (writes replace them), so a reference is a snapshot
        rec = {"unit": self.unit, "path": path, "pick": pick, "value": value, "pos_index": pos}
        self._read_index[key] = rec
        self.reads.append(rec)

    def charge(self, n):
        self.work += n
        if self.work > LIMIT_WORK:
            raise Limit("work")

    def check_size(self, v):
        if isinstance(v, str):
            if len(v) * 4 > LIMIT_BYTES and len(v.encode("utf-8")) > LIMIT_BYTES:
                raise Limit("size")
        elif isinstance(v, (list, dict)):
            if value_size(v, self._size_memo) > LIMIT_BYTES:
                raise Limit("size")
        return v

    def check_built(self, v):
        """A value MORS Logic §10 bounds (a list literal, a `~`, a function result, the text of a block `#set`, a
        variable after each write): a list or map nested more than 64 levels deep exceeds `depth` (`[]` is one
        level), and its output form is bounded by `size`; a value that exceeds both reports `depth`."""
        if isinstance(v, (list, dict)) and value_depth(v, self._depth_memo) > LIMIT_DEPTH:
            raise Limit("depth")
        return self.check_size(v)

    @property
    def _size_memo(self):
        m = getattr(self, "_memo", None)
        if m is None or len(m) > 100000:
            m = self._memo = {}
        return m

    @property
    def _depth_memo(self):
        m = getattr(self, "_dmemo", None)
        if m is None or len(m) > 100000:
            m = self._dmemo = {}
        return m

    # ---- draws (§7.7)

    def next_draw(self):
        if self.draws >= LIMIT_DRAWS:
            raise Limit("draws")
        k = self.draws
        u = draw_u(self.seed, k)
        self.draws += 1
        return k, u

    def record_draw(self, k, fn, u, result, pos):
        self.draw_records.append({"index": k, "fn": fn, "u": u, "result": result, "unit": self.unit,
                                  "pos_index": pos})

    # ---- evaluation

    # MORS Logic §5 "one cause gives one warning": `_failed` is the node whose evaluation has just given the
    # `null` of a construct that reported `logic.type` (arithmetic, a member or index access, a call), or carried
    # such a `null` through arithmetic, prefix `-` or parentheses. Each of those constructs sets it at the end of
    # its own evaluation (to itself or to None), so `self._failed is operand` right after evaluating `operand`
    # holds exactly when that operand failed this time.
    _failed = None
    _tag_size = False  # set by `render` for a `transform` template (MORS Preset §7.8)

    def _failed_operand(self, node, v):
        return v is None and self._failed is node

    def eval(self, node):
        if node.lvl > LIMIT_DEPTH:
            raise Limit("depth")
        k = node.k
        if k == "lit":
            return node.a
        if k == "paren":
            v = self.eval(node.a)
            self._failed = node if self._failed_operand(node.a, v) else None
            return v
        if k == "list":
            v = [self.eval(x) for x in node.a]
            return self.check_built(v)
        if k == "chain":
            return self.eval_chain(node)
        if k == "vchain":
            v = self.scope_get(node.a)
            failed = False
            for seg in node.b:
                v, failed = self.step(v, seg)
            self._failed = node if failed else None
            return v
        if k == "var":
            return self.scope_get(node.a)
        if k == "member":
            base = self.eval(node.a)
            n0 = len(self.diags)
            v = self.member(base, node.b, node.pos)
            self._failed = node if (v is None and len(self.diags) > n0) else None
            return v
        if k == "index":
            base = self.eval(node.a)
            key = self.eval(node.b)
            n0 = len(self.diags)
            v = self.index(base, key, node.pos)
            self._failed = node if (v is None and len(self.diags) > n0) else None
            return v
        if k == "call":
            return self.call(node)
        if k == "neg":
            v = self.eval(node.a)
            if self._failed_operand(node.a, v):
                self._failed = node  # carried without a further warning
                return None
            n = as_number(v)
            if n is None:
                self.type_warn(node.pos, "'-' needs a number", "not_numeric")
                self._failed = node
                return None
            self._failed = None
            return norm_num(-n) if n != 0 else 0
        if k == "not":
            return not truthy(self.eval(node.a))
        if k == "and":
            return truthy(self.eval(node.a)) and truthy(self.eval(node.b))
        if k == "or":
            return truthy(self.eval(node.a)) or truthy(self.eval(node.b))
        if k == "tern":
            return self.eval(node.b) if truthy(self.eval(node.a)) else self.eval(node.c)
        if k == "cmp":
            return self.compare(node.a, self.eval(node.b), self.eval(node.c), node.pos)
        if k == "bin":
            a = self.eval(node.b)
            fa = self._failed_operand(node.b, a)
            b = self.eval(node.c)
            fb = self._failed_operand(node.c, b)
            if node.a == "~":
                return self.binary(node.a, a, b, node.pos)
            if fa or fb:
                self._failed = node  # one cause, one warning: carried through arithmetic
                return None
            n0 = len(self.diags)
            r = self.binary(node.a, a, b, node.pos)
            self._failed = node if (r is None and len(self.diags) > n0) else None
            return r
        if k == "root":
            return None
        raise ValueError(k)

    def scope_get(self, name):
        for frame in reversed(self.scopes):
            if name in frame:
                return frame[name]
        return None

    scopes = ()

    def eval_chain(self, node):
        root = node.a
        v = self.roots.get(root)
        if not node.b and root in ("turn", "chat") and isinstance(v, dict):
            # a writable root is updated in place by writes; a value read from it whole is a snapshot, so that
            # `{{#set turn.s = turn}}` stores what `turn` held, not a cycle
            v = dict(v)
        path = root
        failed = False  # the last access warned (MORS Logic §5, one cause gives one warning)
        for seg in node.b:
            if seg[0] == "m":
                n0 = len(self.diags)
                v = self.member(v, seg[1], seg[2])
                path += "." + seg[1]
            else:
                key = self.eval(seg[1])
                if seg[1].lvl > LIMIT_DEPTH:
                    raise Limit("depth")
                n0 = len(self.diags)
                v = self.index(v, key, seg[2])
                path += "[" + path_key_text(key) + "]"
            failed = v is None and len(self.diags) > n0
        self.add_read(path, v, node.pos)
        self._failed = node if failed else None
        return v

    def step(self, v, seg):
        """One access on a loop variable's value: (value, whether this access warned)."""
        if seg[0] == "m":
            n0 = len(self.diags)
            v = self.member(v, seg[1], seg[2])
        else:
            key = self.eval(seg[1])
            n0 = len(self.diags)
            v = self.index(v, key, seg[2])
        return v, (v is None and len(self.diags) > n0)

    def member(self, v, name, pos):
        if v is None:
            return None
        if isinstance(v, dict):
            return v.get(name)
        self.type_warn(pos, "'.%s' on a %s" % (name, type_name(v)), "member_of_non_map")
        return None

    def index(self, v, key, pos):
        if v is None:
            return None
        if isinstance(v, list):
            # MORS Logic §4, §6: an integer is a number or numeric string whose value is an integer
            # (`1`, `'1'`, `'+1'`, `'1.0'`)
            i = None
            n = as_number(key)
            if n is not None and float(n).is_integer():
                i = int(n)
            if i is None:
                self.type_warn(pos, "a list index must be an integer", "bad_index")
                return None
            if i < 0:
                i += len(v)
            return v[i] if 0 <= i < len(v) else None
        if isinstance(v, dict):
            if isinstance(key, str):
                return v.get(key)
            self.type_warn(pos, "a map key must be a string", "bad_index")
            return None
        self.type_warn(pos, "cannot index a %s" % type_name(v), "bad_index")
        return None

    def compare(self, op, a, b, pos):
        if op == "==":
            return values_equal(a, b)
        if op == "!=":
            return not values_equal(a, b)
        if op in ("in", "notin"):
            r = self.member_test(a, b, pos)
            if r is None:
                return False
            return r if op == "in" else not r
        na, nb = as_number(a), as_number(b)
        if na is None or nb is None:
            self.type_warn(pos, "ordering needs numbers", "not_numeric")
            return False
        return {"<": na < nb, "<=": na <= nb, ">": na > nb, ">=": na >= nb}[op]

    def member_test(self, x, coll, pos):
        if isinstance(coll, list):
            return any(values_equal(x, y) for y in coll)
        if isinstance(coll, dict):
            if x is None:
                return False
            if isinstance(x, str):
                return x in coll
            if is_num(x):
                return num_text(x) in coll
        elif isinstance(coll, str):
            if x is None:
                return False
            if isinstance(x, str):
                return x in coll
            if is_num(x):
                return num_text(x) in coll
        self.type_warn(pos, "'in' needs a list, map or text", "bad_membership")
        return None

    def binary(self, op, a, b, pos):
        if op == "~":
            s = output_text(a) + output_text(b)
            self.charge(u16len(s))
            return self.check_size(s)
        na, nb = as_number(a), as_number(b)
        if na is None or nb is None:
            self.type_warn(pos, "arithmetic needs numbers", "not_numeric")
            return None
        try:
            if op == "+":
                r = na + nb
            elif op == "-":
                r = na - nb
            elif op == "*":
                r = na * nb
            elif op == "/":
                if nb == 0:
                    self.type_warn(pos, "division by zero", "division_by_zero")
                    return None
                r = na / nb
            else:
                if nb == 0:
                    self.type_warn(pos, "remainder by zero", "division_by_zero")
                    return None
                r = math.fmod(na, nb)
        except OverflowError:
            r = math.inf
        r = float(r) if not isinstance(r, int) or abs(r) >= 2 ** 63 else r
        if isinstance(r, float) and (math.isinf(r) or math.isnan(r)):
            self.type_warn(pos, "result is not finite", "not_finite")
            return None
        if isinstance(r, int) and abs(r) > 2 ** 53:
            r = float(r)
        return norm_num(r)

    # ---- functions (§7.5)

    def call(self, node):
        name, args = node.a, node.b
        pos = node.pos
        # MORS Logic §10: `size` and `depth` bound the same values, every function result among them (a value read
        # from the host and passed through `get` or `default` too)
        if name == "default":
            x = self.eval(args[0])
            self.charge(work_size(x))
            if x is not None and x != "":
                self._failed = None
                return self.check_built(x)
            r = self.eval(args[1])
            self._failed = None  # `default` reports nothing itself
            return self.check_built(r)
        vals = [self.eval(a) for a in args]
        for v in vals:
            self.charge(work_size(v))
        fn = getattr(self, "fn_" + name, None)
        if fn is None:
            # a host function (MORS Logic §11): host_fns[name](evaluator, args, pos, node)
            hf = self.host_fns[name]
            fn = lambda a, p, nd: hf(self, a, p, nd)  # noqa: E731
        n0 = len(self.diags)
        r = fn(vals, pos, node)
        self._failed = node if (r is None and len(self.diags) > n0) else None
        return self.check_built(r)

    def bad(self, pos, msg):
        self.type_warn(pos, msg, "bad_argument")
        return None

    def fn_len(self, a, pos, node):
        v = a[0]
        if v is None:
            return 0
        if isinstance(v, str):
            return len(v)
        if isinstance(v, (list, dict)):
            return len(v)
        return self.bad(pos, "len of a %s" % type_name(v))

    def fn_has(self, a, pos, node):
        return truthy(a[0])

    def _str_args(self, a, pos, n):
        if not all(isinstance(x, str) for x in a[:n]):
            self.bad(pos, "text expected")
            return False
        return True

    def fn_lower(self, a, pos, node):
        if not self._str_args(a, pos, 1):
            return None
        return a[0].lower()  # full, locale-independent mappings, as ECMAScript toLowerCase

    def fn_upper(self, a, pos, node):
        if not self._str_args(a, pos, 1):
            return None
        return a[0].upper()

    def fn_trim(self, a, pos, node):
        if not self._str_args(a, pos, 1):
            return None
        return js_trim(a[0])

    def fn_contains(self, a, pos, node):
        return a[1] in a[0] if self._str_args(a, pos, 2) else None

    def fn_starts_with(self, a, pos, node):
        return a[0].startswith(a[1]) if self._str_args(a, pos, 2) else None

    def fn_ends_with(self, a, pos, node):
        return a[0].endswith(a[1]) if self._str_args(a, pos, 2) else None

    def fn_replace(self, a, pos, node):
        if not self._str_args(a, pos, 3):
            return None
        s, x, y = a
        if x == "":
            return s
        cnt = s.count(x)
        if cnt and (len(s) + cnt * (len(y) - len(x))) * 1 > LIMIT_BYTES:
            r = s.replace(x, y)
            self.check_size(r)
            return r
        return s.replace(x, y)

    def fn_matches(self, a, pos, node):
        s, p = a
        if not isinstance(s, str) or not isinstance(p, str):
            return self.bad(pos, "matches needs text")
        if jsregex.matches_problem(p):
            self.type_warn(pos, "pattern not allowed in matches()", "bad_pattern")
            return False
        try:
            return jsregex.compile_js(p, "u").search(s) is not None
        except Exception:
            self.type_warn(pos, "pattern does not compile", "bad_pattern")
            return False

    def fn_split(self, a, pos, node):
        if not self._str_args(a, pos, 2):
            return None
        s, sep = a
        if sep == "":
            return list(s)
        return s.split(sep)

    def fn_join(self, a, pos, node):
        lst, sep = a
        if not isinstance(lst, list) or not isinstance(sep, str):
            return self.bad(pos, "join needs a list and a text")
        total = sum(value_size(x) for x in lst) + len(sep.encode("utf-8")) * max(len(lst) - 1, 0)
        if total > LIMIT_BYTES:
            raise Limit("size")
        return sep.join(output_text(x) for x in lst)

    def fn_number(self, a, pos, node):
        return as_number(a[0])

    def fn_text(self, a, pos, node):
        return output_text(a[0])

    def fn_round(self, a, pos, node):
        n = as_number(a[0])
        d = as_number(a[1]) if len(a) > 1 else 0
        if n is None or d is None or not float(d).is_integer():
            return self.bad(pos, "round needs numbers")
        r = _round_half_away(_double(n), int(d))
        if r is None:
            return self.bad(pos, "round: the result is not finite")
        return norm_num(r)

    def _minmax(self, a, pos, f):
        items = a[0] if (len(a) == 1 and isinstance(a[0], list)) else a
        if not items:
            return None
        nums = [as_number(x) for x in items]
        if any(n is None for n in nums):
            return self.bad(pos, "min/max need numbers")
        return f(nums)

    def fn_min(self, a, pos, node):
        return self._minmax(a, pos, min)

    def fn_max(self, a, pos, node):
        return self._minmax(a, pos, max)

    def fn_abs(self, a, pos, node):
        n = as_number(a[0])
        if n is None:
            return self.bad(pos, "abs needs a number")
        return abs(n)

    def fn_push(self, a, pos, node):
        lst, x = a
        if not isinstance(lst, list):
            return self.bad(pos, "push needs a list")
        return _copy(lst) + [_copy(x)]

    def fn_remove(self, a, pos, node):
        lst, x = a
        if not isinstance(lst, list):
            return self.bad(pos, "remove needs a list")
        return [_copy(y) for y in lst if not values_equal(y, x)]

    def fn_slice(self, a, pos, node):
        lst = a[0]
        if not isinstance(lst, list):
            return self.bad(pos, "slice needs a list")
        n = len(lst)
        s = as_number(a[1])
        e = as_number(a[2]) if len(a) > 2 and a[2] is not None else n
        if s is None or e is None or not float(s).is_integer() or not float(e).is_integer():
            return self.bad(pos, "slice needs integer bounds")
        s, e = int(s), int(e)
        if s < 0:
            s += n
        if e < 0:
            e += n
        s = min(max(s, 0), n)
        e = min(max(e, 0), n)
        return _copy(lst[s:e]) if isinstance(lst, list) else lst[s:e]

    def fn_keys(self, a, pos, node):
        if not isinstance(a[0], dict):
            return self.bad(pos, "keys needs a map")
        return keys_sorted(a[0])

    def fn_get(self, a, pos, node):
        m, k = a[0], a[1]
        if not isinstance(m, dict):
            return self.bad(pos, "get needs a map")
        if not isinstance(k, str):
            return self.bad(pos, "get needs a text key")
        if k in m:
            return m[k]
        return a[2] if len(a) > 2 else None

    def fn_choice_label(self, a, pos, node):
        o = self.options.get(a[0])
        if not o:
            return None
        # MORS Preset §7.5: the choice whose value equals `value` by MORS Logic §5 (`1` finds the choice "1")
        for c in o["decl"].get("choices", []):
            if values_equal(c.get("value"), a[1]):
                return c.get("label")
        return self.bad(pos, "%r is not a value of %s" % (a[1], a[0]))

    def fn_choice_text(self, a, pos, node):
        o = self.options.get(a[0])
        if not o or not o.get("active", True):
            return ""
        v = o["value"]
        sel = v if isinstance(v, list) else ([] if v is None else [v])
        decl = o["decl"]
        # a choice is selected when its value equals (MORS Logic §5) the selection or an item of it
        texts = [c["text"] for c in decl.get("choices", [])
                 if "text" in c and any(values_equal(c.get("value"), s) for s in sel)]
        return decl.get("separator", "\n\n").join(texts)

    # random functions

    def fn_random(self, a, pos, node):
        items = a[0] if (len(a) == 1 and isinstance(a[0], list)) else a
        if not items:
            return self.bad(pos, "random needs at least one value")
        k, u = self.next_draw()
        r = items[int(u * len(items))]
        self.record_draw(k, "random", u, r, pos)
        return r

    def fn_weighted(self, a, pos, node):
        items, ws = a
        if not isinstance(items, list) or not isinstance(ws, list) or not items or len(items) != len(ws):
            return self.bad(pos, "weighted needs two lists of the same length")
        nums = [as_number(w) for w in ws]
        if any(n is None or n < 0 for n in nums):
            return self.bad(pos, "weights must be non-negative numbers")
        # MORS Logic §9: the total is the sum of the weights in order, in doubles; a zero total or one that is
        # not finite is a degenerate call (no draw)
        ws_d = [_double(n) for n in nums]
        total = 0.0
        for w in ws_d:
            total += w
        if total == 0 or not math.isfinite(total):
            return self.bad(pos, "the total of the weights is zero or not finite")
        k, u = self.next_draw()
        acc = 0.0
        r = None
        for it, w in zip(items, ws_d):
            acc += w
            if acc > u * total:
                r = it
                break
        else:
            # through rounding no cumulative weight exceeds u * total: the last element with a positive weight
            r = next(it for it, w in reversed(list(zip(items, ws_d))) if w > 0)
        self.record_draw(k, "weighted", u, r, pos)
        return r

    def fn_randint(self, a, pos, node):
        lo, hi = as_number(a[0]), as_number(a[1])
        if lo is None or hi is None or not float(lo).is_integer() or not float(hi).is_integer() or lo > hi:
            return self.bad(pos, "randint needs integers lo <= hi")
        # MORS Logic §9: `lo + floor(u * (hi - lo + 1))` in doubles; a width that is not finite is degenerate
        lo_d, hi_d = _double(lo), _double(hi)
        width = hi_d - lo_d + 1.0
        if not math.isfinite(width):
            return self.bad(pos, "randint: hi - lo + 1 is not finite")
        k, u = self.next_draw()
        r = norm_num(lo_d + math.floor(u * width))
        self.record_draw(k, "randint", u, r, pos)
        return r

    def fn_roll(self, a, pos, node):
        d = a[0]
        m = re.match(r"([0-9]+)?d([0-9]+)([+-][0-9]+)?\Z", d) if isinstance(d, str) else None
        if not m:
            return self.bad(pos, "bad dice notation")
        n = int(m.group(1)) if m.group(1) else 1
        s = int(m.group(2))
        mod = int(m.group(3)) if m.group(3) else 0
        if not (1 <= n <= 100 and 1 <= s <= 1000 and abs(mod) <= 1000):
            return self.bad(pos, "dice out of range")
        total = 0
        for _ in range(n):
            k, u = self.next_draw()
            die = 1 + int(u * s)
            self.record_draw(k, "roll", u, die, pos)
            total += die
        return total + mod

    def fn_pick(self, a, pos, node):
        lst, key = a
        if not isinstance(key, str):
            return self.bad(pos, "pick needs a text key")
        if not isinstance(lst, list) or not lst:
            return self.bad(pos, "pick needs a non-empty list")
        staging = self.state_level in ("S1", "S2")
        if staging and key in self.picks:
            held = self.picks[key]
            if any(values_equal(held, x) for x in lst):
                self.add_read(None, held, pos, pick=key)
                return held
        k, u = self.next_draw()
        r = lst[int(u * len(lst))]
        self.record_draw(k, "pick", u, r, pos)
        if staging:
            self.picks[key] = _copy(r)
            self.staged_picks[key] = _copy(r)
            self.pick_records.append({"key": key, "value": _copy(r), "unit": self.unit, "pos_index": pos})
        return r

    # ---- templates

    def render(self, tmpl, unit, extra_scope=None):
        """Evaluate a template; returns its output text. May raise Limit."""
        self.unit = unit
        self.scopes = [extra_scope or {}]
        self.tag_depth = 0
        # MORS Preset §7.8 (FORMAT, the `transform` kind): `size` bounds the text of each transform tag
        self._tag_size = getattr(tmpl, "kind", "template") == "transform"
        out = _Out("output")
        self._render_nodes(tmpl.nodes, out)
        s = "".join(out)
        if len(s) * 4 > LIMIT_BYTES and len(s.encode("utf-8")) > LIMIT_BYTES:
            raise Limit("output")
        return s

    def _render_nodes(self, nodes, out):
        for n in nodes:
            k = n[0]
            if k == "text":
                out.add(n[1])
            elif k == "out":
                v = self.eval(n[1])
                if self._tag_size:
                    self.check_size(v)
                out.add(output_text(v))
            elif k == "if":
                self._enter()
                for cond, body in n[1]:
                    if truthy(self.eval(cond)):
                        self._render_nodes(body, out)
                        break
                else:
                    if n[2] is not None:
                        self._render_nodes(n[2], out)
                self.tag_depth -= 1
            elif k == "each":
                self._enter()
                coll = self.eval(n[2])
                if isinstance(coll, dict):
                    items = [coll[kk] for kk in keys_sorted(coll)]
                elif isinstance(coll, list):
                    items = coll
                else:
                    self.type_warn(n[4], "#each needs a list or a map", "not_iterable")
                    items = []
                total = len(items)
                for idx, it in enumerate(items):
                    self.loops += 1
                    if self.loops > LIMIT_LOOPS:
                        raise Limit("loops")
                    frame = {n[1]: it, "loop": {"index": idx, "first": idx == 0, "last": idx == total - 1,
                                                "length": total}}
                    self.scopes.append(frame)
                    self._render_nodes(n[3], out)
                    self.scopes.pop()
                self.tag_depth -= 1
            elif k == "set":
                v = self.eval(n[2])
                self.write(n[1], v, n[3])
            elif k == "setblock":
                self._enter()
                buf = _Out("size")
                self._render_nodes(n[2], buf)
                v = js_trim("".join(buf))
                self.check_size(v)
                self.tag_depth -= 1
                self.write(n[1], v, n[3])

    def _enter(self):
        self.tag_depth += 1
        if self.tag_depth > LIMIT_DEPTH:
            raise Limit("depth")


    def write(self, target, v, pos):
        """`#set` (Preset §7.1 targets, §9.3 staging)."""
        if target is None:
            return
        root, keys, text, _ = target
        if self.host_write is not None:
            # MORS Preset 0.1 revision 16: the host applies the write (MORS State §5.2: conformed, refused when its
            # value does not fit, staged with the snapshot as its base); it returns whether the write was made
            if self.host_write(self, root, keys, v, pos, text):
                self.writes.append({"target": text, "value": v, "staged": root != "turn", "unit": self.unit,
                                    "pos_index": pos})
            return
        store = self.roots["turn"] if root == "turn" else self.roots["chat"]
        name = keys[0]
        if len(keys) == 1:
            store[name] = v
        else:
            # copy the maps along the key path (shallow), so earlier references stay unchanged
            cur = store.get(name)
            if cur is None:
                cur = {}
            elif not isinstance(cur, dict):
                self.type_warn(pos, "%s is not a map" % name, "path")
                return
            else:
                cur = dict(cur)
            top = cur
            for kk in keys[1:-1]:
                nxt = top.get(kk)
                if nxt is None:
                    nxt = {}
                elif not isinstance(nxt, dict):
                    self.type_warn(pos, "a non-map is in the way of %s" % text, "path")
                    return
                else:
                    nxt = dict(nxt)
                top[kk] = nxt
                top = nxt
            top[keys[-1]] = v
            store[name] = cur
        types = self.turn_types if root == "turn" else self.chat_types
        if len(keys) == 1 and not fits_type(v, types.get(name)):
            self.type_warn(pos, "%s is declared %s" % (text, types.get(name)), "declared_type")
        # MORS Logic §10: a variable is bounded after each write to it, as a whole, also for a write into a key
        # path, by `depth` and `size` alike (a value copied from the host and stored is bounded too)
        self.check_built(store[name])
        staged = root == "chat"
        if staged:
            self.staged_chat[name] = store[name]
        self.writes.append({"target": text, "value": v, "staged": staged, "unit": self.unit,
                            "pos_index": pos})


class _Out(list):
    """Output buffer that enforces the 1 MiB bound: `output` for a block, `size` for a #set body."""

    def __init__(self, limit_name):
        super().__init__()
        self.limit_name = limit_name
        self.n = 0
        self.bytes = None

    def add(self, s):
        self.append(s)
        self.n += len(s)
        if self.n * 4 > LIMIT_BYTES:
            if self.bytes is None:
                self.bytes = len("".join(self).encode("utf-8"))
            else:
                self.bytes += len(s.encode("utf-8"))
            if self.bytes > LIMIT_BYTES:
                raise Limit(self.limit_name)


def _double(n):
    """A number as an IEEE-754 double (an integer too large for one becomes infinite)."""
    try:
        return float(n)
    except OverflowError:
        return math.inf if n > 0 else -math.inf


def _round_half_away(x, digits):
    """MORS Logic §6 `round`: half away from zero on the exact binary value of `x`, to `digits` decimal places
    (negative allowed). Returns a double, or None when the result is not finite."""
    from decimal import Decimal, ROUND_HALF_UP, localcontext
    if x == 0 or not math.isfinite(x):
        return x if math.isfinite(x) else None
    exact = Decimal(x)  # exact: a double has at most 1074 decimal places and 309 integer digits
    places = -exact.as_tuple().exponent
    if digits >= places:
        return x  # already exact at that many places
    if digits < 0 and -digits > exact.adjusted() + 1:
        return 0  # every digit is below the rounding unit, and half of it is not reached
    with localcontext() as ctx:
        ctx.prec = 2200
        ctx.Emax = 999999
        ctx.Emin = -999999
        r = exact.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    f = float(r)
    if not math.isfinite(f):
        return None
    return f if f != 0 else 0


def _jsonable(v):
    return v is None or isinstance(v, (bool, int, float, str, list, dict))


def _copy(v):
    if isinstance(v, list):
        return [_copy(x) for x in v]
    if isinstance(v, dict):
        return {k: _copy(x) for k, x in v.items()}
    return v


def _simple_lower(c):
    lc = c.lower()
    return lc if len(lc) == 1 else c


def _js_upper(s):
    return s.upper()
