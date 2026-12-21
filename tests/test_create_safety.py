"""Regression tests for the 2026-12-20 incident.

Hardcover started rejecting author credits without a structured role. The
create-new-book pipeline failed *after* insert_book had committed, the item was
recorded as a plain "error", and every hourly cycle (feed + coverage sweep)
retried it — creating 12 orphan books before the daemon was stopped.
"""

from se_hardcover.audit import auto_fix_discrepancies
from se_hardcover.hardcover import HardcoverClient, se_contributions_to_dto
from se_hardcover.models import Contributor, Discrepancy, HardcoverBookMatch, SeBook
from se_hardcover.notify import Notifier
from se_hardcover.state import Store
from se_hardcover.sync import Outcome, RefData, sync_book
from tests.test_sync import FakeClient

REF = RefData(publisher_id=42, ebook_format_id=4, english_language_id=1)
URL = "https://standardebooks.org/ebooks/j-j-connington/nemesis-at-raynham-parva"
NO_MATCH = [HardcoverBookMatch(id=1, title="A Completely Different Book", slug="x",
                               author_names=["Someone Else"])]


def _nemesis() -> SeBook:
    return SeBook(
        se_url=URL, repo="j-j-connington_nemesis-at-raynham-parva",
        title="Nemesis at Raynham Parva",
        contributors=[Contributor(name="J. J. Connington", role="aut"),
                      Contributor(name="Anonymous", role="ill")],
        release_date="2026-12-20", cover_url="https://se/cover.jpg")


class CountingClient(FakeClient):
    def __init__(self, *a, fail_authors=False, **kw):
        super().__init__(*a, **kw)
        self.books_created = 0
        self.fail_authors = fail_authors

    def insert_book_with_edition(self, dto):
        self.books_created += 1
        return super().insert_book_with_edition(dto)

    def update_edition(self, edition_id, dto):
        if self.fail_authors and "contributions" in dto:
            raise RuntimeError("update_edition: ['some new Hardcover validation']")
        return super().update_edition(edition_id, dto)


def test_every_credit_carries_a_structured_role():
    contributors = [Contributor("A Writer", role="aut"), Contributor("A Translator", role="trl"),
                    Contributor("An Artist", role="ill"), Contributor("An Editor", role="edt")]
    dto = se_contributions_to_dto(contributors, lambda name: 5)
    assert [(c["contributor_role_id"], c["contribution"]) for c in dto] == [
        (1, "Author"), (64, "Translator"), (70, "Illustrator"), (34, "Editor")]


def test_anonymous_illustrator_is_not_credited_but_anonymous_author_is():
    dto = se_contributions_to_dto(
        [Contributor("Anonymous", role="aut"), Contributor("Anonymous", role="ill")],
        lambda name: 213090)
    assert dto == [{"author_id": 213090, "contribution": "Author", "contributor_role_id": 1}]


def test_tonights_book_now_creates_cleanly(tmp_path):
    client = CountingClient(NO_MATCH)
    with Store(tmp_path / "s.sqlite3") as store:
        result = sync_book(_nemesis(), client, store, REF, Notifier())
        assert result.outcome == Outcome.CREATED
        contribs = client.edition_contributions(result.edition_id)
        assert [c["contributor_role_id"] for c in contribs] == [1]


def test_failure_after_create_records_the_book_and_never_recreates(tmp_path):
    client = CountingClient(NO_MATCH, fail_authors=True)
    with Store(tmp_path / "s.sqlite3") as store:
        store.upsert_book(_nemesis())
        first = sync_book(_nemesis(), client, store, REF, Notifier())
        assert first.outcome == Outcome.CREATED
        assert first.book_id and first.edition_id
        row = store.processed_row(URL)
        assert row["status"] == "added" and "INCOMPLETE" in row["detail"]
        # The next hourly cycles (feed + coverage) must not create again.
        for _ in range(3):
            sync_book(_nemesis(), client, store, REF, Notifier())
        assert client.books_created == 1


def test_previously_failed_create_goes_to_review_not_retry(tmp_path):
    # A row left by the old code (or a timeout with no ids) must not be retried
    # automatically: the create may already exist on Hardcover.
    client = CountingClient(NO_MATCH)
    with Store(tmp_path / "s.sqlite3") as store:
        store.upsert_book(_nemesis())
        store.mark_processed(URL, "error", detail="insert_book: update_edition: [...]")
        result = sync_book(_nemesis(), client, store, REF, Notifier())
        assert result.outcome == Outcome.QUEUED
        assert client.books_created == 0
        assert [r["se_url"] for r in store.pending_reviews()] == [URL]


def test_search_errors_still_retry(tmp_path):
    # Only failed *creates* are parked; a failed search wrote nothing, so retry it.
    client = CountingClient(NO_MATCH)
    with Store(tmp_path / "s.sqlite3") as store:
        store.mark_processed(URL, "error", detail="search: timeout")
        result = sync_book(_nemesis(), client, store, REF, Notifier())
        assert result.outcome == Outcome.CREATED


def test_merged_editions_are_excluded_from_the_audit(monkeypatch):
    client = HardcoverClient("x", min_interval=0)
    rows = [{"id": 1, "book_id": 10, "state": "normalized"},
            {"id": 2, "book_id": 10, "state": "duplicate"},
            {"id": 3, "book_id": 11, "state": "awaiting_data"}]
    monkeypatch.setattr(client, "execute", lambda *a, **k: {"editions": rows})
    assert [e.id for e in client.editions_for_publisher(42)] == [1, 3]


def test_cover_counted_only_when_it_persists():
    class NeverPersists(FakeClient):
        def edition_fields(self, edition_id):
            return {}

    client = NeverPersists([])
    disc = Discrepancy(9, "u", URL, "cover", "no cover", "(none)",
                       "https://se/cover.jpg", "insert_image")
    result = auto_fix_discrepancies(client, [disc])
    assert result["covers_fixed"] == 0 and result["errors"] == 1
