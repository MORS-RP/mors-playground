"""A subset of the MORS Trace 0.3 §7 validation checks (beyond the schema), for the playground's own traces.

Implemented: records, seq, turn_inputs, ref_unresolved, accounting, delivery_mismatch, block_order (with the
preset), message_index, origin_mismatch, lore_origin, draw_index, pick_mismatch, staged_mismatch,
commit_mismatch, capture_mismatch, stripped_mismatch (with the preset), commit_status, state_drift (for a
path recorded turn after turn). Each finding is `(check, where, message)`.
"""
import json
import re

from . import state as state_mod


def _canon(v):
    return json.dumps(v, sort_keys=True)


def check(doc, preset=None, books=None):
    out = []

    def bad(chk, where, msg):
        out.append((chk, where, msg))

    rec = set(doc["producer"].get("records", ["lore"]))
    run = doc["run"]
    bindings = {b["binding"] for b in run.get("books", [])}
    seqs = [t.get("seq") for t in doc["turns"]]
    if len(set(seqs)) != len(seqs) or seqs != sorted(seqs):
        bad("seq", "turns", "seq values repeat or are out of order")
    if "assembly" in rec:
        if "start_state" not in run:
            bad("records", "run", "assembly claimed without run.start_state")
        for k in ("state_level", "allow_overrides", "context_limit"):
            if k not in run.get("settings", {}):
                bad("records", "run.settings", "missing %s" % k)
    prev_after = None
    for ti, t in enumerate(doc["turns"]):
        w = "turns[%d]" % ti
        ok = t.get("status", "ok") == "ok"
        mode = t.get("mode", run.get("mode"))
        if ok and "lore" in rec:
            for k in ("entries", "deliveries", "budget"):
                if k not in t:
                    bad("records", w, "lore claimed, %s missing" % k)
        if ok and "assembly" in rec:
            for k in ("seed", "target", "gen", "clock", "model", "selections", "assembly"):
                if k not in t:
                    bad("records", w, "assembly claimed, %s missing" % k)
        if ok and "commit" in rec and mode != "preview" and "commit" not in t:
            bad("records", w, "commit claimed, commit missing")
        if mode == "preview" and "commit" in t:
            bad("records", w, "a preview turn has a commit stage")
        if not re.fullmatch(r"0|[1-9][0-9]{0,19}", t.get("seed", "0")):
            bad("turn_inputs", w, "seed is not a decimal without leading zeros")
        # ---- lore
        if "entries" in t:
            decided = {}
            for e in t["entries"]:
                key = (e["ref"]["binding"], e["ref"]["entry"])
                if e["ref"]["binding"] not in bindings:
                    bad("ref_unresolved", w, "binding %s not in run.books" % e["ref"]["binding"])
                if key in decided:
                    bad("accounting", w, "two decisions for %s" % (key,))
                decided[key] = e
            if books:
                order = [(b["binding"], x["id"]) for b in books for x in b["book"]["entries"]]
                if [((e["ref"]["binding"], e["ref"]["entry"])) for e in t["entries"]] != order:
                    bad("accounting", w, "decisions are not one per entry in book order")
            delivered = {k for k, e in decided.items() if e["result"] == "delivered"}
            for e in t["entries"]:
                pl = e.get("placement") or {}
                if e["result"] == "delivered":
                    di = pl.get("delivery")
                    if di is None or di >= len(t["deliveries"]) or \
                            e["ref"] not in t["deliveries"][di]["entries"]:
                        bad("delivery_mismatch", w, "delivered entry %s has no matching delivery" % e["ref"])
            for d in t["deliveries"]:
                for r in d["entries"]:
                    if (r["binding"], r["entry"]) not in delivered:
                        bad("delivery_mismatch", w, "delivery lists %s, which is not delivered" % r)
            if "assembly" in t:
                named = set()
                for m in t["assembly"]["messages"]:
                    o = m["origin"]
                    refs = o.get("lore") if isinstance(o.get("lore"), list) else ([o["lore"]] if "lore" in o else [])
                    for r in refs:
                        k = (r["binding"], r["entry"])
                        named.add(k)
                        if k not in delivered:
                            bad("lore_origin", w, "origin names %s, which is not delivered" % (k,))
                for k in delivered - named:
                    bad("lore_origin", w, "delivered entry %s is named by no origin" % (k,))
        # ---- assembly
        a = t.get("assembly")
        if a:
            msgs = a["messages"]
            for i, m in enumerate(msgs):
                if m["index"] != i:
                    bad("message_index", w, "message %d has index %d" % (i, m["index"]))
            listed = {}
            for b in a["blocks"]:
                ms = b.get("messages", [])
                if ms != sorted(ms):
                    bad("origin_mismatch", w, "block %s messages not ascending" % b["id"])
                for i in ms:
                    listed.setdefault(i, []).append(b["id"])
            hist_block = None
            if preset:
                ids = [b["id"] for b in preset.get("blocks", [])]
                if [b["id"] for b in a["blocks"]] != ids:
                    bad("block_order", w, "blocks are not every block once, in document order")
                hist_block = next((b["id"] for b in preset.get("blocks", [])
                                   if (b.get("source") or {}).get("from") == "history"), None)
            for i, m in enumerate(msgs):
                o = m["origin"]
                owners = listed.get(i, [])
                if any(k in o for k in ("depth_prompt", "continue", "channel")) or \
                        ("lore" in o and "block" not in o):
                    if owners:
                        bad("origin_mismatch", w, "message %d is listed by a block" % i)
                    continue
                if len(owners) != 1:
                    bad("origin_mismatch", w, "message %d is listed by %d blocks" % (i, len(owners)))
                    continue
                if "block" in o and o["block"] != owners[0]:
                    bad("origin_mismatch", w, "message %d origin block %s, listed by %s" % (i, o["block"], owners[0]))
                if "examples" in o and o["examples"] != owners[0]:
                    bad("origin_mismatch", w, "message %d examples origin mismatch" % i)
                if "history" in o and hist_block and owners[0] != hist_block:
                    bad("origin_mismatch", w, "history message %d listed by %s" % (i, owners[0]))
            for i, d in enumerate(a["draws"]):
                if d["index"] != i and a["draws"][0]["index"] + i != d["index"]:
                    bad("draw_index", w, "draw indexes are not consecutive")
            if run["settings"].get("state_level") in ("S1", "S2"):
                limited = {b["id"] for b in a["blocks"] if b.get("reason") == "limit"}
                pk = [(p["block"], _canon(p["pos"]), _canon(p["value"])) for p in a["picks"]]
                dr = [(d["block"], _canon(d["pos"]), _canon(d["result"])) for d in a["draws"] if d["fn"] == "pick"
                      and d["block"] not in limited]
                if sorted(pk) != sorted(dr):
                    bad("pick_mismatch", w, "picks and pick draws differ")
            fold = dict(a["snapshot"]["chat"])
            written = []
            for wr in a["writes"]:
                if wr["staged"]:
                    try:
                        state_mod.apply_op(fold, {"op": "set", "var": wr["target"], "value": wr["value"]})
                    except state_mod.OpError:
                        pass
                    written.append(wr["target"].split(".")[1])
            if _canon({k: fold[k] for k in written}) != _canon(a["staged"]["chat"]):
                bad("staged_mismatch", w, "staged.chat is not the fold of the staged writes")
            if _canon({p["key"]: p["value"] for p in a["picks"]}) != _canon(a["staged"]["picks"]):
                bad("staged_mismatch", w, "staged.picks is not the staged picks")
            # state drift along a recorded path (S2)
            if prev_after is not None and run["settings"].get("state_level") == "S2" and \
                    t.get("generation") == "normal" and _canon(a["snapshot"]) != _canon(prev_after):
                bad("state_drift", w, "snapshot differs from the previous turn's state_after")
        # ---- commit
        c = t.get("commit")
        if c:
            if t.get("generation") in ("quiet", "impersonate") and not (c["status"] == "discarded"):
                bad("commit_status", w, "quiet/impersonate not discarded")
            if (t.get("reply") is None) != (c["status"] == "discarded"):
                bad("commit_status", w, "reply and status disagree")
            if c["status"] == "committed" and a:
                cm = c["commit"]
                tmpl = [{"op": "set", "var": x["target"], "value": x["value"]} for x in a["writes"] if x["staged"]]
                if t.get("generation") != "continue" and _canon(cm["template"]) != _canon(tmpl):
                    bad("commit_mismatch", w, "commit.template is not the staged writes")
                if t.get("generation") != "continue" and _canon(cm["picks"]) != _canon(a["staged"]["picks"]):
                    bad("commit_mismatch", w, "commit.picks is not staged.picks")
                # Trace 0.3 §7 (Preset revision 15): one record {capture, ops} per capture with operations
                recs = [{"capture": cap["id"], "ops": cap["ops"]} for cap in c["captures"] if cap["ops"]]
                if _canon(recs) != _canon(cm["captures"]):
                    bad("commit_mismatch", w, "commit.captures is not one record per capture with operations")
                errs = [e["capture"] for e in cm.get("capture_errors") or []]
                order = [cap["id"] for cap in c["captures"]]
                if any(cap["ops"] for cap in c["captures"] if cap["id"] in errs) or \
                        [i for i in order if i in errs] != errs:
                    bad("commit_mismatch", w, "capture_errors disagree with the captures")
            R = c.get("R") or ""
            r16 = sum(2 if ord(ch) > 0xFFFF else 1 for ch in R)
            for cap in c["captures"]:
                if cap["no_match"] != (not cap["matches"]):
                    bad("capture_mismatch", w, "no_match disagrees with matches for %s" % cap["id"])
                if len(cap["matches"]) != len(cap["ranges"]):
                    bad("capture_mismatch", w, "matches and ranges differ in length for %s" % cap["id"])
                if cap["ranges"] != sorted(cap["ranges"]):
                    bad("capture_mismatch", w, "ranges out of order for %s" % cap["id"])
                if t.get("generation") != "continue" and any(b > r16 for _, b in cap["ranges"]):
                    bad("capture_mismatch", w, "a range lies outside R")
            if preset and c["status"] == "committed":
                strip_ids = {x["id"] for x in preset.get("captures", []) if x.get("strip", True)}
                failed = {e["capture"] for e in c["commit"].get("capture_errors") or []}
                fr = [r for cap in c["captures"] if cap["id"] in failed for r in cap["ranges"]]
                rs = sorted(r for cap in c["captures"] if cap["id"] in strip_ids and cap["id"] not in failed
                            for r in cap["ranges"] if not any(r[0] < b and a < r[1] for a, b in fr))
                exp = []
                for s, e in rs:
                    if s == e:
                        continue
                    if exp and s <= exp[-1][1]:
                        exp[-1][1] = max(exp[-1][1], e)
                    else:
                        exp.append([s, e])
                if c["stripped"] != exp:
                    bad("stripped_mismatch", w, "stripped is not the merged union of the strip ranges")
                if [x["id"] for x in c["captures"]] != [x["id"] for x in preset.get("captures", [])]:
                    bad("capture_mismatch", w, "captures are not every capture once, in document order")
            prev_after = c.get("state_after")
    return out
