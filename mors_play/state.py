"""Chat state (Preset 0.1 §9): resolved operations, commits and history-correct replay (S2).

State is `{"chat": {name: value}, "picks": {key: value}}`. The state for a history is the declared defaults
(and an empty pick map), then the chat's start-state manual commits, then for each message on the path its
commit (template part, picks, capture records) and its manual commits (§9.6). This module computes it by
replaying commits ("S2 by replay").
"""
import math

from .logic import as_number, values_equal
from .util import deep_copy, norm_num


class OpError(Exception):
    def __init__(self, reason, message=""):
        super().__init__(message or reason)
        self.reason = reason


def split_var(var):
    """`chat.name.key...` -> (name, [keys]); raises OpError('path') on anything else."""
    parts = var.split(".")
    if len(parts) < 2 or parts[0] != "chat" or not parts[1]:
        raise OpError("path", "not a chat variable: %s" % var)
    return parts[1], parts[2:]


def _get_path(chat, name, keys):
    v = chat.get(name)
    for k in keys:
        if v is None:
            return None
        if not isinstance(v, dict):
            raise OpError("path", "a non-map is in the way")
        v = v.get(k)
    return v


def _set_path(chat, name, keys, value):
    if not keys:
        chat[name] = value
        return
    cur = chat.get(name)
    if cur is None:
        cur = {}
    elif not isinstance(cur, dict):
        raise OpError("path", "a non-map is in the way")
    else:
        cur = dict(cur)
    chat[name] = cur
    for k in keys[:-1]:
        nxt = cur.get(k)
        if nxt is None:
            nxt = {}
        elif not isinstance(nxt, dict):
            raise OpError("path", "a non-map is in the way")
        else:
            nxt = dict(nxt)
        cur[k] = nxt
        cur = nxt
    cur[keys[-1]] = value


def deep_merge(target, source, key=None):
    """JSON deep merge of §9.4: maps merge recursively, null sets null, lists of maps merge by `key`."""
    out = dict(target)
    for k, v in source.items():
        t = out.get(k)
        if isinstance(t, dict) and isinstance(v, dict):
            out[k] = deep_merge(t, v, key)
        elif (key is not None and isinstance(t, list) and isinstance(v, list)
              and all(isinstance(x, dict) for x in t) and all(isinstance(x, dict) for x in v)):
            out[k] = merge_lists_by_key(t, v, key)
        else:
            out[k] = deep_copy(v)
    return out


