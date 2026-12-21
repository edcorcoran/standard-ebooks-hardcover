"""Create circuit breaker: halts automatic creates that look like a loop.

The 2026-12-20 incident created one book per hourly cycle, 12 in all. These tests
replay that shape (and a burst) and check that the breaker stops it, alerts once,
and stays shut until a human resets it.
"""

from se_hardcover.breaker import CreateBreaker
from se_hardcover.models import Contributor, HardcoverBookMatch, SeBook
from se_hardcover.notify import Notifier
from se_hardcover.state import Store
from se_hardcover.sync import Outcome, RefData, sync_book
from tests.test_create_safety import NO_MATCH, CountingClient
from tests.test_sync import FakeClient

REF = RefData(publisher_id=42, ebook_format_id=4, english_language_id=1)
LONG_AGO = "2020-01-01 00:00:00.000"


class RecordingNotifier(Notifier):
    def __init__(self):
        super().__init__("")
        self.sent: list[str] = []

    def send(self, message: str) -> None:
        self.sent.append(message)

    def trips(self) -> list[str]:
        return [m for m in self.sent if "🛑" in m]


class SearchCountingClient(CountingClient):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.searches = 0

    def search_books(self, query, per_page=10):
        self.searches += 1
        return super().search_books(query, per_page)


def _book(n: int) -> SeBook:
    return SeBook(se_url=f"https://standardebooks.org/ebooks/author-{n}/book-{n}",
                  repo=f"author-{n}_book-{n}", title=f"Obscure Book {n}",
                  contributors=[Contributor(name=f"Author {n}", role="aut")])


def test_second_automatic_create_of_one_book_trips_and_queues(tmp_path):
    # The incident's shape, with every other guard gone: the processed row was lost,
    # so the pipeline thinks it has never seen the book.
    client, notifier = CountingClient(NO_MATCH), RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        breaker = CreateBreaker(store, notifier)
        first = sync_book(_book(1), client, store, REF, notifier, breaker=breaker)
        assert first.outcome == Outcome.CREATED
        store._conn.execute("DELETE FROM processed")  # state lost / wrong
        store._conn.commit()

        again = sync_book(_book(1), client, store, REF, notifier, breaker=breaker)
        assert again.outcome == Outcome.QUEUED
        assert client.books_created == 1
        assert store.breaker_state() is not None
        assert [i["se_url"] for i in store.pending_reviews()] == [_book(1).se_url]
        assert len(notifier.trips()) == 1


def test_daily_limit_trips_then_blocks_everything_without_searching(tmp_path):
    client, notifier = SearchCountingClient(NO_MATCH), RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        breaker = CreateBreaker(store, notifier, daily_limit=2)
        outcomes = [sync_book(_book(n), client, store, REF, notifier, breaker=breaker).outcome
                    for n in range(3)]
        assert outcomes == [Outcome.CREATED, Outcome.CREATED, Outcome.BLOCKED]
        searches_at_trip = client.searches
        for n in (3, 4):
            assert sync_book(_book(n), client, store, REF, notifier,
                             breaker=breaker).outcome == Outcome.BLOCKED
        assert client.books_created == 2
        assert client.searches == searches_at_trip  # once tripped, nothing even searches
        assert len(notifier.trips()) == 1  # alerted once, not per book
        # Blocked books stay unprocessed, so they're picked up after a reset.
        assert store.processed_status(_book(3).se_url) is None


def test_attaching_an_edition_counts_and_is_gated_too(tmp_path):
    cands = [HardcoverBookMatch(id=55, title="Obscure Book 1", slug="ob1",
                                author_names=["Author 1"])]
    client, notifier = FakeClient(cands), RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        store.record_create_attempt("https://elsewhere/a", "insert_book")
        breaker = CreateBreaker(store, notifier, daily_limit=1)
        result = sync_book(_book(1), client, store, REF, notifier, breaker=breaker)
        assert result.outcome == Outcome.BLOCKED
        assert client.inserted_editions == []


def test_only_the_last_24_hours_count(tmp_path):
    client, notifier = CountingClient(NO_MATCH), RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        for n in range(20):
            store.record_create_attempt(f"https://old/{n}", "insert_book", at=LONG_AGO)
        breaker = CreateBreaker(store, notifier, daily_limit=2)
        assert sync_book(_book(1), client, store, REF, notifier,
                         breaker=breaker).outcome == Outcome.CREATED
        assert notifier.trips() == []


def test_reset_reopens_and_restarts_the_daily_count(tmp_path):
    client, notifier = CountingClient(NO_MATCH), RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        breaker = CreateBreaker(store, notifier, daily_limit=1)
        assert sync_book(_book(1), client, store, REF, notifier,
                         breaker=breaker).outcome == Outcome.CREATED
        assert sync_book(_book(2), client, store, REF, notifier,
                         breaker=breaker).outcome == Outcome.BLOCKED
        store.reset_breaker()
        assert store.breaker_state() is None
        assert sync_book(_book(2), client, store, REF, notifier,
                         breaker=breaker).outcome == Outcome.CREATED


def test_a_tripped_breaker_reminds_once_a_day(tmp_path):
    notifier = RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        breaker = CreateBreaker(store, notifier)
        store.trip_breaker("test")
        store.mark_breaker_alerted()
        breaker.tripped()
        assert notifier.sent == []  # alerted just now
        store._conn.execute("UPDATE create_breaker SET alerted_at = ?", (LONG_AGO,))
        breaker.tripped()
        breaker.tripped()
        assert len(notifier.sent) == 1 and "still paused" in notifier.sent[0]


def test_dry_run_neither_trips_nor_is_blocked(tmp_path):
    client, notifier = CountingClient(NO_MATCH), RecordingNotifier()
    client.dry_run = True
    with Store(tmp_path / "s.sqlite3") as store:
        store.record_create_attempt(_book(1).se_url, "insert_book")  # would be a repeat
        store.trip_breaker("earlier trip")
        result = sync_book(_book(1), client, store, REF, notifier)
        assert result.outcome != Outcome.BLOCKED
        assert notifier.trips() == []


def test_default_breaker_is_on_when_none_is_passed(tmp_path):
    client, notifier = CountingClient(NO_MATCH), RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        store.trip_breaker("tripped earlier")
        result = sync_book(_book(1), client, store, REF, notifier)
        assert result.outcome == Outcome.BLOCKED
        assert client.books_created == 0
