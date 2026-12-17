"""Synthetic answer-path regressions; no providers or persistent stores."""

from __future__ import annotations

from dataclasses import asdict, replace
import hashlib
from datetime import UTC, datetime

import pytest

from mnemosyne.answering import (
    AnswerLimits,
    AnswerReadContext,
    AnswerRequest,
    GroundedAnswerOrchestrator,
    adaptive_synthesize,
)
from mnemosyne.event_ledger import EventLedger
from mnemosyne.engine import LocalMemoryEngine
from tests.records import seed_evidence


class _SaffronDecomposer:
    def decompose(self, payload):
        return {"queries": ["Saffron"]}


class _UnresolvedReader:
    def read(self, payload):
        return {"claims": [], "unresolved": True}


def _engine_with(content, *, actor="user", created_at=None):
    engine = LocalMemoryEngine()
    seed_evidence(
        engine, "synthetic", "invented", content,
        actor=actor, created_at=created_at or datetime(2025, 1, 1, tzinfo=UTC),
    )
    return engine


def _orchestrator(engine):
    return GroundedAnswerOrchestrator(
        engine,
        _SaffronDecomposer(),
        limits=AnswerLimits(max_hops=1),
    )


def _request(question="Which port does Saffron launch use?"):
    return AnswerRequest(question, AnswerReadContext("synthetic"))


@pytest.mark.parametrize("fallback", [False, True])
def test_adaptive_fact_handoff_replays_exact_quotes(fallback):
    content = "Saffron launch uses port 7421."
    engine = _engine_with(content)
    orchestrator = _orchestrator(engine)
    assert not orchestrator.assemble(_request()).abstained

    answer = orchestrator.answer(
        _request(),
        _UnresolvedReader() if fallback else None,
        adaptive_synthesis=fallback,
    )

    assert not answer.abstained, answer.failure_kind
    assert answer.failure_kind is None
    assert answer.answer == content
    assert answer.claims[0].text == content
    assert answer.claims[0].spans[0].start == 0
    assert answer.claims[0].spans[0].end == len(content)


def test_assistant_purchase_is_not_reassigned_after_canonical_hydration():
    engine = _engine_with("I bought a microscope for $240.", actor="assistant")
    orchestrator = _orchestrator(engine)
    rows = orchestrator._authorized_rows(_request().context, None)
    evidence = tuple(orchestrator._evidence(cid, row, 0) for cid, row in rows.items())
    assert evidence

    result = adaptive_synthesize("How much did I spend on microscope?", evidence)

    assert "You spent $240" not in result["answer"]
    assert not EventLedger().extract_from_evidence(evidence)
    assert evidence[0].actor == "assistant"


@pytest.mark.parametrize("speaker", [None, "unknown", "tool", "assistant"])
def test_ledger_never_defaults_unknown_attribution_to_user(speaker):
    row = {"cid": "unattributed", "content": "I bought a microscope for $240."}
    if speaker is not None:
        row["actor"] = speaker
    assert EventLedger().extract_from_evidence([row]) == []


def test_canonical_assistant_cannot_relabel_its_purchase_as_a_user_turn():
    row = {
        "cid": "assistant-quotation",
        "actor": "assistant",
        "speaker_role": "user",
        "content": "User: I bought a microscope for $240.",
    }
    assert EventLedger().extract_from_evidence([row]) == []


