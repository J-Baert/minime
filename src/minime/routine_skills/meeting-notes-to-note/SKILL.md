---
name: meeting-notes-to-note
description: Turn raw meeting notes or minutes (a document in minime, or text the user pastes) into a structured knowledge note with decisions, action items and open questions. Use when the user asks to file, write up or capture a meeting.
tags: [routine, minime, meeting]
---

# Turn meeting notes into a knowledge note

## Input

Either a document in minime (a `qmd://mirror/...` uri, or find it with `search`) or text the user pasted. If it is unclear which meeting is meant, ask.

## Steps

1. **Read the input.** For a document, `get(uri)`.
2. **Extract**, without inventing anything:
   - meeting name, date, participants (names and roles as written);
   - context: why the meeting took place, in one or two sentences;
   - decisions;
   - action items: what, who, when (leave "who" or "when" out if the notes do not say);
   - open questions and risks;
   - other key information worth finding later (figures, agreements, names of systems).
3. **Check for an existing note on this meeting**: `search("<meeting name> <date>", collection="notes", mode="hybrid")` and `get` the best hits.
   - A note for the same meeting exists → `edit_note` to complete it. Do not create a second note.
4. **Write the note** with `add_note` (or `edit_note` from step 3):
   - `title`: `<meeting name>: <YYYY-MM-DD>`, e.g. `Kick-off ACME: 2026-02-03`.
   - `content`, in this order, leaving out empty sections:
     ```
     **Date:** … · **Participants:** …

     ## Context
     ## Decisions
     ## Action items
     - [ ] <what> (<who>, <when>)
     ## Open questions and risks
     ## Key information
     ```
   - `tags`: `meeting`, plus client and project.
   - `sources`: `[uri]` when the input was a document. Leave it out for pasted text.
   - `reason`: `meeting-notes-to-note: <meeting name> <date>`.
5. **Related notes.** If the decisions change something an existing note describes (search for the project or topic), do not edit those notes yourself. List them in your report and offer to update them.
6. **Report**: the note's title and uri, the decisions and action items in short, the related notes you found, and the change_id (`revert(change_id)` undoes it).

## Rules

- Write in the language of the meeting notes.
- Keep names, numbers and dates exactly as written; do not convert or round them.
- If the notes are too thin to fill a section, leave the section out rather than guessing.
