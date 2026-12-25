"""The commit stage (Preset 0.1 §9.3–§9.5, §10.1–§10.3): captures over the reply, one state commit, the stored
and display text. Records what MORS Trace 0.3 §2.6 needs.
"""
import json
import re

from . import jsregex, logic, state, transforms
from .logic import Evaluator, Limit, Unit, truthy
from .preset import diag, msg_raw
from .util import deep_copy, js_trim, norm_num, utf16_len

BOOL_TRUE = {"true", "yes", "on", "1"}
BOOL_FALSE = {"false", "no", "off", "0"}


class CommitResult:
    pass


def _u16(text, i):
    return jsregex.utf16_index(text, i)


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


def resolve_op(op, m, rx):
    """A capture operation with its value template expanded and converted (§9.5 'resolved')."""
    kind = op["op"]
    out = {"op": kind, "var": op["var"]}
    if kind in ("unset", "pop", "shift"):
        return out
    text = transforms.expand_dollars(op.get("value", ""), m, rx.groups, bool(rx.groupindex), m.group(0), True)
    if kind in ("set", "push", "remove"):
        out["value"] = convert_as(text, op.get("as"))
    elif kind == "append":
        out["value"] = text
    elif kind == "add":
        n = logic.as_number(text)
        if n is None:
            raise state.OpError("not_numeric")
        out["value"] = n
    elif kind == "merge":
        try:
            out["value"] = json.loads(text)
        except ValueError:
            raise state.OpError("json")
        if "key" in op:
            out["key"] = op["key"]
    elif kind == "patch":
        try:
            out["value"] = json.loads(text)
        except ValueError:
            raise state.OpError("json")
    return out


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


def run_stage_transforms(P, effect, input_kind, text, on, troots, names, diags, records, reads, when_false,
                         ran, on_edit=False):
    """Run the transforms of one effect on one text (§10.2). Appends records; returns the new text."""
    tev = Evaluator(troots, options=None, record_reads=True)
    for td in P.transforms:
        if not td.applies(effect, input_kind, 0, on_edit=on_edit):
            continue
        path = "/transforms/%d" % td.idx
        if td.when is not None:
            tev.unit = Unit("transform", td.id, "when", td.when_src, path + "/when", effect, on)
            try:
                ok = truthy(tev.eval(td.when))
            except Limit:
                ok = False
            if not ok:
                when_false.setdefault((td.idx, effect), {"transform": td.id, "effect": effect, "on": []})["on"] \
                    .append(on)
                continue
        ran.setdefault((td.idx, effect), td.id)
        fvals, rvals = [], []
        try:
            # Preset 7.8: `size` also bounds the text of each transform tag
            tev.unit = Unit("transform", td.id, "find", td.find_src, path + "/find", effect, on)
            for p in td.find_parts:
                if p[0] == "tag":
                    fvals.append(tev.check_size(tev.eval(p[1])))
            if transforms.find_only_tags(td.find_parts) and all(logic.output_text(v) == "" for v in fvals):
                continue
            tev.unit = Unit("transform", td.id, "replace", td.replace_src, path + "/replace", effect, on)
            for p in td.replace_parts:
                if p[0] == "expr":
                    rvals.append(tev.check_size(tev.eval(p[1])))
        except Limit as lim:
            diags.append(diag("logic.limit", "error", "limit", id=td.id, data={"limit": lim.name}))
            records.append({"transform": td.id, "effect": effect, "input": input_kind, "on": on,
                            "result": "skipped", "reason": "limit"})
            continue
        try:
            new, n = transforms.run_transform(td, text, fvals, rvals, names)
        except TimeoutError:
            diags.append(diag("transform.timeout", "warning", "transform ran over its time budget", id=td.id,
                              path=path + "/find"))
            records.append({"transform": td.id, "effect": effect, "input": input_kind, "on": on,
                            "result": "skipped", "reason": "timeout"})
            continue
        except Exception:
            diags.append(diag("transform.error", "warning", "transform could not run", id=td.id, path=path + "/find"))
            records.append({"transform": td.id, "effect": effect, "input": input_kind, "on": on,
                            "result": "skipped", "reason": "error"})
            continue
        if n:
            records.append({"transform": td.id, "effect": effect, "input": input_kind, "on": on,
                            "result": "matched", "matches": n})
            text = new
    for d in tev.diags:
        u = d["unit"]
        diags.append(diag(d["code"], d["level"], d["message"], id=u.owner_id, path=u.path, src=u.src,
                          index=d["pos_index"], data=d.get("data")))
    reads.extend(tev.reads)
    return text


