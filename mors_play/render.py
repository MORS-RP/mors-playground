"""Human rendering of a trace turn (MORS Trace 0.3 §5, informative): the playground's trace panel.

Every function takes a trace turn (a dict as `trace.build_turn` writes it) and a context with the preset and
the lorebook, and returns HTML. Texts are escaped; display text is sanitised (Preset §11.4).
"""
import html
import json
from html.parser import HTMLParser

ROLE_LABEL = {"system": "system", "user": "user", "assistant": "assistant"}


def esc(s):
    return html.escape("" if s is None else str(s), quote=True)


def q(s):
    """A data value in the sentence style of the guide: «value»."""
    return "«%s»" % esc(s)


def show_value(v):
    if isinstance(v, str):
        return esc(json.dumps(v, ensure_ascii=False))
    return esc(json.dumps(v, ensure_ascii=False))


class Ctx:
    """What the renderers need besides the turn: the preset, the lorebook, the prefill."""

    def __init__(self, preset=None, book=None, binding="sallow", shaped=None, notice=None):
        self.preset = preset or {}
        self.book = book or {}
        self.binding = binding
        self.shaped = shaped
        self.notice = notice
        self.blocks = {b["id"]: b for b in self.preset.get("blocks", [])}
        self.transforms = {t["id"]: t for t in self.preset.get("transforms", [])}
        self.captures = {c["id"]: c for c in self.preset.get("captures", [])}
        self.entries = {e["id"]: e for e in self.book.get("entries", [])}

    def title(self, ref):
        e = self.entries.get(ref["entry"]) if ref.get("binding") == self.binding else None
        return (e or {}).get("title") or ref["entry"]

    def scan_depth(self, entry_id):
        e = self.entries.get(entry_id) or {}
        d = ((e.get("activation") or {}).get("scan") or {}).get("depth")
        if d is None:
            d = (self.book.get("scan") or {}).get("depth", 2)
        return d

    def keys(self, entry_id):
        e = self.entries.get(entry_id) or {}
        out = []
        for t in (e.get("activation") or {}).get("triggers") or []:
            if t.get("type") == "keyword":
                out += [k if isinstance(k, str) else k.get("text", "") for k in t.get("keys", [])]
            elif t.get("type") == "regex":
                out.append("/" + t.get("pattern", "") + "/")
        return out


def chip(text, kind):
    return '<span class="chip chip-%s">%s</span>' % (kind, esc(text))


def origin_chips(o, ctx, entry_titles=None):
    if "block" in o:
        out = [chip("block " + o["block"], "block")]
        for r in o.get("lore") or []:
            out.append(chip("lore " + ctx.title(r), "lore"))
        return "".join(out)
    if "examples" in o:
        if o.get("separator"):
            return chip("examples: separator before dialogue %d" % (o["dialogue"] + 1), "examples")
        return chip("example %d.%d" % (o["dialogue"] + 1, o["message"] + 1), "examples")
    if "history" in o:
        return chip("history " + o["history"], "history")
    if "depth_prompt" in o:
        return chip("card depth prompt", "card")
    if "lore" in o:
        return chip("lore " + ctx.title(o["lore"]), "lore") + chip("at depth", "depth")
    if "continue" in o:
        return chip("continue " + o["continue"], "history")
    return chip(json.dumps(o), "other")


# ---------------------------------------------------------------- Prompt


def via_sentence(e, ctx, by_ref):
    via = e.get("via")
    if via == "constant":
        return "always on"
    if via in ("key", "secondary"):
        keys = e.get("matched_keys") or []
        return "the chat mentioned %s" % ", ".join(q(k) for k in keys)
    if via == "regex":
        return "a pattern matched the chat"
    if via == "recursion":
        woke = [ctx.title(r) for r in e.get("woken_by") or []]
        keys = e.get("matched_keys") or []
        return "pulled in by another entry: %s in %s" % (", ".join(q(k) for k in keys),
                                                         ", ".join("<i>%s</i>" % esc(w) for w in woke))
    if via == "tag":
        return "pulled in by %s" % ", ".join("<i>%s</i>" % esc(ctx.title(r)) for r in e.get("woken_by") or [])
    if via == "sticky":
        left = (e.get("timers") or {}).get("sticky_left")
        more = "" if left is None else (" (%d more repl%s)" % (left, "y" if left == 1 else "ies"))
        return "still active from an earlier reply" + more
    if via == "semantic":
        return "retrieved by meaning"
    return esc(via or "")


