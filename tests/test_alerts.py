"""Alert once per repeating error, and one write path per book per cycle.

On 2026-12-20 the same errors were posted every hour all night, and the feed poll
and the coverage sweep both retried the failing book in the same cycle. These
tests replay that shape against the alert table and the watch cycle.
"""

from types import SimpleNamespace

import pytest

from se_hardcover import cli
from se_hardcover.models import Contributor, HardcoverBookMatch, HardcoverEdition, SeBook
from se_hardcover.notify import Notifier, book_alert_key
from se_hardcover.reconcile import reconcile
from se_hardcover.state import Store
from se_hardcover.sync import Outcome, RefData, sync_book
from tests.test_reconcile import ReconcileFake
from tests.test_sync import FakeClient

REF = RefData(publisher_id=42, ebook_format_id=4, english_language_id=1)
URL = "https://standardebooks.org/ebooks/j-j-connington/nemesis-at-raynham-parva"


class RecordingNotifier(Notifier):
    def __init__(self):
        super().__init__("")
        self.sent: list[str] = []

    def send(self, message: str) -> None:
        self.sent.append(message)

    def errors(self) -> list[str]:
        return [m for m in self.sent if m.startswith("⚠️ Error")]

    def cleared(self) -> list[str]:
        return [m for m in self.sent if m.startswith("✅ Cleared")]


def _book() -> SeBook:
    return SeBook(se_url=URL, repo="j-j-connington_nemesis-at-raynham-parva",
                  title="Nemesis at Raynham Parva",
                  contributors=[Contributor(name="J. J. Connington", role="aut")])


MATCH = HardcoverBookMatch(id=100, title="Nemesis at Raynham Parva", slug="nemesis",
                           author_names=["J. J. Connington"], users_count=50)


# -- Notifier.alert / resolve ------------------------------------------------


def test_same_error_every_cycle_is_posted_once_then_cleared_once(tmp_path):
    n = RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        for hour in range(12):  # the incident ran 12 cycles
            n.alert(store, "book:x", "insert_book", f"Nemesis: timed out after {hour + 30}s")
        assert len(n.errors()) == 1
        assert store.alert("book:x")["count"] == 12

        n.resolve(store, "book:x", "Nemesis is now added")
        n.resolve(store, "book:x", "Nemesis is now added")  # nothing left to clear
        assert len(n.cleared()) == 1
        assert "12×" in n.cleared()[0]
        assert store.alert("book:x") is None


def test_a_different_error_on_the_same_target_is_posted_again(tmp_path):
    n = RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        n.alert(store, "book:x", "search", "Nemesis: 502 Bad Gateway")
        n.alert(store, "book:x", "search", "Nemesis: 503 Bad Gateway")  # numbers only
        n.alert(store, "book:x", "search", "Nemesis: Choose a role for author 213090")
        assert len(n.errors()) == 2


def test_after_two_lets_a_one_off_blip_pass_silently(tmp_path):
    n = RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        assert not n.alert(store, "watch:cycle", "watch", "Cycle failed: timeout", after=2)
        n.resolve(store, "watch:cycle", "the daemon's cycles are running again")
        assert n.sent == []

        n.alert(store, "watch:cycle", "watch", "Cycle failed: timeout", after=2)
        assert n.alert(store, "watch:cycle", "watch", "Cycle failed: timeout", after=2)
        n.alert(store, "watch:cycle", "watch", "Cycle failed: timeout", after=2)
        assert len(n.errors()) == 1


def test_resolving_a_review_item_forgets_its_alert(tmp_path):
    n = RecordingNotifier()
    with Store(tmp_path / "s.sqlite3") as store:
        n.alert(store, book_alert_key(URL), "insert_book", "Nemesis: boom")
        store.resolve_review(URL)
        assert store.open_alerts() == []


# -- sync_book ----------------------------------------------------------------


class FlakySearchClient(FakeClient):
    def __init__(self, failures: int):
        super().__init__([MATCH], existing_book_ids={100})
        self.failures = failures

    def search_books(self, query, per_page=10):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("Hardcover search timed out")
        return super().search_books(query, per_page)


def test_sync_book_search_errors_post_once_and_clear_when_it_recovers(tmp_path):
    n = RecordingNotifier()
    client = FlakySearchClient(failures=10)  # find_match searches more than once per book
    with Store(tmp_path / "s.sqlite3") as store:
        outcomes = []
        while client.failures:
            outcomes.append(sync_book(_book(), client, store, REF, n).outcome)
        assert set(outcomes) == {Outcome.ERROR}
        assert len(outcomes) >= 2
        assert len(n.errors()) == 1

        assert sync_book(_book(), client, store, REF, n).outcome == Outcome.SKIPPED_EXISTING
        assert len(n.cleared()) == 1
        assert store.open_alerts() == []


