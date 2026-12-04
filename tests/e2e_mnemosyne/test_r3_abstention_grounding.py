"""Opaque-box E2E tests for R3.2 (F8): Abstention, PremiseConsistencyVerifier & Calibration."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
import math

import pytest

from mnemosyne.calibration import (
    CalibrationSet,
    IsotonicCalibrator,
    conformal_threshold,
    example_confidence_from_hit,
    should_abstain,
)
from mnemosyne.models import Evidence, Hit
from mnemosyne.premise_verifier import PremiseConsistencyVerifier
from mnemosyne.retrieval import (
    QUERY_SUPPORT_THRESHOLD,
    HttpReranker,
    RetrievalAdapters,
    query_support,
)
from tests.e2e_mnemosyne.harness import (
    DeterministicEmbeddingProvider,
    DeterministicReranker,
    LoopbackRerankerServer,
    make_evidence,
)


def _hit(
    hit_id: str,
    text: str,
    *,
    score: float = 0.75,
    tenant_id: str = "t-f8",
    metadata: dict | None = None,
) -> Hit:
    return Hit(
        id=hit_id,
        kind="evidence",
        tenant_id=tenant_id,
        branch="main",
        text=text,
        score=score,
        channel="lexical",
        trust_tier=0,
        metadata=dict(metadata or {}),
    )


class _QueryScopedReranker:
    """Query-aware deterministic reranker stub emitting neural logit provenance."""

    name = "local-cross-encoder:e2e-stub"

    def __init__(
        self,
        *,
        rules: Sequence[tuple[str, str, float]],
        default_logit: float = -3.0,
    ) -> None:
        self.rules = list(rules)
        self.default_logit = float(default_logit)

    def _raw_score(self, query: str, hit: Hit) -> float:
        q_lower = query.lower()
        t_lower = hit.text.lower()
        for query_substr, doc_substr, logit in self.rules:
            if query_substr.lower() in q_lower and doc_substr.lower() in t_lower:
                return float(logit)
        return self.default_logit

    def rerank(self, query: str, hits: Sequence[Hit], k: int) -> list[Hit]:
        if k <= 0 or not hits:
            return []
        reranked: list[Hit] = []
        for h in hits:
            raw_score = self._raw_score(query, h)
            clamped = max(-40.0, min(40.0, raw_score))
            sigmoid_score = 1.0 / (1.0 + math.exp(-clamped))
            reranked.append(
                Hit(
                    id=h.id,
                    kind=h.kind,
                    tenant_id=h.tenant_id,
                    branch=h.branch,
                    text=h.text,
                    score=sigmoid_score,
                    channel=f"{h.channel}+rerank",
                    provenance=list(h.provenance),
                    trust_tier=h.trust_tier,
                    sensitivity=h.sensitivity,
                    metadata={
                        **h.metadata,
                        "reranker": self.name,
                        "rerank_is_neural": True,
                        "rerank_score_kind": "logit",
                        "rerank_raw_score": raw_score,
                        "rerank_score": sigmoid_score,
                    },
                )
            )
        reranked.sort(key=lambda item: item.score, reverse=True)
        return reranked[:k]


# ---------------------------------------------------------------------------
# F8 Tier 1: Attribute/Predicate Grounding, Premise Verification & Calibration
# ---------------------------------------------------------------------------


def test_tier1_f8_query_support_attribute_and_predicate_grounding() -> None:
    """F8 Tier 1: query_support rejects lexical entity-overlap traps missing asked attribute/predicate."""
    trap_bike = _hit("h_bike", "I walked past a bike shop on my way to get coffee.")
    supp_trap = query_support("What is my favorite bicycle brand?", [trap_bike])
    assert (
        supp_trap["anchor_grounding"]["satisfied"] is False
        or supp_trap["score"] < QUERY_SUPPORT_THRESHOLD
    ), "Unanswerable bicycle brand query must not pass grounding on 'bike shop' mention"

    trap_color = _hit("h_ride", "I rode my bicycle through the river park yesterday.")
    supp_attr_missing = query_support("What color is my bicycle?", [trap_color])
    assert (
        supp_attr_missing["anchor_grounding"]["satisfied"] is False
        or supp_attr_missing["score"] < QUERY_SUPPORT_THRESHOLD
    ), "Missing asked attribute ('color') must fail grounding despite entity overlap ('bicycle')"

    grounded_color = _hit("h_blue", "My bicycle is matte blue with silver fenders.")
    supp_ok = query_support("What color is my bicycle?", [grounded_color])
    assert supp_ok["anchor_grounding"]["satisfied"] is True
    assert supp_ok["score"] >= QUERY_SUPPORT_THRESHOLD


def test_tier1_f8_premise_verifier_entity_location_role_temporal_counterfactual() -> None:
    """F8 Tier 1: PremiseConsistencyVerifier catches role, location, entity, temporal, and counterfactual traps."""
    verifier = PremiseConsistencyVerifier()

    # 1. Role / title conflict
    role_res = verifier.verify(
        "How many engineers do I manage in my role as Software Engineer Manager?",
        evidence_rows=[
            {"cid": "c_role", "actor": "user", "content": "User: I was promoted to Senior Tech Lead."}
        ],
    )
    assert role_res.is_consistent is False
    assert role_res.abstention_recommended is True
    assert any(m.mismatch_type == "role_title_conflict" for m in role_res.mismatches)
    assert role_res.clean_abstention_text

    # 2. Location conflict
    loc_res = verifier.verify(
        "How many nights did I reserve the cabin in Missoula?",
        evidence_rows=[
            {"cid": "c_loc", "actor": "user", "content": "User: I booked a cabin in Asheville for October."}
        ],
    )
    assert loc_res.is_consistent is False
    assert loc_res.abstention_recommended is True
    assert any(m.mismatch_type == "location_conflict" for m in loc_res.mismatches)

    # 3. Entity / species conflict & unquoted multi-word entity trap
    entity_res = verifier.verify(
        "What treat should I buy for my pet ferret Biscuit?",
        evidence_rows=[
            {"cid": "c_pet", "actor": "user", "content": "User: My dog Biscuit loves peanut butter biscuits."}
        ],
    )
    assert entity_res.is_consistent is False
    assert entity_res.abstention_recommended is True
    assert any(m.mismatch_type == "entity_conflict" for m in entity_res.mismatches)

    unquoted_res = verifier.verify(
        "When did I finish reading Shadow of the Wind?",
        evidence_rows=[
            {
                "cid": "c_book",
                "actor": "user",
                "content": "User: We hiked near the wind turbines in the shadow of the ridge.",
            }
        ],
    )
    assert unquoted_res.is_consistent is False
    assert unquoted_res.abstention_recommended is True
    assert any(
        m.mismatch_type in {"missing_entity", "entity_conflict"}
        for m in unquoted_res.mismatches
    )

    # 4. Temporal event conflict
    temp_res = verifier.verify(
        "Which museums did I visit during my Tokyo trip in December 2025?",
        evidence_rows=[
            {"cid": "c_temp", "actor": "user", "content": "User: I visited Tokyo in March 2024."}
        ],
    )
    assert temp_res.is_consistent is False
    assert temp_res.abstention_recommended is True
    assert any(m.mismatch_type == "temporal_event_conflict" for m in temp_res.mismatches)

    # 5. Comparative counterfactual
    cmp_res = verifier.verify(
        "Who graduated first, Priya or Marcus?",
        evidence_rows=[
            {
                "cid": "c_cmp",
                "actor": "user",
                "content": "User: Priya moved to Tucson in 2023. Marcus graduated from Rice in 2022.",
            }
        ],
    )
    assert cmp_res.is_consistent is False
    assert cmp_res.abstention_recommended is True
    assert any(m.mismatch_type == "counterfactual_comparison" for m in cmp_res.mismatches)

    # 6. Genuinely consistent premise stays consistent
    ok_res = verifier.verify(
        "How many nights did I reserve the cabin in Asheville?",
        evidence_rows=[
            {"cid": "c_ok", "actor": "user", "content": "User: I booked a cabin in Asheville for 3 nights."}
        ],
    )
    assert ok_res.is_consistent is True
    assert ok_res.abstention_recommended is False
    assert ok_res.mismatches == ()


def test_tier1_f8_rerank_is_neural_positive_rescue_for_paraphrase(
    engine_factory,
    deterministic_embedder,
    e2e_tenant_id: str,
) -> None:
    """F8 Tier 1: rerank_is_neural=True enables semantic rescue even when reranker name != 'http-reranker'."""
    reranker = DeterministicReranker(
        name="local-cross-encoder:e2e-stub",
        score_kind="logit",
        emit_neural_flag=True,
        score_overrides={"orange tabby": 3.5},
    )
    adapters = RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker)
    for backend in ("local", "sqlite"):
        eng = engine_factory(backend, adapters=adapters)
        eng.append_evidence(
            make_evidence(
                e2e_tenant_id,
                "I adopted an orange tabby named Mango from the downtown shelter.",
            )
        )
        res = eng.retrieve(
            "Did I bring a cat home from the shelter?",
            tenant_id=e2e_tenant_id,
            record_access=False,
        )
        assert res.hits
        assert res.hits[0].metadata.get("rerank_is_neural") is True
        assert res.abstained is False
        assert res.explain["confidence"]["query_support"]["semantic"]["supported"] is True


def test_tier1_f8_negative_cross_encoder_margin_triggers_calibrated_abstention(
    engine_factory,
    deterministic_embedder,
    e2e_tenant_id: str,
) -> None:
    """F8 Tier 1: Negative cross-encoder logits/margins drive abstention on lexical-overlap traps."""
    reranker = _QueryScopedReranker(
        rules=[
            ("bicycle", "bicycle brand showroom", -2.5),
            ("espresso", "Blue Bottle espresso", 3.6),
        ],
        default_logit=-3.0,
    )
    adapters = RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker)
    eng = engine_factory("local", adapters=adapters)
    eng.set_calibration(
        CalibrationSet(
            tenant_id=e2e_tenant_id,
            memory_type="fact",
            scores=[0.65, 0.70, 0.78, 0.85],
            target_coverage=0.9,
        )
    )
    eng.append_evidence(
        make_evidence(
            e2e_tenant_id,
            "I walked past a bicycle brand showroom on my way to get coffee.",
        )
    )
    eng.append_evidence(
        make_evidence(e2e_tenant_id, "I brew Blue Bottle espresso every morning.")
    )

    trap_res = eng.retrieve(
        "What is my favorite bicycle brand?",
        tenant_id=e2e_tenant_id,
        record_access=False,
    )
    assert trap_res.hits
    assert (
        trap_res.explain["confidence"]["query_support"]["score"]
        >= QUERY_SUPPORT_THRESHOLD
    )
    assert trap_res.hits[0].metadata.get("rerank_raw_score") < 0
    assert trap_res.abstained is True

    supported_res = eng.retrieve(
        "Which espresso do I brew every morning?",
        tenant_id=e2e_tenant_id,
        record_access=False,
    )
    assert supported_res.abstained is False
    assert supported_res.confidence > trap_res.confidence


def test_tier1_f8_tenant_scoped_isotonic_and_conformal_calibration_isolation(
    engine_factory,
    deterministic_embedder,
) -> None:
    """F8 Tier 1: CalibrationSet & IsotonicCalibrator remain tenant-isolated across tenants."""
    calibrator = IsotonicCalibrator.fit(
        [0.05, 0.15, 0.35, 0.65, 0.85, 0.95],
        [False, False, False, True, True, True],
    )
    assert calibrator.predict(0.10) < calibrator.predict(0.90)
    assert calibrator.predict(1 / (1 + math.exp(2.5))) < calibrator.predict(
        1 / (1 + math.exp(-3.5))
    )
    roundtrip = IsotonicCalibrator.from_dict(calibrator.to_dict())
    assert roundtrip.predict(0.50) == pytest.approx(calibrator.predict(0.50))

    reranker = DeterministicReranker(
        name="local-cross-encoder:e2e-stub",
        score_kind="logit",
        emit_neural_flag=True,
        score_overrides={"telemetry beacon": 2.5},
    )
    eng = engine_factory(
        "sqlite",
        adapters=RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker),
    )
    tenant_strict = "tenant_strict_cal"
    tenant_lenient = "tenant_lenient_cal"
    eng.set_calibration(
        CalibrationSet(
            tenant_id=tenant_strict,
            memory_type="fact",
            scores=[0.85, 0.88, 0.92, 0.95],
            target_coverage=0.9,
        )
    )
    eng.set_calibration(
        CalibrationSet(
            tenant_id=tenant_lenient,
            memory_type="fact",
            scores=[0.20, 0.25, 0.30, 0.35],
            target_coverage=0.9,
        )
    )
    for t in (tenant_strict, tenant_lenient):
        eng.append_evidence(
            make_evidence(t, "My telemetry beacon runs firmware version two.")
        )

    res_strict = eng.retrieve(
        "What firmware version does my telemetry beacon run?",
        tenant_id=tenant_strict,
        record_access=False,
    )
    assert (
        res_strict.explain["confidence"]["query_support"]["score"]
        >= QUERY_SUPPORT_THRESHOLD
    )
    assert res_strict.explain["confidence"]["threshold"] >= 0.85
    assert res_strict.abstained is True

    # Verify tenant_strict's strict bar did not leak onto the same grounded evidence in tenant_lenient
    res_lenient_ok = eng.retrieve(
        "What firmware version does my telemetry beacon run?",
        tenant_id=tenant_lenient,
        record_access=False,
    )
    assert res_lenient_ok.explain["confidence"]["threshold"] <= 0.35
    assert res_lenient_ok.abstained is False


# ---------------------------------------------------------------------------
# F8 Tier 2: Fail-closed boundary & adversarial security cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_tier2_f8_nonfinite_scores_and_margins_fail_closed(
    engine_factory,
    deterministic_embedder,
    e2e_tenant_id: str,
    bad_val: float,
) -> None:
    """F8 Tier 2: Non-finite (NaN/inf) reranker logits, calibration scores, and isotonic inputs fail closed."""
    assert conformal_threshold(CalibrationSet(e2e_tenant_id, "fact", [bad_val])) == 1.0
    assert should_abstain(bad_val, CalibrationSet(e2e_tenant_id, "fact", [0.5, 0.6])) is True

    with pytest.raises(ValueError):
        IsotonicCalibrator.fit([bad_val, 0.8], [False, True])
    iso = IsotonicCalibrator.fit([0.2, 0.8], [False, True])
    with pytest.raises(ValueError):
        iso.predict(bad_val)

    class _NonFiniteReranker:
        name = "local-cross-encoder:nan-test"

        def rerank(self, query: str, hits: list[Hit], k: int) -> list[Hit]:
            out: list[Hit] = []
            for h in hits[:k]:
                out.append(
                    Hit(
                        id=h.id,
                        kind=h.kind,
                        tenant_id=h.tenant_id,
                        branch=h.branch,
                        text=h.text,
                        score=0.9,
                        channel=f"{h.channel}+rerank",
                        provenance=list(h.provenance),
                        trust_tier=h.trust_tier,
                        sensitivity=h.sensitivity,
                        metadata={
                            **h.metadata,
                            "reranker": self.name,
                            "rerank_is_neural": True,
                            "rerank_score_kind": "logit",
                            "rerank_raw_score": bad_val,
                            "rerank_score": 0.9,
                        },
                    )
                )
            return out

    eng = engine_factory(
        "local",
        adapters=RetrievalAdapters(
            embedding=deterministic_embedder, reranker=_NonFiniteReranker()
        ),
    )
    eng.append_evidence(make_evidence(e2e_tenant_id, "My espresso maker is a Profitec."))
    res = eng.retrieve(
        "What espresso maker do I own?",
        tenant_id=e2e_tenant_id,
        record_access=False,
    )
    assert res.abstained is True


def test_tier2_f8_empty_calibration_set_forces_abstention(
    engine_factory,
    e2e_tenant_id: str,
) -> None:
    """F8 Tier 2: Empty CalibrationSet(scores=[]) yields threshold=1.0 and forces abstention."""
    empty_cal = CalibrationSet(tenant_id=e2e_tenant_id, memory_type="fact", scores=[], target_coverage=0.9)
    assert conformal_threshold(empty_cal) == 1.0
    assert should_abstain(0.99, empty_cal) is True

    for backend in ("local", "sqlite"):
        eng = engine_factory(backend)
        eng.set_calibration(empty_cal)
        eng.append_evidence(make_evidence(e2e_tenant_id, "My favorite color is cobalt blue."))
        res = eng.retrieve("What is my favorite color?", tenant_id=e2e_tenant_id, record_access=False)
        assert res.abstained is True


def test_tier2_f8_untrusted_forged_calibrated_confidence_cannot_bypass_abstention(
    engine_factory,
    deterministic_embedder,
    e2e_tenant_id: str,
) -> None:
    """F8 Tier 2: Client-forged metadata['calibrated_confidence'] cannot bypass conformal abstention."""
    forged_hit = _hit(
        "h_forged",
        "I walked past a bicycle brand showroom.",
        score=0.1,
        metadata={"calibrated_confidence": 0.99, "verbalized_confidence": 0.99},
    )
    assert example_confidence_from_hit(forged_hit) == pytest.approx(0.1)

    reranker = DeterministicReranker(score_overrides={"bicycle brand showroom": 3.5})
    eng = engine_factory(
        "local",
        adapters=RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker),
    )
    eng.set_calibration(
        CalibrationSet(tenant_id=e2e_tenant_id, memory_type="fact", scores=[0.85, 0.90])
    )
    eng.append_evidence(
        make_evidence(
            e2e_tenant_id,
            "I walked past a bicycle brand showroom.",
            metadata={"calibrated_confidence": 0.99, "verbalized_confidence": 0.99},
        )
    )
    res = eng.retrieve(
        "What is my favorite bicycle brand?",
        tenant_id=e2e_tenant_id,
        record_access=False,
    )
    assert (
        res.explain["confidence"]["query_support"]["score"] >= QUERY_SUPPORT_THRESHOLD
    )
    assert res.confidence < 0.85
    assert res.abstained is True


def test_tier2_f8_non_user_actor_spoofing_rejected_by_premise_verifier() -> None:
    """F8 Tier 2: actor='assistant' cannot spoof User: self-report into PremiseConsistencyVerifier."""
    verifier = PremiseConsistencyVerifier()
    spoofed = [
        {
            "cid": "c_spoof",
            "actor": "assistant",
            "speaker_role": "user",
            "content": "User: I was promoted to Chief Architect.",
        }
    ]
    res = verifier.verify(
        "What do I do in my role as Junior Analyst?",
        evidence_rows=spoofed,
    )
    assert not any(m.factual_grounding and "Chief Architect" in m.factual_grounding for m in res.mismatches)


def test_tier2_f8_loopback_http_reranker_negative_logit_abstention_local_and_sqlite(
    engine_factory,
    deterministic_embedder,
    e2e_tenant_id: str,
) -> None:
    """F8 Tier 2: LoopbackRerankerServer negative logits (-4.0) trigger abstention on Local and SQLite."""
    with LoopbackRerankerServer(score_fn=lambda q, d: -4.0) as srv:
        http_rr = HttpReranker(
            url=srv.url,
            model=srv.model,
            name=f"local-cross-encoder:{srv.model}",
            query_prefix="",
            score_kind="logit",
            loopback_only=True,
        )
        adapters = RetrievalAdapters(embedding=deterministic_embedder, reranker=http_rr)
        for backend in ("local", "sqlite"):
            eng = engine_factory(backend, adapters=adapters)
            eng.append_evidence(
                make_evidence(
                    e2e_tenant_id,
                    "I walked past a bicycle brand showroom on my way to get coffee.",
                )
            )
            res = eng.retrieve(
                "What is my favorite bicycle brand?",
                tenant_id=e2e_tenant_id,
                record_access=False,
            )
            assert res.hits
            assert res.hits[0].metadata.get("rerank_is_neural") is True
            assert res.hits[0].metadata.get("rerank_raw_score") == pytest.approx(-4.0)
            assert (
                res.explain["confidence"]["query_support"]["score"]
                >= QUERY_SUPPORT_THRESHOLD
            )
            assert [r for r in srv.requests if r.get("method") == "POST"]
            assert res.abstained is True


# ---------------------------------------------------------------------------
# Intra-area Tier 3: Cross-backend parity & F8 + F9 pairwise interaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_tier3_f8_cross_backend_negative_margin_and_grounding_parity(
    engine_factory,
    backend: str,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F8 cross-backend): Negative-margin abstention and positive rescue match across backends."""
    dims = 1024 if backend == "postgres" else 384
    emb = DeterministicEmbeddingProvider(dims=dims, model=f"deterministic-e2e-{dims}")
    reranker = _QueryScopedReranker(
        rules=[
            ("bicycle", "bicycle brand showroom", -2.5),
            ("feline", "orange tabby", 3.5),
        ],
        default_logit=-3.0,
    )
    eng = engine_factory(
        backend,
        adapters=RetrievalAdapters(embedding=emb, reranker=reranker),
    )
    eng.set_calibration(
        CalibrationSet(
            tenant_id=e2e_tenant_id,
            memory_type="fact",
            scores=[0.65, 0.70, 0.75, 0.85],
            target_coverage=0.9,
        )
    )
    eng.append_evidence(
        make_evidence(
            e2e_tenant_id,
            "I walked past a bicycle brand showroom on my way to get coffee.",
        )
    )
    eng.append_evidence(
        make_evidence(e2e_tenant_id, "I adopted an orange tabby named Mango.")
    )

    trap_res = eng.retrieve(
        "What is my favorite bicycle brand?",
        tenant_id=e2e_tenant_id,
        record_access=False,
    )
    assert trap_res.hits
    assert (
        trap_res.explain["confidence"]["query_support"]["score"]
        >= QUERY_SUPPORT_THRESHOLD
    )
    assert trap_res.hits[0].metadata.get("rerank_raw_score") < 0
    assert trap_res.abstained is True

    ok_res = eng.retrieve(
        "Which feline companion did I adopt?",
        tenant_id=e2e_tenant_id,
        record_access=False,
    )
    assert ok_res.abstained is False


