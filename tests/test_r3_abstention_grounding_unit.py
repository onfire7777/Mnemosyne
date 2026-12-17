"""Unit, integration, and cross-backend parity tests for R3.2 (F8) abstention grounding & calibration."""

from __future__ import annotations

import json
import math
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from mnemosyne.calibration import (
    CalibrationSet,
    IsotonicCalibrator,
    calibrate_neural_margin_confidence,
    fit_isotonic_calibrator_from_examples,
    neural_rerank_margin_signal,
    resolve_neural_rerank_logit,
)
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Hit
from mnemosyne.postgres_engine import PostgresEngine, _stable_uuid
from mnemosyne.premise_verifier import PremiseConsistencyVerifier
from mnemosyne.retrieval import (
    QUERY_SUPPORT_THRESHOLD,
    HashingEmbeddingProvider,
    Reranker,
    RetrievalAdapters,
    TimeWindow,
    _has_semantically_verified_hit,
    _is_animate_or_agent_noun,
    _is_np_modifier_adjective,
    query_support,
    query_time_window,
    window_support_query,
)
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import sample_hit, seed_evidence


def _hit(
    hit_id: str,
    text: str,
    *,
    score: float = 0.8,
    metadata: dict[str, Any] | None = None,
) -> Hit:
    return sample_hit(hit_id, text, score, tenant_id="t-unit-f8", trust_tier=0, metadata=dict(metadata or {}))


class _ScopedNeuralReranker(Reranker):
    name = "local-cross-encoder:unit-stub"

    def __init__(self, rules: list[tuple[str, str, float]], default_logit: float = -3.0) -> None:
        self.rules = list(rules)
        self.default_logit = float(default_logit)

    def rerank(self, query: str, hits: list[Hit], k: int = 5) -> list[Hit]:
        ql = query.lower()
        out: list[Hit] = []
        for h in hits:
            tl = h.text.lower()
            raw = self.default_logit
            for q_sub, d_sub, val in self.rules:
                if q_sub.lower() in ql and d_sub.lower() in tl:
                    raw = float(val)
                    break
            if math.isfinite(raw):
                clamped = max(-40.0, min(40.0, raw))
                sig = 1.0 / (1.0 + math.exp(-clamped))
            else:
                sig = 0.9
            out.append(
                sample_hit(
                    h.id, h.text, sig, kind=h.kind, tenant_id=h.tenant_id, branch=h.branch,
                    channel=f"{h.channel}+rerank", provenance=list(h.provenance), trust_tier=h.trust_tier,
                    sensitivity=h.sensitivity,
                    metadata={
                        **h.metadata,
                        "reranker": self.name,
                        "rerank_is_neural": True,
                        "rerank_score_kind": "logit",
                        "rerank_raw_score": raw,
                        "rerank_score": sig,
                    },
                )
            )
        out.sort(key=lambda item: item.score, reverse=True)
        return out[:k]


def _make_backend_engine(
    backend: str,
    tmp_path: Path,
    reranker: Reranker | None = None,
) -> Any:
    dims = 1024 if backend == "postgres" else 384
    emb = HashingEmbeddingProvider(dims=dims)
    adapters = RetrievalAdapters(embedding=emb) if reranker is None else RetrievalAdapters(embedding=emb, reranker=reranker)
    if backend == "local":
        return LocalMemoryEngine(adapters=adapters)
    if backend == "sqlite":
        return SqliteEngine(tmp_path / f"f8_{uuid4().hex[:8]}.db", adapters=adapters)
    if backend == "postgres":
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        return PostgresEngine(dsn, adapters=adapters)
    raise ValueError(backend)


