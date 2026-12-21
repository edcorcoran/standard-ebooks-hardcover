"""API contract canary: notice Hardcover schema changes before a write fails.

Hardcover's API is beta and changes without notice. On 2026-12-20 credits gained
a ``contributor_role_id`` and writes without it started failing *after* a book
had been created (docs/2026-12-21-orphan-books-incident.md). This module
introspects the mutations we call, every input type they take (recursively),
and the fields of what they return. It compares that with the checked-in
snapshot ``api_contract.json``.

- Any difference is posted to Discord once per distinct live schema.
- A *breaking* difference (something removed or retyped, or a new required
  field) also trips the create circuit breaker: creating books under a contract
  we haven't reviewed is how orphans happen.
- After reviewing a change, refresh the snapshot with
  ``se-hardcover contract --write-snapshot`` and commit it.

Limits: this sees the schema only. A new server-side rule on a field that
already exists (like "a new credit needs a role", where the field was optional)
is invisible to introspection; the create guards and the breaker cover those.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .breaker import CreateBreaker
from .hardcover import HardcoverClient
from .notify import Notifier
from .state import Store

logger = logging.getLogger(__name__)

SNAPSHOT_PATH = Path(__file__).with_name("api_contract.json")

# The mutations this project sends (see hardcover.py).
MUTATIONS = ("insert_book", "insert_edition", "update_edition", "insert_image", "insert_author")

# If introspection itself keeps failing this long, say so once: a canary that
# silently stopped checking is worse than none.
FAILING_ALERT_AFTER = 3 * 86400

_TYPE_REF = "kind name ofType { kind name ofType { kind name ofType { kind name } } }"


@dataclass
class Change:
    where: str
    before: str | None
    after: str | None
    breaking: bool

    def __str__(self) -> str:
        if self.before is None:
            what = f"added `{self.after}`"
        elif self.after is None:
            what = f"removed (was `{self.before}`)"
        else:
            what = f"`{self.before}` → `{self.after}`"
        return f"{'BREAKING ' if self.breaking else ''}{self.where}: {what}"


# -- reading the live schema ------------------------------------------------


def _show(t: dict) -> str:
    if t["kind"] == "NON_NULL":
        return _show(t["ofType"]) + "!"
    if t["kind"] == "LIST":
        return "[" + _show(t["ofType"]) + "]"
    return t["name"]


def _base(t: dict) -> dict:
    while t.get("ofType"):
        t = t["ofType"]
    return t


def fetch_contract(client: HardcoverClient) -> dict[str, Any]:
    """The live contract, in the same shape as the snapshot file."""
    root = client.execute("{ __schema { mutationType { name } } }")["__schema"]["mutationType"]
    fields = client.execute(
        f'{{ __type(name: "{root["name"]}") {{ fields {{ name '
        f"args {{ name type {{ {_TYPE_REF} }} }} type {{ {_TYPE_REF} }} }} }} }}"
    )["__type"]["fields"]
    by_name = {f["name"]: f for f in fields}

    mutations: dict[str, Any] = {}
    types: dict[str, Any] = {}
    queue: list[str] = []
    for name in MUTATIONS:
        f = by_name.get(name)
        if f is None:
            continue  # absent from the live schema; the diff reports it
        mutations[name] = {
            "args": {a["name"]: _show(a["type"]) for a in f["args"]},
            "returns": _show(f["type"]),
        }
        queue += [_base(a["type"])["name"] for a in f["args"]] + [_base(f["type"])["name"]]

    while queue:
        name = queue.pop()
        if name in types:
            continue
        t = client.execute(
            f'{{ __type(name: "{name}") {{ kind enumValues {{ name }} '
            f"inputFields {{ name type {{ {_TYPE_REF} }} }} "
            f"fields {{ name type {{ {_TYPE_REF} }} }} }} }}"
        )["__type"]
        if t is None:
            types[name] = None
        elif t["kind"] == "INPUT_OBJECT":
            types[name] = {"kind": "INPUT_OBJECT",
                           "fields": {f["name"]: _show(f["type"]) for f in t["inputFields"]}}
            queue += [_base(f["type"])["name"] for f in t["inputFields"]
                      if _base(f["type"])["kind"] in ("INPUT_OBJECT", "ENUM")]
        elif t["kind"] == "ENUM":
            types[name] = {"kind": "ENUM", "values": sorted(v["name"] for v in t["enumValues"])}
        elif t["kind"] == "OBJECT":
            # What a mutation returns: its own fields only. Nested objects (the
            # whole editions table) would make every unrelated change noise.
            types[name] = {"kind": "OBJECT",
                           "fields": {f["name"]: _show(f["type"]) for f in t["fields"]}}
        # scalars need no entry
    return {"mutations": mutations, "types": dict(sorted(types.items()))}


def load_snapshot(path: Path = SNAPSHOT_PATH) -> dict[str, Any]:
    if not path.exists():  # first run: everything live shows up as an addition
        return {"mutations": {}, "types": {}}
    return json.loads(path.read_text())


def write_snapshot(contract: dict[str, Any], path: Path = SNAPSHOT_PATH) -> None:
    path.write_text(json.dumps(contract, indent=2, sort_keys=True) + "\n")


def fingerprint(contract: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest()[:16]


# -- comparing --------------------------------------------------------------


def _diff_fields(where: str, old: dict, new: dict, *, input_side: bool) -> list[Change]:
    changes = []
    for name in sorted(old.keys() | new.keys()):
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        if before is None:
            # A new optional input field or a new output field doesn't break what
            # we send or read; a new *required* input field does.
            breaking = input_side and after.endswith("!")
        else:
            breaking = True
        changes.append(Change(f"{where}.{name}", before, after, breaking))
    return changes


def diff_contract(expected: dict[str, Any], live: dict[str, Any]) -> list[Change]:
    """Differences between the snapshot and the live schema, breaking ones first."""
    changes: list[Change] = []
    for name in sorted(expected["mutations"].keys() | live["mutations"].keys()):
        old, new = expected["mutations"].get(name), live["mutations"].get(name)
        if old is None or new is None:
            changes.append(Change(f"mutation {name}", old and "present", new and "present",
                                  breaking=new is None))
            continue
        changes += _diff_fields(f"mutation {name}", old["args"], new["args"], input_side=True)
        if old["returns"] != new["returns"]:
            changes.append(Change(f"mutation {name} returns", old["returns"], new["returns"], True))

    for name in sorted(expected["types"].keys() | live["types"].keys()):
        old, new = expected["types"].get(name), live["types"].get(name)
        if old == new:
            continue
        if old is None or new is None or old["kind"] != new["kind"]:
            changes.append(Change(f"type {name}", old and old["kind"], new and new["kind"],
                                  breaking=old is not None))
        elif old["kind"] == "ENUM":
            for v in sorted(set(old["values"]) ^ set(new["values"])):
                gone = v in old["values"]
                changes.append(Change(f"enum {name}", v if gone else None,
                                      None if gone else v, breaking=gone))
        else:
            changes += _diff_fields(name, old["fields"], new["fields"],
                                    input_side=old["kind"] == "INPUT_OBJECT")
    return sorted(changes, key=lambda c: not c.breaking)


# -- the daemon's check -----------------------------------------------------


def check_contract(
    client: HardcoverClient,
    store: Store,
    notifier: Notifier,
    breaker: CreateBreaker,
    *,
    interval: int = 86400,
    now: float | None = None,
) -> list[Change] | None:
    """Run the canary if it's due. Returns the changes found, or None if skipped/failed."""
    now = time.time() if now is None else now
    last = float(store.kv_get("contract_checked_at") or 0)
    if interval <= 0 or now - last < interval:
        return None
    try:
        live = fetch_contract(client)
    except Exception as exc:  # never break the cycle; but don't fail silently forever
        logger.warning("API contract check failed: %s", exc)
        since = float(store.kv_get("contract_failing_since") or now)
        store.kv_set("contract_failing_since", str(since))
        if now - since >= FAILING_ALERT_AFTER and not store.kv_get("contract_failing_alerted"):
            notifier.send(f"⚠️ The Hardcover API contract check has failed for "
                          f"{(now - since) / 86400:.0f} days: {exc}")
            store.kv_set("contract_failing_alerted", "1")
        return None
    store.kv_delete("contract_failing_since")
    store.kv_delete("contract_failing_alerted")
    store.kv_set("contract_checked_at", str(now))

    changes = diff_contract(load_snapshot(), live)
    alerted = store.kv_get("contract_alerted")
    if not changes:
        if alerted:
            store.kv_delete("contract_alerted")
            notifier.send("✅ Hardcover's API matches the contract snapshot again.")
        return changes
    fp = fingerprint(live)
    if alerted == fp:
        return changes  # this exact schema was already reported
    store.kv_set("contract_alerted", fp)

    breaking = [c for c in changes if c.breaking]
    lines = [f"🧪 **Hardcover API changed** ({len(changes)} difference(s) from the snapshot, "
             f"{len(breaking)} breaking):"]
    lines += [f"• {c}" for c in changes[:15]]
    if len(changes) > 15:
        lines.append(f"• …and {len(changes) - 15} more (`se-hardcover contract`)")
    lines.append("Review the change, update the code if needed, then "
                 "`se-hardcover contract --write-snapshot` and commit.")
    notifier.send("\n".join(lines))
    logger.warning("API contract changed: %s", "; ".join(map(str, changes)))
    if breaking:
        breaker.trip(f"Hardcover's API changed in a breaking way ({breaking[0]})")
    return changes
