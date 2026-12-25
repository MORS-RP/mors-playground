"""Trace 0.3 comparison (§6), as far as these tests need it: inputs, then decision members."""
import json

ASSEMBLY_DECISIONS = ["options", "snapshot", "blocks", "messages", "reads", "writes", "draws", "picks", "staged",
                      "removed", "transforms", "unmatched", "when_false", "diagnostics"]
COMMIT_DECISIONS = ["captures", "stripped", "commit", "state_after", "stored", "display", "reads", "transforms",
                    "unmatched", "when_false", "diagnostics"]
TURN_INPUTS = ["index", "chat_length", "generation", "greeting_index", "message_id", "seed", "requested_target",
               "reply", "preset", "gen", "clock", "model", "selections"]
RUN_INPUTS = ["preset", "inputs", "start_state", "seed"]
NORMATIVE = {
    "option.invalid_selection": ("reason",), "capture.error": ("reason", "capture", "match", "op"),
    "logic.limit": ("limit",), "lore.unbound_anchor": ("slot", "fallback"), "preset.invalid": ("check",),
}


def canon(v):
    return json.dumps(v, sort_keys=True, ensure_ascii=False)


def strip_measured(v, units_shared):
    """Drop `units` and `budget` (the `assembly.units` kind) when only one trace claims them."""
    if units_shared:
        return v
    if isinstance(v, list):
        return [strip_measured(x, False) for x in v]
    if isinstance(v, dict):
        return {k: strip_measured(x, False) for k, x in v.items() if k not in ("units",)}
    return v


def diag_key(d):
    data = {k: v for k, v in (d.get("data") or {}).items() if k in NORMATIVE.get(d["code"], ())}
    return canon({k: d.get(k) for k in ("code", "severity", "ref", "id", "path", "pos", "agent")} | {"data": data})


def compare_docs(mine, exp):
    """Returns (input differences, decision differences) between two traces."""
    shared = set(mine["producer"].get("records", ["lore"])) & set(exp["producer"].get("records", ["lore"]))
    units_shared = "assembly.units" in shared
    inputs, decisions = [], []
    for k in RUN_INPUTS:
        if k in exp["run"] and canon(mine["run"].get(k)) != canon(exp["run"][k]):
            inputs.append("run." + k)
    for k in ("state_level", "allow_overrides", "context_limit"):
        if canon(mine["run"]["settings"].get(k)) != canon(exp["run"]["settings"].get(k)):
            inputs.append("run.settings." + k)
    if sorted(map(diag_key, mine["run"].get("diagnostics", []))) != \
            sorted(map(diag_key, exp["run"].get("diagnostics", []))):
        decisions.append("run.diagnostics")
    if len(mine["turns"]) != len(exp["turns"]):
        inputs.append("turns (count)")
        return inputs, decisions
    for i, (t, e) in enumerate(zip(mine["turns"], exp["turns"])):
        for k in TURN_INPUTS:
            if k in e and canon(t.get(k)) != canon(e[k]):
                inputs.append("turns[%d].%s" % (i, k))
        if canon(t.get("target")) != canon(e.get("target")):
            decisions.append("turns[%d].target" % i)
        for part, members in (("assembly", ASSEMBLY_DECISIONS), ("commit", COMMIT_DECISIONS)):
            if part not in shared or part not in e:
                continue
            for k in members:
                if k not in e[part]:
                    continue
                a, b = t[part].get(k), e[part][k]
                if k == "diagnostics":
                    if sorted(map(diag_key, a or [])) != sorted(map(diag_key, b)):
                        decisions.append("turns[%d].%s.%s" % (i, part, k))
                    continue
                if canon(strip_measured(a, units_shared)) != canon(strip_measured(b, units_shared)):
                    decisions.append("turns[%d].%s.%s" % (i, part, k))
        if "commit" in shared and "commit" in e:
            for k in ("stored", "display"):
                ra, rb = (t["commit"].get("reasoning") or {}), (e["commit"].get("reasoning") or {})
                if canon(ra.get(k)) != canon(rb.get(k)):
                    decisions.append("turns[%d].commit.reasoning.%s" % (i, k))
    return inputs, decisions
