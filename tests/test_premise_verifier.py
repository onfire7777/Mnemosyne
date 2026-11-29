"""Unit tests for PremiseConsistencyVerifier and decisive answering protocol."""

from mnemosyne.answering import (
    _clean_hedging_headers,
)
from mnemosyne.premise_verifier import (
    PremiseConsistencyVerifier,
    PremiseMismatch,
    PremiseVerificationResult,
)


def test_premise_mismatch_dataclass() -> None:
    mismatch = PremiseMismatch(
        mismatch_type="role_title_conflict",
        query_premise="role as Software Engineer Manager",
        factual_grounding="role as Senior Tech Lead",
        confidence=0.95,
        candidate_unanswerability_signal="Role mismatch detected",
    )
    assert mismatch.mismatch_type == "role_title_conflict"
    assert mismatch.confidence == 0.95
    d = mismatch.to_dict()
    assert d["query_premise"] == "role as Software Engineer Manager"


def test_premise_verification_result_dataclass() -> None:
    res = PremiseVerificationResult(
        is_consistent=True,
        abstention_recommended=False,
        mismatches=(),
        clean_abstention_text=None,
    )
    assert res.is_consistent is True
    assert res.abstention_recommended is False
    d = res.to_dict()
    assert d["is_consistent"] is True


def test_verifier_role_title_conflict() -> None:
    verifier = PremiseConsistencyVerifier()
    evidence = [
        {
            "cid": "c1",
            "content": "User: I was just promoted to Senior Tech Lead at my company.",
        }
    ]
    query = "How many engineers do I lead in my new role as Software Engineer Manager?"
    res = verifier.verify(query, evidence_rows=evidence)
    assert res.is_consistent is False
    assert res.abstention_recommended is True
    assert len(res.mismatches) >= 1
    m = res.mismatches[0]
    assert m.mismatch_type == "role_title_conflict"
    assert "Software Engineer Manager" in res.clean_abstention_text
    assert "Senior Tech Lead" in res.clean_abstention_text


def test_verifier_consistent_query() -> None:
    verifier = PremiseConsistencyVerifier()
    evidence = [
        {
            "cid": "c1",
            "content": "User: I booked a cabin in Asheville for our autumn trip.",
        }
    ]
    query = "How many nights did I reserve the cabin in Asheville?"
    res = verifier.verify(query, evidence_rows=evidence)
    assert res.is_consistent is True
    assert res.abstention_recommended is False
    assert res.clean_abstention_text is None


def test_decisive_direct_answering_hedging_cleaner() -> None:
    # Test removal of various hedging headers
    t1 = "Based on the provided chats, you have 2 bicycles."
    assert _clean_hedging_headers(t1) == "You have 2 bicycles."

    t2 = "According to the relevant chat history, your role is Senior Tech Lead."
    assert _clean_hedging_headers(t2) == "Your role is Senior Tech Lead."

    t3 = "It appears that you spent $40 on a phone case."
    assert _clean_hedging_headers(t3) == "You spent $40 on a phone case."

    t4 = "As an AI, I see that you visited Paris in 2024."
    assert _clean_hedging_headers(t4) == "I see that you visited Paris in 2024."

    t5 = "You have 2 siblings: your brother Omar and your sister Ines."
    assert _clean_hedging_headers(t5) == t5

    t6 = "Please note that your subscription expires tomorrow."
    assert _clean_hedging_headers(t6) == "Your subscription expires tomorrow."

    t7 = "As an AI assistant I cannot do that."
    assert _clean_hedging_headers(t7) == "I cannot do that."


def test_f7_bare_weekday_daypart_stripping_and_titles() -> None:
    pv = PremiseConsistencyVerifier()
    assert pv.verify(
        "Friday Night Sarah Smith went to Austin?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: Sarah Smith went to Austin on Friday night."}],
    ).is_consistent is True
    assert pv.verify(
        "Friday Morning Sarah Smith went to Austin?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: Sarah Smith went to Austin on Friday morning."}],
    ).is_consistent is True
    fnl = pv.verify(
        "When did Friday Night Lights air?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: The lights went out on Friday night."}],
    )
    assert fnl.is_consistent is False
    assert any(m.mismatch_type == "missing_entity" for m in fnl.mismatches)
    for q_show, ev_show in [
        ("When did Friday Night News air?", "User: The news aired on Friday night."),
        ("When did Monday Morning News air?", "User: The news aired on Monday morning."),
        ("When did Friday Night Report air?", "User: The report aired on Friday night."),
    ]:
        res_show = pv.verify(q_show, evidence_rows=[{"cid": "1", "actor": "user", "content": ev_show}])
        assert res_show.is_consistent is False, q_show
        assert any(m.mismatch_type == "missing_entity" for m in res_show.mismatches)


