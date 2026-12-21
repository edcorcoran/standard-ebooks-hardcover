"""Reconcile Hardcover with the Standard Ebooks catalog.

The automated audit the daemon runs on a cadence. It answers two questions:

1. **Does every Standard Ebooks book have a Hardcover edition?** (coverage) — it
   refreshes the catalog, then adds an SE edition for any catalogued book that
   doesn't have one yet (confident matches auto-added, the rest queued).
2. **Is the data on the existing SE editions accurate, and do they all
   correspond to real SE books?** (integrity) — it audits every edition under the
   publisher, auto-fixes the mechanical problems, and flags anything needing a
   human (an edition that matches no SE book, or an SE book split across two
   Hardcover books).

A Discord summary is sent only when something actually happened, so a healthy
catalog stays quiet.
"""

from __future__ import annotations

import logging

from .audit import audit_editions, auto_fix_discrepancies
from .breaker import CreateBreaker
from .catalog import build_catalog
from .hardcover import HardcoverClient
from .notify import Notifier
from .state import Store
from .sync import Outcome, RefData, sync_book

logger = logging.getLogger(__name__)


def reconcile(
    client: HardcoverClient,
    store: Store,
    ref: RefData,
    notifier: Notifier,
    *,
    check_covers: bool = True,
    refresh_catalog: bool = True,
    breaker: CreateBreaker | None = None,
    skip: set[str] | frozenset[str] = frozenset(),
) -> dict:
    """Run one full reconcile pass. Returns a summary dict.

    ``skip`` holds the SE URLs the feed poll already handled this cycle. Coverage
    leaves them alone so no book goes through two write paths in one cycle (the
    2026-12-20 incident created two duplicates an hour that way).
    """
    summary: dict = {
        "catalog_new": 0,
        "coverage_added": 0,
        "coverage_created": 0,
        "coverage_queued": 0,
        "coverage_errors": 0,
        "coverage_blocked": 0,
        "pending_review": 0,
        "data_fixed": 0,
        "covers_fixed": 0,
        "mis_attributed": 0,
        "mis_attributed_new": 0,
        "duplicates": 0,
        "duplicates_new": 0,
    }

    # 1. Discover any newly published SE books (belt-and-suspenders with the feed).
    if refresh_catalog:
        cat = build_catalog(store, refresh=False)
        summary["catalog_new"] = cat["fetched"]

    # 2. Coverage: ensure every catalogued book has an SE edition. Only touch
    #    books never attempted or previously errored — queued items await a human
    #    and already-done items are skipped, so this never re-notifies them.
    existing = client.se_edition_book_ids(ref.publisher_id)
    for book in store.all_books():
        status = store.processed_status(book.se_url)
        if status not in (None, "error") or book.se_url in skip:
            continue
        result = sync_book(book, client, store, ref, notifier, existing_book_ids=existing,
                           breaker=breaker)
        if result.outcome == Outcome.ADDED:
            existing.add(result.book_id)
            summary["coverage_added"] += 1
        elif result.outcome == Outcome.CREATED:
            existing.add(result.book_id)
            summary["coverage_created"] += 1
        elif result.outcome == Outcome.QUEUED:
            summary["coverage_queued"] += 1
        elif result.outcome == Outcome.ERROR:
            summary["coverage_errors"] += 1
        elif result.outcome == Outcome.BLOCKED:  # alerted by the breaker itself
            summary["coverage_blocked"] += 1
    summary["pending_review"] = len(store.pending_reviews())

    # 3. Integrity: audit existing editions, auto-fix the mechanical issues.
    discrepancies = audit_editions(client, store, ref, check_covers=check_covers)
    triage = auto_fix_discrepancies(client, discrepancies)
    summary["data_fixed"] = triage["fixed"]
    summary["covers_fixed"] = triage["covers_fixed"]
    summary["mis_attributed"] = len(triage["mis_attributed"])
    # Like duplicates, these wait for a human: announce each one once.
    new_mis = _new_mis_attributed(store, triage["mis_attributed"])
    summary["mis_attributed_new"] = len(new_mis)
    # Duplicates persist until a human merges them, so only announce new ones.
    new_ids = store.sync_known_duplicates({d.edition_id: d.se_url for d in triage["duplicates"]})
    new_duplicates = [d for d in triage["duplicates"] if d.edition_id in new_ids]
    summary["duplicates"] = len(triage["duplicates"])
    summary["duplicates_new"] = len(new_duplicates)

    _notify(notifier, summary, new_mis, new_duplicates)
    logger.info("Reconcile complete: %s", summary)
    return summary


def _new_mis_attributed(store: Store, current: list) -> list:
    """The mis-attributed editions not reported before; forgets ones now gone."""
    keys = {f"misattributed:{d.edition_id}": d for d in current}
    for row in store.open_alerts("misattributed:"):
        if row["key"] not in keys:
            store.clear_alert(row["key"])
    new = []
    for key, d in keys.items():
        row = store.note_alert(key, key, f"{d.hardcover_url} ({d.current})")
        if row["posted_at"] is None:
            store.mark_alert_posted(key)
            new.append(d)
    return new


def _notify(notifier: Notifier, summary: dict, new_mis: list, new_duplicates: list) -> None:
    """Send a Discord summary, but only when something noteworthy happened.

    Standing problems (coverage errors, mis-attributed editions, duplicates) only
    count when new; each coverage error is posted once on its own by sync_book.
    """
    noteworthy = any(
        summary[k]
        for k in ("catalog_new", "coverage_added", "coverage_created", "coverage_queued",
                  "data_fixed", "covers_fixed", "mis_attributed_new", "duplicates_new")
    )
    if not noteworthy:
        return

    lines = ["🔁 **Standard Ebooks reconcile**"]
    if summary["catalog_new"]:
        lines.append(f"• {summary['catalog_new']} new SE book(s) discovered")
    if summary["coverage_added"]:
        lines.append(f"• {summary['coverage_added']} edition(s) added for missing books")
    if summary["coverage_created"]:
        lines.append(f"• {summary['coverage_created']} new Hardcover book(s) created")
    if summary["coverage_queued"]:
        lines.append(f"• {summary['coverage_queued']} book(s) queued for review")
    if summary["data_fixed"]:
        lines.append(f"• {summary['data_fixed']} edition(s) auto-corrected")
    if summary["covers_fixed"]:
        lines.append(f"• {summary['covers_fixed']} cover(s) reset to the SE cover")
    if summary["coverage_errors"]:
        lines.append(f"• ⚠️ {summary['coverage_errors']} coverage error(s)")
    if new_mis:
        lines.append(
            f"• ⚠️ {len(new_mis)} edition(s) newly found matching no SE book "
            f"({summary['mis_attributed']} in total; possible mis-attribution) — needs review:"
        )
        for d in new_mis[:10]:
            lines.append(f"    {d.hardcover_url} ({d.current})")
    if new_duplicates:
        lines.append(
            f"• ⚠️ {len(new_duplicates)} SE edition(s) newly found on a duplicate "
            f"Hardcover book ({summary['duplicates']} in total) — merge the books:"
        )
        for d in new_duplicates[:10]:
            lines.append(f"    {d.hardcover_url} ({d.current}) → {d.proposed}")
    notifier.send("\n".join(lines))
