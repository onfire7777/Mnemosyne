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


@pytest.mark.parametrize("opt_in", [False, True])
def test_item_withholding_is_opt_in_even_after_memory_use_telemetry(opt_in):
    engine = LocalMemoryEngine()
    engine.policy.learning_withhold_enabled = opt_in
    runtime = LearningRuntime(engine)
    facts = [_note(engine, f"Launch checklist step {name}: confirm the {name} sign-off.")
             for name in ("legal", "security", "billing", "support", "design", "infra")]
    query = "What are the launch checklist sign-off steps?"
    first = runtime.prepare_context("t", "u", "s0", query)
    observed = runtime.observe_turn("t", "u", "s0", query, "ok", receipt_ids=[first["receipt_id"]])
    # A host reported memory use once; this used to switch withholding on tenant-wide.
    runtime.writer.apply("t", "test_cite", lambda s: s["episodes"][observed["episode_id"]].update(
        cited_cids=[facts[0]]))

    propensities, complete = [], 0
    for i in range(40):
        ctx = runtime.prepare_context("t", "u", f"s{i + 1}", query)
        complete += set(facts) <= {hit["id"] for hit in ctx["hits"]}
        receipt = runtime.writer.read("t")["receipts"][ctx["receipt_id"]]
        propensities.append([row["propensity"] for row in receipt["selection_exposures"]
                             if row["kind"] == "item" and row["item_id"] in facts])
    if opt_in:
        assert all(row[:2] == [1.0, 1.0] for row in propensities)
        assert any(value == 0.9 for row in propensities for value in row)
        assert complete < 40
    else:
        assert complete == 40
        assert all(value == 1.0 for row in propensities for value in row)


def test_withhold_flag_is_a_validated_policy_field():
    assert OperatingPolicy.from_dict({"learning_withhold_enabled": True}).learning_withhold_enabled is True
    assert OperatingPolicy.from_dict(OperatingPolicy().to_dict()).learning_withhold_enabled is False
    with pytest.raises(ValueError):
        OperatingPolicy.from_dict({"learning_withhold_enabled": "yes"})