def test_f8_counterfactual_intervening_sentence_clears_active_entity() -> None:
    pv = PremiseConsistencyVerifier()
    ev_david = {"cid": "2", "actor": "user", "content": "User: David ran in the race."}
    for sent in [
        "User: Sarah started painting. The marathon started at noon. He ran faster than everyone.",
        "User: Sarah started painting. At noon the race began. He ran faster than everyone.",
        "User: Sarah started painting. Yesterday a newcomer showed up. He ran faster than everyone.",
        "User: Sarah started painting. Yesterday the captain showed up. He ran faster than everyone.",
        "User: Sarah started painting. A passerby cheered. He ran faster than everyone.",
    ]:
        res = pv.verify(
            "Who ran faster, Sarah or David?",
            evidence_rows=[{"cid": "1", "actor": "user", "content": sent}, ev_david],
        )
        assert res.is_consistent is False, sent
        assert any(m.mismatch_type == "counterfactual_comparison" for m in res.mismatches)


def test_iter7_h4_temporal_modifiers_digit_split_and_weekday_titles() -> None:
    pv = PremiseConsistencyVerifier()
    boa_chase = [
        {"cid": "1", "actor": "user", "content": "User: Bank of America met with partners."},
        {"cid": "2", "actor": "user", "content": "User: Chase confirmed the meeting."},
    ]
    for q_ok in [
        "Every Single Monday Bank of America and Chase meet?",
        "Every Two Weeks Bank of America and Chase meet?",
        "Every 2 Weeks Bank of America and Chase meet?",
        "Every Couple of Weeks Bank of America and Chase meet?",
        "Every Other Weekend Bank of America and Chase meet?",
    ]:
        res = pv.verify(q_ok, evidence_rows=boa_chase)
        assert res.is_consistent is True, (q_ok, res.mismatches)

    for title_noun in ("Sports", "Talk", "Replay", "Lineup"):
        res_title = pv.verify(
            f"When did Friday Night {title_noun} air?",
            evidence_rows=[{"cid": "1", "actor": "user", "content": f"User: The {title_noun.lower()} aired on Friday night."}],
        )
        assert res_title.is_consistent is False, title_noun
        assert any(m.mismatch_type == "missing_entity" for m in res_title.mismatches)


def test_iter8_i4_coordinated_weekday_daypart_and_title_guards() -> None:
    pv = PremiseConsistencyVerifier()
    boa_chase = [
        {"cid": "1", "actor": "user", "content": "User: Bank of America met with partners."},
        {"cid": "2", "actor": "user", "content": "User: Chase confirmed the meeting."},
    ]
    for q_ok in [
        "Every Single Monday and Wednesday Morning Bank of America and Chase meet?",
        "Every Other Monday Morning and Wednesday Evening Bank of America and Chase meet?",
        "Every Two Weeks and Months Bank of America and Chase meet?",
        "Every 2 Weeks and Months Bank of America and Chase meet?",
        "Every Couple of Weeks and Months Bank of America and Chase meet?",
    ]:
        res = pv.verify(q_ok, evidence_rows=boa_chase)
        assert res.is_consistent is True, (q_ok, res.mismatches)

    for q_bad, ev_bad in [
        ("Every Single Monday and Friday Night News air?", "User: The news aired on Friday night."),
        ("Every Two Weeks and Friday Night Sports air?", "User: The sports aired on Friday night."),
    ]:
        res_bad = pv.verify(q_bad, evidence_rows=[{"cid": "1", "actor": "user", "content": ev_bad}])
        assert res_bad.is_consistent is False, q_bad
        assert any(m.mismatch_type == "missing_entity" for m in res_bad.mismatches)


