"""ECMAScript 2018 regular expressions for captures, transforms and `matches()`.

- `parse(pattern, unicode_mode)` reads ECMAScript pattern syntax into a small tree. With
  `unicode_mode=True` it applies the syntax rules of the `u` flag (no Annex B forms), which is what the
  portable profile asks for (Preset §10.4). With `False` it accepts the common Annex B forms, so that a
  non-portable pattern can still run.
- `portable_problem(pattern, flags)`: the reason a pattern fails the portable profile (Preset §10.4), or None.
- `matches_problem(pattern)`: the reason `matches()` refuses a pattern (Preset §7.5), or None.
- `compile_js(pattern, flags)`: a compiled matcher with ECMAScript semantics for `.`, `\\d`, `\\w`, `\\s`,
  `\\b`, `^` and `$` (translated to the `regex` module's syntax).
- `utf16_spans`: match positions in UTF-16 code units (Preset §9.4).
"""
import regex as _re

SYNTAX_CHARS = set("^$\\.*+?()[]{}|")
JS_WS_CLASS = ("\\t\\n\\x0b\\x0c\\r \\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff")
LINE_TERM = "\\n\\r\\u2028\\u2029"


class RegexSyntaxError(Exception):
    def __init__(self, msg, pos=0):
        super().__init__(msg)
        self.pos = pos


# ---------------------------------------------------------------- Unicode property escapes (MORS Logic §7)
#
# Property names and values in `\p{…}` / `\P{…}` are those ECMAScript defines for the `u` flag, case-sensitive, from
# the current edition (ECMA-262: binary properties, General_Category values, Script values; since ES2018 that adds
# Extended_Pictographic; properties of strings need the `v` flag and are not allowed). A name alone must be a
# General_Category value or a binary property; a script needs `Script=`, `sc=`, `Script_Extensions=` or `scx=`.
# Spellings checked one by one against V8 (Node 24, ICU 78.3, Unicode 17.0), which matches names exactly.