def prompt_tab(turn, ctx):
    a = turn.get("assembly")
    if not a:
        return "<p>No assembly recorded.</p>"
    msgs = a["messages"]
    total = sum(m.get("units", 0) for m in msgs)
    head = ('<div class="summary">%d messages · %d units (code points ÷ 4) · seed <code>%s</code> · '
            'generation <code>%s</code></div>' % (len(msgs), total, esc(turn.get("seed")), esc(turn.get("generation"))))
    if ctx.notice:
        head = '<div class="notice">%s</div>' % ctx.notice + head
    rows = []
    last = len(msgs) - 1
    for m in msgs:
        prefill = m["index"] == last and m["role"] == "assistant" and "block" in m["origin"]
        extra = chip("prefill: the model continues from here", "prefill") if prefill else ""
        rows.append('<div class="msg role-%s"><div class="meta"><span class="idx">%d</span>'
                    '<span class="role">%s</span>%s%s<span class="units">%d</span></div><pre>%s</pre></div>'
                    % (m["role"], m["index"], ROLE_LABEL.get(m["role"], m["role"]), origin_chips(m["origin"], ctx),
                       extra, m.get("units", 0), esc(m["content"])))
    out = head + "".join(rows)
    # lore that reached the prompt, and why
    ents = [e for e in turn.get("entries") or [] if e["result"] == "delivered"]
    if ents:
        items = "".join("<li><b>%s</b>: %s</li>" % (esc(ctx.title(e["ref"])), via_sentence(e, ctx, None))
                        for e in ents)
        out += '<h4>Lore that reached the prompt</h4><ul class="why">%s</ul>' % items
    opts = a.get("options") or {}
    if opts:
        out += '<h4>Options this turn</h4><div class="opts">%s</div>' % " · ".join(
            "<code>%s</code> = %s" % (esc(k), show_value(v)) for k, v in opts.items())
    if ctx.shaped:
        srows = "".join('<div class="msg role-%s"><div class="meta"><span class="role">%s</span></div><pre>%s</pre>'
                        '</div>' % (m["role"], m["role"], esc(m["content"])) for m in ctx.shaped)
        out += ('<details class="shaped"><summary>What the model was sent after provider shaping (outside MORS: '
                'the model\'s chat template allows one system message and strict user/assistant turns)</summary>%s'
                '</details>' % srows)
    return out


# ---------------------------------------------------------------- Not in the prompt


def _when_values(a, block_id):
    vals = []
    for r in a.get("reads") or []:
        if r.get("block") == block_id and r.get("unit") == "when" and "path" in r:
            vals.append("<code>%s</code> is %s" % (esc(r["path"]), show_value(r["value"])))
    return vals


SOURCE_WORDS = {
    "card.description": "the card's description", "card.personality": "the card's personality",
    "card.scenario": "the card's scenario", "persona.description": "the persona's description",
    "author_note": "the Author's Note (it is not in the prompt here)", "memory": "the memory text",
    "examples": "the card's example dialogues",
}


def _source_words(src):
    f = src.get("from")
    if f == "lore":
        a = src.get("anchor")
        if a == "named":
            return "the lore outlet %s" % q(src.get("outlet"))
        return "no lore entry was placed at %s" % q(a)
    if f == "channel":
        return "the %s channel" % q(src.get("name"))
    return SOURCE_WORDS.get(f, f or "its source")


LORE_REASON = {
    "disabled": "switched off",
    "invalid": "has a mistake, so it never runs",
    "unsupported_condition": "uses something this app can't do",
    "secondary_logic": "mentioned, but its extra condition failed",
    "exclude_recursion": "only other entries mention it, and it ignores them",
    "recursion_limit": "the chain of entries pulling each other in was too long",
    "window": "outside its message range",
    "greeting": "only for another greeting",
    "manual_not_requested": "only fires when someone asks for it by hand",
    "unbound_slot": "fired, but your preset has no place for it",
    "unbound_outlet": "fired, but your preset never places its outlet",
    "dropped": "fired, but its text was lost while the request was built",
}