def _json_eq(a, b):
    """JSON equality: the same type and contents, numbers by value, whatever the order of map members (§9.4,
    revision 17: merge-by-key compares keys as JSON values)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) == type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(_json_eq(a[k], b[k]) for k in a)
    return type(a) == type(b) and a == b


def merge_lists_by_key(t, v, key):
    """Each source item merges into the first target item whose `key` member equals its own (as JSON values)."""
    out = [dict(x) for x in t]
    for item in v:
        if key in item:
            for i, existing in enumerate(out):
                if key in existing and _json_eq(existing[key], item[key]):
                    out[i] = deep_merge(existing, item, key)
                    break
            else:
                out.append(deep_copy(item))
        else:
            out.append(deep_copy(item))
    return out


# ---------------------------------------------------------------- JSON Patch (RFC 6902)


def _ptr(path):
    if path == "":
        return []
    if not path.startswith("/"):
        raise OpError("patch", "bad pointer")
    return [p.replace("~1", "/").replace("~0", "~") for p in path[1:].split("/")]


def _json_equal(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) == type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(_json_equal(a[k], b[k]) for k in a)
    return type(a) == type(b) and a == b


def _resolve(doc, tokens):
    cur = doc
    for t in tokens:
        if isinstance(cur, dict):
            if t not in cur:
                raise OpError("patch", "missing member")
            cur = cur[t]
        elif isinstance(cur, list):
            if not t.isdigit() or (len(t) > 1 and t[0] == "0") or int(t) >= len(cur):
                raise OpError("patch", "bad index")
            cur = cur[int(t)]
        else:
            raise OpError("patch", "not a container")
    return cur


def _add(doc, tokens, value):
    if not tokens:
        return deep_copy(value)
    parent = _resolve(doc, tokens[:-1])
    last = tokens[-1]
    if isinstance(parent, dict):
        parent[last] = deep_copy(value)
    elif isinstance(parent, list):
        if last == "-":
            parent.append(deep_copy(value))
        elif last.isdigit() and not (len(last) > 1 and last[0] == "0") and int(last) <= len(parent):
            parent.insert(int(last), deep_copy(value))
        else:
            raise OpError("patch", "bad index")
    else:
        raise OpError("patch", "not a container")
    return doc


def _remove(doc, tokens):
    if not tokens:
        raise OpError("patch", "cannot remove the root")
    parent = _resolve(doc, tokens[:-1])
    last = tokens[-1]
    if isinstance(parent, dict):
        if last not in parent:
            raise OpError("patch", "missing member")
        return doc, parent.pop(last)
    if isinstance(parent, list):
        if not last.isdigit() or int(last) >= len(parent):
            raise OpError("patch", "bad index")
        return doc, parent.pop(int(last))
    raise OpError("patch", "not a container")


def json_patch(doc, ops):
    """RFC 6902, all or nothing (raises OpError('patch'))."""
    doc = deep_copy(doc)
    if not isinstance(ops, list):
        raise OpError("patch", "a patch is a list")
    for op in ops:
        if not isinstance(op, dict) or "op" not in op or "path" not in op:
            raise OpError("patch", "bad operation")
        kind = op["op"]
        tokens = _ptr(op["path"])
        if kind == "add":
            doc = _add(doc, tokens, op.get("value"))
        elif kind == "remove":
            doc, _ = _remove(doc, tokens)
        elif kind == "replace":
            _resolve(doc, tokens)
            if not tokens:
                doc = deep_copy(op.get("value"))
            else:
                doc, _ = _remove(doc, tokens)
                doc = _add(doc, tokens, op.get("value"))
        elif kind == "move":
            src = _ptr(op.get("from", ""))
            doc, v = _remove(doc, src)
            doc = _add(doc, tokens, v)
        elif kind == "copy":
            v = _resolve(doc, _ptr(op.get("from", "")))
            doc = _add(doc, tokens, v)
        elif kind == "test":
            if not _json_equal(_resolve(doc, tokens), op.get("value")):
                raise OpError("patch", "test failed")
        else:
            raise OpError("patch", "unknown operation")
    return doc


# ---------------------------------------------------------------- resolved operations (§9.4, §9.5)


def apply_op(chat, op):
    """Apply one resolved operation to `chat` (a dict, changed in place). Raises OpError(reason)."""
    name, keys = split_var(op["var"])
    kind = op["op"]
    if kind == "set":
        _set_path(chat, name, keys, deep_copy(op.get("value")))
        return
    if kind == "unset":
        _set_path(chat, name, keys, None)
        return
    cur = _get_path(chat, name, keys)
    if kind in ("push", "remove", "pop", "shift"):
        if cur is None:
            cur = []
        if not isinstance(cur, list):
            raise OpError("not_a_list")
        if kind == "push":
            new = list(cur) + [deep_copy(op.get("value"))]
        elif kind == "remove":
            new = [x for x in cur if not values_equal(x, op.get("value"))]
        elif kind == "pop":
            new = list(cur[:-1])
        else:
            new = list(cur[1:])
        _set_path(chat, name, keys, new)
        return
    if kind == "append":
        if cur is None:
            cur = ""
        if not isinstance(cur, str):
            raise OpError("not_text")
        v = op.get("value")
        _set_path(chat, name, keys, cur + (v if isinstance(v, str) else ""))
        return
    if kind == "add":
        base = 0 if cur is None else as_number(cur)
        inc = as_number(op.get("value"))
        if base is None or inc is None:
            raise OpError("not_numeric")
        r = float(base) + float(inc)
        if math.isinf(r) or math.isnan(r):
            raise OpError("not_numeric")
        _set_path(chat, name, keys, norm_num(r))
        return
    if kind == "merge":
        v = op.get("value")
        if cur is None:
            cur = {}
        if v is None:
            v = {}
        if not isinstance(cur, dict) or not isinstance(v, dict):
            raise OpError("not_a_map")
        _set_path(chat, name, keys, deep_merge(cur, v, op.get("key")))
        return
    if kind == "patch":
        _set_path(chat, name, keys, json_patch(cur, op.get("value")))
        return
    raise OpError("path", "unknown operation %s" % kind)


def apply_all(chat, ops):
    """All or nothing. Returns (new_chat, None) or (chat unchanged, (index, reason))."""
    work = dict(chat)
    for i, op in enumerate(ops):
        try:
            apply_op(work, op)
        except OpError as e:
            return chat, (i, e.reason)
    return work, None


# ---------------------------------------------------------------- the path's state (§9.6)


def declared_defaults(variables):
    """Chat variables at their declared defaults; the later of two declarations of a name is skipped."""
    out = {}
    for v in variables or []:
        if v.get("scope") == "chat" and v.get("name") not in out:
            out[v["name"]] = deep_copy(v.get("default"))
    return out


def start_state(variables, given=None):
    """The state before the first history message: declared defaults, completed by a given partial state."""
    chat = declared_defaults(variables)
    picks = {}
    if given:
        for k, v in (given.get("chat") or {}).items():
            chat[k] = deep_copy(v)
        picks.update(deep_copy(given.get("picks") or {}))
    return {"chat": chat, "picks": picks}


def active_commit(msg):
    """(commit, record path suffix, manual commits) of a history message, the active swipe's for a message with
    swipes. The manual commits are [(record path suffix, manual commit)] in replay order (Preset §9.7 revision 19,
    State §10.2): the message's own of scope `message` (on a message with swipes, its `manual`; on one without, those
    of its `manual` with that scope), then the active swipe's, each in the order made."""
    if "swipes" in msg:
        i = msg.get("active", 0)
        sw = msg["swipes"][i] if 0 <= i < len(msg["swipes"]) else {}
        manuals = [("/manual/%d" % j, mc) for j, mc in enumerate(msg.get("manual") or [])]
        manuals += [("/swipes/%d/manual/%d" % (i, j), mc) for j, mc in enumerate(sw.get("manual") or [])]
        return sw.get("commit"), "/swipes/%d/commit" % i, manuals
    own = [(j, mc) for j, mc in enumerate(msg.get("manual") or [])]
    manuals = [("/manual/%d" % j, mc) for j, mc in own if (mc or {}).get("scope") == "message"]
    manuals += [("/manual/%d" % j, mc) for j, mc in own if (mc or {}).get("scope") != "message"]
    return msg.get("commit"), "/commit", manuals


