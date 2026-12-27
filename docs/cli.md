# Command reference

Run `novel --help`, or `novel <command> --help`, for the live text.

| Command | What it does |
| --- | --- |
| `novel doctor` | checks Python, SQLite FTS5, Claude CLI, Codex CLI, API key and pypdf; exit code 1 if a requirement fails |
| `novel init <slug> [--title T] [--language L] [--preset P]` | creates `novels/<slug>/` with `novel.json` and `theme.json`; the slug is one word of 1 to 64 letters, digits, `-` or `_`, never a path (the same holds for the novel name of every other command) |
| `novel ingest <file> --novel <slug> [--volume N]` | extracts the text of a `.txt`, `.md`, `.epub` or `.pdf` book into `text/vNN.jsonl`; `N` is 1 or more |
| `novel canon plan <slug> [--budget N]` | prints the batches and the estimated tokens still to send; sends nothing |
| `novel canon build <slug> [--engine E] [--model M] [--budget N] [--limit N] [--yes]` | builds or resumes the canon; `--engine` is `manual` (default), `claude`, `codex` or `api`; remote engines need `--yes` |
| `novel canon search <slug> <words>` | looks up the built canon, locally: each claim with the volume, page and quote that source it; no model, no account |
| `novel character new <slug> [--name N] [--hp N] [--mana N] [--description T] [--ability ID:LABEL[:COST]] [--force]` | writes `character.json`; asks on a terminal for what you leave out |
| `novel validate [<slug>]` | lists every error and warning of a pack (all packs without a name); exit code 1 on errors |
| `novel campaign new <slug> [--start PLACE] [--no-creations] [--no-relations] [--bounded-recovery]` | creates `campaigns/<slug>/campaign.sqlite` from a validated pack and selects it. The campaign keeps the creations register and the relations between characters, selects the canon claims that match each turn for the narrator, installs the periodic planner (summaries) and, when the pack ships them, the chronicler and the arcs; `--no-creations`, `--no-relations` and `--bounded-recovery` change the optional formats (see `novel configure`) |
| `novel example [--slug S] [--world]` | installs the bundled example novel and starts its campaign; `--world` adds the example chronicler (two clocks) and arcs, which make the planner review the world on the first turn |
| `novel play ...` | plays turns; every option below is passed to it |
| `novel resume [--enable PATH] [--demo]` | shows the active campaign and its pending action, without changing anything; `--enable campaigns/<slug>/campaign.sqlite` first selects another campaign (`--demo` allows the fictional demo) |
| `novel read [--port P] [--no-browser]` | serves the reading page on 127.0.0.1 (port 8765 by default) |
| `novel undo [--campaign P] [--apply]` | previews, then with `--apply` takes back the last action and its answer (backed up first); a restore point is kept before each new action, for the last ten |
| `novel unblock [--campaign P] [--apply]` | previews, then with `--apply` grants one more generation (backed up first) to a pending action whose budget of two generations is spent |
| `novel configure [--creations on\|off] [--relations on\|off] [--bounded-recovery on\|off] [--canon-selection on\|off] [--quiet-news on\|off] [--campaign P] [--apply]` | previews, then switches the creations register, the relations between characters, the bounded automatic recovery, the canon selection or the quiet news of an existing campaign (backed up first); `--canon-selection on` gives a campaign created before it was the default the sourced claims that match each turn; `--quiet-news on` copies the `quiet_news` option of the campaign's novel pack into the campaign (nothing is scheduled until the next played turn), `--quiet-news off` removes it and cancels the pending quiet news entry, and both say so and change nothing when the campaign already has that state |
| `novel relations show [<name>]` | the relations the player character knows of, with their history; no turn, no model |
| `novel relations plan [--top N]` | for a story played before the relations were on: the number of calls and tokens needed to read its past turns, and the characters followed; sends nothing |
| `novel relations draft [--engine E] [--model M] [--top N] [--limit N] [--yes]` | reads the past turns in order, or resumes; `--engine` is `manual` (default), `claude`, `codex` or `api`; remote engines need `--yes`. Each relation must quote its passage word for word. Writes `relations_work/review.md` next to the save, which itself does not change |
| `novel relations import [--except "FROM>TO"] [--apply]` | previews, then with `--apply` imports the reviewed draft as dated history (backed up first); a relation already recorded in play is never touched |
| `novel diagnose <campaign.sqlite> [--request ID]` | read-only view of how the context of one attempt was selected (what memory was kept or left out, and why); never changes the save |
| `novel routine ...` | handles periods of several days delegated to the narrator, see [Routines](routines.md) |

## `novel play`

| Option | Meaning |
| --- | --- |
| `--text T` / `--text-file F` | plays one action and exits (without it, an interactive loop starts) |
| `--campaign P` | the `campaign.sqlite` to play; the active campaign by default |
| `--engine codex\|claude\|api\|manual` | the engine; by default the saved choice, else the first engine available |
| `--model M`, `--effort`, `--delay`, `--words` | model name, reasoning effort, seconds allowed per generation, target length in words |
| `--planner-effort`, `--planner-delay` | reasoning effort and seconds allowed for the periodic review |
| `--codex PATH`, `--claude PATH` | where the CLI is when it is not on the PATH |
| `--search Q` | an extra subject to look up in memory for this turn |
| `--resume` | processes the pending action |
| `--retry` | allows a new model call after a failure or an interruption (needed with `--resume`) |
| `--reevaluate` | re-evaluates an action that was rejected |
| `--result ID` | shows a recorded result again, with no model call |
| `--agenda`, `--summaries`, `--inventory`, `--skills`, `--memories Q`, `--topics`, `--creations Q` | local lookups: no turn, no model |
| `--json`, `--measures` | prints the result as JSON; prints durations and usage on stderr |

Statuses in the JSON output: `recorded` and `question` (the narration is saved and shown), `resume`, `memory_required`,
`technical_stop` (stopped, nothing lost), and a refusal with a reason.

## Environment

| Variable | Use |
| --- | --- |
| `NOVEL_HOME` | folder that holds `novels/` and `campaigns/` |
| `ANTHROPIC_API_KEY` | enables the `api` engine; read from the environment only, never stored |
