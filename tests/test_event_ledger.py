"""Unit tests for EventLedger and SetAggregation synthesis."""

from datetime import UTC, datetime

import pytest
from mnemosyne.answering import adaptive_synthesize
from mnemosyne.episodic_facts import extract_episodic_facts
from mnemosyne.event_ledger import EventLedger


def test_ledger_snapshot_and_serialization_preserve_custody() -> None:
    ledger = EventLedger()
    row = {"cid": "cid1", "actor": "user", "content": "I bought a desk lamp for $65.00."}
    [entry] = ledger.extract_from_evidence([row])
    result = ledger.aggregate("How much did I spend on lamp?")
    saved = result.to_dict()["strict_entries"][0]
    assert saved == entry.to_dict()
    assert saved["evidence_cid"] == row["cid"] and saved["quote_span"] in row["content"]
    assert saved["session_id"] == "" and saved["action"] == "purchase"
    assert saved["value"] == result.strict_sum == 65 and result.unit == "USD"
    with pytest.raises(AttributeError):
        entry.entity = "new name"
    saved["value"] = 0
    assert ledger.entries[0].value == 65


def test_ledger_extraction_purchases_and_expenses() -> None:
    ledger = EventLedger()
    evidence = [
        {
            "cid": "c1",
            "session_id": "sess_1",
            "created_at": "2026-04-10T12:00:00Z",
            "content": "User: I bought a desk lamp for $65.00 and picked up printer paper for $20.50.",
        },
        {
            "cid": "c2",
            "session_id": "sess_2",
            "created_at": "2026-04-15T15:00:00Z",
            "content": "User: I spent $500 on a standing desk and paid $120 for chair repairs.",
        },
    ]
    entries = ledger.extract_from_evidence(evidence)
    assert [(e.entity, e.value, e.evidence_cid) for e in entries] == [
        ("desk lamp", 65, "c1"), ("printer paper", 20.50, "c1"),
        ("standing desk", 500, "c2"), ("chair repairs", 120, "c2"),
    ]


def test_ledger_filters_assistant_turns() -> None:
    ledger = EventLedger()
    evidence = [
        {
            "cid": "c1",
            "session_id": "sess_1",
            "content": (
                "Assistant: You could buy a yacht for $250000.\n"
                "User: No thanks, I bought a used bicycle for $150."
            ),
        }
    ]
    entries = ledger.extract_from_evidence(evidence)
    entities = [e.entity.lower() for e in entries]
    assert not any("yacht" in ent for ent in entities)
    assert any("bicycle" in ent for ent in entities)


@pytest.mark.parametrize("separate_loads", [False, True])
def test_same_purchase_keeps_most_informative_source(separate_loads) -> None:
    rows = [
        {"cid": "c1", "actor": "user", "session_id": "s1", "created_at": "2026-03-01",
         "content": "I bought a desk lamp for $65."},
        {"cid": "c2", "actor": "user", "session_id": "s2", "created_at": "2026-03-05",
         "content": "Remember I bought a desk lamp for $65.00."},
    ]
    # Both mentions must produce evidence on their own before testing deduplication.
    for row in rows:
        [entry] = EventLedger().extract_from_evidence([row])
        assert entry.value == 65 and entry.evidence_cid == row["cid"]
    ledger = EventLedger()
    for batch in ([[r] for r in rows] if separate_loads else [rows]):
        ledger.extract_from_evidence(batch)
    [entry] = ledger.entries
    assert entry.evidence_cid == "c2" and entry.session_id == "s2"
    assert entry.quote_span in rows[1]["content"] and "$65.00" in entry.quote_span
    assert ledger.aggregate("How much did I spend on lamp?").strict_sum == 65


def test_ledger_activity_and_count_extraction() -> None:
    ledger = EventLedger()
    evidence = [
        {
            "cid": "c1",
            "session_id": "sess_1",
            "content": "User: I played pickleball at the club and learned pottery this weekend.",
        },
        {
            "cid": "c2",
            "session_id": "sess_2",
            "content": "User: I have three jigsaw puzzles waiting to be built.",
        },
    ]
    entries = ledger.extract_from_evidence(evidence)
    assert {e.action for e in entries} == {"activity", "item"}
    pickleball = [e for e in entries if "pickleball" in e.entity.lower()]
    assert len(pickleball) == 1
    puzzles = [e for e in entries if "jigsaw puzzle" in e.entity.lower()]
    assert len(puzzles) == 1
    assert puzzles[0].value == 3.0