def lore_sentence(e, ctx):
    r = e.get("reason")
    eid = e["ref"]["entry"]
    if e["result"] == "fired_empty":
        return "fired, but has no text to send (or a prompt rule removed all of it)"
    if r == "no_key_match":
        keys = ctx.keys(eid)
        if not keys:
            return "nothing can wake it this turn"
        return ("its key didn't match in the last %s messages the app scanned (keys: %s)"
                % (esc(ctx.scan_depth(eid)), ", ".join(q(k) for k in keys)))
    if r == "group_lost":
        g = e.get("group") or {}
        w = ctx.title(g["winner"]) if g.get("winner") else "another entry"
        return "its group %s picked <i>%s</i> instead" % (q(g.get("name")), esc(w))
    if r == "chance":
        roll = e.get("roll")
        if roll:
            return "the random roll said no this time (%.2f, needed under %.2f)" % (roll["value"], roll["needed"])
        return "the random roll said no this time"
    if r == "cooldown":
        left = (e.get("timers") or {}).get("cooldown_left")
        if left is None:
            return "resting after it fired (cooldown)"
        return "resting after it fired: %d more repl%s after this one" % (left, "y" if left == 1 else "ies")
    if r == "budget_cut":
        c = e.get("cost") or {}
        return "didn't fit: needs %s, %s left" % (c.get("units"), c.get("left"))
    return LORE_REASON.get(r, esc(r))


def not_in_prompt_tab(turn, ctx):
    a = turn.get("assembly")
    if not a:
        return "<p>No assembly recorded.</p>"
    gen = turn.get("generation")
    block_items = []
    for b in a["blocks"]:
        bid = b["id"]
        raw = ctx.blocks.get(bid, {})
        r = b["reason"]
        name = "<b>%s</b>" % esc(bid)
        if not b["ran"]:
            if r == "when_false":
                vals = _when_values(a, bid)
                block_items.append("%s didn't run: its condition was false: <code>%s</code>%s" % (
                    name, esc(raw.get("when", "")), (" (" + "; ".join(vals) + ")") if vals else ""))
            elif r == "toggle_off":
                block_items.append("%s is switched off in the preset's options" % name)
            elif r == "generation_type":
                block_items.append("%s only runs for %s; this was a %s generation" % (
                    name, ", ".join(q(x) for x in raw.get("on", [])), q(gen)))
            elif r == "invalid":
                block_items.append("%s has a mistake, so it never runs (see the load findings)" % name)
        elif r == "source_empty":
            block_items.append("%s ran but had nothing to show: %s is empty" % (name, _source_words(raw.get("source")
                                                                                                    or {})))
        elif r == "empty":
            block_items.append("%s ran but wrote nothing (it only sets values)" % name)
        elif r == "trimmed":
            block_items.append("%s lost all its messages to fit the context" % name)
        elif r == "limit":
            block_items.append("%s stopped: it hit a MORS Logic limit" % name)
    lore_items = []
    for e in turn.get("entries") or []:
        if e["result"] == "delivered":
            continue
        lore_items.append("<b>%s</b>: %s" % (esc(ctx.title(e["ref"])), lore_sentence(e, ctx)))
    removed = []
    for rm in a.get("removed") or []:
        if rm["kind"] == "history":
            removed.append("chat messages %s to %s (%d) were removed, oldest first, to fit the context" % (
                q(rm["from"]), q(rm["to"]), rm["count"]))
        else:
            removed.append("example dialogue %d was removed to fit the context" % (rm["index"] + 1))
    changed = []
    for t in a.get("transforms") or []:
        name = (ctx.transforms.get(t["transform"]) or {}).get("name") or t["transform"]
        on = t["on"]
        where = ("history " + on["message"]) if "message" in on else ("lore " + ctx.title(on["lore"])
                                                                       if "lore" in on else "the reply")
        if t["result"] == "matched":
            changed.append("<i>%s</i> changed %s before it reached the model (%d match%s)" % (
                esc(name), esc(where), t["matches"], "" if t["matches"] == 1 else "es"))
        else:
            changed.append("<i>%s</i> was skipped on %s (%s)" % (esc(name), esc(where), esc(t.get("reason"))))
    for wf in a.get("when_false") or []:
        tr = ctx.transforms.get(wf["transform"]) or {}
        changed.append("<i>%s</i> did not run on %d message%s: its condition was false (<code>%s</code>)" % (
            esc(tr.get("name") or wf["transform"]), len(wf["on"]), "" if len(wf["on"]) == 1 else "s",
            esc(tr.get("when", ""))))
    for b in a["blocks"]:
        if b["reason"] == "override_applied":
            ov = (ctx.blocks.get(b["id"]) or {}).get("override", "")
            field = "post-history instructions" if ov == "card.post_history" else "system prompt"
            changed.append("<b>%s</b> was replaced by the card's own %s (the block's text went in as "
                           "<code>{{original}}</code>)" % (esc(b["id"]), field))
    out = []

    def section(title, items, empty):
        out.append("<h4>%s</h4>" % title)
        if items:
            out.append('<ul class="why">%s</ul>' % "".join("<li>%s</li>" % i for i in items))
        else:
            out.append('<p class="muted">%s</p>' % empty)

    section("Preset blocks", block_items, "Every block ran and contributed.")
    if turn.get("entries") is not None:
        section("Lore", lore_items, "Every entry reached the model.")
    section("Removed to fit the context", removed, "Nothing was removed: the prompt fit.")
    section("Changed on the way", changed, "No prompt rule changed any text.")
    diags = (a.get("diagnostics") or []) + (turn.get("diagnostics") or [])
    if diags:
        section("Findings", ["<code>%s</code> %s" % (esc(d["code"]), esc(d.get("message", ""))) for d in diags], "")
    return "".join(out)


