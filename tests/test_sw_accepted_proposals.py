"""Assistant proposals the user ratified ("Yes, let's go with that.") become recallable data."""

from datetime import timedelta

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience import runtime as runtime_module
from mnemosyne.experience.signals import ratification, user_signals
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.sqlite_engine import SqliteEngine

QUESTION = "Which database should we use for the Orion billing service?"
PROPOSAL = ("For the Orion billing service I recommend PostgreSQL 16 with pgbouncer; "
            "we agreed to host it on Hetzner in the fsn1 region.")
OTHER = "For the Orion cache layer I recommend Redis 7 with append-only persistence."


@pytest.fixture(params=["local", "sqlite"])
def memory(request, tmp_path):
    engine = SqliteEngine(tmp_path / "memory") if request.param == "sqlite" else LocalMemoryEngine()
    engine.policy.learning_ratified_proposals = True
    yield MemoryTools(engine)
    engine.close()


def _ratified(memory):
    return [row for row in memory.engine.export_tenant("t")["evidence"]
            if row["source_type"] == "ratified-proposal" and not row.get("erased")]


def _cid(memory, actor, content):
    return next(row["cid"] for row in memory.engine.export_tenant("t")["evidence"]
                if row["actor"] == actor and row["source_type"] == "learning_turn" and row["content"] == content)


def test_ratification_is_a_closed_adoption_grammar():
    for text in ("Yes, let's go with that.", "ok do it", "Agreed.", "Approved.", "Sounds good, go ahead.",
                 "Perfect, let’s go with your recommendation then!"):
        assert ratification(text), text
    for text in ("Thanks!", "Perfect.", "No, use MySQL instead.", "Great, but use MySQL",
                 "Thanks. Now what about the cache layer?", "yes, but not on Hetzner", '"yes"',
                 "Okay, use Redis.", "yesterday", "yes " * 13, 'Yes: "use MySQL instead"',
                 "> Option B: MySQL\nyes", "yes\n```\nDROP TABLE x\n```"):
        assert not ratification(text), text
    # The reward signal is untouched.
    assert user_signals("Yes, let's go with that.") == []
    assert user_signals("Thanks!")[0]["kind"] == "acceptance"


def test_ratified_proposal_is_recalled_labelled_and_idempotent(memory):
    memory.observe_turn("t", "u", "s", QUESTION, PROPOSAL, observation_id="o1")
    memory.observe_turn("t", "u", "s", "Yes, let's go with that.", "Great, I'll set it up.", observation_id="o2")
    memory.observe_turn("t", "u", "s", "Yes, let's go with that.", "Great, I'll set it up.", observation_id="o2")
    rows = _ratified(memory)
    assert len(rows) == 1 and rows[0]["content"] == PROPOSAL and rows[0]["trust_tier"] == 4
    user_cid, proposal_cid = _cid(memory, "user", "Yes, let's go with that."), _cid(memory, "assistant", PROPOSAL)
    meta = rows[0]["metadata"]
    assert meta["epistemic_class"] == "user_ratified_proposal" and meta["reality_class"] == "self_generated"
    assert meta["source_evidence_cids"] == [user_cid, proposal_cid] and meta["quoted_from_cid"] == proposal_cid
    packet = memory.prepare_context("t", "u", "s2", "What database did we pick for the Orion billing service?")
    assert any(hit["id"] == rows[0]["cid"] for hit in packet["hits"])
    assert "Assistant proposal the user accepted" in packet["_context_text"]
    # A host that already holds its recent turns is not served their ratified copy.
    same_session = memory.prepare_context("t", "u", "s", "What database did we pick for the Orion billing service?",
                                          exclude_recent_session_turns=2)
    assert all(hit["id"] != rows[0]["cid"] for hit in same_session["hits"])
    # Assistant-worded data never becomes a user fact or profile claim.
    assert not memory.engine.export_tenant("t")["assertions"]
    assert not memory.user_model.entries


def test_each_yes_ratifies_its_own_previous_proposal(memory):
    memory.observe_turn("t", "u", "s", QUESTION, PROPOSAL)
    memory.observe_turn("t", "u", "s", "yes", "Done.")
    memory.observe_turn("t", "u", "s", "And the cache layer?", OTHER)
    memory.observe_turn("t", "u", "s", "yes", "Done.")
    rows = _ratified(memory)
    assert sorted(row["content"] for row in rows) == sorted([PROPOSAL, OTHER])
    assert {row["metadata"]["quoted_from_cid"] for row in rows} == {
        _cid(memory, "assistant", PROPOSAL), _cid(memory, "assistant", OTHER)}


@pytest.mark.parametrize("reply", ["Thanks!", "Perfect.", "No, use MySQL instead.", "Great, but use MySQL"])
def test_non_ratifying_replies_create_nothing(memory, reply):
    memory.observe_turn("t", "u", "s", QUESTION, PROPOSAL)
    memory.observe_turn("t", "u", "s", reply, "Noted.")
    assert not _ratified(memory)


def test_flag_off_other_session_long_reply_and_stale_turn_create_nothing(memory, monkeypatch):
    memory.engine.policy.learning_ratified_proposals = False
    memory.observe_turn("t", "u", "s", QUESTION, PROPOSAL)
    memory.observe_turn("t", "u", "s", "Agreed.", "Noted.")
    memory.engine.policy.learning_ratified_proposals = True
    memory.observe_turn("t", "u", "other", "Agreed.", "Noted.")
    memory.observe_turn("t", "u", "long", QUESTION, PROPOSAL + " x" * 700)
    memory.observe_turn("t", "u", "long", "Agreed.", "Noted.")
    memory.observe_turn("t", "u", "late", QUESTION, OTHER)
    later = runtime_module.now() + timedelta(seconds=901)
    monkeypatch.setattr(runtime_module, "now", lambda: later)
    memory.observe_turn("t", "u", "late", "Agreed.", "Noted.")
    assert not _ratified(memory)


@pytest.mark.parametrize("erased_actor", ["assistant", "user"])
def test_forgetting_either_source_erases_the_ratified_proposal(memory, erased_actor):
    memory.observe_turn("t", "u", "s", QUESTION, PROPOSAL)
    memory.observe_turn("t", "u", "s", "Yes, let's go with that.", "Great, I'll set it up.")
    derived = _ratified(memory)[0]["cid"]
    source = _cid(memory, "assistant", PROPOSAL) if erased_actor == "assistant" else _cid(
        memory, "user", "Yes, let's go with that.")
    result = memory.forget("t", source)
    assert derived in result["propagated"]["erased_derived_evidence"]
    assert not _ratified(memory)
    hits = memory.search("t", "What database did we pick for the Orion billing service?", user_id="u")["hits"]
    assert all(hit["id"] != derived for hit in hits)


def test_a_yes_the_store_does_not_hold_as_the_users_own_words_ratifies_nothing(memory):
    from mnemosyne.models import Evidence

    memory.observe_turn("t", "u", "s", QUESTION, PROPOSAL)
    # The same "yes" relayed by a host (a template or envelope it generated), not typed by the user.
    relayed = memory.engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", session_id="s", actor="user", source_type="learning_turn",
        content="Yes, let's go with that.", trust_tier=3,
        metadata={"memory_role": "host_generated", "reality_class": "externally_suggested"},
        access_policy={"tenant": "t", "allow_principals": ["u"]}))
    memory._learning_runtime().observe_turn("t", "u", "s", "Yes, let's go with that.", "Great.",
                                            source_cids=[relayed])
    assert not _ratified(memory)
