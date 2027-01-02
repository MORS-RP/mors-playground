"""MORS State 0.1 rules of 2026-12-26 and 2026-12-28 that no vendored conformance case covers yet.

Each test is a small `mors.state.case` (tests/FORMAT.md) run through the same runner as the conformance cases; the
expectations are derived from the State text, with the section named in each test.
"""
import copy

from mors_play.state_cases import compare_state, run_state_case

NOTES = {
    "id": "org.example.playground.notes",
    "name": "Notes (playground test)",
    "variables": [
        {"name": "notes", "scope": "chat", "type": "map", "default": {}, "keys": "lower",
         "values": {"type": "text"}, "writers": ["agent:keeper"]},
        {"name": "tide", "scope": "chat", "type": "number", "default": 4, "max_step": 1,
         "writers": ["agent:keeper"]},
        {"name": "mood", "scope": "chat", "type": "text", "default": "calm"},
    ],
}
GREETING = {"id": "m0", "role": "assistant", "kind": "greeting", "content": "The lamp room is cold."}
PINNED = {"id": "m1", "role": "user", "content": "Pin n7.", "manual": [{"ops": [
    {"op": "set", "var": "chat.notes", "value": {"n2": "a", "n4": "b", "n7": "c"}},
    {"op": "lock", "var": "chat.notes[\"N7\"]"}]}]}
KEEPER = [{"key": "keeper", "declarations": {"uses": [{"namespace": "chat"}]}}]


def run(step, history=None, preset=NOTES, agents=KEEPER, expect=None):
    case = {"format": "mors.state.case", "version": "0.1", "id": "playground-test",
            "engine": {"level": "S2", "hosts": ["preset"]}, "agents": copy.deepcopy(agents),
            "history": copy.deepcopy(history if history is not None else [GREETING, PINNED]), "step": step,
            "expect": expect or {}}
    case["_preset"] = copy.deepcopy(preset)
    case["_books"] = []
    res = run_state_case(case)
    assert compare_state(case["expect"], res) == []
    return res


def test_lock_functions_read_key_path_locks():
    # §3.7: keys normalised as §5.2 step 1 (`keys: "lower"`); the entry n7 is a lock path
    res = run({"kind": "read", "template":
               "{{#each k in state_unlocked_keys('chat.notes')}}{{ k }} {{/each}}"
               "{{#if state_locked('chat.notes', 'N7')}}(pinned){{/if}}"
               "{{#if state_locked('chat.notes', 'n2')}}(n2){{/if}}{{ state_locked('chat.notes') }}"},
              expect={"output": "n2 n4 (pinned)false", "diagnostics": []})
    assert res["state"]["locked"] == ["chat.notes[\"n7\"]"]


def test_lock_functions_whole_variable_and_bad_keys():
    hist = [GREETING, {"id": "m1", "role": "user", "content": "Pin it all.", "manual": [{"ops": [
        {"op": "set", "var": "chat.notes", "value": {"n2": "a"}}, {"op": "lock", "var": "chat.notes"}]}]}]
    # a lock on the variable covers every key path under it, so no key is unlocked (§3.7)
    run({"kind": "read", "template": "{{ state_locked('chat.notes', 'zz') }} {{ len(state_unlocked_keys('chat.notes')) }}"},
        history=hist, expect={"output": "true 0", "diagnostics": []})
    # a key that is not a string gives null with logic.type (§3.7)
    res = run({"kind": "read", "template": "[{{ state_locked('chat.notes', 3) }}]"}, history=hist,
              expect={"output": "[]"})
    assert [d["code"] for d in res["diagnostics"]] == ["logic.type"]


def test_lock_functions_need_a_variable_path():
    # §3.7: the first argument names a variable, as for state_instructions (no `[]` or `.<field>` segments)
    res = run({"kind": "read", "template": "{{ state_locked('chat.notes[]') }}"}, expect={"output": ""})
    assert [d["code"] for d in res["diagnostics"]] == ["logic.parse"]


def test_on_edit_needs_strip_false():
    # §3.5, §6.1: `on_edit` on a capture whose `strip` is not false is a static error (check on_edit)
    preset = dict(copy.deepcopy(NOTES), captures=[
        {"id": "mood", "pattern": "\\[MOOD: ([a-z]+)\\]", "on_edit": True,
         "ops": [{"op": "set", "var": "chat.mood", "value": "$1"}]}])
    res = run({"kind": "export"}, preset=preset)
    found = [d for d in res["diagnostics"] if (d.get("data") or {}).get("check") == "on_edit"]
    assert len(found) == 1 and found[0]["path"] == "/captures/0/on_edit" and found[0]["code"] == "preset.invalid"


def test_seed_part_is_not_held_by_max_step():
    # §5.4: an agent part marked `seed` conforms with no base; without it, `max_step` holds the write to 4 ± 1
    seeded = run({"kind": "reply", "type": "normal", "id": "m2", "text": "The tide turns.", "agents": [
        {"agent": "keeper", "phase": "review", "seed": True, "ops": [{"op": "set", "var": "chat.tide", "value": 9}]}]})
    assert seeded["state"]["chat"]["tide"] == 9
    plain = run({"kind": "reply", "type": "normal", "id": "m2", "text": "The tide turns.", "agents": [
        {"agent": "keeper", "phase": "review", "ops": [{"op": "set", "var": "chat.tide", "value": 9}]}]})
    assert plain["state"]["chat"]["tide"] == 5