def test_one_failed_search_alone_posts_nothing(tmp_path):
    n = RecordingNotifier()
    client = FlakySearchClient(failures=1)
    with Store(tmp_path / "s.sqlite3") as store:
        assert sync_book(_book(), client, store, REF, n).outcome == Outcome.ERROR
        assert sync_book(_book(), client, store, REF, n).outcome == Outcome.SKIPPED_EXISTING
        assert n.sent == []


# -- reconcile ------------------------------------------------------------------


def test_reconcile_skips_books_the_feed_already_handled(tmp_path):
    client = FlakySearchClient(failures=0)
    client.searches = 0
    real_search = client.search_books

    def counting(query, per_page=10):
        client.searches += 1
        return real_search(query, per_page)

    client.search_books = counting
    client.editions_for_publisher = lambda publisher_id: []
    with Store(tmp_path / "s.sqlite3") as store:
        store.upsert_book(_book())
        store.mark_processed(URL, "error", detail="search: timed out")
        reconcile(client, store, REF, Notifier(), check_covers=False,
                  refresh_catalog=False, skip={URL})
        assert client.searches == 0
        assert store.processed_status(URL) == "error"


def test_standing_problems_do_not_repost_the_hourly_summary(tmp_path):
    n = RecordingNotifier()
    stray = HardcoverEdition(id=900, book_id=999, book_title="Not An SE Book",
                             book_slug="nope", title="Not An SE Book", reading_format_id=4,
                             contributions=[])
    with Store(tmp_path / "s.sqlite3") as store:
        for _ in range(3):
            client = ReconcileFake({}, existing_book_ids={999}, editions=[stray])
            summary = reconcile(client, store, REF, n, check_covers=False,
                                refresh_catalog=False)
            assert summary["mis_attributed"] == 1
        assert len(n.sent) == 1
        assert "newly found matching no SE book" in n.sent[0]

        # Once a human fixes it, it is forgotten; if it ever comes back, it is new again.
        reconcile(ReconcileFake({}, existing_book_ids=set(), editions=[]), store, REF, n,
                  check_covers=False, refresh_catalog=False)
        assert store.open_alerts("misattributed:") == []


# -- the watch cycle --------------------------------------------------------------


@pytest.fixture
def cycle(tmp_path, monkeypatch):
    """Run cli._watch_cycle against fakes; returns a runner and what it saw."""
    seen = {"skips": [], "fetch_error": RuntimeError("SE returned 503")}
    client = FakeClient([MATCH], existing_book_ids={100})
    settings = SimpleNamespace(
        require_token=lambda: "t", dry_run=False, state_db_path=tmp_path / "s.sqlite3",
        create_daily_limit=10, contract_check_interval=86400, audit_check_covers=False)
    monkeypatch.setattr(cli, "HardcoverClient", lambda token, dry_run=False: client)
    monkeypatch.setattr(cli, "resolve_ref_data", lambda c: REF)
    monkeypatch.setattr(cli, "check_contract", lambda *a, **kw: None)
    monkeypatch.setattr(cli.se, "fetch_new_releases",
                        lambda: [SimpleNamespace(se_url=URL, title="Nemesis at Raynham Parva")])

    def fetch_book(url):
        if seen["fetch_error"]:
            raise seen["fetch_error"]
        return _book()

    monkeypatch.setattr(cli.se, "fetch_book", fetch_book)
    monkeypatch.setattr(cli, "reconcile",
                        lambda *a, skip=frozenset(), **kw: seen["skips"].append(set(skip)))
    n = RecordingNotifier()

    def run():
        cli._watch_cycle(settings, n, run_audit=True)

    return SimpleNamespace(run=run, seen=seen, notifier=n, settings=settings)


def test_feed_failure_is_not_retried_by_the_sweep_and_posts_once(cycle):
    for _ in range(5):
        cycle.run()
    assert all(URL in skip for skip in cycle.seen["skips"])
    assert len(cycle.notifier.errors()) == 1

    cycle.seen["fetch_error"] = None  # SE is back; the book is already on Hardcover
    cycle.run()
    assert len(cycle.notifier.cleared()) == 1


def test_whole_cycle_failures_post_once_and_clear_on_the_next_good_cycle(cycle):
    for _ in range(4):
        cli._alert_cycle(cycle.settings, cycle.notifier, "watch:cycle",
                         "Cycle failed: Hardcover returned 500", after=2)
    assert len(cycle.notifier.errors()) == 1

    cycle.seen["fetch_error"] = None
    cycle.run()
    assert any("cycles are running again" in m for m in cycle.notifier.cleared())
