"""Sweep: explicit preference reversals supersede, and erasure restores."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = (LocalMemoryEngine() if request.param == "local"
             else SqliteEngine(tmp_path / "memory"))
    yield store
    store.close()


def _entries(tools, statement):
    tools._refresh_user_model()
    return [e for e in tools.user_model.entries.values() if e.statement == statement]


def _twin_status(engine, statement):
    return {row["status"] for row in engine.export_tenant("t")["preferences"] if row["statement"] == statement}


@pytest.mark.parametrize(("old", "new"), [
    ("Always use tabs for indentation.", "Never use tabs for indentation."),
    ("I prefer pytest for tests.", "I switched from pytest to unittest for tests."),
])
def test_explicit_reversal_supersedes_and_erasing_it_restores(engine, old, new):
    tools = MemoryTools(engine)
    tools.observe_turn("t", "u", "s1", old, "ok", source_trust_tier=0)
    tools.observe_turn("t", "u", "s2", new, "ok", source_trust_tier=0)
    [before] = _entries(tools, old)
    [after] = _entries(tools, new)
    assert (before.status, after.status) == ("superseded", "active")
    assert before.valid_to == after.valid_from
    assert _twin_status(engine, old) == {"superseded"}
    assert _twin_status(engine, new) == {"active"}

    tools.forget("t", after.source_evidence_cids[0])
    [before] = _entries(tools, old)
    assert (before.status, before.valid_to, before.confidence) == ("active", None, 0.9)
    assert _twin_status(engine, old) == {"active"}


@pytest.mark.parametrize(("old", "new"), [
    ("I prefer vim.", "I switched from neovim to emacs."),  # names a different value
    ("Always use tabs.", "Never use tabs in markdown files."),  # narrower than the old entry
    ("I prefer short answers.", "I prefer detailed answers."),  # a lexical value shift only decays
])
def test_non_reversals_leave_the_old_entry_active(old, new):
    tools = MemoryTools(LocalMemoryEngine())
    tools.observe_turn("t", "u", "s1", old, "ok", source_trust_tier=0)
    tools.observe_turn("t", "u", "s2", new, "ok", source_trust_tier=0)
    assert [e.status for e in _entries(tools, old)] == ["active"]


def test_correcting_by_reversal_keeps_one_active_twin(engine):
    tools = MemoryTools(engine)
    first = tools.preference("t", "u", "format", "Always use tabs for indentation.", explicit=True)
    result = tools.profile_correct("t", "u", first["profile_id"], "Never use tabs for indentation.")
    assert result["superseded"] and first["id"] in result["preference_ids"]
    assert _twin_status(engine, "Always use tabs for indentation.") == {"superseded"}
    assert _twin_status(engine, "Never use tabs for indentation.") == {"active"}


def test_postgres_retire_closes_an_unlinked_legacy_twin():
    import os
    import uuid

    pytest.importorskip("psycopg")
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    from mnemosyne.models import Preference
    from mnemosyne.postgres_engine import PostgresEngine

    engine = PostgresEngine(dsn)
    tools = MemoryTools(engine)
    tenant, user = f"t-{uuid.uuid4()}", f"u-{uuid.uuid4()}"
    legacy = engine.add_preference(Preference(tenant_id=tenant, user_id=user, category="format",
                                              statement="Prefers tables.", explicit=True))
    assert tools._active_preference_ids(tenant, user, " prefers TABLES. ") == [legacy]
    entry = tools.profile_add(tenant, user, kind="explicit_preference", statement="Prefers tables.")
    assert tools.profile_retire(tenant, user, entry["id"])["preference_ids"] == [legacy]
    assert tools._active_preference_ids(tenant, user, "Prefers tables.") == []


@pytest.mark.parametrize(("old", "new"), [
    ("Avoid pip", "Use uv instead of pip"),  # leaves a value the old entry already rejected
    ("Never use unittest", "Use pytest over unittest"),
    ("Keep it short", "Use bullet lists instead of it"),  # a pronoun names no value
])
def test_naming_a_value_is_not_a_reversal_when_the_old_entry_agrees(old, new):
    from mnemosyne.user_model import UserMemoryKind, UserModelEntry, detect_preference_drift

    def entry(statement):
        return UserModelEntry(tenant_id="t", user_id="u", kind=UserMemoryKind.EXPLICIT_PREFERENCE, statement=statement)

    prior = entry(old)
    detect_preference_drift([prior], new, supersede_by=entry(new))
    assert prior.status == "active"
