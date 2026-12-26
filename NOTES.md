# MORS Playground: notes (v1)

Status on 2026-12-25 (MORS Logic 0.1 revision 2, Preset 0.1 revision 15, Lore 0.1 revision 7, and the MORS State 0.1
draft). Run the tests with `cd space && ../.venv/bin/python -m pytest -q` against the vendored fixtures (1137 passed,
2 skipped, ~25 s: the vendored copy has no State cases yet), or with `MORS_REPO=/path/to/mors` against a MORS
checkout (the same at MORS main `ae93cd0`; 1219 passed on the `state-0.1` branch, which adds the 81 State cases).
The case-count tests expect the vendored pin (`tests/fixtures/mors/PIN.json`) or, with `MORS_REPO`, the counts in
`tests/conftest.py` (`MORS_EXPECT_COUNTS=lore=…,preset=…,logic=…,state=…` overrides).

## Conformance

At MORS main `e9c533a` (`MORS_REPO`); the vendored copy is older (Lore 70, Preset 89, Logic 646, all passing).

| Suite | Result | Test |
|---|---|---|
| MORS Lore 0.1, 81 cases (`tests/lore/cases`) | **81/81** | `tests/test_lore_cases.py` (a port of the editor's comparator) |
| MORS Preset 0.1, 105 cases (`tests/preset/cases`) | **105/105** (`lantern` included) | `tests/test_preset_cases.py` |
| MORS Logic table, 775 rows (`tests/logic/logic-cases.json`, Logic 0.1 revision 2) | **775/775** (the 16 `reads` rows included) | `tests/test_logic_table.py` (the FORMAT `mors.logic.cases` fixture and comparison rules) |
| MORS State 0.1 draft, 81 cases (`tests/state/cases`, branch `state-0.1`) | **81/81**, no case changed, none expected to fail (one engine fix for the eleven readings, below) | `tests/test_state_cases.py` (FORMAT `mors.state.case`; skipped where the directory is absent) |
| Trace 0.3 draft schema | every produced trace valid: the 105 case traces, the recorded chat, live, regenerate and preview traces | `tests/test_trace.py`, `tests/test_demo.py` |
| Lantern turn vs `examples/trace/lantern-turn.json` | **equal** on every decision member (§6.1): options, snapshot, blocks, messages (role, content, origin), reads, writes, draws, picks, staged, removed, transforms, unmatched, when_false, diagnostics; captures, stripped, commit, state_after, stored, display, commit reads and transform records. Inputs equal too, including the `sha256` digests of the preset and of every case input (so the RFC 8785 code agrees). | `tests/test_trace.py` |

The Logic table runner (`tests/logic_table.py`) follows the self-contained FORMAT section `mors.logic.cases`:
the reference-host fixture (unsupplied roots are empty maps, `source` is `null`; the load-time key-path lint of
Preset §7.1; an `expr` row over a limit has the value `false`) and its comparison rules (a row without
`diagnostics` expects none at all, warnings included; JSON equality with numbers by value; record lists compared
item by item on the listed fields; `output_length` in UTF-8 bytes; a row that breaks the format is a case error,
reported as skipped).

The Preset comparator follows `tests/FORMAT.md` strictly: whole message lists, listed fields of list items with
equal lengths, diagnostics as a multiset with no extra item (only extra `schema` items of a refused preset are
allowed, as FORMAT says). The only measured difference from the Lantern example is `units`: this engine also
claims the `assembly.units` kind, which the example does not, so §6.2 leaves it out of the comparison.

Besides the schema, `mors_play/checks.py` runs these Trace 0.3 §7 checks on the playground's traces: records,
seq, turn_inputs, ref_unresolved, accounting, delivery_mismatch, block_order, message_index, origin_mismatch,
lore_origin, draw_index, pick_mismatch, staged_mismatch, commit_mismatch, capture_mismatch, stripped_mismatch,
commit_status, state_drift. No finding on the recorded chat, the Lantern case or a regenerate.

## What the engine implements

The claim the traces make: Lore 0.1 extended profile under the portable policy; MORS Preset 0.1 Core, Logic,
State (S2, by replaying the commits of the current path), Transforms (portable).

- **Lore** (`lore.py`): the editor's independent evaluator, refactored into `Lorebooks(books).activate(chat,
  seed=…, names=…, placed=…)` for a live chat; its admitted entries become the preset's lore input in their
  requested slots. Timers (sticky, cooldown) come from the `activated` lists stored on accepted replies.
  `timers` (sticky_left, cooldown_left) are added to decisions for the human view.
- **Preset** (`preset.py`, `logic.py`, `transforms.py`, `jsregex.py`), written from the spec text only:
  the schema and every static check of §3–§10 the cases exercise; options of all four types with `when`,
  dependency order, cycles, invalid selections; block toggles; blocks with every source (card fields with the
  append slots, persona, examples with separators and name prefixes, history, lore anchors with fallback and
  named outlets, the Author's Note slots, memory, channels); one block per source; `when`, `on`, phases,
  sequence and depth placement, placement switches, overrides, `keep_empty`, prefill; the card depth prompt
  and `at_depth` entries; the §8.3 budget with re-layout and `trimmed`; continue and regenerate targets.
  MORS Logic 0.1 revision 2 in full (tags, standalone lines, `~`, the grammar with load-error positions and
  recovery, every function, seeded draws, picks, all limits, "one cause gives one warning", the depth and size of
  built and stored values). Prompt transforms on history and lore with records, `when_false`,
  `unmatched` and reads.
- **Commit** (`commit.py`, `state.py`): captures with `as` conversions and every operation (merge with keys,
  RFC 6902 patch), each capture all or nothing on its own with one `capture.error` per failed capture, strip and
  tidy, the commit (template part, picks, capture records and `capture_errors`), `state_after`, stored and display transforms (and reasoning), kept stopped replies,
  discarded quiet/impersonate, continue (captures re-run over raw text + continuation). State per path by
  replay, with `state.replay` for operations that no longer apply.
- **State** (`chatstate.py`, `state_cases.py`): MORS State 0.1 as a module of its own, at S2 ("MORS State 0.1: S2,
  library only; Preset host; Lore 0.2 host (captures, effects)": it is history-correct for any chat it is given, and
  the live chat still runs Preset 0.1 §9 in `state.py`). Declarations with every type and constraint, the static
  checks and lints of §3.5, conforming with a base and `max_step` (§3.4, §5.4); owners in owner order, namespaces,
  `uses`, `writers`, conflicts and the bind diagnostics (§4); every operation applied by a writer, with locks and
  migrations (§5.2, §10.4, §11.2); captures of the three sources in the preset and in lorebooks, each all or nothing,
  with typed resolution, bracket targets, structured values and `matches` (§6); lore effects, recorded verdict
  fallbacks and agent parts (§15.2, §3.6, §15.3); commits and the state for a history by replay (§7, §8.1),
  with seeds, greeting commits and the layers of §9.5 (the provisional group seeds rule included); swipes,
  regenerate, continue, edit, reprocess, rebuild, fork and deletion folds (§10); levels S0, S1, S2 and "S2 within
  window N" with the window form of a requirement (§8.2); normalising a snapshot and version changes (§11.3,
  §11.4); the `mors.state` export (with `head` and `log`) and import (with and without a log, §12); and the host
  functions `state_label`, `state_rank` and `state_instructions` (§3.7), which `logic.py` takes as host roots and
  functions (MORS Logic §11; `Check(host_roots=…, host_funcs=…)`, `Evaluator.host_fns`, unused elsewhere).
- **Trace** (`trace.py`): Trace 0.3 documents with the lore part in the 0.2 shape (decisions, deliveries,
  budget), `assembly` and `commit` in the FORMAT shapes, message origins, `producer.records` =
  `lore, assembly, assembly.reads, assembly.transforms, assembly.units, commit, commit.reads,
  commit.transforms` (no `lore` for a case trace, whose lore input is not a book), preview turns, refused
  presets (§3.2). Traces include text (`includes_text: true`, `replayable: true`).
- **Regex**: ECMAScript 2018 patterns are parsed by `jsregex.py` (u-mode syntax for the portable checks, Annex
  B forms for running non-portable ones) and translated to the `regex` module with ECMAScript meanings for
  `.`, `\d`, `\w`, `\s`, `\b`, `^`, `$`. Positions are converted to UTF-16 code units. Every transform and
  capture match runs under a 200 ms budget (`transform.timeout`, `capture.error` reason `timeout`).

## MORS Logic revision 1 (2026-12-25)

What changed in `mors_play/logic.py` for revision 1 (the full list is in the playground fix report):
`#set` targets are one token checked as a whole (`<name>` at most 64 characters; an invalid target is one error
at its first character); a `.` after a number literal is an error at the `.` unless only whitespace follows; a
malformed `#each` header is one error just after `#each`, the block is kept and its first word bound; a `null`
from a construct that just warned is carried through arithmetic, prefix `-` and parentheses without a further
warning; integers are value-based (`'1.0'` indexes a list); `weighted` with a non-finite total and `randint` with a
non-finite width are degenerate; `round` works on the exact binary value for any `digits`; a built list or map
deeper than 64 levels exceeds `depth` (this also removes the crash on a list nested 3,000 deep); a variable is
bounded by `size` after each write; choice values compare by Logic §5 equality; the table's `transform` kind
keeps whitespace around `~` (Preset §10.3). `mors_play/lore.py` now validates each book against the Lore schema
(a book failing it outside `entries` is not bound; an entry failing it is invalid, one `schema` item).