def test_adaptive_synthesize_integration_with_event_ledger() -> None:
    evidence = [
        {
            "cid": "c1",
            "session_id": "s1",
            "content": "User: I bought a desk lamp for $65.00.",
        },
        {
            "cid": "c2",
            "session_id": "s2",
            "content": "User: I bought a reading lamp for $20.50.",
        },
    ]
    synth = adaptive_synthesize("How much did I spend on lamp?", evidence)
    assert synth["intent"] == "count"
    assert not synth["abstained"]
    assert synth["count"] == 2
    assert "claims" in synth
    assert len(synth["claims"]) == 1
    claim = synth["claims"][0]
    assert "$85.50" in claim["text"]
    assert claim["evidence_cids"] == ["c1", "c2"]
    assert "set_aggregation" in claim["derivation"]
    agg_dict = claim["derivation"]["set_aggregation"]
    assert agg_dict["strict_sum"] == agg_dict["inclusive_sum"] == 85.50
    assert agg_dict["strict_count"] == 2
    assert agg_dict["inclusive_count"] == 2


def test_ledger_two_letter_taxonomy_tokens() -> None:
    ledger = EventLedger()
    evidence = [
        {"cid": "c1", "content": "User: I bought an LP for $25 and an EP for $10."}
    ]
    entries = ledger.extract_from_evidence(evidence)
    assert len(entries) == 2
    entities = [e.entity.lower() for e in entries]
    assert "lp" in entities
    assert "ep" in entities
    # Two-letter terms match whole words only: "lp" must not match "ep".
    agg = ledger.aggregate("x", target_category="lp")
    assert agg.strict_count == 1
    assert agg.strict_sum == 25.0


def test_ledger_cross_month_deduplication() -> None:
    ledger = EventLedger()
    evidence = [
        {
            "cid": "c1",
            "session_id": "s1",
            "created_at": "2026-03-10",
            "content": "User: I bought a desk lamp for $65.00.",
        },
        {
            "cid": "c2",
            "session_id": "s2",
            "created_at": "2026-04-10",
            "content": "User: Remember I bought a desk lamp for $65.00.",
        },
    ]
    ledger.extract_from_evidence(evidence)
    agg = ledger.aggregate("How much did I spend on lamp?")
    assert agg.strict_count == 1
    assert agg.strict_sum == 65.0


def test_ledger_monetary_unit_hygiene() -> None:
    ledger = EventLedger()
    evidence = [
        {"cid": "c1", "content": "User: I bought a bicycle for $500."},
        {"cid": "c2", "content": "User: I practiced cycling today."},
    ]
    ledger.extract_from_evidence(evidence)
    agg = ledger.aggregate("How much did I spend on bicycle?")
    assert agg.strict_sum == 500.0


def test_adaptive_synthesize_spending_intent() -> None:
    evidence = [
        {
            "cid": "c1",
            "session_id": "s1",
            "content": "User: I bought a bicycle for $500.",
        },
    ]
    synth = adaptive_synthesize("How much did I spend on bicycle?", evidence)
    assert synth["intent"] == "count"
    assert not synth["abstained"]
    assert len(synth["claims"]) >= 1
    assert "$500.00" in synth["claims"][0]["text"]

    synth_money = adaptive_synthesize(
        "How much money did I spend on bicycle?", evidence
    )
    assert synth_money["intent"] == "count"
    assert not synth_money["abstained"]

    synth_cost = adaptive_synthesize("How much did the bicycle cost?", evidence)
    assert synth_cost["intent"] == "count"
    assert not synth_cost["abstained"]


def test_ledger_comma_introductory_clause_deduplication() -> None:
    ledger = EventLedger()
    evidence = [
        {"cid": "c1", "content": "User: I bought a bicycle for $500.00."},
        {"cid": "c2", "content": "User: In March, I bought a bicycle for $500.00."},
    ]
    ledger.extract_from_evidence(evidence)
    agg = ledger.aggregate("How much did I spend on bicycle?")
    assert agg.strict_count == 1
    assert agg.strict_sum == 500.0


@pytest.mark.parametrize("phrase, digits", [
    ("I have {} bags.", 500), ("I have {} bags.", 5000), ("I spent ${} on shoes.", 400),
])
def test_unrepresentable_values_do_not_invent_counts_or_discard_the_next_claim(phrase, digits):
    ledger = EventLedger()
    text = phrase.format("9" * digits) + " I bought a hat for $8."
    entries = ledger.extract_from_evidence([{"actor": "user", "cid": "c", "content": text}])
    assert [(e.entity, e.value) for e in entries] == [("hat", 8)]


