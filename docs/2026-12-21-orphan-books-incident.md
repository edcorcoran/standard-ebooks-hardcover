---
status: resolved
tags: [incident, se-hardcover, hardcover-api, daemon]
updated: 2026-12-21
---

# 2026-12-20: daemon created 12 copies of one new book

See also [[LESSONS]] and the project's `CLAUDE.md` (invariants 13–20).

## What Ed saw

Hourly Discord errors, starting about 23:46 UTC on 2026-12-20 (evening, US time):
`insert_book` errors for *Nemesis at Raynham Parva* (an SE release that day),
a "coverage error" summary, and two new "duplicate book" warnings every hour.

## What actually happened

1. **Hardcover changed its API that day.** Credits now carry a structured
   `contributor_role_id` (from the new `contributor_roles` table). A new credit
   with only a text label is refused: *"Choose a role for author 213090: a credit
   without a role can only keep its existing text"*. Author 213090 is "Anonymous",
   whom SE lists as the cover illustrator. We sent `contribution: "Illustrator"`
   with no role id.
2. **That step runs after the book already exists.** The pipeline is
   `insert_book` → cover → `update_edition(contributions)`. The last step failed,
   the exception went up through `sync_book`, and the item was recorded as a plain
   `error` with **no book id**.
3. **Errors are retried every cycle, by two paths.** The feed poll and the
   reconcile coverage sweep both retry `error` items, so each hour created two
   more authorless books. That made 12 books (books 3214377–3214798) before
   the daemon was stopped at 05:03 UTC.

The earlier no-retry guard (invariant 3) only stopped retries *within one
request*. Nothing stopped the next cycle from running the whole create again.

### Two older, quieter loops found along the way

- **Merged tombstones.** 24 editions under our publisher have
  `state: "duplicate"` (a librarian merged them into another edition).
  Hardcover accepts `update_edition` on them but saves nothing. The audit retried
  three of them every hour ("never persisted" errors since 2026-11-12).
- **False "cover reset".** `covers_fixed` was counted when the image was
  uploaded, not when the edition update stuck. Since 2026-12-20 14:39 every
  summary counted one cover fix on a tombstone, so every hourly cycle looked
  noteworthy enough to post to Discord.

## Fix (deployed to CrimeMob 2026-12-21 ~05:10 UTC)

- `se_contributions_to_dto` sends `contributor_role_id` + label for every credit
  (Author 1, Translator 64, Illustrator 70, Editor 34). It skips "Anonymous" or
  "Unknown" non-author credits.
- New `IncompleteCreate`: any failure after a create commits records the new ids
  and marks the item `added` (detail `INCOMPLETE: …`), with one Discord error.
- `sync_book` refuses to retry a create that previously failed (`insert_book:` /
  `insert_edition:` errors). The item goes to the review queue instead.
- `set_book_authors` now raises if the authors never persist, instead of
  silently leaving the book authorless.
- `editions_for_publisher` drops merged (`state == "duplicate"`) editions.
- `covers_fixed` counts only verified writes.
- Offline regression tests: `tests/test_create_safety.py`. The `FakeClient` now
  rejects unroled credits like the live API does.

Repair: kept book 3214377 / edition 33609685
(<https://hardcover.app/books/nemesis-at-raynham-parva>), set its author (J. J.
Connington, role 1) and recorded it in prod state. Prod DB backup:
`~/se-hardcover-backups/se_hardcover.sqlite3.2026-12-21-pre-roles-fix`.

First cycle after deploy: 1,626 live editions, 0 errors, 0 creates, no Discord post.

## Still to do by hand

- ~~Merge the 11 extra Nemesis books~~ (done 2026-12-21 in the Hardcover UI:
  Manage → Flag as duplicate → pick the target → "Keep this one").
- ~~Merge the 11 redundant editions~~ (done 2026-12-21: edition page → Manage →
  Flag as duplicate → pick 33609685 → "Report duplicate", which a librarian
  account merges at once). Book 3214377 now has exactly one edition, 33609685.
- ~~Commit and push the fix~~ (done; CrimeMob now runs `main`).
- ~~Rebuild the local `.venv`~~ (done, Python 3.13).

## Prevention: suggestions

1. **Check before creating** — **done 2026-12-21** (`existing_se_edition`,
   CLAUDE.md invariant 16). Just before `insert_book`,
   look for an edition under our publisher with the same title (`_eq`, one
   query). If one exists, queue the book instead of creating. This works even if
   the state DB is wrong, lost or out of date. It would have stopped 11 of the 12.
2. **Create circuit breaker** — **done 2026-12-21** (`breaker.py`, CLAUDE.md
   invariant 17). Every automatic create is logged before it is sent. A second
   automatic create of the same SE book, or more than `CREATE_DAILY_LIMIT`
   (default 10; the busiest day in the previous 120 had 3) in 24 hours, pauses
   all automatic creates and alerts once (then daily while paused).
   `se-hardcover breaker --reset` re-enables them. It would have stopped the
   incident at the second copy, whatever the bug.
3. **API contract canary** — **done 2026-12-21** (`canary.py`,
   `api_contract.json`, CLAUDE.md invariant 18). Once a day the daemon
   introspects the 5 mutations we send, every input type they take and what they
   return, and compares them to the checked-in snapshot. Any drift is posted once;
   breaking drift (removed, retyped or newly required) also trips the create
   breaker. Replayed against this incident it reports
   `ContributionInputType.contributor_role_id: added` — but only if the field
   was new that day. A new *rule* on an existing field is invisible to
   introspection; the create guards and breaker cover that case.
4. **Alert on the same error once, not hourly** — **done 2026-12-21** (`alerts`
   table, `Notifier.alert`/`resolve`, CLAUDE.md invariant 19). Each repeating
   error is keyed by what failed (`book:<se_url>`, `watch:cycle`, `watch:auth`)
   and posted once, then once more ("✅ Cleared") when it goes away. Numbers are
   ignored when comparing errors; a genuinely different error posts again.
   Search, pre-create, feed and whole-cycle failures wait for a second failure in
   a row, so one-off blips stay quiet. The reconcile summary no longer counts
   standing coverage errors, and lists mis-attributed editions only when new.
5. **One write path per item per cycle** — **done 2026-12-21** (CLAUDE.md
   invariant 20). The feed poll records the books it handled and the coverage
   sweep skips them that cycle. Replayed: five failing cycles, the sweep never
   touched the book, one Discord error, one "cleared" when it recovered.
