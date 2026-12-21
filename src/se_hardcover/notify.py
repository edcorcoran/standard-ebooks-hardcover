"""Discord webhook notifications. A no-op when no webhook is configured.

Errors that repeat every cycle go through ``alert``/``resolve``, which keep them
in the state DB so each is posted once and once more when it clears. The
2026-12-20 incident posted the same errors every hour all night.
"""

from __future__ import annotations

import logging
import re

import httpx

from . import USER_AGENT

logger = logging.getLogger(__name__)


class Notifier:
    def __init__(self, webhook_url: str = "") -> None:
        self.webhook_url = webhook_url

    @property
    def enabled(self) -> bool:
        return bool(self.webhook_url)

    def send(self, message: str) -> None:
        """Post a plain message to Discord. Never raises — logs on failure."""
        if not self.enabled:
            logger.debug("Notifier disabled; message dropped: %s", message)
            return
        try:
            resp = httpx.post(
                self.webhook_url,
                json={"content": message[:1900]},  # Discord hard limit is 2000
                headers={"user-agent": USER_AGENT},
                timeout=15.0,
            )
            resp.raise_for_status()
        except Exception as exc:  # notifications must never break the pipeline
            logger.warning("Discord notification failed: %s", exc)

    def alert(self, store, key: str, context: str, detail: str, *, after: int = 1) -> bool:
        """Post an error the first time ``key`` fails with it, then stay quiet.

        ``after`` is how many consecutive failures it takes before posting; 2
        lets a one-off network blip that fixes itself go unannounced. Returns
        True if this call posted.
        """
        row = store.note_alert(key, _signature(context, detail), f"{context}: {detail}")
        if row["posted_at"] is None and row["count"] >= after:
            self.error(context, detail)
            store.mark_alert_posted(key)
            return True
        logger.info("Alert %s still failing (%d×), not re-posted: %s",
                    key, row["count"], detail[:200])
        return False

    def resolve(self, store, key: str, note: str | None) -> None:
        """Forget ``key``'s error. Posts ``note`` if that error had been posted."""
        row = store.clear_alert(key)
        if row and row["posted_at"] and note:
            self.send(f"✅ Cleared: {note} (failed {row['count']}× since "
                      f"{row['first_seen'][:16]} UTC)")

    # Convenience helpers with consistent prefixes.
    def added(self, title: str, url: str) -> None:
        self.send(f"✅ Added Standard Ebooks edition: **{title}**\n{url}")

    def queued(self, title: str, reason: str) -> None:
        self.send(f"🔎 Needs review: **{title}**\n{reason}")

    def error(self, context: str, detail: str) -> None:
        self.send(f"⚠️ Error in {context}: {detail}")


def book_alert_key(se_url: str) -> str:
    return f"book:{se_url}"


def _signature(context: str, detail: str) -> str:
    """The error with numbers and spacing blanked, so ids and timings don't make
    the same failure look new."""
    text = re.sub(r"\d+", "#", f"{context}|{detail}".lower())
    return re.sub(r"\s+", " ", text)[:300]