@pytest.mark.parametrize("description, unit, formatted", [
    ("I paid $1,234.56 for a camera.", "USD", "$1,234.56"),
    ("I paid 1,234.56 euros for a camera.", "EUR", "€1,234.56"),
    ("I bought a camera for EUR 1,234.56.", "EUR", "€1,234.56"),
    ("I spent €1,234.56 on a camera.", "EUR", "€1,234.56"),
    ("The camera cost £1,234.56.", "GBP", "£1,234.56"),
    ("I spent GBP 1,234.56 on a camera.", "GBP", "£1,234.56"),
    ("I bought a camera for 1,234.56 pounds.", "GBP", "£1,234.56"),
    ("I spent 1,234.56 dollars on a camera.", "USD", "$1,234.56"),
])
def test_price_and_currency_survive_extraction_and_answer(description, unit, formatted):
    row = {"actor": "user", "cid": "cam", "content": description}
    [entry] = EventLedger().extract_from_evidence([row])
    assert (entry.unit, entry.value, entry.entity) == (unit, 1234.56, "camera")
    assert entry.quote_span in description
    answer = adaptive_synthesize("How much did I pay for camera?", [row])
    assert answer["cited_cids"] == ["cam"] and answer["count"] == 1
    assert formatted.replace(",", "") in answer["answer"].replace(",", "")
    details = answer["claims"][0]["derivation"]["set_aggregation"]
    assert details["unit"] == unit and details["strict_sum"] == 1234.56


@pytest.mark.parametrize("price", ["$100.123", "$12,34", "$20 EUR", "£17 dollars", "$9.99.05"])
def test_incomplete_or_conflicting_prices_cannot_be_reported_as_money(price):
    row = {"actor": "user", "cid": "bad", "content": f"I bought a camera for {price}."}
    result = adaptive_synthesize("How much did I spend on camera?", [row])
    assert result["abstained"] and not result["claims"]


def test_mixed_currencies_do_not_merge_or_convert_at_an_invented_rate():
    ledger = EventLedger()
    rows = [{"actor": "user", "cid": str(i), "content": f"I paid {price} for tea."}
            for i, price in enumerate(["£4", "$4", "€4", "$8"])]
    entries = ledger.extract_from_evidence(rows + rows)
    assert [(e.unit, e.value) for e in entries] == [("GBP", 4), ("USD", 4), ("EUR", 4), ("USD", 8)]
    result = ledger.aggregate("How much did I spend on tea?")
    assert result.strict_count == result.inclusive_count == 4
    assert result.strict_sum is result.inclusive_sum is result.unit is None
    for amount in ("£4.00", "$12.00", "€4.00"):
        assert amount in result.synthesis_text
    assert "$20.00" not in result.synthesis_text


def test_missing_price_is_not_an_amount_and_does_not_inflate_spending():
    rows = [{"actor": "user", "cid": "count", "content": "I have two desk lamps."}]
    question = "How much did I spend on lamp?"
    assert adaptive_synthesize(question, rows)["abstained"]
    rows.append({"actor": "user", "cid": "purchase", "content": "I bought a lamp for $25."})
    result = adaptive_synthesize(question, rows)
    assert result["count"] == 1 and result["cited_cids"] == ["purchase"]
    assert "$25.00" in result["answer"]


def test_same_item_different_prices_keep_distinct_purchases_despite_shared_month():
    ledger = EventLedger()
    ledger.extract_from_evidence([
        {"actor": "user", "created_at": "2026-01-02", "cid": "1", "content": "I paid $10 for tea."},
        {"actor": "user", "created_at": "2026-01-04", "cid": "2", "content": "I paid $5 for tea."},
    ])
    result = ledger.aggregate("How much did I spend on tea?")
    assert result.strict_sum == result.inclusive_sum == 15
    assert [entry.evidence_cid for entry in result.strict_entries] == ["1", "2"]


@pytest.mark.parametrize("text, expected", [
    ("I have 12 pounds of flour.", [("pounds of flour", 12)]),
    ("I have 1,500 followers.", [("followers", 1500)]),
    ("I have 3,456,789 points.", [("points", 3456789)]),
    ("I have 3,45 miles.", []),
    ("I have six shirts.", [("shirts", 6)]),
    ("I have ſix shirts.", [("shirts", 6)]),
])
def test_whole_quantities_survive_currency_filter(text, expected):
    entries = EventLedger().extract_from_evidence([{"actor": "user", "content": text}])
    assert [(e.entity, e.value) for e in entries if e.unit == "items"] == expected