def commit_reply(P, A, inp):
    """The commit stage for the reply in `inp["reply"]` after assembly `A`."""
    C = CommitResult()
    C.diagnostics = []
    diags = C.diagnostics
    reply = inp.get("reply") or {}
    gtype = A.gen_type
    R = reply.get("text")
    reply_text = R
    if R is not None and getattr(A, "starts_reply", False):
        # §9.4 Start of the reply: the reply text is the prefill followed by R; with includes_prefill, reply.text
        # already holds it (FORMAT `reply`)
        if reply.get("includes_prefill"):
            R = R[len(A.prefill):] if R.startswith(A.prefill) else R
        else:
            reply_text = A.prefill + R
    elif R is not None and reply.get("includes_prefill") and A.prefill and R.startswith(A.prefill):
        R = R[len(A.prefill):]
        reply_text = R
    C.R = R
    C.captures = []
    C.stripped = []
    C.commit = None
    C.stored = None
    C.display = None
    C.reads = []
    C.transforms = []
    C.unmatched = []
    C.when_false = []
    C.reasoning = None
    C.capture_errors = []
    names = A.names
    opts = A.options
    status = reply.get("status", "completed")
    target_idx = A.target_idx
    history_all = inp.get("history") or []
    is_continue = gtype == "continue" and target_idx is not None
    # the state of the path as the host holds it when nothing is committed
    if is_continue:
        _, sts, _ = state.replay(P.variables, inp.get("state"), history_all, target_idx + 1)
        held_state = sts[-1] if sts else A.start_state
    else:
        held_state = A.snapshot
    if gtype in ("quiet", "impersonate"):
        C.status, C.reason = "discarded", gtype
        C.state_after = deep_copy(held_state)
        C.reply_id = None
        return C
    if status == "stopped":
        C.status = "kept_stopped"
        troots = {"opt": opts, "chat": held_state["chat"], "global": A.roots["global"], "char": names["char"],
                  "user": names["user"]}
        ran = {}
        wf = {}
        C.stored = run_stage_transforms(P, "stored", "assistant", (reply_text if not is_continue else R) or "", {"reply": True}, troots, names, diags,
                                        C.transforms, C.reads, wf, ran)
        whole = C.stored
        if is_continue:
            whole = (history_all[target_idx].get("content") or "") + C.stored
        C.display = run_stage_transforms(P, "display", "assistant", whole, {"reply": True}, troots, names,
                                         diags, C.transforms, C.reads, wf, ran)
        C.when_false = sorted(wf.values(), key=lambda x: (0 if x["effect"] == "stored" else 1,))
        C.unmatched = _unmatched(P, ran, C.transforms)
        C.state_after = deep_copy(held_state)
        return C
    C.status = "committed"
    S0 = A.state_level == "S0"
    # ---- template part and picks (§9.5)
    template_ops = [{"op": "set", "var": w["target"], "value": deep_copy(w["value"])} for w in A.writes
                    if w["staged"]]
    picks = deep_copy(A.staged["picks"])
    if is_continue:
        tmsg = history_all[target_idx]
        tcommit, _, _, _ = state.active_commit(tmsg)
        template_ops = deep_copy((tcommit or {}).get("template") or []) + template_ops
        joined = deep_copy((tcommit or {}).get("picks") or {})
        joined.update(picks)
        picks = joined
    if S0:
        template_ops, picks = [], {}
    # ---- captures over R (§9.4)
    if is_continue:
        text = msg_raw(history_all[target_idx]) + (R or "")
        base_state = state.start_state(P.variables, inp.get("state"))
        _, sts, _ = state.replay(P.variables, inp.get("state"), history_all, target_idx)
        base_state = deep_copy(sts[-1]) if sts else base_state
        work_chat = dict(base_state["chat"])
        for op in template_ops:
            try:
                tmp = dict(work_chat)
                state.apply_op(tmp, op)
                work_chat = tmp
            except state.OpError:
                pass
    else:
        text = reply_text or ""
        work_chat = deep_copy(A.working_chat) if not S0 else state.declared_defaults(P.variables)
    croots = {"opt": opts, "chat": work_chat}
    cev = Evaluator(croots, record_reads=True)
    # Preset revision 15 §9.4: each capture is all or nothing on its own. `entries` holds, in document order, every
    # capture that ran: (def, regex, matches, trace record, matching failure or None).
    entries = []
    for cd in P.captures:
        rec = {"id": cd.id, "ran": False, "no_match": True, "matches": [], "ranges": [], "ops": []}
        C.captures.append(rec)
        if not cd.valid:
            continue
        if cd.when is not None:
            cev.unit = Unit("capture", cd.id, "when", cd.when_src, "/captures/%d/when" % cd.idx)
            try:
                ok = truthy(cev.eval(cd.when))
            except Limit:
                ok = False
            if not ok:
                continue
        rec["ran"] = True
        try:
            rx = jsregex.compile_js(cd.pattern, cd.flags)
            ms = list(rx.finditer(text, timeout=transforms.TIME_BUDGET_S))
        except TimeoutError:
            entries.append((cd, None, [], rec, {"capture": cd.id, "reason": "timeout", "message": "the pattern ran "
                                                "over its time budget", "path": "/captures/%d/pattern" % cd.idx}))
            continue
        except Exception:
            entries.append((cd, None, [], rec, {"capture": cd.id, "reason": "regex_error",
                                                "message": "the pattern could not run",
                                                "path": "/captures/%d/pattern" % cd.idx}))
            continue
        rec["matches"] = [m.group(0) for m in ms]
        rec["ranges"] = [[_u16(text, m.start()), _u16(text, m.end())] for m in ms]
        rec["no_match"] = not ms
        entries.append((cd, rx, ms, rec, None))
    for d in cev.diags:
        u = d["unit"]
        diags.append(diag(d["code"], d["level"], d["message"], id=u.owner_id, path=u.path, src=u.src,
                          index=d["pos_index"], data=d.get("data")))
    C.reads.extend(cev.reads)
    # ---- §9.4 step 2: apply one capture at a time, each on a copy of the working copy
    records = []      # §9.5 capture records, in document order
    errors = []       # §9.4 step 3, in document order
    failed_ids = set()
    work = dict(work_chat)
    for cd, rx, ms, rec, merr in entries:
        if merr is not None:
            errors.append(merr)
            failed_ids.add(cd.idx)
            continue
        if not ms or S0:
            continue  # applied with no operation: no record (at S0 operations are ignored, §9.6)
        trial = dict(work)
        rops, ferr = [], None
        for mi, m in enumerate(ms):
            for oi, op in enumerate(cd.ops):
                try:
                    rop = resolve_op(op, m, rx)
                    state.apply_op(trial, rop)
                except state.OpError as e:
                    ferr = {"capture": cd.id, "match": mi, "op": oi, "reason": e.reason,
                            "message": "operation %s failed: %s" % (op["op"], e.reason),
                            "path": "/captures/%d/ops/%d" % (cd.idx, oi)}
                    break
                rops.append(rop)
            if ferr:
                break
        if ferr:
            errors.append(ferr)
            failed_ids.add(cd.idx)
            continue
        work = trial
        rec["ops"] = rops
        records.append({"capture": cd.id, "ops": rops})
    C.capture_errors = [{k: e[k] for k in ("capture", "match", "op", "reason") if k in e} for e in errors]
    for e in errors:
        data = {k: e[k] for k in ("capture", "match", "op", "reason") if k in e}
        diags.append(diag("capture.error", "error", e["message"], id=e["capture"], path=e["path"], data=data))
    # ---- strip (§9.4 step 4): applied captures with strip: true, except ranges that overlap a failed match
    failed_ranges = [(m.start(), m.end()) for cd, rx, ms, rec, merr in entries if cd.idx in failed_ids
                     for m in ms]
    cp_ranges = []
    for cd, rx, ms, rec, merr in entries:
        if cd.idx in failed_ids or not cd.strip:
            continue
        for m in ms:
            a, b = m.start(), m.end()
            if any(a < fb and fa < b for fa, fb in failed_ranges):
                continue
            cp_ranges.append((a, b))
    merged = []
    for a, b in sorted(cp_ranges):
        if a == b:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    C.stripped = [[_u16(text, a), _u16(text, b)] for a, b in merged]
    tidied = strip_and_tidy(text, cp_ranges)
    # ---- the commit (§9.5) and the state after
    C.commit = {"template": template_ops, "picks": picks, "captures": [] if S0 else records}
    if C.capture_errors:
        C.commit["capture_errors"] = deep_copy(C.capture_errors)
    if S0:
        C.state_after = deep_copy(held_state if not is_continue else held_state)
    else:
        if is_continue:
            after = deep_copy(base_state)
        else:
            after = deep_copy(A.snapshot)
        tmp_diags = []
        state.apply_commit(after, C.commit, "/reply/commit", reply.get("id", "reply"), tmp_diags)
        if is_continue:
            tmsg = history_all[target_idx]
            _, _, manuals, mwhere = state.active_commit(tmsg)
            state.apply_manuals(after, manuals, "/history/%d%s" % (target_idx, mwhere), tmsg.get("id"), tmp_diags)
        diags.extend(tmp_diags)
        C.state_after = after
    # ---- stored and display (§9.4 step 5, §10.1)
    troots = {"opt": opts, "chat": C.state_after["chat"], "global": A.roots["global"], "char": names["char"],
              "user": names["user"]}
    ran = {}
    wf = {}
    stored_in = tidied
    C.stored = run_stage_transforms(P, "stored", "assistant", stored_in, {"reply": True}, troots, names, diags,
                                    C.transforms, C.reads, wf, ran)
    C.display = run_stage_transforms(P, "display", "assistant", C.stored, {"reply": True}, troots, names, diags,
                                     C.transforms, C.reads, wf, ran)
    reasoning = reply.get("reasoning")
    if reasoning is not None:
        rs = run_stage_transforms(P, "stored", "reasoning", reasoning, {"reply": True}, troots, names, diags,
                                  C.transforms, C.reads, wf, ran)
        rd = run_stage_transforms(P, "display", "reasoning", rs, {"reply": True}, troots, names, diags,
                                  C.transforms, C.reads, wf, ran)
        C.reasoning = {"R": reasoning, "stored": rs, "display": rd}
    # order: stored before display (records were appended in that order per input)
    C.transforms.sort(key=lambda r: (0 if r["effect"] == "stored" else 1))
    C.when_false = [v for k, v in sorted(wf.items(), key=lambda kv: (0 if kv[0][1] == "stored" else 1, kv[0][0]))]
    C.unmatched = _unmatched(P, ran, C.transforms)
    C.raw_text = text
    return C


def _unmatched(P, ran, records):
    matched = {(r["transform"], r["effect"]) for r in records}
    out = []
    for (idx, effect), tid in sorted(ran.items(), key=lambda kv: (kv[0][1] != "stored", kv[0][0])):
        if (tid, effect) not in matched:
            out.append({"transform": tid, "effect": effect})
    out.sort(key=lambda x: next(td.idx for td in P.transforms if td.id == x["transform"]))
    return out


def stored_user_text(P, text, opts, chat, names, global_=None):
    """A user message as the host stores it (§10.1: `stored` transforms with input `user`)."""
    troots = {"opt": opts, "chat": chat, "global": global_ or {}, "char": names["char"], "user": names["user"]}
    recs, reads, wf, ran, diags = [], [], {}, {}, []
    out = run_stage_transforms(P, "stored", "user", text, {"message": "new"}, troots, names, diags, recs, reads,
                               wf, ran)
    return out, recs
