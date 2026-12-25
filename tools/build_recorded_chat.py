#!/usr/bin/env python3
"""Build data/recorded-chat.json (the replay mode's chat) and data/recorded-chat.trace.json (its golden trace).

The user messages and Mara's replies are written by hand (synthetic, CC0). Seeds are chosen here so that a
few seeded decisions show both outcomes (the gull omen's roll says no on turn 5 and yes on turn 6). Run it
again after changing the engine or the demo files; tests/test_demo.py checks that replaying the recording
rebuilds the golden trace exactly.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SPACE = os.path.dirname(HERE)
sys.path.insert(0, SPACE)

from mors_play.engine import Session  # noqa: E402

SELECTIONS = {"pov": "second_present", "muses": ["cartographer", "cook"]}
MODEL = {"id": "hand-written (no model)", "context": 8192, "prefill": True, "system_role": True, "reasoning": False}
ZONE = "Europe/London"

TURNS = [
    {
        "user": "I shake off the rain, take the stool nearest the fire and ask for a bowl. On the way in I passed "
                "the old mill by the river. Is anyone still living there?",
        "reply": "Mara sets a bowl in front of you before you finish asking. Steam curls off the stew.\n"
                 "\"Nobody lives at the mill,\" she says. \"It burned ten winters back. The miller got out. "
                 "The wheel didn't.\"\n"
                 "She slides a heel of bread after the bowl.\n"
                 "<sign>Stew: 2 coins. Bread: free if you're polite.</sign>\n"
                 "[MOOD: quiet]",
    },
    {
        "user": "Any news from the docks? The harbourmaster looked ready to kill someone when I came off the ferry.",
        "reply": "Mara snorts. \"Oswin always looks like that. Counting other people's money does it to a man.\"\n"
                 "She leans on the bar and lowers her voice. \"Word is he owes the Customs House more than his "
                 "wages cover.\" [RUMOUR: the harbourmaster owes the Customs House money]\n"
                 "A porter at the end of the bar laughs too loudly, and she straightens up again.\n"
                 "[MOOD: busy]",
    },
    {
        "user": "Why are the ships so late this week? My parcels should have sailed two days ago.",
        "reply": "\"Fog,\" Mara says, as if the word tastes bad. \"It sits on the harbour mouth all day. Captains "
                 "won't risk the rocks blind.\"\n"
                 "She glances at the window, where there is nothing to see but grey.\n"
                 "\"And nobody's lit the lighthouse on Gannet Rock in three nights. That's the part folk don't say "
                 "out loud.\" [RUMOUR: the lighthouse keeper sold the lamp oil]\n"
                 "<sign>Fog. Stay in.</sign>\n"
                 "[MOOD: uneasy]",
    },
    {
        "user": "Then who keeps ringing that bell out on the point? I heard it twice on the way here.",
        "reply": "Mara's hand stops on the glass she is drying.\n"
                 "\"Nobody rings that bell.\" She sets the glass down very carefully. \"It's the drowned bell. It "
                 "rings itself, and the gulls go quiet when it does.\"\n"
                 "She pours you something stronger than you asked for, and doesn't charge you for it.......\n"
                 "[MOOD: uneasy]",
    },
    {
        "user": "Tell me again about that place by the river you mentioned when I came in. Who owned it?",
        "reply": "Mara frowns. \"By the river? The old tannery, you mean. It belonged to the Pell family, last "
                 "anyone heard.\"\n"
                 "She wrinkles her nose. \"Smells worse than it looks, and it looks bad.\"\n"
                 "[MOOD: quiet]",
    },
    {
        "user": "No, the mill. The one that burned. Did the miller really get out?",
        "reply": "\"Ah. The mill.\" Mara nods slowly. \"Tobin Ash got out with his boots on fire and nothing "
                 "else. He mends nets under the harbour wall now.\"\n"
                 "She almost smiles. \"Some say his ghost still grinds there at night. Hard to have a ghost when "
                 "you're still alive.\" [RUMOUR: the miller's ghost still grinds at night]\n"
                 "[MOOD: amused]",
    },
    {
        "user": "I'll take a room for the night. And if that bell rings again, wake me.",
        "reply": "Mara takes a key from the hook behind her and puts it in your palm.\n"
                 "\"Top of the stairs, the door that sticks. If the bell rings, {barkeep_name}, you won't need "
                 "waking.\"\n"
                 "<sign>Rooms: 5 coins. Quiet: extra.</sign>\n"
                 "[MOOD: warm]",
    },
]

# turn number (1-based) -> (entry ref, wanted result) for the seed search
WANT = {5: ("sallow/gull_omen", "stopped"), 6: ("sallow/gull_omen", "delivered")}


def clock(i):
    return {"instant": "2026-12-24T19:%02d:00+00:00" % (5 + 4 * i), "zone": ZONE}


def build():
    s = Session(selections=SELECTIONS, model=MODEL, context_limit=6000)
    out_turns = []
    barkeep = None
    for i, t in enumerate(TURNS):
        n = i + 1
        s.add_user(t["user"])
        seed = 1000 + n
        if n in WANT:
            ref, want = WANT[n]
            for cand in range(1000 + n * 100, 1000 + n * 100 + 500):
                pending = s.prepare(cand, clock=clock(i))
                if pending["act"].decisions[ref]["result"] == want:
                    seed = cand
                    break
            else:
                raise SystemExit("no seed found for turn %d" % n)
        pending = s.prepare(seed, clock=clock(i))
        reply = t["reply"].replace("{barkeep_name}", barkeep or "friend")
        rec = s.complete(pending, reply)
        if barkeep is None:
            for p in rec["A"].picks:
                if p["key"] == "barkeep_name_for_user":
                    barkeep = p["value"]
        out_turns.append({"seed": str(seed), "clock": clock(i), "user": t["user"], "reply": reply})
    recording = {
        "format": "mors-playground.recording",
        "version": "1",
        "description": "A recorded chat for the MORS Playground's replay mode: Ilya at the Lantern, seven turns. "
                       "The user messages and Mara's replies were written by hand for this demo (no model wrote "
                       "them); synthetic, CC0 1.0. Each turn keeps its seed and clock, so replaying the turns "
                       "with the same preset, card and lorebook rebuilds the same traces.",
        "license": "CC0-1.0",
        "selections": SELECTIONS,
        "model": MODEL,
        "context_limit": 6000,
        "turns": out_turns,
    }
    with open(os.path.join(SPACE, "data", "recorded-chat.json"), "w", encoding="utf-8") as f:
        json.dump(recording, f, ensure_ascii=False, indent=2)
        f.write("\n")
    doc = s.trace(mode="replayed")
    with open(os.path.join(SPACE, "data", "recorded-chat.trace.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
        f.write("\n")
    return s


if __name__ == "__main__":
    s = build()
    for rec in s.turns:
        t = rec["turn"]
        ents = {"%s" % e["ref"]["entry"]: (e["result"], e.get("reason"), e.get("via")) for e in t["entries"]}
        print(t["id"], "seed", t["seed"], json.dumps(ents))
        print("   state:", json.dumps(t["commit"]["state_after"]["chat"]), "picks", t["commit"]["state_after"]["picks"])