@pytest.mark.parametrize("text", [
    "I never paid $15 for tea.", "I didn't spend $10 on tea.", "I will spend $8 on tea.",
    "She spent $25 on tea.", "They paid $30 for tea.", "I raised $15 for tea.",
    "I budgeted $12 for tea.", "Consider $20 on tea.", "If I paid $25 for tea, I'd be broke.",
    "I'm wondering if I paid $25 for tea.", 'Pat said, "I paid $25 for tea."',
    "Lee claimed I spent $20 on tea.", "Suppose I paid $50 for tea.",
    "I was paid $3 for tea.", "If I bought biscuits and I paid $8 for tea, I'd have $2 left.",
    "I spent $12,34 on tea.", "I spent $10 EUR on tea.", f"I spent ${'9' * 400} on tea.",
])
def test_unattributed_or_unreliable_prices_cannot_become_personal_expenses(text):
    facts = extract_episodic_facts(text, evidence_ids=["unreliable"])
    assert not [a for a in facts.assertions if a.predicate == "expense"]
    assert not [r for r in facts.relations if r.predicate in {"expense", "spent_on"}]
    result = adaptive_synthesize("How much did I spend on tea?", [
        {"actor": "user", "cid": "unreliable", "content": text},
    ])
    assert result["abstained"] and result["count"] is None and not result["claims"]


@pytest.mark.parametrize("text, items", [
    ("She spent $45 on tea but I spent $3 on coffee.", [("$3", "coffee")]),
    ("I just paid £2.50 for tea and €4 for cake.", [("£2.5", "tea"), ("€4", "cake")]),
    ("I spent $3 on tea, $9 on lunch, and $6 on tea.", [("$3", "tea"), ("$9", "lunch"), ("$6", "tea")]),
    ("I spent $42 on coffee and tea.", [("$42", "coffee and tea")]),
    ("We paid 1,234.56 euros for repairs.", [("€1234.56", "repairs")]),
    ("I bought 2 guitars and spent $450 on bike repairs.", [("$450", "bike repairs")]),
    ("I paid 80 for lunch in 2025.", [("$80", "lunch")]),
    ("I did spend $18 at Corner Cafe on breakfast.", [("$18", "breakfast")]),
    ("I paid $20 for lunch and she paid $10 for tea.", [("$20", "lunch")]),
    ("I paid $8 for lunch in 2024 and spent $4 on tea in 2025.", [("$8", "lunch"), ("$4", "tea")]),
])
def test_expenses_keep_each_supported_item_amount_currency_and_source(text, items):
    facts = extract_episodic_facts(text, evidence_ids=["receipt"])
    expenses = [a for a in facts.assertions if a.predicate == "expense"]
    assert [a.object for a in expenses] == [f"{amount} on {item}" for amount, item in items]
    assert all(a.subject == "user" and list(a.source_evidence_cids) == ["receipt"] for a in expenses)
    assert {r.target for r in facts.relations if r.predicate == "expense"} == {i for _, i in items}
    ledger = EventLedger()
    entries = ledger.extract_from_evidence([{"actor": "user", "cid": "receipt", "content": text}])
    purchases = [e for e in entries if e.action == "purchase"]
    assert [(e.entity, e.value, e.unit) for e in purchases] == [
        (item, float(amount[1:]), {"$": "USD", "€": "EUR", "£": "GBP"}[amount[0]]) for amount, item in items
    ]
    assert all(e.evidence_cid == "receipt" and e.quote_span in text for e in purchases)
    if "2024" in text:
        assert [a.valid_from.year for a in expenses] == [2024, 2025]


@pytest.mark.parametrize("text, expected", [
    ("I spent $6 on tea for Mrs. Lane, $5 on food, and $3 on a card.",
     ["$6 on tea for Mrs. Lane", "$5 on food", "$3 on a card"]),
    ("I was wondering if you could recommend the food that I bought when I spent around $50 on groceries.",
     ["about $50 on groceries"]),
    ("I got a gift, it was around $50 plus $5 for wrapping.", ["$5 on wrapping"]),
    ("I also got a bag of food, it was $35 for a 20-pound bag.", ["$35 on a 20-pound bag"]),
    ("I spent around $80 on shoes and $120 on a coat after a 20% discount.",
     ["about $80 on shoes", "$120 on a coat after a 20% discount"]),
    ("I paid $5 for tea. Then I paid $6 for coffee.", ["$5 on tea", "$6 on coffee"]),
    ("I paid $5 for tea and I paid $6 for coffee.", ["$5 on tea", "$6 on coffee"]),
    ("I paid $4 for lunch, but she paid $23 for a cab.", ["$4 on lunch"]),
    ("My coworker asked whether I paid $5 for lunch.", []),
    ("I forgot whether I paid $3 for tea.", []),
    ("We discussed it. He said I spent $9 on tea. I paid $4 on lunch.", ["$4 on lunch"]),
    ("User: Paid $9 for lunch.", ["$9 on lunch"]),
    ("I never paid $15 for tea, but I paid $4 for lunch.", ["$4 on lunch"]),
    ("I think I paid $30 for tea.", []),
    ("It made me think of a shop where I spent $3 on tea.", ["$3 on tea"]),
    ("I'm planning meals and was wondering if you could use what I bought when I spent about $9 on soup.",
     ["about $9 on soup"]),
    ("I walked home and spent $50 on lunch.", ["$50 on lunch"]),
    ("I spent $10 on milk and John paid $4 for tea.", ["$10 on milk"]),
    ('Sam said, "I ate lunch. I paid $9 for it." I paid $4 for tea.', ["$4 on tea"]),
    ("He asked: I spent $50 on tea.", []),
    ("I paid $7 for a ticket and spent $35 on dinner.", ["$7 on a ticket", "$35 on dinner"]),
])
def test_payment_context_is_scoped_to_its_own_statement(text, expected):
    expenses = [a for a in extract_episodic_facts(text).assertions if a.predicate == "expense"]
    assert [a.object for a in expenses] == expected
    for expense in expenses:
        assert bool(expense.scope.get("approximate")) == expense.object.startswith("about ")