# ---------------------------------------------------------------- State


def state_tab(turn, ctx):
    a = turn.get("assembly") or {}
    c = turn.get("commit")
    before = (a.get("snapshot") or {}).get("chat", {})
    after = (c or {}).get("state_after", {}).get("chat") if c else None
    who = {}
    for w in a.get("writes") or []:
        if w["staged"]:
            var = w["target"].split(".")[1]
            who.setdefault(var, []).append("block <b>%s</b>: <code>#set %s</code> = %s" % (
                esc(w["block"]), esc(w["target"]), show_value(w["value"])))
    if c:
        for cap in c.get("captures") or []:
            for op in cap.get("ops") or []:
                var = op["var"].split(".")[1]
                val = (" " + show_value(op["value"])) if "value" in op else ""
                who.setdefault(var, []).append("capture <b>%s</b>: %s%s" % (esc(cap["id"]), esc(op["op"]), val))
    names = list(before) + [k for k in (after or {}) if k not in before]
    # MORS State §10.4 "Showing locks": a lock next to its value, and a note when a lock stopped a write
    locked = list((c or {}).get("state_after", {}).get("locked") or []) if c else []
    locked = locked or list((a.get("snapshot") or {}).get("locked") or [])
    rows = []
    for n in names:
        b = before.get(n)
        af = (after or {}).get(n) if after is not None else None
        changed = after is not None and json.dumps(b, sort_keys=True) != json.dumps(af, sort_keys=True)
        mine = [p for p in locked if p == "chat." + n or p.startswith("chat.%s[" % n)]
        lock = (' <span class="lock" title="locked by the user: %s">🔒 %s</span>' % (
            esc(", ".join(mine)), "locked" if mine == ["chat." + n] else "%d locked key%s" % (
                len(mine), "" if len(mine) == 1 else "s"))) if mine else ""
        rows.append('<tr class="%s"><td><code>chat.%s</code>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (
            "changed" if changed else "", esc(n), lock, show_value(b),
            show_value(af) if after is not None else "–",
            "<br>".join(who.get(n, [])) or '<span class="muted">nobody</span>'))
    table = ('<table class="state"><tr><th>variable</th><th>before</th><th>after</th><th>who wrote it</th></tr>%s'
             '</table>' % "".join(rows))
    picks_b = (a.get("snapshot") or {}).get("picks", {})
    picks_a = (c or {}).get("state_after", {}).get("picks", {}) if c else {}
    pk = []
    for p in a.get("picks") or []:
        pk.append("block <b>%s</b> picked %s for <code>%s</code> (a seeded draw; it stays for the rest of the chat)"
                  % (esc(p["block"]), show_value(p["value"]), esc(p["key"])))
    for r in a.get("reads") or []:
        if "pick" in r:
            pk.append("block <b>%s</b> reused the pick %s for <code>%s</code> (no new draw)" % (
                esc(r["block"]), show_value(r["value"]), esc(r["pick"])))
    draws = ["draw %d: <code>%s</code> in block <b>%s</b> gave %s (u = %.4f)" % (
        d["index"], esc(d["fn"]), esc(d["block"]), show_value(d["result"]), d["u"]) for d in a.get("draws") or []]
    out = table
    stopped = [d for d in ((c or {}).get("diagnostics") or []) + (a.get("diagnostics") or [])
               if d.get("code") == "state.locked"]
    if stopped:
        out += "<h4>Writes a lock stopped</h4><ul class='why'>%s</ul>" % "".join(
            "<li>🔒 %s by <b>%s</b> to <code>%s</code>%s was skipped: the user locked it</li>" % (
                "a write", esc(str((d.get("data") or {}).get("writer") or d.get("id") or "?")),
                esc(str((d.get("data") or {}).get("var") or "?")),
                (" (it would change <code>%s</code>)" % esc(d["data"]["lock"])) if (d.get("data") or {}).get("lock")
                else "") for d in stopped)
    if locked or stopped:
        out += ("<p class='muted'>Locks and manual changes are the user's (MORS State §10.2, §10.4). A change of "
                "scope <code>message</code> holds on every swipe of its message; one of scope <code>swipe</code> only "
                "on the swipe that was shown. This demo records neither; it shows them when a trace carries "
                "them.</p>")
    out += "<h4>Picks</h4>" + ("<ul class='why'>%s</ul>" % "".join("<li>%s</li>" % x for x in pk) if pk else
                               "<p class='muted'>No picks this turn.</p>")
    out += "<p class='muted'>Pick map before: %s · after: %s</p>" % (show_value(picks_b), show_value(picks_a))
    out += "<h4>Random draws (seed %s)</h4>" % esc(turn.get("seed"))
    out += ("<ul class='why'>%s</ul>" % "".join("<li>%s</li>" % x for x in draws)) if draws else \
        "<p class='muted'>No random draws this turn.</p>"
    if c and c.get("commit"):
        out += "<details><summary>The commit attached to the reply (Preset §9.5)</summary><pre>%s</pre></details>" % (
            esc(json.dumps(c["commit"], ensure_ascii=False, indent=1)))
    return out


