---
status: living
tags: [lessons, se-hardcover]
updated: 2026-12-21
---

# Lessons

Running log of lessons from working on the SE → Hardcover sync. The hard rules
live in `CLAUDE.md`; this note gives the reasons behind them.

## 2026-12-21: an alert that repeats every hour stops being read
The incident's errors were posted every hour all night, mixed with summaries
that were "noteworthy" only because a standing problem was still there. Post a
problem when it starts and when it ends; keep its state in the DB, not in the
message stream. See invariant 19.

## 2026-12-21: a Hardcover timeout doesn't mean the write failed
"Delete this edition" in the Hardcover UI returned HTTP 408 every time, with no
confirmation, yet both deletes had gone through. Same trap as the incident: after
a timeout, check the server's state before doing anything again. It's also why
the create circuit breaker logs an attempt *before* sending the create.

## 2026-12-21: guard against the loops you haven't thought of
Each fix for the orphan-book incident closed one specific path. The create
circuit breaker closes the class: whatever the bug, the daemon can't create the
same book twice, or more than a day's worth of books, without a human.

## 2026-12-21: retry safety has to hold across cycles, not just within one call
From [[2026-12-21-orphan-books-incident]]. The guard against retrying a create
worked inside one request. The daemon re-ran the whole create every hour
because the failure was recorded without the new ids. Rule: as soon as a create
returns, its ids are recorded, whatever happens after.

## 2026-12-21: Hardcover's API changes with no notice
Structured contributor roles appeared overnight and turned a working pipeline
into an orphan-book generator. Treat the schema as something that can change at
any time: test against its current shape, and prefer checks that fail closed
(queue for a human) over ones that retry.

## 2026-12-21: "succeeded but didn't persist" can be permanent
Not every dropped `update_edition` is the ~1/14 transient. Merged editions
(`state: "duplicate"`) drop every write. A retry loop that never converges is a
sign the target is in a state we don't model.

## 2026-07-14: never retry a non-idempotent create
A 429 storm plus automatic retries of `insert_book` produced 4 duplicate books.
This led to `execute(..., idempotent=False)` and the single request lock.
