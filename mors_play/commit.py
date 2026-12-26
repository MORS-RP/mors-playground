"""The commit stage (Preset 0.1 §9.3–§9.5, §10.1–§10.3): captures over the reply, one state commit, the stored
and display text. Records what MORS Trace 0.3 §2.6 needs.
"""
import json
import re

from . import jsregex, logic, state, transforms
from .logic import Evaluator, Limit, Unit, truthy
from .preset import diag, msg_raw
from .util import deep_copy, js_trim, norm_num, utf16_len

from .captext import BOOL_FALSE, BOOL_TRUE, convert_as, strip_and_tidy, _first_two_breaks  # noqa: F401


class CommitResult:
    pass


def _u16(text, i):
    return jsregex.utf16_index(text, i)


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


def run_stage_transforms(P, effect, input_kind, text, on, troots, names, diags, records, reads, when_false,
                         ran, on_edit=False):
    """Run the transforms of one effect on one text (§10.2). Appends records; returns the new text."""
    troots = dict(troots)
    host_fns = troots.pop("_host_fns", None)
    tev = Evaluator(troots, options=None, record_reads=True)
    if host_fns:
        tev.host_fns = host_fns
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


def _troots(H, st, opts, A, names):
    chat, state_root = H.roots(st.copy())
    return {"opt": opts, "chat": chat, "state": state_root, "global": A.roots["global"], "char": names["char"],
            "user": names["user"], "_host_fns": H.chat.host_fns(H.P.state_doc)}


def _sdiags(ds):
    from .preset import sdiag
    return [sdiag(d) for d in ds]


def commit_reply(P, A, inp):
    """The commit stage for the reply in `inp["reply"]` after assembly `A` (Preset revision 16: MORS State's
    captures, commit parts and replay, State §6, §7, §8.1)."""
    from . import chatstate
    from .chatstate import Chat, Ctx
    H = A.host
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
    held_st = H.derive(target_idx + 1) if is_continue else A.snapshot_st
    if gtype in ("quiet", "impersonate"):
        C.status, C.reason = "discarded", gtype
        C.state_after = H.view(held_st)
        C.reply_id = None
        return C
    if status == "stopped":
        C.status = "kept_stopped"
        troots = _troots(H, held_st, opts, A, names)
        ran = {}
        wf = {}
        C.stored = run_stage_transforms(P, "stored", "assistant", (reply_text if not is_continue else R) or "",
                                        {"reply": True}, troots, names, diags, C.transforms, C.reads, wf, ran)
        whole = C.stored
        if is_continue:
            whole = (history_all[target_idx].get("content") or "") + C.stored
        C.display = run_stage_transforms(P, "display", "assistant", whole, {"reply": True}, troots, names,
                                         diags, C.transforms, C.reads, wf, ran)
        C.when_false = sorted(wf.values(), key=lambda x: (0 if x["effect"] == "stored" else 1,))
        C.unmatched = _unmatched(P, ran, C.transforms)
        C.state_after = H.view(held_st)
        return C
    C.status = "committed"
    S0 = H.s0
    # ---- template part, picks and lore part (§9.5, State §7.1)
    template_ops = [{"op": "set", "var": w["target"], "value": deep_copy(w["value"])} for w in A.writes
                    if w["staged"]]
    picks = deep_copy(A.staged["picks"])
    lore_part = deep_copy(getattr(A, "lore_part", []) or [])
    tcommit = None
    if is_continue:
        tsw = Chat.active(H.chat.msgs[target_idx])
        tcommit = tsw.get("commit") or {}
        template_ops = deep_copy(tcommit.get("template") or []) + template_ops
        joined = deep_copy(tcommit.get("picks") or {})
        joined.update(picks)
        picks = joined
    if S0:
        template_ops, picks, lore_part = [], {}, []
    # ---- captures (§9.4, State §6.5): the reply text, against the baseline, the lore part, template part and picks
    base_st = A.base_st
    if is_continue:
        text = msg_raw(history_all[target_idx]) + (R or "")
        work = base_st.copy()
        scratch = Ctx()
        for item in lore_part:
            w_, doc_ = H.chat.book_writer((item.get("ref") or {}).get("binding"))
            H.chat.apply_whole(work, item.get("ops") or [], w_, doc_, base_st, scratch)
        H.chat.replay_one_by_one(work, template_ops, "preset", P.state_doc, base_st, scratch, "", None)
        work.picks.update(deep_copy(picks))
    else:
        text = reply_text or ""
        work = A.work_st.copy()
        work.picks.update(deep_copy(picks))
    cev = Evaluator({}, record_reads=True)
    info = {"opt": opts, "ev": cev, "global": A.roots["global"]}
    cctx = Ctx(making=True)
    records, errors, tidied = H.chat.run_captures("reply", text, work, base_st, cctx, info)
    C.captures = info["trace"]
    C.stripped = info["stripped"]
    for d in cev.diags:
        u = d["unit"]
        diags.append(diag(d["code"], d["level"], d["message"], id=u.owner_id, path=u.path, src=u.src,
                          index=d["pos_index"], data=d.get("data")))
    C.reads.extend(cev.reads)
    fallbacks = H.chat.make_fallbacks(work, base_st, cctx)
    diags.extend(_sdiags(cctx.diags))
    C.capture_errors = deep_copy(errors)
    # ---- the commit (§9.5) and the state after
    if S0:
        C.commit = {"template": [], "picks": {}, "captures": []}
    else:
        C.commit = {"template": template_ops, "picks": picks, "captures": records}
        if lore_part:
            C.commit = {"lore": lore_part, **C.commit}
        keep_fb = deep_copy(tcommit.get("fallbacks") or []) if is_continue else fallbacks
        if keep_fb:
            C.commit["fallbacks"] = keep_fb
        if is_continue and tcommit.get("agents"):
            C.commit["agents"] = deep_copy(tcommit["agents"])
    if errors:
        C.commit["capture_errors"] = deep_copy(errors)
    if S0:
        C.state_after = H.view(held_st)
    else:
        after = base_st.copy()
        rctx = Ctx()
        H.chat.apply_commit(after, C.commit, "/reply/commit", reply.get("id", "reply"), base_st, rctx)
        if is_continue:
            tm = H.chat.msgs[target_idx]
            tsw = Chat.active(tm)
            H.chat.apply_manuals(after, tsw.get("manual"), tsw["where"] + "/manual", tm["id"], rctx)
        diags.extend(_sdiags(rctx.diags))
        C.state_after = H.view(after)
        held_st = after
    # ---- stored and display (§9.4 step 5, §10.1)
    troots = _troots(H, held_st, opts, A, names)
    ran = {}
    wf = {}
    C.stored = run_stage_transforms(P, "stored", "assistant", tidied, {"reply": True}, troots, names, diags,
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