# binary properties: the long name first, then its aliases
_BINARY_TABLE = (
    "ASCII|ASCII_Hex_Digit AHex|Alphabetic Alpha|Any|Assigned|Bidi_Control Bidi_C|Bidi_Mirrored Bidi_M|"
    "Case_Ignorable CI|Cased|Changes_When_Casefolded CWCF|Changes_When_Casemapped CWCM|"
    "Changes_When_Lowercased CWL|Changes_When_NFKC_Casefolded CWKCF|Changes_When_Titlecased CWT|"
    "Changes_When_Uppercased CWU|Dash|Default_Ignorable_Code_Point DI|Deprecated Dep|Diacritic Dia|Emoji|"
    "Emoji_Component EComp|Emoji_Modifier EMod|Emoji_Modifier_Base EBase|Emoji_Presentation EPres|"
    "Extended_Pictographic ExtPict|Extender Ext|Grapheme_Base Gr_Base|Grapheme_Extend Gr_Ext|Hex_Digit Hex|"
    "IDS_Binary_Operator IDSB|IDS_Trinary_Operator IDST|ID_Continue IDC|ID_Start IDS|Ideographic Ideo|"
    "Join_Control Join_C|Logical_Order_Exception LOE|Lowercase Lower|Math|Noncharacter_Code_Point NChar|"
    "Pattern_Syntax Pat_Syn|Pattern_White_Space Pat_WS|Quotation_Mark QMark|Radical|Regional_Indicator RI|"
    "Sentence_Terminal STerm|Soft_Dotted SD|Terminal_Punctuation Term|Unified_Ideograph UIdeo|Uppercase Upper|"
    "Variation_Selector VS|White_Space space|XID_Continue XIDC|XID_Start XIDS"
)
# General_Category values: the short value first, then its aliases (PropertyValueAliases spelling)
_GC_TABLE = (
    "C Other|Cc Control cntrl|Cf Format|Cn Unassigned|Co Private_Use|Cs Surrogate|L Letter|LC Cased_Letter|"
    "Ll Lowercase_Letter|Lm Modifier_Letter|Lo Other_Letter|Lt Titlecase_Letter|Lu Uppercase_Letter|"
    "M Mark Combining_Mark|Mc Spacing_Mark|Me Enclosing_Mark|Mn Nonspacing_Mark|N Number|Nd Decimal_Number digit|"
    "Nl Letter_Number|No Other_Number|P Punctuation punct|Pc Connector_Punctuation|Pd Dash_Punctuation|"
    "Pe Close_Punctuation|Pf Final_Punctuation|Pi Initial_Punctuation|Po Other_Punctuation|Ps Open_Punctuation|"
    "S Symbol|Sc Currency_Symbol|Sk Modifier_Symbol|Sm Math_Symbol|So Other_Symbol|Z Separator|"
    "Zl Line_Separator|Zp Paragraph_Separator|Zs Space_Separator"
)
# Script (and Script_Extensions) values, every spelling (Unicode 17.0; Katakana_Or_Hiragana is not one)
_SCRIPT_TABLE = (
    "Adlam Adlm|Ahom|Anatolian_Hieroglyphs Hluw|Arabic Arab|Armenian Armn|Avestan Avst|Balinese Bali|Bamum Bamu|"
    "Bassa_Vah Bass|Batak Batk|Bengali Beng|Beria_Erfe Berf|Bhaiksuki Bhks|Bopomofo Bopo|Brahmi Brah|"
    "Braille Brai|Buginese Bugi|Buhid Buhd|Canadian_Aboriginal Cans|Carian Cari|Caucasian_Albanian Aghb|"
    "Chakma Cakm|Cham|Cherokee Cher|Chorasmian Chrs|Common Zyyy|Coptic Copt Qaac|Cuneiform Xsux|Cypriot Cprt|"
    "Cypro_Minoan Cpmn|Cyrillic Cyrl|Deseret Dsrt|Devanagari Deva|Dives_Akuru Diak|Dogra Dogr|Duployan Dupl|"
    "Egyptian_Hieroglyphs Egyp|Elbasan Elba|Elymaic Elym|Ethiopic Ethi|Garay Gara|Georgian Geor|Glagolitic Glag|"
    "Gothic Goth|Grantha Gran|Greek Grek|Gujarati Gujr|Gunjala_Gondi Gong|Gurmukhi Guru|Gurung_Khema Gukh|"
    "Hangul Hang|Hani Han|Hanifi_Rohingya Rohg|Hanunoo Hano|Hatran Hatr|Hebrew Hebr|Hiragana Hira|"
    "Imperial_Aramaic Armi|Inherited Qaai Zinh|Inscriptional_Pahlavi Phli|Inscriptional_Parthian Prti|"
    "Javanese Java|Kaithi Kthi|Kannada Knda|Katakana Kana|Kawi|Kayah_Li Kali|Kharoshthi Khar|"
    "Khitan_Small_Script Kits|Khmer Khmr|Khojki Khoj|Khudawadi Sind|Kirat_Rai Krai|Laoo Lao|Latin Latn|"
    "Lepcha Lepc|Limbu Limb|Linear_A Lina|Linear_B Linb|Lisu|Lycian Lyci|Lydian Lydi|Mahajani Mahj|Makasar Maka|"
    "Malayalam Mlym|Mandaic Mand|Manichaean Mani|Marchen Marc|Masaram_Gondi Gonm|Medefaidrin Medf|"
    "Meetei_Mayek Mtei|Mende_Kikakui Mend|Meroitic_Cursive Merc|Meroitic_Hieroglyphs Mero|Modi|Mongolian Mong|"
    "Mroo Mro|Multani Mult|Myanmar Mymr|Nabataean Nbat|Nag_Mundari Nagm|Nandinagari Nand|New_Tai_Lue Talu|Newa|"
    "Nkoo Nko|Nushu Nshu|Nyiakeng_Puachue_Hmong Hmnp|Ogham Ogam|Ol_Chiki Olck|Ol_Onal Onao|Old_Hungarian Hung|"
    "Old_Italic Ital|Old_North_Arabian Narb|Old_Permic Perm|Old_Persian Xpeo|Old_Sogdian Sogo|"
    "Old_South_Arabian Sarb|Old_Turkic Orkh|Old_Uyghur Ougr|Oriya Orya|Osage Osge|Osmanya Osma|Pahawh_Hmong Hmng|"
    "Palmyrene Palm|Pau_Cin_Hau Pauc|Phags_Pa Phag|Phoenician Phnx|Plrd Miao|Psalter_Pahlavi Phlp|Rejang Rjng|"
    "Runic Runr|Samaritan Samr|Saurashtra Saur|Sharada Shrd|Shavian Shaw|Siddham Sidd|Sidetic Sidt|"
    "SignWriting Sgnw|Sinhala Sinh|Sogdian Sogd|Sora_Sompeng Sora|Soyombo Soyo|Sundanese Sund|Sunuwar Sunu|"
    "Syloti_Nagri Sylo|Syriac Syrc|Tagalog Tglg|Tagbanwa Tagb|Tai_Le Tale|Tai_Tham Lana|Tai_Viet Tavt|"
    "Tai_Yo Tayo|Takri Takr|Tamil Taml|Tangsa Tnsa|Tangut Tang|Telugu Telu|Thaana Thaa|Thai|Tibetan Tibt|"
    "Tifinagh Tfng|Tirhuta Tirh|Todhri Todr|Tolong_Siki Tols|Toto|Tulu_Tigalari Tutg|Ugaritic Ugar|Unknown Zzzz|"
    "Vaii Vai|Vithkuqi Vith|Wancho Wcho|Warang_Citi Wara|Yezidi Yezi|Yiii Yi|Zanabazar_Square Zanb"
)


