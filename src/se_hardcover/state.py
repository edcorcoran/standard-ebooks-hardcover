"""Local sqlite state: catalog cache, processed-book log, and review queue.

One database file (``STATE_DB_PATH``) holds everything so the backfill and the
daemon share the same view and both are resumable.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .models import Contributor, SeBook

SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog (
    se_url        TEXT PRIMARY KEY,
    repo          TEXT NOT NULL,
    title         TEXT NOT NULL,
    subtitle      TEXT,
    contributors  TEXT NOT NULL DEFAULT '[]',   -- JSON list of Contributor
    description   TEXT,
    short_description TEXT,
    subjects      TEXT NOT NULL DEFAULT '[]',   -- JSON list
    release_date  TEXT,
    cover_url     TEXT,
    word_count    INTEGER,
    fetched_at    TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS processed (
    se_url        TEXT PRIMARY KEY,
    hardcover_book_id     INTEGER,
    hardcover_edition_id  INTEGER,
    status        TEXT NOT NULL,               -- added | skipped_existing | queued | error
    detail        TEXT,
    updated_at    TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS review_queue (
    se_url        TEXT PRIMARY KEY,
    title         TEXT,
    reason        TEXT,
    candidates    TEXT NOT NULL DEFAULT '[]',   -- JSON list of candidate books
    created_at    TEXT DEFAULT (datetime('now')),
    resolved      INTEGER NOT NULL DEFAULT 0
);

-- Duplicate SE editions the reconcile has already reported, so each one is
-- announced once rather than every cycle until a human merges it.
CREATE TABLE IF NOT EXISTS known_duplicates (
    edition_id    INTEGER PRIMARY KEY,
    se_url        TEXT,
    first_seen    TEXT DEFAULT (datetime('now'))
);

-- Every automatic create, logged before the mutation is sent (it may commit
-- even if the call fails). Read by the create circuit breaker (breaker.py).
CREATE TABLE IF NOT EXISTS create_attempts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    se_url        TEXT NOT NULL,
    kind          TEXT NOT NULL,                -- insert_book | insert_edition
    attempted_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS create_attempts_url ON create_attempts (se_url);

-- Small named values (API contract canary bookkeeping).
CREATE TABLE IF NOT EXISTS kv (
    key           TEXT PRIMARY KEY,
    value         TEXT,
    updated_at    TEXT DEFAULT (datetime('now'))
);

-- Single row: the create circuit breaker. tripped_at NULL means closed.
CREATE TABLE IF NOT EXISTS create_breaker (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    tripped_at    TEXT,
    reason        TEXT,
    alerted_at    TEXT,
    reset_at      TEXT
);

-- Errors that repeat every cycle, so each is posted once (and once more when it
-- clears) instead of hourly. key names what failed (book:<se_url>, watch:cycle);
-- count is consecutive failures with the same signature (the error, numbers blanked).
CREATE TABLE IF NOT EXISTS alerts (
    key           TEXT PRIMARY KEY,
    signature     TEXT NOT NULL,
    message       TEXT NOT NULL,
    count         INTEGER NOT NULL DEFAULT 1,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    posted_at     TEXT
);

CREATE TABLE IF NOT EXISTS cover_hashes (
    url           TEXT PRIMARY KEY,             -- content-addressed image URL
    dhash         TEXT,                          -- hex dhash; NULL = undecodable image
    fetched_at    TEXT DEFAULT (datetime('now'))
);
"""


