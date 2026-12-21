"""Circuit breaker for automatic creates (insert_book / insert_edition).

Hardcover has no delete, so a create loop leaves debris only a human can merge
away. On 2026-12-20 a loop created the same book 12 times, one per hourly cycle,
before anyone noticed (docs/2026-12-21-orphan-books-incident.md). The specific
bugs are fixed; this guards against loops nobody has thought of yet.

Every automatic create is logged *before* the mutation is sent, because a create
can commit on the server even when the call fails. The breaker trips when:

- an SE book is about to be created automatically a second time (any earlier
  attempt counts: a book is only ever created once), or
- more than ``daily_limit`` automatic creates would happen within 24 hours.

A tripped breaker blocks every automatic create until a human runs
``se-hardcover breaker --reset``. It alerts once on tripping, then once a day
while it stays tripped. Searches, review queueing and audit fixes carry on.
Creates a human picks in the review UI or CLI are not gated: they are the
human check.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .notify import Notifier
from .state import Store

logger = logging.getLogger(__name__)

# A normal day has a handful of SE releases at most; 10 leaves room for a burst
# while still stopping a loop within the day. CREATE_DAILY_LIMIT overrides it.
DEFAULT_DAILY_LIMIT = 10


@dataclass
class Block:
    reason: str
    repeat: bool = False  # this SE book was already created automatically once


class CreateBreaker:
    def __init__(self, store: Store, notifier: Notifier,
                 daily_limit: int = DEFAULT_DAILY_LIMIT) -> None:
        self.store = store
        self.notifier = notifier
        self.daily_limit = daily_limit

    def tripped(self) -> str | None:
        """The trip reason while the breaker is open, else None. Re-alerts daily."""
        state = self.store.breaker_state()
        if state is None:
            return None
        if self.store.breaker_alert_due():
            self.notifier.send(
                f"🛑 Automatic creates are still paused (since {state['tripped_at'][:16]} UTC): "
                f"{state['reason']}\nCheck Hardcover, then run `se-hardcover breaker --reset`."
            )
            self.store.mark_breaker_alerted()
        return state["reason"]

    def check(self, se_url: str, title: str) -> Block | None:
        """Whether an automatic create of ``se_url`` may go ahead; trips if not."""
        if (reason := self.tripped()) is not None:
            return Block(f"create breaker is tripped: {reason}")
        prior = self.store.prior_create_attempt(se_url)
        if prior is not None:
            return self._trip(
                f"{title!r} was already created automatically ({prior['kind']} at "
                f"{prior['attempted_at'][:16]} UTC) and something tried to create it again",
                repeat=True,
            )
        if self.daily_limit:
            recent = self.store.recent_create_attempts()
            if recent >= self.daily_limit:
                return self._trip(
                    f"{recent} automatic creates in the last 24 hours (limit "
                    f"{self.daily_limit}); the next was {title!r}"
                )
        return None

    def record(self, se_url: str, kind: str) -> None:
        """Log an automatic create right before its mutation is sent."""
        self.store.record_create_attempt(se_url, kind)

    def trip(self, reason: str) -> None:
        """Trip from outside the create path (the API contract canary). No-op if tripped."""
        if self.store.breaker_state() is None:
            self._trip(reason)

    def _trip(self, reason: str, *, repeat: bool = False) -> Block:
        logger.error("Create breaker tripped: %s", reason)
        self.store.trip_breaker(reason)
        self.notifier.send(
            f"🛑 **Create circuit breaker tripped** — automatic creates are paused.\n{reason}\n"
            "Check Hardcover for duplicates, then run `se-hardcover breaker --reset`."
        )
        self.store.mark_breaker_alerted()
        return Block(reason, repeat=repeat)
