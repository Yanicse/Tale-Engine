# Architecture

```
book -> text/vNN.jsonl -> canon.sqlite -> campaign.sqlite -> turn -> validation -> save -> reading page
        (ingest)          (canon build)   (campaign new)     (play)
```

Everything that matters is in SQLite. The engine is Python's standard library only.

## The two databases

- **`canon.sqlite`** (per novel, read-only during play): entities, aliases, claims with their quotes and pages, and a
  full-text index. A campaign points to it; a turn gets a bounded selection of private, sourced facts, never the book.
- **`campaign.sqlite`** (per campaign): the state (positions, resources, possessions, powers, relations, commitments), the
  event log, the exchanges shown to the player, requests and their recorded results, the world agenda, the summaries,
  the indexed memory and the technical budgets. Progress lives here, not in git and not in a chat.

## A turn

1. **Save the input.** The player's action is stored as a pending action, with a request identifier, before any call.
2. **Prepare the context.** The loop builds a packet: current state, recent exchanges, targeted memory, a selection of
   canon facts, the world agenda, summaries, abilities, possessions, the novel's world rules. Instruction blocks are added
   only for the topics the action touches. Each piece of information carries its audience.
3. **Ask the engine** ([Engines](engines.md)). The narrator returns one JSON envelope: narration, structured events
   (each with causes and an audience), blocking questions, memory requests and updates, agenda commands.
4. **Validate.** The answer is checked against the schema, the allowed references, and local rules: possessions, money
   and mana costs are computed by the program, consequences must match the final state, and text coherence is
   checked. A consequence that only describes the turn (an arrival, a piece of knowledge, a reminder, an intention, a
   commitment, a project) and does not match is left out of the public list; one about money, objects, health, mana or
   charges refuses the turn, and so does an arrival the state never recorded.
5. **Apply and record** in one transaction, keyed by the request identifier, so a repeated request returns the same result.
6. **Display** only after the save.

Every failure keeps the action pending. `--resume --retry` calls the engine again, `--reevaluate` re-evaluates a
rejection, `--result ID` shows a recorded result with no call. A durable budget per action stops repeated failures.

## Who knows what

Events and facts name their recipients: `narrator`, `player`, `npc:<id>`. The reading page and the lookup commands
read the `player` audience only. Tracked NPCs and factions act through private agenda steps the player does not see.
Canon facts are private to the narrator; knowing a fact in the book does not mean the character knows it.
A testimony or an offer is not a verified fact, and a creation (an invented detail) is recorded as such.

## Relations between characters

With `relation_format` on, each pair has one sheet per direction: bond, opinion, trust, affection and tension, last meeting, open
grievances, debts and promises, and every past change with its cause. The narrator receives the sheets of the people of the scene
and a list of pairs that need a verdict, "changed" or "unchanged". The engine computes the levels, limits a change to two steps,
keeps one identifier per person and requires a recorded source. An unusable entry is dropped and its pair is proposed again: a
relation never makes a turn fail. The known layer of a sheet, the only one the page shows, needs a source open to the player.

A strong tension becomes a private agenda entry `relation:*`: at most two at a time, dated, never interrupting, and not again for
the same pair before three days. It waits if the narrator leaves it, so it cannot block a time jump.

## The world keeps moving

The agenda holds deadlines on the fictional clock; the planner periodically summarizes the story and, when the pack ships
clocks and arcs ([World files](novel-packs.md#world-files-optional)), reviews the world, so events happen elsewhere while
the player acts. The player's message always interrupts background work.

## Where the code is

| Area | Modules |
| --- | --- |
| turn loop | `narrative`, `narrative_preparation`, `narration_*`, `engines`, `validation`, `contracts` |
| state and save | `campaign`, `schema`, `recovery`, `bounded_resume`, `resume`, `attempt_archives` |
| memory and canon | `memory`, `indexed_memory`, `canon_selection`, `targeted_context`, `canon_build`, `ingest` |
| world | `agenda`, `agenda_protocol`, `planner`, `arcs`, `routine`, `background`, `scene_pacing` |
| rules | `possessions`, `character`, `abilities`, `magic`, `cooldowns`, `consequences`, `creations`, `relations`, `relations_backfill` |
| maintenance | `campaign_tools` (`novel unblock`, `novel configure`), `undo` (`novel undo`), `world_setup`, `maintenance` |
| packs and page | `pack`, `pack_check`, `ui_text`, `reader`, `reader_page.html`, `scripts/read_game.py` |
| texts | `prompts`, `prompts/en/*.md`, `assets/docs/engine/` (agent rules, contracts, examples) |

`assets/docs/engine/` is what the narrator reads (common rules, per-role instructions, JSON Schemas under
`contracts/`), not documentation for you. This folder is.