# ---------------------------------------------------------------- Reply


def _cp_index(text, u16):
    """Code point index of a UTF-16 offset."""
    n = 0
    for i, ch in enumerate(text):
        if n >= u16:
            return i
        n += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def annotated_reply(R, captures, stripped):
    if R is None:
        return '<p class="muted">Nothing came back.</p>'
    marks = []  # (start, end, kind, label)
    for i, cap in enumerate(captures or []):
        for rg in cap.get("ranges") or []:
            marks.append((_cp_index(R, rg[0]), _cp_index(R, rg[1]), "cap%d" % (i % 4), cap["id"]))
    strikes = [(_cp_index(R, a), _cp_index(R, b)) for a, b in stripped or []]
    cuts = sorted({0, len(R)} | {m[0] for m in marks} | {m[1] for m in marks} |
                  {s[0] for s in strikes} | {s[1] for s in strikes})
    out = []
    for a, b in zip(cuts, cuts[1:]):
        seg = esc(R[a:b])
        inside = [m for m in marks if m[0] <= a and b <= m[1]]
        struck = any(s[0] <= a and b <= s[1] for s in strikes)
        if struck:
            seg = "<s>%s</s>" % seg
        if inside:
            m = inside[0]
            seg = '<mark class="%s" title="capture %s">%s</mark>' % (m[2], esc(m[3]), seg)
        out.append(seg)
    return '<pre class="reply">%s</pre>' % "".join(out)