def _alias_map(table):
    out = {}
    for group in table.split("|"):
        names = group.split()
        for n in names:
            out[n] = names[0]
    return out


BINARY_PROPERTIES = _alias_map(_BINARY_TABLE)  # spelling -> long name
GC_VALUES = _alias_map(_GC_TABLE)  # spelling -> short value
SCRIPT_VALUES = frozenset(_alias_map(_SCRIPT_TABLE))
NONBINARY_PROPERTIES = {"General_Category": "gc", "gc": "gc", "Script": "sc", "sc": "sc",
                        "Script_Extensions": "scx", "scx": "scx"}


def resolve_property(text):
    """The inside of `\\p{…}` as ECMAScript reads it under `u` (MORS Logic §7): ("gc", short value),
    ("sc" | "scx", value) or ("bin", long name); None when it names no property ECMAScript allows."""
    if "=" in text:
        name, value = text.split("=", 1)
        kind = NONBINARY_PROPERTIES.get(name)
        if kind == "gc" and value in GC_VALUES:
            return ("gc", GC_VALUES[value])
        if kind in ("sc", "scx") and value in SCRIPT_VALUES:
            return (kind, value)
        return None
    if text in GC_VALUES:
        return ("gc", GC_VALUES[text])
    if text in BINARY_PROPERTIES:
        return ("bin", BINARY_PROPERTIES[text])
    return None


_CWKCF = None


def _cwkcf_ranges():
    """Changes_When_NFKC_Casefolded, which the `regex` module lacks: code points whose NFKC_Casefold mapping
    (NFKC, full case folding, NFKC again, Default_Ignorable_Code_Point removed, to closure) differs from them.
    Built once (about 2 s) from Python's `unicodedata` and the matcher's own Default_Ignorable_Code_Point and
    Changes_When_Casefolded data (newer than `unicodedata`, so letters added since are not missed). Returns
    [(lo, hi), ...]."""
    global _CWKCF
    if _CWKCF is not None:
        return _CWKCF
    import unicodedata
    di = _re.compile(r"\p{Default_Ignorable_Code_Point}|\p{Changes_When_Casefolded}")
    norm = unicodedata.normalize
    cat = unicodedata.category
    ranges = []
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        c = chr(cp)
        if di.match(c):
            changed = True
        elif cat(c) == "Cn":
            changed = False
        else:
            s = c
            for _ in range(4):
                t = _DI.sub("", norm("NFKC", norm("NFKC", s).casefold()))
                if t == s:
                    break
                s = t
            changed = s != c
        if changed:
            if ranges and ranges[-1][1] == cp - 1:
                ranges[-1][1] = cp
            else:
                ranges.append([cp, cp])
    _CWKCF = [tuple(r) for r in ranges]
    return _CWKCF


_DI = _re.compile(r"\p{Default_Ignorable_Code_Point}")


def _ranges_text(ranges):
    return "".join("\\U%08x" % a if a == b else "\\U%08x-\\U%08x" % (a, b) for a, b in ranges)


def _complement(ranges):
    out = []
    nxt = 0
    for a, b in ranges:
        if a > nxt:
            out.append((nxt, a - 1))
        nxt = b + 1
    if nxt <= 0x10FFFF:
        out.append((nxt, 0x10FFFF))
    return out


def _prop_class_text(negated, text):
    """`\\p{text}` / `\\P{text}` for the matcher, usable inside or outside a set: explicit property and value
    names (`\\p{digit}` is gc=Nd in ECMAScript, not a POSIX class), and ranges where the matcher has no data."""
    kind, value = resolve_property(text)
    if kind == "bin" and value == "Changes_When_NFKC_Casefolded":
        r = _cwkcf_ranges()
        return _ranges_text(_complement(r) if negated else r)
    if kind == "gc":
        inner = "gc=" + value
    elif kind == "sc":
        inner = "Script=" + value
    elif kind == "scx":
        inner = "Script_Extensions=" + value
    else:
        inner = value
    return ("\\P{%s}" if negated else "\\p{%s}") % inner


