"""Regression tests for multi-session answers and unsupported premises."""

import pytest

from mnemosyne.answering import adaptive_synthesize
from mnemosyne.event_ledger import EventLedger
from mnemosyne.models import Assertion
from mnemosyne.premise_verifier import PremiseConsistencyVerifier


def _rows(*texts):
    return [{"actor": "user", "cid": str(i), "content": text} for i, text in enumerate(texts)]


@pytest.mark.parametrize("item, price", [
    ("CD", 15), ("LP", 25), ("record", 30), ("album", 20), ("bicycle", 500), ("car", 20000),
    ("EP", 10), ("lamp", 35), ("tea", 4), ("box", 18), ("battery", 7), ("book", 9),
])
def test_purchase_answers_require_a_whole_item_name_and_its_own_source(item, price):
    plural = {"box": "boxes", "battery": "batteries", "tea": "tea"}.get(item, item + "s")
    distractors = _rows(
        "The weather is quite sunny today.", "Let's schedule a meeting.", "I bought a clamp for $32.",
        "I bought a carpet for $30.", "I spent $28 on steaks.", "I paid $44 for a bookshelf.",
        "I bought an anecdote for $10.", "I bought kelp for $9.", "I bought a step for $5.",
    )
    question = f"How many {plural} did I buy?"
    missing = adaptive_synthesize(question, distractors)
    assert missing["abstained"] and missing["count"] is None and not missing["claims"]
    found = adaptive_synthesize(question, distractors + [
        {"actor": "user", "cid": "proof", "content": f"I bought {item} for ${price}.00."}
    ])
    assert found["count"] == 1 and found["cited_cids"] == ["proof"]
    [claim] = found["claims"]
    assert claim["derivation"]["set_aggregation"]["strict_sum"] == price


@pytest.mark.parametrize("target, related", [
    ("CD", "broadcast accredit anecdote broadcasting equipment succeed"),
    ("LP", "help kelp dolphin alpaca calpurnia"),
    ("EP", "step sleep creep epoch repay stepfather"),
])
def test_short_product_tokens_do_not_match_inside_other_words(target, related):
    ledger = EventLedger()
    items = [*related.split(), target]
    ledger.extract_from_evidence(_rows(*(f"I bought {item} for $8." for item in items)))
    assert [e.entity for e in ledger.entries] == items
    [match] = ledger.aggregate("cost", target).strict_entries
    assert match.entity == target


@pytest.mark.parametrize("question", [
    "How much money did I spend on books?", "How much did the book cost?",
    "What did the book cost?", "Total spent on books", "How much was spent on books?",
    "How much did I pay for the book?", "What did I pay for my books?",
    "Total cost of books", "Spending on books", "What was the total expenditure on books?",
])
def test_cost_questions_use_only_the_requested_items(question):
    result = adaptive_synthesize(question, _rows(
        "The book cost $45.", "I bought a bookshelf for $300.", "I finished two books."
    ))
    assert result["intent"] == "count"
    assert result["count"] == 1 and result["cited_cids"] == ["0"]
    assert "$45.00" in result["answer"] and "$300" not in result["answer"]


@pytest.mark.parametrize("question", [
    "What did it cost?", "How much did he spend on the book?", "How much did they pay for books?",
    "How many books did she buy?", "How much did I spend on books in 2022?",
])
def test_ambiguous_or_out_of_scope_cost_does_not_borrow_a_receipt(question):
    rows = _rows("I bought a book for $45.", "I paid $30 for shoes.")
    for row in rows:
        row["created_at"] = "2026-01-01"
    result = adaptive_synthesize(question, rows)
    assert result["abstained"] and result["count"] is None and not result["claims"]


def test_introductory_clauses_and_cross_month_restatements_are_not_new_purchases():
    clauses = ["", "Last month, ", "In 2024, ", "Remember, ", "Historically, ", "As discussed, "]
    rows = _rows(*(prefix + "I ordered a bicycle for $500." for prefix in clauses))
    for month, row in enumerate(rows, 1):
        row["created_at"] = f"2026-{month:02}-02"
        [item] = EventLedger().extract_from_evidence([row])
        assert item.value == 500 and item.entity == "bicycle"
    ledger = EventLedger()
    ledger.extract_from_evidence(rows)
    assert len(ledger.entries) == 1


def test_a_list_can_switch_payment_phrasing_and_still_preserve_each_amount():
    ledger = EventLedger()
    events = ledger.extract_from_evidence(_rows(
        "I bought a bicycle for $600.00, paid $75.00 for bike repairs, and bought inner tubes for $18.00. "
        "I also bought a cycling cap for $10."
    ))
    assert [(e.entity, e.value) for e in events] == [
        ("bicycle", 600), ("bike repairs", 75), ("inner tubes", 18), ("cycling cap", 10)
    ]


@pytest.mark.parametrize("text, missing", [
    ("Priya moved to Tucson. Marcus graduated from Rice.", "Priya"),
    ("Priya studied; Marcus graduated from Rice in June.", "Priya"),
    ("Priya: graduated in 2020; Marcus: graduated in 2021.", None),
])
def test_comparison_links_each_event_to_the_right_person(text, missing):
    result = PremiseConsistencyVerifier().verify("Who graduated first, Priya or Marcus?", evidence_rows=_rows(text))
    assert result.is_consistent == (missing is None)
    assert result.abstention_recommended == (missing is not None)
    if missing:
        assert missing in result.clean_abstention_text


