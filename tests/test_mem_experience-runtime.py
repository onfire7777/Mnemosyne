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


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_assistant_reply_is_recallable_and_paired_with_its_question(tmp_path, backend):
    engine = _engine(tmp_path, backend)
    runtime = LearningRuntime(engine)
    question = "Why does the nightly backup job keep failing every night?"
    reply = "Root cause: the rsync cron entry points at /mnt/vault which was renamed to /mnt/archive."
    runtime.observe_turn("t", "u", "s1", question, reply)
    for i in range(8):
        runtime.observe_turn("t", "u", f"other-{i}", f"Unrelated chat number {i} about lunch plans.", "")
    filt = {"user_id": "u", "principal": "u"}

    found = engine.retrieve("rsync cron /mnt/vault renamed", tenant_id="t", record_access=False, filt=filt)
    reply_hit = next(hit for hit in found.hits if hit.text == reply)
    assert reply_hit.trust_tier == 4 and reply_hit.metadata["reality_class"] == "self_generated"

    asked = engine.retrieve("Why does the nightly backup job keep failing?", tenant_id="t",
                            record_access=False, filt=filt)
    question_hit = next(hit for hit in asked.hits if hit.text == question)
    assert reply not in {hit.text for hit in asked.hits}
    assert question_hit.metadata["paired_turn"]["text"] == reply
    assert question_hit.metadata["paired_turn"]["actor"] == "assistant"

    # The trust ceiling also bounds attached partners.
    strict = engine.retrieve("Why does the nightly backup job keep failing?", tenant_id="t",
                             record_access=False, filt={**filt, "max_trust_tier": 3})
    assert all(hit.trust_tier <= 3 and "rsync" not in str(hit.metadata.get("paired_turn")) for hit in strict.hits)

    engine.forget("t", reply_hit.id)
    after = engine.retrieve("What was the root cause of the nightly backup job failing?", tenant_id="t",
                            record_access=False, filt=filt)
    assert all("rsync" not in hit.text and "rsync" not in str(hit.metadata) for hit in after.hits)


def test_sdk_turn_capture_stores_the_reply_as_low_trust_self_generated():
    from mnemosyne.frameworks import AutoMemorySession

    engine = LocalMemoryEngine()
    AutoMemorySession(engine, "t", "u", session_id="s").post_turn_capture(
        "Which port does the API use?", "The API listens on port 8443.")
    reply = next(ev for ev in engine.evidence.in_branch("t", "main").values() if ev.actor == "assistant")
    assert reply.trust_tier == 4 and reply.metadata["reality_class"] == "self_generated"


def test_host_envelopes_and_list_headers_are_not_user_statements():
    from mnemosyne.memory_formation import direct_user_clauses, is_host_envelope

    assert direct_user_clauses("Always include:\n- a\n- b", include_directives=True) == []
    assert direct_user_clauses("Always run the linter before committing.", include_directives=True)
    assert direct_user_clauses("From now on: use tabs.", include_directives=True)
    envelope = "<task-notification>\n<summary>I prefer short output. Always include the summary.</summary>\n</task-notification>"
    assert is_host_envelope(envelope) and direct_user_clauses(envelope, include_directives=True) == []
    # Many sibling elements followed by prose must fail fast, not backtrack exponentially.
    assert not is_host_envelope("<li>x</li>" * 200 + " please fix these")
    for prose in ("Please fix this: <div>hi</div>", "Use List<int> here.", "<b>unclosed", "a < b and c > d"):
        assert not is_host_envelope(prose)


def test_host_generated_turn_is_low_trust_and_repeats_are_one_origin():
    from types import SimpleNamespace

    from mnemosyne.observations import compute_independent_source_count

    engine = LocalMemoryEngine()
    # A known host envelope is stripped before it is stored (host_envelopes.py); markup from a
    # host this release does not know is kept, at low trust.
    known = "<task-notification><summary>I prefer short output.</summary></task-notification>"
    LearningRuntime(engine).observe_turn("t", "u", "s0", known, "")
    assert not [ev for ev in engine.evidence.in_branch("t", "main").values() if ev.actor == "user"]
    envelope = "<build-report><summary>I prefer short output.</summary></build-report>"
    LearningRuntime(engine).observe_turn("t", "u", "s", envelope, "")
    row = next(ev for ev in engine.evidence.in_branch("t", "main").values() if ev.content == envelope)
    assert row.trust_tier == 3
    assert row.metadata["reality_class"] == "externally_suggested"
    assert row.metadata["memory_role"] == "host_generated"

    def user_row(session, content, **metadata):
        return SimpleNamespace(actor="user", source_identity=None, session_id=session, cid=None,
                               content=content, metadata=metadata)

    assert compute_independent_source_count(
        [user_row(f"s{i}", "MEMORY block one Task") for i in range(8)]) == 1
    assert compute_independent_source_count(
        [user_row("s1", "Orion runs on Heroku."), user_row("s2", "Orion runs on Heroku!")]) == 2
    assert compute_independent_source_count(
        [user_row("s1", "Orion runs on Heroku."), user_row("s2", "x", memory_role="host_generated")]) == 1


@pytest.mark.parametrize("text", [
    "It's wrong to assume the cache is warm; add a check",
    "That's not right-aligned yet, but fine. Next: the footer",
    "It's not right to store passwords in plain text, so hash them in the new module",
    "That was wrong of me, sorry. Now do the footer",
])
def test_ordinary_sentences_with_wrong_or_not_right_do_not_fail_the_prior_turn(text):
    runtime = LearningRuntime(LocalMemoryEngine())
    first = runtime.observe_turn("t", "u", "s", "Explain this code", "Here is my answer")
    runtime.observe_turn("t", "u", "s", text, "")
    prior = runtime.episode("t", first["episode_id"])
    assert prior["status"] == "open" and prior["reward"] is None and prior["signals"] == []