# Tree nodes are tuples:
#   ("alt", [seq, ...])           disjunction
#   ("seq", [term, ...])          alternative
#   ("char", c)                   one literal code point
#   ("dot",)                      .
#   ("esc", letter)               \d \D \s \S \w \W
#   ("prop", negated, name)       \p{..} / \P{..}
#   ("class", negated, items)     [...] items: ("char", c) | ("range", a, b) | ("esc", l) | ("prop", n, name)
#   ("group", kind, name, body)   kind: "cap" | "named" | "nc"
#   ("look", kind, body)          kind: "=" | "!" | "<=" | "<!"
#   ("assert", which)             "^" | "$" | "b" | "B"
#   ("backref", n_or_name)
#   ("quant", min, max_or_None, lazy, braced, body)


class _Parser:
    def __init__(self, p, u):
        self.p = p
        self.i = 0
        self.u = u
        self.uses_u_escape = False
        self.ngroups = 0
        self.names = set()
        self.backrefs = []

    def peek(self, k=0):
        j = self.i + k
        return self.p[j] if j < len(self.p) else ""

    def error(self, msg):
        raise RegexSyntaxError(msg, self.i)

    def parse(self):
        self._count_groups()
        node = self.disjunction()
        if self.i < len(self.p):
            self.error("unexpected ')'" if self.peek() == ")" else "unexpected character")
        for b in self.backrefs:
            if isinstance(b, str) and b not in self.names:
                raise RegexSyntaxError("unknown group name", 0)
            if isinstance(b, int) and self.u and b > self.ngroups_total:
                raise RegexSyntaxError("backreference to a missing group", 0)
        return node

    def _count_groups(self):
        # count capturing groups first, for \N disambiguation (Annex B)
        n, i, in_cls = 0, 0, False
        p = self.p
        while i < len(p):
            c = p[i]
            if c == "\\":
                i += 2
                continue
            if in_cls:
                if c == "]":
                    in_cls = False
            elif c == "[":
                in_cls = True
            elif c == "(":
                if i + 1 < len(p) and p[i + 1] == "?":
                    if p.startswith("(?<", i) and not p.startswith("(?<=", i) and not p.startswith("(?<!", i):
                        n += 1
                else:
                    n += 1
            i += 1
        self.ngroups_total = n

    def disjunction(self):
        alts = [self.alternative()]
        while self.peek() == "|":
            self.i += 1
            alts.append(self.alternative())
        return alts[0] if len(alts) == 1 else ("alt", alts)

    def alternative(self):
        terms = []
        while self.i < len(self.p) and self.peek() not in ("|", ")"):
            terms.append(self.term())
        return ("seq", terms)

    def term(self):
        start = self.i
        c = self.peek()
        if c == "^":
            self.i += 1
            return ("assert", "^")
        if c == "$":
            self.i += 1
            return ("assert", "$")
        if c == "\\" and self.peek(1) in ("b", "B"):
            self.i += 2
            return ("assert", self.p[self.i - 1])
        if c == "(" and self.peek(1) == "?":
            for kind in ("=", "!", "<=", "<!"):
                if self.p.startswith("(?" + kind, self.i):
                    self.i += 2 + len(kind)
                    body = self.disjunction()
                    if self.peek() != ")":
                        self.error("unterminated group")
                    self.i += 1
                    node = ("look", kind, body)
                    if kind in ("=", "!") and not self.u and self._at_quantifier():
                        return self.quantifier(node)  # Annex B: quantified lookahead
                    return node
        atom = self.atom()
        if self._at_quantifier():
            return self.quantifier(atom)
        if self.peek() == "{" and self.u:
            self.error("lone '{'")
        return atom

    def _at_quantifier(self):
        c = self.peek()
        if c in ("*", "+", "?"):
            return True
        if c == "{":
            return _re.match(r"\{[0-9]+(,[0-9]*)?\}", self.p[self.i:]) is not None
        return False

    def quantifier(self, atom):
        c = self.peek()
        braced = False
        if c == "*":
            lo, hi = 0, None
            self.i += 1
        elif c == "+":
            lo, hi = 1, None
            self.i += 1
        elif c == "?":
            lo, hi = 0, 1
            self.i += 1
        else:
            m = _re.match(r"\{([0-9]+)(,([0-9]*))?\}", self.p[self.i:])
            lo = int(m.group(1))
            hi = lo if m.group(2) is None else (int(m.group(3)) if m.group(3) else None)
            if hi is not None and hi < lo:
                self.error("numbers out of order in quantifier")
            self.i += len(m.group(0))
            braced = True
        lazy = False
        if self.peek() == "?":
            lazy = True
            self.i += 1
        if atom[0] == "assert" or (atom[0] == "look" and self.u):
            self.error("nothing to repeat")
        if self._at_quantifier():
            self.error("nothing to repeat")
        return ("quant", lo, hi, lazy, braced, atom)

    def atom(self):
        c = self.peek()
        if c == ".":
            self.i += 1
            return ("dot",)
        if c == "(":
            if self.p.startswith("(?:", self.i):
                self.i += 3
                kind, name = "nc", None
            elif self.p.startswith("(?<", self.i):
                m = _re.match(r"\(\?<([A-Za-z_$][A-Za-z0-9_$]*)>", self.p[self.i:])
                if not m:
                    self.error("bad group name")
                name = m.group(1)
                if name in self.names:
                    self.error("duplicate group name")
                self.names.add(name)
                self.i += len(m.group(0))
                kind = "named"
                self.ngroups += 1
            elif self.peek(1) == "?":
                self.error("invalid group")
            else:
                self.i += 1
                kind, name = "cap", None
                self.ngroups += 1
            body = self.disjunction()
            if self.peek() != ")":
                self.error("unterminated group")
            self.i += 1
            return ("group", kind, name, body)
        if c == "[":
            return self.char_class()
        if c == "\\":
            return self.atom_escape()
        if c in ("*", "+", "?"):
            self.error("nothing to repeat")
        if c in ("{", "}", "]"):
            if self.u:
                self.error("lone '%s'" % c)
            self.i += 1
            return ("char", c)
        if c == ")":
            self.error("unexpected ')'")
        self.i += 1
        return ("char", c)

    def atom_escape(self):
        self.i += 1  # the backslash
        c = self.peek()
        if c == "":
            self.error("\\ at end of pattern")
        if c in "123456789":
            m = _re.match(r"[0-9]+", self.p[self.i:])
            n = int(m.group(0))
            if self.u or n <= self.ngroups_total:
                self.i += len(m.group(0))
                self.backrefs.append(n)
                return ("backref", n)
            # Annex B: octal or identity escape
            return self._legacy_octal()
        if c == "k" and (self.u or self.names or self._has_named()):
            m = _re.match(r"k<([A-Za-z_$][A-Za-z0-9_$]*)>", self.p[self.i:])
            if not m:
                self.error("bad named backreference")
            self.i += len(m.group(0))
            self.backrefs.append(m.group(1))
            return ("backref", m.group(1))
        node = self._class_or_char_escape(in_class=False)
        return node

    def _has_named(self):
        return _re.search(r"\(\?<[A-Za-z_$]", self.p) is not None

    def _legacy_octal(self):
        m = _re.match(r"[0-7]{1,3}", self.p[self.i:])
        if m:
            v = int(m.group(0), 8)
            if v > 0o377:
                m2 = m.group(0)[:2]
                v = int(m2, 8)
                self.i += 2
            else:
                self.i += len(m.group(0))
            return ("char", chr(v))
        c = self.peek()
        self.i += 1
        return ("char", c)

    def _class_or_char_escape(self, in_class):
        c = self.peek()
        if c in "dDsSwW":
            self.i += 1
            return ("esc", c)
        if c in "pP":
            if self.u:
                # UnicodePropertyValueExpression: Name=Value or a lone name or value; names are ASCII letters and
                # `_`, values may hold digits too. Only the names and values of MORS Logic §7 are allowed: anything
                # else is a syntax error under `u`, as in ECMAScript
                m = _re.match(r"[pP]\{([A-Za-z_]+=[A-Za-z0-9_]+|[A-Za-z0-9_]+)\}", self.p[self.i:])
                if not m:
                    self.error("bad property escape")
                if resolve_property(m.group(1)) is None:
                    self.error("unknown property name or value")
                self.i += len(m.group(0))
                self.uses_u_escape = True
                return ("prop", c == "P", m.group(1))
            self.i += 1
            return ("char", c)
        simple = {"f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
        if c in simple:
            self.i += 1
            return ("char", simple[c])
        if c == "c":
            nxt = self.peek(1)
            if nxt.isascii() and nxt.isalpha():
                self.i += 2
                return ("char", chr(ord(nxt) % 32))
            if self.u:
                self.error("bad control escape")
            return ("char", "\\")  # Annex B: the backslash is literal, 'c' follows
        if c == "0" and not self.peek(1).isdigit():
            self.i += 1
            return ("char", "\0")
        if c == "x":
            m = _re.match(r"x([0-9A-Fa-f]{2})", self.p[self.i:])
            if m:
                self.i += 4
                return ("char", chr(int(m.group(1), 16)))
            if self.u:
                self.error("bad \\x escape")
            self.i += 1
            return ("char", "x")
        if c == "u":
            m = _re.match(r"u([0-9A-Fa-f]{4})", self.p[self.i:])
            if m:
                self.i += 5
                cp = int(m.group(1), 16)
                # surrogate pair 😀 under u
                if 0xD800 <= cp <= 0xDBFF:
                    m2 = _re.match(r"\\u([dD][c-fC-F][0-9A-Fa-f]{2})", self.p[self.i:])
                    if m2:
                        lo = int(m2.group(1), 16)
                        self.i += 6
                        cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00)
                return ("char", chr(cp))
            if self.u:
                m = _re.match(r"u\{([0-9A-Fa-f]+)\}", self.p[self.i:])
                if m and int(m.group(1), 16) <= 0x10FFFF:
                    self.i += len(m.group(0))
                    self.uses_u_escape = True
                    return ("char", chr(int(m.group(1), 16)))
                self.error("bad \\u escape")
            self.i += 1
            return ("char", "u")
        if c in SYNTAX_CHARS or c == "/":
            self.i += 1
            return ("char", c)
        if in_class and c == "-" and self.u:
            self.i += 1
            return ("char", "-")
        if c == "b" and in_class:
            self.i += 1
            return ("char", "\b")
        if self.u:
            self.error("bad identity escape")
        if c.isdigit():
            return self._legacy_octal()
        self.i += 1
        return ("char", c)

    def char_class(self):
        self.i += 1  # [
        neg = False
        if self.peek() == "^":
            neg = True
            self.i += 1
        items = []
        while True:
            c = self.peek()
            if c == "":
                self.error("unterminated character class")
            if c == "]":
                self.i += 1
                break
            a = self._class_atom()
            if self.peek() == "-" and self.peek(1) not in ("]", ""):
                save = self.i
                self.i += 1
                b = self._class_atom()
                if a[0] == "char" and b[0] == "char":
                    if ord(a[1]) > ord(b[1]):
                        self.error("range out of order in character class")
                    items.append(("range", a[1], b[1]))
                    continue
                if self.u:
                    self.error("invalid character class range")
                items.append(a)
                items.append(("char", "-"))
                items.append(b)
                continue
            items.append(a)
        return ("class", neg, items)

    def _class_atom(self):
        c = self.peek()
        if c == "\\":
            self.i += 1
            if self.peek() in "123456789" and not self.u:
                return self._legacy_octal()
            if self.peek() == "k" and not self.u:
                self.i += 1
                return ("char", "k")
            return self._class_or_char_escape(in_class=True)
        self.i += 1
        return ("char", c)