def test_reservation_in_a_different_city_does_not_support_the_premise():
    result = PremiseConsistencyVerifier().verify(
        "How many nights did I reserve the cabin in Missoula?",
        evidence_rows=_rows("I booked a cabin in Asheville for our autumn trip."),
    )
    assert result.abstention_recommended and "Asheville" in result.clean_abstention_text


def test_a_known_pet_cannot_supply_a_name_for_another_species():
    result = PremiseConsistencyVerifier().verify(
        "What did I name my pet ferret?",
        facts=[Assertion(tenant_id="t", subject="user", predicate="family_pet", object="dog Biscuit")],
        evidence_rows=_rows("I took Biscuit for a walk in the park."),
    )
    assert result.abstention_recommended and "ferret" in result.clean_abstention_text


def test_two_people_with_no_shared_event_cannot_supply_a_comparison():
    result = adaptive_synthesize(
        "Who bought a house first, Priya or Marcus?",
        _rows("Priya moved to Tucson last year. Marcus started a new job in Raleigh."),
    )
    assert result["abstained"] and not result["claims"]



@pytest.mark.parametrize("clause, amounts", [
    ("I spent $30 on tea and bought a mug for $20.", [("tea", 30), ("mug", 20)]),
    ("I paid $12 for flour and picked up a tin for $2.", [("flour", 12), ("tin", 2)]),
    ("I paid $12 for flour and she picked up a tin for $2.", [("flour", 12)]),
    ("Chris paid $30 for tea and bought a mug for $20.", []),
    ("I paid $12 for flour. My friend bought a tin for $2.", [("flour", 12)]),
    ("I bought paper for $10, paid $8 for gas, and he bought a tin for $2.", [("paper", 10), ("gas", 8)]),
])
def test_only_linked_user_payments_carry_over_to_the_next_item(clause, amounts):
    entries = EventLedger().extract_from_evidence(_rows(clause))
    assert [(e.entity, e.value) for e in entries] == amounts
    assert all(clause[e.quote_start:e.quote_start + len(e.quote_span)] == e.quote_span for e in entries)


@pytest.mark.parametrize("text", [
    "Priya purchased a house. Marcus bought one later.",
    "Priya bought a house in March; Marcus bought a house in May.",
])
def test_supported_comparison_is_retained(text):
    result = PremiseConsistencyVerifier().verify(
        "Who bought a house first, Priya or Marcus?", evidence_rows=_rows(text)
    )
    assert result.is_consistent and not result.abstention_recommended


@pytest.mark.parametrize("query, fact, expect", [
    ("What did I name my pet rabbit?", "cat Amber", True),
    ("What did I name my pet ferret?", "ferret Amber", False),
    ("What is my puppy's name?", "dog Amber", False),
    ("What is my cat's name?", "dog Amber", True),
])
def test_matching_species_and_aliases_retain_valid_names(query, fact, expect):
    pet = Assertion(tenant_id="t", subject="user", predicate="family_pet", object=fact)
    result = PremiseConsistencyVerifier().verify(query, facts=[pet])
    assert result.abstention_recommended is expect
    other = {"actor": "user", "cid": "pet", "content": "My cat Honey and my rabbit Brook are asleep."}
    assert not PremiseConsistencyVerifier().verify(query, facts=[pet], evidence_rows=[other]).abstention_recommended



@pytest.mark.parametrize("clause", [
    "which I'm planning to sell for $420,000",
    "which she bought for $250",
    "and the seller is asking for $80",
    "and I might buy a matching bag for $10",
    "and Pat got another one for $55",
    "which I'd like to trade for $45",
    "and someone offered it for $300",
])
@pytest.mark.parametrize("purchase", ["I spent $42 on paint", "I bought paint for $42"])
def test_later_offers_plans_and_other_peoples_purchases_are_not_receipts(purchase, clause):
    text = f"{purchase}, {clause}."
    [event] = EventLedger().extract_from_evidence(_rows(text))
    assert event.entity == "paint" and event.value == 42


@pytest.mark.parametrize("cue", ["I paid $12 for flour", "I bought flour for $12"])
def test_implicit_purchase_is_retained_for_plain_lists(cue):
    events = EventLedger().extract_from_evidence(_rows(f"{cue}, two tins for $10, and a tray for $7."))
    assert [(e.entity, e.value) for e in events if e.action == "purchase"] == [
        ("flour", 12), ("two tins", 10), ("tray", 7),
    ]


@pytest.mark.parametrize("role, events", [
    ("homeowner", "Lynn bought a condo in 2024. Omar purchased a house in 2025."),
    ("parent", "Lynn adopted her son last year. Omar welcomed his daughter last month."),
    ("manager", "Lynn was promoted to lead a team in 2020. Omar took over his department in 2021."),
])
def test_comparisons_can_be_supported_by_indirect_descriptions(role, events):
    query = f"Who became a {role} first, Lynn or Omar?"
    result = adaptive_synthesize(query, _rows(events))
    assert not result["abstained"] and result["cited_cids"] == ["0"]
    assert result["answer"] == events


def run_it4_probes():
    if __package__:
        from .stress_m3_challenger_probes import run_probes
    else:
        from stress_m3_challenger_probes import run_probes
    return run_probes()


if __name__ == "__main__":
    raise SystemExit(bool(run_it4_probes()["failed"]))