class _Sanitiser(HTMLParser):
    """Keeps a small set of formatting tags with class/title; escapes everything else (Preset §11.4)."""
    ALLOWED = {"div", "span", "b", "i", "em", "strong", "br", "p", "small", "code", "u", "s"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.ALLOWED:
            self.out.append(esc(self.get_starttag_text() or ""))
            return
        keep = "".join(' %s="%s"' % (k, esc(v)) for k, v in attrs if k in ("class", "title") and v is not None)
        self.out.append("<%s%s>" % (tag, keep))
        if tag != "br":
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.ALLOWED and tag in self.stack:
            while self.stack:
                t = self.stack.pop()
                self.out.append("</%s>" % t)
                if t == tag:
                    break
        else:
            self.out.append(esc("</%s>" % tag))

    def handle_data(self, data):
        self.out.append(esc(data))

    def close(self):
        super().close()
        while self.stack:
            self.out.append("</%s>" % self.stack.pop())
        return "".join(self.out)


def sanitize(text):
    p = _Sanitiser()
    p.feed(text or "")
    return p.close()


def display_html(text):
    """Display text as the chat shows it: sanitised HTML, line breaks kept."""
    return sanitize(text or "").replace("\n", "<br>")


def reply_tab(turn, ctx, prefill=None):
    c = turn.get("commit")
    if not c:
        return ('<p class="muted">No reply yet: this turn is a preview of the prompt (live mode needs the Space\'s '
                'GPU).</p>')
    out = []
    out.append('<div class="legend"><mark class="cap0">capture match</mark> <s>stripped from the stored reply</s>'
               '</div>')
    if prefill:
        out.append('<p class="muted">Prefill (sent as the start of the reply; R is what the model added): '
                   '<code>%s</code></p>' % esc(prefill))
    out.append("<h4>R: what the model returned</h4>")
    out.append(annotated_reply(c.get("R"), c.get("captures"), c.get("stripped")))
    items = []
    for cap in c.get("captures") or []:
        pat = (ctx.captures.get(cap["id"]) or {}).get("pattern", "")
        if not cap["ran"]:
            items.append("<b>%s</b> didn't run: its condition was false, or it has a mistake" % esc(cap["id"]))
        elif cap["no_match"]:
            items.append("<b>%s</b>: the model didn't write a matching tag this time (<code>%s</code>)" % (
                esc(cap["id"]), esc(pat)))
        else:
            ops = "; ".join("%s <code>%s</code>%s" % (esc(o["op"]), esc(o["var"]), (" " + show_value(o["value"]))
                                                       if "value" in o else "") for o in cap["ops"])
            items.append("<b>%s</b> matched %s → %s" % (esc(cap["id"]), ", ".join(q(m) for m in cap["matches"]),
                                                       ops or "nothing applied"))
    if items:
        out.append("<h4>Captures</h4><ul class='why'>%s</ul>" % "".join("<li>%s</li>" % i for i in items))
    for d in c.get("diagnostics") or []:
        if d["code"] == "capture.error":
            out.append('<div class="notice">capture.error (capture <b>%s</b>): %s. None of its operations was applied '
                       'and its tags stay visible; the other captures are not affected (Preset §9.4). Fix the text '
                       'and reprocess.</div>' % (esc((d.get("data") or {}).get("capture") or d.get("id")),
                                                 esc(d.get("message"))))
    tr = c.get("transforms") or []
    if tr:
        out.append("<h4>Transforms on the reply</h4><ul class='why'>%s</ul>" % "".join(
            "<li><i>%s</i> (%s): %s</li>" % (esc((ctx.transforms.get(t["transform"]) or {}).get("name") or
                                                 t["transform"]), esc(t["effect"]),
                                             "%d match%s" % (t["matches"], "" if t["matches"] == 1 else "es")
                                             if t["result"] == "matched" else esc(t.get("reason"))) for t in tr))
    out.append("<h4>Stored text (saved in the chat; the next prompt reads this)</h4><pre>%s</pre>" % esc(
        c.get("stored")))
    out.append('<h4>Display text (what the chat shows)</h4><div class="display">%s</div>' % display_html(
        c.get("display")))
    out.append("<details><summary>Display text source</summary><pre>%s</pre></details>" % esc(c.get("display")))
    return "".join(out)


# ---------------------------------------------------------------- chat transcript


def chat_html(history, turn_of_message=None, current=None):
    """A static transcript (replay mode): user and assistant bubbles, display text for replies."""
    rows = []
    for m in history:
        who = "Mara" if m["role"] == "assistant" else "Ilya"
        cls = "bubble %s%s" % (m["role"], " current" if current and m["id"] in current else "")
        rows.append('<div class="%s"><div class="who">%s <span class="mid">%s</span></div><div>%s</div></div>' % (
            cls, esc(who), esc(m["id"]), display_html(m.get("display", m.get("content", "")))))
    return '<div class="transcript">%s</div>' % "".join(rows)


CSS = """
.chip{display:inline-block;padding:1px 8px;margin:0 4px 2px 0;border-radius:10px;font-size:12px;
      font-family:ui-monospace,monospace;border:1px solid rgba(128,128,128,.35)}
.chip-block{background:rgba(99,102,241,.14)} .chip-lore{background:rgba(16,185,129,.16)}
.chip-history{background:rgba(245,158,11,.16)} .chip-examples{background:rgba(236,72,153,.13)}
.chip-depth,.chip-card{background:rgba(107,114,128,.16)} .chip-prefill{background:rgba(239,68,68,.14)}
.msg{border-left:3px solid rgba(128,128,128,.4);margin:6px 0;padding:2px 8px}
.msg.role-user{border-left-color:#f59e0b} .msg.role-assistant{border-left-color:#10b981}
.msg.role-system{border-left-color:#6366f1}
.msg .meta{font-size:12px;opacity:.9} .msg .idx{opacity:.6;margin-right:6px}
.msg .role{font-weight:600;margin-right:8px} .msg .units{float:right;opacity:.6}
.msg pre,pre.reply{white-space:pre-wrap;word-wrap:break-word;margin:2px 0 4px;font-size:13px}
.summary{font-size:13px;margin-bottom:6px;opacity:.85}
.notice{border:1px solid #f59e0b;border-radius:6px;padding:6px 10px;margin:6px 0;background:rgba(245,158,11,.08)}
.muted{opacity:.65} ul.why li{margin:3px 0}
table.state{border-collapse:collapse;width:100%;font-size:13px}
table.state td,table.state th{border:1px solid rgba(128,128,128,.3);padding:4px 6px;vertical-align:top;text-align:left}
table.state tr.changed td{background:rgba(16,185,129,.10)}
mark.cap0{background:rgba(16,185,129,.35)} mark.cap1{background:rgba(99,102,241,.35)}
mark.cap2{background:rgba(245,158,11,.35)} mark.cap3{background:rgba(236,72,153,.3)}
.sign{display:inline-block;border:2px dashed #8b6f47;border-radius:6px;padding:4px 10px;
      margin:4px 0;font-family:'Comic Sans MS','Segoe Print',cursive;background:rgba(139,111,71,.12)}
.transcript{max-height:620px;overflow-y:auto}
.bubble{border-radius:10px;padding:6px 10px;margin:6px 0;font-size:14px}
.bubble.user{background:rgba(245,158,11,.10);margin-left:12%}
.bubble.assistant{background:rgba(16,185,129,.09);margin-right:12%}
.bubble.current{outline:2px solid #6366f1}
.bubble .who{font-size:12px;font-weight:600;opacity:.8} .bubble .mid{font-weight:400;opacity:.6}
.opts{font-size:13px} details.shaped{margin-top:8px}
"""
