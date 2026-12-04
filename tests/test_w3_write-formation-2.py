"""Regression tests for the wave-3 write-formation-2 batch."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import direct_user_clauses, project_direct_user_memory
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "memory")
    yield store
    store.close()


def source(engine, content, **kwargs):
    return engine.append_evidence(Evidence(
        tenant_id="t", user_id="alice", actor=kwargs.pop("actor", "user"),
        source_type=kwargs.pop("source_type", "chat"), content=content,
        trust_tier=kwargs.pop("trust_tier", 1),
        access_policy={"tenant": "t", "allow_principals": ["alice"]}, **kwargs,
    ))


def active(engine, predicate):
    return {row["object"] for row in engine.export_tenant("t")["assertions"]
            if row["predicate"] == predicate and row["status"] == "active"}


PASTED = [
    "Here is the candidate cover letter, summarize it:\n\nDear hiring manager,\n"
    "I work at Globex as a data engineer. I live in Austin.\nBest, Lee",
    "Can you draft a reply to this email from Sam:\nHi there, I live in Denver and I work at Initech.",
    "Fix the grammar in this sentence - I has a dog named Max and I lives in Rome",
    "Write a bio for my friend Tom in first person: I am a chef and I live in Lyon.",
    "Translate this to French:\nI live in Berlin.",
    "Dear Ana,\nI live in Oslo now.\n\nThanks, Bo\n\nCan you proofread this?",
    "I need you to translate this: I live in Berlin.",
    "Proofread my essay below.\n\nI grew up in Kyiv. I live in Lisbon now.",
]


@pytest.mark.parametrize("text", PASTED)
def test_pasted_first_person_text_never_replaces_owner_facts(engine, text):
    assert direct_user_clauses(text) == []
    project_direct_user_memory(engine, "t", source(engine, "I live in Paris and I work at Acme."))
    project_direct_user_memory(engine, "t", source(engine, text))
    assert active(engine, "residence") == {"Paris"}
    assert active(engine, "work_at") == {"Acme"}


@pytest.mark.parametrize("text", [
    "Quick update:\nI moved to Berlin.", "My setup:\nI use Neovim.", "I write Python daily: mostly data work.",
    "I work at Acme - I live in Paris.",
])
def test_own_statements_with_headers_still_form(text):
    assert direct_user_clauses(text)


def test_third_person_owner_note_supersedes_and_keeps_original_quote(engine):
    project_direct_user_memory(engine, "t", source(engine, "I live in Paris."))
    project_direct_user_memory(engine, "t", source(engine, "User moved to Berlin."))
    assert active(engine, "residence") == {"Berlin"}
    row = next(row for row in engine.export_tenant("t")["assertions"]
               if row["predicate"] == "residence" and row["status"] == "active")
    assert row["calibration"]["source_quote"] == "User moved to Berlin."
    assert row["calibration"]["normalized_from"] == "third_person_owner_note"


@pytest.mark.parametrize("text,predicate", [
    ("The user prefers concise answers.", "prefer"),
    ("User's favorite color is blue.", "favorite_color"),
    ("Fact: the user works at Google.", "work_at"),
])
def test_third_person_owner_note_forms_facts(engine, text, predicate):
    project_direct_user_memory(engine, "t", source(engine, text))
    assert active(engine, predicate)


@pytest.mark.parametrize("text,kwargs", [
    ("Sam lives in Denver.", {}),
    ("Users are admins.", {}),
    ("The user is an admin and the toggle is broken.", {}),
    ("User lives in Berlin.", {"source_type": "learning_turn"}),
    ("User lives in Berlin.", {"actor": "assistant"}),
])
def test_third_person_notes_outside_the_gate_form_nothing(engine, text, kwargs):
    result = project_direct_user_memory(engine, "t", source(engine, text, **kwargs))
    assert result["assertion_ids"] == []


@pytest.mark.parametrize("text,scope", [
    ("stop asking me before running read-only commands", "durable"),
    ("Stop adding emojis to commit messages.", "durable"),
    ("I'd rather you commit only when I ask.", "durable"),
    ("I would rather use tabs.", "durable"),
    ("From now on use uv for python", "durable"),
    ("Never use tabs.", "durable"),
    ("Keep your replies short.", "session"),
    ("keep your answers short and skip the emojis", "session"),
    ("Stop the dev server and restart it.", None),
    ("Keep the button blue.", None),
    ("Stop using the cached build, it is stale.", None),
    ("I'd rather not talk about it.", None),
    ("If I would rather use tabs, tell me.", None),
    ("Keep the migrations folder untouched for this task.", None),
])
def test_natural_preference_phrasings_reach_the_profile(text, scope):
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(engine=LocalMemoryEngine())
    tools.observe_turn("t", "alice", "s1", text, "OK.")
    entries = tools.profile_context("t", "alice", {"session_id": "s1"})["authoritative"]
    assert [entry["statement"] for entry in entries] == ([text] if scope else [])
    if scope:
        assert ("session_id" in entries[0]["scope"]) == (scope == "session")


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_third_session_copy_of_a_long_template_is_host_generated(kind, tmp_path):
    from mnemosyne.mcp_tools import MemoryTools

    store = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "memory")
    tools = MemoryTools(engine=store)
    template = "Suggest the next message the user is likely to send in this conversation. " * 4
    for index in range(3):
        tools.observe_turn("t", "alice", f"s{index}", f"{template}\nI work at Corp{index}.", "OK.")
    turns = sorted((ev for ev in store.export_tenant("t")["evidence"] if ev["actor"] == "user"),
                   key=lambda ev: ev["session_id"])
    assert [ev["metadata"].get("memory_role") for ev in turns] == [None, None, "host_generated"]
    assert turns[2]["metadata"]["reality_class"] == "externally_suggested"
    assert {row["object"] for row in store.export_tenant("t")["assertions"] if row["predicate"] == "work_at"} \
        == {"Corp0", "Corp1"}
    store.close()
