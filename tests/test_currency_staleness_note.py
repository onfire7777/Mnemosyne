"""Staleness note for questions about the present, and the owner-scope hint for principal-less reads."""
from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Hit
from mnemosyne.pipeline import OWNER_SCOPE_READ_NOTE, currency_staleness_note, lean_retrieval_payload
from mnemosyne.policy import OperatingPolicy
from mnemosyne.sqlite_engine import SqliteEngine

USER = "owner-1"
NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)


@pytest.fixture(params=["local", "sqlite", "postgres"])
def engine(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "local":
        return LocalMemoryEngine(store_path=tmp_path / "store.json")
    if request.param == "sqlite":
        return SqliteEngine(tmp_path / "sqlite")
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    pytest.importorskip("psycopg")
    from mnemosyne.postgres_engine import PostgresEngine

    return PostgresEngine(dsn)


def _hit(**metadata: Any) -> Hit:
    return Hit(id="h", kind="evidence", tenant_id="t", branch="main", text="x", score=1.0, channel="dense",
               metadata=metadata)


def test_note_needs_a_word_bounded_currency_cue_and_an_old_newest_memory() -> None:
    old = _hit(created_at=(NOW - timedelta(days=45)).isoformat())
    fresh = _hit(created_at=(NOW - timedelta(days=2)).isoformat())
    note = currency_staleness_note("What is my current role?", [old], instant=NOW, stale_after_days=30)
    assert note == f"Newest supporting memory is dated {(NOW - timedelta(days=45)).date()}; verify before treating it as current."
    for cue in ("Is Bob still at Acme?", "latest release", "what do I use now", "these days I", "currently"):
        assert currency_staleness_note(cue, [old], instant=NOW, stale_after_days=30)
    # The newest supporting memory decides; one fresh hit clears it.
    assert currency_staleness_note("current role", [old, fresh], instant=NOW, stale_after_days=30) is None
    for query in ("do you know my name", "how does snowflake pricing work", "unknown", "concurrent writes"):
        assert currency_staleness_note(query, [old], instant=NOW, stale_after_days=30) is None
    assert currency_staleness_note("current role", [old], instant=NOW, stale_after_days=0) is None
    assert currency_staleness_note("current role", [_hit()], instant=NOW, stale_after_days=30) is None
    assert currency_staleness_note("current role", [], instant=NOW, stale_after_days=30) is None


def test_event_then_valid_time_date_a_memory_before_its_recorded_time() -> None:
    recorded = (NOW - timedelta(days=1)).isoformat()
    old_event = _hit(created_at=recorded, event_start=(NOW - timedelta(days=90)).isoformat())
    old_valid = _hit(created_at=recorded, valid_from=(NOW - timedelta(days=60)).isoformat())
    assert "dated " + str((NOW - timedelta(days=90)).date()) in currency_staleness_note(
        "current", [old_event], instant=NOW, stale_after_days=30)
    assert "dated " + str((NOW - timedelta(days=60)).date()) in currency_staleness_note(
        "current", [old_valid], instant=NOW, stale_after_days=30)


def test_policy_field_defaults_round_trips_and_is_bounded() -> None:
    assert OperatingPolicy().currency_stale_after_days == 30
    legacy = OperatingPolicy().to_dict()
    legacy.pop("currency_stale_after_days")
    assert OperatingPolicy.from_dict(legacy).currency_stale_after_days == 30
    assert OperatingPolicy.from_dict({"currency_stale_after_days": 0}).to_dict()["currency_stale_after_days"] == 0
    for bad in (-1, 1.5, True, "30"):
        with pytest.raises(ValueError):
            OperatingPolicy(currency_stale_after_days=bad)


def test_engines_add_only_the_note_to_a_stale_currency_answer(engine: Any) -> None:
    tenant = f"t-{uuid4()}"
    tools = MemoryTools(engine)
    tools.capture(tenant, USER, "user", "conversation", "My sister Ilromisa lives in Lisbon.")
    later = (datetime.now(UTC) + timedelta(days=60)).isoformat()
    query = "Where does my sister Ilromisa currently live?"

    def ask(days: int, **extra: Any) -> dict[str, Any]:
        engine.policy = replace(engine.policy, currency_stale_after_days=days)
        return tools.search(tenant, query, user_id=USER, evaluated_at=later, **extra)

    stale, off = ask(30), ask(0)
    assert stale["hits"] and not stale["abstained"]
    assert stale["uncertainty_note"].startswith("Newest supporting memory is dated ")
    assert stale["uncertainty_note"].endswith("; verify before treating it as current.")
    assert off["uncertainty_note"] is None
    # Advisory only: the same hits, order, confidence and verdict.
    assert [(h["kind"], h["id"]) for h in stale["hits"]] == [(h["kind"], h["id"]) for h in off["hits"]]
    assert (stale["confidence"], stale["abstained"]) == (off["confidence"], off["abstained"])
    # Lean responses carry it in the field they already have, and nothing else.
    lean = ask(30, lean=True)
    assert lean["uncertainty_note"] == stale["uncertainty_note"] and "explain" not in lean
    assert set(lean) == set(lean_retrieval_payload(off))
    # A fresh memory is not stale.
    engine.policy = replace(engine.policy, currency_stale_after_days=30)
    assert tools.search(tenant, query, user_id=USER)["uncertainty_note"] is None


def test_principal_less_reads_say_owner_scoped_memories_are_hidden(engine: Any) -> None:
    tenant = f"t-{uuid4()}"
    tools = MemoryTools(engine)
    tools.capture(tenant, USER, "user", "conversation", "My sister Ilromisa lives in Lisbon.")
    anonymous = tools.search(tenant, "Where does Ilromisa live?")
    assert anonymous["hits"] == [] and anonymous["explain"]["access_note"] == OWNER_SCOPE_READ_NOTE
    owner = tools.search(tenant, "Where does Ilromisa live?", user_id=USER)
    assert owner["hits"] and "access_note" not in owner["explain"]
    # Keyed on the request, not the store: an empty tenant says the same, so it reveals nothing.
    empty = tools.search(f"t-{uuid4()}", "Where does Ilromisa live?")
    assert empty["explain"]["access_note"] == OWNER_SCOPE_READ_NOTE
    assert "access_note" not in tools.search(tenant, "Where does Ilromisa live?", lean=True)