def test_iter9_j4_comma_coord_weekdays_and_of_weekday_title_guards() -> None:
    pv = PremiseConsistencyVerifier()
    boa_chase = [
        {"cid": "1", "actor": "user", "content": "User: Bank of America met with partners."},
        {"cid": "2", "actor": "user", "content": "User: Chase confirmed the meeting."},
    ]
    for q_ok in [
        "Every Single Monday, Wednesday, and Friday Bank of America and Chase meet?",
        "Every Single Monday, Wednesday and Friday Bank of America and Chase meet?",
        "Every Single Monday Morning, Wednesday Afternoon, and Friday Evening Bank of America and Chase meet?",
    ]:
        res = pv.verify(q_ok, evidence_rows=boa_chase)
        assert res.is_consistent is True, (q_ok, res.mismatches)

    res_of = pv.verify(
        "Every Couple of Friday Night News aired?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: The news aired on Friday night."}],
    )
    assert res_of.is_consistent is False
    assert any(
        m.mismatch_type == "missing_entity" and m.query_premise == "Friday Night News"
        for m in res_of.mismatches
    ), res_of.mismatches

    res_of_pos = pv.verify(
        "Every Couple of Friday Night News aired?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: I watch Friday Night News every couple of weeks."}],
    )
    assert res_of_pos.is_consistent is True, res_of_pos.mismatches

    res_and = pv.verify(
        "Every Single Monday and Friday Night News air?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: The news aired on Friday night."}],
    )
    assert res_and.is_consistent is False
    assert any(
        m.mismatch_type == "missing_entity" and m.query_premise == "Friday Night News"
        for m in res_and.mismatches
    ), res_and.mismatches


def test_iter11_l6_each_temporal_modifier_prefix_and_title_guard() -> None:
    pv = PremiseConsistencyVerifier()
    res_neg = pv.verify(
        "Each Couple of Friday Night News aired?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: The news aired on Friday night."}],
    )
    assert res_neg.is_consistent is False
    assert any(
        m.mismatch_type == "missing_entity" and m.query_premise == "Friday Night News"
        for m in res_neg.mismatches
    ), res_neg.mismatches

    res_pos = pv.verify(
        "Each Couple of Friday Night News aired?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: I watch Friday Night News every couple of weeks."}],
    )
    assert res_pos.is_consistent is True, res_pos.mismatches

    boa_chase = [
        {"cid": "1", "actor": "user", "content": "User: Bank of America met with partners."},
        {"cid": "2", "actor": "user", "content": "User: Chase confirmed the meeting."},
    ]
    for q_ok in (
        "Each Couple of Weeks Bank of America and Chase meet?",
        "Each Single Monday Bank of America and Chase meet?",
    ):
        res_ok = pv.verify(q_ok, evidence_rows=boa_chase)
        assert res_ok.is_consistent is True, (q_ok, res_ok.mismatches)

    res_nontemp = pv.verify(
        "Each Person from Friday Night News aired?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: The news aired on Friday night."}],
    )
    assert res_nontemp.is_consistent is False
    assert any(m.mismatch_type == "missing_entity" for m in res_nontemp.mismatches)


def test_iter12_m6_each_pair_and_digit_intervals() -> None:
    pv = PremiseConsistencyVerifier()
    boa_chase = [
        {"cid": "1", "actor": "user", "content": "User: Bank of America met with partners."},
        {"cid": "2", "actor": "user", "content": "User: Chase confirmed the meeting."},
    ]
    for q_ok in (
        "Each Couple of Weeks Bank of America and Chase meet?",
        "Each Single Monday Bank of America and Chase meet?",
        "Each Single Monday, Wednesday, and Friday Bank of America and Chase meet?",
        "Each 2 Weeks Bank of America and Chase meet?",
        "Each Pair of Weeks Bank of America and Chase meet?",
        "Every Pair of Weeks Bank of America and Chase meet?",
    ):
        res_ok = pv.verify(q_ok, evidence_rows=boa_chase)
        assert res_ok.is_consistent is True, (q_ok, res_ok.mismatches)

    res_trap = pv.verify(
        "Each Pair of Friday Night News aired?",
        evidence_rows=[{"cid": "1", "actor": "user", "content": "User: The news aired on Friday night."}],
    )
    assert res_trap.is_consistent is False
    assert any(
        m.mismatch_type == "missing_entity" and m.query_premise == "Friday Night News"
        for m in res_trap.mismatches
    ), res_trap.mismatches