@pytest.mark.parametrize("text", ["I paid $2025 for paint.", "I spent 2025 dollars on paint."])
def test_payment_amount_is_not_an_occurrence_year(text):
    now = datetime(2026, 7, 1, tzinfo=UTC)
    [fact] = extract_episodic_facts(text, created_at=now).assertions
    assert fact.predicate == "expense" and fact.scope["amount"] == 2025
    assert fact.valid_from == now and "occurrence_start" not in fact.qualifiers


@pytest.mark.parametrize("text", [
    "I might buy a camera for $300.", "If I bought a camera for $300, would I be broke?",
    "I never bought the camera for $300.", "I haven't bought a camera for $300.",
    "I wish I bought a camera for $300.", "He bought a camera for $300.",
    "They ordered a camera for $300.", "My brother's camera cost $300.",
    "I sold a camera to a friend for $300.", "I offered a camera for $300.",
    "I saw a camera for $300 at the market.", "The seller is asking for $300 for the camera.",
    "I got a quote for the camera for $300.", "The camera would cost $300.",
    "The camera did not cost $300.", "Pat wrote, “I bought a camera for $300.”",
    "They said the camera cost $300.", "I got a camera valued at $300 as a gift.",
    "My camera sold for $300.", "The camera was sold for $300.",
    "He sold the camera for $300.", "The camera budget was $300.", "I wanted a camera for $300.",
])
def test_a_price_is_not_evidence_that_i_bought_something(text):
    row = {"actor": "user", "content": text, "cid": "claim"}
    assert not [e for e in EventLedger().extract_from_evidence([row]) if e.action == "purchase"]
    result = adaptive_synthesize("How much did I spend on camera?", [row])
    assert result["abstained"] and result["count"] is None and result["cited_cids"] == []


@pytest.mark.parametrize("text, expected", [
    ("She paid $30 for tea but I bought a camera for $250.", [("camera", 250)]),
    ("I bought a camera for $300, but Pat bought a tripod for $50.", [("camera", 300)]),
    ("We bought a camera for $300, a strap for $15, and a bag for $25.",
     [("camera", 300), ("strap", 15), ("bag", 25)]),
    ("I bought a lamp for $20 and ordered a box for $10.", [("lamp", 20), ("box", 10)]),
    ("I'm currently renting a studio for $1,650 per month.", [("studio", 1650)]),
    ("My first purchase was my camera, which I got from the shop for $80.", [("camera", 80)]),
    ("I can imagine wearing my new shirts, which I got for $12 each.", [("new shirts", 12)]),
    ("I got a dress for $34 and my friend bought a phone for $110.", [("dress", 34)]),
    ("I bought an umbrella at $12.50.", [("umbrella", 12.50)]),
    ("I got a ticket on Tuesday, March 4th, which cost $30.", [("ticket on Tuesday, March 4th", 30)]),
    ("I wore a hat and bought a camera for $200.", [("camera", 200)]),
    ("I ordered a backpack and a sleeping bag, which cost me $50.", [("backpack and a sleeping bag", 50)]),
    ("I got a care package, which cost around $50, and got him a gift card for $25.",
     [("gift card", 25)]),
    ("I bought a budget laptop for $300.", [("budget laptop", 300)]),
    ("I bought a pack of no sugar gum for $2.", [("pack of no sugar gum", 2)]),
    ("I got a camera for $10. The strap cost me $20.", [("camera", 10), ("strap", 20)]),
    ("The tickets were $30 and the cab was $15.", [("tickets", 30), ("cab", 15)]),
    ("I bought a charger for $25. I sold a camera for $300.", [("charger", 25)]),
    ("The camera cost $250 and the hat cost $20.", [("camera", 250), ("hat", 20)]),
    ("I bought a café table for $25.", [("café table", 25)]),
    ("I almost bought a camera for $900. Instead I ordered a camera for $220.", [("camera", 220)]),
    ("I got an LP for £10 and an EP for £4.", [("LP", 10), ("EP", 4)]),
    ("I got a new phone case at the flea market for $30.", [("new phone case at the flea market", 30)]),
])
def test_supported_purchases_keep_the_correct_buyer_and_item(text, expected):
    rows = EventLedger().extract_from_evidence([{"actor": "user", "cid": "a", "content": text}])
    assert [(entry.entity, entry.value) for entry in rows if entry.action == "purchase"] == expected
    assert all(entry.quote_span in text and entry.evidence_cid == "a" for entry in rows)