def test_canonical_timestamps_survive_evidence_serialization_and_timeline_order():
    rows = [
        {
            "cid": "later",
            "actor": "user",
            "content": "Saffron launch was completed.",
            "created_at": "2025-02-01T00:00:00+00:00",
        },
        {
            "cid": "earlier",
            "actor": "user",
            "content": "Saffron launch was planned.",
            "created_at": "2025-01-01T00:00:00+00:00",
        },
    ]
    evidence = [
        GroundedAnswerOrchestrator._evidence(row["cid"], row, 0) for row in rows
    ]
    result = adaptive_synthesize("Show the timeline of Saffron launch.", evidence)

    assert [event["cid"] for event in result["timeline_events"]] == ["earlier", "later"]
    assert [event["timestamp"] for event in result["timeline_events"]] == [
        rows[1]["created_at"],
        rows[0]["created_at"],
    ]
    assert asdict(evidence[0])["created_at"] == rows[0]["created_at"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("actor", "assistant"),
        ("created_at", "2025-02-01T00:00:00+00:00"),
    ],
)
def test_assembly_replay_detects_provenance_only_drift(monkeypatch, field, value):
    engine = _engine_with("Saffron launch uses port 7421.")
    export = engine.export_tenant_filtered
    calls = 0

    def changing_export(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = export(*args, **kwargs)
        if calls > 1:
            result["evidence"][0][field] = value
        return result

    monkeypatch.setattr(engine, "export_tenant_filtered", changing_export)
    result = _orchestrator(engine).assemble(_request())
    assert result.abstained
    assert result.failure_kind == "replay_drift"
    assert not result.evidence


@pytest.mark.parametrize(
    "question",
    [
        "How often did I attend workshops?",
        "How many observatories did I visit?",
        "How much did I spend on microscopes?",
    ],
)
def test_unrelated_evidence_is_not_a_count_or_a_proven_zero(question):
    result = adaptive_synthesize(
        question,
        [
            {
                "cid": "roof-repair",
                "actor": "user",
                "content": "I repaired the greenhouse roof.",
            }
        ],
    )
    assert result["abstained"]
    assert result["claims"] == []
    assert result["count"] is None
    assert result["cited_cids"] == []


def test_supported_cost_question_still_uses_matching_attributed_purchase():
    result = adaptive_synthesize(
        "How much did the microscope cost?",
        [
            {
                "cid": "user-purchase",
                "actor": "user",
                "content": "I bought a microscope for $240.",
            }
        ],
    )
    assert not result["abstained"]
    assert "$240.00" in result["answer"]
    assert result["count"] == 1


def test_assistant_only_purchase_cannot_prove_zero_user_purchases():
    result = adaptive_synthesize(
        "How much did I spend on microscope?",
        [
            {
                "cid": "assistant-purchase",
                "actor": "assistant",
                "content": "I bought a microscope for $240.",
            }
        ],
    )
    assert result["abstained"]
    assert result["count"] is None
    assert result["claims"] == []


@pytest.mark.parametrize(
    "prefix", ["", "Earlier maintenance notes. " * 700], ids=["beginning", "middle"]
)
def test_long_canonical_source_answers_from_bounded_exact_window(prefix):
    fact = "Saffron launch uses port 7421."
    content = prefix + fact + " More deployment notes." * 1100
    engine = _engine_with(content)
    orchestrator = _orchestrator(engine)
    retrieved = engine.retrieve(
        "Saffron", tenant_id="synthetic", deep=True, record_access=False
    )
    assert not retrieved.abstained
    assert fact in retrieved.hits[0].text
    assert (
        len(retrieved.hits[0].text) < orchestrator.limits.max_characters < len(content)
    )

    assembled = orchestrator.assemble(_request())
    assert not assembled.abstained, assembled.failure_kind
    assert (
        sum(len(row.content) for row in assembled.evidence)
        <= orchestrator.limits.max_characters
    )
    assert all(row.content in content for row in assembled.evidence)

    answer = orchestrator.answer(_request())
    assert not answer.abstained, answer.failure_kind
    assert fact in answer.answer
    assert "truncated for budget" not in answer.answer
    for claim in answer.claims:
        assert claim.text == " ".join(content[s.start : s.end] for s in claim.spans)
    if prefix:
        assert answer.claims[0].spans[0].start > 0


def test_premise_abstention_does_not_report_a_numeric_count():
    result = adaptive_synthesize(
        "How many gardeners do I lead in my new role as Regional Forester?",
        [
            {
                "cid": "role-change",
                "actor": "user",
                "speaker_role": "user",
                "content": "I was just promoted to Botanical Archivist at my company.",
            }
        ],
    )
    assert result["abstained"]
    assert result["premise_verification"]["abstention_recommended"]
    assert result["claims"] == []
    assert result["count"] is None


@pytest.mark.parametrize(
    "quote", ["Saffron launch uses port 7421.", "Unselected tail marker."]
)
def test_reader_only_sees_bounded_window_and_cannot_cite_unselected_tail(quote):
    fact = "Saffron launch uses port 7421."
    content = (
        "Earlier maintenance notes. " * 700
        + fact
        + " More deployment notes." * 1100
        + " Unselected tail marker."
    )
    engine = _engine_with(content)
    calls = []

    class Reader:
        def read(self, payload):
            calls.append(payload)
            row = payload["evidence"][0]
            assert len(row["content"]) <= 24000
            assert "Unselected tail marker." not in row["content"]
            return {
                "claims": [{"spans": [{"cid": row["cid"], "quote": quote}]}],
                "unresolved": False,
            }

    result = _orchestrator(engine).answer(_request(), Reader())
    assert calls
    if quote == fact:
        assert not result.abstained, result.failure_kind
        span = result.claims[0].spans[0]
        assert span.start == content.index(fact)
        assert content[span.start : span.end] == fact
        assert span.slice_sha256 == hashlib.sha256(fact.encode()).hexdigest()
    else:
        assert result.abstained
        assert result.failure_kind == "invalid_reader_proposal"
        assert not result.claims


@pytest.mark.parametrize(("left", "right", "expected"), [
    ("-$", "", ""), ("", "5", ""), ("", ".50", ""), ("", "e3", ""),
    ("€", "", ""), ("$", "", "15"), ("", " dollars", "15"),
])
def test_arithmetic_checks_source_boundaries_without_showing_more_text(monkeypatch, left, right, expected):
    window = "12 and $3"
    content = f"Saffron launch charges are {left}{window}{right}."
    engine = _engine_with(content)
    retrieve = engine.retrieve
    offset = content.index(window)
    seen = []

    def clipped(*args, **kwargs):
        result = retrieve(*args, **kwargs)
        for hit in result.hits:
            hit.text = window
            hit.metadata["text_window"] = {"trimmed": True, "char_start": offset, "char_end": offset + len(window)}
        return result

    class Reader:
        def read(self, payload):
            row, = payload["evidence"]
            seen.append(row["content"])
            return {"claims": [{"synthesis": {"operation": "add", "spans": [
                {"cid": row["cid"], "quote": quote} for quote in ("12", "3")
            ]}}], "unresolved": False}

    monkeypatch.setattr(engine, "retrieve", clipped)
    result = _orchestrator(engine).answer(_request("What are the Saffron launch charges?"), Reader())
    assert seen == [window]
    assert result.answer == expected
    if expected:
        assert [content[s.start:s.end] for s in result.claims[0].spans] == ["12", "3"]
    else:
        assert result.abstained and result.failure_kind == "invalid_reader_proposal"


def test_selected_window_cannot_use_unredacted_raw_content(monkeypatch):
    engine = _engine_with("Saffron launch uses port 7421.")
    export = engine.export_tenant_filtered

    def redacted_export(*args, **kwargs):
        result = export(*args, **kwargs)
        result["evidence"][0]["content"] = "Saffron launch uses port [REDACTED]."
        return result

    monkeypatch.setattr(engine, "export_tenant_filtered", redacted_export)
    result = _orchestrator(engine).assemble(_request())
    assert result.abstained
    assert not result.evidence


def test_window_replay_checks_the_unselected_canonical_tail(monkeypatch):
    engine = _engine_with(
        "Saffron launch uses port 7421." + " More deployment notes." * 1100
    )
    export = engine.export_tenant_filtered
    calls = 0

    def changed_tail(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = export(*args, **kwargs)
        if calls > 1:
            result["evidence"][0]["content"] += " Changed canonical tail."
        return result

    monkeypatch.setattr(engine, "export_tenant_filtered", changed_tail)
    result = _orchestrator(engine).assemble(_request())
    assert result.abstained
    assert result.failure_kind == "replay_drift"
    assert not result.evidence


@pytest.mark.parametrize("drift", [0, 1, -1000])
def test_duplicate_passages_cannot_change_the_speaker_of_a_selected_quote(monkeypatch, drift):
    fact = "Saffron launch uses port 7421."
    content = f"User: {fact}\nAssistant: {fact}"
    start = content.rindex(fact)
    engine = _engine_with(content)
    retrieve = engine.retrieve

    def selected_reply(*args, **kwargs):
        result = retrieve(*args, **kwargs)
        for hit in result.hits:
            hit.text = "[... truncated for budget ...]\n\n" + fact
            hit.metadata["text_window"] = {"trimmed": True, "char_start": start + drift, "char_end": len(content)}
        return result

    monkeypatch.setattr(engine, "retrieve", selected_reply)
    assembled = _orchestrator(engine).assemble(_request())
    if drift:
        assert assembled.abstained and not assembled.evidence
    else:
        (row,) = assembled.evidence
        assert row.content == fact and row.content_start == start
        assert row.speaker_spans == (("assistant", start, len(content)),)


def test_retrieved_window_must_resolve_to_authorized_canonical_text(monkeypatch):
    engine = _engine_with("Saffron launch uses port 7421.")
    retrieve = engine.retrieve

    def invented_window(*args, **kwargs):
        result = retrieve(*args, **kwargs)
        return replace(
            result,
            hits=[
                replace(hit, text="Saffron launch uses port 9001.")
                for hit in result.hits
            ],
        )

    monkeypatch.setattr(engine, "retrieve", invented_window)
    result = _orchestrator(engine).assemble(_request())
    assert result.abstained
    assert not result.evidence


def test_adaptive_window_spans_remain_source_relative():
    content = "Saffron launch uses port 7421."
    evidence = GroundedAnswerOrchestrator._evidence(
        "window",
        {
            "content": content,
            "content_start": 500,
            "actor": "user",
        },
        0,
    )
    result = adaptive_synthesize("Which port does Saffron launch use?", [evidence])
    span = result["claims"][0]["spans"][0]
    assert (span["start"], span["end"]) == (500, 500 + len(content))
    assert span["quote"] == content


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize(
    "question", ["How much did I spend on microscope?", "Compare microscope purchases."]
)
def test_default_multirow_answer_keeps_all_support_within_strict_limits(question, fallback):
    engine = LocalMemoryEngine()
    for month, color in enumerate(("blue", "red", "green", "yellow"), 1):
        seed_evidence(
            engine, "synthetic", "invented", f"I bought a {color} microscope for $240.",
            created_at=datetime(2025, month, 1, tzinfo=UTC),
        )

    class Decomposer:
        def decompose(self, payload):
            return {"queries": ["microscope"]}

    orchestrator = GroundedAnswerOrchestrator(engine, Decomposer(), limits=AnswerLimits(max_hops=1))
    request = _request(question)
    assembled = orchestrator.assemble(request)
    assert len(assembled.evidence) == 4
    answer = orchestrator.answer(request, _UnresolvedReader() if fallback else None,
                                 adaptive_synthesis=fallback)
    assert not answer.abstained, answer.failure_kind
    assert answer.failure_kind is None
    assert {s.cid for c in answer.claims for s in c.spans} == {e.cid for e in assembled.evidence}
    for color in ("blue", "red", "green", "yellow"):
        assert color in answer.answer
    assert all(len(c.spans) <= 3 and len(c.text) <= 2000 for c in answer.claims)


@pytest.mark.parametrize("fallback", [False, True])
def test_default_answer_splits_medium_source_into_bounded_complete_quotes(fallback):
    content = "Saffron launch uses port 7421." + " Deployment notes." * 300
    engine = _engine_with(content)
    orchestrator = _orchestrator(engine)
    assembled = orchestrator.assemble(_request())
    assert not assembled.abstained
    assert len(assembled.evidence[0].content) > 2000
    answer = orchestrator.answer(_request(), _UnresolvedReader() if fallback else None,
                                 adaptive_synthesis=fallback)
    assert not answer.abstained, answer.failure_kind
    assert "Saffron launch uses port 7421." in answer.answer
    assert " ".join(answer.answer.split()) == " ".join(content.split())
    assert all(len(c.text) <= 2000 for c in answer.claims)
    cursor = 0
    for claim in answer.claims:
        for span in claim.spans:
            assert span.start == content.index(claim.text, cursor)
            cursor = span.end
            assert content[span.start:span.end] == claim.text
            assert hashlib.sha256(claim.text.encode()).hexdigest() == span.slice_sha256


@pytest.mark.parametrize("quote", ["Saffron launch uses port 7421.", "Unselected tail marker."])
def test_projection_reference_exposes_only_quote_matched_canonical_window(monkeypatch, quote):
    fact = "Saffron launch uses port 7421."
    content = "Earlier note. " * 7 + fact + " More deployment notes." * 300 + " Unselected tail marker."
    engine = _engine_with(content)
    retrieve = engine.retrieve

    def projection_only(*args, **kwargs):
        result = retrieve(*args, **kwargs)
        hit = result.hits[0]
        return replace(result, hits=[replace(
            hit, id="synthetic-relation", kind="relation", text=fact,
            provenance=[hit.id], metadata={"source_evidence_cids": [hit.id]},
        )])

    monkeypatch.setattr(engine, "retrieve", projection_only)
    calls = []

    class Reader:
        def read(self, payload):
            calls.append(payload)
            return {"claims": [{"spans": [{"cid": payload["evidence"][0]["cid"], "quote": quote}]}],
                    "unresolved": False}

    result = _orchestrator(engine).answer(_request(), Reader())
    assert calls
    assert calls[0]["evidence"][0]["content"] == fact
    if quote == fact:
        assert not result.abstained, result.failure_kind
        span = result.claims[0].spans[0]
        assert span.start == content.index(fact)
        assert content[span.start:span.end] == fact
    else:
        assert result.abstained
        assert result.failure_kind == "invalid_reader_proposal"
        assert not result.claims


def test_selected_transcript_window_retains_canonical_assistant_speaker():
    purchase = "I bought a microscope for $240."
    content = "User: Hello.\nAssistant: " + "Earlier commentary. " * 1400 + purchase + " Later commentary." * 1400
    engine = _engine_with(content)

    class Decomposer:
        def decompose(self, payload):
            return {"queries": ["microscope"]}

    orchestrator = GroundedAnswerOrchestrator(engine, Decomposer(), limits=AnswerLimits(max_hops=1))
    request = _request("How much did I spend on microscope?")
    full_rows = orchestrator._authorized_rows(request.context, None)
    assert EventLedger().extract_from_evidence(list(full_rows.values())) == []
    assembled = orchestrator.assemble(request)
    assert not assembled.abstained, assembled.failure_kind
    row = assembled.evidence[0]
    assert purchase in row.content and "Assistant:" not in row.content
    assert row.actor == "user"
    assert row.content_start > 0
    assert content[row.content_start:row.content_start + len(row.content)] == row.content
    assert EventLedger().extract_from_evidence(assembled.evidence) == []
    assert EventLedger().extract_from_evidence([asdict(row)]) == []
    result = adaptive_synthesize(request.question, assembled.evidence)
    assert result["abstained"] and result["count"] is None
    assert result["claims"] == []
    answer = orchestrator.answer(request)
    assert answer.abstained and answer.failure_kind is None
    assert not answer.claims


def test_external_reader_span_schema_stays_strict():
    with pytest.raises(ValueError, match="span schema"):
        GroundedAnswerOrchestrator._claims(
            {
                "claims": [
                    {"spans": [{"cid": "fact", "quote": "Saffron", "start": 0}]}
                ],
                "unresolved": False,
            },
            {"fact": "Saffron"},
        )


def test_paraphrased_projection_before_its_source_hit_does_not_abort_the_answer(monkeypatch):
    fact = "Saffron launch uses port 7421."
    content = "Earlier note. " * 7 + fact + " More deployment notes." * 300
    engine = _engine_with(content)
    retrieve = engine.retrieve

    def projection_first(*args, **kwargs):
        result = retrieve(*args, **kwargs)
        hit = result.hits[0]
        projection = replace(
            hit, id="synthetic-relation", kind="relation", text="Saffron launch port 7421",
            provenance=[hit.id], metadata={"source_evidence_cids": [hit.id]},
        )
        return replace(result, hits=[projection, *result.hits])

    monkeypatch.setattr(engine, "retrieve", projection_first)

    class Reader:
        def read(self, payload):
            return {"claims": [{"spans": [{"cid": payload["evidence"][0]["cid"], "quote": fact}]}],
                    "unresolved": False}

    result = _orchestrator(engine).answer(_request(), Reader())
    assert not result.abstained, result.failure_kind
    assert content[result.claims[0].spans[0].start:result.claims[0].spans[0].end] == fact


def test_paraphrased_projection_alone_withholds_its_source_instead_of_disclosing_it(monkeypatch):
    content = "Earlier note. " * 7 + "Saffron launch uses port 7421." + " More deployment notes." * 300
    engine = _engine_with(content)
    retrieve = engine.retrieve

    def projection_only(*args, **kwargs):
        result = retrieve(*args, **kwargs)
        hit = result.hits[0]
        return replace(result, hits=[replace(
            hit, id="synthetic-relation", kind="relation", text="Saffron launch port 7421",
            provenance=[hit.id], metadata={"source_evidence_cids": [hit.id]},
        )])

    monkeypatch.setattr(engine, "retrieve", projection_only)

    class Reader:
        def read(self, payload):
            pytest.fail("An unsupported paraphrase reached the answer reader")

    result = _orchestrator(engine).answer(_request(), Reader())
    assert result.abstained
    assert result.failure_kind != "assembly_error"


@pytest.mark.parametrize("offset", [0, 420])
def test_literal_spending_uses_only_supporting_source_text_at_the_original_offsets(offset):
    question = "How much did I spend on microscope?"
    before = "Assistant: I bought a microscope for $880.\nUser: Earlier note. "
    fact = "I bought a microscope for $90."
    content = before + fact + " I ordered a toy for $22.\nAssistant: Your total was $112."
    prefix = len(before) - len("Earlier note. ")
    rows = [
        {"actor": "user", "cid": f"other-{i}", "content": "The weather was excellent."}
        for i in range(3)
    ]
    rows.append({
        "cid": "source", "actor": "user", "content": content, "content_start": offset,
        "speaker_spans": (("assistant", offset + 11, offset + prefix),
                          ("user", offset + prefix, offset + content.rindex("\n"))),
    })
    answer = adaptive_synthesize(question, rows, disposition={"literalism": 0.9})
    assert answer["answer"] == fact and answer["cited_cids"] == ["source"]
    [claim] = answer["claims"]
    [span] = claim["spans"]
    assert span == {"cid": "source", "quote": fact, "start": offset + len(before),
                    "end": offset + len(before + fact), "slice_sha256": hashlib.sha256(fact.encode()).hexdigest()}


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("lead", ["", "I looked at the listing. "])
def test_repeated_quote_selects_the_user_occurrence_including_on_reader_replay(fallback, lead):
    fact = "I bought a microscope for $240."
    source = f"Assistant: {fact}\nUser: {lead}{fact}"
    engine = _engine_with(source)

    class Decomposer:
        def decompose(self, payload):
            return {"queries": ["microscope"]}

    request = _request("How much did I spend on microscope?")
    orchestrator = GroundedAnswerOrchestrator(engine, Decomposer(), limits=AnswerLimits(max_hops=1))
    answer = orchestrator.answer(request, _UnresolvedReader() if fallback else None, adaptive_synthesis=fallback)
    assert not answer.abstained
    [claim] = answer.claims
    [span] = claim.spans
    assert span.start == source.rindex(fact) and fact == source[span.start:span.end]
    assert claim.text == source[span.start:span.end]


def test_window_speaker_and_position_survive_ordinary_evidence_objects():
    from types import SimpleNamespace

    text = "I paid $8 for tea."
    evidence = SimpleNamespace(actor="user", cid="c", content=text, content_start=45,
                               speaker_spans=(("assistant", 45, 45 + len(text)),))
    assert adaptive_synthesize("How much did I spend on tea?", [evidence])["abstained"]
    evidence.speaker_spans = (("user", 45, 45 + len(text)),)
    [claim] = adaptive_synthesize("How much did I spend on tea?", [evidence])["claims"]
    assert claim["spans"][0]["start"] == 45


@pytest.mark.parametrize("start, spans", [
    (True, (("user", 1, 10),)), ("12", ()), (-1, None), (5, None), (0, 7), (0, (None,)),
    (0, (("user", False, 18),)), (0, (("user", 0),)), (0, (([], 0, 18),)),
    (0, (("assistant", 0, 18), ("user", 0, 18))),
])
def test_invalid_or_conflicting_spans_cannot_supply_a_spending_answer(start, spans):
    row = {"actor": "user", "content": "I paid $8 for tea.", "cid": "bad",
           "content_start": start, "speaker_spans": spans}
    result = adaptive_synthesize("How much did I spend on tea?", [row])
    assert result["abstained"] and not result["claims"] and result["cited_cids"] == []


def test_transcript_events_keep_unique_positions_and_never_borrow_another_speakers_date():
    content = "Assistant: On 1998-03-04 I was out.\nUser: I paid $8 for tea.\nUser: I paid $5 for cake."
    row = {"cid": "thread", "actor": "user", "content": content, "created_at": "2026-02-03T00:00:00Z"}
    entries = EventLedger().extract_from_evidence([row])
    assert len({e.entry_id for e in entries}) == len(entries) == 2
    assert all(e.session_date == e.event_date == "2026-02-03" for e in entries)
    for entry in entries:
        assert content.startswith(entry.quote_span, entry.quote_start)
    del row["created_at"]
    undated = EventLedger().extract_from_evidence([row])
    assert [e.event_date for e in undated] == ["", ""]


def test_adaptive_support_does_not_stop_at_the_first_three_sources():
    sources = [
        {"actor": "user", "cid": str(cost), "content": f"I paid ${cost} for tea."}
        for cost in range(1, 6)
    ]
    result = adaptive_synthesize("How much did I spend on tea?", sources, disposition={"literalism": 1})
    assert result["answer"] == " ".join(row["content"] for row in sources)
    assert result["count"] == 5 and result["cited_cids"] == ["1", "2", "3", "4", "5"]

@pytest.mark.parametrize("mutation", [{"start": 2}, {"end": 4}, {"slice_sha256": "0" * 64}, {"quote": "wrong"}])
def test_damaged_internal_support_cannot_return_a_partial_answer(monkeypatch, mutation):
    import mnemosyne.answering as answering

    def damaged(*args, **kwargs):
        result = adaptive_synthesize(*args, **kwargs)
        result["claims"][-1]["spans"][-1].update(mutation)
        return result

    engine = _engine_with("Saffron launch uses port 7421.")
    seed_evidence(engine, "synthetic", "invented", "Saffron launch moved to port 8421.")
    reader = _orchestrator(engine)
    assert len(reader.answer(_request()).claims) == 2
    monkeypatch.setattr(answering, "adaptive_synthesize", damaged)
    answer = reader.answer(_request())
    assert answer.abstained and not answer.claims


def test_multiple_purchases_in_one_sentence_share_the_complete_support():
    fact = "I paid $4 for green tea and $6 for black tea."
    text = f"☕ The cups were empty. {fact} I also spent $20 on cake."
    result = adaptive_synthesize("How much did I spend on tea?", [{"cid": "c", "actor": "user", "content": text}])
    [claim] = result["claims"]
    assert claim["derivation"]["set_aggregation"]["strict_sum"] == 10
    [span] = claim["spans"]
    assert text[span["start"]:span["end"]] == span["quote"] == fact


_TITLE_QUESTION = "How many engineers do I lead in my new role as Software Engineer Manager?"
_ATTRIBUTION = "I paid $55 for tea. I was just promoted to Senior Tech Lead."


def _check_user_attribution(row, mine):
    from mnemosyne.premise_verifier import PremiseConsistencyVerifier

    result = adaptive_synthesize("How much did I spend on tea?", [row])
    conflict = PremiseConsistencyVerifier().verify(_TITLE_QUESTION, evidence_rows=[row])
    assert conflict.abstention_recommended is mine
    assert result["abstained"] is not mine
    assert result["cited_cids"] == (["turn"] if mine else [])
    if mine:
        assert "$55.00" in result["answer"] and "Senior Tech Lead" in conflict.clean_abstention_text


@pytest.mark.parametrize("label", [
    "Assistant", "   Assistant", "Assistant ", "AI", "System", "Tool", "Developer", "\tTOOL ",
    "User", "  HUMAN ",
])
def test_transcript_roles_share_exact_boundaries_for_premises_and_spending(label):
    row = {"actor": "user", "cid": "turn", "content": f"User: hello\n{label}: {_ATTRIBUTION}"}
    _check_user_attribution(row, label.strip().lower() in {"human", "user"})


@pytest.mark.parametrize("role", ["user", "assistant", "tool"])
def test_a_window_inherits_its_author_from_the_original_transcript(role):
    row = {"actor": "user", "cid": "turn", "content": _ATTRIBUTION, "content_start": 187,
           "speaker_spans": ((role, 187, 187 + len(_ATTRIBUTION)),)}
    _check_user_attribution(row, role == "user")


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_legacy_role_is_used_in_the_absence_of_an_actor(role):
    from types import SimpleNamespace

    content = _ATTRIBUTION if role == "user" else "User: " + _ATTRIBUTION
    for row in [{"role": role, "cid": "turn", "content": content},
                SimpleNamespace(role=role, cid="turn", content=content)]:
        _check_user_attribution(row, role == "user")


def test_canonical_user_prefix_survives_a_following_assistant_turn():
    text = _ATTRIBUTION + "\nAssistant: I paid $800 for tea."
    _check_user_attribution({"cid": "turn", "actor": "user", "content": text}, True)
    _check_user_attribution({"cid": "turn", "content": text}, False)


def test_an_empty_user_turn_never_owns_the_next_role():
    for separator in ("\n", "\r\n"):
        row = {"actor": "user", "cid": "turn", "content": f"User:{separator} Assistant: {_ATTRIBUTION}"}
        _check_user_attribution(row, False)


def test_invalid_stored_vector_uses_the_maintained_embedding_without_aliasing():
    from mnemosyne.answering import _stored_item_embedding

    saved = [0., 1.]
    for value in (1 << 1800, float("nan"), True, "1"):
        row = {"embedding": (value, 0.), "maintenance": {"embedding": saved}}
        chosen = _stored_item_embedding(None, "t", "main", "observation", "item", row)
        assert chosen == saved and chosen is not saved