def test_export_keeps_message_scope_on_the_message():
    # §12.1: a message's manual commits of scope `message` are in its `manual`, those of scope `swipe` in its swipe's
    hist = [GREETING, {"id": "m1", "role": "assistant", "active": 1,
                       "manual": [{"ops": [{"op": "set", "var": "chat.mood", "value": "glad"}], "scope": "message"}],
                       "swipes": [{"content": "One."},
                                  {"content": "Two.", "manual": [{"ops": [{"op": "set", "var": "chat.tide",
                                                                          "value": 2}]}]}]}]
    res = run({"kind": "export"}, history=hist, expect={"state": {"chat": {"notes": {}, "tide": 2, "mood": "glad"}}})
    m1 = res["export"]["log"]["messages"][1]
    assert m1["manual"] == [{"ops": [{"op": "set", "var": "chat.mood", "value": "glad"}], "scope": "message"}]
    assert "manual" not in m1["swipes"][0]
    assert m1["swipes"][1]["manual"] == [{"ops": [{"op": "set", "var": "chat.tide", "value": 2}]}]


def test_manual_on_an_empty_path_goes_to_the_start_without_scope():
    # §10.2: "With an empty history it is attached to the chat's start, without a scope"
    res = run({"kind": "manual", "scope": "message", "ops": [{"op": "set", "var": "chat.mood", "value": "glad"}]},
              history=[], expect={"start": {"manual": [{"ops": [{"op": "set", "var": "chat.mood",
                                                                 "value": "glad"}]}]}})
    assert "scope" not in res["start"]["manual"][0]


def test_a_rename_moves_key_path_locks():
    # §11.3 step 3: `rename` moves a lock, the key paths under the variable included
    renamed = copy.deepcopy(NOTES)
    renamed["variables"][0]["name"] = "journal"
    renamed["state_version"] = "2"
    renamed["migrations"] = [{"op": "rename", "var": "notes", "to": "journal"}]
    hist = [GREETING]
    start = {"base": {"chat": {"notes": {"n7": "c"}, "tide": 4, "mood": "calm"}, "picks": {},
                      "locked": ["chat.notes[\"n7\"]"]}}
    case = {"format": "mors.state.case", "version": "0.1", "id": "playground-test",
            "engine": {"level": "S2", "hosts": ["preset"]}, "agents": KEEPER, "history": hist, "start": start,
            "step": {"kind": "read", "template": "{{ state_locked('chat.journal', 'n7') }}"}, "expect": {}}
    case["_preset"] = renamed
    case["_books"] = []
    res = run_state_case(case)
    assert res["output"] == "true"
    assert res["state"]["locked"] == ["chat.journal[\"n7\"]"]


def test_state_tab_shows_locks_and_stopped_writes():
    # State §10.4 "Showing locks": the lock next to its value, and a note when a lock stopped a write
    from mors_play.render import state_tab
    turn = {"seed": "1", "assembly": {"snapshot": {"chat": {"notes": {"n7": "c"}, "mood": "calm"}, "picks": {},
                                                   "locked": ["chat.notes[\"n7\"]"]}},
            "commit": {"state_after": {"chat": {"notes": {"n7": "c"}, "mood": "calm"}, "picks": {},
                                       "locked": ["chat.notes[\"n7\"]"]},
                       "diagnostics": [{"code": "state.locked", "level": "info", "id": "keeper",
                                        "data": {"var": "chat.notes", "writer": "agent:keeper",
                                                 "lock": "chat.notes[\"n7\"]"}}]}}
    html = state_tab(turn, None)
    assert "1 locked key" in html and "Writes a lock stopped" in html and "agent:keeper" in html
    assert html.count("\U0001f512") == 2  # the notes row and the stopped write; `mood` has no lock


def test_lore_rank_without_explicit_rank():
    # MORS Lore 0.1 revision 10, 6.5: "With a chat book and a global book without ranks and a persona book of rank
    # `0`, the chat book ranks `0` (first in the usual order) and the global book `2`."; equal ranks by binding id
    from mors_play.lore import ranked
    out = ranked([{"binding": "world", "kind": "global"}, {"binding": "me", "kind": "persona", "rank": 0},
                  {"binding": "room", "kind": "chat"}])
    assert [(b["binding"], b["rank"]) for b in out] == [("me", 0), ("room", 0), ("world", 2)]


def test_adapter_joins_a_multi_message_prefill():
    # MORS Preset 0.1 revision 17, 8.1: an adapter that sends the prefill as one message SHOULD join the trailing
    # messages with a blank line
    from mors_play.model import shape
    chat, prefill = shape([{"role": "system", "content": "S"}, {"role": "user", "content": "U"},
                           {"role": "assistant", "content": "Mara:"}, {"role": "assistant", "content": "She"}])
    assert prefill == "Mara:\n\nShe"
    assert [m["role"] for m in chat] == ["system", "user", "assistant"] and chat[-1]["content"] == prefill