@pytest.mark.parametrize("price, expected", [("$52.00", 52), ("$1,052.99", 1052.99), ("£22.15", 22.15)])
def test_decimal_punctuation_does_not_orphan_the_next_purchase(price, expected):
    text = f"I bought a lamp for {price} and spent $10 on tea."
    ledger = EventLedger()
    ledger.extract_from_evidence([{"actor": "user", "content": text, "cid": "basket"}])
    assert [(e.entity, e.value, e.quote_span) for e in ledger.entries] == [
        ("lamp", expected, f"bought a lamp for {price}"), ("tea", 10, "spent $10 on tea"),
    ]
    assert ledger.aggregate("How much did I spend on tea?").strict_sum == 10
    [expense] = [a for a in extract_episodic_facts(text).assertions if a.predicate == "expense"]
    assert expense.object == "$10 on tea"


def test_prices_keep_first_seen_order_and_replace_only_the_matching_amount():
    rows = [
        {"cid": f"p{i}", "actor": "user", "content": f"I paid ${i} for tea."}
        for i in range(1, 81)
    ]
    ledger = EventLedger()
    ledger.extract_from_evidence(rows + rows[::-1])
    ledger.extract_from_evidence([
        {"cid": "detail", "actor": "user", "content": "I paid $53.00 for tea."},
        {"cid": "other", "actor": "user", "content": "I paid £53 for tea."},
    ])
    result = ledger.aggregate("How much did I spend on tea?")
    assert [e.value for e in result.strict_entries] == [*range(1, 81), 53]
    assert [e.evidence_cid for e in ledger.entries[51:54]] == ["p52", "detail", "p54"]
    assert result.unit is None and result.strict_sum is None
    assert "£53.00" in result.synthesis_text and "$3240.00" in result.synthesis_text


def test_serialized_aggregation_preserves_evidence_without_exposing_mutable_state():
    from dataclasses import asdict

    ledger = EventLedger()
    ledger.extract_from_evidence([{
        "actor": "user", "cid": "j", "content": "I paid £4 for tea and $6 for green tea."
    }])
    result = ledger.aggregate("How much did I spend on tea?")
    exported = result.to_dict()
    assert exported == asdict(result)
    first, second = exported["strict_entries"]
    assert (first["unit"], second["unit"]) == ("GBP", "USD")
    assert first == ledger.entries[0].to_dict()
    first["quote_span"] = "corrupt"
    assert result.to_dict()["strict_entries"][0]["quote_span"] == "paid £4 for tea"


def test_custom_category_separates_core_and_accessory_purchases(monkeypatch):
    from mnemosyne import event_ledger

    monkeypatch.setitem(event_ledger._TAXONOMY, "recording", {
        "aliases": (("audio equipment",), (), ""),
        "rules": (("microphone", "recorder"), ("stand", "cable"), "accessory"),
    })
    ledger = EventLedger()
    ledger.extract_from_evidence([{
        "cid": "studio", "actor": "user",
        "content": "I bought a recorder for $35, a microphone stand for $12, and a blanket for $25."
    }])
    result = ledger.aggregate("How much did I spend on audio equipment?")
    assert (result.strict_sum, result.inclusive_sum) == (35, 47)
    [accessory] = result.borderline_entries
    assert accessory.entity == "microphone stand" and accessory.borderline_reason == "accessory"
    assert accessory.is_borderline and not any(item.is_borderline for item in ledger.entries)


