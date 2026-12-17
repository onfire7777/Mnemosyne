"""Tests for multi-granularity passage indexing, subpassage extraction, and hierarchical score fusion."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mnemosyne import text
from mnemosyne.passages import (
    PassageIndex,
    SubPassage,
    extract_session_subpassages,
    rank_passages,
    retrieve_passages,
)
from tests.records import sample_hit


def test_tied_quotes_use_source_order_and_unmatched_parts_have_no_citation(monkeypatch):
    monkeypatch.setattr(text, "NATIVE", None)
    docs = ["User: garden\nAssistant: hello\nUser: orchard\nAssistant: bye", "User: honey"]
    receipts = PassageIndex(docs).multi_granularity_scores("orchard garden")
    for part in ("turn", "round"):
        assert receipts[0][f"best_{part}_id"] == f"0:{part}:0"
        assert receipts[0][f"best_{part}_text"].startswith("User: garden")
        assert receipts[1][f"best_{part}_id"] == receipts[1][f"best_{part}_text"] == ""


def test_reply_only_match_cannot_cite_the_question_or_displace_a_matching_turn():
    reply = sample_hit("a", "User: pear\nAssistant: orchard orchard orchard", 0, channel="evidence")
    question = sample_hit("b", "User: In the orchard " + "plum " * 90, 0, channel="evidence")
    rows = [reply, question, sample_hit("c", "User: pear", 0, channel="evidence")]
    [session] = retrieve_passages(object(), "orchard", rows, 1)
    assert session.id == "a"
    receipt = session.metadata["multi_granularity"]
    assert receipt["max_turn_score"] == 0 < receipt["max_round_score"]
    assert receipt["best_turn_id"] == receipt["best_turn_text"] == ""
    assert retrieve_passages(object(), "orchard", [reply], 1, granularity="turn") == []
    [match] = retrieve_passages(object(), "orchard", rows, 1, granularity="turn")
    assert match.id == "b:turn:0" and match.score > 0 and "orchard" in match.text


def test_turn_id_follows_transcript_after_an_assistant_introduction():
    hit = sample_hit("intro", "Assistant: hello\nUser: orchard", 0, channel="evidence")
    [turn] = retrieve_passages(object(), "orchard", [hit], 1, granularity="turn")
    assert turn.text == "User: orchard"
    assert turn.id == turn.metadata["multi_granularity"]["best_turn_id"] == "intro:turn:1"


def test_matching_text_survives_canonical_labels_materialization_and_replacement():
    index = PassageIndex(["[Human] orchard"], ["source"])
    for operation in ("cold", "warm", "inspect", "append", "replace"):
        if operation == "inspect":
            assert [s.granularity for s in index.subpassages] == ["session", "turn", "round"]
        elif operation == "append":
            index.add_text("Assistant: hello\nUser: garden", "second")
        elif operation == "replace":
            index.texts = ["**User:** new orchard"]
        expected = "User: new orchard" if operation == "replace" else "User: orchard"
        receipt = index.multi_granularity_scores("orchard")[0]
        for grain in ("round", "turn"):
            assert receipt[f"best_{grain}_text"] == expected, operation
            assert receipt[f"best_{grain}_id"] == f"source:{grain}:0"


@pytest.mark.parametrize(("user", "assistant", "sep"), [
    ("User:", "Assistant:", "\n"), ("[User]:", "[Assistant]:", "\r\n"),
    ("**User:**", "**Assistant:**", "\u2028"), ("human-", "ai:", "\r"),
])
def test_dialogue_preserves_speaker_boundaries_and_source_offsets(user, assistant, sep):
    pairs = [("Dinner?", "Italian."), ("Juniper 🐕 needs a patio.", "Bistro Bella."), ("Thanks!", "Welcome.")]
    raw = [f"{user} {q}{sep}{assistant} {a}" for q, a in pairs]
    source = "  " + (sep + "  ").join(raw)
    parent, *parts = extract_session_subpassages("id", source, metadata={"tenant": "team"})
    assert parent == SubPassage("id", "id", "session", source, metadata={"tenant": "team"})
    assert len(parts) == 2 * len(pairs)
    for i, (question, reply) in enumerate(pairs):
        turn, group = parts[2*i:2*i+2]
        assert turn.text == f"User: {question}"
        assert group.text == f"{turn.text}\nAssistant: {reply}"
        for row, grain, original in [(turn, "turn", f"{user} {question}"), (group, "round", raw[i])]:
            assert (row.parent_id, row.sub_id, row.granularity) == ("id", f"id:{grain}:{i}", grain)
            assert (row.speaker, row.round_index, row.turn_index) == ("user", i, i)
            assert row.metadata["tenant"] == "team"
            assert source[row.metadata["char_start"]:row.metadata["char_end"]] == original


def test_prose_paragraphs_preserve_source_spans_at_both_granularities():
    paragraphs = ["The Apollo program\nreached the Moon.", "A second\nparagraph.", "The Saturn V rocket."]
    source = " \n\n ".join(paragraphs)
    parent, *parts = extract_session_subpassages("doc", source)
    assert parent.text == source
    for grain in ("round", "turn"):
        units = [p for p in parts if p.granularity == grain]
        assert [p.text for p in units] == paragraphs
        for i, p in enumerate(units):
            assert p.metadata["paragraph_index"] == p.metadata[f"{grain}_index"] == i
            assert source[p.metadata["char_start"]:p.metadata["char_end"]] == paragraphs[i]


def test_passage_index_multi_granularity_scoring():
    turn = "User: I am learning to play the acoustic guitar."
    dialogue = turn + "\nAssistant: Practice chords daily."
    index = PassageIndex([dialogue, "User: I paint landscapes."], ["guitar", "painting"])
    assert len(index.subpassages) == 6
    assert "chords" in index.round_postings and "chords" not in index.turn_postings
    assert "guitar" in index.turn_postings
    scores = index.multi_granularity_scores("acoustic guitar chords", alpha=0.4, beta=0.7)
    assert set(scores) == {0, 1} and scores[1]["fused_score"] == 0
    match = scores[0]
    assert match["max_round_score"] > 0 and match["max_turn_score"] > 0
    assert match["best_round_text"] == dialogue and match["best_turn_text"] == turn
    assert match["fused_score"] == pytest.approx(
        match["session_score"] + 0.4 * match["max_round_score"] + 0.7 * match["max_turn_score"]
    )


def test_needle_boosting_long_session_outranks_short_distractor():
    """The question omits the answer and the short distractor wins on session score alone."""
    rounds = [
        f"User: Turn {i}: Let us discuss general software engineering principles and unit testing strategies.\n"
        f"Assistant: Turn {i}: Writing thorough test cases helps maintain high code quality and prevents regressions."
        for i in range(110)
    ]
    answer = "User: By the way, I adopted a rare border collie puppy named Juniper last Saturday!"
    rounds.insert(55, answer + "\nAssistant: Congratulations on adopting Juniper! A border collie will bring so much joy.")
    distractor = "User: Can I bring my border collie puppy to the office?\nAssistant: Your collie puppy should stay at home."
    hits = [
        sample_hit(cid, body, 1.0, tenant_id="tenant_1", channel="evidence",
                   metadata={"created_at": datetime(2023, 6, 1, 10, tzinfo=UTC)})
        for cid, body in [("short", distractor), ("long", "\n".join(rounds))]
    ]
    question = "What is the name of my adopted border collie puppy?"
    best, other = rank_passages(object(), question, hits, k=2, alpha=0.6, beta=0.6)
    assert (best.id, other.id) == ("long", "short")
    receipt = best.metadata["multi_granularity"]
    assert receipt["session_score"] < other.metadata["multi_granularity"]["session_score"]
    assert receipt["max_round_score"] > 0 and receipt["max_turn_score"] > 0
    assert receipt["best_round_text"] == rounds[55]
    assert receipt["best_turn_text"] == answer
    assert receipt["best_turn_id"] == "long:turn:55"


def test_retrieve_passages_granularity_and_receipts():
    turn = "User: Where did I put my car keys?"
    group = turn + "\nAssistant: You left your car keys on the kitchen counter next to the microwave."
    source = group + "\nUser: Thanks, found them!\nAssistant: Glad to hear that."
    hit = sample_hit("keys", source, 1.0, channel="evidence",
                     metadata={"created_at": datetime(2023, 5, 10, 8, 30, tzinfo=UTC)})
    for grain, expected in [("session", source), ("round", group), ("turn", turn)]:
        (row,) = retrieve_passages(object(), "where did I leave my car keys", [hit], k=1, granularity=grain)
        assert row.text == expected
        assert "multi_granularity" in row.metadata
        if grain == "session":
            assert row.id == "keys"
        else:
            assert row.id == f"keys:{grain}:0"
            assert row.metadata["parent_session_id"] == "keys" and row.metadata["granularity"] == grain
