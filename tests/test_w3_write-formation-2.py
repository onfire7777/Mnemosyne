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