@pytest.mark.parametrize("text, query, amount", [
    ("I bought 3 red lamps for $30.", "lamps did I buy", 3),
    ("I spent $30 on three lamps.", "lamps did I buy", 3),
    ("I bought two lamps and three pencils.", "pencils did I buy", 3),
    ("I purchased 1,200 stamps.", "stamps have I purchased", 1200),
    ("I own two cats and one dog.", "dogs do I own", 1),
    ("I have four pens, three rulers and two pencils.", "pens do I have", 4),
    ("I have four pens, three rulers and two pencils.", "pencils do I have", 2),
    ("I have two bags of flour.", "bags of flour do I have", 2),
    ("I own two green lamps and three red lamps.", "lamps do I own", 5),
    ("I own two green lamps and three red lamps.", "red lamps do I own", 3),
    ("I have three jigsaw puzzles waiting to be built.", "puzzles do I own", 3),
    ("I have three shirts. I bought two shirts.", "shirts did I buy", 2),
    ("I bought two shirts. I have three shirts.", "shirts do I own", 3),
    ("I have three shirts. I bought two shirts for $21.", "shirts do I own", 3),
])
def test_quantity_answers_count_the_units_in_the_requested_action(text, query, amount):
    rows = [{"actor": "user", "cid": "source", "content": text}] * 2
    result = adaptive_synthesize(f"How many {query}?", rows)
    assert result["count"] == amount and result["cited_cids"] == ["source"]
    assert str(amount) in result["answer"] and "$" not in result["answer"]
    [claim] = result["claims"]
    for span in claim["spans"]:
        assert text[span["start"]:span["end"]] == span["quote"]


@pytest.mark.parametrize("other", [
    "I have 4 lamps.", "Sarah bought two lamps.", "I never bought two lamps.",
    "If I bought three lamps, would they fit?", 'He wrote, "I bought five lamps."',
    "I wonder if I bought two lamps.", "I might have bought three lamps.",
    "They bought four lamps and I have two lamps.", "I bought 12 lamp shades.",
    "I have two albums for my lamps.", "I bought an album for $20 three lamps ago.",
    "The lamps cost $26.", "I made 3 lamps.", "I bought two boxes of lamps.",
])
def test_buying_is_distinct_from_owning_and_other_mentions(other):
    rows = [{"actor": "user", "cid": "other", "content": other}]
    question = "How many lamps did I buy?"
    assert adaptive_synthesize(question, rows)["abstained"]
    rows.append({"actor": "user", "cid": "mine", "content": "I bought two lamps for $11."})
    result = adaptive_synthesize(question, rows)
    assert result["count"] == 2 and result["cited_cids"] == ["mine"]


def test_quantity_and_cost_remain_separate_for_the_same_receipts():
    rows = [
        {"actor": "user", "cid": "a", "content": "I bought two lamps for $34."},
        {"actor": "user", "cid": "b", "content": "I paid $12 for a desk lamp."},
    ]
    total = adaptive_synthesize("How much did I spend on lamps?", rows)
    items = adaptive_synthesize("How many lamps did I buy?", rows)
    assert total["count"] == 2 and "$46.00" in total["answer"]
    assert items["count"] == 3 and items["cited_cids"] == ["a", "b"]
    for answer in (total, items):
        details = answer["claims"][0]["derivation"]["set_aggregation"]
        assert details["strict_count"] == 2 and details["strict_sum"] == 46


@pytest.mark.parametrize("description", [
    "I bought some lamps for $22.", "I bought lamps for $22.", "I paid $18 for a box of lamps.",
    "I bought two or three lamps.", "I bought three lamps or four lamps.", "I bought between 2 and 3 lamps.",
    "I bought 2 dozen lamps.", "I bought 15.7 lamps.", "I bought two packs of three lamps.",
    "I ordered 3-4 lamps.", "I bought a lamp stand for $22.", "I bought about 3 lamps for $12.",
])
def test_an_absent_or_ambiguous_quantity_is_not_one_item(description):
    result = adaptive_synthesize("How many lamps did I buy?", [
        {"actor": "user", "cid": "unsure", "content": description}
    ])
    assert result["abstained"] and result["count"] is None and result["claims"] == []


@pytest.mark.parametrize("text, question, count", [
    ("I have two pens, three books, and four lamps.", "lamps do I have", 4),
    ("I've got three lamps.", "lamps do I have", 3),
    ("I've got three lamps.", "lamps did I buy", None),
    ("I got two lamps as a gift.", "lamps did I buy", None),
    ("I bought two books and three lamps for $30.", "lamps did I buy", 3),
    ("I bought two books and three lamps for $30.", "books did I buy", 2),
    ("I bought two mobile phones for $40. I bought 2 mobile phones for $40.", "mobile phones did I buy", 2),
    ("I bought two mobile phones. I bought 2 mobile phones for $40.", "mobile phones did I buy", 2),
    ("I have 3 lamps. I now have 4 lamps.", "lamps do I have", 4),
    ("I own 3 lamps. I own 4 lamps.", "lamps do I have", None),
    ("I bought two green lamps for $12 and three blue lamps for $9.", "lamps did I buy", 5),
    ("I got three lamps.", "lamps did I get", 3),
])
def test_counting_lists_and_restatements(text, question, count):
    result = adaptive_synthesize(f"How many {question}?", [{"actor": "user", "cid": "r", "content": text}])
    assert result["count"] == count and result["abstained"] == (count is None)


