"""Focused regressions for the experience-runtime improvement batch."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.models import Evidence
from mnemosyne.policy import OperatingPolicy
from mnemosyne.sqlite_engine import SqliteEngine


def _engine(tmp_path, backend, **policy):
    policy = OperatingPolicy(**policy)
    if backend == "sqlite":
        return SqliteEngine(tmp_path / "memory", policy=policy)
    return LocalMemoryEngine(policy=policy)


def _note(engine, content):
    return engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="note",
        content=content, trust_tier=0, access_policy={"tenant": "t"},
    ))


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_past_questions_do_not_crowd_the_answer_out_of_prepared_context(tmp_path, backend):
    engine = _engine(tmp_path, backend)
    engine.policy.learning_modes["exploration"] = "off"
    runtime = LearningRuntime(engine)
    answer = _note(engine, "The project release checklist is stored in docs/release/checklist.md.")
    for topic in ("deploy runbook", "billing export", "design review", "oncall rota"):
        _note(engine, f"The {topic} notes live in the team wiki.")
    wordings = [
        "Where is the project release checklist stored?",
        "Which folder holds the project release checklist?",
        "Can you remind me where the release checklist for the project lives?",
        "Where do we keep the project release checklist?",
        "What is the location of the project release checklist?",
    ]
    delivered = []
    for i in range(30):
        query = wordings[i % len(wordings)]
        ctx = runtime.prepare_context("t", "u", f"chat-{i}", query)
        delivered.append(
            answer in {hit["id"] for hit in ctx["hits"]} and "docs/release/checklist.md" in ctx["_context_text"]
        )
        runtime.observe_turn("t", "u", f"chat-{i}", query, "", receipt_ids=[ctx["receipt_id"]])

    assert all(delivered[15:])
    history = runtime.prepare_context("t", "u", "later", "What did I ask about the project release checklist?")
    assert any(hit["text"] in wordings for hit in history["hits"])
    # Ordinary search keeps its existing behaviour: one echo stays retrievable.
    plain = engine.retrieve(wordings[0], tenant_id="t", record_access=False,
                            filt={"user_id": "u", "principal": "u"})
    assert any(hit.text in wordings for hit in plain.hits)