def parse(pattern, unicode_mode=True):
    """Parse an ECMAScript pattern; raises RegexSyntaxError. Returns (tree, parser)."""
    pr = _Parser(pattern, unicode_mode)
    return pr.parse(), pr


# ---------------------------------------------------------------- checks


def _walk(node):
    yield node
    k = node[0]
    if k == "alt":
        for a in node[1]:
            yield from _walk(a)
    elif k == "seq":
        for t in node[1]:
            yield from _walk(t)
    elif k == "group":
        yield from _walk(node[3])
    elif k == "look":
        yield from _walk(node[2])
    elif k == "quant":
        yield from _walk(node[5])


BROAD_ESC = set("sSwWdD")


def _is_broad_atom(node):
    """., \\s, \\S, \\w, \\W, \\d, \\D, [^], [\\s\\S]-style sets, [\\p{X}\\P{X}]; through plain groups."""
    k = node[0]
    if k == "dot":
        return True
    if k == "esc" and node[1] in BROAD_ESC:
        return True
    if k == "class":
        neg, items = node[1], node[2]
        if neg and not items:
            return True
        if not neg and len(items) == 2:
            a, b = items
            if a[0] == "esc" and b[0] == "esc" and a[1].lower() == b[1].lower() and a[1] != b[1]:
                return True
            if a[0] == "prop" and b[0] == "prop" and a[2] == b[2] and a[1] != b[1]:
                return True
        return False
    if k == "group":
        body = node[3]
        inner = body[1] if body[0] == "seq" else None
        if inner is not None and len(inner) == 1:
            return _is_broad_atom(inner[0])
        return False
    return False


