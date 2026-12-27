# Reading page

`novel read` serves one local page on `127.0.0.1` (port 8765 by default, `--port` to change). It binds only to your
machine, loads no external resource (fonts and icons are bundled) and shows only what the player character may know.

## What it shows

Tabs: Story, Scene, NPC, Possessions, Agenda, Summaries, Abilities, and Creations and Relations when the campaign uses them. The input
box sends an action through the same path as `novel play`; the engine selector lists `codex`, `claude`, `api` and
`manual`. A pending action shows its text, what stopped the last answer, how many answers are left and
the Resume, Retry and Re-evaluate buttons, with the useful one highlighted. A refusal is shown in words only: the
identifiers and minutes it cites may give away private deadlines or people, so the page replaces them with an ellipsis. Settings (Aa)
change the text size and the immersive mode, and can turn on a notification when an answer arrives while the page is in the
background; the ambient sound has its own button, and dictation uses the browser's speech recognition where available.

While the narrator writes, the page counts the time spent waiting. The text being typed is kept in the browser until its turn is
recorded, so a reload does not lose it.

Undo takes back the last action, answered or not, after a confirmation: the story, the state and the memory return to just before
it, and its text goes back to the input box. The engine keeps a restore point before each new action in
`campaigns/<slug>/undo/` (the last ten) and copies the whole save to `saves/` before each undo. The settings of the campaign and
the archives of the calls are not touched. A turn without its own restore point (played before this feature, by
`novel routine`, or followed by a canon change or a write from outside the game) cannot be taken back.

In the Story tab, "Go to a day" opens the story where a fictional day begins; from there, and from a search result, it reads onward.

The Abilities tab shows separate hit point and mana bars, mana costs, charges and cooldown availability.

The Relations tab draws what the character can perceive: one line per direction, its style telling the tone. Choosing a person or a
line lists the bond, the last meeting, the open grievances, debts and promises, and each change with a link to its passage. The
levels and opinions the narrator keeps private are never sent to the page.

## Presentation comes from the novel pack

The page holds no text or name from any universe. `/api/config` serves, from the campaign:

- `title`, `subtitle`, `input_hint`, `clock`, the character's name;
- `preset` and `colors`: `auto` follows the fictional hour (day, night) only when the pack gives `opening_minute_of_day`, and otherwise the system light or dark setting, while the others fix a mood; colors override
  the preset's palette;
- `labels`: every text of the page in the novel's language, with the pack's own overrides ([Prompts and languages](prompts-and-languages.md));
- `icons`: your word patterns for objects, abilities and places, tried before the built-in ones;
- `engines` and `default_engine`.

Existing campaigns keep the presentation they were created with.

## Icons

Icons come from [game-icons.net](https://game-icons.net) (CC BY 3.0, credits in `novel_engine/resources/CREDITS.md`
with the licenses of the bundled fonts). An item gets the first icon whose pattern matches a word of its name or
description; patterns of your `theme.json` come first. Valid names are the files of `novel_engine/resources/icons`.

## Endpoints

All `GET`, JSON, player audience only: `/api/state`, `/api/config`, `/api/story?n=&before=&after=`, `/api/days`, `/api/search?q=`,
`/api/possessions`, `/api/npc`, `/api/agenda`, `/api/summaries`, `/api/abilities?q=`, `/api/creations`, `/api/relations`, `/api/turn`.
`POST /api/turn` sends an action (`{text, engine, mode}`); only one turn can run at a time. `POST /api/undo` takes back the last one.