# ---------------------------------------------------------------------------
# 1. query_support asked-attribute grounding & stopword regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fact, supported", [
    ("Nora designed the bridge. Avery built the bridge.", False),
    ("Nora designed the bridge. Dr. M. King built it.", False),
    ("Nora designed the bridge; Avery built it.", False),
    ("Nora visited the bridge. Dr. S. J. Avery designed and built the bridge.", False),
    ("Nora reviewed the bridge. Avery did design and build it.", False),
    ("Prof. S. J. Avery inspected the bridge. Nora designed and built the bridge.", True),
    ("Nora designed the bridge. She built the bridge.", True),
    ("Nora and Avery designed and built the bridge.", True),
    ("Nora designed the bridge. Avery and Nora built it.", True),
    ("Nora designed the bridge. Nora and Avery built it.", True),
    ("Nora designed the bridge. She did not build it.", True),
    ("Nora designed the bridge. The bridge was built by Nora.", True),
    ("Nora designed the bridge. The bridge was built by Avery.", False),
    ("Nora designed the bridge. Avery built it with Nora.", True),
])
def test_each_action_in_a_question_tracks_its_subject(fact, supported):
    # An explicit negative is evidence for answering a yes/no question.
    result = query_support("Did Nora design and build the bridge?", [_hit("event", fact)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


@pytest.mark.parametrize("fact, supported", [
    ("User: Gene did clean the guitar.", True),
    ("Assistant: Gene did not clean the guitar.", True),
    ("User: Gene visited the studio.\nUser: Avery cleaned the guitar.", False),
    ("User: Gene visited the studio.\nUser: Gene cleaned the guitar.", True),
    ("User: Avery cleaned the guitar for Gene.", False),
])
def test_role_tag_is_not_part_of_the_actors_name(fact, supported):
    result = query_support("Did Gene clean the guitar?", [_hit("event", fact)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


@pytest.mark.parametrize("name, fact, supported", [
    ("Mr. Jones", "Mr. Jones talks about the budget.", True),
    ("Bethany Reed", "Assistant: Bethany Reed talks about the budget.", True),
    ("Mr. Jones", "Mr. Jones attended the talks about the budget.", False),
    ("Bethany Reed", "Bethany Reed's talks about the budget were popular.", False),
    ("Bethany Reed", "Bethany Reed heard Mr. Jones talk about the budget.", False),
])
def test_last_name_resembling_a_verb_does_not_turn_an_action_into_a_noun(name, fact, supported):
    result = query_support(f"Did {name} talk about the budget?", [_hit("event", fact)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


@pytest.mark.parametrize("fact, supported", [
    ("Avery built the bridge.", False),
    ("I visited the bridge. Avery built it.", False),
    ("Avery designed and built the bridge.", False),
    ("Avery and I built the bridge.", True),
    ("I built the bridge with Avery.", True),
    ("I did not build the bridge.", True),
    ("I saw Dr. A. Paul. I built the bridge.", True),
    ("Avery built the bridge with me.", True),
    ("The bridge was built by me.", True),
    ("The bridge was built by Avery.", False),
    ("The bridge was built by Avery and me.", True),
    ("Avery didn't build the bridge. I did.", True),
    ("Avery built the bridge. Did you visit the river? I did.", False),
    ("My name is Avery. Avery built the bridge.", True),
    ("I watched Avery. She built the bridge.", False),
    ("I saw Avery build the bridge.", False),
    ("My brother built the bridge.", False),
    ("The engineers built the bridge.", False),
    ("I and my brother built the bridge.", True),
    ("I helped my brother build the bridge.", True),
])
def test_action_by_someone_else_cannot_answer_an_owners_question(fact, supported):
    result = query_support("Did I build the bridge?", [_hit("event", fact)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


def test_joint_actions_can_be_supported_by_separate_records_only_for_the_right_person():
    query = "Did Nora design and build the bridge?"
    design = _hit("design", "Nora designed the bridge.")
    other = _hit("other", "Avery built the bridge.")
    built = _hit("built", "Nora built the bridge.")
    for hits in ([design, other], [other, design]):
        assert query_support(query, hits)["score"] < QUERY_SUPPORT_THRESHOLD
        assert query_support(query, [*hits, built])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("fact, supported", [
    ("Nora watched Avery build the bridge.", False),
    ("Avery built the bridge for Nora.", False),
    ("I built the bridge for Nora.", False),
    ("Nora built the bridge for Avery.", True),
    ("I watched Nora build the bridge.", True),
    ("Nora, my oldest friend, built the bridge.", True),
    ("My friend Nora built the bridge.", True),
    ("The bridge was built by Dr. Nora King.", True),
    ("The bridge was built by Avery for Nora.", False),
    ("The bridge was built by Avery and Nora.", True),
])
def test_owner_bystander_and_beneficiary_are_not_interchangeable(fact, supported):
    result = query_support("Did Nora build the bridge?", [_hit("event", fact)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


@pytest.mark.parametrize("action, past, item", [
    ("create", "created", "proposal"),
    ("make", "made", "reservation"),
    ("recommend", "recommended", "book"),
    ("take", "took", "exam"),
    ("get", "got", "invitation"),
    ("leave", "left", "party"),
])
def test_a_common_word_can_be_the_action_being_asked_about(action, past, item):
    question = f"Did I {action} the {item}?"
    present = _hit("mine", f"I {past} the {item}.")
    absent = _hit("other", f"Lee {past} the {item}.")
    assert query_support(question, [present])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support(question, [absent])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("person, supported", [("me", True), ("Lee", False)])
def test_the_person_who_found_an_item_can_be_named_after_the_verb(person, supported):
    hit = _hit("receipt", f"The receipt was found by {person}.")
    result = query_support("Did I find the receipt?", [hit])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


@pytest.mark.parametrize("fact, supported", [
    ("I left the room.", True),
    ("I entered the room on the left.", False),
    ("The left room was pink.", False),
    ("Lauren left the room.", False),
])
def test_direction_is_not_recalled_as_a_departure(fact, supported):
    result = query_support("Did I leave the room?", [_hit("move", fact)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


@pytest.mark.parametrize(("question", "fact", "distractor"), [
    ("Where did I leave my passport?", "I left my passport in the hotel safe.", "I left my passport at 4 pm."),
    ("Where did Marta leave the red bike?", "Marta left the red bike outside the library.",
     "Marta saw that Lou left the red bike outside the library."),
    ("When did I leave the lab?", "I left the lab on Friday.", "I left the lab on foot."),
    ("When did I leave the lab?", "I left the lab at 3:15 PM.", "I left the lab by the side door."),
    ("Where did we leave the van?", "We left the van behind the museum.", "We kept the van on the left."),
    ("Where did we leave the van?", "We left the van at 42 South Road.", "We left the van in 2012."),
    ("Where did I leave the keys?", "I didn't leave the keys at home. I left the keys in the car.",
     "I left the keys by mistake."),
    ("When did I leave the lab?", "I left the lab in 2012.", "I left the lab at 42 South Road."),
    ("Where did J. R. Lee leave my bag?", "Did J. R. Lee leave my bag at home? J. R. Lee left my bag on the desk.",
     "Assistant: J. R. Lee left my bag on the desk."),
    ("Where did José leave my passport?", "José left my passport in the trunk.",
     "José left my passport in the garage sale."),
    ("When did I leave the lab?", "I left the lab at 8.30 a.m.", "I left the lab at 23:78."),
    ("Where did I leave my wallet?", "I left my wallet near Berlin.", "I left my wallet in May."),
    ("Where did I leave my keys?", "I left my keys next to the sink.", "I left my keys next Tuesday."),
    ("When did I leave the office?", "I left the office on 29 February 2024.", "I left the office on 2023-02-29."),
    ("When did I leave the lab?", "I left the lab at midnight on Friday.", "I left the lab at the main gate."),
    ("Where did I leave my coat?", "After lunch, I left my coat on the chair.",
     "In a dream, I left my coat on the chair."),
    ("Where did I leave my coat?", "I left my coat on the chair. We ate lunch.",
     "I left my coat on the chair. No, I was mistaken."),
    ("When did I leave the lab?", "Yesterday at 10 PM, I left the lab.",
     "I left the lab yesterday. Actually, I didn't."),
])
def test_irregular_action_must_supply_the_detail_being_asked_for(question, fact, distractor):
    assert query_support(question, [_hit("wrong", distractor)])["score"] < QUERY_SUPPORT_THRESHOLD
    for text in (fact, f"User: {fact}"):
        result = query_support(question, [_hit("wrong", distractor), _hit("fact", text)])
        assert result["score"] >= QUERY_SUPPORT_THRESHOLD
        assert "leave" in result["matched_terms"] and "leave" not in result["missing_terms"]


@pytest.mark.parametrize("question, proposed, confirmed", [
    ("When did I get my passport?", "I was going to get my passport in February.", "I got my passport last weekend."),
    ("When did I get my passport?", "I wish I had gotten my passport on Monday.", "I got my passport yesterday."),
    ("When did I get my passport?", "I had not got my passport at the time.", "I got my passport in April."),
    ("Where did I find my keys?", "I would have found my keys at home.", "I found my keys at home."),
    ("Where did I find my keys?", "User: I looked for my keys.\nAssistant: I found my keys in the car.",
     "User: I found my keys in the car.\nAssistant: Good news!"),
    ("Where did I see the bear?", "The sign read “I saw the bear at the zoo.”", "I saw the bear at the zoo."),
    ("Where did I see the bear?", "I saw the bear last weekend.", "I saw the bear in the park last weekend."),
    ("Where did we find the ring?", "A stranger found the ring at the station.",
     "My sister and I found the ring at the station."),
    ("Where did I buy coffee?", "Did I buy coffee at the station? I have no idea.",
     "Did I buy coffee at the station? Yes."),
])
def test_personal_events_require_an_account_of_the_actual_event(question, proposed, confirmed):
    for text, expected in ((proposed, False), (confirmed, True)):
        report = query_support(question, [_hit("account", text)])
        assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) is expected, text


@pytest.mark.parametrize("account, supported", [
    ("Nora didn't buy the tickets and the passes.", False),
    ("Nora did not buy the tickets and Liam left.", False),
    ("Nora planned to buy the tickets and the passes on Monday.", False),
    ("Nora planned to buy the tickets and did not.", False),
    ("Nora planned to buy the tickets and did laundry on Friday.", False),
    ("Nora planned to buy the tickets and bought coffee instead of food.", False),
    ("Nora planned to buy the tickets and Liam did on Monday.", False),
    ("Nora hoped to buy the tickets on Friday, but she never did.", False),
    ("Nora planned to buy the tickets on Friday but bought them on Saturday.", True),
    ("Nora planned to buy the tickets and did so on Friday.", True),
    ("Nora planned to buy the tickets and did buy the tickets that night.", True),
    ("Nora planned to buy the tickets on Friday, but ended up doing so on Saturday.", True),
    ("Nora wanted to buy the tickets and managed to buy them on Friday.", True),
    ("Nora hoped to buy the tickets on Monday and she did.", True),
    ("Nora wanted to buy the tickets and actually bought them yesterday.", True),
])
def test_a_joined_clause_must_confirm_the_same_action_for_the_same_person(account, supported):
    result = query_support("When did Nora buy the tickets?", [_hit("tickets", account)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


@pytest.mark.parametrize("ending", ["but I never did", "and I did not buy them", "but I never bought them"])
def test_a_cancellation_after_a_plan_is_not_a_confirmation(ending):
    text = f"I planned to buy the tickets on Friday {ending}."
    assert query_support("When did I buy the tickets?", [_hit("cancellation", text)])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("account", [
    "I found the suitcase at the station. My keys? No.",
    "I found a letter at the station. Then I read about my keys.",
    "I found my phone at the station but Alex lost my keys.",
    "I found a map at the airport. Grace asked about my keys.",
])
def test_an_unrelated_object_cannot_supply_the_place_of_a_discovery(account):
    query = "Where did I find my keys?"
    unrelated = _hit("other", account)
    assert query_support(query, [unrelated])["score"] < QUERY_SUPPORT_THRESHOLD
    answer = _hit("answer", "I found my keys on the kitchen table.")
    assert query_support(query, [unrelated, answer])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("account, supported", [
    ("The wallet? I left it at the station.", True),
    ("The wallet? I definitely left it in the car.", True),
    ("The wallet? Actually, I left it at home.", True),
    ("The wallet? I left it by the door yesterday.", True),
    ("The wallet? I definitely didn't leave it at home.", False),
    ("I left the wallet. It was under the desk.", True),
    ("I left the books at the library. Then I left the wallet by the door.", True),
    ("I left the wallet at the station. I was there with Pete.", True),
    ("I left a folder and the wallet at the station.", True),
    ("I left the wallet and my phone under the desk.", True),
    ("I left the wallet at the station. I left a folder at home too.", True),
    ("I left the wallet at the station. Pat asked about the wallet.", True),
    ("I left the wallet and my sister waited at the station.", False),
    ("I left a folder and Pat took the wallet to the station.", False),
    ("The wallet? I left them at the station.", False),
    ("I left the wallet. They were under the desk.", False),
    ("The wallet? I never left it at the station.", False),
    ("The wallet? I did not leave it at home.", False),
    ("I planned to leave the wallet. It was under the desk.", False),
    ("I was going to leave the wallet. It was at the station.", False),
    ("I planned to leave the wallet. I did leave it at home.", True),
    ("I planned to leave the wallet. It was at the station where I left it.", True),
    ("I was going to leave the wallet. It was under the desk when I left it.", True),
    ("I planned to leave the wallet. I did not leave it at the station.", False),
    ("I planned to leave the wallet. I forgot to leave it at home.", False),
    ("I planned to leave the wallet. It was at the station when Pat left it.", False),
    ("I planned to leave the wallet. It was at home when I forgot to leave it.", False),
    ("I planned to leave the wallet. It was in my room where I had left it.", True),
    ("I planned to leave the wallet. It was at home where I'd left it.", True),
    ("I planned to leave the wallet. It was by the door where we left it.", True),
    ("I planned to leave the wallet. It was by the door where I thought I left it.", False),
    ("I planned to leave the wallet there and I did. It was at the park.", True),
    ("I didn't leave the wallet at home. It was at the station.", True),
    ("I left the wallet at home. I didn't leave it at home.", False),
    ("I left the wallet at home. I didn't leave it at the station.", True),
    ("I left the wallet at home. I didn't leave the folder at home.", True),
    ("User: The wallet?\nAssistant: And the bag?\nUser: I left it under the desk.", False),
    ("The wallet? My sister left it at the station.", False),
    ("I left the wallet. It was in good condition.", False),
    ("I left the wallet at the station. I was mistaken.", False),
    ("I left the wallet. My phone was under the desk.", False),
    ("I left a folder at home. I asked about the wallet.", False),
    ("User: The wallet?\nAssistant: I left it at home.", False),
])
def test_a_follow_up_can_locate_the_same_object_for_the_same_person(account, supported):
    result = query_support("Where did I leave the wallet?", [_hit("wallet", account)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


def test_a_repeated_joint_subject_cannot_supply_a_location():
    query = "Where did Nora and I leave the wallet?"
    hit = _hit("fragment", "Nora and I left the wallet. Nora and I.")
    assert query_support(query, [hit])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("topic", ["my son", "the keys and the phone", "yesterday", "these", "the kids I know"])
def test_it_must_refer_to_a_single_item(topic):
    query = f"Where did I leave {topic}?"
    hit = _hit("ambiguous", f"{topic.capitalize()}? I left it at home.")
    assert query_support(query, [hit])["score"] < QUERY_SUPPORT_THRESHOLD


def test_an_extra_hit_cannot_turn_an_intention_into_a_completed_event():
    question = "When did I get my passport?"
    plan = _hit("intent", "I planned to get my passport on Monday.")
    for other in ("Assistant: You got it on Monday.", "I saw an apple.", "I paid for lunch on Tuesday."):
        hits = [plan, _hit("unrelated", other)]
        for order in (hits, hits[::-1]):
            assert query_support(question, order)["score"] < QUERY_SUPPORT_THRESHOLD
    for reply in ("I got my passport on Thursday.", "I finally received my passport at noon."):
        assert query_support(question, [plan, _hit("answer", reply)])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("fact", [
    "I left the maple guitar.", "I put the maple guitar in the left room.",
    "I left the maple guitar case in the garage.", "Lauren left the maple guitar at school.",
    "I left the concert with the maple guitar.", "If I left the maple guitar at school, please call.",
    "I never left the maple guitar at school.", "I might have left the maple guitar at school.",
    "I left my notebook at home. The maple guitar was outside.",
    "Assistant: I left the maple guitar in the locker.",
    "I left the maple guitar at the last minute.", "I left the maple guitar in good condition.",
    "I left the maple guitar in the summer.", "I left the maple guitar on 14 November 2024.",
    "I left the maple guitar with a note.", "I left the maple guitar on purpose.",
    "I left the maple guitar on the table, I think.", "I left the maple guitar on the table. I was wrong.",
    "Where did I leave the maple guitar? I forgot.",
    "I didn't leave the maple guitar in the locker.", "Did I leave the maple guitar in the locker?",
])
def test_an_unconfirmed_action_cannot_locate_an_item(fact):
    question = "Where did I leave the maple guitar?"
    hit = _hit("guitar", fact)
    assert query_support(question, [hit])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("fact", [
    "I didn't leave my keys in the bedroom. They are in my pocket.",
    "Did I leave my keys on the table? No, under the chair.",
    "I didn't leave my keys at home. I left my keys with Marie.",
])
def test_an_earlier_question_or_denial_does_not_hide_a_correction(fact):
    result = query_support("Where did I leave my keys?", [_hit("location", fact)])
    assert result["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("query, fact", [
    ("Where did I leave the maple guitar?", "I left the maple guitar in the garage."),
    ("Where did I find the gift?", "I found the gift at the airport."),
    ("When did I buy the table?", "I bought the table on Monday."),
])
def test_an_assistant_source_cannot_supply_the_users_action_even_without_a_text_label(query, fact):
    hit = _hit("suggestion", fact, metadata={"actor": "assistant"})
    assert query_support(query, [hit])["score"] < QUERY_SUPPORT_THRESHOLD
    assert query_support(query, [hit, _hit("mine", fact)])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("query, fact", [
    ("Where did I see the fox?", "Lauren saw the fox and so did I at the park."),
    ("Where did I see the bear?", "I never saw the bear outside of the zoo."),
    ("Where did I see the bear?", "I saw the bear aboard the old ship near the saw."),
    ("Where did I see the bear?", "I saw the bear. I was near the river."),
    ("When did Sam and Lee get the ticket?",
     "Sam and Lee planned to get the ticket on Friday but Sam and Lee got the ticket on Wednesday."),
    ("Where did I buy coffee?", "I did not buy coffee online — only in a cafe."),
    ("When did I get the book?", "Mom got the book for me. I opened it on my birthday, May 12."),
    ("When did I get my passport?", "I didn't get my passport until last weekend."),
    ("Where did I buy the gift?", "I never bought the gift at the mall. I bought it at the airport."),
    ("When did I get my passport?", "I was going to get my passport on Friday, but I got it on Thursday."),
    ("When did I get my passport?", "I hoped to get my passport in April and I did."),
    ("When did I get my passport?", "I got my passport last weekend. I was wrong to apply so late."),
])
def test_event_grounding_preserves_indirect_and_corrected_answers(query, fact):
    assert query_support(query, [_hit("mine", fact)])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("name", ["José", "Zoë", "O’Neill"])
def test_same_person_must_be_with_the_gift_even_when_the_name_needs_normalization(name):
    query = f"Where did {name} leave the gift?"
    reply = _hit("yes", f"Did {name} leave the gift at the office? Yes.")
    assert query_support(query, [reply])["score"] >= QUERY_SUPPORT_THRESHOLD
    mixed = [_hit("person", f"{name} left a card."), _hit("gift", "Leo left the gift at the office.")]
    assert query_support(query, mixed)["score"] < QUERY_SUPPORT_THRESHOLD


def test_short_motion_verb_keeps_its_actor():
    query = "Did I go to Milan?"
    assert query_support(query, [_hit("mine", "I went to Milan.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support(query, [_hit("other", "Lauren went to Milan.")])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("question,wrong,right", [
    ("Where did I see the bear?", "Leo saw the bear that I have been tracking.", "I saw the bear by the lake."),
    ("Where did I see the bear?", "The bear wandered past the saw.", "I saw the red bear by the lake."),
    ("Where did I see the bear?", "I never saw the bear by the lake.", "I saw the bear at the zoo."),
    ("Where did I find the gift?", "My son found the gift. I was at the airport.", "I found the gift in the car."),
    ("Where did I find the gift?", "I found my book and he opened the gift.", "I found the gift under my desk."),
    ("Where did I find my keys?", "I found a notebook in the garage. Leo packed my keys.",
     "I found a notebook. Then I found my keys in the garage."),
    ("Where did I find my keys?", "I found an umbrella. My keys lay in the garage.",
     "I found them in the garage. They were my keys."),
    ("When did I get my passport?", "I got home. You know I have my passport.",
     "I got it in May. It was my passport."),
    ("Where did we find our keys?", "My son found our keys at home.", "My son and I found our keys at home."),
    ("Where did we find our keys?", "Toby found our keys. We watched him.", "Our team found our keys at the airport."),
    ("When did I leave the office?", "I left the office on Friday. Actually I did not.",
     "I left the office on Friday. Then I went home."),
    ("Where did I leave the bag?", "I left the bag at home. No, I was wrong.",
     "I remember that I left the bag at home."),
    ("Where did I leave my keys?", "Where did I leave my keys? Who knows?", "I left my keys at home."),
    ("Where did I leave my keys?", "I did not leave my keys in the garage. Sorry.", "I left my keys at school."),
    ("When did I leave the lab?", "On Friday I left the office. The lab was closed.", "On Friday, I left the lab."),
])
def test_detail_requires_the_requested_action(question, wrong, right):
    miss, fact = _hit("miss", wrong), _hit("fact", right)
    assert query_support(question, [miss])["score"] < QUERY_SUPPORT_THRESHOLD
    assert query_support(question, [fact])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support(question, [miss, fact])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("fact, supported", [
    ("My bicycle is made of steel.", True),
    ("Our bicycle is built from solid copper.", True),
    ("My bicycle is made of steel?", False),
    ("I don't know if my bicycle is made of steel.", False),
    ("I'm not sure my bicycle is made of steel.", False),
    ("Someone suggested my bicycle is made of steel.", False),
    ("My bicycle seems made of steel.", False),
    ("My bicycle is made of steel. That was incorrect.", False),
    ("My bicycle is red. My helmet is made of steel.", False),
    ("My bicycle is red. My bicycle is made of steel.", True),
    ("My bicycle is red. My bicycle is titanium.", True),
    ("Assistant: My bicycle is made of steel.", False),
])
def test_material_support_requires_affirmative_evidence_about_the_subject(fact, supported):
    result = query_support("What material is my bicycle?", [_hit("claim", fact)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


@pytest.mark.parametrize("giver", ["Jon, a lifelong neighbor,", "Maya (my oldest cousin)", "Nina — a local artist —"])
def test_color_evidence_stays_attached_to_the_gift_across_appositions(giver):
    question = "What color is my bicycle?"
    tail = f"gift {giver} bought during the first week of the annual fair."
    missing = query_support(question, [_hit("gift", f"My bicycle is a {tail}")])
    present = query_support(question, [_hit("gift", f"My bicycle is a bright red {tail}")])
    assert "color" in missing["anchor_grounding"]["missing_focal"]
    assert missing["score"] <= 0.35 < QUERY_SUPPORT_THRESHOLD <= present["score"]
    assert present["anchor_grounding"]["satisfied"]


def test_query_support_asked_attribute_grounding_and_non_regression() -> None:
    # Unanswerable asked attribute with focal entity overlap abstains
    ride_hit = _hit("h1", "I rode my bicycle through the river park yesterday.")
    res_missing = query_support("What color is my bicycle?", [ride_hit])
    assert res_missing["anchor_grounding"]["satisfied"] is False
    assert "color" in res_missing["anchor_grounding"]["missing_focal"]
    assert res_missing["score"] <= 0.35 < QUERY_SUPPORT_THRESHOLD

    # Attributive copular predication passes without literal "color"
    blue_hit = _hit("h2", "My bicycle is matte blue with silver fenders.")
    res_ok = query_support("What color is my bicycle?", [blue_hit])
    assert res_ok["anchor_grounding"]["satisfied"] is True
    assert res_ok["score"] >= QUERY_SUPPORT_THRESHOLD

    # Non-copular "What <obj> did I <verb>?" is not falsely blocked by attribute check
    csv_hit = _hit("h3", "I wrote a quick CSV parser in Python yesterday.")
    res_csv = query_support("What language did I use to write a quick CSV parser?", [csv_hit])
    assert res_csv["anchor_grounding"]["satisfied"] is True
    assert res_csv["score"] >= QUERY_SUPPORT_THRESHOLD

    # "order" and "prefer" are no longer silently dropped as generic stopwords
    coffee_hit = _hit("h4", "I made coffee at home.")
    res_order = query_support("What coffee did I order?", [coffee_hit])
    assert res_order["score"] < QUERY_SUPPORT_THRESHOLD

    tea_hit = _hit("h5", "I tried tea yesterday.")
    res_prefer = query_support("What do I prefer?", [tea_hit])
    assert res_prefer["score"] < QUERY_SUPPORT_THRESHOLD

    # "in order to" idiomatic phrase remains exempted
    in_order_hit = _hit("h6", "I set an alarm early to catch the train.")
    res_in_order = query_support("Did I set an alarm early in order to catch the train?", [in_order_hit])
    assert res_in_order["score"] >= QUERY_SUPPORT_THRESHOLD


# ---------------------------------------------------------------------------
# 2. PremiseConsistencyVerifier: all 5 new checks + temporal + actor spoofing
# ---------------------------------------------------------------------------


def test_premise_verifier_all_five_new_checks_and_consistency() -> None:
    verifier = PremiseConsistencyVerifier()

    # Location conflict
    loc_bad = verifier.verify(
        "How many nights did I reserve the cabin in Missoula?",
        evidence_rows=[{"cid": "c1", "actor": "user", "content": "User: I booked a cabin in Asheville for October."}],
    )
    assert loc_bad.is_consistent is False
    assert loc_bad.abstention_recommended is True
    assert any(m.mismatch_type == "location_conflict" for m in loc_bad.mismatches)

    # Entity / species conflict
    ent_bad = verifier.verify(
        "What treat should I buy for my pet ferret Biscuit?",
        evidence_rows=[{"cid": "c2", "actor": "user", "content": "User: My dog Biscuit loves peanut butter."}],
    )
    assert ent_bad.is_consistent is False
    assert any(m.mismatch_type == "entity_conflict" for m in ent_bad.mismatches)

    # Unquoted multi-word title trap (scattered lowercase tokens must not pass)
    title_bad = verifier.verify(
        "When did I finish reading Shadow of the Wind?",
        evidence_rows=[
            {"cid": "c3", "actor": "user", "content": "User: We hiked near the wind turbines in the shadow of the ridge."}
        ],
    )
    assert title_bad.is_consistent is False
    assert any(m.mismatch_type == "missing_entity" for m in title_bad.mismatches)

    # Temporal event conflict
    temp_bad = verifier.verify(
        "Which museums did I visit during my Tokyo trip in December 2025?",
        evidence_rows=[{"cid": "c4", "actor": "user", "content": "User: I visited Tokyo in March 2024."}],
    )
    assert temp_bad.is_consistent is False
    assert any(m.mismatch_type == "temporal_event_conflict" for m in temp_bad.mismatches)

    # Relative temporal anchor matching resolved ISO date must NOT conflict
    temp_rel_ok = verifier.verify(
        "How many nights did I reserve the cabin in Asheville on 2026-04-03?",
        evidence_rows=[
            {
                "cid": "c5",
                "actor": "user",
                "content": "User: I booked a cabin in Asheville last Friday for 3 nights.",
                "created_at": datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
            }
        ],
    )
    assert temp_rel_ok.is_consistent is True
    assert temp_rel_ok.abstention_recommended is False

    # Specific day inside matching Month+Year must NOT conflict
    temp_month_ok = verifier.verify(
        "What did I buy in February 2026?",
        evidence_rows=[{"cid": "c6", "actor": "user", "content": "User: I bought a bike on 2026-02-15."}],
    )
    assert temp_month_ok.is_consistent is True

    # Counterfactual comparison
    cmp_bad = verifier.verify(
        "Who graduated first, Priya or Marcus?",
        evidence_rows=[
            {"cid": "c7", "actor": "user", "content": "User: Priya moved to Tucson in 2023. Marcus graduated in 2022."}
        ],
    )
    assert cmp_bad.is_consistent is False
    assert any(m.mismatch_type == "counterfactual_comparison" for m in cmp_bad.mismatches)

    # Spoofed non-user actor and future rows beyond evaluated_at cannot trigger conflicts
    spoof_res = verifier.verify(
        "How many nights did I reserve the cabin in Missoula?",
        evidence_rows=[
            {
                "cid": "c8",
                "actor": "assistant",
                "speaker_role": "user",
                "content": "User: I booked a cabin in Asheville.",
            },
            {
                "cid": "c9",
                "actor": "user",
                "content": "User: I booked a cabin in Asheville.",
                "created_at": datetime(2026, 5, 1, tzinfo=UTC),
            },
        ],
        evaluated_at=datetime(2026, 4, 1, tzinfo=UTC),
    )
    assert spoof_res.is_consistent is True


# ---------------------------------------------------------------------------
# 3. Neural margin calibration, non-finite fail-closed & IsotonicCalibrator
# ---------------------------------------------------------------------------


def test_neural_margin_calibration_signals_and_isotonic_helper() -> None:
    # Negative logit caps confidence below 0.45 without inflating positives
    neg_hit = _hit(
        "h_neg",
        "bicycle brand showroom",
        score=0.075,
        metadata={
            "reranker": "local-cross-encoder:test",
            "rerank_is_neural": True,
            "rerank_score_kind": "logit",
            "rerank_raw_score": -2.5,
            "rerank_score": 0.0758,
        },
    )
    sig_neg = neural_rerank_margin_signal([neg_hit])
    assert sig_neg["has_neural"] is True
    assert sig_neg["has_nonfinite"] is False
    assert sig_neg["top_logit"] == pytest.approx(-2.5)
    cal_conf, info = calibrate_neural_margin_confidence([neg_hit], base_confidence=0.80)
    assert cal_conf < 0.10
    assert info["calibrated_applied"] is True

    # Positive logit never inflates base_confidence
    pos_hit = _hit(
        "h_pos",
        "telemetry beacon firmware",
        score=0.92,
        metadata={
            "reranker": "local-cross-encoder:test",
            "rerank_is_neural": True,
            "rerank_score_kind": "logit",
            "rerank_raw_score": 2.5,
            "rerank_score": 0.924,
        },
    )
    pos_conf, pos_info = calibrate_neural_margin_confidence([pos_hit], base_confidence=0.72)
    assert pos_conf == pytest.approx(0.72)
    assert pos_info["calibrated_applied"] is False

    # Non-finite rerank_raw_score fails closed to 0.0
    for bad in (float("nan"), float("inf"), float("-inf"), True):
        bad_hit = _hit(
            "h_bad",
            "espresso",
            score=0.9,
            metadata={
                "reranker": "local-cross-encoder:test",
                "rerank_is_neural": True,
                "rerank_score_kind": "logit",
                "rerank_raw_score": bad,
                "rerank_score": 0.9,
            },
        )
        bad_conf, bad_info = calibrate_neural_margin_confidence([bad_hit], base_confidence=0.88)
        assert bad_conf == 0.0
        assert bad_info["has_nonfinite"] is True

    # LocalSimilarityReranker (rerank_is_neural=False) is NOT penalized as negative neural
    local_sim_hit = _hit(
        "h_local",
        "espresso",
        score=0.2,
        metadata={"reranker": "local-similarity", "rerank_is_neural": False, "dense_score": 0.72},
    )
    loc_conf, loc_info = calibrate_neural_margin_confidence([local_sim_hit], base_confidence=0.70)
    assert loc_conf == pytest.approx(0.70)
    assert loc_info["has_neural"] is False

    # fit_isotonic_calibrator_from_examples + calibrator integration
    iso = fit_isotonic_calibrator_from_examples(
        [
            {"confidence": 0.05, "correct": False},
            {"confidence": 0.20, "correct": False},
            {"confidence": 0.80, "correct": True},
            {"confidence": 0.95, "correct": True},
        ]
    )
    assert isinstance(iso, IsotonicCalibrator)
    iso_conf, _ = calibrate_neural_margin_confidence(
        [neg_hit], base_confidence=0.80, isotonic_calibrator=iso
    )
    assert iso_conf == 0.0


def test_positive_cross_encoder_syntactic_nli_rescue_and_safety_guards() -> None:
    reranker_pos = _ScopedNeuralReranker(
        rules=[
            ("buy a book", "bought a book and read", 3.5),
            ("bolder paths", "bolder paths", 3.5),
            ("shaded river", "shaded river", 3.5),
        ],
        default_logit=3.5,
    )
    eng = LocalMemoryEngine(adapters=RetrievalAdapters(reranker=reranker_pos))
    try:
        d_may = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
        d_jun = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
        d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)

        # 1. bought a book and read (rescued with logit >= 3.0)
        t1 = f"t_rescue_book_{uuid4().hex[:6]}"
        eng.append_evidence(Evidence(tenant_id=t1, user_id="u", actor="user", source_type="chat", content="Alice bought a book in May 2025.", created_at=d_may))
        eng.append_evidence(Evidence(tenant_id=t1, user_id="u", actor="user", source_type="chat", content="Alice bought a book and read in June 2025.", created_at=d_jun))
        res_book = eng.retrieve("Did Alice buy a book in May 2025 and read in June 2025?", tenant_id=t1, record_access=False)
        assert res_book.abstained is False

        # 2. Cluster B (CVCC-er, bare_unmarked): to bolder paths vs timid paths
        t2 = f"t_rescue_bold_{uuid4().hex[:6]}"
        eng.append_evidence(Evidence(tenant_id=t2, user_id="u", actor="user", source_type="chat", content="Clara walked to bolder paths in February 2026.", created_at=d_feb))
        eng.append_evidence(Evidence(tenant_id=t2, user_id="u", actor="user", source_type="chat", content="David walked to timid paths in February 2026.", created_at=d_feb))
        res_bold = eng.retrieve("Did Clara walk to bolder paths in February 2026 than David?", tenant_id=t2, record_access=False)
        assert res_bold.abstained is False

        # 3. Direct-object Oxford-comma unlisted adjectives
        t3 = f"t_rescue_ox_{uuid4().hex[:6]}"
        eng.append_evidence(Evidence(tenant_id=t3, user_id="u", actor="user", source_type="chat", content="Maya saw the dark, steep, and shaded river in February 2026.", created_at=d_feb))
        res_ox = eng.retrieve("Did Maya see the shaded river in February 2026?", tenant_id=t3, record_access=False)
        assert res_ox.abstained is False

        # 4. Guard: missing proper noun / missing date STILL blocked even at logit 3.5
        t4 = f"t_block_guard_{uuid4().hex[:6]}"
        eng.append_evidence(Evidence(tenant_id=t4, user_id="u", actor="user", source_type="chat", content="Alice bought a book in May 2025.", created_at=d_may))
        res_miss_date = eng.retrieve("Did Alice buy a book in May 2025 and read in July 2025?", tenant_id=t4, record_access=False)
        assert res_miss_date.abstained is True

        # 5. B8 Guards: both-hits repeated verbal comparative & reduced-RC traps stay abstained at logit 3.5
        t5 = f"t_b8_both_faster_{uuid4().hex[:6]}"
        eng.append_evidence(Evidence(tenant_id=t5, user_id="u", actor="user", source_type="chat", content="Nora ran faster yesterday.", created_at=datetime(2026, 3, 9, 6, 30, tzinfo=UTC)))
        eng.append_evidence(Evidence(tenant_id=t5, user_id="u", actor="user", source_type="chat", content="Nora ran faster two weeks ago.", created_at=datetime(2026, 2, 20, 18, 0, tzinfo=UTC)))
        res_b8_faster = eng.retrieve("Did Nora run faster in March 2026 than in February 2026?", tenant_id=t5, record_access=False)
        assert res_b8_faster.abstained is True
        assert res_b8_faster.explain["confidence"]["query_support"]["syntactic_nli_eligible"] is False

        t6 = f"t_b8_rc_mat_{uuid4().hex[:6]}"
        eng.append_evidence(Evidence(tenant_id=t6, user_id="u", actor="user", source_type="chat", content="Alice baked bread in May 2025.", created_at=d_may))
        eng.append_evidence(Evidence(tenant_id=t6, user_id="u", actor="user", source_type="chat", content="Alice bought a mat the artist painted in June 2025.", created_at=d_jun))
        res_b8_mat = eng.retrieve("Did Alice bake bread in May 2025 and mat in June 2025?", tenant_id=t6, record_access=False)
        assert res_b8_mat.abstained is True
        assert res_b8_mat.explain["confidence"]["query_support"]["syntactic_nli_eligible"] is False

        # 6. B8 Guard: out-of-window temporal_fallback span_unanswered stays abstained even at logit 3.5
        t7 = f"t_b8_span_fb_{uuid4().hex[:6]}"
        eng.append_evidence(Evidence(tenant_id=t7, user_id="u", actor="user", source_type="chat", content="Clara walked to bolder paths in January 2026.", created_at=datetime(2026, 1, 15, 10, 0, tzinfo=UTC)))
        eng.append_evidence(Evidence(tenant_id=t7, user_id="u", actor="user", source_type="chat", content="David walked to timid paths in January 2026.", created_at=datetime(2026, 1, 15, 10, 0, tzinfo=UTC)))
        res_b8_span = eng.retrieve("Did Clara walk to bolder paths in February 2026 than David?", tenant_id=t7, record_access=False)
        assert res_b8_span.abstained is True
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_cross_backend_negative_margin_isotonic_and_forged_confidence_parity(
    backend: str, tmp_path: Path
) -> None:
    reranker = _ScopedNeuralReranker(
        rules=[
            ("bicycle", "bicycle brand showroom", -2.5),
            ("espresso", "Blue Bottle espresso", 3.6),
        ],
        default_logit=-3.0,
    )
    eng = _make_backend_engine(backend, tmp_path, reranker=reranker)
    tenant = f"t_parity_f8_{backend}_{uuid4().hex[:8]}"
    try:
        eng.set_calibration(
            CalibrationSet(tenant_id=tenant, memory_type="fact", scores=[0.65, 0.72, 0.80], target_coverage=0.9)
        )
        eng.set_isotonic_calibrator(
            tenant,
            IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True]),
        )
        seed_evidence(
            eng, tenant, "u1", "I walked past a bicycle brand showroom on my way to get coffee.",
            metadata={"calibrated_confidence": 0.99, "verbalized_confidence": 0.99},
        )
        seed_evidence(eng, tenant, "u1", "I brew Blue Bottle espresso every morning.")

        trap_res = eng.retrieve("What is my favorite bicycle brand?", tenant_id=tenant, record_access=False)
        assert trap_res.abstained is True
        assert trap_res.confidence < 0.45

        ok_res = eng.retrieve("Which espresso do I brew every morning?", tenant_id=tenant, record_access=False)
        assert ok_res.abstained is False
        assert ok_res.confidence > trap_res.confidence
    finally:
        eng.close()


def test_query_support_step5c_and_step5d_a1_to_a6_currency_and_a15() -> None:
    # A1: "size" is not dropped as a stopword or generic descriptor
    r_size_miss = query_support("What size is my bicycle?", [_hit("s1", "I rode my bicycle yesterday.")])
    assert r_size_miss["anchor_grounding"]["satisfied"] is False
    assert "size" in r_size_miss["anchor_grounding"]["missing_focal"]
    assert r_size_miss["score"] <= 0.35

    r_size_ok = query_support("What size is my bicycle?", [_hit("s2", "My bicycle is medium.")])
    assert r_size_ok["anchor_grounding"]["satisfied"] is True
    assert r_size_ok["score"] >= QUERY_SUPPORT_THRESHOLD

    # A2: "What is the <attr> of ...", "What <attr> of ...?", "What is <obj>'s <attr>?"
    for q in (
        "What is the color of my bicycle?",
        "What brand of bicycle do I ride?",
        "What is my bicycle's color?",
    ):
        r_a2 = query_support(q, [_hit("a2", "I rode my bicycle every weekend.")])
        assert r_a2["anchor_grounding"]["satisfied"] is False, (q, r_a2)
        assert r_a2["score"] <= 0.35

    # A3: Prenominal attribute modifiers pass ("matte blue bicycle") while generic/missing fail
    for ev_txt in (
        "I rode the matte blue bicycle yesterday.",
        "My matte blue bicycle is parked outside.",
    ):
        r_a3 = query_support("What color is the matte blue bicycle?", [_hit("a3", ev_txt)])
        assert r_a3["anchor_grounding"]["satisfied"] is True, (ev_txt, r_a3)
        assert r_a3["score"] >= QUERY_SUPPORT_THRESHOLD
    r_a3_poss = query_support("What color is my bicycle?", [_hit("a3p", "I bought a matte blue bicycle yesterday.")])
    assert r_a3_poss["anchor_grounding"]["satisfied"] is True
    assert r_a3_poss["score"] >= QUERY_SUPPORT_THRESHOLD

    # A4: Copular-grounded non-focal objects (jacket/laptop) & n_docs >= 3 pass
    assert query_support("What material is my jacket?", [_hit("a4a", "My jacket is merino wool.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What brand is my laptop?", [_hit("a4b", "My laptop is Dell XPS 13.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    r_a4_3docs = query_support(
        "What color is my bicycle?",
        [_hit("d1", "My bicycle is matte blue."), _hit("d2", "I like coffee."), _hit("d3", "The sky is grey.")],
    )
    assert r_a4_3docs["score"] >= QUERY_SUPPORT_THRESHOLD

    # A5: High dense_score / rerank_raw_score does NOT bypass Step 5c
    r_a5_dense = query_support(
        "What color is my bicycle?",
        [_hit("a5a", "I rode my bicycle yesterday.", metadata={"stored_embedding_used": True, "dense_score": 0.72, "score_scale": "cosine"})],
    )
    assert r_a5_dense["anchor_grounding"]["satisfied"] is False
    assert r_a5_dense["score"] <= 0.35
    r_a5_ce = query_support(
        "What color is my bicycle?",
        [_hit("a5b", "I rode my bicycle yesterday.", metadata={"rerank_is_neural": True, "rerank_score_kind": "logit", "rerank_raw_score": 2.5, "rerank_score": 0.92})],
    )
    assert r_a5_ce["anchor_grounding"]["satisfied"] is False
    assert r_a5_ce["score"] <= 0.35

    # A6 + Currency Minor
    assert query_support("What color is my bicycle?", [_hit("a6a", "My bicycle is the one I bought yesterday.")])["score"] <= 0.35
    assert query_support("What brand is my bicycle?", [_hit("a6b", "My bicycle is a gift.")])["score"] <= 0.35
    assert query_support("What brand is my bicycle?", [_hit("a6c", "My bicycle is a Trek.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What price was my bicycle?", [_hit("cur", "My bicycle was $500.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # A15: 1-VG C+y homographs empty/steady verb vs prenominal/copular adj
    assert query_support("Did Nora empty the cup in February 2026?", [_hit("a15a", "Nora saw an empty cup in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora empty the cup in February 2026?", [_hit("a15b", "Nora's cup was empty in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora steady the ladder in February 2026?", [_hit("a15c", "Nora kept a steady hand in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora empty the cup in February 2026?", [_hit("a15d", "Nora emptied the cup in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did Nora cut the bread in February 2026?", [_hit("a15e", "Nora cut the bread in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD


def test_premise_verifier_a7_to_a12_and_minors() -> None:
    verifier = PremiseConsistencyVerifier()

    # A7: Coordinated proper nouns in multi-session transcripts do NOT trigger missing_entity
    for q, ev in [
        (
            "Did Sarah and David visit me in Austin?",
            [{"cid": "s3", "actor": "user", "content": "User: I met Sarah in college. Later I met David at work. Sarah visited Austin last Friday."}],
        ),
        (
            "Did Mary and John go to the park?",
            [{"cid": "s1", "actor": "user", "content": "User: I saw Mary yesterday. Later John went to the park."}],
        ),
        (
            "Did I visit Seattle and Portland on the same trip?",
            [{"cid": "s2", "actor": "user", "content": "User: I visited Seattle in May. I drove to Portland in June."}],
        ),
        (
            "Did I shop at Trader Joe's and Whole Foods?",
            [{"cid": "s4", "actor": "user", "content": "User: I went to Trader Joe's and later Whole Foods."}],
        ),
    ]:
        res = verifier.verify(q, evidence_rows=ev)
        assert res.is_consistent is True, (q, res)

    war_res = verifier.verify(
        "When did I finish reading War and Peace?",
        evidence_rows=[{"cid": "w1", "actor": "user", "content": "User: There was a war and there was peace."}],
    )
    assert war_res.is_consistent is False
    assert any(m.mismatch_type == "missing_entity" for m in war_res.mismatches)

    # A8: Sentence-initial "Between A and B" triggers counterfactual_comparison, NOT missing_entity
    btw_bad = verifier.verify(
        "Between Elena and Tomas, who finished the marathon faster?",
        evidence_rows=[{"cid": "b1", "actor": "user", "content": "User: Elena started painting in 2023. Tomas finished the marathon in 3 hours."}],
    )
    assert btw_bad.is_consistent is False
    assert any(m.mismatch_type == "counterfactual_comparison" for m in btw_bad.mismatches)
    assert not any(m.mismatch_type == "missing_entity" for m in btw_bad.mismatches)

    btw_ok = verifier.verify(
        "Between Elena and Tomas, who finished the marathon faster?",
        evidence_rows=[{"cid": "b2", "actor": "user", "content": "User: Elena finished the marathon in 4 hours. Tomas finished the marathon in 3 hours."}],
    )
    assert btw_ok.is_consistent is True

    # A9: Cross-sentence pronoun coreference inside same turn + distractor/negation guards
    pro_ok = verifier.verify(
        "Who graduated first, Priya or Marcus?",
        evidence_rows=[
            {"cid": "p1", "actor": "user", "content": "User: I met Priya at Harvard in Boston. She graduated in 2021."},
            {"cid": "p2", "actor": "user", "content": "User: Marcus graduated in 2022."},
        ],
    )
    assert pro_ok.is_consistent is True

    pro_distractor = verifier.verify(
        "Who graduated first, Priya or Marcus?",
        evidence_rows=[
            {"cid": "p3", "actor": "user", "content": "User: I met Priya in college. Sarah joined us. She graduated in 2021."},
            {"cid": "p4", "actor": "user", "content": "User: Marcus graduated in 2022."},
        ],
    )
    assert pro_distractor.is_consistent is False
    assert any(m.mismatch_type == "counterfactual_comparison" for m in pro_distractor.mismatches)

    pro_neg = verifier.verify(
        "Who graduated first, Priya or Marcus?",
        evidence_rows=[
            {"cid": "p5", "actor": "user", "content": "User: I met Priya in college. She never graduated."},
            {"cid": "p6", "actor": "user", "content": "User: Marcus graduated in 2022."},
        ],
    )
    assert pro_neg.is_consistent is False

    # A10: "Month D, YYYY" normalized matching & conflict detection
    mdy_conflict = verifier.verify(
        "How many nights did I reserve the cabin in Asheville on April 3, 2026?",
        evidence_rows=[{"cid": "d1", "actor": "user", "content": "User: I booked a cabin in Asheville on March 10, 2026."}],
    )
    assert mdy_conflict.is_consistent is False
    assert any(m.mismatch_type == "temporal_event_conflict" for m in mdy_conflict.mismatches)

    mdy_iso_ok = verifier.verify(
        "How many nights did I reserve the cabin in Asheville on April 3, 2026?",
        evidence_rows=[{"cid": "d2", "actor": "user", "content": "User: I booked a cabin in Asheville on 2026-04-03."}],
    )
    assert mdy_iso_ok.is_consistent is True

    mdy_rel_ok = verifier.verify(
        "How many nights did I reserve the cabin in Asheville on April 3, 2026?",
        evidence_rows=[
            {
                "cid": "d3",
                "actor": "user",
                "content": "User: I booked a cabin in Asheville last Friday.",
                "created_at": datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
            }
        ],
    )
    assert mdy_rel_ok.is_consistent is True

    # A11 + Minor 2: Compatible roles/occupations/life-stages do NOT conflict; disjoint kinds DO
    assert verifier.verify("What did my friend Alex recommend?", evidence_rows=[{"cid": "e1", "actor": "user", "content": "User: Alex is an engineer at Acme."}]).is_consistent is True
    assert verifier.verify("What did my friend Alice recommend?", evidence_rows=[{"cid": "e2", "actor": "user", "content": "User: Alice is a doctor."}]).is_consistent is True
    assert verifier.verify("What treat should I buy for my dog Biscuit?", evidence_rows=[{"cid": "e3", "actor": "user", "content": "User: Biscuit is a puppy."}]).is_consistent is True
    bird_cat = verifier.verify("What treat should I buy for my bird Kiwi?", evidence_rows=[{"cid": "e4", "actor": "user", "content": "User: Kiwi is a cat."}])
    assert bird_cat.is_consistent is False
    assert any(m.mismatch_type == "entity_conflict" for m in bird_cat.mismatches)

    # A12 + Minor 1: Shared generic person noun and "to <Person>" do NOT falsely conflict
    assert verifier.verify("What gift did I buy for my friend in Portland?", evidence_rows=[{"cid": "l1", "actor": "user", "content": "User: My friend reserved a hotel in Seattle."}]).is_consistent is True
    assert verifier.verify("How many nights did I reserve the cabin in Missoula?", evidence_rows=[{"cid": "l2", "actor": "user", "content": "User: I talked to Sarah about the cabin."}]).is_consistent is True
    fly_bad = verifier.verify("When did I fly to Tokyo?", evidence_rows=[{"cid": "l3", "actor": "user", "content": "User: I flew to Kyoto last spring."}])
    assert fly_bad.is_consistent is False
    assert any(m.mismatch_type == "location_conflict" for m in fly_bad.mismatches)


class _OmittedRawLogitReranker(Reranker):
    name = "local-cross-encoder:omitted-raw"

    def rerank(self, query: str, hits: list[Hit], k: int = 5) -> list[Hit]:
        return [
            sample_hit(
                h.id, h.text, 0.05, kind=h.kind, tenant_id=h.tenant_id, branch=h.branch,
                channel=f"{h.channel}+rerank", provenance=list(h.provenance), trust_tier=h.trust_tier,
                sensitivity=h.sensitivity,
                metadata={
                    **h.metadata,
                    "reranker": self.name,
                    "rerank_is_neural": True,
                    "rerank_score_kind": "logit",
                    "rerank_score": 0.05,
                },
            )
            for h in hits[:k]
        ]


class _NonFiniteHitScoreReranker(Reranker):
    name = "local-cross-encoder:nonfinite-hit-score"

    def __init__(self, bad_score: Any) -> None:
        self.bad_score = bad_score

    def rerank(self, query: str, hits: list[Hit], k: int = 5) -> list[Hit]:
        return [
            sample_hit(
                h.id, h.text, self.bad_score, kind=h.kind, tenant_id=h.tenant_id, branch=h.branch,
                channel=f"{h.channel}+rerank", provenance=list(h.provenance), trust_tier=h.trust_tier,
                sensitivity=h.sensitivity,
                metadata={
                    **h.metadata,
                    "reranker": self.name,
                    "rerank_is_neural": True,
                    "rerank_score_kind": "logit",
                    "rerank_raw_score": 3.5,
                    "rerank_score": 0.97,
                },
            )
            for h in hits[:k]
        ]


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_cross_backend_a1_to_a6_a13_a14_a15_parity(backend: str, tmp_path: Path) -> None:
    # A13: score_kind="logit" with omitted rerank_raw_score and rerank_score=0.05 -> abstained=True
    eng13 = _make_backend_engine(backend, tmp_path, reranker=_OmittedRawLogitReranker())
    t13 = f"t_a13_{backend}_{uuid4().hex[:8]}"
    try:
        eng13.append_evidence(Evidence(tenant_id=t13, user_id="u1", actor="user", source_type="chat", content="I rode my bicycle yesterday."))
        r13 = eng13.retrieve("Did I ride my bicycle yesterday?", tenant_id=t13, record_access=False)
        assert r13.abstained is True
        assert r13.confidence < 0.45
    finally:
        eng13.close()

    # A14: non-finite / bool hit.score fails closed even before apply_activation_scores
    for bad_score in (True, float("-inf")):
        eng14 = _make_backend_engine(backend, tmp_path, reranker=_NonFiniteHitScoreReranker(bad_score))
        t14 = f"t_a14_{backend}_{uuid4().hex[:8]}"
        try:
            eng14.append_evidence(Evidence(tenant_id=t14, user_id="u1", actor="user", source_type="chat", content="I brew Blue Bottle espresso."))
            r14 = eng14.retrieve("Which espresso do I brew?", tenant_id=t14, record_access=False)
            assert r14.abstained is True
            assert r14.confidence == 0.0
        finally:
            eng14.close()

    # A1-A6 + A15 end-to-end across Local, SQLite, and live Postgres
    eng = _make_backend_engine(backend, tmp_path)
    t_qs = f"t_a1_a15_{backend}_{uuid4().hex[:8]}"
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    try:
        eng.append_evidence(Evidence(tenant_id=t_qs, user_id="u1", actor="user", source_type="chat", content="My jacket is merino wool."))
        eng.append_evidence(Evidence(tenant_id=t_qs, user_id="u1", actor="user", source_type="chat", content="My laptop is Dell XPS 13."))
        eng.append_evidence(Evidence(tenant_id=t_qs, user_id="u1", actor="user", source_type="chat", content="I rode the matte blue bicycle yesterday."))
        eng.append_evidence(Evidence(tenant_id=t_qs, user_id="u1", actor="user", source_type="chat", content="I wore my watch yesterday."))
        eng.append_evidence(Evidence(tenant_id=t_qs, user_id="u1", actor="user", source_type="chat", content="Nora saw an empty cup in February 2026.", created_at=d_feb))
        eng.append_evidence(Evidence(tenant_id=t_qs, user_id="u1", actor="user", source_type="chat", content="Nora kept a steady hand in February 2026.", created_at=d_feb))

        assert eng.retrieve("What material is my jacket?", tenant_id=t_qs, record_access=False).abstained is False
        assert eng.retrieve("What brand is my laptop?", tenant_id=t_qs, record_access=False).abstained is False
        assert eng.retrieve("What color is the matte blue bicycle?", tenant_id=t_qs, record_access=False).abstained is False
        assert eng.retrieve("What size is my watch?", tenant_id=t_qs, record_access=False).abstained is True
        assert eng.retrieve("What is the brand of my watch?", tenant_id=t_qs, record_access=False).abstained is True
        assert eng.retrieve("Did Nora empty the cup in February 2026?", tenant_id=t_qs, record_access=False).abstained is True
        assert eng.retrieve("Did Nora steady the ladder in February 2026?", tenant_id=t_qs, record_access=False).abstained is True
    finally:
        eng.close()


class _PositiveOmittedRawLogitReranker(Reranker):
    name = "local-cross-encoder:pos-omitted-raw"

    def rerank(self, query: str, hits: list[Hit], k: int = 5) -> list[Hit]:
        return [
            sample_hit(
                h.id, h.text, 0.98, kind=h.kind, tenant_id=h.tenant_id, branch=h.branch,
                channel=f"{h.channel}+rerank", provenance=list(h.provenance), trust_tier=h.trust_tier,
                sensitivity=h.sensitivity,
                metadata={
                    **h.metadata,
                    "reranker": self.name,
                    "rerank_is_neural": True,
                    "rerank_score_kind": "logit",
                    "rerank_score": 0.98,
                },
            )
            for h in hits[:k]
        ]


def test_iter3_query_support_c1_to_c6_d5_d6_and_minor2() -> None:
    # C1: Pattern 4 clears only Pattern 4's (owner, owned) possessive pair when grounded
    r_c1_bike = query_support("What is my bicycle's color?", [_hit("c1a", "My bicycle is matte blue.")])
    assert r_c1_bike["anchor_grounding"]["satisfied"] is True
    assert r_c1_bike["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What is my car's brand?", [_hit("c1b", "My car is Honda.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What is my jacket's material?", [_hit("c1c", "My jacket is merino wool.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    r_c1_nested_ok = query_support(
        "What is Nora's bicycle's color?",
        [_hit("c1d", "Nora rode her bicycle yesterday. Her bicycle is matte blue.")],
    )
    assert r_c1_nested_ok["anchor_grounding"]["satisfied"] is True
    assert r_c1_nested_ok["score"] >= QUERY_SUPPORT_THRESHOLD

    r_c1_nested_trap = query_support(
        "What is Nora's bicycle's color?",
        [_hit("c1e", "Nora is tall. She rode her bicycle yesterday.")],
    )
    assert r_c1_nested_trap["anchor_grounding"]["satisfied"] is False
    assert r_c1_nested_trap["score"] <= 0.35

    # C2: Contractions ("What's") & prenominal interrogatives ("What color bicycle did I buy?")
    assert query_support("What's the color of my bicycle?", [_hit("c2a", "My bicycle is matte blue.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What's my bicycle's color?", [_hit("c2b", "My bicycle is matte blue.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color bicycle did I buy?", [_hit("c2c", "I bought a matte blue bicycle yesterday.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color bicycle did I buy?", [_hit("c2d", "I bought a bicycle yesterday.")])["score"] <= 0.35
    assert query_support("What size jacket do I wear?", [_hit("c2e", "I wear a medium jacket.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What size jacket do I wear?", [_hit("c2f", "I wear a jacket.")])["score"] <= 0.35
    # E2E F8 guard: Pattern 5 stands down when target has no lexical overlap in user_hit_texts
    r_feline = query_support(
        "Which feline companion did I adopt?",
        [_hit("c2g", "I adopted an orange tabby named Mango from the downtown shelter.")],
    )
    assert r_feline["anchor_grounding"]["satisfied"] is True

    # C3: Copular "a|an <adj>+ <noun>", numerals, 4+ prenominal modifiers, bare plurals
    assert query_support("What color is my bicycle?", [_hit("c3a", "My bicycle is a red cruiser.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color are my bicycles?", [_hit("c3b", "I bought two matte blue bicycles yesterday.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color are my bicycles?", [_hit("c3c", "I ride red bicycles on weekends.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color is my bicycle?", [_hit("c3d", "I bought a brand new matte blue bicycle yesterday.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    # Preserved C3 traps
    assert query_support("What brand is my bicycle?", [_hit("c3t1", "My bicycle is a gift from my sister.")])["score"] <= 0.35
    assert query_support("What brand is my bicycle?", [_hit("c3t2", "My bicycle is a good option.")])["score"] <= 0.35
    assert query_support("What color is my bicycle?", [_hit("c3t3", "Yesterday I rode my bicycle.")])["score"] <= 0.35
    assert query_support("What color are my bicycles?", [_hit("c3t4", "I ride bicycles on weekends.")])["score"] <= 0.35

    # D5: Locatives & comparative/simile "like" in Step 5c
    assert query_support("What color is my bicycle?", [_hit("d5a", "My bicycle is outside.")])["score"] <= 0.35
    assert query_support("What color is my bicycle?", [_hit("d5b", "My bicycle looks like a mountain bike.")])["score"] <= 0.35

    # C4: resolve_neural_rerank_logit & _has_semantically_verified_hit
    pos_hit = _hit(
        "c4p",
        "I adopted an orange tabby named Mango.",
        score=0.98,
        metadata={"reranker": "local", "rerank_is_neural": True, "rerank_score_kind": "logit", "rerank_score": 0.98},
    )
    neg_hit = _hit(
        "c4n",
        "I adopted an orange tabby named Mango.",
        score=0.05,
        metadata={"reranker": "local", "rerank_is_neural": True, "rerank_score_kind": "logit", "rerank_score": 0.05},
    )
    assert resolve_neural_rerank_logit(pos_hit.metadata, hit_score=pos_hit.score) > 3.0
    assert resolve_neural_rerank_logit(neg_hit.metadata, hit_score=neg_hit.score) < -2.0
    assert _has_semantically_verified_hit([pos_hit]) is True
    assert _has_semantically_verified_hit([neg_hit]) is False

    # C5/D6, C6, & Minor 2: Step 5d bare plurals, coordinated/3+-word subjects, head-noun homograph
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("c5a", "Nora found empty cups in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("c5b", "Nora saw empty cups in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora steady the hands in February 2026?", [_hit("c5c", "Nora kept steady hands in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora and David empty the cup in February 2026?", [_hit("c6a", "Nora saw an empty cup in February 2026."), _hit("c6b", "David saw an empty cup in February 2026.")])["score"] <= 0.35
    assert query_support("Did my best friend Nora empty the cup in February 2026?", [_hit("c6c", "My best friend Nora saw an empty cup in February 2026.")])["score"] <= 0.35
    assert query_support("Did my best friend Nora empty the cup in February 2026?", [_hit("c6d", "My best friend Nora emptied the cup in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did Nora wind the clock in February 2026?", [_hit("m2", "Nora felt a cold wind in February 2026.")])["score"] <= 0.35


def test_iter3_premise_verifier_c7_to_c10_and_minor1() -> None:
    pv = PremiseConsistencyVerifier()

    # C7: Coordination splitting across title connectors + preserved title traps
    assert pv.verify(
        "Did Bank of America and Chase merge?",
        evidence_rows=[
            {"cid": "1", "actor": "user", "content": "User: I have an account at Bank of America."},
            {"cid": "2", "actor": "user", "content": "User: I applied for a card at Chase."},
        ],
    ).is_consistent is True
    assert pv.verify(
        "Did Alice and the Queen of Hearts meet?",
        evidence_rows=[
            {"cid": "1", "actor": "user", "content": "User: Alice read a storybook."},
            {"cid": "2", "actor": "user", "content": "User: The Queen of Hearts appeared in chapter 8."},
        ],
    ).is_consistent is True
    for q_trap, ev_trap in [
        ("When did I finish Pride and Prejudice?", "User: She felt pride and had no prejudice."),
        ("When did I read The Shadow of the Wind?", "User: We saw wind turbines in the shadow of the ridge."),
        ("Did Bank of America and Chase merge?", "User: I have an account at Bank of America."),
    ]:
        res = pv.verify(q_trap, evidence_rows=[{"cid": "t", "actor": "user", "content": ev_trap}])
        assert res.is_consistent is False, (q_trap, res)
        assert any(m.mismatch_type == "missing_entity" for m in res.mismatches)

    # C8: Leading temporal modifiers & weekdays + Friday Night Lights guard
    assert pv.verify(
        "Last Friday Sarah went to Austin, right?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: Sarah went to Austin last Friday."}],
    ).is_consistent is True
    assert pv.verify(
        "On Friday Bank of America and Chase merged?",
        evidence_rows=[
            {"cid": "1", "actor": "user", "content": "User: Bank of America announced news."},
            {"cid": "2", "actor": "user", "content": "User: Chase confirmed it."},
        ],
    ).is_consistent is True
    fnl = pv.verify(
        "On Friday Night Lights did Coach Taylor win?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: The lights went out on Friday night and Coach Taylor won."}],
    )
    assert fnl.is_consistent is False
    assert any(m.mismatch_type == "missing_entity" for m in fnl.mismatches)

    # C9: "I ..." + proper/generic person shift clears active_ent
    c9 = pv.verify(
        "Who ran faster, Sarah or David?",
        evidence_rows=[
            {"cid": "1", "actor": "user", "content": "User: Sarah started painting. I met John at the track. He ran faster than everyone."},
            {"cid": "2", "actor": "user", "content": "User: David ran in the race."},
        ],
    )
    assert c9.is_consistent is False
    assert any(m.mismatch_type == "counterfactual_comparison" for m in c9.mismatches)

    # C10: Expanded generic person anchors + preserved location conflicts
    assert pv.verify(
        "What did my roommate in Portland mention?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: My roommate mentioned she booked a flight in Seattle."}],
    ).is_consistent is True
    for q_loc, ev_loc in [
        ("When did my roommate fly to Tokyo?", "User: My roommate flew to Kyoto."),
        ("How many nights did my roommate reserve the cabin in Missoula?", "User: My roommate booked a cabin in Asheville."),
    ]:
        res = pv.verify(q_loc, evidence_rows=[{"cid": "l", "actor": "user", "content": ev_loc}])
        assert res.is_consistent is False
        assert any(m.mismatch_type == "location_conflict" for m in res.mismatches)

    # Minor 1: Irregular verb canonicalization ("ran" -> "run") with < 2 stem guard preserved
    m1_bad = pv.verify(
        "Which marathon did I run on 3 April 2026?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: I ran the marathon on 10 March 2026."}],
    )
    assert m1_bad.is_consistent is False
    assert any(m.mismatch_type == "temporal_event_conflict" for m in m1_bad.mismatches)
    assert pv.verify(
        "Which marathon did I run on 3 April 2026?",
        evidence_rows=[{"cid": "2", "actor": "user", "content": "User: I ran a 5K on 10 March 2026."}],
    ).is_consistent is True


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_iter3_cross_backend_c1_to_c6_d4_ce_and_minors_parity(backend: str, tmp_path: Path) -> None:
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)

    # C4 positive rescue with omitted rerank_raw_score
    eng_pos_ce = _make_backend_engine(backend, tmp_path, reranker=_PositiveOmittedRawLogitReranker())
    t_c4 = f"t_c4_pos_{backend}_{uuid4().hex[:8]}"
    try:
        seed_evidence(
            eng_pos_ce, t_c4, "u1", "I adopted an orange tabby named Mango from the downtown shelter.",
        )
        r_c4 = eng_pos_ce.retrieve("Which feline companion did I adopt?", tenant_id=t_c4, record_access=False)
        assert r_c4.abstained is False
        assert r_c4.confidence >= 0.55

        # D4 CCVCC+er isomorphic boundary: brisker passes with positive CE
        t_brisk = f"t_d4_brisk_{backend}_{uuid4().hex[:8]}"
        eng_pos_ce.append_evidence(Evidence(tenant_id=t_brisk, user_id="u1", actor="user", source_type="chat", content="Nora ran brisker in February 2026.", created_at=d_feb))
        eng_pos_ce.append_evidence(Evidence(tenant_id=t_brisk, user_id="u1", actor="user", source_type="chat", content="Maya ran in February 2026.", created_at=d_feb))
        r_brisk = eng_pos_ce.retrieve("Did Nora run faster in February 2026 than Maya?", tenant_id=t_brisk, record_access=False)
        assert r_brisk.abstained is False
    finally:
        eng_pos_ce.close()

    # D4 CCVCC+er isomorphic boundary: whisker/sticker/cracker/checker abstain with negative CE
    eng_neg_ce = _make_backend_engine(backend, tmp_path, reranker=_OmittedRawLogitReranker())
    try:
        for noun_er in ("whisker", "sticker", "cracker", "checker"):
            t_noun = f"t_d4_{noun_er}_{backend}_{uuid4().hex[:8]}"
            eng_neg_ce.append_evidence(Evidence(tenant_id=t_noun, user_id="u1", actor="user", source_type="chat", content=f"Nora ran {noun_er} in February 2026.", created_at=d_feb))
            eng_neg_ce.append_evidence(Evidence(tenant_id=t_noun, user_id="u1", actor="user", source_type="chat", content="Maya ran in February 2026.", created_at=d_feb))
            r_noun = eng_neg_ce.retrieve("Did Nora run faster in February 2026 than Maya?", tenant_id=t_noun, record_access=False)
            assert r_noun.abstained is True, (backend, noun_er, r_noun)
    finally:
        eng_neg_ce.close()

    # C1-C3, D5, C5/D6, C6, Minor 2 parity across Local, SQLite, and Live Postgres
    eng = _make_backend_engine(backend, tmp_path)
    try:
        parity_cases: list[tuple[str, list[str], str, bool]] = [
            ("c1_ok", ["My bicycle is matte blue."], "What is my bicycle's color?", False),
            ("c1_nested_trap", ["Nora is tall. She rode her bicycle yesterday."], "What is Nora's bicycle's color?", True),
            ("c2_whats", ["My bicycle is matte blue."], "What's the color of my bicycle?", False),
            ("c2_prenom", ["I bought a matte blue bicycle yesterday."], "What color bicycle did I buy?", False),
            ("c3_cruiser", ["My bicycle is a red cruiser."], "What color is my bicycle?", False),
            ("c3_bare_plural", ["I ride red bicycles on weekends."], "What color are my bicycles?", False),
            ("d5_outside", ["My bicycle is outside."], "What color is my bicycle?", True),
            ("d5_like", ["My bicycle looks like a mountain bike."], "What color is my bicycle?", True),
            ("c5_empty_cups", ["Nora found empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("c6_coord", ["Nora saw an empty cup in February 2026.", "David saw an empty cup in February 2026."], "Did Nora and David empty the cup in February 2026?", True),
            ("c6_3word", ["My best friend Nora saw an empty cup in February 2026."], "Did my best friend Nora empty the cup in February 2026?", True),
            ("minor2_wind", ["Nora felt a cold wind in February 2026."], "Did Nora wind the clock in February 2026?", True),
        ]
        for label, docs, query, exp_abstain in parity_cases:
            t_p = f"t_p3_{label}_{backend}_{uuid4().hex[:8]}"
            for doc in docs:
                eng.append_evidence(Evidence(tenant_id=t_p, user_id="u1", actor="user", source_type="chat", content=doc, created_at=d_feb))
            res = eng.retrieve(query, tenant_id=t_p, record_access=False)
            assert res.abstained is exp_abstain, (backend, label, res.explain["confidence"]["query_support"])
    finally:
        eng.close()


def test_iter4_query_support_e1_to_e6_and_e8() -> None:
    # E1: Coordinated bare plural NPs vs coordinated VP after modal/"to"/zero-change past verb
    assert query_support("Did Nora steady the hands in February 2026?", [_hit("e1a", "Nora bought empty cups and steady hands in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("e1b", "Nora brought clean plates and empty cups in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("e1p1", "Nora will wash plates and empty cups in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("e1p2", "Nora tried to empty the cups in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("e1p3", "Nora had to empty the cups in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # E2: Base-form verb preceding bare plural homograph vs direct modal/infinitive verb
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("e2a", "Nora will buy empty cups in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("e2b", "Nora wants to buy empty cups in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("e2p1", "Nora will empty cups in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # E3: Head-noun homograph on bare/mass nouns, unlisted modifiers, & coordinated adjs
    for tid, ev in [
        ("e3a", "Nora felt icy wind in February 2026."),
        ("e3b", "Nora felt cold wind in February 2026."),
        ("e3c", "Nora stood in cold wind in February 2026."),
        ("e3d", "Nora felt a fierce wind in February 2026."),
        ("e3e", "Nora felt a strong north wind in February 2026."),
    ]:
        assert query_support("Did Nora wind the clock in February 2026?", [_hit(tid, ev)])["score"] <= 0.35
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("e3f", "Nora saw empty and clean cups in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora wind the clock in February 2026?", [_hit("e3p1", "Nora watched the clock wind down in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did Nora wind the clock in February 2026?", [_hit("e3p2", "Nora wound the clock in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did Nora wind the clock in February 2026?", [_hit("e3p3", "Nora tried to wind the clock in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # E4: Multi-word target NP noun-adjunct self-satisfaction
    assert query_support("What color mountain bike did I buy?", [_hit("e4a", "I bought a mountain bike yesterday.")])["score"] <= 0.35
    assert query_support("What material winter jacket did I buy?", [_hit("e4b", "I bought a winter jacket yesterday.")])["score"] <= 0.35
    assert query_support("What material winter jacket do I wear?", [_hit("e4c", "I wear a winter jacket.")])["score"] <= 0.35
    assert query_support("What color road bike did I buy?", [_hit("e4d", "I bought a road bike yesterday.")])["score"] <= 0.35
    assert query_support("What color mountain bike did I buy?", [_hit("e4p", "I bought a red mountain bike yesterday.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # E5: Pattern 4 trailing temporal/PP context
    r_e5 = query_support("What is my bicycle's color in 2026?", [_hit("e5p", "My bicycle is matte blue in 2026.")])
    assert r_e5["anchor_grounding"]["satisfied"] is True
    assert r_e5["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What is my bicycle's color in 2026?", [_hit("e5t", "I rode my bicycle in 2026.")])["score"] <= 0.35

    # E6: "the <adj> <noun>", "-day" occasion compound trap, widened bare_plural_ok, "next to"
    assert query_support("What color is my bicycle?", [_hit("e6a_p", "My bicycle is the red cruiser.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color is my bicycle?", [_hit("e6a_t1", "My bicycle is the one I bought yesterday.")])["score"] <= 0.35
    assert query_support("What color is my bicycle?", [_hit("e6a_t2", "My bicycle is the old bicycle.")])["score"] <= 0.35
    assert query_support("What color is my bicycle?", [_hit("e6b_t", "My bicycle is a birthday gift from my sister.")])["score"] <= 0.35
    assert query_support("What color are my bicycles?", [_hit("e6c1", "I like to ride red bicycles on weekends.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color are my bicycles?", [_hit("e6c2", "They can ride red bicycles on weekends.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color are my bicycles?", [_hit("e6c3", "People ride red bicycles on weekends.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color are my bicycles?", [_hit("e6c_t", "I ride bicycles on weekends.")])["score"] <= 0.35
    assert query_support("What color is my bicycle?", [_hit("e6d_t", "My bicycle is next to the shed.")])["score"] <= 0.35

    # E8: Weekday/month not merged with adjacent proper noun in missing_proper
    r_e8a = query_support("Last Friday Sarah went to Austin, right?", [_hit("e8a", "Sarah went to Austin last Friday.")])
    assert r_e8a["anchor_grounding"]["missing_proper"] == []
    assert r_e8a["score"] >= QUERY_SUPPORT_THRESHOLD
    r_e8b = query_support(
        "On Friday Bank of America and Chase merged?",
        [_hit("e8b1", "Bank of America announced news."), _hit("e8b2", "Chase confirmed it.")],
    )
    assert r_e8b["anchor_grounding"]["missing_proper"] == []
    assert r_e8b["score"] >= QUERY_SUPPORT_THRESHOLD
    r_e8_fnl = query_support(
        "On Friday Night Lights did Coach Taylor win?",
        [_hit("e8fnl", "The lights went out on Friday night and Coach Taylor won.")],
    )
    assert r_e8_fnl["anchor_grounding"]["satisfied"] is False


def test_iter4_premise_verifier_e7_e8_e9() -> None:
    pv = PremiseConsistencyVerifier()

    # E7: Fronted-temporal/PP "I"/"we" + agent nouns break active_ent coreference
    ev_david = {"cid": "2", "actor": "user", "content": "User: David ran in the race."}
    for bad_s1 in [
        "User: Sarah started painting. Yesterday I saw a runner. He ran faster than everyone.",
        "User: Sarah started painting. Yesterday I went to the track. He ran faster than everyone.",
        "User: Sarah started painting. Last week I met a runner at the track. He ran faster than everyone.",
        "User: Sarah started painting. At the park I met a stranger. He ran faster than everyone.",
        "User: Sarah started painting. At the track, we met. He ran faster.",
        "User: Sarah started painting. A sprinter showed up. He ran faster than everyone.",
    ]:
        res = pv.verify("Who ran faster, Sarah or David?", evidence_rows=[{"cid": "1", "actor": "user", "content": bad_s1}, ev_david])
        assert res.is_consistent is False, bad_s1
        assert any(m.mismatch_type == "counterfactual_comparison" for m in res.mismatches)

    # E7 positive control: genuine Sarah pronoun continuation stays consistent
    assert pv.verify(
        "Who ran faster, Sarah or David?",
        evidence_rows=[
            {"cid": "1", "actor": "user", "content": "User: Sarah started painting. Then she went to the track. She ran faster than everyone."},
            ev_david,
        ],
    ).is_consistent is True

    # E8: Mid-sentence temporal modifier+month & "On Friday Night Sarah" vs "On Friday Night Lights"
    assert pv.verify(
        "Tell me if Last January Sarah went to Austin?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: Sarah went to Austin last January."}],
    ).is_consistent is True
    assert pv.verify(
        "On Friday Night Sarah went to Austin?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: Sarah went to Austin on Friday night."}],
    ).is_consistent is True
    fnl = pv.verify(
        "On Friday Night Lights did Coach Taylor win?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: The lights went out on Friday night and Coach Taylor won."}],
    )
    assert fnl.is_consistent is False
    assert any(m.mismatch_type == "missing_entity" for m in fnl.mismatches)

    # E9: "fell": "fall" and "left": "leave" with < 2 shared-stem guard preserved
    r_fell = pv.verify(
        "Which trail did I fall on 3 April 2026?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: I fell on the trail on 10 March 2026."}],
    )
    assert r_fell.is_consistent is False
    assert any(m.mismatch_type == "temporal_event_conflict" for m in r_fell.mismatches)
    r_left = pv.verify(
        "Which city did I leave on 3 April 2026?",
        evidence_rows=[{"cid": "2", "actor": "user", "content": "User: I left the city on 10 March 2026."}],
    )
    assert r_left.is_consistent is False
    assert any(m.mismatch_type == "temporal_event_conflict" for m in r_left.mismatches)
    assert pv.verify(
        "Which trail did I fall on 3 April 2026?",
        evidence_rows=[{"cid": "3", "actor": "user", "content": "User: I fell on the stairs on 10 March 2026."}],
    ).is_consistent is True


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_iter4_cross_backend_e1_to_e8_parity(backend: str, tmp_path: Path) -> None:
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    eng = _make_backend_engine(backend, tmp_path)
    try:
        cases: list[tuple[str, list[str], str, bool]] = [
            ("e1_steady_hands_trap", ["Nora bought empty cups and steady hands in February 2026."], "Did Nora steady the hands in February 2026?", True),
            ("e1_clean_plates_trap", ["Nora brought clean plates and empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("e1_will_wash_pos", ["Nora will wash plates and empty cups in February 2026."], "Did Nora empty the cups in February 2026?", False),
            ("e2_will_buy_trap", ["Nora will buy empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("e2_wants_buy_trap", ["Nora wants to buy empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("e2_will_empty_pos", ["Nora will empty cups in February 2026."], "Did Nora empty the cups in February 2026?", False),
            ("e3_icy_wind_trap", ["Nora felt icy wind in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("e3_fierce_wind_trap", ["Nora felt a fierce wind in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("e3_north_wind_trap", ["Nora felt a strong north wind in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("e3_empty_clean_trap", ["Nora saw empty and clean cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("e3_watched_wind_pos", ["Nora watched the clock wind down in February 2026."], "Did Nora wind the clock in February 2026?", False),
            ("e4_mountain_bike_trap", ["I bought a mountain bike yesterday."], "What color mountain bike did I buy?", True),
            ("e4_winter_jacket_trap", ["I wear a winter jacket."], "What material winter jacket do I wear?", True),
            ("e4_red_mountain_pos", ["I bought a red mountain bike yesterday."], "What color mountain bike did I buy?", False),
            ("e5_bike_color_2026_pos", ["My bicycle is matte blue in 2026."], "What is my bicycle's color in 2026?", False),
            ("e6a_the_red_cruiser_pos", ["My bicycle is the red cruiser."], "What color is my bicycle?", False),
            ("e6b_birthday_gift_trap", ["My bicycle is a birthday gift from my sister."], "What color is my bicycle?", True),
            ("e6c_like_to_ride_pos", ["I like to ride red bicycles on weekends."], "What color are my bicycles?", False),
            ("e6c_people_ride_pos", ["People ride red bicycles on weekends."], "What color are my bicycles?", False),
            ("e6d_next_to_trap", ["My bicycle is next to the shed."], "What color is my bicycle?", True),
            ("e8_last_friday_sarah_pos", ["Sarah went to Austin last Friday."], "Last Friday Sarah went to Austin, right?", False),
            ("e8_on_friday_boa_chase_pos", ["Bank of America announced news.", "Chase confirmed it."], "On Friday Bank of America and Chase merged?", False),
        ]
        for label, docs, query, exp_abstain in cases:
            t_p = f"t_p4_{label}_{backend}_{uuid4().hex[:8]}"
            for doc in docs:
                eng.append_evidence(Evidence(tenant_id=t_p, user_id="u1", actor="user", source_type="chat", content=doc, created_at=d_feb))
            res = eng.retrieve(query, tenant_id=t_p, record_access=False)
            assert res.abstained is exp_abstain, (backend, label, res.explain["confidence"]["query_support"])
    finally:
        eng.close()


def test_iter5_query_support_f1_to_f7() -> None:
    # F1: Coordinated object NPs (modified left conjunct, "as well as", >6 lookback, 1sg/2sg/1pl/3pl)
    for tid, q, ev in [
        ("f1_steady_will", "Did Nora steady the hands in February 2026?", "Nora will buy empty cups and steady hands in February 2026."),
        ("f1_steady_wants", "Did Nora steady the hands in February 2026?", "Nora wants to buy empty cups and steady hands in February 2026."),
        ("f1_clean_will", "Did Nora empty the cups in February 2026?", "Nora will buy clean plates and empty cups in February 2026."),
        ("f1_as_well_as", "Did Nora empty the cups in February 2026?", "Nora brought clean plates as well as empty cups in February 2026."),
        ("f1_long_lookback", "Did Nora empty the cups in February 2026?", "Nora bought very nice big white ceramic dinner plates and empty cups in February 2026."),
        ("f1_i_buy", "Did I empty the cups in February 2026?", "I buy empty cups in February 2026."),
        ("f1_i_buy_clean", "Did I empty the cups in February 2026?", "I buy clean plates and empty cups in February 2026."),
        ("f1_they_buy", "Did they empty the cups in February 2026?", "They buy empty cups in February 2026."),
        ("f1_you_buy", "Did you empty the cups in February 2026?", "You buy empty cups in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, q, ev)
    for tid, ev in [
        ("f1_pos_wash", "Nora will wash plates and empty cups in February 2026."),
        ("f1_pos_wash_the", "Nora will wash the plates and empty cups in February 2026."),
    ]:
        assert query_support("Did Nora empty the cups in February 2026?", [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, tid

    # F2: Base transitive verbs ("carry", "bring") not swallowed by _is_np_modifier_adjective / d_steps
    assert query_support("Did Nora empty the jars in February 2026?", [_hit("f2_carry", "Nora needs to carry empty jars in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("f2_bring_empty", "Nora will bring empty cups in February 2026.")])["score"] <= 0.35
    assert query_support("Did Maya warm the towels in February 2026?", [_hit("f2_bring_warm", "Maya might bring warm towels in February 2026.")])["score"] <= 0.35
    assert query_support("Did Nora empty the jars in February 2026?", [_hit("f2_pos", "Nora will carry and empty jars in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # F3: h_steps == 0 bare mass/singular nouns + double-and adjs + sent-init caps
    for tid, ev in [
        ("f3_heard_wind", "Nora heard wind in February 2026."),
        ("f3_saw_wind", "Nora saw wind in February 2026."),
        ("f3_braved_wind", "Nora braved wind in February 2026."),
        ("f3_endured_wind", "Nora endured wind in February 2026."),
        ("f3_will_brave_wind", "Nora will brave wind in February 2026."),
        ("f3_sent_init_caps", "Fierce icy wind hits Nora in February 2026."),
    ]:
        assert query_support("Did Nora wind the clock in February 2026?", [_hit(tid, ev)])["score"] <= 0.35, tid
    assert query_support("Did Nora empty the cups in February 2026?", [_hit("f3_double_and", "Nora brought clean plates and empty and clean cups in February 2026.")])["score"] <= 0.35
    assert query_support("Did the clocks wind down in February 2026?", [_hit("f3_pos_clocks", "The clocks wind down in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did Nora wind the clock in February 2026?", [_hit("f3_pos_watched", "Nora watched the clock wind down in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did Nora wind down in February 2026?", [_hit("f3_pos_saw_her", "Nora saw her wind down in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did Nora get hurt in February 2026?", [_hit("f3_pos_hurt", "Nora got hurt in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # F4: Step 5c attribute-compatible common modifier exemption (preserves A3)
    assert query_support("What material is my red jacket?", [_hit("f4_red_mat", "I bought a red jacket yesterday.")])["score"] <= 0.35
    assert query_support("What brand is my black laptop?", [_hit("f4_black_brand", "I bought a black laptop yesterday.")])["score"] <= 0.35
    assert query_support("What size is my blue tent?", [_hit("f4_blue_size", "I bought a blue tent yesterday.")])["score"] <= 0.35
    assert query_support("What color is the matte blue bicycle?", [_hit("f4_a3_pos", "I rode the matte blue bicycle yesterday.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What material is my gold ring?", [_hit("f4_gold_mat_pos", "I bought a gold ring yesterday.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # F5: E6(b) provenance/nominalization NPs & E6(d) spatial locatives
    for tid, ev in [
        ("f5_grad", "My bicycle is a graduation gift from my sister."),
        ("f5_wed", "My bicycle is a wedding gift from my sister."),
        ("f5_anniv", "My bicycle is an anniversary present from my sister."),
        ("f5_xmas", "My bicycle is a Christmas gift from my sister."),
        ("f5_close", "My bicycle is close to the shed."),
        ("f5_far", "My bicycle is far from the house."),
        ("f5_rnext", "My bicycle is right next to the shed."),
        ("f5_nearby", "My bicycle is nearby."),
    ]:
        assert query_support("What color is my bicycle?", [_hit(tid, ev)])["score"] <= 0.35, tid
    assert query_support("What brand is my bicycle?", [_hit("f5_pos_trek", "My bicycle is a Trek.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color is my bicycle?", [_hit("f5_pos_dark", "My bicycle is very dark blue.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # F6: E5 Pattern 4 fronted temporal modifier ("back in YYYY")
    r_f6 = query_support("What was my bicycle's color back in 2024?", [_hit("f6_pos", "My bicycle was matte blue in 2024.")])
    assert r_f6["anchor_grounding"]["satisfied"] is True
    assert r_f6["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What was my bicycle's color back in 2024?", [_hit("f6_neg", "I rode my bicycle in 2024.")])["score"] <= 0.35

    # F7: E8 temporal modifier prefix before weekday/month
    r_f7 = query_support(
        "Next Monday Bank of America and Chase will merge?",
        [_hit("f7_a", "Bank of America announced news."), _hit("f7_b", "Chase confirmed the merger.")],
    )
    assert r_f7["anchor_grounding"]["missing_proper"] == []
    assert r_f7["score"] >= QUERY_SUPPORT_THRESHOLD


def test_iter5_premise_verifier_f7_and_f8() -> None:
    pv = PremiseConsistencyVerifier()
    ev_david = {"cid": "2", "actor": "user", "content": "User: David ran in the race."}

    # F8 (E7): Non-person and unlisted-role intervening sentences break active_ent coreference
    for s in [
        "User: Sarah started painting. The marathon started at noon. He ran faster than everyone.",
        "User: Sarah started painting. At noon the race began. He ran faster than everyone.",
        "User: Sarah started painting. Yesterday a newcomer showed up. He ran faster than everyone.",
        "User: Sarah started painting. Yesterday the captain showed up. He ran faster than everyone.",
        "User: Sarah started painting. A passerby cheered. He ran faster than everyone.",
    ]:
        res = pv.verify(
            "Who ran faster, Sarah or David?",
            evidence_rows=[{"cid": "1", "actor": "user", "content": s}, ev_david],
        )
        assert res.is_consistent is False, s
        assert any(m.mismatch_type == "counterfactual_comparison" for m in res.mismatches)

    # F7 (E8): Bare weekday + day-part before person name vs media titles
    for q in [
        "Friday Night Sarah Smith went to Austin?",
        "Friday Night Sarah went to Austin?",
        "Did Friday Night Sarah go to Austin?",
        "Tell me if Friday Night Sarah went to Austin?",
    ]:
        ev_text = "User: Sarah Smith went to Austin on Friday night." if "Smith" in q else "User: Sarah went to Austin on Friday night."
        res = pv.verify(q, evidence_rows=[{"cid": "1", "actor": "user", "content": ev_text}])
        assert res.is_consistent is True, (q, res)

    for q_title, ev_title in [
        ("When did Friday Night Lights air?", "User: The lights went out on Friday night."),
        ("When did I watch Saturday Night Live?", "User: I went out on Saturday night."),
        ("When did I watch Night at the Museum?", "User: I went to a museum at night."),
    ]:
        res_t = pv.verify(q_title, evidence_rows=[{"cid": "1", "actor": "user", "content": ev_title}])
        assert res_t.is_consistent is False, q_title
        assert any(m.mismatch_type == "missing_entity" for m in res_t.mismatches)


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_iter5_cross_backend_f1_to_f8_and_neural_ce_parity(backend: str, tmp_path: Path) -> None:
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)

    # F1 Option 2 isomorphic boundary: bare/indef-sg coordinated object resolved via neural CE
    eng_neg_ce = _make_backend_engine(backend, tmp_path, reranker=_OmittedRawLogitReranker())
    try:
        for iso_label, iso_doc in [
            ("wants_buy_bare", "Nora wants to buy plates and empty cups in February 2026."),
            ("will_buy_a_plate", "Nora will buy a plate and empty cups in February 2026."),
        ]:
            t_iso = f"t_f1_iso_{iso_label}_{backend}_{uuid4().hex[:8]}"
            seed_evidence(eng_neg_ce, t_iso, "u1", iso_doc, created_at=d_feb)
            r_iso = eng_neg_ce.retrieve("Did Nora empty the cups in February 2026?", tenant_id=t_iso, record_access=False)
            assert r_iso.abstained is True, (backend, iso_label, r_iso)
    finally:
        eng_neg_ce.close()

    eng_pos_ce = _make_backend_engine(backend, tmp_path, reranker=_PositiveOmittedRawLogitReranker())
    try:
        t_pos = f"t_f1_iso_pos_{backend}_{uuid4().hex[:8]}"
        seed_evidence(
            eng_pos_ce, t_pos, "u1", "Nora will wash plates and empty cups in February 2026.",
            created_at=d_feb,
        )
        r_pos = eng_pos_ce.retrieve("Did Nora empty the cups in February 2026?", tenant_id=t_pos, record_access=False)
        assert r_pos.abstained is False, (backend, r_pos)
    finally:
        eng_pos_ce.close()

    # F1-F7 structural parity across Local, SQLite, and Live Postgres
    eng = _make_backend_engine(backend, tmp_path)
    try:
        cases: list[tuple[str, list[str], str, bool]] = [
            ("f1_steady_hands", ["Nora wants to buy empty cups and steady hands in February 2026."], "Did Nora steady the hands in February 2026?", True),
            ("f1_clean_plates", ["Nora will buy clean plates and empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("f1_as_well_as", ["Nora brought clean plates as well as empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("f1_long_np", ["Nora bought very nice big white ceramic dinner plates and empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("f2_carry", ["Nora needs to carry empty jars in February 2026."], "Did Nora empty the jars in February 2026?", True),
            ("f2_bring_warm", ["Maya might bring warm towels in February 2026."], "Did Maya warm the towels in February 2026?", True),
            ("f3_braved_wind", ["Nora braved wind in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("f3_double_and", ["Nora brought clean plates and empty and clean cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("f3_sent_init_caps", ["Fierce icy wind hits Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("f4_red_jacket_mat", ["I bought a red jacket yesterday."], "What material is my red jacket?", True),
            ("f4_a3_matte_blue", ["I rode the matte blue bicycle yesterday."], "What color is the matte blue bicycle?", False),
            ("f5_grad_gift", ["My bicycle is a graduation gift from my sister."], "What color is my bicycle?", True),
            ("f5_close_to", ["My bicycle is close to the shed."], "What color is my bicycle?", True),
            ("f6_back_in_2024", ["My bicycle was matte blue in 2024."], "What was my bicycle's color back in 2024?", False),
            ("f7_next_monday", ["Bank of America announced news.", "Chase confirmed the merger."], "Next Monday Bank of America and Chase will merge?", False),
        ]
        for label, docs, query, exp_abstain in cases:
            t_p = f"t_p5_{label}_{backend}_{uuid4().hex[:8]}"
            for doc in docs:
                eng.append_evidence(Evidence(tenant_id=t_p, user_id="u1", actor="user", source_type="chat", content=doc, created_at=d_feb))
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(query, tenant_id=t_p, filt={"query_timezone": tz_name}, record_access=False)
                assert res.abstained is exp_abstain, (backend, tz_name, label, res.explain["confidence"]["query_support"])
                for h_item in res.hits:
                    assert h_item.text in docs
    finally:
        eng.close()


def test_iter6_query_support_g1_to_g6() -> None:
    d_feb_s = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    d_feb_e = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)

    # G1: window_support_query preserves "Did I/they/we/you ..." for non-recall-framing verbs
    for q_rest, exp_prefix in [
        ("Did I empty the cups?", "Did I empty"),
        ("Did they empty the cups?", "Did they empty"),
        ("Did we dry the spoons?", "Did we dry"),
        ("Did you empty the cups?", "Did you empty"),
    ]:
        w = TimeWindow(start=d_feb_s, end=d_feb_e, label="February 2026", rest=q_rest.lower(), axis="event", cased_rest=q_rest)
        wsq = window_support_query(w)
        assert wsq.startswith(exp_prefix), (q_rest, wsq)

    w_ask = TimeWindow(start=d_feb_s, end=d_feb_e, label="yesterday", rest="what did i ask you?", axis="source", cased_rest="what did I ask you?")
    assert query_support(window_support_query(w_ask), [])["query_terms"] == []
    w_leeds = TimeWindow(start=d_feb_s, end=d_feb_e, label="yesterday", rest="what did i say about leeds?", axis="source", cased_rest="what did I say about Leeds?")
    assert query_support(window_support_query(w_leeds), [])["query_terms"] == ["leed"]

    # G2: contractions, compound/plural subjects, ditransitive IOs, causatives/perception, d_steps>=2, bare-plural subject coords
    for tid, q, ev in [
        ("g2_didnt", "Did Nora empty the cups in February 2026?", "Nora didn't buy empty cups in February 2026."),
        ("g2_didnt_curly", "Did Nora empty the cups in February 2026?", "Nora didn’t buy empty cups in February 2026."),
        ("g2_wont", "Did Nora empty the cups in February 2026?", "Nora won't buy empty cups in February 2026."),
        ("g2_cannot", "Did Nora empty the cups in February 2026?", "Nora cannot buy empty cups in February 2026."),
        ("g2_cmpd_buy", "Did Nora and Maya empty the cups in February 2026?", "Nora and Maya buy empty cups in February 2026."),
        ("g2_cmpd_clean", "Did Nora and Maya empty the cups in February 2026?", "Nora and Maya buy clean plates and empty cups in February 2026."),
        ("g2_cmpd_carry", "Did Nora and Maya empty the jars in February 2026?", "Nora and Maya carry empty jars in February 2026."),
        ("g2_plural_boys", "Did the boys empty the cups in February 2026?", "The tall boys buy empty cups in February 2026."),
        ("g2_ditr_sarah_coord", "Did Nora empty the cups in February 2026?", "Nora will bring Sarah clean plates and empty cups in February 2026."),
        ("g2_ditr_sarah_single", "Did Nora empty the cups in February 2026?", "Nora will bring Sarah empty cups in February 2026."),
        ("g2_ditr_me", "Did Nora empty the cups in February 2026?", "Nora will buy me empty cups in February 2026."),
        ("g2_ditr_you", "Did Nora empty the cups in February 2026?", "Nora gave you empty cups in February 2026."),
        ("g2_caus_let", "Did Maya empty the cups in February 2026?", "Nora let Maya carry empty cups in February 2026."),
        ("g2_perc_buy", "Did you empty the cups in February 2026?", "I saw you buy empty cups in February 2026."),
        ("g2_4adjs", "Did Nora empty the cup in February 2026?", "Nora bought a very nice big red empty cup in February 2026."),
        ("g2_bare_pl_subj1", "Did Nora empty the cups in February 2026?", "Clean plates and empty cups sat on Nora's table in February 2026."),
        ("g2_bare_pl_subj2", "Did Nora empty the cups in February 2026?", "Empty cups and clean plates sat on Nora's table in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, q, ev)

    for tid, q, ev in [
        ("g2_pos_didnt_empty", "Did Nora empty the cups in February 2026?", "Nora didn't empty cups in February 2026."),
        ("g2_pos_cmpd_empty", "Did Nora and Maya empty the cups in February 2026?", "Nora and Maya empty cups in February 2026."),
        ("g2_pos_saw_empty", "Did Nora empty the cups in February 2026?", "Nora saw you empty cups in February 2026."),
        ("g2_pos_watched_wind", "Did Nora wind the clock in February 2026?", "Nora watched the clock wind down in February 2026."),
        ("g2_pos_saw_her_wind", "Did Nora wind down in February 2026?", "Nora saw her wind down in February 2026."),
        ("g2_pos_imp_coord", "Did you empty the cups in February 2026?", "Empty cups and clean bowls in February 2026."),
        ("g2_pos_wash_plates", "Did Nora empty the cups in February 2026?", "Nora will wash plates and empty cups in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, q, ev)

    # G3: -ly base transitive verbs not classified as adverbs
    for v_ly in ("supply", "apply", "reply", "imply", "comply", "rely", "rally", "tally", "bully", "ally"):
        assert query_support("Did Maya warm the towels in February 2026?", [_hit(f"g3_{v_ly}", f"Maya will {v_ly} warm towels in February 2026.")])["score"] <= 0.35, v_ly
    for adv_ly in ("quietly", "carefully", "simply"):
        assert query_support("Did Maya warm the towels in February 2026?", [_hit(f"g3_{adv_ly}", f"Maya will {adv_ly} warm towels in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD, adv_ly

    # G4: bare sent-init p_idx==0 noun subjects, inanimate 3sg-s, sent-init cap modifier before aux/past
    for tid, ev in [
        ("g4_wind_hits", "Wind hits Nora in February 2026."),
        ("g4_wind_blew", "Wind blew past Nora in February 2026."),
        ("g4_wind_was", "Wind was hitting Nora in February 2026."),
        ("g4_tree_blocks", "The tree blocks wind near Nora in February 2026."),
        ("g4_north_was", "North wind was hitting Nora in February 2026."),
        ("g4_north_blew", "North wind blew past Nora in February 2026."),
    ]:
        assert query_support("Did Nora wind the clock in February 2026?", [_hit(tid, ev)])["score"] <= 0.35, tid
    for tid, q, ev in [
        ("g4_pos_cups", "Did the green cups hold water in February 2026?", "The green cups hold water in February 2026."),
        ("g4_pos_clocks", "Did the big clocks wind down in February 2026?", "The big clocks wind down in February 2026."),
        ("g4_pos_alice", "Did Alice read a story in May 2025?", "Alice read stories in May 2025."),
        ("g4_pos_bob", "Does Bob still want oranges?", "Bob still wants oranges."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, tid

    # G5: "still"/"already" positive + passive/complex locatives + provenance relative-clause tail
    assert query_support("What color is my bicycle?", [_hit("g5_still_pos", "My bicycle is still blue.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color is my bicycle?", [_hit("g5_already_pos", "My bicycle is already blue.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    for tid, ev in [
        ("g5_still_loc", "My bicycle is still next to the shed."),
        ("g5_stored", "My bicycle is stored in the shed."),
        ("g5_kept", "My bicycle is kept in the garage."),
        ("g5_located", "My bicycle is located in the shed."),
        ("g5_far_away", "My bicycle is far away from the house."),
        ("g5_somewhere", "My bicycle is somewhere near the shed."),
        ("g5_two_miles", "My bicycle is two miles away."),
        ("g5_gift_sarah", "My bicycle is a gift Sarah gave me."),
        ("g5_gift_sarah_smith", "My bicycle is a gift Sarah Smith gave me."),
        ("g5_xmas_gift_sarah", "My bicycle is a Christmas gift Sarah gave me."),
        ("g5_wed_gift_nora", "My bicycle is a wedding gift Nora bought."),
    ]:
        assert query_support("What color is my bicycle?", [_hit(tid, ev)])["score"] <= 0.35, tid
    for tid, q, ev in [
        ("g5_pos_trek_color", "What color is my bicycle?", "My bicycle is a red Trek Sarah gave me."),
        ("g5_pos_trek_brand", "What brand is my bicycle?", "My bicycle is a red Trek Sarah gave me."),
        ("g5_pos_laptop_size", "What size is my laptop?", "My laptop is 14 inches."),
        ("g5_pos_tent_size", "What size is my tent?", "My tent is 6 feet tall."),
        ("g5_pos_jacket_mat", "What material is my jacket?", "My jacket is a quilted wool coat."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, tid

    # G6: multi-adverb "way back in 2024", "Every other Monday...", "Friday Night News"
    assert query_support("What was my bicycle's color way back in 2024?", [_hit("g6_way_1", "My bicycle was matte blue in 2024.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support(
        "What was my bicycle's color way back in 2024?",
        [_hit("g6_way_3a", "My bicycle was matte blue in 2024."), _hit("g6_way_3b", "I like coffee."), _hit("g6_way_3c", "The sky is grey.")],
    )["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What was my bicycle's color way back in 2024?", [_hit("g6_way_neg", "I rode my bicycle in 2024.")])["score"] <= 0.35
    r_eo = query_support(
        "Every other Monday Bank of America and Chase meet?",
        [_hit("g6_eo1", "Bank of America announced news."), _hit("g6_eo2", "Chase confirmed it.")],
    )
    assert r_eo["anchor_grounding"]["missing_proper"] == []
    assert r_eo["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("When did Friday Night News air?", [_hit("g6_news", "The news aired on Friday night.")])["score"] <= 0.35


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_iter6_cross_backend_g1_to_g6_and_g4_option2_neural_ce_parity(backend: str, tmp_path: Path) -> None:
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)

    # G4 Option 2 isomorphic boundaries ([CapUnlistedWord] [q_verb] [3sg-s] & Caveat 2) via neural CE
    eng_neg_ce = _make_backend_engine(backend, tmp_path, reranker=_OmittedRawLogitReranker())
    try:
        for iso_label, iso_q, iso_doc in [
            ("g4_north_wind_hits", "Did Nora wind the clock in February 2026?", "North wind hits Nora in February 2026."),
            ("g4_fierce_wind_hits", "Did Nora wind the clock in February 2026?", "Fierce wind hits Nora in February 2026."),
            ("g4_caveat2_rain", "Did Liam rain on the parade in February 2026?", "Liam felt rain in February 2026."),
        ]:
            t_iso = f"t_g4_iso_{iso_label}_{backend}_{uuid4().hex[:8]}"
            seed_evidence(eng_neg_ce, t_iso, "u1", iso_doc, created_at=d_feb)
            r_iso = eng_neg_ce.retrieve(iso_q, tenant_id=t_iso, record_access=False)
            assert r_iso.abstained is True, (backend, iso_label, r_iso)
    finally:
        eng_neg_ce.close()

    eng_pos_ce = _make_backend_engine(backend, tmp_path, reranker=_PositiveOmittedRawLogitReranker())
    try:
        t_pos = f"t_g4_iso_pos_{backend}_{uuid4().hex[:8]}"
        seed_evidence(
            eng_pos_ce, t_pos, "u1", "Nora watched the clock wind down in February 2026.",
            created_at=d_feb,
        )
        r_pos = eng_pos_ce.retrieve("Did Nora wind the clock in February 2026?", tenant_id=t_pos, record_access=False)
        assert r_pos.abstained is False, (backend, r_pos)
    finally:
        eng_pos_ce.close()

    # G1-G6 structural parity across Local, SQLite, and Live Postgres
    eng = _make_backend_engine(backend, tmp_path)
    try:
        cases: list[tuple[str, list[str], str, bool]] = [
            ("g1_did_i_buy", ["I buy clean plates and empty cups in February 2026."], "Did I empty the cups in February 2026?", True),
            ("g1_did_they_buy", ["They buy clean plates and empty cups in February 2026."], "Did they empty the cups in February 2026?", True),
            ("g1_did_we_dry", ["We grab clean bowls and dry spoons in February 2026."], "Did we dry the spoons in February 2026?", True),
            ("g1_did_you_buy", ["You buy clean plates and empty cups in February 2026."], "Did you empty the cups in February 2026?", True),
            ("g1_did_i_emptied_pos", ["I emptied the cups in February 2026."], "Did I empty the cups in February 2026?", False),
            ("g2_didnt_buy", ["Nora didn't buy empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("g2_cmpd_buy", ["Nora and Maya buy clean plates and empty cups in February 2026."], "Did Nora and Maya empty the cups in February 2026?", True),
            ("g2_cmpd_carry", ["Nora and Maya carry empty jars in February 2026."], "Did Nora and Maya empty the jars in February 2026?", True),
            ("g2_ditr_sarah", ["Nora will bring Sarah clean plates and empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("g2_ditr_me", ["Nora will buy me empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("g2_caus_let", ["Nora let Maya carry empty cups in February 2026."], "Did Maya empty the cups in February 2026?", True),
            ("g2_perc_buy", ["I saw you buy empty cups in February 2026."], "Did you empty the cups in February 2026?", True),
            ("g2_4adjs", ["Nora bought a very nice big red empty cup in February 2026."], "Did Nora empty the cup in February 2026?", True),
            ("g2_bare_pl_subj", ["Clean plates and empty cups sat on Nora's table in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("g3_supply_warm", ["Maya will supply warm towels in February 2026."], "Did Maya warm the towels in February 2026?", True),
            ("g4_wind_hits", ["Wind hits Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("g4_wind_blew", ["Wind blew past Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("g4_wind_was", ["Wind was hitting Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("g4_tree_blocks", ["The tree blocks wind near Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("g4_north_was", ["North wind was hitting Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("g4_green_cups_pos", ["The green cups hold water in February 2026."], "Did the green cups hold water in February 2026?", False),
            ("g5_still_blue_pos", ["My bicycle is still blue."], "What color is my bicycle?", False),
            ("g5_already_blue_pos", ["My bicycle is already blue."], "What color is my bicycle?", False),
            ("g5_stored_shed", ["My bicycle is stored in the shed."], "What color is my bicycle?", True),
            ("g5_kept_garage", ["My bicycle is kept in the garage."], "What color is my bicycle?", True),
            ("g5_located_shed", ["My bicycle is located in the shed."], "What color is my bicycle?", True),
            ("g5_far_away", ["My bicycle is far away from the house."], "What color is my bicycle?", True),
            ("g5_somewhere", ["My bicycle is somewhere near the shed."], "What color is my bicycle?", True),
            ("g5_two_miles", ["My bicycle is two miles away."], "What color is my bicycle?", True),
            ("g5_gift_sarah", ["My bicycle is a gift Sarah gave me."], "What color is my bicycle?", True),
            ("g5_xmas_sarah", ["My bicycle is a Christmas gift Sarah gave me."], "What color is my bicycle?", True),
            ("g5_wed_nora", ["My bicycle is a wedding gift Nora bought."], "What color is my bicycle?", True),
            ("g6_way_back_pos", ["My bicycle was matte blue in 2024."], "What was my bicycle's color way back in 2024?", False),
            ("g6_every_other_mon", ["Bank of America announced news.", "Chase confirmed it."], "Every other Monday Bank of America and Chase meet?", False),
            ("g6_friday_night_news", ["The news aired on Friday night."], "When did Friday Night News air?", True),
        ]
        for label, docs, query, exp_abstain in cases:
            t_p = f"t_p6_{label}_{backend}_{uuid4().hex[:8]}"
            for doc in docs:
                eng.append_evidence(Evidence(tenant_id=t_p, user_id="u1", actor="user", source_type="chat", content=doc, created_at=d_feb))
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(query, tenant_id=t_p, filt={"query_timezone": tz_name}, record_access=False)
                assert res.abstained is exp_abstain, (backend, tz_name, label, res.explain["confidence"]["query_support"])
                for h_item in res.hits:
                    assert h_item.text in docs
    finally:
        eng.close()


def test_iter7_h1_to_h6_unit_grounding_and_traps() -> None:
    d_feb_s = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    d_feb_e = datetime(2026, 2, 28, 23, 59, tzinfo=UTC)

    # H1: window_support_query must not strip action verbs ("write", "ask" + inf) or digit subjects,
    # while keeping meta-framing queries ("what did I ask you?", "what did I say about Leeds?", "may I ask what...") intact.
    for rest_q, ev_neg, ev_pos in [
        ("Did I write a letter?", "I read a letter in February 2026.", "I wrote a letter in February 2026."),
        ("Did they write notes?", "They kept notes in February 2026.", "They wrote notes in February 2026."),
        ("Did I write and empty the cups?", "I write notes and buy empty cups in February 2026.", "I wrote notes and emptied the cups in February 2026."),
        ("Did I ask Nora to empty the cups?", "I asked Nora to buy empty cups in February 2026.", "I asked Nora to empty the cups in February 2026."),
        ("Did 2 boys empty the cups?", "2 boys bought empty cups in February 2026.", "2 boys emptied the cups in February 2026."),
    ]:
        w = TimeWindow(start=d_feb_s, end=d_feb_e, label="February 2026", rest=rest_q.lower(), axis="source", cased_rest=rest_q)
        wsq = window_support_query(w)
        assert query_support(wsq, [_hit("h1_neg", ev_neg)])["score"] < QUERY_SUPPORT_THRESHOLD, (rest_q, wsq)
        assert query_support(wsq, [_hit("h1_pos", ev_pos)])["score"] >= QUERY_SUPPORT_THRESHOLD, (rest_q, wsq)

    w_may_ask = TimeWindow(start=d_feb_s, end=d_feb_e, label="March 2026", rest="may i ask what alice did?", axis="source", cased_rest="May I ask what Alice did?")
    assert query_support(window_support_query(w_may_ask), [_hit("h1_alice", "Alice hiked in March 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    w_happen = TimeWindow(start=d_feb_s, end=d_feb_e, label="March 2026", rest="what happened and may 2025 users check?", axis="source", cased_rest="What happened and may 2025 users check?")
    assert query_support(window_support_query(w_happen), [_hit("h1_2025", "Deployment happened on 2026-03-10 and 2025 users checked it.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # H2 (REGRESSION): perception/causative bare-infinitive complements with adj-modified or noun-adjunct inanimate objects
    for tid, q, ev in [
        ("h2_big_clock", "Did Nora wind the clock in February 2026?", "Nora watched the big clock wind down in February 2026."),
        ("h2_old_clock", "Did Nora wind the clock in February 2026?", "Nora watched the old clock wind down in February 2026."),
        ("h2_loud_alarm", "Did the alarm ring out in February 2026?", "Nora heard the loud alarm ring out in February 2026."),
        ("h2_old_gate", "Did the gate swing shut in February 2026?", "Nora saw the old gate swing shut in February 2026."),
        ("h2_iron_gate", "Did the gate swing shut in February 2026?", "Nora saw the iron gate swing shut in February 2026."),
        ("h2_brass_bell", "Did the bell ring out in February 2026?", "Nora heard the brass bell ring out in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, ev)

    assert query_support(
        "Did the boy empty the cups in February 2026?",
        [_hit("h2_neg_big_boy", "Nora watched the big boy buy empty cups in February 2026.")],
    )["score"] <= 0.35

    # H3: Wh-/neg-aux questions, "someone else", 'll/'d modals, bare/adj-plural subjects,
    # coordinated perception/IOs, indef-pronoun IO, present-tense plural d_idx == -1
    for tid, q, ev in [
        ("h3_why_did", "Why did I empty the cups in February 2026?", "I bought empty cups in February 2026."),
        ("h3_when_did", "When did we dry the spoons in February 2026?", "We bought dry spoons in February 2026."),
        ("h3_how_did", "How did you empty the cups in February 2026?", "You bought empty cups in February 2026."),
        ("h3_didnt_nora", "Didn't Nora empty the cups in February 2026?", "Nora bought empty cups in February 2026."),
        ("h3_someone_else", "Did someone else empty the cups in February 2026?", "Someone else bought empty cups in February 2026."),
        ("h3_ill_buy", "Did I empty the cups in February 2026?", "I'll buy clean plates and empty cups in February 2026."),
        ("h3_norall_buy", "Did Nora empty the cups in February 2026?", "Nora'll buy empty cups in February 2026."),
        ("h3_wed_buy", "Did we empty the cups in February 2026?", "We'd buy empty cups in February 2026."),
        ("h3_boys_buy", "Did the boys empty the cups in February 2026?", "Boys buy empty cups in February 2026."),
        ("h3_tall_boys_buy", "Did the boys empty the cups in February 2026?", "Tall boys buy empty cups in February 2026."),
        ("h3_students_carry", "Did the students empty the jars in February 2026?", "Students carry empty jars in February 2026."),
        ("h3_perc_coord_buy", "Did Maya empty the cups in February 2026?", "Nora saw Maya and Sarah buy empty cups in February 2026."),
        ("h3_ditr_coord_io", "Did Nora empty the cups in February 2026?", "Nora will bring Maya and Sarah empty cups in February 2026."),
        ("h3_ditr_coord_io_do", "Did Nora empty the cups in February 2026?", "Nora will bring Maya and Sarah clean plates and empty cups in February 2026."),
        ("h3_ditr_someone", "Did Nora empty the cups in February 2026?", "Nora gave someone empty cups in February 2026."),
        ("h3_sit_table", "Did Nora empty the cups in February 2026?", "Empty cups and clean plates sit on Nora's table in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, q, ev)

    for tid, q, ev in [
        ("h3_pos_why", "Why did I empty the cups in February 2026?", "I emptied the cups in February 2026."),
        ("h3_pos_someone_else", "Did someone else empty the cups in February 2026?", "Someone else emptied the cups in February 2026."),
        ("h3_pos_ill_empty", "Did I empty the cups in February 2026?", "I'll empty the cups in February 2026."),
        ("h3_pos_boys_empty", "Did the boys empty the cups in February 2026?", "Boys empty cups in February 2026."),
        ("h3_pos_tall_boys", "Did the boys empty the cups in February 2026?", "Tall boys empty cups in February 2026."),
        ("h3_pos_perc_coord", "Did Maya empty the cups in February 2026?", "Nora saw Maya and Sarah empty cups in February 2026."),
        ("h3_pos_perc_clock", "Did Nora wind the clock in February 2026?", "Nora saw the clock and the alarm wind down in February 2026."),
        ("h3_pos_imp_coord", "Did you empty the cups in February 2026?", "Empty cups and clean bowls in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, q, ev)

    # H4: Every <num/quant> [of] <units>, recurring_freq_terms, and Friday Night Sports/Talk/Replay/Lineup
    for q_h4, docs_h4 in [
        ("Every two weeks Bank of America and Chase meet?", ["Bank of America announced news.", "Chase confirmed it."]),
        ("Every 2 weeks Bank of America and Chase meet?", ["Bank of America announced news.", "Chase confirmed it."]),
        ("Every few days Bank of America and Chase meet?", ["Bank of America announced news.", "Chase confirmed it."]),
        ("Every couple of weeks Bank of America and Chase meet?", ["Bank of America announced news.", "Chase confirmed it."]),
        ("Every Other Weekend Bank of America and Chase meet?", ["Bank of America announced news.", "Chase confirmed it."]),
        ("Every few days my team meets?", ["My team meets regularly.", "I drink tea.", "I walk dogs."]),
    ]:
        r_h4 = query_support(q_h4, [_hit(f"h4_{i}", d) for i, d in enumerate(docs_h4)])
        assert r_h4["anchor_grounding"]["missing_proper"] == [], (q_h4, r_h4)
        assert r_h4["anchor_grounding"]["missing_focal"] == [], (q_h4, r_h4)
        assert r_h4["score"] >= QUERY_SUPPORT_THRESHOLD, (q_h4, r_h4)

    for title_noun in ("Sports", "Talk", "Replay", "Lineup"):
        assert query_support(
            f"When did Friday Night {title_noun} air?",
            [_hit(f"h4_fn_{title_noun}", f"The {title_noun.lower()} aired on Friday night.")],
        )["score"] <= 0.35

    # H5: Zero-relativizer RCs (contractions, preverbal adverbs, 2-word coord proper subjects, someone else, she'll),
    # hanging/dangling/suspended passive locatives, and "red gift" color preservation
    for tid, ev in [
        ("h5_didnt_like", "My bicycle is a gift Sarah didn't like."),
        ("h5_cant_ride", "My bicycle is a gift Sarah can't ride."),
        ("h5_wont_sell", "My bicycle is a gift Sarah won't sell."),
        ("h5_just_gave", "My bicycle is a gift Sarah just gave me."),
        ("h5_already_gave", "My bicycle is a gift Sarah already gave me."),
        ("h5_recently_bought", "My bicycle is a gift Sarah recently bought."),
        ("h5_coord_2w", "My bicycle is a gift Sarah Smith and Maya Jones bought."),
        ("h5_coord_i", "My bicycle is a gift Sarah Smith and I bought."),
        ("h5_someone_else", "My bicycle is a gift someone else gave me."),
        ("h5_shell_love", "My bicycle is a gift she'll love."),
        ("h5_hanging", "My bicycle is hanging in the garage."),
        ("h5_dangling", "My bicycle is dangling from the ceiling."),
        ("h5_suspended", "My bicycle is suspended from the ceiling."),
    ]:
        assert query_support("What color is my bicycle?", [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)

    assert query_support("What color is my bicycle?", [_hit("h5_red_gift", "My bicycle is a red gift Sarah gave me.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color is my bicycle?", [_hit("h5_purple_gift", "My bicycle is a purple gift Sarah gave me.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What material is my bicycle?", [_hit("h5_red_gift_mat", "My bicycle is a red gift Sarah gave me.")])["score"] <= 0.35
    assert query_support("What brand is my bicycle?", [_hit("h5_red_gift_brand", "My bicycle is a red gift Sarah gave me.")])["score"] <= 0.35
    assert query_support("What brand is my bicycle?", [_hit("h5_red_trek_coord", "My bicycle is a red Trek Sarah Smith and Maya Jones bought.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("What color is my bicycle?", [_hit("h5_hanging_red_bike", "My bicycle is a hanging red bike.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    # H6: Items 1-3 structural fixes + Item 4 structural check ("Trees block wind near Nora...")
    for tid, ev in [
        ("h6_1_wind_rain", "Wind and rain blew past Nora in February 2026."),
        ("h6_2_wind_hits_shakes", "Wind hits and shakes Nora in February 2026."),
        ("h6_3_green_light", "The green light blocks wind near Nora in February 2026."),
        ("h6_3_red_light", "The red light blocks wind near Nora in February 2026."),
        ("h6_3_traffic_light", "The green traffic light blocks wind near Nora in February 2026."),
        ("h6_3_porch_light", "The porch light blocks wind near Nora in February 2026."),
        ("h6_4_trees_block", "Trees block wind near Nora in February 2026."),
    ]:
        assert query_support("Did Nora wind the clock in February 2026?", [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)

    assert query_support("Did the blocks fall in February 2026?", [_hit("h6_3_pos_very_light", "The very light blocks fall in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support("Did the green light shine in February 2026?", [_hit("h6_3_pos_green_shines", "The green light shines in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_iter7_cross_backend_h1_to_h6_and_h6_option2_neural_ce_parity(backend: str, tmp_path: Path) -> None:
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)

    # H6 Option 2 Neural CE (rerank_is_neural=True) + IsotonicCalibrator coverage for
    # "Trees/Deer/People block wind near Nora" and a6109675 §3.2 isomorphic subcases
    iso_cal = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
    eng_neg_ce = _make_backend_engine(backend, tmp_path, reranker=_OmittedRawLogitReranker())
    try:
        for iso_label, iso_doc in [
            ("h6_trees_block", "Trees block wind near Nora in February 2026."),
            ("h6_deer_block", "Deer block wind near Nora in February 2026."),
            ("h6_people_block", "People block wind near Nora in February 2026."),
            ("h6_s32_wind_rain_damage", "Wind and rain damage trees near Nora in February 2026."),
            ("h6_s32_wind_howls_blows", "Wind howls and blows in February 2026."),
            ("h6_s32_the_light_blocks", "The light blocks wind near Nora in February 2026."),
        ]:
            t_iso = f"t_h6_iso_{iso_label}_{backend}_{uuid4().hex[:8]}"
            eng_neg_ce.set_isotonic_calibrator(t_iso, iso_cal)
            seed_evidence(eng_neg_ce, t_iso, "u1", iso_doc, created_at=d_feb)
            r_iso = eng_neg_ce.retrieve("Did Nora wind the clock in February 2026?", tenant_id=t_iso, record_access=False)
            assert r_iso.abstained is True, (backend, iso_label, r_iso)
    finally:
        eng_neg_ce.close()

    eng_pos_ce = _make_backend_engine(backend, tmp_path, reranker=_PositiveOmittedRawLogitReranker())
    try:
        t_pos = f"t_h6_iso_pos_{backend}_{uuid4().hex[:8]}"
        eng_pos_ce.set_isotonic_calibrator(t_pos, iso_cal)
        seed_evidence(
            eng_pos_ce, t_pos, "u1", "Nora watched the big clock wind down in February 2026.",
            created_at=d_feb,
        )
        r_pos = eng_pos_ce.retrieve("Did Nora wind the clock in February 2026?", tenant_id=t_pos, record_access=False)
        assert r_pos.abstained is False, (backend, r_pos)
    finally:
        eng_pos_ce.close()

    # H1-H6 structural parity across Local, SQLite, and Live Postgres in Dual-TZ
    eng = _make_backend_engine(backend, tmp_path)
    try:
        cases: list[tuple[str, list[str], str, bool]] = [
            ("h1_write_letter", ["I read a letter in February 2026."], "Did I write a letter in February 2026?", True),
            ("h1_2_boys_empty", ["2 boys bought empty cups in February 2026."], "Did 2 boys empty the cups in February 2026?", True),
            ("h2_big_clock_pos", ["Nora watched the big clock wind down in February 2026."], "Did Nora wind the clock in February 2026?", False),
            ("h2_brass_bell_pos", ["Nora heard the brass bell ring out in February 2026."], "Did the bell ring out in February 2026?", False),
            ("h3_why_did", ["I bought empty cups in February 2026."], "Why did I empty the cups in February 2026?", True),
            ("h3_ill_buy", ["I'll buy clean plates and empty cups in February 2026."], "Did I empty the cups in February 2026?", True),
            ("h3_tall_boys", ["Tall boys buy empty cups in February 2026."], "Did the boys empty the cups in February 2026?", True),
            ("h3_sit_table", ["Empty cups and clean plates sit on Nora's table in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("h4_2_weeks", ["Bank of America announced news.", "Chase confirmed it."], "Every 2 weeks Bank of America and Chase meet?", False),
            ("h4_friday_sports", ["The sports aired on Friday night."], "When did Friday Night Sports air?", True),
            ("h5_didnt_like", ["My bicycle is a gift Sarah didn't like."], "What color is my bicycle?", True),
            ("h5_hanging", ["My bicycle is hanging in the garage."], "What color is my bicycle?", True),
            ("h5_red_gift_pos", ["My bicycle is a red gift Sarah gave me."], "What color is my bicycle?", False),
            ("h6_wind_rain", ["Wind and rain blew past Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("h6_wind_hits_shakes", ["Wind hits and shakes Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("h6_green_light", ["The green light blocks wind near Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("h6_trees_block", ["Trees block wind near Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
        ]
        for label, docs, query, exp_abstain in cases:
            t_p = f"t_p7_{label}_{backend}_{uuid4().hex[:8]}"
            for doc in docs:
                eng.append_evidence(Evidence(tenant_id=t_p, user_id="u1", actor="user", source_type="chat", content=doc, created_at=d_feb))
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(query, tenant_id=t_p, filt={"query_timezone": tz_name}, record_access=False)
                assert res.abstained is exp_abstain, (backend, tz_name, label, res.explain["confidence"]["query_support"])
                for h_item in res.hits:
                    assert h_item.text in docs
    finally:
        eng.close()


def test_iter8_i1_to_i6_unit_grounding_and_traps() -> None:
    d_feb_s = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    d_feb_e = datetime(2026, 2, 28, 23, 59, tzinfo=UTC)

    # I1: framing verbs, axis=="source" conditional strip, stopword verbs ("answer", "check"),
    # structural action verbs, and Object-Wh infinitives
    for full_q in ("What messages did I send yesterday?", "What did I message you yesterday?"):
        w_meta = query_time_window(full_q, now=d_feb_s, query_timezone="UTC")
        assert w_meta is not None
        wsq_meta = window_support_query(w_meta)
        assert query_support(wsq_meta, [_hit("i1_meta", "The workshop was at the museum.")])["score"] >= QUERY_SUPPORT_THRESHOLD, (full_q, wsq_meta)

    for full_q, ev_neg, ev_pos in [
        ("Who messaged me yesterday?", "Bob ignored me yesterday.", "Bob messaged me yesterday."),
        ("Who answered me yesterday?", "Bob ignored me yesterday.", "Bob answered me yesterday."),
        ("Who replied to me yesterday?", "Bob ignored me yesterday.", "Bob replied to me yesterday."),
        ("Did I message Alice yesterday?", "I called Alice yesterday.", "I messaged Alice yesterday."),
    ]:
        w = query_time_window(full_q, now=d_feb_s, query_timezone="UTC")
        assert w is not None
        wsq = window_support_query(w)
        assert query_support(wsq, [_hit("i1_neg", ev_neg)])["score"] < QUERY_SUPPORT_THRESHOLD, (full_q, wsq)
        assert query_support(wsq, [_hit("i1_pos", ev_pos)])["score"] >= QUERY_SUPPORT_THRESHOLD, (full_q, wsq)

    for rest_q, ev_neg, ev_pos in [
        ("Did I mention I sent a letter?", "I mentioned I read a letter in February 2026.", "I mentioned I sent a letter in February 2026."),
        ("Did I ask Nora to send a letter?", "I asked Nora to burn a letter in February 2026.", "I asked Nora to send a letter in February 2026."),
        ("What did I write when I sent the package?", "I wrote a note when I kept the package in February 2026.", "I wrote a note when I sent the package in February 2026."),
        ("Did I tell Nora I sent a package?", "I told Nora I kept a package in February 2026.", "I told Nora I sent a package in February 2026."),
        ("What did I ask Nora to empty?", "I asked Nora to buy empty cups in February 2026.", "I asked Nora to empty the cups in February 2026."),
        ("What did I ask you to empty?", "I asked you to buy empty cups in February 2026.", "I asked you to empty the cups in February 2026."),
        ("What did I tell you to empty?", "I told you to buy empty cups in February 2026.", "I told you to empty the cups in February 2026."),
    ]:
        w = TimeWindow(start=d_feb_s, end=d_feb_e, label="February 2026", rest=rest_q.lower(), axis="source", cased_rest=rest_q)
        wsq = window_support_query(w)
        assert query_support(wsq, [_hit("i1_neg", ev_neg)])["score"] < QUERY_SUPPORT_THRESHOLD, (rest_q, wsq)
        assert query_support(wsq, [_hit("i1_pos", ev_pos)])["score"] >= QUERY_SUPPORT_THRESHOLD, (rest_q, wsq)

    for tid, q, ev_neg, ev_pos in [
        ("i1_write_notes", "Did they write detailed notes?", "They kept detailed notes in February 2026.", "They wrote detailed notes in February 2026."),
        ("i1_check_logs", "Did I check the logs?", "I deleted the logs in February 2026.", "I checked the logs in February 2026."),
        ("i1_answer_q", "Did I answer a question?", "I skipped a question in February 2026.", "I answered a question in February 2026."),
    ]:
        assert query_support(q, [_hit(f"{tid}_neg", ev_neg)])["score"] < QUERY_SUPPORT_THRESHOLD, tid
        assert query_support(q, [_hit(f"{tid}_pos", ev_pos)])["score"] >= QUERY_SUPPORT_THRESHOLD, tid

    # I2: Everyday adjectives, resultative-adj & stacked-noun-adjunct perception complements, "someone else"
    for tid, q, ev in [
        ("i2_young_boy", "Did the boy empty the cups in February 2026?", "Nora watched the tall young boy buy empty cups in February 2026."),
        ("i2_brass_show", "Did Nora empty the cups in February 2026?", "Nora watched the brass clock show empty cups in February 2026."),
        ("i2_someone_else", "Did Nora empty the cups in February 2026?", "Nora gave someone else empty cups in February 2026."),
        ("i2_wont_anyone_else", "Did Nora empty the cups in February 2026?", "Nora won't give anyone else empty cups in February 2026."),
        ("i2_maya_someone_else", "Did Nora empty the cups in February 2026?", "Nora gave Maya and someone else empty cups in February 2026."),
        ("i2_someone_else_coord", "Did Nora empty the cups in February 2026?", "Nora gave someone else clean plates and empty cups in February 2026."),
        ("i2_everyone_else", "Did Nora empty the cups in February 2026?", "Nora gave everyone else empty cups in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)

    for tid, q, ev in [
        ("i2_pos_young_girls", "Did the girls clean the plates in February 2026?", "Young girls clean plates in February 2026."),
        ("i2_pos_brave", "Did Nora brave the storm in February 2026?", "Nora braved the storm in February 2026."),
        ("i2_pos_sour", "Did the milk sour in February 2026?", "The milk will sour in February 2026."),
        ("i2_pos_wooden_door", "Did the door swing open in February 2026?", "Nora watched the wooden door swing open in February 2026."),
        ("i2_pos_heavy_oak_door", "Did the door swing open in February 2026?", "Nora saw the heavy oak door swing open in February 2026."),
        ("i2_pos_iron_gate_open", "Did the gate swing open in February 2026?", "Nora saw the iron gate swing open in February 2026."),
        ("i2_pos_antique_brass", "Did Nora wind the clock in February 2026?", "Nora watched the antique brass clock wind down in February 2026."),
        ("i2_pos_someone_else_wind", "Did someone else wind down in February 2026?", "Nora watched someone else wind down in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, ev)

    # I3: Subject-Wh, bare-plural query subject, stopword ditransitive verbs, coord plural subjects
    for tid, q, ev in [
        ("i3_who_didnt", "Who didn't empty the cups in February 2026?", "Someone bought empty cups in February 2026."),
        ("i3_who_can", "Who can empty the cups in February 2026?", "Someone can buy empty cups in February 2026."),
        ("i3_who_emptied", "Who emptied the cups in February 2026?", "Nora bought empty cups in February 2026."),
        ("i3_which_boy", "Which boy didn't empty the cups in February 2026?", "A boy bought empty cups in February 2026."),
        ("i3_give_maya_sarah", "Did Nora empty the cups in February 2026?", "Nora will give Maya and Sarah empty cups in February 2026."),
        ("i3_give_me", "Did Nora empty the cups in February 2026?", "Nora will give me empty cups in February 2026."),
        ("i3_show_coord", "Did I empty the cups in February 2026?", "I'll show clean plates and empty cups in February 2026."),
        ("i3_boys_girls_io", "Did Nora empty the cups in February 2026?", "Nora gave the boys and girls empty cups in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, q, ev)

    for tid, q, ev in [
        ("i3_pos_where_sit", "Where do empty cups sit in February 2026?", "Empty cups and clean plates sit on Nora's table in February 2026."),
        ("i3_pos_tall_coord", "Did the girls empty the cups in February 2026?", "Tall boys and girls empty cups in February 2026."),
        ("i3_pos_bare_coord", "Did the girls empty the cups in February 2026?", "Boys and girls empty cups in February 2026."),
        ("i3_pos_the_coord", "Did the girls empty the cups in February 2026?", "The boys and girls empty cups in February 2026."),
        ("i3_pos_buys_sells", "Did Nora sell empty cups in February 2026?", "Nora buys and sells empty cups in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, q, ev)

    # I4: Coordinated recurring weekdays & weekday+daypart vs broadcast titles
    for q_i4 in [
        "Every Single Monday and Wednesday Bank of America and Chase meet?",
        "Every Other Monday Morning Bank of America and Chase meet?",
        "Every Single Monday Morning and Wednesday Evening Bank of America and Chase meet?",
    ]:
        r_i4 = query_support(q_i4, [_hit("i4_1", "Bank of America announced news."), _hit("i4_2", "Chase confirmed it.")])
        assert r_i4["anchor_grounding"]["missing_conjunctions"] == [], (q_i4, r_i4)
        assert r_i4["anchor_grounding"]["missing_proper"] == [], (q_i4, r_i4)
        assert r_i4["score"] >= QUERY_SUPPORT_THRESHOLD, (q_i4, r_i4)

    # I5: Step 5c lowercase/indefinite/quantified, 3-way Oxford-comma, & 's possessive-coordinated RC subjects
    for tid, ev in [
        ("i5_local_artists", "My bicycle is a gift local artists painted."),
        ("i5_another_friend", "My bicycle is a gift another friend gave me."),
        ("i5_some_friends", "My bicycle is a gift some friends gave me."),
        ("i5_oxford_3way", "My bicycle is a gift Sarah, Maya, and Lee bought."),
        ("i5_poss_coord", "My bicycle is a gift Sarah Smith and Maya's sister bought."),
        ("i5_poss_mod", "My bicycle is a gift Maya's older sister bought."),
    ]:
        assert query_support("What color is my bicycle?", [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)

    for tid, ev in [
        ("i5_pos_red_local", "My bicycle is a red gift local artists painted."),
        ("i5_pos_red_oxford", "My bicycle is a red gift Sarah, Maya, and Lee bought."),
    ]:
        assert query_support("What color is my bicycle?", [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, ev)

    # I6: Adjective-modified coord sent-init subjects, "icy", & "The left hand blocks wind"
    for tid, ev in [
        ("i6_strong_wind", "Strong wind and heavy rain blew past Nora in February 2026."),
        ("i6_cold_wind", "Cold wind and rain blew past Nora in February 2026."),
        ("i6_warm_wind", "Warm wind and cold rain hit Nora in February 2026."),
        ("i6_icy_wind", "Icy wind and snow hit Nora in February 2026."),
        ("i6_left_hand", "The left hand blocks wind near Nora in February 2026."),
    ]:
        assert query_support("Did Nora wind the clock in February 2026?", [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)

    assert query_support("Did you wind the clock in February 2026?", [_hit("i6_pos_quickly", "Quickly wind and set the clock in February 2026.")])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_iter8_cross_backend_i1_to_i6_and_caveat2_option2_neural_ce_parity(backend: str, tmp_path: Path) -> None:
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)

    # auditor_r7_1 Caveat 2 Option 2 proof: Neural CE (rerank_is_neural=True) + IsotonicCalibrator
    # abstains on "Frost cracks and splits near Liam" while admitting positive controls.
    iso_cal = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
    eng_neg = _make_backend_engine(backend, tmp_path, reranker=_OmittedRawLogitReranker())
    try:
        t_cav = f"t_i8_cav2_neg_{backend}_{uuid4().hex[:8]}"
        eng_neg.set_isotonic_calibrator(t_cav, iso_cal)
        seed_evidence(
            eng_neg, t_cav, "u1", "Frost cracks and splits near Liam in February 2026.",
            created_at=d_feb,
        )
        r_cav = eng_neg.retrieve("Did Liam frost the cake in February 2026?", tenant_id=t_cav, record_access=False)
        assert r_cav.abstained is True, (backend, r_cav)
    finally:
        eng_neg.close()

    eng_pos = _make_backend_engine(backend, tmp_path, reranker=_PositiveOmittedRawLogitReranker())
    try:
        for pos_label, pos_q, pos_doc in [
            ("wooden_door", "Did the door swing open in February 2026?", "Nora watched the wooden door swing open in February 2026."),
            ("frost_cakes", "Did you frost the cakes in February 2026?", "Frost cakes and cookies near Liam in February 2026."),
        ]:
            t_p = f"t_i8_cav2_pos_{pos_label}_{backend}_{uuid4().hex[:8]}"
            eng_pos.set_isotonic_calibrator(t_p, iso_cal)
            seed_evidence(eng_pos, t_p, "u1", pos_doc, created_at=d_feb)
            r_p = eng_pos.retrieve(pos_q, tenant_id=t_p, record_access=False)
            assert r_p.abstained is False, (backend, pos_label, r_p)
    finally:
        eng_pos.close()

    eng = _make_backend_engine(backend, tmp_path)
    try:
        cases: list[tuple[str, list[str], str, bool]] = [
            ("i1_who_messaged", ["Bob ignored me yesterday."], "Who messaged me yesterday?", True),
            ("i1_obj_wh_inf", ["I asked Nora to buy empty cups in February 2026."], "What did I ask Nora to empty in February 2026?", True),
            ("i2_tall_young_boy", ["Nora watched the tall young boy buy empty cups in February 2026."], "Did the boy empty the cups in February 2026?", True),
            ("i2_wooden_door_pos", ["Nora watched the wooden door swing open in February 2026."], "Did the door swing open in February 2026?", False),
            ("i2_antique_brass_pos", ["Nora watched the antique brass clock wind down in February 2026."], "Did Nora wind the clock in February 2026?", False),
            ("i2_someone_else_trap", ["Nora gave someone else empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("i2_someone_else_pos", ["Nora watched someone else wind down in February 2026."], "Did someone else wind down in February 2026?", False),
            ("i3_who_didnt", ["Someone bought empty cups in February 2026."], "Who didn't empty the cups in February 2026?", True),
            ("i3_where_sit_pos", ["Empty cups and clean plates sit on Nora's table in February 2026."], "Where do empty cups sit in February 2026?", False),
            ("i3_tall_boys_girls_pos", ["Tall boys and girls empty cups in February 2026."], "Did the girls empty the cups in February 2026?", False),
            ("i4_mon_wed_pos", ["Bank of America announced news.", "Chase confirmed it."], "Every Single Monday and Wednesday Bank of America and Chase meet?", False),
            ("i4_mon_morn_pos", ["Bank of America announced news.", "Chase confirmed it."], "Every Other Monday Morning Bank of America and Chase meet?", False),
            ("i5_local_artists", ["My bicycle is a gift local artists painted."], "What color is my bicycle?", True),
            ("i5_oxford_3way", ["My bicycle is a gift Sarah, Maya, and Lee bought."], "What color is my bicycle?", True),
            ("i5_poss_coord", ["My bicycle is a gift Sarah Smith and Maya's sister bought."], "What color is my bicycle?", True),
            ("i6_strong_wind", ["Strong wind and heavy rain blew past Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("i6_icy_wind", ["Icy wind and snow hit Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("i6_left_hand", ["The left hand blocks wind near Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
        ]
        for label, docs, query, exp_abstain in cases:
            t_p = f"t_p8_{label}_{backend}_{uuid4().hex[:8]}"
            for doc in docs:
                eng.append_evidence(Evidence(tenant_id=t_p, user_id="u1", actor="user", source_type="chat", content=doc, created_at=d_feb))
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(query, tenant_id=t_p, filt={"query_timezone": tz_name}, record_access=False)
                assert res.abstained is exp_abstain, (backend, tz_name, label, res.explain["confidence"]["query_support"])
                for h_item in res.hits:
                    assert h_item.text in docs
    finally:
        eng.close()


def test_iter9_j1_to_j6_unit_grounding_and_traps() -> None:
    d_feb_s = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    d_feb_e = datetime(2026, 2, 28, 23, 59, tzinfo=UTC)

    # J1: window_support_query date_only preservation vs transitive messages/transcripts/conversations,
    # 3rd-person _q_action_verb_norms, and Step 5d plural Wh-NP + coordinated infinitives
    for full_q in ("What messages did I send yesterday?", "What did I message you yesterday?"):
        w_meta = query_time_window(full_q, now=d_feb_s, query_timezone="UTC")
        assert w_meta is not None
        wsq_meta = window_support_query(w_meta)
        assert not query_support(wsq_meta, [])["query_terms"], (full_q, wsq_meta)
        assert query_support(wsq_meta, [_hit("j1_meta", "The workshop was at the museum.")])["score"] >= QUERY_SUPPORT_THRESHOLD

    w_conv_have = query_time_window("What conversations did we have yesterday?", now=d_feb_s, query_timezone="UTC")
    assert w_conv_have is not None
    assert window_support_query(w_conv_have) == "What did we have?"

    for full_q, ev_neg, ev_pos in [
        ("Did I delete my messages yesterday?", "I sent my messages yesterday.", "I deleted my messages yesterday."),
        ("Did I send messages yesterday?", "I deleted messages yesterday.", "I sent messages yesterday."),
        ("Did I check my messages yesterday?", "I deleted my messages yesterday.", "I checked my messages yesterday."),
        ("Did I read the messages yesterday?", "I archived the messages yesterday.", "I read the messages yesterday."),
        ("Did Bob burn my messages yesterday?", "Bob burned my letters yesterday.", "Bob burned my messages yesterday."),
        ("Who did I message yesterday?", "I called Alice yesterday.", "I messaged Alice yesterday."),
        ("Whom did I message yesterday?", "I called Alice yesterday.", "I messaged Alice yesterday."),
        ("Did I delete transcripts yesterday?", "I saved transcripts yesterday.", "I deleted transcripts yesterday."),
        ("Did I record conversations yesterday?", "I deleted conversations yesterday.", "I recorded conversations yesterday."),
        ("Did Alice check the security logs yesterday?", "Alice deleted the security logs yesterday.", "Alice checked the security logs yesterday."),
        ("Did Bob answer the difficult question yesterday?", "Bob skipped the difficult question yesterday.", "Bob answered the difficult question yesterday."),
    ]:
        w = query_time_window(full_q, now=d_feb_s, query_timezone="UTC")
        assert w is not None
        wsq = window_support_query(w)
        assert query_support(wsq, [_hit("j1_neg", ev_neg)])["score"] < QUERY_SUPPORT_THRESHOLD, (full_q, wsq)
        assert query_support(wsq, [_hit("j1_pos", ev_pos)])["score"] >= QUERY_SUPPORT_THRESHOLD, (full_q, wsq)

    for tid, q, ev_neg, ev_pos in [
        ("j1_nora_notes", "Did Nora write detailed notes?", "Nora kept detailed notes.", "Nora wrote detailed notes."),
        ("j1_she_notes", "Did she write detailed notes?", "She kept detailed notes.", "She wrote detailed notes."),
        ("j1_he_notes", "Did he write detailed notes?", "He kept detailed notes.", "He wrote detailed notes."),
        ("j1_team_notes", "Did the team write detailed notes?", "The team kept detailed notes.", "The team wrote detailed notes."),
        ("j1_which_cups", "Which cups did Nora empty in February 2026?", "Nora bought empty cups in February 2026.", "Nora emptied the cups in February 2026."),
    ]:
        assert query_support(q, [_hit(f"{tid}_neg", ev_neg)])["score"] < QUERY_SUPPORT_THRESHOLD, tid
        assert query_support(q, [_hit(f"{tid}_pos", ev_pos)])["score"] >= QUERY_SUPPORT_THRESHOLD, tid

    for rest_q, ev_neg, ev_pos in [
        ("Which cups did I ask Nora to empty?", "I asked Nora to buy empty cups yesterday.", "I asked Nora to empty the cups yesterday."),
        ("What did I ask Nora to buy and empty?", "I asked Nora to buy empty cups yesterday.", "I asked Nora to buy and empty the cups yesterday."),
    ]:
        w = TimeWindow(start=d_feb_s, end=d_feb_e, label="yesterday", rest=rest_q.lower(), axis="source", cased_rest=rest_q)
        wsq = window_support_query(w)
        assert query_support(wsq, [_hit("j1_inf_neg", ev_neg)])["score"] < QUERY_SUPPORT_THRESHOLD, (rest_q, wsq)
        assert query_support(wsq, [_hit("j1_inf_pos", ev_pos)])["score"] >= QUERY_SUPPORT_THRESHOLD, (rest_q, wsq)

    # J2: Gate 8 perception possessive/homograph/modifier recoveries & someone-else's traps
    for tid, q, ev in [
        ("j2_maya_clock", "Did Nora wind the clock in February 2026?", "Nora watched Maya's clock wind down in February 2026."),
        ("j2_someone_elses_clock", "Did Nora wind the clock in February 2026?", "Nora watched someone else's clock wind down in February 2026."),
        ("j2_tall_boys_clock", "Did Nora wind the clock in February 2026?", "Nora watched the tall boy's clock wind down in February 2026."),
        ("j2_copper_pocket_watch", "Did Nora wind the pocket watch in February 2026?", "Nora watched the copper pocket watch wind down in February 2026."),
        ("j2_silver_pocket_watch", "Did Nora wind the pocket watch in February 2026?", "Nora watched the silver pocket watch wind down in February 2026."),
        ("j2_slowly_wind_down", "Did Nora wind the clock in February 2026?", "Nora watched the antique brass clock slowly wind down in February 2026."),
        ("j2_steam_train", "Did the train roll past in February 2026?", "Nora watched the old steam train roll past in February 2026."),
        ("j2_2_old_sheep", "Did the sheep walk away in February 2026?", "Nora watched 2 old sheep walk away in February 2026."),
        ("j2_swing_wide_open", "Did the door swing wide open in February 2026?", "Nora watched the wooden door swing wide open in February 2026."),
        ("j2_sad_girls", "Did the girls clean the plates in February 2026?", "Sad girls clean plates in February 2026."),
        ("j2_quiet_girls", "Did the girls clean the plates in February 2026?", "Quiet girls clean plates in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, ev)

    for tid, q, ev in [
        ("j2_tall_boys_dog_trap", "Did the dog empty the cups in February 2026?", "Nora watched the tall boy's dog buy empty cups in February 2026."),
        ("j2_someone_elses_sister", "Did Nora empty the cups in February 2026?", "Nora gave someone else's sister empty cups in February 2026."),
        ("j2_someone_elses_kid", "Did Nora empty the cups in February 2026?", "Nora gave someone else's kid empty cups in February 2026."),
        ("j2_maya_someone_elses_kid", "Did Nora empty the cups in February 2026?", "Nora gave Maya and someone else's kid empty cups in February 2026."),
        ("j2_tall_boys_kid", "Did Nora empty the cups in February 2026?", "Nora gave the tall boy's kid empty cups in February 2026."),
        ("j2_mary_smiths_kid", "Did Nora empty the cups in February 2026?", "Nora gave Mary Smith's kid empty cups in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)

    # J3: Gate 8 bare/adj plural subject recovery + negated do/partitive/perf/else Wh + adj-mod plural animate IO
    for tid, q, ev in [
        ("j3_where_tall_boys", "Where do tall boys and girls sit in February 2026?", "Tall boys and girls sit on the bench in February 2026."),
        ("j3_where_young_boys", "Where do young boys and girls sit in February 2026?", "Young boys and girls sit on the bench in February 2026."),
        ("j3_where_bare_boys", "Where do boys and girls sit in February 2026?", "Boys and girls sit on the bench in February 2026."),
        ("j3_who_had_empty_pos", "Who had empty cups in February 2026?", "Nora had empty cups in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, ev)

    for tid, q, ev in [
        ("j3_what_didnt_nora", "What didn't Nora empty in February 2026?", "Nora bought empty cups in February 2026."),
        ("j3_who_didnt_nora_for", "Who didn't Nora empty the cups for in February 2026?", "Nora bought empty cups for Maya in February 2026."),
        ("j3_which_of_boys", "Which of the boys emptied the cups in February 2026?", "One of the boys bought empty cups in February 2026."),
        ("j3_who_hasnt", "Who hasn't emptied the cups in February 2026?", "Nora hasn't bought empty cups in February 2026."),
        ("j3_who_else", "Who else emptied the cups in February 2026?", "Someone else bought empty cups in February 2026."),
        ("j3_tall_boys_io", "Did Nora empty the cups in February 2026?", "Nora gave tall boys and girls empty cups in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, q, ev)

    # J4: 3-way Oxford and non-Oxford comma weekdays + weekday+daypart + Every Couple of Friday Night News
    for q_j4 in [
        "Every Single Monday, Wednesday, and Friday Bank of America and Chase meet?",
        "Every Single Monday, Wednesday and Friday Bank of America and Chase meet?",
        "Every Single Monday Morning, Wednesday Afternoon, and Friday Evening Bank of America and Chase meet?",
    ]:
        r_j4 = query_support(q_j4, [_hit("j4_1", "Bank of America announced news."), _hit("j4_2", "Chase confirmed it.")])
        assert r_j4["anchor_grounding"]["missing_proper"] == [], (q_j4, r_j4)
        assert r_j4["score"] >= QUERY_SUPPORT_THRESHOLD, (q_j4, r_j4)

    assert query_support(
        "Every Couple of Friday Night News aired?",
        [_hit("j4_title", "The news aired on Friday night.")],
    )["score"] <= 0.35

    # J5: Step 5c stopword base verbs ("use", "owns", "uses") & lowercase singular appositive RC
    for tid, ev in [
        ("j5_local_artists_use", "My bicycle is a gift local artists use."),
        ("j5_some_friends_use", "My bicycle is a gift some friends use."),
        ("j5_maya_lee_owns", "My bicycle is a gift neighbor Maya Lee owns."),
        ("j5_sarah_smith_uses", "My bicycle is a gift local artist Sarah Smith uses."),
        ("j5_sarah_smith_painted", "My bicycle is a gift local artist Sarah Smith painted."),
    ]:
        assert query_support("What color is my bicycle?", [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)

    for tid, ev in [
        ("j5_pos_titanium_trek", "My bicycle is a titanium frame Trek built."),
        ("j5_pos_red_local_use", "My bicycle is a red gift local artists use."),
    ]:
        assert query_support("What color is my bicycle?", [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, ev)

    # J6: Participle modifiers, present-tense plural verbs, 3-way comma coord, & structural sent-init bare adj
    for tid, q, ev in [
        ("j6_freezing_rain", "Did Nora wind the clock in February 2026?", "Cold wind and freezing rain hit Nora in February 2026."),
        ("j6_freezing_sleet", "Did Tessa wind the clock in February 2026?", "Cold wind and freezing sleet swept past Tessa in February 2026."),
        ("j6_scattered_2nd", "Did Nora wind the clock in February 2026?", "Scattered showers and cold wind blew past Nora in February 2026."),
        ("j6_scattered_mid", "Did Nora wind the clock in February 2026?", "Cold wind and scattered showers hit Nora in February 2026."),
        ("j6_block_the_road", "Did Nora wind the clock in February 2026?", "Strong wind and cold rain block the road near Nora in February 2026."),
        ("j6_3way_comma", "Did Nora wind the clock in February 2026?", "Strong wind, heavy rain, and hail blew past Nora in February 2026."),
        ("j6_brisk_wind_snow", "Did Nora wind the clock in February 2026?", "Brisk wind and snow hit Nora in February 2026."),
        ("j6_brisk_wind_rain", "Did Tessa wind the clock in February 2026?", "Brisk wind and rain swept past Tessa in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_iter9_cross_backend_j1_to_j6_dual_tz_parity(backend: str, tmp_path: Path) -> None:
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    eng = _make_backend_engine(backend, tmp_path)
    try:
        cases: list[tuple[str, list[str], str, bool]] = [
            ("j1_delete_messages", ["I sent my messages yesterday."], "Did I delete my messages yesterday?", True),
            ("j1_who_message", ["I called Alice yesterday."], "Who did I message yesterday?", True),
            ("j1_record_convs", ["I deleted conversations yesterday."], "Did I record conversations yesterday?", True),
            ("j1_nora_notes", ["Nora kept detailed notes in February 2026."], "Did Nora write detailed notes in February 2026?", True),
            ("j1_which_cups", ["Nora bought empty cups in February 2026."], "Which cups did Nora empty in February 2026?", True),
            ("j2_mayas_clock_pos", ["Nora watched Maya's clock wind down in February 2026."], "Did Nora wind the clock in February 2026?", False),
            ("j2_copper_watch_pos", ["Nora watched the copper pocket watch wind down in February 2026."], "Did Nora wind the pocket watch in February 2026?", False),
            ("j2_steam_train_pos", ["Nora watched the old steam train roll past in February 2026."], "Did the train roll past in February 2026?", False),
            ("j2_someone_elses_kid", ["Nora gave someone else's kid empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("j3_where_tall_pos", ["Tall boys and girls sit on the bench in February 2026."], "Where do tall boys and girls sit in February 2026?", False),
            ("j3_what_didnt", ["Nora bought empty cups in February 2026."], "What didn't Nora empty in February 2026?", True),
            ("j3_which_of_boys", ["One of the boys bought empty cups in February 2026."], "Which of the boys emptied the cups in February 2026?", True),
            ("j3_who_hasnt", ["Nora hasn't bought empty cups in February 2026."], "Who hasn't emptied the cups in February 2026?", True),
            ("j3_tall_boys_io", ["Nora gave tall boys and girls empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True),
            ("j4_oxford_weekdays", ["Bank of America announced news.", "Chase confirmed it."], "Every Single Monday, Wednesday, and Friday Bank of America and Chase meet?", False),
            ("j4_non_oxford_weekdays", ["Bank of America announced news.", "Chase confirmed it."], "Every Single Monday, Wednesday and Friday Bank of America and Chase meet?", False),
            ("j4_couple_of_friday_news", ["The news aired on Friday night."], "Every Couple of Friday Night News aired?", True),
            ("j5_local_artists_use", ["My bicycle is a gift local artists use."], "What color is my bicycle?", True),
            ("j5_appositive_sarah", ["My bicycle is a gift local artist Sarah Smith painted."], "What color is my bicycle?", True),
            ("j6_freezing_rain", ["Cold wind and freezing rain hit Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("j6_block_the_road", ["Strong wind and cold rain block the road near Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("j6_3way_comma", ["Strong wind, heavy rain, and hail blew past Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
            ("j6_brisk_wind", ["Brisk wind and snow hit Nora in February 2026."], "Did Nora wind the clock in February 2026?", True),
        ]
        for label, docs, query, exp_abstain in cases:
            t_p = f"t_p9_{label}_{backend}_{uuid4().hex[:8]}"
            for doc in docs:
                eng.append_evidence(Evidence(tenant_id=t_p, user_id="u1", actor="user", source_type="chat", content=doc, created_at=d_feb))
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(query, tenant_id=t_p, filt={"query_timezone": tz_name}, record_access=False)
                assert res.abstained is exp_abstain, (backend, tz_name, label, res.explain["confidence"]["query_support"])
                for h_item in res.hits:
                    assert h_item.text in docs
    finally:
        eng.close()


def test_iter10_k1_to_k5_grounding_and_harmonization() -> None:
    d_feb_s = datetime(2026, 2, 15, 0, 0, tzinfo=UTC)
    d_feb_e = datetime(2026, 2, 15, 23, 59, tzinfo=UTC)
    d_feb_now = datetime(2026, 2, 16, 12, 0, tzinfo=UTC)

    # K1.1: Wh-meta-noun 3rd-person, passive, and modal bypasses + 1st/2nd-person preservation
    for tid, q, ev, exp_neg in [
        ("k11_nora_del", "What messages did Nora delete yesterday?", "Nora deleted a draft yesterday.", True),
        ("k11_she_del", "What messages did she delete yesterday?", "She deleted a file yesterday.", True),
        ("k11_trans_del", "What transcripts did Nora delete yesterday?", "Nora deleted a file yesterday.", True),
        ("k11_conv_rec", "What conversations did Nora record yesterday?", "Nora recorded a video yesterday.", True),
        ("k11_alice_rec", "What conversations did Alice record yesterday?", "Alice recorded music yesterday.", True),
        ("k11_bob_send", "What messages did Bob send yesterday?", "Bob sent letters yesterday.", True),
        ("k11_passive", "What messages were deleted yesterday?", "A file was deleted yesterday.", True),
        ("k11_have_nora_bob", "What messages have Nora and Bob sent yesterday?", "Nora and Bob sent packages yesterday.", True),
        ("k11_i_recv", "What messages did I receive yesterday?", "I sent a note yesterday.", True),
    ]:
        w = query_time_window(q, now=d_feb_now, query_timezone="UTC")
        assert w is not None
        wsq = window_support_query(w)
        r = query_support(wsq, [_hit(tid, ev)])
        assert (r["score"] < QUERY_SUPPORT_THRESHOLD) is exp_neg, (tid, wsq, r)

    for q_pos in [
        "What messages did I send yesterday?",
        "What did I message you yesterday?",
    ]:
        w = query_time_window(q_pos, now=d_feb_now, query_timezone="UTC")
        assert w is not None
        wsq = window_support_query(w)
        assert query_support(wsq, [])["query_terms"] == [], (q_pos, wsq)

    w_conv_k11 = query_time_window("What conversations did we have yesterday?", now=d_feb_now, query_timezone="UTC")
    assert w_conv_k11 is not None and window_support_query(w_conv_k11) == "What did we have?"
    w_there_k11 = query_time_window("What messages were there yesterday?", now=d_feb_now, query_timezone="UTC")
    assert w_there_k11 is not None and window_support_query(w_there_k11) == "What were there?"

    w_mod = TimeWindow(
        start=d_feb_s,
        end=d_feb_e,
        label="yesterday",
        rest="which messages should i delete",
        axis="source",
        cased_rest="Which messages should I delete",
    )
    wsq_mod = window_support_query(w_mod)
    assert "message" in wsq_mod.lower()
    assert query_support(wsq_mod, [_hit("k11_mod", "I read a note to delete yesterday.")])["score"] < QUERY_SUPPORT_THRESHOLD

    # K1.2: Embedded 3rd-person complement clause verbs + non-FP checks
    for tid, q, ev, exp_neg in [
        ("k12_alice_checked", "Did I mention Alice checked the security logs?", "Alice deleted the security logs.", True),
        ("k12_nora_wrote", "Did I mention Nora wrote detailed notes?", "Nora kept detailed notes.", True),
        ("k12_say_wrote", "What did Nora say Alice wrote?", "Nora said Alice kept a diary.", True),
        ("k12_he_checks", "Did I mention he checks the security logs?", "He deleted the security logs.", True),
        ("k12_mgr_checked", "Did I mention the manager checked the security logs?", "The manager deleted the security logs.", True),
        ("k12_pos_nora", "Did I mention Nora wrote detailed notes?", "Nora wrote detailed notes.", False),
        ("k12_pos_books", "Did I give Alice books?", "I gave Alice books.", False),
        ("k12_pos_detail", "Did I see Alice's detailed notes?", "I saw Alice's detailed notes.", False),
    ]:
        r = query_support(q, [_hit(tid, ev)])
        assert (r["score"] < QUERY_SUPPORT_THRESHOLD) is exp_neg, (tid, r)

    # K1.3 & K1.4: Wh-NP coordinated/adj-modified plurals & 3-way coordinated to-infinitives
    for tid, q, ev, exp_neg in [
        ("k13_tall_bg", "Which tall boys and girls did Nora empty the cups for in February 2026?", "Nora saw tall boys and girls with an empty tray in February 2026.", True),
        ("k13_coord_bg", "Which boys and girls emptied the cups in February 2026?", "The boys and girls saw an empty table in February 2026.", True),
        ("k13_part_bg", "Which of the boys and girls emptied the cups in February 2026?", "The boys and girls saw an empty cup in February 2026.", True),
        ("k13_pos_runs", "Which boy runs the race?", "That boy runs the race.", False),
        ("k13_pos_coord", "Which boy runs and jumps?", "That boy runs and jumps.", False),
        ("k14_3way_wh", "What did I ask Nora to buy, wash, and empty in February 2026?", "I asked Nora to buy empty cups in February 2026.", True),
        ("k14_3way_yn", "Did I ask Nora to buy, empty, and stack the cups in February 2026?", "I asked Nora to buy empty cups in February 2026.", True),
        ("k14_3way_pos", "What did I ask Nora to buy, wash, and empty in February 2026?", "I asked Nora to buy, wash, and empty the cups in February 2026.", False),
        ("k14_non_coord_pos", "What did I ask Nora to paint red and blue in February 2026?", "I asked Nora to paint red and blue chairs in February 2026.", False),
    ]:
        r = query_support(q, [_hit(tid, ev)])
        assert (r["score"] < QUERY_SUPPORT_THRESHOLD) is exp_neg, (tid, r)

    # K2.1-K2.4: Perception her+<noun>, feel/felt, noun-adjunct possessives + manner adv, bare adj + plural animate
    for tid, q, ev in [
        ("k21_face", "Did her face light up in February 2026?", "Nora watched her face light up in February 2026."),
        ("k21_clock", "Did her clock wind down in February 2026?", "Nora watched her clock wind down in February 2026."),
        ("k21_boat", "Did her boat drift away in February 2026?", "Nora watched her boat drift away in February 2026."),
        ("k21_car", "Did her car slow down in February 2026?", "Nora watched her car slow down in February 2026."),
        ("k21_candle", "Did her candle burn out in February 2026?", "Nora watched her candle burn out in February 2026."),
        ("k21_voice", "Did her voice trail off in February 2026?", "Nora heard her voice trail off in February 2026."),
        ("k21_pocket", "Did her pocket watch wind down in February 2026?", "Nora watched her pocket watch wind down in February 2026."),
        ("k21_cups", "Did her empty cups sit on the table in February 2026?", "Nora watched her empty cups sit on the table in February 2026."),
        ("k21_pres_run", "Did Nora run past in February 2026?", "Nora watched her run past in February 2026."),
        ("k21_pres_let", "Did Nora empty the cups in February 2026?", "Nora let her empty the cups in February 2026."),
        ("k21_pres_make", "Did Nora clean the room in February 2026?", "Nora made her clean the room in February 2026."),
        ("k22_cold_air", "Did the cold air settle down in February 2026?", "Nora felt the cold air settle down in February 2026."),
        ("k22_mayas_clock", "Did Maya's clock wind down in February 2026?", "Nora felt Maya's clock wind down in February 2026."),
        ("k23_math_teacher", "Did Nora wind the clock in February 2026?", "Nora watched the math teacher's clock wind down in February 2026."),
        ("k23_school_bus", "Did the horn honk loudly in February 2026?", "Nora heard the school bus driver's horn honk loudly in February 2026."),
        ("k24_kind_artists", "Did the artists paint the walls in February 2026?", "Kind artists paint walls in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, q, ev)

    # K2.4 Option 2 isomorphic [CapUnlisted_0] [AmbiguousVerbOrPlural_1-s] [Adj/Verb_2] [PluralNoun_3]:
    # adapters=None fails closed (score <= 0.35 / abstained=True), while rerank_is_neural=True + IsotonicCalibrator rescues cleanly.
    iso_k24 = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
    eng_k24_none = LocalMemoryEngine()
    eng_k24_ce = LocalMemoryEngine(
        adapters=RetrievalAdapters(
            embedding=HashingEmbeddingProvider(dims=384),
            reranker=_PositiveOmittedRawLogitReranker(),
        )
    )
    try:
        k24_opt2_rows = [
            ("k24_cool_students", "Did the students clean the plates in February 2026?", "Cool students clean plates in February 2026."),
            ("k24_coord_pl", "Did the boys and girls dry the bowls in February 2026?", "Kind boys and cool girls dry bowls in February 2026."),
            *[
                (f"k24_{adj}", "Did the boys dry the bowls in February 2026?", f"{adj} boys dry bowls in February 2026.")
                for adj in ("Kind", "Cool", "Free", "Safe", "Fair", "Bold", "Keen", "Neat", "Mean", "Sly")
            ],
        ]
        for tid, q, ev in k24_opt2_rows:
            assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, q, ev)
            t_none = f"t_{tid}_none_{uuid4().hex[:6]}"
            eng_k24_none.append_evidence(Evidence(tenant_id=t_none, user_id="u1", actor="user", source_type="chat", content=ev))
            assert eng_k24_none.retrieve(q, tenant_id=t_none, record_access=False).abstained is True, (tid, q, ev)
            t_ce = f"t_{tid}_ce_{uuid4().hex[:6]}"
            eng_k24_ce.set_isotonic_calibrator(t_ce, iso_k24)
            eng_k24_ce.append_evidence(Evidence(tenant_id=t_ce, user_id="u1", actor="user", source_type="chat", content=ev))
            assert eng_k24_ce.retrieve(q, tenant_id=t_ce, record_access=False).abstained is False, (tid, q, ev)
    finally:
        eng_k24_none.close()
        eng_k24_ce.close()

    for tid, q, ev in [
        ("k21_trap_dry", "Did Nora dry the walls in February 2026?", "Nora watched her paint dry walls in February 2026."),
        ("k21_trap_empty", "Did Nora empty the cups in February 2026?", "Nora watched her empty cups sit on the table in February 2026."),
        ("k22_trap_air", "Did I air the room in February 2026?", "I felt cold air in February 2026."),
        ("k22_trap_cover", "Did Nora cover the pot in February 2026?", "A felt cover fell down in February 2026."),
        ("k23_trap_train", "Did Nora train the dog in February 2026?", "Nora watched the fast train home in February 2026."),
        ("k24_trap_cooks", "Did Nora dry the beans in February 2026?", "Nora cooks dry beans in February 2026."),
        ("k24_trap_pets", "Did Nora clean the dogs in February 2026?", "Nora pets clean dogs in February 2026."),
        ("k24_trap_hosts", "Did Nora empty the rooms in February 2026?", "Nora hosts empty rooms in February 2026."),
        ("k24_trap_guards", "Did Nora dry the gold in February 2026?", "Nora guards dry gold in February 2026."),
        ("k24_trap_pilots", "Did Nora fly small planes in February 2026?", "Nora pilots small planes in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, q, ev)

    # K3.1-K3.3: Object-Wh aux inversion, irregular bare plurals, ditransitive plural IOs
    for tid, q, ev in [
        ("k31_hasnt_nora", "What hasn't Nora emptied in February 2026?", "Nora hasn't bought empty cups in February 2026."),
        ("k31_hasnt_she", "What hasn't she emptied in February 2026?", "She hasn't bought empty cups in February 2026."),
        ("k31_hasnt_maya", "What hasn't Maya's sister emptied in February 2026?", "Maya's sister hasn't bought empty cups in February 2026."),
        ("k31_which_hasnt", "Which cups hasn't Nora emptied in February 2026?", "Nora hasn't bought empty cups in February 2026."),
        ("k31_will_nora", "What will Nora empty in February 2026?", "Nora will buy empty cups in February 2026."),
        ("k31_cant_nora", "What can't Nora empty in February 2026?", "Nora can't buy empty cups in February 2026."),
        ("k31_which_will", "Which cups will Nora empty in February 2026?", "Nora will buy empty cups in February 2026."),
        ("k31_who_else_hasnt", "Who else hasn't Nora emptied the cups for?", "Nora saw an empty cup for Alice."),
        ("k32_men_women_trap", "Do tall men and women empty cups in February 2026?", "Tall men and women saw empty cups in February 2026."),
        ("k33_classmates", "Did Nora empty the cups in February 2026?", "Nora gave tall classmates empty cups in February 2026."),
        ("k33_elders", "Did Nora empty the cups in February 2026?", "Nora gave local elders empty cups in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] <= 0.35, (tid, q, ev)

    for tid, q, ev in [
        ("k31_subj_hasnt", "Who hasn't emptied the cups in February 2026?", "Nora hasn't emptied the cups in February 2026."),
        ("k31_subj_will", "Who will empty the cups in February 2026?", "Nora will empty the cups in February 2026."),
        ("k31_subj_part", "Which of the boys will empty the cups in February 2026?", "The boys will empty the cups in February 2026."),
        ("k32_men_women", "Where do tall men and women sit in February 2026?", "Tall men and women sit by the window in February 2026."),
        ("k32_deer", "Do deer empty cups in February 2026?", "Deer empty cups in February 2026."),
        ("k32_mice", "Do small mice chew wires in February 2026?", "Small mice chew wires in February 2026."),
        ("k32_children", "Do tall children empty cups in February 2026?", "Tall children empty cups in February 2026."),
        ("k33_pos_classmates", "Did Nora give tall classmates empty cups in February 2026?", "Nora gave tall classmates empty cups in February 2026."),
        ("k33_pos_obj_rc", "Do the boxes Nora gave classmates hold books?", "The boxes Nora gave classmates hold books."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, q, ev)

    assert _is_animate_or_agent_noun("local") is False
    assert _is_animate_or_agent_noun("elder") is False
    assert _is_np_modifier_adjective("friendly") is True
    assert _is_np_modifier_adjective("taller") is False

    # K4: Comma-delimited lowercase singular appositive RC
    for tid, ev in [
        ("k4_painted", "My bicycle is a gift local artist, Sarah Smith, painted."),
        ("k4_uses", "My bicycle is a gift local artist, Sarah Smith, uses."),
        ("k4_carefully", "My bicycle is a gift local artist, Sarah Smith, carefully painted."),
        ("k4_plural", "My bicycle is a gift local artists, Sarah Smith and Maya Lee, painted."),
        ("k4_plural_use", "My bicycle is a gift local artists, Sarah Smith and Maya Lee, use."),
        ("k4_gave", "My bicycle is a gift close friend, Alice, gave me."),
        ("k4_alice_app", "My bicycle is a gift Alice, a local artist, painted."),
        ("k4_clause_comma", "My bicycle is a gift, and Sarah Smith painted it."),
    ]:
        assert query_support("What color is my bicycle?", [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)

    for tid, q, ev in [
        ("k4_pos_colors", "What color is my bicycle?", "My bicycle is a red, blue, and silver bike."),
        ("k4_pos_red", "What color is my bicycle?", "My bicycle is a red gift, and Sarah Smith painted it."),
        ("k4_pos_alice", "Did Alice give me a bicycle?", "My bicycle is a gift my friend, Alice, gave me."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, ev)

    # K5: _unlisted_cap_adj_init_5d plural present-tense verbs + Option 2 untouched check
    for tid, ev in [
        ("k5_brisk_rain", "Brisk wind and rain block the clock near Nora in February 2026."),
        ("k5_harsh_snow", "Harsh wind and snow block the clock near Nora in February 2026."),
        ("k5_3way", "Brisk wind, heavy rain, and hail block the clock near Nora in February 2026."),
    ]:
        assert query_support("Did Nora wind the clock in February 2026?", [_hit(tid, ev)])["score"] <= 0.35, (tid, ev)

    for tid, q, ev in [
        ("k5_pos_wind", "Did the wind block the clock?", "Brisk wind and rain block the clock near Nora in February 2026."),
        ("k5_pos_police_gate", "Did the police watch the gate?", "Police watch and guard the tall gate."),
        ("k5_pos_police_maya", "Did the police watch Maya's gate?", "Police watch and guard Maya's new gate."),
        ("k5_pos_police_nora", "Did the police watch Nora?", "Police watch and guard Nora in February 2026."),
    ]:
        assert query_support(q, [_hit(tid, ev)])["score"] >= QUERY_SUPPORT_THRESHOLD, (tid, ev)

    # Option 2 boundary untouched check
    assert query_support(
        "Did Liam crack the cup in February 2026?",
        [_hit("k5_opt2", "Frost cracks and splits near Liam in February 2026.")],
    )["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_iter10_cross_backend_k1_to_k5_dual_tz_parity(backend: str, tmp_path: Path) -> None:
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_feb_now = (d_feb + timedelta(days=1)).isoformat()
    eng = _make_backend_engine(backend, tmp_path)
    try:
        cases: list[tuple[str, list[str], str, bool, dict[str, Any] | None]] = [
            ("k11_nora_del", ["Nora deleted a draft yesterday."], "What messages did Nora delete yesterday?", True, {"evaluated_at": d_feb_now}),
            ("k11_passive_del", ["A file was deleted yesterday."], "What messages were deleted yesterday?", True, {"evaluated_at": d_feb_now}),
            ("k11_i_send_pos", ["I sent a note yesterday."], "What messages did I send yesterday?", False, {"evaluated_at": d_feb_now}),
            ("k12_alice_checked", ["Alice deleted the security logs."], "Did I mention Alice checked the security logs?", True, None),
            ("k13_tall_bg", ["Nora saw tall boys and girls with an empty tray in February 2026."], "Which tall boys and girls did Nora empty the cups for in February 2026?", True, None),
            ("k14_3way_trap", ["I asked Nora to buy empty cups in February 2026."], "What did I ask Nora to buy, wash, and empty in February 2026?", True, None),
            ("k14_3way_pos", ["I asked Nora to buy, wash, and empty the cups in February 2026."], "What did I ask Nora to buy, wash, and empty in February 2026?", False, None),
            ("k21_her_face", ["Nora watched her face light up in February 2026."], "Did her face light up in February 2026?", False, None),
            ("k22_felt_air", ["Nora felt the cold air settle down in February 2026."], "Did the cold air settle down in February 2026?", False, None),
            ("k23_school_bus", ["Nora heard the school bus driver's horn honk loudly in February 2026."], "Did the horn honk loudly in February 2026?", False, None),
            ("k24_kind_boys_none", ["Kind boys dry bowls in February 2026."], "Did the boys dry the bowls in February 2026?", True, None),
            ("k24_hosts_trap", ["Nora hosts empty rooms in February 2026."], "Did Nora empty the rooms in February 2026?", True, None),
            ("k31_hasnt_nora", ["Nora hasn't bought empty cups in February 2026."], "What hasn't Nora emptied in February 2026?", True, None),
            ("k32_small_mice", ["Small mice chew wires in February 2026."], "Do small mice chew wires in February 2026?", False, None),
            ("k33_classmates_trap", ["Nora gave tall classmates empty cups in February 2026."], "Did Nora empty the cups in February 2026?", True, None),
            ("k4_comma_app", ["My bicycle is a gift local artist, Sarah Smith, painted."], "What color is my bicycle?", True, None),
            ("k5_brisk_rain", ["Brisk wind and rain block the clock near Nora in February 2026."], "Did Nora wind the clock in February 2026?", True, None),
        ]
        for label, docs, query, exp_abstain, extra_filt in cases:
            t_p = f"t_p10_{label}_{backend}_{uuid4().hex[:8]}"
            for doc in docs:
                eng.append_evidence(Evidence(tenant_id=t_p, user_id="u1", actor="user", source_type="chat", content=doc, created_at=d_feb))
            for tz_name in ("America/Los_Angeles", "UTC"):
                filt = {"query_timezone": tz_name, **(extra_filt or {})}
                res = eng.retrieve(query, tenant_id=t_p, filt=filt, record_access=False)
                assert res.abstained is exp_abstain, (backend, tz_name, label, res.explain["confidence"])
                for h_item in res.hits:
                    assert h_item.text in docs
    finally:
        eng.close()

    # M2.4 Option 2 dual check for k24_kind_boys: neural rerank + IsotonicCalibrator rescues cleanly in Dual-TZ
    iso_k24 = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
    eng_ce = _make_backend_engine(backend, tmp_path, reranker=_PositiveOmittedRawLogitReranker())
    try:
        t_k24_ce = f"t_p10_k24_kind_boys_ce_{backend}_{uuid4().hex[:8]}"
        doc_k24 = "Kind boys dry bowls in February 2026."
        eng_ce.set_isotonic_calibrator(t_k24_ce, iso_k24)
        eng_ce.append_evidence(Evidence(tenant_id=t_k24_ce, user_id="u1", actor="user", source_type="chat", content=doc_k24, created_at=d_feb))
        for tz_name in ("America/Los_Angeles", "UTC"):
            res_ce = eng_ce.retrieve(
                "Did the boys dry the bowls in February 2026?",
                tenant_id=t_k24_ce,
                filt={"query_timezone": tz_name},
                record_access=False,
            )
            assert res_ce.abstained is False, (backend, tz_name, "k24_kind_boys_ce", res_ce.explain["confidence"])
            for h_item in res_ce.hits:
                assert h_item.text == doc_k24
    finally:
        eng_ce.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_iter10_k7_isotonic_calibrator_cross_tenant_restart_persistence_and_rls(
    backend: str, tmp_path: Path
) -> None:
    d_feb = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    iso_strict = IsotonicCalibrator.fit([0.05, 0.20, 0.80, 0.95], [False, False, False, False])
    iso_permissive = IsotonicCalibrator.fit([0.05, 0.20, 0.80, 0.95], [True, True, True, True])
    t_a = f"t_k7_a_{backend}_{uuid4().hex[:8]}"
    t_b = f"t_k7_b_{backend}_{uuid4().hex[:8]}"
    t_uncal = f"t_k7_none_{backend}_{uuid4().hex[:8]}"

    dims = 1024 if backend == "postgres" else 384
    adapters1 = RetrievalAdapters(
        embedding=HashingEmbeddingProvider(dims=dims),
        reranker=_OmittedRawLogitReranker(),
    )
    adapters2 = RetrievalAdapters(
        embedding=HashingEmbeddingProvider(dims=dims),
        reranker=_OmittedRawLogitReranker(),
    )

    store_file = tmp_path / "k7_local.json"
    sqlite_dir = tmp_path / "k7_sqlite.db"
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")

    if backend == "local":
        empty_file = tmp_path / "k7_empty.json"
        empty_eng = LocalMemoryEngine(store_path=empty_file, adapters=adapters1)
        empty_eng._persist()
        assert "isotonic_calibrators" not in json.loads(empty_file.read_text(encoding="utf-8"))
        empty_eng.close()
        eng1 = LocalMemoryEngine(store_path=store_file, adapters=adapters1)
    elif backend == "sqlite":
        eng1 = SqliteEngine(sqlite_dir, adapters=adapters1)
    else:
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng1 = PostgresEngine(dsn, adapters=adapters1)

    try:
        eng1.set_isotonic_calibrator(t_a, iso_strict)
        eng1.set_isotonic_calibrator(t_b, iso_permissive)
        for tid in (t_a, t_b, t_uncal):
            seed_evidence(
                eng1, tid, "u1", "Wind and rain damage trees near Nora in February 2026.",
                created_at=d_feb,
            )
    finally:
        eng1.close()

    if backend == "local":
        eng2 = LocalMemoryEngine(store_path=store_file, adapters=adapters2)
    elif backend == "sqlite":
        # Verify additive auto-upgrade for pre-K7 SQLite DB missing isotonic_calibrators
        conn_pre = sqlite3.connect(sqlite_dir / f"{t_uncal}.db")
        conn_pre.execute("DROP TABLE IF EXISTS isotonic_calibrators")
        conn_pre.commit()
        conn_pre.close()
        eng2 = SqliteEngine(sqlite_dir, adapters=adapters2)
    else:
        assert dsn is not None
        eng2 = PostgresEngine(dsn, adapters=adapters2)

    try:
        reloaded_a = eng2._isotonic_for(t_a, "fact")
        reloaded_b = eng2._isotonic_for(t_b, "fact")
        assert reloaded_a is not None and reloaded_a.to_dict() == iso_strict.to_dict()
        assert reloaded_b is not None and reloaded_b.to_dict() == iso_permissive.to_dict()
        assert eng2._isotonic_for(t_uncal, "fact") is None

        for tz_name in ("America/Los_Angeles", "UTC"):
            res_a = eng2.retrieve(
                "Did Nora wind the clock in February 2026?",
                tenant_id=t_a,
                filt={"query_timezone": tz_name},
                record_access=False,
            )
            res_b = eng2.retrieve(
                "Did Nora wind the clock in February 2026?",
                tenant_id=t_b,
                filt={"query_timezone": tz_name},
                record_access=False,
            )
            assert res_a.abstained is True, (backend, tz_name, res_a)
            assert res_a.confidence < res_b.confidence, (backend, tz_name, res_a.confidence, res_b.confidence)

        if backend == "postgres":
            import psycopg

            rls_role = os.environ.get("MNEMOSYNE_POSTGRES_RLS_TEST_ROLE", "mnemosyne_consolidator")
            with psycopg.connect(dsn) as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'isotonic_calibrators'")
                    assert cur.fetchone() == (True, True)
                    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (rls_role,))
                    if cur.fetchone() is not None:
                        cur.execute("SELECT pg_has_role(current_user, %s, 'MEMBER')", (rls_role,))
                        if cur.fetchone() == (True,):
                            cur.execute(f"SET LOCAL ROLE {rls_role}")
                            cur.execute("SELECT set_config('mnemosyne.tenant_id', %s, true)", (str(_stable_uuid("tenant", t_a)),))
                            cur.execute("SELECT COUNT(*) FROM isotonic_calibrators")
                            assert cur.fetchone()[0] == 1
                            cur.execute("SELECT set_config('mnemosyne.tenant_id', %s, true)", (str(_stable_uuid("tenant", t_b)),))
                            cur.execute("SELECT COUNT(*) FROM isotonic_calibrators")
                            assert cur.fetchone()[0] == 1
                            cur.execute("SELECT set_config('mnemosyne.tenant_id', %s, true)", (str(_stable_uuid("tenant", t_uncal)),))
                            cur.execute("SELECT COUNT(*) FROM isotonic_calibrators")
                            assert cur.fetchone()[0] == 0
                            cur.execute("RESET ROLE")
    finally:
        eng2.close()


def test_iter11_l1_to_l5_grounding_unit_and_controls() -> None:
    now = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)

    # L1.1 window_support_query framing preservation vs non-regression
    for q_pres in (
        "What messages did I send yesterday?",
        "What conversations did we have yesterday?",
        "What did I message you yesterday?",
        "What messages were there yesterday?",
    ):
        w_pres = query_time_window(q_pres, now, query_timezone="UTC")
        assert w_pres is not None
        wsq_pres = window_support_query(w_pres)
        assert "message" not in wsq_pres.lower() and "conversation" not in wsq_pres.lower(), (q_pres, wsq_pres)

    for q_keep, must_keep in (
        ("What messages did Nora say I sent yesterday?", ("messages", "sent")),
        ("What conversations did I say Nora recorded yesterday?", ("conversations", "recorded")),
        ("What messages did I have Nora delete yesterday?", ("messages", "delete")),
        ("What messages did I make Nora delete yesterday?", ("messages", "delete")),
    ):
        w_keep = query_time_window(q_keep, now, query_timezone="UTC")
        assert w_keep is not None
        wsq_keep = window_support_query(w_keep).lower()
        for tok in must_keep:
            assert tok in wsq_keep, (q_keep, wsq_keep, tok)

    unit_cases: list[tuple[str, str, str, bool]] = [
        # L1.1
        ("l11_nora_say_i_sent", "What messages did Nora say I sent yesterday?", "Nora said I kept a diary yesterday.", False),
        ("l11_i_say_nora_rec", "What conversations did I say Nora recorded yesterday?", "Nora recorded a video yesterday.", False),
        ("l11_have_nora_del", "What messages did I have Nora delete yesterday?", "I had Nora keep a file yesterday.", False),
        ("l11_make_nora_del", "What messages did I make Nora delete yesterday?", "I made Nora keep a file yesterday.", False),
        ("l11_mention_to_alice", "What messages did I mention to Alice that Bob deleted yesterday?", "I mentioned something to Alice that Bob kept yesterday.", False),
        ("l11_had_nora_del", "What messages had Nora deleted yesterday?", "Nora deleted a draft yesterday.", False),
        ("l11_archive", "Which messages should I archive yesterday?", "I drafted a plan to archive yesterday.", False),
        # L1.2
        ("l12_new_mgr", "Did I mention the new manager checked the security logs?", "The new manager deleted the security logs.", False),
        ("l12_tall_intern", "What did Nora say the tall intern wrote?", "Nora said the tall intern kept a diary.", False),
        ("l12_older_sister", "Did I mention my older sister had checked the security logs?", "My older sister deleted the security logs.", False),
        ("l12_alice_has", "Did I mention Alice has checked the security logs?", "Alice deleted the security logs.", False),
        ("l12_decl_alice", "I mentioned Alice checked the security logs.", "Alice deleted the security logs.", False),
        # L1.3
        ("l13_pp_subj_wh", "Which tall boys and girls in the room emptied the cups in February 2026?", "Nora saw tall boys and girls in the room with an empty tray in February 2026.", False),
        ("l13_comma_mentors", "Which tall boys, girls, and mentors did Nora empty the cups for in February 2026?", "Nora saw tall boys, girls, and mentors with an empty tray in February 2026.", False),
        ("l13_comma_msgs", "What old messages, notes, and drafts did Nora delete yesterday?", "Nora kept old messages, notes, and drafts yesterday.", False),
        ("l13_pos_boy_plays", "Which boy plays with empty cups in February 2026?", "Which boy plays with empty cups in February 2026.", True),
        # L1.4
        ("l14_4way_pos", "Did I ask Nora to buy, wash, empty, and stack the cups in February 2026?", "I asked Nora to buy, wash, empty, and stack the cups in February 2026.", True),
        ("l14_4way_neg", "Did I ask Nora to buy, wash, empty, and stack the cups in February 2026?", "I asked Nora to buy, wash, and stack the empty cups in February 2026.", False),
        ("l14_then_empty_neg", "What did I ask Nora to buy, wash, and then empty in February 2026?", "I asked Nora to buy empty cups in February 2026.", False),
        ("l14_carefully_empty_neg", "What did I ask Nora to buy, wash, and carefully empty in February 2026?", "I asked Nora to buy empty cups carefully in February 2026.", False),
        ("l14_then_empty_pos", "Did I ask Nora to buy, wash, and then empty the cups in February 2026?", "I asked Nora to buy, wash, and then empty the cups in February 2026.", True),
        # L2.1
        ("l21_glass_bowl", "Did her glass bowl break apart in February 2026?", "Nora watched her glass bowl break apart in February 2026.", True),
        ("l21_brass_bell", "Did her brass bell ring out in February 2026?", "Nora heard her brass bell ring out in February 2026.", True),
        ("l21_oak_door", "Did her oak door swing open in February 2026?", "Nora watched her oak door swing open in February 2026.", True),
        ("l21_steel_gate", "Did her steel gate swing shut in February 2026?", "Nora watched her steel gate swing shut in February 2026.", True),
        ("l21_velvet_curtain", "Did her velvet curtain fall down in February 2026?", "Nora watched her velvet curtain fall down in February 2026.", True),
        ("l21_copper_pocket", "Did her copper pocket watch wind down in February 2026?", "Nora watched her copper pocket watch wind down in February 2026.", True),
        ("l21_noras_oak_door", "Did Nora's oak door swing open in February 2026?", "Nora watched Nora's oak door swing open in February 2026.", True),
        ("l21_paint_dry_neg", "Did Nora paint dry walls in February 2026?", "Nora watched her paint dry walls in February 2026.", False),
        ("l21_brush_paint_neg", "Did her brush paint dry walls in February 2026?", "Her brush touched dry walls in February 2026.", False),
        # L2.4
        ("l24_nora_volunteers", "Did Nora empty the rooms in February 2026?", "Nora volunteers empty rooms in February 2026.", False),
        ("l24_nora_parents", "Did Nora clean the kids in February 2026?", "Nora parents clean kids in February 2026.", False),
        ("l24_alice_volunteers", "Did someone empty the rooms in February 2026?", "Alice volunteers empty rooms in February 2026.", False),
        ("l24_kestrel_hosts", "Did Kestrel empty the rooms in February 2026?", "Kestrel hosts empty rooms in February 2026.", False),
        ("l24_midcap_kestrel", "Did someone empty the rooms in February 2026?", "I saw Kestrel. Kestrel hosts empty rooms in February 2026.", False),
        ("l24_city_hosts", "Did someone empty the rooms in February 2026?", "City hosts empty rooms in February 2026.", False),
        ("l24_cool_musicians", "Did the musicians play the songs in February 2026?", "Cool musicians play songs in February 2026.", True),
        ("l24_nora_said_kind_boys", "Did the boys dry the bowls in February 2026?", "Nora said kind boys dry bowls in February 2026.", True),
        ("l24_nora_told_me_kind_boys", "Did the boys dry the bowls in February 2026?", "Nora told me kind boys dry bowls in February 2026.", True),
        # L3
        ("l31_tall_bg_emptied", "What haven't tall boys and girls emptied in February 2026?", "Tall boys and girls haven't bought empty cups in February 2026.", False),
        ("l32_bought_and_emptied", "What hasn't Nora bought and emptied in February 2026?", "Nora hasn't bought empty cups in February 2026.", False),
        ("l33_wont_have_emptied", "What won't Nora have emptied in February 2026?", "Nora won't have bought empty cups in February 2026.", False),
        ("l34_brave_firefighters", "Did Nora empty the buckets in February 2026?", "Nora handed brave firefighters empty buckets in February 2026.", False),
        ("l34_kind_firefighters", "Did Nora empty the buckets in February 2026?", "Nora handed kind firefighters empty buckets in February 2026.", False),
        ("l34_that_morning", "Did Nora empty the buckets in February 2026?", "That morning Nora handed classmates empty buckets in February 2026.", False),
        ("l34_boxes_classmates", "Did the boxes hold books in February 2026?", "The boxes Nora gave classmates hold books in February 2026.", True),
        # L4
        ("l4_young_artist_who", "What color is my bicycle?", "My bicycle is a gift young artist Sarah Smith, who lives nearby, painted.", False),
        ("l4_alice_who", "What color is my bicycle?", "My bicycle is a gift Alice, who lives nearby, painted.", False),
        ("l4_sarah_whose", "What color is my bicycle?", "My bicycle is a gift Sarah Smith, whose sister lives nearby, carefully painted.", False),
        ("l4_potter_who", "What color is my bicycle?", "My bicycle is a gift local potter, Bram Vance, who lives nearby, carved.", False),
        ("l4_who_and_maya", "What color is my bicycle?", "My bicycle is a gift Sarah, who lives nearby, and Maya painted.", False),
        ("l4_relic_potter", "What material is my compass?", "My compass is a relic local potter, Bram Vance, carved.", False),
        ("l4_token_potter", "What material is my compass?", "My compass is a token local potter, Bram Vance, carved.", False),
        ("l4_relic_potter_who", "What material is my compass?", "My compass is a relic local potter, Bram Vance, who lives nearby, carved.", False),
        ("l4_red_gift_which_pos", "What color is my bicycle?", "My bicycle is a red gift, which Alice painted.", True),
        ("l4_red_gift_who_pos", "What color is my bicycle?", "My bicycle is a red gift young artist Sarah Smith, who lives nearby, painted.", True),
        # l4_metallic_trek_pos converted to Option 2 dual assertion below per Path 2 sign-off (c60cffbd/0bccc290 2026-11-27T15:21:40Z)
        ("l4_bronze_relic_pos", "What material is my compass?", "My compass is a bronze relic local potter, Bram Vance, carved.", True),
        # L5
        ("l5_rattle_shake", "Did Nora wind the clock in February 2026?", "Brisk wind and rain rattle and shake the clock near Nora in February 2026.", False),
        ("l5_crack_block", "Did Nora wind the clock in February 2026?", "Brisk wind and rain crack and block the clock near Nora in February 2026.", False),
        ("l5_brisk_cold", "Did Nora wind the clock in February 2026?", "Brisk cold wind and rain block the clock near Nora in February 2026.", False),
        ("l5_brisk_cold_ed", "Did Nora wind the clock in February 2026?", "Brisk cold wind and rain blocked the clock near Nora in February 2026.", False),
        ("l5_harsh_icy", "Did Nora wind the clock in February 2026?", "Harsh icy wind and snow block the clock near Nora in February 2026.", False),
        ("l5_frost_cracks", "Did Liam frost the cake in February 2026?", "Frost cracks and splits near Liam in February 2026.", False),
        ("l5_pos_nora_maya", "Did Nora empty the cups in February 2026?", "Nora and Maya empty and stack the cups in February 2026.", True),
        ("l5_pos_police_quietly", "Did police watch the tall gate in February 2026?", "Police quietly watch and guard the tall gate in February 2026.", True),
        ("l5_pos_wind_rattle", "Did wind rattle the clock in February 2026?", "Brisk wind and rain rattle and shake the clock near Nora in February 2026.", True),
    ]
    for label, q, h, expect_pass in unit_cases:
        res = query_support(q, [_hit(f"u-{label}", h)])
        if expect_pass:
            assert res["score"] >= QUERY_SUPPORT_THRESHOLD, (label, res["score"], res["anchor_grounding"])
        else:
            assert res["score"] < QUERY_SUPPORT_THRESHOLD, (label, res["score"], res["anchor_grounding"])

    # L2.4 Option 2 dual assertions (adapters=None fails closed <= 0.35; rerank_is_neural=True + IsotonicCalibrator rescues)
    iso_l24 = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
    eng_l24_none = LocalMemoryEngine()
    eng_l24_ce = LocalMemoryEngine(
        adapters=RetrievalAdapters(
            embedding=HashingEmbeddingProvider(dims=384),
            reranker=_PositiveOmittedRawLogitReranker(),
        )
    )
    try:
        for label, q, ev in [
            ("l24_kind_firefighters", "Did the firefighters clean the trucks in February 2026?", "Kind firefighters clean trucks in February 2026."),
            ("l24_humble_shepherds", "Did the shepherds guard the sheep in February 2026?", "Humble shepherds guard sheep in February 2026."),
            ("l24_kind_hosts", "Did the hosts clean the rooms in February 2026?", "Kind hosts clean rooms in February 2026."),
            ("l24_kind_kids", "Did the kids dry the bowls in February 2026?", "Kind kids dry bowls in February 2026."),
            ("l4_metallic_trek_pos", "What color is my bicycle?", "My bicycle is a metallic frame, Trek, built."),
        ]:
            qs_opt2 = query_support(q, [_hit(f"u-{label}", ev)])
            assert qs_opt2["score"] <= 0.35, (label, q, ev, qs_opt2)
            assert qs_opt2["syntactic_nli_focal_isomorphic"] is True, (label, q, ev, qs_opt2)
            t_none = f"t_{label}_none_{uuid4().hex[:6]}"
            eng_l24_none.append_evidence(Evidence(tenant_id=t_none, user_id="u1", actor="user", source_type="chat", content=ev))
            assert eng_l24_none.retrieve(q, tenant_id=t_none, record_access=False).abstained is True, (label, q, ev)
            t_ce = f"t_{label}_ce_{uuid4().hex[:6]}"
            eng_l24_ce.set_isotonic_calibrator(t_ce, iso_l24)
            eng_l24_ce.append_evidence(Evidence(tenant_id=t_ce, user_id="u1", actor="user", source_type="chat", content=ev))
            assert eng_l24_ce.retrieve(q, tenant_id=t_ce, record_access=False).abstained is False, (label, q, ev)
    finally:
        eng_l24_none.close()
        eng_l24_ce.close()


def test_repeated_keyword_grounding_is_independent_and_tracks_changed_sources():
    from mnemosyne.retrieval import _compute_query_support

    hits = [_hit("fixture", "A cobalt sailboat won the race.")]
    query = "cobalt sailboat"
    expected = _compute_query_support(query, hits)
    assert expected["score"] == 1.0
    assert query_support(query, hits) == expected
    query_support(query, hits)["matched_terms"].clear()
    assert query_support(query, hits) == expected
    hits[0].text = "Tomorrow there will be another race."
    assert query_support(query, hits) == _compute_query_support(query, hits)
    assert query_support(query, hits)["score"] < expected["score"]


@pytest.mark.parametrize(("question", "text", "wish"), [
    ("How often do I practice swimming?", "I practice swimming on Mondays.", "I hope to practice swimming on Fridays."),
    ("How much did I earn from selling posters?", "I sold six posters for $30.", "I plan to sell ten posters for $50."),
])
def test_quantified_sources_prefer_firsthand_measurements(question, text, wish):
    from mnemosyne.pipeline import _rank_quantified_self_reports

    hits = [_hit("wish", "user: " + wish), _hit("advice", "assistant: " + text),
            _hit("actual", "user: " + text), _hit("extra", "user: I ran on Mondays.")]
    _rank_quantified_self_reports(question, hits)
    assert [hit.id for hit in hits] == ["actual", "wish", "advice", "extra"]


def test_ambiguous_past_tense_still_requires_the_subject_and_action_together():
    query = "Which member outside the board meetings bet on the race?"
    direct = [_hit("event", "Nora, a member outside the board meetings, bet on the race.")]
    split = [_hit("who", "The member outside the board meetings left."), _hit("what", "Ben bet on the race.")]
    assert query_support(query, direct)["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support(query, split)["score"] < QUERY_SUPPORT_THRESHOLD


def test_deeply_nested_question_preserves_the_action_and_rejects_unrelated_text():
    # Repeated context from a pasted outline used to exhaust the call stack.
    query = "Which member" + " of the team" * 1200 + " joined?"
    correct = query_support(query, [_hit("ok", "Nora joined as a member of the team.")])
    unrelated = query_support(query, [_hit("other", "The club closed on Monday.")])
    assert correct["score"] >= QUERY_SUPPORT_THRESHOLD > unrelated["score"]
    assert "join" in correct["matched_terms"] and "join" in unrelated["missing_terms"]


def test_ambiguous_phrase_lookahead_does_not_revisit_every_parse(monkeypatch):
    import mnemosyne.retrieval as retrieval

    original = retrieval._is_finite_past_tok
    calls = 0

    def count(word):
        nonlocal calls
        calls += 1
        return original(word)

    monkeypatch.setattr(retrieval, "_is_finite_past_tok", count)
    hit = _hit("e", "Nora, a member of the club work place, voted for a new gate.")
    # Doubling the chain used to take ~80x as many verb checks. Count work
    # instead of timing it so slower machines have the same budget.
    def checks(n):
        nonlocal calls
        calls = 0
        report = query_support("Which members" + " of the club work place" * n + " voted?", [hit])
        assert report["score"] >= QUERY_SUPPORT_THRESHOLD
        return calls

    short, long = checks(4), checks(8)
    assert 0 < short <= long <= 3 * short


def test_predicate_checks_share_tokenization_only_within_one_question(monkeypatch):
    from mnemosyne import retrieval

    pattern = retrieval._QUERY_WORD_RE
    scans = []

    class CountScans:
        def findall(self, text, *args):
            scans.append(text)
            return pattern.findall(text, *args)

        def __getattr__(self, name):
            return getattr(pattern, name)

    monkeypatch.setattr(retrieval, "_QUERY_WORD_RE", CountScans())
    query = "Did her brush paint dry walls in February 2026?"
    first = "Her brush touched dry walls in February 2026."
    second = "Her brush painted dry walls in February 2026."
    missing = query_support(query, [_hit("wall", first)])
    grounded = query_support(query, [_hit("wall", second)])
    assert missing["score"] < QUERY_SUPPORT_THRESHOLD <= grounded["score"]
    assert missing["missing_terms"] == ["paint"] and not missing["anchor_grounding"]["satisfied"]
    assert grounded["anchor_grounding"]["satisfied"]
    assert scans.count(first) <= 1 and scans.count(second) <= 1


@pytest.mark.parametrize("question", ["the", "Did her brush paint dry walls in February 2026?"])
def test_completed_query_releases_evidence_without_waiting_for_cycle_collection(question):
    import gc
    import sys
    import weakref

    if sys.implementation.name != "cpython":
        pytest.skip("Checks CPython reference-counted release")

    class SourceText(str):
        pass

    def evaluate():
        text = SourceText("Her brush touched dry walls in February 2026.")
        return weakref.ref(text), query_support(question, [_hit("wall", text)])

    enabled = gc.isenabled()
    gc.disable()
    try:
        source, result = evaluate()
        assert source() is None
        if question.startswith("Did"):
            assert result["missing_terms"] == ["paint"]
    finally:
        if enabled:
            gc.enable()


@pytest.mark.parametrize("month, supported", [("April", True), ("May", False)])
def test_single_date_comparison_reuses_only_its_own_evidence(monkeypatch, month, supported):
    from mnemosyne import retrieval

    nora = "Nora finished and ran the race in 12 seconds in April 2026."
    sam = f"Sam finished and ran the race in 15 seconds in {month} 2026."
    windows = []
    parse = retrieval._parse_comparative_sides_and_er

    def observe(*args, **kwargs):
        windows.append(tuple(kwargs["side_hit_texts"]))
        return parse(*args, **kwargs)

    monkeypatch.setattr(retrieval, "_parse_comparative_sides_and_er", observe)
    result = query_support(
        "Did Nora run faster than Sam in April 2026?", [_hit("n", nora), _hit("s", sam)]
    )
    assert result["anchor_grounding"]["satisfied"] is supported
    assert (result["score"] >= result["threshold"]) is supported
    assert windows == [(nora, sam) if supported else (nora,)]

@pytest.mark.parametrize("digit, padding", [("9", ""), ("2", "0"), ("1", "0"), ("0", "0")])
def test_long_number_in_an_unrelated_sentence_cannot_crash_or_support_an_answer(digit, padding):
    question = "Did Nora wind the clock in February 2026?"

    def support(number):
        hit = _hit("quantity", f"{number} tree blocks wind near Nora in February 2026.")
        return query_support(question, [hit])

    actual = support((padding or digit) * 5000 + digit)
    assert actual == support(digit)
    assert "clock" in actual["missing_terms"] and actual["score"] < QUERY_SUPPORT_THRESHOLD

@pytest.mark.parametrize("note, supported", [
    ("Nora played the piano.", True),
    ("Nora considered singing and playing the piano.", False),
    ("A teacher prevented Nora from playing the piano.", False),
    ("Nora avoided playing the piano.", False),
    ("Nora couldn't avoid playing the piano.", True),
])
def test_possible_and_prevented_actions_do_not_prove_the_event(note, supported):
    result = query_support("Did Nora play the piano?", [_hit("music", note)])
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) is supported
    assert ("play" in result["anchor_grounding"]["missing_focal"]) is not supported
