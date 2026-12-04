"""Wave-3 profile and knowledge-page regressions."""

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


@pytest.mark.parametrize(("text", "expected"), [
    ("Never use emojis.", "global"),
    ("I prefer tabs.", "global"),
    ("Always run the linter before pushing.", "global"),
    ("From now on, answer in British English.", "global"),
    ("Use uv instead of pip from now on.", "global"),
    ("My preference is pnpm over npm.", "global"),
    ("I'd rather you ran the tests before committing.", "global"),
    ("Always include:\n- the failing test name\n- the exact command", "global"),
    ("I love this, thanks!", None),
    ("I hate that this keeps breaking.", None),
    ("I like how you structured the report.", None),
    ("Always include:", None),
    ("Please keep answers short.", "session"),
])
def test_learned_profile_preferences_need_a_standing_statement(engine, text, expected):
    tools = MemoryTools(engine)
    tools.observe_turn("t", "u", "s1", text, "ok", source_trust_tier=0)
    tools._refresh_user_model()
    entries = [e for e in tools.user_model.entries.values() if e.status == "active"]
    if expected is None:
        assert entries == []
        return
    assert len(entries) == 1
    assert ("session" if entries[0].scope.get("session_id") else "global") == expected
    if text.startswith("Always include:"):
        assert entries[0].statement == "Always include: the failing test name; the exact command"


def test_ordinary_turns_do_not_decay_stated_preferences():
    tools = MemoryTools(LocalMemoryEngine())

    def confidences():
        tools._refresh_user_model()
        return {e.statement: e.confidence for e in tools.user_model.entries.values()
                if e.status == "active"}

    for index, text in enumerate([
        "I prefer short answers.", "I prefer dark mode in the editor.",
        "Can you write longer answers for the design doc section?",
        "The light mode screenshot looks broken.",
        "From now on, answer in American English.",
    ]):
        tools.observe_turn("t", "u", f"s{index}", text, "ok", source_trust_tier=0)
    values = confidences()
    assert values["I prefer short answers."] == values["I prefer dark mode in the editor."] == 0.9

    tools.observe_turn("t", "u", "s9", "I prefer detailed answers.", "ok", source_trust_tier=0)
    assert confidences()["I prefer short answers."] < 0.9


def _preference_rows(engine, statement):
    return [row for row in engine.export_tenant("t")["preferences"] if row["statement"] == statement]


def _search_kinds(tools, query):
    return {hit.get("kind") for hit in tools.search("t", query, user_id="u")["hits"]}


def test_preference_reaches_profile_and_profile_closes_its_twin(engine):
    tools = MemoryTools(engine)
    result = tools.preference("t", "u", "format", "Prefers tables for comparisons.", explicit=True)
    assert result["id"] and result["profile_id"]
    relevant = tools.profile_get_relevant("t", "u")
    assert "Prefers tables for comparisons." in str(relevant)

    tools.observe_turn("t", "u", "s1", "Never use emojis in commit messages.", "ok", source_trust_tier=0)
    tools._refresh_user_model()
    entry = next(e for e in tools.user_model.entries.values()
                 if e.statement == "Never use emojis in commit messages.")
    retired = tools.profile_retire("t", "u", entry.id)
    assert retired["preference_ids"]
    [row] = _preference_rows(engine, "Never use emojis in commit messages.")
    assert row["status"] == "retracted" and row["valid_to"]
    assert "preference" not in _search_kinds(tools, "emojis commit messages")

    corrected = tools.profile_correct("t", "u", result["profile_id"], "Prefers bullet lists for comparisons.")
    assert corrected["preference_ids"] == [result["id"]]
    assert [r["status"] for r in _preference_rows(engine, "Prefers tables for comparisons.")] == ["superseded"]
    [new_row] = _preference_rows(engine, "Prefers bullet lists for comparisons.")
    assert new_row["status"] == "active"
    active = [r for r in engine.export_tenant("t")["preferences"]
              if r["status"] == "active" and "comparisons" in r["statement"]]
    assert active == [new_row]