# Millisecond UTC timestamps, so a reset and a create in the same second order correctly.
_NOW = "strftime('%Y-%m-%d %H:%M:%f', 'now')"


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self._conn
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    # -- catalog -----------------------------------------------------------

    def upsert_book(self, book: SeBook) -> None:
        with self._tx() as c:
            c.execute(
                """
                INSERT INTO catalog (se_url, repo, title, subtitle, contributors,
                    description, short_description, subjects, release_date,
                    cover_url, word_count, fetched_at)
                VALUES (:se_url, :repo, :title, :subtitle, :contributors,
                    :description, :short_description, :subjects, :release_date,
                    :cover_url, :word_count, datetime('now'))
                ON CONFLICT(se_url) DO UPDATE SET
                    repo=excluded.repo, title=excluded.title, subtitle=excluded.subtitle,
                    contributors=excluded.contributors, description=excluded.description,
                    short_description=excluded.short_description, subjects=excluded.subjects,
                    release_date=excluded.release_date, cover_url=excluded.cover_url,
                    word_count=excluded.word_count, fetched_at=datetime('now')
                """,
                _book_to_row(book),
            )

    def get_book(self, se_url: str) -> SeBook | None:
        row = self._conn.execute(
            "SELECT * FROM catalog WHERE se_url = ?", (se_url,)
        ).fetchone()
        return _row_to_book(row) if row else None

    def has_book(self, se_url: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM catalog WHERE se_url = ?", (se_url,)
            ).fetchone()
            is not None
        )

    def all_books(self) -> list[SeBook]:
        rows = self._conn.execute("SELECT * FROM catalog ORDER BY se_url").fetchall()
        return [_row_to_book(r) for r in rows]

    def catalog_count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0]

    # -- processed log -----------------------------------------------------

    def mark_processed(
        self,
        se_url: str,
        status: str,
        *,
        book_id: int | None = None,
        edition_id: int | None = None,
        detail: str = "",
    ) -> None:
        with self._tx() as c:
            c.execute(
                """
                INSERT INTO processed (se_url, hardcover_book_id, hardcover_edition_id,
                    status, detail, updated_at)
                VALUES (?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(se_url) DO UPDATE SET
                    hardcover_book_id=excluded.hardcover_book_id,
                    hardcover_edition_id=excluded.hardcover_edition_id,
                    status=excluded.status, detail=excluded.detail,
                    updated_at=datetime('now')
                """,
                (se_url, book_id, edition_id, status, detail),
            )

    def processed_status(self, se_url: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM processed WHERE se_url = ?", (se_url,)
        ).fetchone()
        return row["status"] if row else None

    def processed_row(self, se_url: str) -> dict[str, Any] | None:
        """Return the full processed record for a book, or None if never processed."""
        row = self._conn.execute(
            "SELECT * FROM processed WHERE se_url = ?", (se_url,)
        ).fetchone()
        return dict(row) if row else None

    def is_done(self, se_url: str) -> bool:
        """True if this book was successfully added or intentionally skipped."""
        return self.processed_status(se_url) in {"added", "skipped_existing"}

    def processed_summary(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) n FROM processed GROUP BY status"
        ).fetchall()
        return {r["status"]: r["n"] for r in rows}

    # -- review queue ------------------------------------------------------

    def enqueue_review(
        self, se_url: str, title: str, reason: str, candidates: list[dict[str, Any]]
    ) -> None:
        with self._tx() as c:
            c.execute(
                """
                INSERT INTO review_queue (se_url, title, reason, candidates, resolved)
                VALUES (?, ?, ?, ?, 0)
                ON CONFLICT(se_url) DO UPDATE SET
                    title=excluded.title, reason=excluded.reason,
                    candidates=excluded.candidates, resolved=0
                """,
                (se_url, title, reason, json.dumps(candidates)),
            )

    def pending_reviews(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM review_queue WHERE resolved = 0 ORDER BY created_at"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["candidates"] = json.loads(d["candidates"])
            out.append(d)
        return out

    def resolve_review(self, se_url: str) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE review_queue SET resolved = 1 WHERE se_url = ?", (se_url,)
            )
            # A human has dealt with the book, so its error alert is moot.
            c.execute("DELETE FROM alerts WHERE key = ?", (f"book:{se_url}",))

    # -- known duplicates ----------------------------------------------------

    def sync_known_duplicates(self, current: dict[int, str | None]) -> set[int]:
        """Record this pass's duplicate editions (``{edition_id: se_url}``).

        Returns the ids not seen before. Ids no longer duplicated (merged in the
        Hardcover UI) are forgotten, so if one ever reappears it is reported again.
        """
        known = {
            r["edition_id"]
            for r in self._conn.execute("SELECT edition_id FROM known_duplicates")
        }
        new = set(current) - known
        with self._tx() as c:
            gone = known - set(current)
            c.executemany(
                "DELETE FROM known_duplicates WHERE edition_id = ?", [(i,) for i in gone]
            )
            c.executemany(
                "INSERT INTO known_duplicates (edition_id, se_url) VALUES (?, ?)",
                [(i, current[i]) for i in new],
            )
        return new

    # -- small named values -------------------------------------------------

    def kv_get(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def kv_set(self, key: str, value: str) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')",
                (key, value),
            )

    def kv_delete(self, key: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM kv WHERE key = ?", (key,))

    # -- repeating-error alerts (Notifier.alert) ------------------------------

    def note_alert(self, key: str, signature: str, message: str) -> dict[str, Any]:
        """Record one more failure for ``key`` and return its row.

        A different signature is a different error: the count restarts and it
        becomes unposted again, so a new problem on the same target is announced.
        """
        with self._tx() as c:
            c.execute(
                f"""INSERT INTO alerts (key, signature, message, first_seen, last_seen)
                    VALUES (?, ?, ?, {_NOW}, {_NOW})
                    ON CONFLICT(key) DO UPDATE SET
                        count = CASE WHEN signature = excluded.signature THEN count + 1 ELSE 1 END,
                        first_seen = CASE WHEN signature = excluded.signature
                                          THEN first_seen ELSE excluded.first_seen END,
                        posted_at = CASE WHEN signature = excluded.signature
                                         THEN posted_at ELSE NULL END,
                        signature = excluded.signature,
                        message = excluded.message,
                        last_seen = excluded.last_seen""",
                (key, signature, message),
            )
        return self.alert(key)  # type: ignore[return-value]

    def alert(self, key: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM alerts WHERE key = ?", (key,)).fetchone()
        return dict(row) if row else None

    def mark_alert_posted(self, key: str) -> None:
        with self._tx() as c:
            c.execute(f"UPDATE alerts SET posted_at = {_NOW} WHERE key = ?", (key,))

    def clear_alert(self, key: str) -> dict[str, Any] | None:
        """Forget ``key``'s error; returns the row it had, if any."""
        row = self.alert(key)
        if row is not None:
            with self._tx() as c:
                c.execute("DELETE FROM alerts WHERE key = ?", (key,))
        return row

    def open_alerts(self, prefix: str = "") -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM alerts WHERE substr(key, 1, ?) = ? ORDER BY first_seen",
            (len(prefix), prefix),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- create circuit breaker ---------------------------------------------

    def record_create_attempt(self, se_url: str, kind: str, at: str | None = None) -> None:
        with self._tx() as c:
            c.execute(
                f"INSERT INTO create_attempts (se_url, kind, attempted_at) "
                f"VALUES (?, ?, COALESCE(?, {_NOW}))",
                (se_url, kind, at),
            )

    def prior_create_attempt(self, se_url: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM create_attempts WHERE se_url = ? ORDER BY id DESC LIMIT 1",
            (se_url,),
        ).fetchone()
        return dict(row) if row else None

    def recent_create_attempts(self) -> int:
        """Automatic creates in the last 24 hours, not counting those before a reset."""
        return self._conn.execute(
            """SELECT COUNT(*) FROM create_attempts
                WHERE attempted_at > strftime('%Y-%m-%d %H:%M:%f', 'now', '-1 day')
                  AND attempted_at > COALESCE(
                      (SELECT reset_at FROM create_breaker WHERE id = 1), '')"""
        ).fetchone()[0]

    def breaker_state(self) -> dict[str, Any] | None:
        """The breaker row while tripped, else None."""
        row = self._conn.execute(
            "SELECT * FROM create_breaker WHERE id = 1 AND tripped_at IS NOT NULL"
        ).fetchone()
        return dict(row) if row else None

    def trip_breaker(self, reason: str) -> None:
        with self._tx() as c:
            c.execute(
                f"""INSERT INTO create_breaker (id, tripped_at, reason) VALUES (1, {_NOW}, ?)
                    ON CONFLICT(id) DO UPDATE SET tripped_at = {_NOW}, reason = excluded.reason""",
                (reason,),
            )

    def breaker_alert_due(self) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM create_breaker WHERE id = 1 AND tripped_at IS NOT NULL AND "
            "(alerted_at IS NULL OR alerted_at < strftime('%Y-%m-%d %H:%M:%f', 'now', '-1 day'))"
        ).fetchone()
        return row is not None

    def mark_breaker_alerted(self) -> None:
        with self._tx() as c:
            c.execute(f"UPDATE create_breaker SET alerted_at = {_NOW} WHERE id = 1")

    def reset_breaker(self) -> None:
        """Close the breaker. Creates before now stop counting toward the daily limit."""
        with self._tx() as c:
            c.execute(
                f"""INSERT INTO create_breaker (id, reset_at) VALUES (1, {_NOW})
                    ON CONFLICT(id) DO UPDATE SET tripped_at = NULL, reason = NULL,
                        alerted_at = NULL, reset_at = {_NOW}"""
            )

    # -- cover-hash cache ----------------------------------------------------

    def cover_hash(self, url: str) -> tuple[bool, int | None]:
        """Cached perceptual hash for an image URL.

        Returns ``(hit, dhash)``: ``(False, None)`` when the URL has never been
        hashed, ``(True, None)`` when it was fetched but not decodable as an
        image, ``(True, value)`` otherwise. Cover URLs on both sides are
        content-addressed (SE embeds a content hash, Hardcover re-uploads get a
        new asset path), so a cached URL never needs re-downloading.
        """
        row = self._conn.execute(
            "SELECT dhash FROM cover_hashes WHERE url = ?", (url,)
        ).fetchone()
        if row is None:
            return False, None
        return True, int(row["dhash"], 16) if row["dhash"] is not None else None

    def set_cover_hash(self, url: str, dhash: int | None) -> None:
        with self._tx() as c:
            c.execute(
                """
                INSERT INTO cover_hashes (url, dhash) VALUES (?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    dhash=excluded.dhash, fetched_at=datetime('now')
                """,
                (url, format(dhash, "x") if dhash is not None else None),
            )


# -- row adapters ---------------------------------------------------------


def _book_to_row(book: SeBook) -> dict[str, Any]:
    return {
        "se_url": book.se_url,
        "repo": book.repo,
        "title": book.title,
        "subtitle": book.subtitle,
        "contributors": json.dumps([asdict(c) for c in book.contributors]),
        "description": book.description,
        "short_description": book.short_description,
        "subjects": json.dumps(book.subjects),
        "release_date": book.release_date,
        "cover_url": book.cover_url,
        "word_count": book.word_count,
    }


def _row_to_book(row: sqlite3.Row) -> SeBook:
    return SeBook(
        se_url=row["se_url"],
        repo=row["repo"],
        title=row["title"],
        subtitle=row["subtitle"] or "",
        contributors=[Contributor(**c) for c in json.loads(row["contributors"])],
        description=row["description"] or "",
        short_description=row["short_description"] or "",
        subjects=json.loads(row["subjects"]),
        release_date=row["release_date"] or "",
        cover_url=row["cover_url"] or "",
        word_count=row["word_count"],
    )