def _is_broad(node):
    """A broad wildcard (Preset §10.4 rule 3)."""
    k = node[0]
    if k == "quant" and node[2] is None:
        return _is_broad_atom(node[5])
    if k == "group":
        body = node[3]
        inner = body[1] if body[0] == "seq" else None
        if inner is not None and len(inner) == 1:
            return _is_broad(inner[0])
    return False


def _lin(node):
    k = node[0]
    if _is_broad(node):
        return ["W"]
    if k == "alt":
        out = []
        for j, a in enumerate(node[1]):
            if j:
                out.append("|")
            out += _lin(a)
        return out
    if k == "seq":
        out = []
        for t in node[1]:
            out += _lin(t)
        return out
    if k == "group":
        return _lin(node[3])
    if k == "quant":
        return _lin(node[5])
    if k == "look":
        return ["|"] + _lin(node[2]) + ["|"]
    if k == "assert":
        return ["|"]
    return ["X"]


def _contains_unbounded(node):
    for n in _walk(node):
        if n[0] == "quant" and n[2] is None:
            return True
    return False


def _nested_repetition(tree):
    for n in _walk(tree):
        if n[0] == "quant" and (n[2] is None or n[2] > 1):
            body = n[5]
            if body[0] == "group" and _contains_unbounded(body[3]):
                return True
    return False