## MORS Logic revision 2, Preset revision 13 (2026-12-25)

What changed for revision 2 (the full list is in the playground fix report, `fix-logic-rev2-report.md`):

- `mors_play/logic.py`: a `#set` target is the run of characters up to the first whitespace or `=`, so an invalid
  target (`turn.x-y`, `turn.é`, `turn.x[0]`, `turn.x+1`) is one error at its first character; an unknown function
  and a random function where the item may not call one are checked at the name, before the arguments, and the
  arity at the closing `)`, each an error of its own (`roll()` in a condition is two errors; `{{ foo(1 +) }}` gives
  `foo` and `)`); `parse_template(src, check, targets)` hands back the valid `#set` targets also when the template
  has load errors, so the key-path lint is reported in an item with load errors (Preset §7.1); `depth` and `size`
  bound the same values: every function result (`get`, `default` included) and each variable after a write,
  whatever its source; in a `transform` template each tag's text is bounded by `size` (Preset §7.8); read paths
  write an index key in its RFC 8785 form (`global.m[[1,2]]`), and identical reads are merged by JSON equality
  (`1` and `1.0` are one value; a large value by a digest of its canonical text instead of its identity).
- `mors_play/jsregex.py`: `\p{…}` / `\P{…}` under `u` accept only the names and values of ECMAScript for the `u`
  flag, case-sensitive (Logic §7): a lone name is a General_Category value or one of the 53 binary properties
  (Extended_Pictographic included); a script needs `Script=`, `sc=`, `Script_Extensions=` or `scx=`; anything else
  is a syntax error under `u` (`\p{Greek}`, `\p{Script=greek}`, `\p{letter}`, `\p{RGI_Emoji}`). The tables were
  checked spelling by spelling against V8 (Node 24, Unicode 17.0). Each escape is translated to explicit names for
  the `regex` module (`\p{digit}` is gc=Nd, not a POSIX class), and `Changes_When_NFKC_Casefolded`, which the
  module lacks, is computed once (about 2 s, on first use).