def apply_commit(state, commit, where, msg_id, diags, parts=("template", "picks", "captures")):
    """Apply a commit to a state: template ops one by one, picks, then each capture record all or nothing.

    Preset revision 15 §9.5, §9.6: `captures` is a list of capture records `{capture, ops}`; a record that does not
    apply is skipped whole with `state.replay` at `…/captures/<i>/ops/<j>`, and the other records still apply.
    """
    chat = state["chat"]
    picks = state["picks"]
    if not commit:
        return
    if "template" in parts:
        for i, op in enumerate(commit.get("template") or []):
            try:
                tmp = dict(chat)
                apply_op(tmp, op)
                chat.clear()
                chat.update(tmp)
            except OpError as e:
                diags.append({"code": "state.replay", "level": "warning", "id": msg_id,
                              "path": "%s/template/%d" % (where, i), "data": {"reason": e.reason}})
    if "picks" in parts:
        for k, v in (commit.get("picks") or {}).items():
            picks[k] = deep_copy(v)
    if "captures" in parts:
        for i, rec in enumerate(commit.get("captures") or []):
            new, err = apply_all(chat, rec.get("ops") or [])
            if err:
                diags.append({"code": "state.replay", "level": "warning", "id": msg_id,
                              "path": "%s/captures/%d/ops/%d" % (where, i, err[0]), "data": {"reason": err[1]}})
            else:
                chat.clear()
                chat.update(new)


def apply_manuals(state, manuals, where, msg_id, diags):
    """`manuals`: [(record path suffix, manual commit)], as `active_commit` gives them."""
    for suffix, mc in manuals or []:
        new, err = apply_all(state["chat"], mc.get("ops") or [])
        if err:
            diags.append({"code": "state.replay", "level": "warning", "id": msg_id,
                          "path": "%s%s/ops/%d" % (where, suffix, err[0]), "data": {"reason": err[1]}})
        else:
            state["chat"].clear()
            state["chat"].update(new)


def replay(variables, given_start, history, upto=None, record_prefix="/history"):
    """State after each message of `history[:upto]` (S2 replay).

    Returns (states, diags): states[i] is the state after message i (its commit and manual commits);
    states[-1] for the whole prefix is also returned as `final` via states[-1] or the start state.
    """
    state = start_state(variables, given_start)
    start = deep_copy(state)
    diags = []
    states = []
    n = len(history) if upto is None else upto
    for i, msg in enumerate(history[:n]):
        commit, cwhere, manuals = active_commit(msg)
        base = "%s/%d" % (record_prefix, i)
        apply_commit(state, commit, base + cwhere, msg.get("id"), diags)
        apply_manuals(state, manuals, base, msg.get("id"), diags)
        states.append(deep_copy(state))
    return start, states, diags