def portable_problem(pattern, flags=""):
    """Why `pattern` is not portable under Preset §10.4, or None."""
    if sum(2 if ord(c) > 0xFFFF else 1 for c in pattern) > 1000:
        return "length"
    try:
        tree, pr = parse(pattern, True)
    except RegexSyntaxError:
        return "syntax"
    if pr.uses_u_escape and "u" not in (flags or ""):
        return "u_escape"
    if _nested_repetition(tree):
        return "nested_repetition"
    lin = _lin(tree)
    if lin.count("W") > 2:
        return "broad_wildcards"
    for a, b in zip(lin, lin[1:]):
        if a == "W" and b == "W":
            return "adjacent_wildcards"
    for n in _walk(tree):
        if n[0] == "quant" and n[4]:
            if n[1] > 1000000 or (n[2] is not None and n[2] > 1000000):
                return "quantifier"
    return None


def _max_product(node):
    k = node[0]
    if k == "quant":
        inner = _max_product(node[5])
        if node[4]:
            cnt = node[2] if node[2] is not None else node[1]
            return max(cnt, 1) * inner
        return inner
    if k in ("alt", "seq"):
        return max([_max_product(x) for x in node[1]] + [1])
    if k == "group":
        return _max_product(node[3])
    if k == "look":
        return _max_product(node[2])
    return 1


def matches_problem(pattern):
    """Why `matches()` refuses `pattern` (Preset §7.5), or None. Checked as a pattern whose flags are `u`."""
    try:
        tree, pr = parse(pattern, True)
    except RegexSyntaxError:
        return "syntax"
    for n in _walk(tree):
        if n[0] == "look":
            return "lookaround"
        if n[0] == "backref":
            return "backreference"
        if n[0] == "quant" and n[4] and (n[1] > 1000 or (n[2] is not None and n[2] > 1000)):
            return "quantifier"
    if _max_product(tree) > 1000:
        return "product"
    p = portable_problem(pattern, "u")
    if p:
        return p
    return None


def compiles(pattern, flags=""):
    """True when the pattern is valid ECMAScript (with Annex B unless the flags hold `u`) and runs here."""
    try:
        compile_js(pattern, flags)
        return True
    except (RegexSyntaxError, _re.error):
        return False


# ---------------------------------------------------------------- translation


def _esc_class_text(c):
    if c in "\\]^-[":
        return "\\" + c
    if c == "\n":
        return "\\n"
    return c


def _esc_lit(c):
    return _re.escape(c)


def _esc_inside(letter):
    if letter == "d":
        return "0-9"
    if letter == "w":
        return "A-Za-z0-9_"
    if letter == "s":
        return JS_WS_CLASS
    return None


def _class_items(items):
    out = []
    for it in items:
        if it[0] == "char":
            out.append(_esc_class_text(it[1]))
        elif it[0] == "range":
            out.append(_esc_class_text(it[1]) + "-" + _esc_class_text(it[2]))
        elif it[0] == "esc":
            low = it[1].lower()
            inner = _esc_inside(low)
            if it[1].islower():
                out.append(inner)
            else:
                out.append("[^" + inner + "]")  # nested set (regex V1 only); handled below
        elif it[0] == "prop":
            out.append(_prop_class_text(it[1], it[2]))
    return out