@pytest.mark.parametrize("reverse", [True, False])
def test_only_the_latest_ownership_statement_sets_the_current_count(reverse):
    rows = [
        {"actor": "user", "cid": "a", "content": "I own 34 lamps.", "created_at": "2025-01-01"},
        {"actor": "user", "cid": "b", "content": "I own 2 lamps.", "created_at": "2026-01-01"},
    ]
    result = adaptive_synthesize("How many lamps do I own?", rows[::-1] if reverse else rows)
    assert result["count"] == 2 and result["cited_cids"] == ["b"]


@pytest.mark.parametrize("text, target, amount", [
    ("I bought two books and three lamps for $30.", "lamps", None),
    ("I paid $10 for tea and coffee.", "tea", None),
    ("I paid $10 for tea and coffee.", "tea and coffee", "$10.00"),
    ("I bought two lamps for $5 each.", "lamps", "$10.00"),
    ("I bought lamps for $5 each.", "lamps", None),
    ("I bought 3 lamps for $5.99 apiece.", "lamps", "$17.97"),
    ("I bought three lamps for $30. I bought 3 lamps for $30.", "lamps", "$30.00"),
    ("I bought two mobile phones. I bought 2 mobile phones for $40.", "mobile phones", "$40.00"),
    ("I bought one lamp shade for $49.", "lamps", None),
])
def test_total_requires_a_price_for_the_requested_goods(text, target, amount):
    result = adaptive_synthesize(f"How much did I spend on {target}?", [
        {"actor": "user", "cid": "r", "content": text}
    ])
    assert result["abstained"] == (amount is None)
    if amount:
        assert amount in result["answer"]


@pytest.mark.parametrize("amounts", [
    ["1" + "0" * 308, "1" + "0" * 308],
    ["1" + "0" * 308, "0.01"],
    ["9007199254740992", "1"],
])
def test_money_totals_that_cannot_round_trip_are_not_reported(amounts):
    import json

    rows = [
        {"actor": "user", "cid": name, "content": f"I paid ${amount} for {name} tea."}
        for amount, name in zip(amounts, ("green", "black"), strict=True)
    ]
    ledger = EventLedger()
    assert len(ledger.extract_from_evidence(rows)) == 2
    question = "How much did I spend on tea?"
    result = ledger.aggregate(question)
    assert result.strict_sum is result.inclusive_sum is None
    answer = adaptive_synthesize(question, rows)
    assert answer["abstained"] and not answer["answer"]
    json.dumps((result.to_dict(), answer), allow_nan=False)


@pytest.mark.parametrize("text, question", [
    ("I have two boxes for my lamps.", "How many lamps do I have?"),
    ("I bought 3 cables for my lamps.", "How many lamps did I buy?"),
    ("I bought a spare bulb for a lamp for $19.", "How much did I spend on lamps?"),
    ("I bought 2 seats in the stands.", "How many stands did I buy?"),
    ("I have three boxes of lamps.", "How many lamps do I own?"),
])
def test_item_qualifiers_are_not_counted_as_an_extra_purchase(text, question):
    answer = adaptive_synthesize(question, [{"actor": "user", "cid": "x", "content": text}])
    assert answer["abstained"] and not answer["cited_cids"]


@pytest.mark.parametrize("claim, question, narrowed", [
    ("I currently have 3 guitars that need repairs.", "guitars", "guitars that need repairs"),
    ("I've got 5 lamps which are on loan.", "lamps", "lamps which are on loan"),
    ("I have 2 students who missed the exam.", "students", "students who missed the exam"),
])
def test_restricted_sets_do_not_answer_a_broader_inventory_question(claim, question, narrowed):
    rows = [{"actor": "user", "cid": "group", "content": claim}]
    result = adaptive_synthesize(f"How many {question} do I have?", rows)
    assert result["abstained"] and result["count"] is None
    detail = adaptive_synthesize(f"How many {narrowed} do I have?", rows)
    assert detail["count"] == int(next(token for token in claim.split() if token.isdecimal()))
    assert detail["cited_cids"] == ["group"]