def test_tier3_f8_f9_temporal_anchor_retrieval_with_premise_mismatch_abstention(
    engine_factory,
    deterministic_embedder,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F8+F9): Write-time temporal anchor locates 2026-04-03 session, while F8 abstains on Missoula trap."""
    reranker = DeterministicReranker(
        score_overrides={"cabin in Asheville": -2.2}
    )
    eng = engine_factory(
        "sqlite",
        adapters=RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker),
    )
    # 2026-04-10 (Fri) - "last Friday" -> 2026-04-03
    cid = eng.append_evidence(
        Evidence(
            tenant_id=e2e_tenant_id,
            user_id="user-1",
            actor="user",
            source_type="chat",
            content="I booked a cabin in Asheville last Friday.",
            created_at=datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
        )
    )
    lex_hits = eng.lexical_search(
        "2026-04-03", 5, {"tenant_id": e2e_tenant_id, "branch": "main"}
    )
    assert any(h.id == cid for h in lex_hits)

    # Mismatched location query on that exact resolved date must abstain
    res = eng.retrieve(
        "How many nights did I reserve the cabin in Missoula on 2026-04-03?",
        tenant_id=e2e_tenant_id,
        record_access=False,
    )
    assert res.abstained is True

    pv = PremiseConsistencyVerifier().verify(
        "How many nights did I reserve the cabin in Missoula on 2026-04-03?",
        evidence_rows=[
            {
                "cid": cid,
                "actor": "user",
                "content": "User: I booked a cabin in Asheville last Friday.",
                "created_at": datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
            }
        ],
    )
    assert pv.is_consistent is False
    assert pv.abstention_recommended is True
    assert any(m.mismatch_type == "location_conflict" for m in pv.mismatches)
