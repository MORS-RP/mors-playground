"""The demo content and the recorded chat: valid files, a deterministic replay, and the decisions the replay
mode points visitors at."""
import json
import os

import jsonschema
import pytest

from mors_play import checks
from mors_play.cases import load_case
from mors_play.engine import Demo, Session, load_recording, replay_recording
from mors_play.trace import case_trace, validate

from conftest import DATA


def load(name):
    with open(os.path.join(DATA, name), encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="module")
def replay():
    return replay_recording()


@pytest.fixture(scope="module")
def doc(replay):
    return replay.trace(mode="replayed")


def entry(turn, eid):
    return next(e for e in turn["entries"] if e["ref"]["entry"] == eid)


def test_lorebook_is_valid_mors_lore():
    schema = load(os.path.join("schemas", "lore-0.1.schema.json"))
    jsonschema.Draft202012Validator(schema).validate(load("sallow-point.lore.json"))


def test_lorebook_shape():
    book = load("sallow-point.lore.json")
    entries = book["entries"]
    assert 8 <= len(entries) <= 12
    modes = [e.get("activation", {}).get("mode") for e in entries]
    assert modes.count("always") == 1
    assert any((e.get("placement") or {}).get("slot") == "at_depth" for e in entries)
    groups = [g for e in entries for g in (e.get("activation", {}).get("group") or {}).get("names", [])]
    assert groups.count("dock_talk") == 2
    assert any("timing" in e.get("activation", {}) for e in entries)


def test_preset_is_valid():
    # Preset revision 16: the Preset schema `$ref`s the State schema's `$defs`, registered under its `$id`
    from referencing import Registry, Resource
    schema = load(os.path.join("schemas", "preset-0.1.schema.json"))
    state = load(os.path.join("schemas", "state-0.1.schema.json"))
    reg = Registry().with_resource(state["$id"], Resource.from_contents(state))
    jsonschema.Draft202012Validator(schema, registry=reg).validate(load("lantern.preset.json"))


def test_recording_shape():
    rec = load_recording()
    assert 6 <= len(rec["turns"]) <= 8
    replies = " ".join(t["reply"] for t in rec["turns"])
    assert "[MOOD:" in replies and "[RUMOUR:" in replies and "<sign>" in replies
    assert all("seed" in t for t in rec["turns"])


def test_replay_rebuilds_the_golden_trace(doc):
    """Replaying the recorded chat (same files, same seeds, same replies) gives the same trace."""
    assert json.loads(json.dumps(doc)) == load("recorded-chat.trace.json")


def test_replay_twice_is_identical():
    a = replay_recording().trace(mode="replayed")
    b = replay_recording().trace(mode="replayed")
    assert a == b


def test_replay_trace_valid(doc):
    assert validate(doc) == []


def test_replay_trace_checks(doc):
    demo = Demo()
    findings = checks.check(doc, preset=demo.preset_raw, books=demo.books)
    assert findings == []


def test_lantern_case_trace_checks():
    case, preset = load_case(os.path.join(DATA, "lantern.case.json"))
    assert checks.check(case_trace(case, preset), preset=preset) == []


def test_story_decisions(doc):
    t = doc["turns"]
    assert entry(t[0], "sallow_point")["via"] == "constant"
    assert entry(t[0], "old_mill")["result"] == "delivered"
    ch = entry(t[1], "customs_house")
    assert ch["via"] == "recursion" and ch["woken_by"] == [{"binding": "sallow", "entry": "harbourmaster"}]
    grp = [entry(t[1], "dock_smugglers"), entry(t[1], "dock_strike")]
    assert sorted(e["result"] for e in grp) == ["delivered", "stopped"]
    assert any(e.get("reason") == "group_lost" for e in grp)
    fog = entry(t[2], "fog_week")
    assert fog["result"] == "delivered" and fog["placement"]["requested"]["anchor"] == "at_depth"
    assert any(m["origin"] == {"lore": {"binding": "sallow", "entry": "fog_week"}} for m in t[2]["assembly"]["messages"])
    # turn 5: the mill is more than four messages back, so its entry stops at the key check
    mill = entry(t[4], "old_mill")
    assert (mill["result"], mill["stopped_at"], mill["reason"]) == ("stopped", "match", "no_key_match")
    assert entry(t[4], "drowned_bell")["via"] == "sticky"
    assert entry(t[4], "gull_omen")["reason"] == "chance"
    assert entry(t[5], "gull_omen")["result"] == "delivered"
    assert entry(t[6], "drowned_bell")["reason"] == "cooldown"


def test_state_captures_and_transforms(doc):
    t = doc["turns"]
    assert t[0]["commit"]["state_after"]["chat"]["mood"] == "quiet"
    assert t[1]["commit"]["state_after"]["chat"]["rumours"] == ["the harbourmaster owes the Customs House money"]
    assert t[-1]["commit"]["state_after"]["chat"]["visits"] == 7
    assert '<div class="sign"' in t[0]["commit"]["display"]
    assert "[MOOD:" not in t[0]["commit"]["stored"]
    assert "......." not in t[3]["commit"]["stored"] and t[3]["commit"]["transforms"][0]["transform"] == "ellipsis"
    # older signs leave the prompt (prompt transform with depth.min 2)
    assert any(r["transform"] == "sign_prompt_trim" for r in t[-1]["assembly"]["transforms"])
    # the pick is staged once and then held
    assert t[0]["assembly"]["picks"] and not t[1]["assembly"]["picks"]
    assert any("pick" in r for r in t[1]["assembly"]["reads"])


def test_regenerate_replaces_the_reply():
    s = Session(selections={"pov": "second_present"})
    s.add_user("Evening, Mara. Any stew left?")
    p = s.prepare(5)
    s.complete(p, "Mara ladles a bowl. [MOOD: quiet]")
    old_id = s.history[-1]["id"]
    p2 = s.prepare(5, gen_type="regenerate")
    rec = s.complete(p2, "Mara ladles a bowl and says nothing. [MOOD: tired]")
    turn = rec["turn"]
    assert turn["generation"] == "regenerate" and turn["target"] == old_id
    assert len(s.turns) == 1 and s.history[-1]["id"] == turn["reply"]["message_id"] != old_id
    assert turn["assembly"]["snapshot"]["chat"]["visits"] == 0  # the target's baseline
    d = s.trace()
    assert validate(d) == []
    assert checks.check(d, preset=s.demo.preset_raw, books=s.demo.books) == []


def test_preview_turn_without_reply():
    s = Session()
    s.add_user("Hello?")
    rec = s.preview_turn(s.prepare(9))
    d = s.trace(preview=rec)
    assert d["turns"][-1]["mode"] == "preview" and "commit" not in d["turns"][-1]
    assert validate(d) == []