def _emit(node, flags):
    k = node[0]
    if k == "alt":
        return "|".join(_emit(a, flags) for a in node[1])
    if k == "seq":
        return "".join(_emit(t, flags) for t in node[1])
    if k == "char":
        return _esc_lit(node[1])
    if k == "dot":
        return "(?s:.)" if "s" in flags else "[^" + LINE_TERM + "]"
    if k == "esc":
        inner = _esc_inside(node[1].lower())
        return ("[%s]" if node[1].islower() else "[^%s]") % inner
    if k == "prop":
        t = _prop_class_text(node[1], node[2])
        return t if t.startswith("\\") and t.endswith("}") else "[" + t + "]"
    if k == "class":
        neg, items = node[1], node[2]
        if not items:
            return "(?s:.)" if neg else "(?!)"
        # negated escapes inside a class (\S, \W, \D) become an alternation
        plain = [it for it in items if not (it[0] == "esc" and it[1].isupper())]
        negs = [it for it in items if it[0] == "esc" and it[1].isupper()]
        parts = []
        if plain:
            parts.append("[" + "".join(_class_items(plain)) + "]")
        for it in negs:
            parts.append("[^" + _esc_inside(it[1].lower()) + "]")
        body = parts[0] if len(parts) == 1 else "(?:" + "|".join(parts) + ")"
        if neg:
            return "(?:(?!" + body + ")(?s:.))"
        return body
    if k == "group":
        body = _emit(node[3], flags)
        if node[1] == "cap":
            return "(" + body + ")"
        if node[1] == "named":
            return "(?P<%s>%s)" % (node[2], body)
        return "(?:" + body + ")"
    if k == "look":
        return "(?" + node[1] + _emit(node[2], flags) + ")"
    if k == "assert":
        w = node[1]
        if w == "^":
            return "(?:(?<=[" + LINE_TERM + "])|\\A)" if "m" in flags else "\\A"
        if w == "$":
            return "(?=[" + LINE_TERM + "]|\\Z)" if "m" in flags else "\\Z"
        wc = "[A-Za-z0-9_]"
        b = "(?:(?<=%s)(?!%s)|(?<!%s)(?=%s))" % (wc, wc, wc, wc)
        return b if w == "b" else "(?:(?<=%s)(?=%s)|(?<!%s)(?!%s))" % (wc, wc, wc, wc)
    if k == "backref":
        if isinstance(node[1], int):
            return "(?:\\%d)" % node[1]
        return "(?P=%s)" % node[1]
    if k == "quant":
        lo, hi, lazy = node[1], node[2], node[3]
        body = _emit(node[5], flags)
        if node[5][0] in ("char", "dot", "esc", "prop", "class", "group", "backref"):
            pass
        else:
            body = "(?:" + body + ")"
        if lo == 0 and hi is None:
            q = "*"
        elif lo == 1 and hi is None:
            q = "+"
        elif lo == 0 and hi == 1:
            q = "?"
        elif hi is None:
            q = "{%d,}" % lo
        elif lo == hi:
            q = "{%d}" % lo
        else:
            q = "{%d,%d}" % (lo, hi)
        return body + q + ("?" if lazy else "")
    raise ValueError(k)


_CACHE = {}


def compile_js(pattern, flags=""):
    """Compile an ECMAScript pattern with ECMAScript semantics. Raises RegexSyntaxError or regex.error."""
    key = (pattern, flags)
    if key in _CACHE:
        return _CACHE[key]
    u = "u" in flags
    try:
        tree, _ = parse(pattern, u)
    except RegexSyntaxError:
        if u:
            raise
        tree, _ = parse(pattern, False)
    py = _emit(tree, flags)
    f = _re.V0
    if "i" in flags:
        f |= _re.IGNORECASE
    rx = _re.compile(py, f)
    _CACHE[key] = rx
    return rx


def utf16_index(text, i, _cache={}):
    """UTF-16 offset of code point index i (fast path for BMP-only text)."""
    if text.isascii() or all(ord(c) <= 0xFFFF for c in text):
        return i
    return sum(2 if ord(c) > 0xFFFF else 1 for c in text[:i])


def escape_literal(value):
    """Preset §10.3: a tag value in `find` is a non-capturing group with these characters escaped."""
    out = []
    for c in value:
        if c in "^$\\.*+?()[]{}|/":
            out.append("\\" + c)
        else:
            out.append(c)
    return "(?:" + "".join(out) + ")"