- `mors_play/preset.py`, `mors_play/commit.py`: the key-path lint also for a block whose content has load errors;
  `size` bounds each transform `find` and `replace` tag value.
- `tests/logic_table.py`, `tests/conftest.py`: the lint from the collected targets; the Logic count is 775.

## The demo

- The Lantern preset is the MORS example, unchanged. Mara's card, the persona and the greeting come from the
  Lantern case.
- `data/sallow-point.lore.json` (new, CC0): 10 entries. A constant entry; keyword entries; `fog_week` at
  depth 2; the group `dock_talk` with two weighted members; `drowned_bell` with sticky 2 and cooldown 3;
  `old_mill`, whose key is only in the first turns; `customs_house`, woken by recursion from the harbourmaster
  entry; `gull_omen` with probability 0.5.
- `data/recorded-chat.json` (new, CC0): seven turns with replies written by hand in Mara's voice, with
  `[MOOD: …]`, `[RUMOUR: …]`, `<sign>` and a long ellipsis for the stored transform. Selections: second person
  (so the prefill block shows a false condition) and two muses. Seeds were chosen by
  `tools/build_recorded_chat.py` so that the gull roll says no on turn 5 and yes on turn 6.
  `data/recorded-chat.trace.json` is the golden trace; a test checks that replaying rebuilds it exactly.
  Turn by turn: 1 constant + key; 2 recursion and the group; 3 the fog at depth; 4 the bell fires; 5 the mill is
  out of the scan window, so Mara answers "the old tannery" (the guide's "usually it's one of three"), the bell
  is sticky and the gull roll says no; 6 the mill is back and the gulls fire; 7 the bell is cooling down.

## Model candidates (live mode, ZeroGPU, 48 GB)

Both are open, ungated on the Hub and fit in bf16. Set the Space variable `MORS_MODEL` to switch.

| Model | Licence | Size | bf16 weights | Notes |
|---|---|---|---|---|
| **`mistralai/Mistral-Nemo-Instruct-2407`** (default) | Apache-2.0 | 12.2 B | ≈ 24.5 GB | widely used for roleplay and creative writing, 128k context; its chat template needs one leading system message and strict user/assistant turns |
| `Qwen/Qwen3-14B` | Apache-2.0 | 14.8 B | ≈ 29.5 GB | strong instruction following; the app turns thinking off (`enable_thinking=False`) |

Not yet verified on the GPU: there is no GPU here, so neither model was loaded or asked for a reply. The code
follows the ZeroGPU pattern (model loaded at module level and moved to `cuda`, `@spaces.GPU(duration=60)` on
the generate function). Check after the first push: the build log, the load time, a few turns of quality, and
whether *Regenerate with the same seed* returns the same reply (`torch.manual_seed(seed)` before sampling;
same GPU, same seed is likely but not promised, as the guide says).

Other settings: `MORS_MAX_NEW_TOKENS` (default 450), `MORS_GPU_SECONDS` (default 60), `MORS_NO_MODEL` (skip
loading). Sampling uses the preset's hints (temperature 1.0, top_p 0.95, min_p 0.02).

**Provider shaping** (outside MORS, Preset §2): the canonical list has many system messages and depth
insertions; the adapter in `model.py` keeps the leading system messages as one system message, folds later
ones into the neighbouring user turn as bracketed notes, merges same-role turns, adds a `[The scene begins.]`
user turn before the greeting, and sends a trailing assistant message as a prefill. The Prompt tab shows the
canonical list (what the trace records) and, folded, the shaped one.

## Out of scope in v1, and known gaps

- **Events** are not recorded (`events` is not claimed): no reprocess, manual commit, edit or send events. A
  user message gets its `stored` transforms, but no `send` event is written.
- **Redacted traces** (`includes_text: false`, HMAC digests, `summarise_above`) are not produced.
- **UI**: no swipes, continue or impersonate buttons (the engine handles continue and the generation types in
  the cases); no editing of messages or state; no upload of your own preset, card or lorebook (planned for v2).
- **Agents**, retrieval evidence (semantic lore) and group chats are not used.
- **MORS State 0.1** runs as a library and in its conformance runner only. The live chat and the Preset suite keep
  MORS Preset 0.1 §9 (revision 15, `state.py`): a write of the wrong type is still stored with a warning there, and
  presets cannot declare `uses`, `migrations` or user and greeting captures in the app. Not implemented: MORS Lore
  0.2 conditions (`book.when`, `activation.when`, group `when`, `activations()`, the history counts and the
  `state_condition` stop; a State case names the admitted entries) and Lore's `lore.unsupported` for a refused book;
  MORS Agents beyond the case stubs (an agent part arrives as given; `continue` says whether it runs again); State
  records in traces (Trace 0.3 §17.3: namespaces, the `greeting`, `rebuild` and `import` events); display hints
  (§13); host size limits beyond the 1 MiB floor. Load errors for reads of a namespace a document neither owns nor
  uses are checked only for the host functions' paths, not for every `chat` or `state` read. S1 and a window change
  only the claim (`state.level`, the export's `level`, `window` and `log`): the engine always derives §8.1. A rebuild
  in a group chat does not re-record greeting seeds (the format does not say which member's card a greeting is).
  The static checks of §3.5 are implemented but no case exercises them yet.
- **Profiles derivation** (`preset.profiles`, §13) scans the source text for `#set turn.`, `#each`, random
  functions and `chat` reads instead of walking the AST; it passes the nine profile cases but can be fooled by
  those words inside string literals.
- **ECMAScript emulation**: case-insensitive matching uses the `regex` module's folding, not ECMAScript's
  Canonicalize; after an empty match the scan always advances one code point; a backreference to a group that
  did not participate fails instead of matching empty. Property values come from the `regex` module's Unicode data
  (newer than Unicode 17; MORS Logic §7 leaves the version to the engine), except `Changes_When_NFKC_Casefolded`,
  built from Python's `unicodedata` (15.1) and the module's case-folding data: it misses 37 characters added since
  15.1 that have compatibility decompositions (U+A7F1, U+1CCD6…).
- **Costs** use the `codepoints/4` counter everywhere (context limit 6000 units in the demo), not the model's
  tokenizer.
- `torch` is not in `requirements.txt` because ZeroGPU provides it. If the Space logs show it missing, add
  `torch` there; until then the app runs and live mode falls back to the preview, with the reason shown.
- `sdk_version` in README.md is the Gradio version tested locally (6.34.0).
- Live sessions are held in `gr.State` (server memory, per browser session); nothing is persisted. Download
  files are temporary and removed after an hour; Gradio's own cache is cleared on the same schedule.

## Layout

```
app.py               Gradio UI: replay, live chat, trace panel
mors_play/           the engine (Apache-2.0)
  lore.py            Lore 0.1 activation
  logic.py           MORS Logic (Preset §7)
  preset.py          load, static checks, options, assembly (Preset §3–§8)
  transforms.py      transforms and capture patterns (§10, §9.4)
  jsregex.py         ECMAScript regex parsing, portable checks, translation
  state.py           operations, JSON merge/patch, S2 replay (§9.4–§9.6)
  chatstate.py       MORS State 0.1: declarations, owners, operations, captures, commits, replay, levels,
                     migrations, the mors.state snapshot, host functions
  state_cases.py     mors.state.case runner and comparator
  commit.py          the commit stage (§9.3–§9.5, §10)
  trace.py           Trace 0.3 documents
  checks.py          Trace 0.3 §7 checks
  engine.py          chat session: lore -> assembly -> reply -> commit -> trace
  render.py          the trace panel (HTML)
  model.py           ZeroGPU generation, stub without a GPU
  cases.py           mors.preset.case runner and comparator
data/                demo content, schemas, the Lantern case and trace example
tests/               pytest; tests/fixtures/mors is the vendored CC0 copy of the MORS tests
tools/               sync_mors_fixtures.py, build_recorded_chat.py, preset_report.py, logic_report.py
```

## 2026-12-25 — Preset revisions 9 and 14, Lore revision 7 (with the fixtures of PR #13 and #15)

- Vendored schemas refreshed from the repository (`data/schemas/preset-0.1.schema.json` gains `starts_reply`;
  `lore-0.1.schema.json` revision 7 wording and defaults).
- §9.4 Start of the reply: a trailing assistant prefill from a `starts_reply` block, sent as a prefill (model
  prefill on, not a continue), makes the reply text prefill + R; with `includes_prefill`, `reply.text` is used as it
  is. Captures, ranges and the stored text read the reply text (`preset.py` A.starts_reply, `commit.py`).
- §8.2 continue: the partial text's name prefix follows the valid history block's `names` whether or not it runs.
- §10.3 continue: the partial text's prompt transforms read the state after the target's whole commit (capture part
  included) and its manual commits (S2).
- §12: a document without `"format": "mors.preset"` gets `schema` only, no reserved-name check.
- Lore revision 7 §3.1: flags that fail the schema still leave the pattern checked (under `u` alone);
  `regex_errors` lists such patterns too.
- §7.3 revision 14: `card.system_prompt` / `card.post_history` (name-substituted, "" with overrides off).
- Result: 1132 passed (Logic 775, Preset 121, Lore 83, traces, demo).

## 2026-12-25 — Preset revision 15 (per-capture records; branch preset-rev15-captures)

- §9.4: captures apply one at a time, each on a copy of the working copy; a capture that fails (matching failure or
  an operation) is dropped alone, gets its own `capture.error` and an item in `capture_errors`, and later captures
  start from the working copy without its writes. Step 4 strips only applied captures' ranges, and none that
  overlaps a failed capture's match (`commit.py`).
- §9.5: `captures` is a list of records `{capture, ops}` (one per capture that applied with operations, document
  order); `capture_errors` replaces `capture_error` and is absent when no capture failed. At S0 operations are
  neither resolved nor applied; only a matching failure fails a capture there.
- §9.6: replay applies each capture record all or nothing; a record that does not apply is skipped whole with
  `state.replay` at `…/captures/<i>/ops/<j>` (`state.py`).
- `checks.py` (Trace 0.3 §7 `commit_mismatch`, `stripped_mismatch`), `cases.py` (FORMAT compare of
  `capture_errors`), `render.py` (the capture.error notice), `tests/trace_compare.py` (commit compares whole).
- `data/`: the Trace 0.3 schema and the Lantern trace example copied from the branch; `lantern.case.json` reshaped;
  `recorded-chat.trace.json` rebuilt with `tools/build_recorded_chat.py` (only the commit shape and the chat
  fingerprint changed; the operations are the same).
- Result with `MORS_REPO` at the branch `preset-rev15-captures`: 1136 passed (Logic 775, Preset 123, Lore 83, traces, demo). The vendored
  copy in `tests/fixtures/mors` is still at MORS main 4fbbc5c (before revision 15): 24 of its preset tests expect the
  old commit shape and fail until it is re-vendored.

## 2026-12-25 — Preset revision 15 (per-capture records), vendored fixtures refreshed

- Per-capture atomicity and records (`captures: [{capture, ops}]`, `capture_errors`) implemented by the
  capture-records helper.
- `tests/fixtures/mors` refreshed from MORS main ae93cd0 (examples, tests; PIN.json updated).
  COUNTS_VENDORED and COUNTS_REPO: lore 83, preset 123, logic 775.
- Result: 1136 passed, both with the vendored copy and with MORS_REPO.

## 2026-12-25 — MORS State 0.1 (draft, branch `state-0.1`, with the second round of editorial answers)

- New: `mors_play/chatstate.py` (State 0.1), `mors_play/state_cases.py` (the `mors.state.case` 0.1 runner and
  comparator), `tests/test_state_cases.py` (reads `tests/state/cases` from `MORS_REPO`; skipped when the directory is
  absent, as in the vendored copy), `data/schemas/state-0.1.schema.json` (the State schema, for imported documents).
- `mors_play/logic.py`: host roots and host functions (MORS Logic §11) as opt-in `Check` and `Evaluator` members;
  nothing changes for the Logic table or the Preset host, which pass none.
- `tests/conftest.py`: the State count (70 with `MORS_REPO`, 0 vendored).
- The comparator follows FORMAT strictly: a whole `state` member by JSON equality, commit parts one by one (absent
  = empty, `null` = no commit, `capture_errors` item by item), `path`, `start`, an export's `log` by its parts, and
  diagnostics as a multiset with no extra item. A mutation check (each listed member perturbed, 678 mutations over
  the 70 cases) found every perturbation except the one FORMAT makes equal (an S0 commit's empty parts).
- Result: the 70 State cases pass as written (no engine fix after the first run, no case changed, no `xfail`).
  1208 passed with `MORS_REPO` at `state-0.1`; 1137 passed and 2 skipped with the vendored copy and at MORS main
  `ae93cd0` (the one new test there is the comparator's own check).

## 2026-12-25 — MORS State 0.1: the eleven readings in the text

- The editors accepted the eleven readings this engine raised as questions (State's changelog, "the questions an
  implementation raised"), with one change: a greeting's captures read the greeting's baseline like any message's,
  the chat start's manual commits included (State §6.4). `Chat.baseline` now derives the history before the greeting
  for every message (it left out the start's manual commits for an opening greeting); a greeting's commit still
  replays before them (§8.1 step 3). Found by the new case `state-capture-greeting-02`, which failed before the fix.
  The other ten readings were already the engine's.
- `tests/conftest.py`: the State count is 81 with `MORS_REPO`. Backups of the changed files, with `SHA256SUMS`, were
  kept outside the Space.
- Result: the 81 State cases pass as written. 1219 passed with `MORS_REPO` at `state-0.1`; 1137 passed and 2 skipped
  with the vendored copy and at MORS main `ae93cd0`. The mutation check finds 803 of 804 perturbations (the one left
  is FORMAT's equal S0 commit).

## 2026-12-26 — Preset revision 16: the Preset engine on the State engine (branch `preset-rev16-state`)

- The Preset engine takes its state from `mors_play/chatstate.py` (the State engine) instead of the revision 15
  model in `state.py`: `mors_play/presetstate.py` (new) builds the binding (the preset and the case's `books`), the
  chat (its `start` and its history, greetings and user messages with commits) and the engine's level ("S2 within
  window N" from `engine.state_window`); it gives the assembly its snapshot, the lore part (staged before evaluation,
  read by block content and never by block `when`) and the write hook for `#set`. `mors_play/captext.py` (new) holds
  the capture-text helpers that `commit.py` and `chatstate.py` share (it breaks an import cycle).
- `preset.py`: State's static checks and lints for the preset's declarations and captures (`state.lint` among the
  load diagnostics), the `state` root and `#set state.<key>.<name>`, the host functions `state_label`, `state_rank`,
  `state_instructions`; K2 (a write that conforming refuses is skipped with `logic.type`, not staged, not recorded;
  the template part records the value the block computed, the staged value is the conformed one); the profiles of
  §13 (the object `requires.state`, a non-empty `uses` or `migrations`, reads of `state` count; a call of the three
  functions does not); run-time diagnostics of block content are now flushed into the assembly's diagnostics (they
  were dropped before; no revision 15 case had one); a template write's `state.denied` carries the block's id.
  The Preset schema `$ref`s the State schema's `$defs`, so the validator registers `state-0.1.schema.json` under its
  `$id` (`_preset_validator`); `tests/test_demo.py::test_preset_is_valid` does the same.
- `commit.py`: the reply's captures (every source in capture order, the others listed with `ran: false`), its lore
  part, recorded fallbacks and the state after come from the State engine; the trace records stay as they were.
- `cases.py`: the comparator follows the revision 16 FORMAT (commit parts one by one with an absent part equal to an
  empty one, `namespaces: {}` and `locked: []` equal to absent).
- Data: `data/schemas/preset-0.1.schema.json` and `trace-0.3.schema.json` are the revision 16 schemas;
  `data/lantern.case.json` (preset path kept as `lantern.preset.json`) and `data/lantern-turn.trace.json` gain the
  `state.lint` (`unbounded`, `rumours`) load diagnostic, and `data/recorded-chat.trace.json` was regenerated (its
  only change is that diagnostic in `run.diagnostics`). `tests/conftest.py`: 135 preset cases with `MORS_REPO`.
- Result: 1243 passed with `MORS_REPO` pointing at a MORS checkout (every preset case, the twelve new ones included, the 81 State
  cases, the traces, the demo and the app). With the vendored fixtures (revision 15, `tests/fixtures/mors`) 1129
  pass and the seven cases that revision 16 gives an `unbounded` lint fail, with `test_lantern_must_pass`, until the
  vendored copy is refreshed from a MORS checkout with revision 16.
