"""API contract canary: schema drift is reported once, and breaking drift pauses creates."""

import copy
import re

import pytest

from se_hardcover import canary
from se_hardcover.breaker import CreateBreaker
from se_hardcover.canary import MUTATIONS, check_contract, diff_contract, fetch_contract
from se_hardcover.state import Store
from tests.test_breaker import RecordingNotifier

DAY = 86400
SNAPSHOT = canary.load_snapshot()  # the real checked-in file


def _live(mutate=None):
    live = copy.deepcopy(SNAPSHOT)
    if mutate:
        mutate(live)
    return live


def _contrib(c):
    return c["types"]["ContributionInputType"]["fields"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    live = {"contract": _live()}
    calls = {"n": 0}

    def fake_fetch(client):
        calls["n"] += 1
        if isinstance(live["contract"], Exception):
            raise live["contract"]
        return live["contract"]

    monkeypatch.setattr(canary, "fetch_contract", fake_fetch)
    store = Store(tmp_path / "s.sqlite3")
    notifier = RecordingNotifier()
    yield live, calls, store, notifier, CreateBreaker(store, notifier)
    store.close()


def test_checked_in_snapshot_covers_every_mutation_we_send():
    assert set(SNAPSHOT["mutations"]) == set(MUTATIONS)
    assert "contributor_role_id" in _contrib(SNAPSHOT)


def test_tonights_change_would_have_been_reported(env):
    # Replay 2026-12-20: the snapshot predates contributor_role_id; the live API has it.
    live, _, store, notifier, breaker = env
    old = _live(lambda c: _contrib(c).pop("contributor_role_id"))
    changes = diff_contract(old, live["contract"])
    assert [str(c) for c in changes] == [
        "ContributionInputType.contributor_role_id: added `Int`"]
    assert not changes[0].breaking  # optional addition: alert, don't pause


def test_drift_alerts_once_per_schema_and_pauses_creates_only_if_breaking(env):
    live, _, store, notifier, breaker = env
    live["contract"] = _live(lambda c: _contrib(c).update(new_optional="String"))
    assert check_contract(None, store, notifier, breaker, now=1 * DAY)
    check_contract(None, store, notifier, breaker, now=3 * DAY)  # same schema: quiet
    assert len([m for m in notifier.sent if m.startswith("🧪")]) == 1
    assert store.breaker_state() is None

    live["contract"] = _live(lambda c: _contrib(c).pop("author_id"))
    changes = check_contract(None, store, notifier, breaker, now=5 * DAY)
    assert changes[0].breaking and "author_id" in str(changes[0])
    assert len([m for m in notifier.sent if m.startswith("🧪")]) == 2
    assert store.breaker_state() is not None
    assert len(notifier.trips()) == 1


@pytest.mark.parametrize("mutate, breaking", [
    (lambda c: _contrib(c).update(must_send="Int!"), True),        # new required input
    (lambda c: _contrib(c).update(author_id="String!"), True),     # retyped
    (lambda c: c["mutations"].pop("insert_image"), True),          # mutation gone
    (lambda c: c["mutations"]["insert_book"]["args"].update(x="Int"), False),
    (lambda c: c["types"]["EditionIdType"]["fields"].update(extra="Int"), False),
    (lambda c: c["types"]["ContributionPrimaryOverride"]["values"].pop(), True),
])
def test_what_counts_as_breaking(mutate, breaking):
    changes = diff_contract(SNAPSHOT, _live(mutate))
    assert len(changes) == 1 and changes[0].breaking is breaking


def test_runs_at_most_once_per_interval(env):
    _, calls, store, notifier, breaker = env
    assert check_contract(None, store, notifier, breaker, now=10 * DAY) == []
    assert check_contract(None, store, notifier, breaker, now=10 * DAY + 3600) is None
    assert calls["n"] == 1
    assert check_contract(None, store, notifier, breaker, now=11 * DAY) == []
    assert calls["n"] == 2
    assert check_contract(None, store, notifier, breaker, interval=0, now=20 * DAY) is None


def test_matching_again_clears_and_says_so(env):
    live, _, store, notifier, breaker = env
    live["contract"] = _live(lambda c: _contrib(c).update(new_optional="String"))
    check_contract(None, store, notifier, breaker, now=1 * DAY)
    live["contract"] = _live()  # e.g. the snapshot was refreshed and deployed
    check_contract(None, store, notifier, breaker, now=2 * DAY)
    assert "matches the contract snapshot again" in notifier.sent[-1]
    assert store.kv_get("contract_alerted") is None


def test_a_canary_that_keeps_failing_says_so_once(env):
    live, _, store, notifier, breaker = env
    live["contract"] = RuntimeError("introspection disabled")
    for day in (1, 2, 3):
        assert check_contract(None, store, notifier, breaker, now=day * DAY) is None
    assert notifier.sent == []
    for day in (4, 5, 6):
        check_contract(None, store, notifier, breaker, now=day * DAY)
    assert len(notifier.sent) == 1 and "failed for 3 days" in notifier.sent[0]
    assert store.breaker_state() is None


class IntrospectionClient:
    """Answers the canary's introspection queries from a tiny schema."""

    def __init__(self):
        nn = lambda t: {"kind": "NON_NULL", "name": None, "ofType": t}  # noqa: E731
        sc = lambda n: {"kind": "SCALAR", "name": n, "ofType": None}  # noqa: E731
        ref = lambda k, n: {"kind": k, "name": n, "ofType": None}  # noqa: E731
        self.types = {
            "mutation_root": {"fields": [
                {"name": "insert_image", "args": [{"name": "image",
                                                   "type": nn(ref("INPUT_OBJECT", "ImageInput"))}],
                 "type": ref("OBJECT", "ImageIdType")},
                {"name": "delete_everything", "args": [], "type": sc("Int")},
            ]},
            "ImageInput": {"kind": "INPUT_OBJECT", "inputFields": [
                {"name": "url", "type": nn(sc("String"))},
                {"name": "kind", "type": ref("ENUM", "ImageKind")}]},
            "ImageKind": {"kind": "ENUM", "enumValues": [{"name": "cover"}, {"name": "avatar"}]},
            "ImageIdType": {"kind": "OBJECT", "fields": [{"name": "id", "type": sc("Int")}]},
        }

    def execute(self, query, variables=None, **kw):
        if "__schema" in query:
            return {"__schema": {"mutationType": {"name": "mutation_root"}}}
        name = re.search(r'__type\(name: "(\w+)"\)', query).group(1)
        return {"__type": self.types.get(name)}


def test_fetch_contract_walks_inputs_and_returns():
    c = fetch_contract(IntrospectionClient())
    assert c["mutations"] == {"insert_image": {"args": {"image": "ImageInput!"},
                                               "returns": "ImageIdType"}}
    assert c["types"]["ImageInput"]["fields"] == {"url": "String!", "kind": "ImageKind"}
    assert c["types"]["ImageKind"]["values"] == ["avatar", "cover"]
    assert c["types"]["ImageIdType"]["fields"] == {"id": "Int"}
