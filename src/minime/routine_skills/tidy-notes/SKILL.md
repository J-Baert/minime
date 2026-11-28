---
name: tidy-notes
description: Find knowledge notes that are stale (their original document changed or disappeared) or duplicated, propose fixes, and apply the ones the user approves. Use when the user asks to clean up, review, deduplicate or check their notes.
tags: [routine, minime]
---

# Find stale and duplicate notes

This routine first **reports**, then **changes only what the user approves**. Merges and deletions can be reverted, but the user should see them before they happen.

## Steps

1. **Collect the notes.** `list_notes(limit=200)`; page with `offset` until you have all `total` notes. For more than about 300 notes, ask the user whether to limit the review to one tag first.
2. **Stale notes.** Notes with `stale: true` rest on a document that changed or disappeared:
   - source state `changed`: `get` the document and the note, and work out what changed that matters for the note;
   - source state `missing`: the document was deleted or its source removed. The note may still be valid; flag it, do not delete it.
3. **Duplicates.** For each note, `find_similar_notes(id)`. The score only ranks; it does not decide. As a guide (`mode: semantic`): the same content reworded scored about 0.6, the same content in another language about 0.5, and related but different notes up to 0.5. So take the top one or two results above about 0.4 as candidates, plus any note with a near-identical title, read both notes with `get`, and keep a pair only if they cover the same subject. Report each pair once. Notes written in the last minute may not show up yet (they are still being indexed).
4. **Old notes** (optional, mention only): notes not `updated` for more than a year whose tags suggest time-bound content (projects, offers, meetings). Do not change them.
5. **Report and propose**, numbered so the user can pick:
   - stale: per note, what changed in the source and the proposed edit;
   - duplicates: per pair, which note to keep, what to merge in, which note to delete;
   - missing sources and old notes: listed for information.
   Then ask which proposals to apply (all, none, or by number).
6. **Apply the approved proposals:**
   - stale update: `edit_note(id, content=…, sources=[…the same uris…])`. Passing `sources` again records the current state of the originals, so the note is no longer stale.
   - merge: `edit_note(keep_id, content=<merged>, tags=<union>, sources=<union of both notes' source uris>)`, then `delete_note(other_id)`.
   - `reason` on every write: `tidy-notes: <what and why>`.
   - Keep every `change_id`.
7. **Report** what was done, with the change_ids, and that `revert_many(change_ids)` undoes the whole tidy-up in one step.

## Rules

- Never delete a note that is not a duplicate. Notes with missing sources are flagged, not removed.
- When merging, keep every fact from both notes unless they contradict; then keep both versions with their dates and say so.
- Write merged text in the language of the notes.
