---
name: process-inbox
description: Turn the documents in the user's inbox folder into knowledge notes, one subject per note, linked to the documents they came from. Use when the user asks to process, file, triage or go through their inbox.
tags: [routine, minime]
---

# Process inbox folder

The inbox is a folder where the user drops documents (mails, minutes, PDFs, slides) that should become knowledge. In minime it is a **source**, by default named `inbox`. minime only reads it: you never move or delete the user's files. A document counts as processed once a note names it in its `sources`.

## Steps

1. **Find the inbox.** Call `list_sources`. Use the source named `inbox`; if the user named another folder, use that one.
   - No inbox yet: ask the user which folder to use, then `add_source(folder, name="inbox")`. Ingest runs in the background; check `status` (or call `list_documents(source="inbox")` again) until the documents appear.
2. **List what is new.** `list_documents(source="inbox", without_notes=true)`. Page with `offset` if `total` is larger than the page.
   - Nothing new: tell the user and stop.
   - More than about 20 documents: tell the user how many there are and ask whether to process all of them now or a first batch.
3. **For each document** (in the order listed):
   1. If `status` is not `ok` (`empty`, `failed`, `skipped`), there is no text to work with. Do not write a note; list it in the report.
   2. Read it: `get(uri)`.
   3. Look for an existing note on the same subject: `search(<subject in a few words>, collection="notes", mode="hybrid")`, and read the best candidates with `get`.
   4. Same subject already covered → `edit_note`: merge in what is new (keep what was there, mark changed facts with their date), and pass `sources` = the note's existing source uris plus this document.
      New subject → `add_note` with:
      - `title`: the subject, not the file name (e.g. "Offerte Gamma: pricing and scope").
      - `content`: a short summary first (2 to 4 sentences), then the key facts, decisions, figures, names and dates as bullet points, then open questions if any.
      - `tags`: client or project, type of document (e.g. `mail`, `minutes`, `offer`), at most five.
      - `sources`: `[uri]`.
   5. `reason` on every write: `process-inbox: <document path>`.
   6. Keep the `change_id` of every write.
4. **Report** to the user, in their language:
   - per document: the note it went to (new or updated, with its title) or why it was skipped;
   - the list of change_ids, and that `revert_many(change_ids)` undoes the whole run in one step;
   - that the files are still in the inbox folder (minime does not touch them) and can be cleared by the user whenever they like.

## Rules

- Never invent facts. Write only what the document says; if something is unclear, say so in the note.
- Write the note in the language of the document.
- One subject per note. A document about two unrelated subjects becomes two notes, both with that document in `sources`.
- Do not copy whole documents into notes; the original stays searchable. Notes hold the distilled knowledge.
- A document whose note shows state `changed` in `list_documents` was updated after it was processed: update that note (step 3.4) instead of creating a new one.
