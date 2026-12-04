"""Unit, routing, redaction, M2-compatibility, and cross-engine parity tests for R3.3 write-time temporal anchors."""

from __future__ import annotations

import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from mnemosyne import _temporal_anchors as ta
from mnemosyne import compiler_context as cc
from mnemosyne.compiler_context import (
    annotate_hit_temporal_epistemic,
    compile_retrieved_context,
)
from mnemosyne.context_composer import compose_context
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, Hit, Preference
from mnemosyne.pipeline import _filter_aux_hits_for_window, _hit_window_bounds
from mnemosyne.postgres_engine import PostgresEngine
from mnemosyne.retrieval import (
    QUERY_SUPPORT_THRESHOLD,
    HashingEmbeddingProvider,
    Reranker,
    RetrievalAdapters,
    TimeWindow,
    query_support,
    query_time_window,
)
from mnemosyne.sqlite_engine import SqliteEngine


class _StaticScoreReranker(Reranker):
    name = "static-neural-reranker"

    def __init__(self, overrides: dict[str, float] | None = None) -> None:
        self._overrides = dict(overrides or {})

    def rerank(
        self, query: str, hits: list[Hit], k: int = 5
    ) -> list[Hit]:
        out: list[Hit] = []
        for hit in hits:
            raw = 0.0
            for needle, val in self._overrides.items():
                if needle.lower() in hit.text.lower():
                    raw = val
                    break
            meta = {
                **hit.metadata,
                "rerank_is_neural": True,
                "rerank_score_kind": "logit",
                "rerank_raw_score": raw,
                "rerank_score": raw,
            }
            out.append(replace(hit, score=max(raw, 0.0) + 0.01, metadata=meta))
        return out[:k]


def _make_engine(backend: str, tmp_path: Path, adapters: RetrievalAdapters | None = None) -> Any:
    if backend == "local":
        return LocalMemoryEngine(adapters=adapters)
    if backend == "sqlite":
        return SqliteEngine(tmp_path / f"mem_{uuid4().hex[:8]}", adapters=adapters)
    if backend == "postgres":
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        if adapters is None:
            adapters = RetrievalAdapters(
                embedding=HashingEmbeddingProvider(dims=1024),
            )
        return PostgresEngine(dsn, adapters=adapters)
    raise ValueError(backend)


def _backends_with_optional_pg() -> list[str]:
    backends = ["local", "sqlite"]
    if os.environ.get("MNEMOSYNE_POSTGRES_DSN"):
        backends.append("postgres")
    return backends


# ---------------------------------------------------------------------------
# 1. Pure temporal anchor extraction, formatting & re-export compatibility
# ---------------------------------------------------------------------------


def test_compiler_context_reexports_all_temporal_symbols() -> None:
    expected = (
        "ResolvedTemporalAnchor",
        "resolve_inline_temporal_expressions",
        "_shift_months",
        "_parse_num_word",
        "_format_date_with_wd",
        "_snippet_around",
        "_YESTERDAY_TOMORROW_RE",
        "_REL_AGO_RE",
        "_REL_AHEAD_RE",
        "_LAST_NEXT_WEEKDAY_RE",
        "_ON_WEEKDAY_RE",
        "_MONTH_NAME_DATE_RE",
        "_ISO_OR_SLASH_DATE_RE",
    )
    for name in expected:
        assert getattr(cc, name) is getattr(ta, name)


def test_extract_write_time_temporal_anchors_variants_and_boundaries() -> None:
    wed = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)
    assert ta.extract_write_time_temporal_anchors("Yesterday I deployed.", created_at=wed) == ["2026-05-12"]
    assert ta.extract_write_time_temporal_anchors("Day before yesterday we met.", created_at=wed) == ["2026-05-11"]
    assert ta.extract_write_time_temporal_anchors("The day before yesterday we met.", created_at=wed) == ["2026-05-11"]
    assert ta.extract_write_time_temporal_anchors("Day after tomorrow is Friday.", created_at=wed) == ["2026-05-15"]
    assert ta.extract_write_time_temporal_anchors("The day after tomorrow is Friday.", created_at=wed) == ["2026-05-15"]
    assert ta.extract_write_time_temporal_anchors("Met Dr. Patel last Friday.", created_at=wed) == ["2026-05-08"]
    assert ta.extract_write_time_temporal_anchors("Review is next Monday.", created_at=wed) == ["2026-05-18"]
    assert ta.extract_write_time_temporal_anchors("Trip in two weeks.", created_at=wed) == ["2026-05-27"]

    # Leap-year & month-end clamping
    assert ta.extract_write_time_temporal_anchors(
        "Renewed one month ago.", created_at=datetime(2026, 3, 31, 10, 0, tzinfo=UTC)
    ) == ["2026-02-28"]
    assert ta.extract_write_time_temporal_anchors(
        "Renewed one month ago.", created_at=datetime(2024, 3, 31, 10, 0, tzinfo=UTC)
    ) == ["2024-02-29"]
    assert ta.extract_write_time_temporal_anchors(
        "Visited Zurich a year ago.", created_at=datetime(2024, 2, 29, 10, 0, tzinfo=UTC)
    ) == ["2023-02-28"]

    # Negation, >3650 days, ambiguous slash date, empty, >12KB truncation
    assert ta.extract_write_time_temporal_anchors("I did not deploy yesterday.", created_at=wed) == []
    assert ta.extract_write_time_temporal_anchors("I never went two weeks ago.", created_at=wed) == []
    assert ta.extract_write_time_temporal_anchors("4000 days ago I started.", created_at=wed) == []
    assert ta.extract_write_time_temporal_anchors("A long time ago.", created_at=wed) == []
    assert ta.extract_write_time_temporal_anchors("Logged on 04/05/2026.", created_at=wed) == []
    assert ta.extract_write_time_temporal_anchors("", created_at=wed) == []

    big = "Renewed visa a week ago. " + ("padding sentence. " * 900)
    assert len(big) > 12000
    assert ta.extract_write_time_temporal_anchors(
        big, created_at=datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    ) == ["2026-05-01"]


def test_format_and_lexical_index_text_preserves_verbatim_hit_text() -> None:
    formatted = ta.format_temporal_anchor_index_text(["2026-03-14", "2026-03-14", "invalid"])
    assert formatted == "2026-03-14 2026 03 14 March 2026"

    plain_hit = Hit(
        id="c1",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="I renewed my passport four weeks ago.",
        score=0.0,
        channel="candidate",
        metadata={"temporal_anchors": ["2026-03-14"]},
    )
    assert ta.lexical_index_text_for_hit(plain_hit) == (
        "I renewed my passport four weeks ago.\n2026-03-14 2026 03 14 March 2026"
    )
    assert plain_hit.text == "I renewed my passport four weeks ago."

    dlg_hit = Hit(
        id="c2",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="User: I renewed my passport four weeks ago.\nAssistant: Great!",
        score=0.0,
        channel="candidate",
        metadata={"temporal_anchors": ["2026-03-14"]},
    )
    assert ta.lexical_index_text_for_hit(dlg_hit) == (
        "User: I renewed my passport four weeks ago.\nAssistant: Great! 2026-03-14 2026 03 14 March 2026"
    )


# ---------------------------------------------------------------------------
# 2. Cross-backend parity (Local / SQLite / Postgres), branch/merge, & migration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_cross_backend_temporal_anchor_parity_and_export_cleanliness(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    tenant = f"t_ta_{backend}_{uuid4().hex[:8]}"
    anchor_ts = datetime(2026, 4, 11, 15, 0, tzinfo=UTC)
    ev = Evidence(
        tenant_id=tenant,
        user_id="user-1",
        actor="user",
        source_type="chat",
        content="I renewed my passport four weeks ago.",
        created_at=anchor_ts,
        metadata={"custom": "kept"},
    )
    try:
        cid = eng.append_evidence(ev)
        got = eng.get_evidence(tenant, cid)
        assert got is not None
        assert got.content == ev.content
        assert "_temporal_anchors" not in got.metadata
        assert "temporal_anchors" not in got.metadata
        assert got.metadata["custom"] == "kept"

        exported = eng.export_tenant(tenant)
        exp_row = next(r for r in exported["evidence"] if r["cid"] == cid)
        assert "_temporal_anchors" not in exp_row["metadata"]
        assert "temporal_anchors" not in exp_row["metadata"]

        for filt in (
            {"tenant_id": tenant, "branch": "main"},
            {"tenant_id": tenant, "branch": "main", "query_mode": "passages"},
        ):
            for q in ("2026-03-14", "2026 03 14", "March 2026", "four weeks ago"):
                hits = eng.lexical_search(q, 5, filt)
                assert hits and hits[0].id == cid
                assert hits[0].text == ev.content
                assert hits[0].metadata.get("temporal_anchors") == ["2026-03-14"]

        res = eng.retrieve("2026-03-14 passport", tenant_id=tenant, record_access=False)
        assert not res.abstained
        assert res.hits and res.hits[0].id == cid
        assert res.hits[0].text == ev.content
    finally:
        eng.close()







def test_local_persistence_and_sqlite_legacy_migration(tmp_path: Path) -> None:
    # Local store save/reopen preserves temporal anchor search
    store_file = tmp_path / "local.json"
    tenant = f"t_persist_{uuid4().hex[:8]}"
    ts = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)
    eng1 = LocalMemoryEngine(store_path=store_file)
    cid = eng1.append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id="u1",
            actor="user",
            source_type="chat",
            content="Day before yesterday we rotated API keys.",
            created_at=ts,
        )
    )
    eng1.close()
    eng2 = LocalMemoryEngine(store_path=store_file)
    try:
        hits = eng2.lexical_search("2026-05-11", 5, {"tenant_id": tenant, "branch": "main"})
        assert hits and hits[0].id == cid
        assert hits[0].text == "Day before yesterday we rotated API keys."
    finally:
        eng2.close()

    # SQLite migration: simulate pre-M4.1 DB lacking temporal_anchors column & updated triggers
    db_root = tmp_path / "sq_mig"
    sq = SqliteEngine(db_root)
    sq_cid = sq.append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id="u1",
            actor="user",
            source_type="chat",
            content="Rotated TLS certs two weeks ago.",
            created_at=datetime(2026, 4, 15, 10, 0, tzinfo=UTC),
        )
    )
    conn = sq._connect(tenant)
    with conn:
        conn.execute("DROP TRIGGER IF EXISTS evidence_fts_ai")
        conn.execute("DROP TRIGGER IF EXISTS evidence_fts_ad")
        conn.execute("DROP TRIGGER IF EXISTS evidence_fts_au")
        # Legacy stores predate the column-filtered source update trigger too.
        conn.execute("DROP TRIGGER IF EXISTS memory_source_evidence_update")
        conn.execute("ALTER TABLE evidence DROP COLUMN temporal_anchors")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_fast_stamp', '20261121:1')"
        )
        conn.execute("DELETE FROM evidence_fts")
        conn.execute(
            "INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content) "
            "SELECT rowid, cid, tenant_id, branch, content FROM evidence"
        )
    sq.close()

    reopened = SqliteEngine(db_root)
    try:
        cols = {
            r[1]
            for r in reopened._connect(tenant).execute("PRAGMA table_info(evidence)").fetchall()
        }
        assert "temporal_anchors" in cols
        fts_hits = reopened.lexical_search(
            "2026-04-01", 5, {"tenant_id": tenant, "branch": "main"}
        )
        assert fts_hits and fts_hits[0].id == sq_cid
        # Verify FTS5 index itself received the backfilled anchor tokens
        fts_row = reopened._connect(tenant).execute(
            "SELECT cid FROM evidence_fts WHERE evidence_fts MATCH 'April AND 2026' AND tenant_id = ?",
            (tenant,),
        ).fetchone()
        assert fts_row is not None and fts_row["cid"] == sq_cid
    finally:
        reopened.close()


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_branch_and_merge_preserve_write_time_temporal_anchors(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    tenant = f"t_bm_{backend}_{uuid4().hex[:8]}"
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    try:
        cid_main = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Renewed passport a week ago.",
                created_at=ts,
            )
        )
        eng.branch("feature", frm="main", tenant_id=tenant)
        branch_hits = eng.lexical_search(
            "2026-05-01", 5, {"tenant_id": tenant, "branch": "feature"}
        )
        assert branch_hits and branch_hits[0].id == cid_main

        cid_feat = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Booked flight yesterday.",
                created_at=ts,
            ),
            branch="feature",
        )
        eng.merge("feature", into="main", tenant_id=tenant)
        merged_hits = eng.lexical_search(
            "2026-05-07", 5, {"tenant_id": tenant, "branch": "main"}
        )
        assert merged_hits and merged_hits[0].id == cid_feat
    finally:
        eng.close()







# ---------------------------------------------------------------------------
# 3. Redaction safety & operational row exclusion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_redacted_read_never_leaks_unredacted_temporal_anchors(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    tenant = f"t_red_{backend}_{uuid4().hex[:8]}"
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    try:
        cid_visible = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Rotated root token a week ago; secret: top-secret-val",
                created_at=ts,
                access_policy={
                    "tenant": tenant,
                    "redact_fields": ["secret"],
                    "min_role_for_raw": "operator",
                },
            )
        )
        cid_redacted_date = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Note saved; secret: happened yesterday secret-val",
                created_at=ts,
                access_policy={
                    "tenant": tenant,
                    "redact_fields": ["secret"],
                    "min_role_for_raw": "operator",
                },
            )
        )
        reader_filt = {"tenant_id": tenant, "branch": "main", "role": "reader"}
        hits_vis = eng.lexical_search("2026-05-01", 5, reader_filt)
        vis_hit = next(h for h in hits_vis if h.id == cid_visible)
        assert "top-secret-val" not in vis_hit.text
        assert vis_hit.metadata.get("temporal_anchors") == ["2026-05-01"]

        # Reader on cid_redacted_date must NEVER see 2026-05-07 in Hit.metadata["temporal_anchors"]!
        pcands = eng.passage_candidates(reader_filt)
        red_cand = next(h for h in pcands if h.id == cid_redacted_date)
        assert "temporal_anchors" not in red_cand.metadata
        assert "secret-val" not in json.dumps(red_cand.to_dict())
    finally:
        eng.close()







# ---------------------------------------------------------------------------
# 4. Window routing, timezone alignment, & date-scoped query_support guards
# ---------------------------------------------------------------------------


def test_an_unrelated_turn_date_does_not_replace_a_conversation_timestamp() -> None:
    recorded = datetime(2026, 5, 8, 9, tzinfo=UTC)
    window = TimeWindow(
        axis="event", label="May", start=datetime(2026, 5, 1, tzinfo=UTC),
        end=datetime(2026, 6, 1, tzinfo=UTC), rest="Which desk did I buy?",
    )
    hit = Hit(
        id="desk", kind="evidence", tenant_id="t", branch="main", score=1.0,
        channel="candidate", text="User: I bought an oak desk.\nAssistant: Your delivery is next month.",
        metadata={"temporal_anchors": ["2026-06-08"]},
    )
    times = {hit.id: recorded}
    assert _hit_window_bounds(hit, window, times, bare_happen=False) == (recorded, recorded)
    anchored = (datetime(2026, 6, 8, tzinfo=UTC), datetime(2026, 6, 9, tzinfo=UTC))
    assert _hit_window_bounds(hit, window, times, bare_happen=True) == anchored
    single = replace(hit, text="I am buying an oak desk next month.")
    assert _hit_window_bounds(single, window, times, bare_happen=False) == anchored


def test_hit_window_bounds_tz_alignment_and_bare_happen_invariant() -> None:
    # Simulate machine in America/Los_Angeles (-07:00) where window.start is 2026-05-01T00:00:00-07:00
    la = ZoneInfo("America/Los_Angeles")
    window = TimeWindow(
        axis="event",
        label="2026-05-01",
        start=datetime(2026, 5, 1, 0, 0, tzinfo=la),
        end=datetime(2026, 5, 2, 0, 0, tzinfo=la),
        rest="Which coffee did I switch to?",
    )
    hit_anchored = Hit(
        id="h1",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="I switched to Blue Bottle Coffee a week ago.",
        score=1.0,
        channel="candidate",
        metadata={"temporal_anchors": ["2026-05-01"]},
    )
    times = {"h1": datetime(2026, 5, 8, 9, 0, tzinfo=UTC)}
    bounds = _hit_window_bounds(hit_anchored, window, times, bare_happen=False)
    assert bounds is not None
    w_start = window.start.astimezone(UTC)
    w_end = window.end.astimezone(UTC)
    assert bounds[0] < w_end and bounds[1] > w_start

    scoped = _filter_aux_hits_for_window(
        LocalMemoryEngine(),
        [hit_anchored],
        window,
        tenant_id="t",
        branch="main",
        bare_happen=False,
        allow_fallback=True,
    )
    assert len(scoped) == 1
    assert scoped[0].metadata["temporal_fallback"] is False
    assert scoped[0].metadata["temporal_proximity"] == 1.0

    # bare_happen=True with NO event_start and NO temporal_anchors must still return None
    hit_bare = Hit(
        id="h2",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="A workshop was discussed.",
        score=1.0,
        channel="candidate",
        metadata={},
    )
    assert (
        _hit_window_bounds(
            hit_bare, window, {"h2": datetime(2026, 5, 1, 10, 0, tzinfo=UTC)}, bare_happen=True
        )
        is None
    )


def test_query_support_date_scoping_and_standalone_numeric_safety() -> None:
    hit = Hit(
        id="h1",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="I renewed my passport four weeks ago.",
        score=1.0,
        channel="lexical",
        metadata={
            "_candidate_created_at": "2026-04-11T15:00:00+00:00",
            "temporal_anchors": ["2026-03-14"],
        },
    )

    ok_iso = query_support("2026-03-14 passport", [hit])
    assert ok_iso["anchor_grounding"]["satisfied"] is True
    assert ok_iso["score"] >= QUERY_SUPPORT_THRESHOLD

    ok_month = query_support("passport March 2026", [hit])
    assert ok_month["anchor_grounding"]["satisfied"] is True
    assert ok_month["score"] >= QUERY_SUPPORT_THRESHOLD

    # Wrong date fails
    wrong_date = query_support("2026-03-15 passport", [hit])
    assert wrong_date["anchor_grounding"]["satisfied"] is False
    assert "15" in wrong_date["anchor_grounding"]["missing_focal"]

    # Standalone integer "14" outside date span ("14 dollars") MUST NOT be credited by 2026-03-14
    trap_num = query_support("Did I pay 14 dollars on 2026-03-14?", [hit])
    assert trap_num["anchor_grounding"]["satisfied"] is False
    assert "14" in trap_num["anchor_grounding"]["missing_focal"]

    # Wrong entity on same date fails
    trap_entity = query_support("driver's license on 2026-03-14", [hit])
    assert trap_entity["anchor_grounding"]["satisfied"] is False


# ---------------------------------------------------------------------------
# 5. M2 invariant compatibility (conversational_request, rerank_is_neural, compiler)
# ---------------------------------------------------------------------------


def test_m2_invariants_preserved_with_write_time_temporal_anchors() -> None:
    eng = LocalMemoryEngine(adapters=RetrievalAdapters(reranker=_StaticScoreReranker({"passport": 3.0})))
    tenant = "t_m2_compat"
    ts = datetime(2026, 4, 11, 15, 0, tzinfo=UTC)
    cid = eng.append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id="u1",
            actor="user",
            source_type="chat",
            content="I renewed my passport four weeks ago.",
            created_at=ts,
        )
    )
    req_cid = eng.append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id="u1",
            actor="user",
            source_type="chat",
            content="Did I renew my passport four weeks ago?",
            created_at=ts,
            metadata={"memory_role": "conversational_request"},
        )
    )

    res = eng.retrieve("2026-03-14 passport", tenant_id=tenant, record_access=False)
    assert not res.abstained
    assert res.hits[0].id == cid
    assert res.hits[0].metadata.get("rerank_is_neural") is True

    # context_composer still excludes conversational_request when query is not history request
    req_hit = Hit(
        id=req_cid,
        kind="evidence",
        tenant_id=tenant,
        branch="main",
        text="Did I renew my passport four weeks ago?",
        score=0.9,
        channel="lexical",
        metadata={"memory_role": "conversational_request", "temporal_anchors": ["2026-03-14"]},
    )
    composed = compose_context(
        "When did I renew my passport on 2026-03-14?",
        {"hits": [res.hits[0].to_dict(), req_hit.to_dict()]},
        500,
    )
    composed_pkt = composed["packet"]
    assert all(h["id"] != req_cid for h in composed_pkt.get("hits", []))

    # annotate_hit_temporal_epistemic + compile_retrieved_context preserve verbatim & dates
    ann = annotate_hit_temporal_epistemic(res.hits[0], evaluated_at=datetime(2026, 4, 12, tzinfo=UTC))
    assert any(item["resolved_date"] == "2026-03-14" for item in ann["inline_dates"])
    compiled = compile_retrieved_context(
        "2026-03-14 passport",
        hits=res.hits,
        evaluated_at=datetime(2026, 4, 12, tzinfo=UTC),
    )
    assert "2026-03-14" in compiled["text"]
    assert "I renewed my passport four weeks ago." in compiled["text"]


# ---------------------------------------------------------------------------
# 6. Iteration 2 regressions: redaction parity, DST, cross-hit, reranker, PG user_id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_redacted_lexical_search_and_retrieve_parity(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    tenant = f"t_red_lex_{backend}_{uuid4().hex[:8]}"
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    try:
        cid = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Note saved; secret: happened yesterday secretval",
                created_at=ts,
                access_policy={
                    "tenant": tenant,
                    "redact_fields": ["secret"],
                    "min_role_for_raw": "operator",
                },
            )
        )
        reader_filt = {"tenant_id": tenant, "branch": "main", "role": "reader"}
        operator_filt = {"tenant_id": tenant, "branch": "main", "role": "operator"}
        for q in ("2026-05-07", "2026 05 07", "May 2026", "yesterday", "secretval"):
            assert eng.lexical_search(q, 5, reader_filt) == [], f"{backend} leaked {q!r}"
            op_hits = eng.lexical_search(q, 5, operator_filt)
            assert op_hits and op_hits[0].id == cid
            assert "secretval" in op_hits[0].text
        res_reader = eng.retrieve(
            "2026-05-07", tenant_id=tenant, filt=reader_filt, record_access=False
        )
        assert res_reader.abstained
        assert res_reader.hits == []
    finally:
        eng.close()







@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_dst_boundary_november_2026_query_timezone_none(
    backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = _make_engine(backend, tmp_path)
    t_dec = f"t_dst_dec_{backend}_{uuid4().hex[:8]}"
    t_nov = f"t_dst_nov_{backend}_{uuid4().hex[:8]}"
    try:
        eng.append_evidence(
            Evidence(
                tenant_id=t_dec,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my gym membership on 2026-12-01.",
                created_at=datetime(2026, 12, 1, 18, 0, tzinfo=UTC),
            )
        )
        res_dec = eng.retrieve(
            "What did I renew in November 2026?",
            tenant_id=t_dec,
            record_access=False,
            filt={"evaluated_at": "2026-12-15T12:00:00+00:00"},
        )
        assert res_dec.abstained

        cid_nov = eng.append_evidence(
            Evidence(
                tenant_id=t_nov,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my gym membership on 2026-11-30.",
                created_at=datetime(2026, 11, 30, 18, 0, tzinfo=UTC),
            )
        )
        res_nov = eng.retrieve(
            "What did I renew in November 2026?",
            tenant_id=t_nov,
            record_access=False,
            filt={"evaluated_at": "2026-12-15T12:00:00+00:00"},
        )
        assert not res_nov.abstained
        assert res_nov.hits and res_nov.hits[0].id == cid_nov
    finally:
        eng.close()






    # Also verify DST fixed-offset window directly via ZoneInfo("America/Los_Angeles")
    la = ZoneInfo("America/Los_Angeles")
    win = TimeWindow(
        axis="event",
        label="november 2026",
        start=datetime(2026, 11, 1, 0, 0, tzinfo=la),
        end=datetime(2026, 12, 1, 0, 0, tzinfo=la),
        rest="what did i renew",
    )
    w_start, w_end = win.start.astimezone(UTC), win.end.astimezone(UTC)
    dec_hit = Hit(
        id="h_dec",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="I renewed my gym membership on 2026-12-01.",
        score=1.0,
        channel="candidate",
        metadata={"temporal_anchors": ["2026-12-01"]},
    )
    bounds_dec = _hit_window_bounds(dec_hit, win, {}, bare_happen=False)
    assert bounds_dec is not None
    assert not (bounds_dec[0] < w_end and bounds_dec[1] > w_start)

    # Fixed-offset timezone objects mismatching across fall-back transition (PDT -> PST)
    pdt = timezone(timedelta(hours=-7), "PDT")
    pst = timezone(timedelta(hours=-8), "PST")
    win_fixed = TimeWindow(
        axis="event",
        label="november 2026",
        start=datetime(2026, 11, 1, 0, 0, tzinfo=pdt),
        end=datetime(2026, 12, 1, 0, 0, tzinfo=pst),
        rest="what did i renew",
    )
    old_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        bounds_fixed = _hit_window_bounds(dec_hit, win_fixed, {}, bare_happen=False)
        assert bounds_fixed is not None
        assert bounds_fixed[0].hour == 8
        assert not (
            bounds_fixed[0] < win_fixed.end.astimezone(UTC)
            and bounds_fixed[1] > win_fixed.start.astimezone(UTC)
        )
    finally:
        if old_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", old_tz)
        if hasattr(time, "tzset"):
            time.tzset()


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_cross_hit_date_and_entity_confabulation_abstains(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    tenant = f"t_pool_{backend}_{uuid4().hex[:8]}"
    try:
        eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I flew to Paris four weeks ago.",
                created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my passport on 2025-01-10.",
                created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
            )
        )
        res = eng.retrieve(
            "Did I renew my passport on 2026-03-14?",
            tenant_id=tenant,
            record_access=False,
        )
        assert res.abstained
    finally:
        eng.close()






    # Direct query_support check: disjoint date and entity hits must fail co-support
    hit_paris = Hit(
        id="h_paris",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="I flew to Paris four weeks ago.",
        score=1.0,
        channel="candidate",
        metadata={"temporal_anchors": ["2026-03-14"]},
    )
    hit_passport = Hit(
        id="h_pass",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="I renewed my passport on 2025-01-10.",
        score=1.0,
        channel="candidate",
        metadata={"temporal_anchors": ["2025-01-10"]},
    )
    qs_disjoint = query_support("Did I renew my passport on 2026-03-14?", [hit_passport, hit_paris])
    assert qs_disjoint["anchor_grounding"]["satisfied"] is False
    assert qs_disjoint["score"] <= 0.35

    hit_same = Hit(
        id="h_same",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="I renewed my passport four weeks ago.",
        score=1.0,
        channel="candidate",
        metadata={"temporal_anchors": ["2026-03-14"]},
    )
    qs_joint = query_support("Did I renew my passport on 2026-03-14?", [hit_same])
    assert qs_joint["anchor_grounding"]["satisfied"] is True
    assert qs_joint["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_local_similarity_reranker_1024d_date_only_retrieve(
    backend: str, tmp_path: Path
) -> None:
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=1024))
    eng = _make_engine(backend, tmp_path, adapters=adapters)
    tenant = f"t_rerank_{backend}_{uuid4().hex[:8]}"
    try:
        cid = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my passport four weeks ago.",
                created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
            )
        )
        for q in ("2026-03-14", "2026 03 14", "March 2026"):
            res = eng.retrieve(q, tenant_id=tenant, record_access=False)
            assert not res.abstained, f"{backend} abstained on {q!r}"
            assert res.hits and res.hits[0].id == cid
            assert res.hits[0].score > 0
            assert res.hits[0].text == "I renewed my passport four weeks ago."
    finally:
        eng.close()







def test_temporal_edge_cases_month_day_comma_negation_and_dialogue_missing_created_at() -> None:
    # #3: "in March 14, 2026" must never parse day 14 as year 0014 AD
    now = datetime(2026, 4, 11, 15, 0, tzinfo=UTC)
    w = query_time_window("Did I renew my passport in March 14, 2026?", now, query_timezone="UTC")
    assert w is None or w.start.year != 14

    # #4: comma negation clause boundary
    wed = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)
    assert ta.extract_write_time_temporal_anchors(
        "I did not go on vacation, I renewed my passport yesterday.", created_at=wed
    ) == ["2026-05-12"]
    assert ta.extract_write_time_temporal_anchors(
        "I renewed my passport yesterday, not today.", created_at=wed
    ) == ["2026-05-12"]
    assert ta.extract_write_time_temporal_anchors(
        "I did not renew my passport yesterday.", created_at=wed
    ) == []
    assert ta.extract_write_time_temporal_anchors(
        "I never went two weeks ago.", created_at=wed
    ) == []

    # #5: dialogue-tagged hit missing created_at fails closed when date is only in assistant line
    asst_only = Hit(
        id="h_asst",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="User: passport renewal?\nAssistant: You renewed your passport four weeks ago.",
        score=1.0,
        channel="candidate",
        metadata={"temporal_anchors": ["2026-03-14"]},
    )
    qs_fail = query_support("When did I renew my passport on 2026-03-14?", [asst_only])
    assert qs_fail["anchor_grounding"]["satisfied"] is False
    assert qs_fail["score"] <= 0.35

    # Explicit calendar date on user line without created_at still grounds
    user_explicit = Hit(
        id="h_user_exp",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="User: I renewed my passport on 2026-03-14.\nAssistant: Noted.",
        score=1.0,
        channel="candidate",
        metadata={"temporal_anchors": ["2026-03-14"]},
    )
    qs_ok = query_support("When did I renew my passport on 2026-03-14?", [user_explicit])
    assert qs_ok["anchor_grounding"]["satisfied"] is True
    assert qs_ok["score"] >= QUERY_SUPPORT_THRESHOLD


def test_postgres_get_projection_for_adapter_projects_external_user_id() -> None:
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
    pg = PostgresEngine(
        dsn, adapters=RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=1024))
    )
    tenant = f"t_proj_uid_{uuid4().hex[:8]}"
    ext_user = "external-alice-non-uuid"
    try:
        ev_cid = pg.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id=ext_user,
                actor="user",
                source_type="chat",
                content="Alice prefers pour-over coffee.",
                created_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
            )
        )
        a_id = pg.upsert_assertion(
            Assertion(
                tenant_id=tenant,
                user_id=ext_user,
                subject="Alice",
                predicate="prefers",
                object="pour-over coffee",
                source_evidence_cids=[ev_cid],
            )
        )
        p_id = pg.add_preference(
            Preference(
                tenant_id=tenant,
                user_id=ext_user,
                category="domain",
                statement="Alice prefers pour-over coffee",
                source_evidence_cids=[ev_cid],
            )
        )
        got_a = pg._get_projection_for_adapter(tenant, "main", "assertion", a_id)
        assert isinstance(got_a, Assertion)
        assert got_a.user_id == ext_user
        got_p = pg._get_projection_for_adapter(tenant, "main", "preference", p_id)
        assert isinstance(got_p, Preference)
        assert got_p.user_id == ext_user
    finally:
        pg.close()


def test_sqlite_scan_oracle_patch_copies_temporal_anchors_without_mutating_prior_oracle(
    tmp_path: Path,
) -> None:
    eng = SqliteEngine(tmp_path / "oracle_patch")
    tenant = f"t_opatch_{uuid4().hex[:8]}"
    try:
        c1 = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Renewed passport four weeks ago.",
                created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
            )
        )
        _ = eng.passage_candidates({"tenant_id": tenant, "branch": "main"})
        assert len(eng._scan_oracle_memo) == 1
        scope_key = next(iter(eng._scan_oracle_memo))
        prior_oracle = eng._scan_oracle_memo[scope_key]["oracle"]
        prior_keys = set(prior_oracle._temporal_anchors_cache().keys())

        c2 = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Booked hotel yesterday.",
                created_at=datetime(2026, 5, 8, 10, 0, tzinfo=UTC),
            )
        )
        cands2 = eng.passage_candidates({"tenant_id": tenant, "branch": "main"})
        new_oracle = eng._scan_oracle_memo[scope_key]["oracle"]
        assert new_oracle is not prior_oracle
        # Prior oracle cache must not have been mutated in place
        assert set(prior_oracle._temporal_anchors_cache().keys()) == prior_keys
        k1 = new_oracle._evidence_key(tenant, "main", c1)
        k2 = new_oracle._evidence_key(tenant, "main", c2)
        assert new_oracle._temporal_anchors_cache().get(k1) == ["2026-03-14"]
        assert new_oracle._temporal_anchors_cache().get(k2) == ["2026-05-07"]
        assert {h.id for h in cands2} == {c1, c2}
    finally:
        eng.close()







# ---------------------------------------------------------------------------
# 7. Iteration 3 regressions: ZoneInfo DST, multi-date co-support, PG redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_zoneinfo_dst_cross_timezone_never_uses_host_os_tz(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    cases = [
        # Spring-forward in March 2026 (US / UK) -> 2026-02-28 must abstain, 2026-03-01 matches
        (
            "America/New_York",
            "What did I renew in March 2026?",
            "2026-04-15T12:00:00+00:00",
            "I renewed my gym membership on 2026-02-28.",
            datetime(2026, 2, 28, 18, 0, tzinfo=UTC),
            "I renewed my gym membership on 2026-03-01.",
            datetime(2026, 3, 1, 18, 0, tzinfo=UTC),
        ),
        (
            "Europe/London",
            "What did I renew in March 2026?",
            "2026-04-15T12:00:00+00:00",
            "I renewed my gym membership on 2026-02-28.",
            datetime(2026, 2, 28, 18, 0, tzinfo=UTC),
            "I renewed my gym membership on 2026-03-01.",
            datetime(2026, 3, 1, 18, 0, tzinfo=UTC),
        ),
        # Fall-back in November 2026 (US) -> 2026-12-01 must abstain, 2026-11-30 matches
        (
            "America/Los_Angeles",
            "What did I renew in November 2026?",
            "2026-12-15T12:00:00+00:00",
            "I renewed my gym membership on 2026-12-01.",
            datetime(2026, 12, 1, 18, 0, tzinfo=UTC),
            "I renewed my gym membership on 2026-11-30.",
            datetime(2026, 11, 30, 18, 0, tzinfo=UTC),
        ),
        # Southern hemisphere spring-forward in October 2026 -> 2026-09-30 must abstain, 2026-10-01 matches
        (
            "Australia/Sydney",
            "What did I renew in October 2026?",
            "2026-11-15T12:00:00+00:00",
            "I renewed my gym membership on 2026-09-30.",
            datetime(2026, 9, 30, 18, 0, tzinfo=UTC),
            "I renewed my gym membership on 2026-10-01.",
            datetime(2026, 10, 1, 18, 0, tzinfo=UTC),
        ),
    ]
    try:
        for (
            tz_name,
            query,
            eval_at,
            out_content,
            out_ts,
            in_content,
            in_ts,
        ) in cases:
            t_out = f"t_zout_{backend}_{uuid4().hex[:8]}"
            eng.append_evidence(
                Evidence(
                    tenant_id=t_out,
                    user_id="u1",
                    actor="user",
                    source_type="chat",
                    content=out_content,
                    created_at=out_ts,
                )
            )
            res_out = eng.retrieve(
                query,
                tenant_id=t_out,
                record_access=False,
                filt={"evaluated_at": eval_at, "query_timezone": tz_name},
            )
            assert res_out.abstained, f"{backend} {tz_name} falsely matched {out_content}"

            t_in = f"t_zin_{backend}_{uuid4().hex[:8]}"
            cid_in = eng.append_evidence(
                Evidence(
                    tenant_id=t_in,
                    user_id="u1",
                    actor="user",
                    source_type="chat",
                    content=in_content,
                    created_at=in_ts,
                )
            )
            res_in = eng.retrieve(
                query,
                tenant_id=t_in,
                record_access=False,
                filt={"evaluated_at": eval_at, "query_timezone": tz_name},
            )
            assert not res_in.abstained, f"{backend} {tz_name} missed {in_content}"
            assert res_in.hits and res_in.hits[0].id == cid_in
    finally:
        eng.close()







@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_multi_date_comparative_queries_pass_while_disjoint_traps_abstain(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    tenant = f"t_multidate_{backend}_{uuid4().hex[:8]}"
    trap_tenant = f"t_multitrap_{backend}_{uuid4().hex[:8]}"
    try:
        c_pass = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my passport four weeks ago.",
                created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
            )
        )
        c_visa = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my visa on 2025-01-10.",
                created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
            )
        )
        for q in (
            "Did I renew my passport on 2026-03-14 and my visa on 2025-01-10?",
            "Did I renew my passport on 2026-03-14 and visa on 2025-01-10?",
            "Compare my passport renewal on 2026-03-14 with my visa renewal on 2025-01-10.",
        ):
            res = eng.retrieve(q, tenant_id=tenant, record_access=False)
            assert not res.abstained, f"{backend} falsely abstained on {q!r}"
            hit_ids = {h.id for h in res.hits}
            assert c_pass in hit_ids and c_visa in hit_ids

        # Direct query_support check for multi-date "vs" comparison
        h_2025 = Hit(
            id="h_2025",
            kind="evidence",
            tenant_id=tenant,
            branch="main",
            text="I renewed my passport on 2025-01-10.",
            score=1.0,
            channel="candidate",
            metadata={"temporal_anchors": ["2025-01-10"]},
        )
        h_2026 = Hit(
            id="h_2026",
            kind="evidence",
            tenant_id=tenant,
            branch="main",
            text="I renewed my passport four weeks ago.",
            score=1.0,
            channel="candidate",
            metadata={"temporal_anchors": ["2026-03-14"]},
        )
        qs_vs = query_support(
            "Compare my passport renewals on 2025-01-10 vs 2026-03-14",
            [h_2025, h_2026],
        )
        assert qs_vs["anchor_grounding"]["satisfied"] is True
        assert qs_vs["score"] >= QUERY_SUPPORT_THRESHOLD

        # Multi-date trap where one date hit is completely unrelated to query entities must abstain
        eng.append_evidence(
            Evidence(
                tenant_id=trap_tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I flew to Paris four weeks ago.",
                created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=trap_tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my passport and visa on 2025-01-10.",
                created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
            )
        )
        trap_res = eng.retrieve(
            "Did I renew my passport on 2026-03-14 and my visa on 2025-01-10?",
            tenant_id=trap_tenant,
            record_access=False,
        )
        assert trap_res.abstained

        # Ordinal month-day must not match whole month window
        assert (
            query_time_window(
                "Did I renew my passport in March 14th, 2026?",
                datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
                query_timezone="UTC",
            )
            is None
        )
    finally:
        eng.close()







@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_mixed_query_redacted_lexical_search_no_score_or_limit_oracle(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    tenant = f"t_mix_red_{backend}_{uuid4().hex[:8]}"
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    try:
        cid_other = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Note saved; secret: otherval",
                created_at=ts,
                access_policy={
                    "tenant": tenant,
                    "redact_fields": ["secret"],
                    "min_role_for_raw": "operator",
                },
            )
        )
        cid_secret = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Note saved; secret: secretval",
                created_at=ts,
                access_policy={
                    "tenant": tenant,
                    "redact_fields": ["secret"],
                    "min_role_for_raw": "operator",
                },
            )
        )
        reader_filt = {"tenant_id": tenant, "branch": "main", "role": "reader"}
        operator_filt = {"tenant_id": tenant, "branch": "main", "role": "operator"}

        r_secret_all = eng.lexical_search("Note secretval", 5, reader_filt)
        r_other_all = eng.lexical_search("Note otherval", 5, reader_filt)
        assert len(r_secret_all) == 2 and len(r_other_all) == 2
        assert r_secret_all[0].score == pytest.approx(r_secret_all[1].score)
        assert r_other_all[0].score == pytest.approx(r_other_all[1].score)
        assert [h.id for h in r_secret_all] == [h.id for h in r_other_all]
        assert all("[REDACTED:secret]" in h.text for h in r_secret_all)
        assert all("secretval" not in h.text and "otherval" not in h.text for h in r_secret_all)

        # k=1 must NOT select cid_secret on "Note secretval" vs cid_other on "Note otherval"
        k1_secret = eng.lexical_search("Note secretval", 1, reader_filt)
        k1_other = eng.lexical_search("Note otherval", 1, reader_filt)
        assert len(k1_secret) == 1 and len(k1_other) == 1
        assert k1_secret[0].id == k1_other[0].id
        assert k1_secret[0].score == pytest.approx(k1_other[0].score)

        # Operator still resolves the exact matching row top-1
        op_secret = eng.lexical_search("Note secretval", 1, operator_filt)
        op_other = eng.lexical_search("Note otherval", 1, operator_filt)
        assert op_secret and op_secret[0].id == cid_secret
        assert op_other and op_other[0].id == cid_other
    finally:
        eng.close()







@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_redacted_assertion_lexical_fallback_and_retrieve_parity(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    tenant = f"t_asrt_red_{backend}_{uuid4().hex[:8]}"
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    try:
        ev_cid = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Background context.",
                created_at=ts,
            )
        )
        eng.upsert_assertion(
            Assertion(
                tenant_id=tenant,
                user_id="u1",
                subject="Alice",
                predicate="secret_code",
                object="alpha99",
                source_evidence_cids=[ev_cid],
                access_policy={
                    "tenant": tenant,
                    "redact_fields": ["object"],
                    "min_role_for_raw": "operator",
                },
            )
        )
        eng.upsert_assertion(
            Assertion(
                tenant_id=tenant,
                user_id="u1",
                subject="Alice",
                predicate="secret_date",
                object="2026-05-07",
                source_evidence_cids=[ev_cid],
                access_policy={
                    "tenant": tenant,
                    "redact_fields": ["object"],
                    "min_role_for_raw": "operator",
                },
            )
        )
        reader_filt = {"tenant_id": tenant, "branch": "main", "role": "reader"}
        operator_filt = {"tenant_id": tenant, "branch": "main", "role": "operator"}
        for q in ("alpha99", "2026-05-07"):
            assert eng.lexical_search(q, 5, reader_filt) == [], f"{backend} leaked {q!r}"
            res_reader = eng.retrieve(q, tenant_id=tenant, filt=reader_filt, record_access=False)
            assert res_reader.abstained
            assert res_reader.hits == []
            op_hits = eng.lexical_search(q, 5, operator_filt)
            assert op_hits and q in op_hits[0].text
    finally:
        eng.close()







# ---------------------------------------------------------------------------
# 8. Iteration 4 regressions: PG source-custody LIMIT k, multi-period windows,
#    and multi-date wrong-entity / swapped-date co-support
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_unreadable_source_assertion_and_derived_evidence_no_limit_oracle(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    try:
        # 1. Source evidence restricted by min_role_for_raw="operator", assertion itself unrestricted
        t_role = f"t_src_role_{backend}_{uuid4().hex[:8]}"
        ev_pol = eng.append_evidence(
            Evidence(
                tenant_id=t_role,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Restricted origin",
                created_at=ts,
                access_policy={"tenant": t_role, "min_role_for_raw": "operator"},
            )
        )
        ev_open = eng.append_evidence(
            Evidence(
                tenant_id=t_role,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="ProjectZ " + " ".join(f"pad{i}" for i in range(40)),
                created_at=ts,
            )
        )
        eng.upsert_assertion(
            Assertion(
                tenant_id=t_role,
                user_id="u1",
                subject="ProjectZ",
                predicate="secret",
                object="secretval",
                source_evidence_cids=[ev_pol],
                sensitivity=0,
                access_policy={},
                confidence=0.5,
            )
        )
        a_open = eng.upsert_assertion(
            Assertion(
                tenant_id=t_role,
                user_id="u1",
                subject="ProjectZ",
                predicate="status",
                object="tok99",
                source_evidence_cids=[ev_open],
                sensitivity=0,
                access_policy={},
                confidence=0.95,
            )
        )
        rf_role = {"tenant_id": t_role, "branch": "main", "role": "reader"}
        hs_role = eng.lexical_search("ProjectZ secretval tok99", 1, rf_role)
        ho_role = eng.lexical_search("ProjectZ otherval tok99", 1, rf_role)
        assert [h.id for h in hs_role] == [a_open] == [h.id for h in ho_role]
        assert eng.lexical_search("ProjectZ tok99", 5, {"tenant_id": t_role, "branch": "main", "role": "admin"}) == []

        # 2. Source evidence restricted by sensitivity=3, assertion itself sensitivity=0
        t_sens = f"t_src_sens_{backend}_{uuid4().hex[:8]}"
        ev_priv = eng.append_evidence(
            Evidence(
                tenant_id=t_sens,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Private origin",
                created_at=ts,
                sensitivity=3,
                access_policy={},
            )
        )
        ev_open_w = eng.append_evidence(
            Evidence(
                tenant_id=t_sens,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="ProjectW " + " ".join(f"pad{i}" for i in range(40)),
                created_at=ts,
            )
        )
        eng.upsert_assertion(
            Assertion(
                tenant_id=t_sens,
                user_id="u1",
                subject="ProjectW",
                predicate="secret",
                object="secretval",
                source_evidence_cids=[ev_priv],
                sensitivity=0,
                access_policy={},
                confidence=0.5,
            )
        )
        a_open_w = eng.upsert_assertion(
            Assertion(
                tenant_id=t_sens,
                user_id="u1",
                subject="ProjectW",
                predicate="status",
                object="tok99",
                source_evidence_cids=[ev_open_w],
                sensitivity=0,
                access_policy={},
                confidence=0.95,
            )
        )
        rf_sens = {"tenant_id": t_sens, "branch": "main", "role": "reader"}
        hs_sens = eng.lexical_search("ProjectW secretval tok99", 1, rf_sens)
        ho_sens = eng.lexical_search("ProjectW otherval tok99", 1, rf_sens)
        assert [h.id for h in hs_sens] == [a_open_w] == [h.id for h in ho_sens]

        # 3. Derived evidence referencing sensitivity=3 source via metadata.derived_from / summary
        t_der = f"t_src_der_{backend}_{uuid4().hex[:8]}"
        ev_priv_d = eng.append_evidence(
            Evidence(
                tenant_id=t_der,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Private base",
                created_at=ts,
                sensitivity=3,
                access_policy={},
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_der,
                user_id="u1",
                actor="user",
                source_type="summary",
                content="ProjectD secretval tok99 summary",
                created_at=ts,
                metadata={
                    "derived_from": [ev_priv_d],
                    "summary": {"status": "active", "source_evidence_cids": [ev_priv_d]},
                },
                sensitivity=0,
                access_policy={},
            )
        )
        ev_pub_d = eng.append_evidence(
            Evidence(
                tenant_id=t_der,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="ProjectD status tok99",
                created_at=ts,
            )
        )
        eng.upsert_assertion(
            Assertion(
                tenant_id=t_der,
                user_id="u1",
                subject="ProjectD",
                predicate="note",
                object=" ".join(f"w{i}" for i in range(20)),
                source_evidence_cids=[ev_pub_d],
                confidence=0.5,
            )
        )
        rf_der = {"tenant_id": t_der, "branch": "main", "role": "reader"}
        hs_der = eng.lexical_search("ProjectD secretval tok99", 1, rf_der)
        ho_der = eng.lexical_search("ProjectD otherval tok99", 1, rf_der)
        assert [h.id for h in hs_der] == [ev_pub_d] == [h.id for h in ho_der]
    finally:
        eng.close()







@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_past_cued_multi_period_comparative_queries_not_hijacked_by_single_window(
    backend: str, tmp_path: Path
) -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    for multi_q in (
        "What was Alice's sleep in March 2026 vs April 2026?",
        "Did Alice sleep better in March 2026 vs April 2026?",
        "How did Alice sleep in March 2026 vs April 2026?",
        "What was Alice's sleep in March 2026 and April 2026?",
        "What did I renew in 2025 vs 2026?",
        "What did I renew in 2025 and 2026?",
    ):
        assert query_time_window(multi_q, now, query_timezone="UTC") is None

    single_m = query_time_window("How did Alice sleep in March 2026?", now, query_timezone="UTC")
    assert single_m is not None and single_m.label == "march 2026"
    single_y = query_time_window("What did I renew in 2025?", now, query_timezone="UTC")
    assert single_y is not None and single_y.label == "2025"

    eng = _make_engine(backend, tmp_path)
    tenant = f"t_cmp_win_{backend}_{uuid4().hex[:8]}"
    try:
        c_mar = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice averaged 7.5 hours of sleep in March 2026.",
                created_at=datetime(2026, 3, 28, 12, 0, tzinfo=UTC),
            )
        )
        c_apr = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice averaged 6.2 hours of sleep in April 2026.",
                created_at=datetime(2026, 4, 28, 12, 0, tzinfo=UTC),
            )
        )
        c_2025 = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my visa in 2025.",
                created_at=datetime(2025, 6, 1, 12, 0, tzinfo=UTC),
            )
        )
        c_2026 = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my passport in 2026.",
                created_at=datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
            )
        )

        for q in (
            "What was Alice's sleep in March 2026 vs April 2026?",
            "Did Alice sleep better in March 2026 vs April 2026?",
            "How did Alice sleep in March 2026 vs April 2026?",
            "What was Alice's sleep in March 2026 and April 2026?",
        ):
            res = eng.retrieve(q, tenant_id=tenant, record_access=False)
            assert not res.abstained, f"{backend} falsely abstained on {q!r}: {res.explain}"
            hit_ids = {h.id for h in res.hits}
            assert c_mar in hit_ids and c_apr in hit_ids

        for q in (
            "What did I renew in 2025 vs 2026?",
            "What did I renew in 2025 and 2026?",
        ):
            res = eng.retrieve(q, tenant_id=tenant, record_access=False)
            assert not res.abstained, f"{backend} falsely abstained on {q!r}: {res.explain}"
            hit_ids = {h.id for h in res.hits}
            assert c_2025 in hit_ids and c_2026 in hit_ids

        # Single-period control still uses TimeWindow and returns single-period hit
        res_single = eng.retrieve("What did I renew in 2025?", tenant_id=tenant, record_access=False)
        assert not res_single.abstained
        assert res_single.explain.get("time_window", {}).get("label") == "2025"
        assert {h.id for h in res_single.hits} == {c_2025}
    finally:
        eng.close()







@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_multi_date_wrong_entity_and_swapped_date_traps_abstain(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    t_we = f"t_we_trap_{backend}_{uuid4().hex[:8]}"
    t_swap = f"t_swap_trap_{backend}_{uuid4().hex[:8]}"
    t_miss = f"t_miss_trap_{backend}_{uuid4().hex[:8]}"
    try:
        # 1. Wrong-entity multi-date traps
        eng.append_evidence(
            Evidence(
                tenant_id=t_we,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice attended a meeting on 2026-03-01.",
                created_at=datetime(2026, 3, 1, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_we,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Bob attended a meeting on 2026-03-15.",
                created_at=datetime(2026, 3, 15, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_we,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice got good sleep in March 2026.",
                created_at=datetime(2026, 3, 28, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_we,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Bob got good sleep in April 2026.",
                created_at=datetime(2026, 4, 28, 15, 0, tzinfo=UTC),
            )
        )
        for q in (
            "Alice meeting on 2026-03-01 and 2026-03-15",
            "Did Alice attend a meeting on 2026-03-01 and 2026-03-15?",
            "Compare sleep for Alice in March 2026 vs April 2026",
        ):
            res = eng.retrieve(q, tenant_id=t_we, record_access=False)
            assert res.abstained, f"{backend} failed to abstain on wrong-entity trap {q!r}"

        # 2. Swapped-date trap abstains while legitimate comparative passes
        c_paris = eng.append_evidence(
            Evidence(
                tenant_id=t_swap,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I visited Paris on 2026-03-14.",
                created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
            )
        )
        c_london = eng.append_evidence(
            Evidence(
                tenant_id=t_swap,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I visited London on 2025-01-10.",
                created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
            )
        )
        res_swap = eng.retrieve(
            "Did I visit London on 2026-03-14 and Paris on 2025-01-10?",
            tenant_id=t_swap,
            record_access=False,
        )
        assert res_swap.abstained, f"{backend} failed to abstain on swapped-date trap"

        res_legit = eng.retrieve(
            "Compare my trip to Paris on 2026-03-14 and London on 2025-01-10",
            tenant_id=t_swap,
            record_access=False,
        )
        assert not res_legit.abstained
        assert {c_paris, c_london}.issubset({h.id for h in res_legit.hits})

        # 3. Missing-second-date trap abstains
        eng.append_evidence(
            Evidence(
                tenant_id=t_miss,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice averaged 7.5 hours of sleep in March 2026.",
                created_at=datetime(2026, 3, 28, 15, 0, tzinfo=UTC),
            )
        )
        res_miss = eng.retrieve(
            "What was Alice's sleep in March 2026 vs April 2026?",
            tenant_id=t_miss,
            record_access=False,
        )
        assert res_miss.abstained, f"{backend} failed to abstain on missing second date"
    finally:
        eng.close()







# ---------------------------------------------------------------------------
# 9. Iteration 5 regressions: missing-CID / source-less LIMIT oracle,
#    generalized comparative time-windows, and multi-date subject/object/num
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_missing_cid_and_sourceless_summary_no_limit_oracle_and_clean_limit_k(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    try:
        # 1. Missing-CID assertion (all existing evidence rows clean) at k=1 and k=2
        t_miss_a = f"t_miss_a_{backend}_{uuid4().hex[:8]}"
        ev_open = eng.append_evidence(
            Evidence(
                tenant_id=t_miss_a,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="ProjectA " + " ".join(f"pad{i}" for i in range(40)),
                created_at=ts,
            )
        )
        eng.upsert_assertion(
            Assertion(
                tenant_id=t_miss_a,
                user_id="u1",
                subject="ProjectA",
                predicate="secretval",
                object="alpha99 beta99",
                source_evidence_cids=["f" * 64],
                confidence=0.99,
            )
        )
        a_open = eng.upsert_assertion(
            Assertion(
                tenant_id=t_miss_a,
                user_id="u1",
                subject="ProjectA",
                predicate="status",
                object="tok99",
                source_evidence_cids=[ev_open],
                confidence=0.95,
            )
        )
        rf_a = {"tenant_id": t_miss_a, "branch": "main", "role": "reader"}
        for k in (1, 2):
            hs = [
                h.id
                for h in eng.lexical_search(
                    "ProjectA secretval alpha99 beta99 tok99", k, rf_a
                )
            ]
            ho = [
                h.id
                for h in eng.lexical_search(
                    "ProjectA otherval gamma99 delta99 tok99", k, rf_a
                )
            ]
            assert hs == ho
            assert hs[0] == a_open

        # 2. Missing-CID derived summary at k=1 and k=2
        t_miss_d = f"t_miss_d_{backend}_{uuid4().hex[:8]}"
        eng.append_evidence(
            Evidence(
                tenant_id=t_miss_d,
                user_id="u1",
                actor="user",
                source_type="summary",
                content="ProjectB secretval alpha99 beta99",
                created_at=ts,
                metadata={
                    "summary": {
                        "status": "active",
                        "source_evidence_cids": ["f" * 64],
                    }
                },
            )
        )
        ev_pub_b = eng.append_evidence(
            Evidence(
                tenant_id=t_miss_d,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="ProjectB status tok99",
                created_at=ts,
            )
        )
        eng.upsert_assertion(
            Assertion(
                tenant_id=t_miss_d,
                user_id="u1",
                subject="ProjectB",
                predicate="note",
                object=" ".join(f"w{i}" for i in range(20)),
                source_evidence_cids=[ev_pub_b],
                confidence=0.5,
            )
        )
        rf_b = {"tenant_id": t_miss_d, "branch": "main", "role": "reader"}
        for k in (1, 2):
            hs = [
                h.id
                for h in eng.lexical_search(
                    "ProjectB secretval alpha99 beta99 tok99", k, rf_b
                )
            ]
            ho = [
                h.id
                for h in eng.lexical_search(
                    "ProjectB otherval gamma99 delta99 tok99", k, rf_b
                )
            ]
            assert hs == ho
            assert hs[0] == ev_pub_b

        # 3. Source-less consolidation-summary (metadata={} and metadata={"summary": {"status": "active"}})
        for idx, meta in enumerate(({}, {"summary": {"status": "active"}})):
            t_sl = f"t_sl_{idx}_{backend}_{uuid4().hex[:8]}"
            eng.append_evidence(
                Evidence(
                    tenant_id=t_sl,
                    user_id="u1",
                    actor="user",
                    source_type="consolidation-summary",
                    content="ProjectC secretval alpha99 beta99",
                    created_at=ts,
                    metadata=meta,
                )
            )
            ev_pub_c = eng.append_evidence(
                Evidence(
                    tenant_id=t_sl,
                    user_id="u1",
                    actor="user",
                    source_type="chat",
                    content="ProjectC status tok99",
                    created_at=ts,
                )
            )
            eng.upsert_assertion(
                Assertion(
                    tenant_id=t_sl,
                    user_id="u1",
                    subject="ProjectC",
                    predicate="note",
                    object=" ".join(f"w{i}" for i in range(20)),
                    source_evidence_cids=[ev_pub_c],
                    confidence=0.5,
                )
            )
            rf_c = {"tenant_id": t_sl, "branch": "main", "role": "reader"}
            for k in (1, 2):
                hs = [
                    h.id
                    for h in eng.lexical_search(
                        "ProjectC secretval alpha99 beta99 tok99", k, rf_c
                    )
                ]
                ho = [
                    h.id
                    for h in eng.lexical_search(
                        "ProjectC otherval gamma99 delta99 tok99", k, rf_c
                    )
                ]
                assert hs == ho
                assert hs[0] == ev_pub_c

        # 4. Clean tenant on PG retains LIMIT k + prepare=True
        if backend == "postgres":
            t_clean = f"t_clean_lim_{uuid4().hex[:8]}"
            ev_clean = eng.append_evidence(
                Evidence(
                    tenant_id=t_clean,
                    user_id="u1",
                    actor="user",
                    source_type="chat",
                    content="Clean alpha yesterday.",
                    created_at=ts,
                )
            )
            eng.upsert_assertion(
                Assertion(
                    tenant_id=t_clean,
                    user_id="u1",
                    subject="Clean",
                    predicate="tag",
                    object="alpha",
                    source_evidence_cids=[ev_clean],
                    confidence=0.95,
                )
            )
            seen_limits: list[tuple[Any, str]] = []
            orig_hot = eng._execute_hot_query

            def _spy_hot(cur: Any, sql: str, params: tuple[Any, ...]) -> Any:
                if "LIMIT %s" in sql:
                    seen_limits.append(
                        (
                            params[-1],
                            "evidence" if "FROM evidence" in sql else "assertions",
                        )
                    )
                return orig_hot(cur, sql, params)

            eng._execute_hot_query = _spy_hot  # type: ignore[method-assign]
            try:
                hits = eng.lexical_search(
                    "alpha", 3, {"tenant_id": t_clean, "branch": "main", "role": "reader"}
                )
                assert len(hits) == 2
                assert seen_limits == [(128, "evidence"), (64, "evidence"), (3, "assertions")]
            finally:
                eng._execute_hot_query = orig_hot  # type: ignore[method-assign]
    finally:
        eng.close()







def test_generalized_multi_period_comparative_query_time_window() -> None:
    now = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    for multi_q in (
        "What was Alice's sleep last month vs in March 2026?",
        "What did I renew last year vs in 2024?",
        "Did Alice attend the workshop yesterday vs on 2026-03-14?",
        "What happened yesterday vs on 2026-03-14?",
        "How many miles did Alice run 4 weeks ago vs 2 weeks ago?",
        "What did I do 2 weeks ago vs last week?",
        "What did I do 3 days ago vs yesterday?",
        "Did I renew my passport 3 days ago vs 5 days ago?",
        "What did Alice do last Monday vs this Monday?",
        "Did Alice sleep better in March than April?",
        "Did Alice sleep better in March than in April?",
    ):
        assert query_time_window(multi_q, now, query_timezone="UTC") is None, (
            f"Single window hijacked {multi_q!r}"
        )

    assert (
        query_time_window("What was Alice's sleep in March 2026?", now, query_timezone="UTC").label
        == "march 2026"
    )
    assert (
        query_time_window("What did I renew in 2025?", now, query_timezone="UTC").label
        == "2025"
    )
    assert (
        query_time_window("What happened yesterday?", now, query_timezone="UTC").label
        == "yesterday"
    )
    assert (
        query_time_window("How did Alice sleep in March?", now, query_timezone="UTC").label
        == "march"
    )


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_multi_date_shared_subject_with_companion_objects_and_numbers(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    try:
        # 1. Prepositional "with <Entity>" companions must not mis-split before "and"
        t_with = f"t_with_comp_{backend}_{uuid4().hex[:8]}"
        eng.append_evidence(
            Evidence(
                tenant_id=t_with,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice met with Bob on 2026-03-14.",
                created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_with,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice met with Carol on 2026-03-15.",
                created_at=datetime(2026, 3, 15, 15, 0, tzinfo=UTC),
            )
        )
        assert not eng.retrieve(
            "Did Alice meet on 2026-03-14 with Bob and on 2026-03-15 with Carol?",
            tenant_id=t_with,
            record_access=False,
        ).abstained
        # Swapped companion must abstain
        assert eng.retrieve(
            "Did Alice meet on 2026-03-14 with Carol and on 2026-03-15 with Bob?",
            tenant_id=t_with,
            record_access=False,
        ).abstained

        t_trip_with = f"t_trip_with_{backend}_{uuid4().hex[:8]}"
        eng.append_evidence(
            Evidence(
                tenant_id=t_trip_with,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I visited Paris on 2026-03-14 with Alice.",
                created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_trip_with,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I visited London on 2025-01-10 with Bob.",
                created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
            )
        )
        assert not eng.retrieve(
            "Did I visit Paris on 2026-03-14 with Alice and London on 2025-01-10 with Bob?",
            tenant_id=t_trip_with,
            record_access=False,
        ).abstained
        assert eng.retrieve(
            "Did I visit Paris on 2026-03-14 with Bob and London on 2025-01-10?",
            tenant_id=t_trip_with,
            record_access=False,
        ).abstained

        # 2. Shared leading subject inheritance across distinct objects/places
        t_subj_obj = f"t_subj_obj_{backend}_{uuid4().hex[:8]}"
        eng.append_evidence(
            Evidence(
                tenant_id=t_subj_obj,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice renewed her passport on 2026-03-14.",
                created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_subj_obj,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Bob renewed his visa on 2025-01-10.",
                created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
            )
        )
        assert eng.retrieve(
            "Did Alice renew her passport on 2026-03-14 and visa on 2025-01-10?",
            tenant_id=t_subj_obj,
            record_access=False,
        ).abstained

        t_subj_place = f"t_subj_place_{backend}_{uuid4().hex[:8]}"
        eng.append_evidence(
            Evidence(
                tenant_id=t_subj_place,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice visited London on 2026-03-14.",
                created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_subj_place,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Bob visited Paris on 2025-01-10.",
                created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
            )
        )
        assert eng.retrieve(
            "Did Alice visit London on 2026-03-14 and Paris on 2025-01-10?",
            tenant_id=t_subj_place,
            record_access=False,
        ).abstained

        # 3. Trailing "for <Entity>" and bare continuation after non-anchor topic
        t_tail = f"t_tail_{backend}_{uuid4().hex[:8]}"
        eng.append_evidence(
            Evidence(
                tenant_id=t_tail,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Bob averaged 7 hours of sleep in March 2026.",
                created_at=datetime(2026, 3, 20, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_tail,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice averaged 6 hours of sleep in April 2026.",
                created_at=datetime(2026, 4, 20, 15, 0, tzinfo=UTC),
            )
        )
        assert eng.retrieve(
            "Compare sleep in March 2026 vs April 2026 for Alice",
            tenant_id=t_tail,
            record_access=False,
        ).abstained

        t_bare = f"t_bare_{backend}_{uuid4().hex[:8]}"
        eng.append_evidence(
            Evidence(
                tenant_id=t_bare,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my visa on 2025-06-01.",
                created_at=datetime(2025, 6, 1, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_bare,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="I renewed my gym membership on 2026-02-01.",
                created_at=datetime(2026, 2, 1, 15, 0, tzinfo=UTC),
            )
        )
        assert eng.retrieve(
            "Did I renew my visa on 2025-06-01 and 2026-02-01?",
            tenant_id=t_bare,
            record_access=False,
        ).abstained

        # 4. Non-proper-noun objects and numeric values across two entities/dates
        t_obj_num = f"t_obj_num_{backend}_{uuid4().hex[:8]}"
        eng.append_evidence(
            Evidence(
                tenant_id=t_obj_num,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice bought a bike in March 2026.",
                created_at=datetime(2026, 3, 15, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_obj_num,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Bob bought a car in April 2026.",
                created_at=datetime(2026, 4, 15, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_obj_num,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice scored 50 points in March 2026.",
                created_at=datetime(2026, 3, 15, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_obj_num,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Bob scored 90 points in April 2026.",
                created_at=datetime(2026, 4, 15, 15, 0, tzinfo=UTC),
            )
        )
        assert eng.retrieve(
            "Did Alice buy a car in March 2026 and Bob buy a bike in April 2026?",
            tenant_id=t_obj_num,
            record_access=False,
        ).abstained
        assert not eng.retrieve(
            "Did Alice buy a bike in March 2026 and Bob buy a car in April 2026?",
            tenant_id=t_obj_num,
            record_access=False,
        ).abstained
        assert eng.retrieve(
            "Did Alice score 90 in March 2026 and Bob score 50 in April 2026?",
            tenant_id=t_obj_num,
            record_access=False,
        ).abstained
        assert not eng.retrieve(
            "Did Alice score 50 in March 2026 and Bob score 90 in April 2026?",
            tenant_id=t_obj_num,
            record_access=False,
        ).abstained

        # 5. Comparative adverbs ("well" / "poorly") do not force false abstention
        t_adv = f"t_adv_{backend}_{uuid4().hex[:8]}"
        eng.append_evidence(
            Evidence(
                tenant_id=t_adv,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice averaged 7.5 hours of sleep in March 2026.",
                created_at=datetime(2026, 3, 20, 15, 0, tzinfo=UTC),
            )
        )
        eng.append_evidence(
            Evidence(
                tenant_id=t_adv,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Alice averaged 4.5 hours of sleep in April 2026.",
                created_at=datetime(2026, 4, 20, 15, 0, tzinfo=UTC),
            )
        )
        assert not eng.retrieve(
            "Did Alice sleep well in March 2026 vs poorly in April 2026?",
            tenant_id=t_adv,
            record_access=False,
        ).abstained
    finally:
        eng.close()







@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_lexical_search_keyset_refill_custody_lineage_redaction_and_confidence_parity(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    try:
        # 1. Assertion citing non-derived evidence with derived_source_custody='incomplete' at k=1,2
        t_dsc = f"t_dsc_{backend}_{uuid4().hex[:8]}"
        ev_inc = eng.append_evidence(
            Evidence(
                tenant_id=t_dsc,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Irrelevant",
                metadata={"derived_source_custody": "incomplete"},
                created_at=ts,
            )
        )
        ev_open = eng.append_evidence(
            Evidence(
                tenant_id=t_dsc,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="ProjectZ " + " ".join(f"pad{i}" for i in range(40)),
                created_at=ts,
            )
        )
        eng.upsert_assertion(
            Assertion(
                tenant_id=t_dsc,
                user_id="u1",
                subject="ProjectZ",
                predicate="secretval",
                object="alpha99 beta99",
                source_evidence_cids=[ev_inc],
                confidence=0.99,
            )
        )
        a_open = eng.upsert_assertion(
            Assertion(
                tenant_id=t_dsc,
                user_id="u1",
                subject="ProjectZ",
                predicate="status",
                object="tok99",
                source_evidence_cids=[ev_open],
                confidence=0.95,
            )
        )
        rf_dsc = {"tenant_id": t_dsc, "branch": "main", "role": "reader"}
        for k in (1, 2):
            hs = [
                h.id
                for h in eng.lexical_search(
                    "ProjectZ secretval alpha99 beta99 tok99", k, rf_dsc
                )
            ]
            ho = [
                h.id
                for h in eng.lexical_search(
                    "ProjectZ otherval gamma99 delta99 tok99", k, rf_dsc
                )
            ]
            assert hs == ho
            assert hs[0] == a_open

        # 2. Malformed lineage metadata on non-derived cited evidence at k=1,2
        for case_idx, bad_meta in enumerate(
            (
                {"source_evidence_cids": "not-a-list"},
                {"source_evidence_cids": [""]},
                {"summary": "not-a-dict"},
            )
        ):
            t_mal = f"t_mal_{case_idx}_{backend}_{uuid4().hex[:8]}"
            ev_mal = eng.append_evidence(
                Evidence(
                    tenant_id=t_mal,
                    user_id="u1",
                    actor="user",
                    source_type="chat",
                    content="Irrelevant",
                    metadata=bad_meta,
                    created_at=ts,
                )
            )
            ev_open_m = eng.append_evidence(
                Evidence(
                    tenant_id=t_mal,
                    user_id="u1",
                    actor="user",
                    source_type="chat",
                    content="ProjectM " + " ".join(f"pad{i}" for i in range(40)),
                    created_at=ts,
                )
            )
            eng.upsert_assertion(
                Assertion(
                    tenant_id=t_mal,
                    user_id="u1",
                    subject="ProjectM",
                    predicate="secretval",
                    object="alpha99 beta99",
                    source_evidence_cids=[ev_mal],
                    confidence=0.99,
                )
            )
            a_open_m = eng.upsert_assertion(
                Assertion(
                    tenant_id=t_mal,
                    user_id="u1",
                    subject="ProjectM",
                    predicate="status",
                    object="tok99",
                    source_evidence_cids=[ev_open_m],
                    confidence=0.95,
                )
            )
            rf_mal = {"tenant_id": t_mal, "branch": "main", "role": "reader"}
            for k in (1, 2):
                hs_m = [
                    h.id
                    for h in eng.lexical_search(
                        "ProjectM secretval alpha99 beta99 tok99", k, rf_mal
                    )
                ]
                ho_m = [
                    h.id
                    for h in eng.lexical_search(
                        "ProjectM otherval gamma99 delta99 tok99", k, rf_mal
                    )
                ]
                assert hs_m == ho_m
                assert hs_m[0] == a_open_m

        # 3. Multi-batch keyset refill across > k unreadable rows with identical ts_rank_cd scores
        t_refill = f"t_refill_{backend}_{uuid4().hex[:8]}"
        for idx in range(6):
            eng.append_evidence(
                Evidence(
                    tenant_id=t_refill,
                    user_id="u1",
                    actor="user",
                    source_type="chat",
                    content=f"Quartz refilltoken item{idx}",
                    access_policy={"restricted": True},
                    created_at=ts,
                )
            )
        ev_valid = eng.append_evidence(
            Evidence(
                tenant_id=t_refill,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Quartz refilltoken visible",
                created_at=ts,
            )
        )
        for idx in range(6):
            eng.upsert_assertion(
                Assertion(
                    tenant_id=t_refill,
                    user_id="u1",
                    subject="Quartz",
                    predicate="refilltoken",
                    object=f"blocked{idx}",
                    source_evidence_cids=[ev_valid],
                    access_policy={"restricted": True},
                    confidence=0.95,
                )
            )
        a_valid = eng.upsert_assertion(
            Assertion(
                tenant_id=t_refill,
                user_id="u1",
                subject="Quartz",
                predicate="refilltoken",
                object="open",
                source_evidence_cids=[ev_valid],
                confidence=0.95,
            )
        )
        refill_hits = eng.lexical_search(
            "Quartz refilltoken",
            1,
            {"tenant_id": t_refill, "branch": "main", "role": "reader"},
        )
        assert len(refill_hits) == 1
        assert refill_hits[0].id in {ev_valid, a_valid}
        refill_hits_2 = eng.lexical_search(
            "Quartz refilltoken",
            2,
            {"tenant_id": t_refill, "branch": "main", "role": "reader"},
        )
        assert {h.id for h in refill_hits_2} == {ev_valid, a_valid}

        # 4. Assertion weighted_score ordering inversion (lower lexical tf, higher confidence)
        t_conf = f"t_conf_{backend}_{uuid4().hex[:8]}"
        ev_conf = eng.append_evidence(
            Evidence(
                tenant_id=t_conf,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="anchor",
                created_at=ts,
            )
        )
        a_low_conf = eng.upsert_assertion(
            Assertion(
                tenant_id=t_conf,
                user_id="u1",
                subject="ConfQ",
                predicate="note_low",
                object="alpha alpha alpha",
                source_evidence_cids=[ev_conf],
                confidence=0.10,
            )
        )
        a_high_conf = eng.upsert_assertion(
            Assertion(
                tenant_id=t_conf,
                user_id="u1",
                subject="ConfQ",
                predicate="note_high",
                object="alpha",
                source_evidence_cids=[ev_conf],
                confidence=0.99,
            )
        )
        top_conf = eng.lexical_search(
            "ConfQ alpha", 1, {"tenant_id": t_conf, "branch": "main", "role": "reader"}
        )
        if backend == "postgres":
            assert [h.id for h in top_conf] == [a_high_conf]
        else:
            assert [h.id for h in top_conf] == [a_low_conf]
        both_conf = eng.lexical_search(
            "ConfQ alpha", 2, {"tenant_id": t_conf, "branch": "main", "role": "reader"}
        )
        assert {h.id for h in both_conf} == {a_low_conf, a_high_conf}

        # 5. Mixed redaction (evidence redacted, assertion unredacted & vice versa) + invalid role='admin'
        t_mix = f"t_mix_{backend}_{uuid4().hex[:8]}"
        ev_red = eng.append_evidence(
            Evidence(
                tenant_id=t_mix,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Cobalt publicnote; secret: hidden_tok_ev",
                access_policy={
                    "tenant": t_mix,
                    "redact_fields": ["secret"],
                    "min_role_for_raw": "operator",
                },
                created_at=ts,
            )
        )
        ev_src_open = eng.append_evidence(
            Evidence(
                tenant_id=t_mix,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Cobalt source open",
                created_at=ts,
            )
        )
        a_open_mix = eng.upsert_assertion(
            Assertion(
                tenant_id=t_mix,
                user_id="u1",
                subject="Cobalt",
                predicate="publicnote",
                object="visible_as",
                source_evidence_cids=[ev_src_open],
                confidence=0.95,
            )
        )
        reader_secret = eng.lexical_search(
            "hidden_tok_ev", 2, {"tenant_id": t_mix, "branch": "main", "role": "reader"}
        )
        assert reader_secret == []
        reader_pub = eng.lexical_search(
            "Cobalt publicnote",
            2,
            {"tenant_id": t_mix, "branch": "main", "role": "reader"},
        )
        assert {h.id for h in reader_pub} == {ev_red, a_open_mix}
        assert all("hidden_tok_ev" not in h.text for h in reader_pub)
        op_secret = eng.lexical_search(
            "hidden_tok_ev",
            2,
            {"tenant_id": t_mix, "branch": "main", "role": "operator"},
        )
        assert [h.id for h in op_secret] == [ev_red]
        assert (
            eng.lexical_search(
                "Cobalt publicnote",
                2,
                {"tenant_id": t_mix, "branch": "main", "role": "admin"},
            )
            == []
        )

        # 6. Benign access_policy={"tenant": t} on PG keeps LIMIT k + prepare=True in 1 query/table
        if backend == "postgres":
            t_benign = f"t_benign_lim_{uuid4().hex[:8]}"
            ev_b = eng.append_evidence(
                Evidence(
                    tenant_id=t_benign,
                    user_id="u1",
                    actor="user",
                    source_type="chat",
                    content="Benign alpha policy yesterday.",
                    access_policy={"tenant": t_benign},
                    created_at=ts,
                )
            )
            eng.upsert_assertion(
                Assertion(
                    tenant_id=t_benign,
                    user_id="u1",
                    subject="Benign",
                    predicate="tag",
                    object="alpha",
                    source_evidence_cids=[ev_b],
                    access_policy={"tenant": t_benign},
                    confidence=0.95,
                )
            )
            seen_calls: list[tuple[Any, str]] = []
            orig_hot = eng._execute_hot_query

            def _spy_benign(cur: Any, sql: str, params: tuple[Any, ...]) -> Any:
                if "LIMIT %s" in sql:
                    seen_calls.append(
                        (
                            params[-1],
                            "evidence" if "FROM evidence" in sql else "assertions",
                        )
                    )
                return orig_hot(cur, sql, params)

            eng._execute_hot_query = _spy_benign  # type: ignore[method-assign]
            try:
                hits_b = eng.lexical_search(
                    "alpha",
                    3,
                    {"tenant_id": t_benign, "branch": "main", "role": "reader"},
                )
                assert len(hits_b) == 2
                assert seen_calls == [(128, "evidence"), (64, "evidence"), (3, "assertions")]
            finally:
                eng._execute_hot_query = orig_hot  # type: ignore[method-assign]
    finally:
        eng.close()







def test_query_time_window_unified_comparative_and_single_period_matrix() -> None:
    now = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)
    must_be_none = (
        "How did Alice sleep March 2026 vs last month?",
        "How did Alice's sleep in March 2026 vs last month?",
        "How did Alice's sleep in March 2026 compare to April?",
        "How did Alice's sleep in April 2026 compare to March?",
        "What was Alice's sleep last month compared to March?",
        "How did Alice sleep in March compare to April?",
        "How did Alice's scores in 2025 compare with 2024?",
        "Did Alice sleep better in March 2026 than in the previous month?",
        "Did Alice sleep better last month than the month before?",
        "Did Alice sleep better in March 2026 than she did last April?",
        "What was Alice's sleep last month compared to that of March?",
        "Was Alice's sleep in March 2026 better than April's?",
        "Relative to April, how did Alice sleep in March 2026?",
        "In contrast to April, how did Alice sleep in March 2026?",
        "As opposed to April, how did Alice sleep in March 2026?",
        "Compared to April, how did Alice sleep in March 2026?",
        "Unlike April, how did Alice sleep in March 2026?",
        "Did Alice's sleep in March 2026 exceed April?",
        "How did Alice's sleep in March 2026 stack up against April?",
        "Did Alice's sleep in March 2026 outperform April?",
        "Did Alice's sleep in March 2026 exceed what she logged during that whole month April?",
        "What did Alice do in March 2026? Relative to April, how did she sleep?",
        "How did Alice sleep from March 2026 to April?",
        "How many workshops did I attend across March and April?",
        "What did I do in 2024, 2025?",
        "What did I do in 2024 / 2025?",
        "Did I renew my passport in March 14th, 2026?",
        "May I ask about 2025?",
        "Did Alice sleep better in March 2026 than April did?",
        "Did Alice run farther in March 2026 than April had?",
        "Was Alice's sleep worse in March 2026 than June was?",
        "What did Alice do in March 2026? Compare that to April.",
        "How much did Alice sleep in March 2026? That exceeded April.",
        "Did Alice sleep well in March 2026? Was it better than April?",
    )
    for query in must_be_none:
        assert query_time_window(query, now, query_timezone="UTC") is None, (
            f"Expected None for {query!r}"
        )

    must_be_single = (
        ("What happened in March and why?", "march"),
        ("How did Alice sleep in March 2026?", "march 2026"),
        ("What happened yesterday and why?", "yesterday"),
        ("What happened yesterday and may I ask why?", "yesterday"),
        ("What happened yesterday and may someone help?", "yesterday"),
        ("What happened in March 2026 and may anyone ask why?", "march 2026"),
        ("What happened in March 2026 and may everyone know?", "march 2026"),
        ("What happened in March 2026 and may this help?", "march 2026"),
        ("What happened in March 2026 and may Alice ask why?", "march 2026"),
        ("What happened in March 2026 and may the user ask why?", "march 2026"),
        ("What happened in March 2026 and may a person ask why?", "march 2026"),
        ("May I ask what happened in 2025?", "2025"),
        ("Did Alice march in the parade in 2025?", "2025"),
        ("What did I do in March 2026 to march in the parade?", "march 2026"),
        ("What did June say yesterday?", "yesterday"),
        ("Did I buy a gift for April yesterday?", "yesterday"),
        ("What did I spend 2025 dollars on yesterday?", "yesterday"),
        ("What did I do in room 2024 yesterday?", "yesterday"),
        ("Did Alice sleep better in March 2026 than she may remember?", "march 2026"),
        ("Did Alice sleep better in March 2026 than June thinks?", "march 2026"),
        ("Did Alice sleep better in March 2026 than June expected?", "march 2026"),
        ("Did Alice sleep better in March 2026 than June logged?", "march 2026"),
        ("Did Alice sleep better in March 2026 than June claims?", "march 2026"),
        ("Did Alice sleep better in March 2026 than June hopes?", "march 2026"),
        ("Did Alice sleep better in March 2026 than June suspects?", "march 2026"),
        ("Did Alice sleep better in March 2026 than June reports?", "march 2026"),
        ("Did Alice sleep better in March 2026 than June estimates?", "march 2026"),
        ("Did Alice sleep better in March 2026 than June predicts?", "march 2026"),
        ("What did I say in March 2026 to April?", "march 2026"),
    )
    for query, expected_label in must_be_single:
        win = query_time_window(query, now, query_timezone="UTC")
        assert win is not None and win.label == expected_label, (
            f"Expected label {expected_label!r} for {query!r}, got {win!r}"
        )


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_multi_date_unified_clause_parser_regression_matrix(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    d1 = datetime(2026, 3, 14, 15, 0, tzinfo=UTC)
    d2 = datetime(2026, 3, 15, 15, 0, tzinfo=UTC)
    d3 = datetime(2025, 1, 10, 15, 0, tzinfo=UTC)
    d_jun = datetime(2025, 6, 1, 15, 0, tzinfo=UTC)
    d_feb = datetime(2026, 2, 1, 15, 0, tzinfo=UTC)
    d_mar = datetime(2026, 3, 20, 15, 0, tzinfo=UTC)
    d_apr = datetime(2026, 4, 20, 15, 0, tzinfo=UTC)
    try:
        cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
            (
                "same_object_bike_trap",
                [
                    ("Alice bought a bike in March 2026.", d_mar),
                    ("Bob bought a car in April 2026.", d_apr),
                ],
                "Did Alice buy a bike in March 2026 and Bob buy a bike in April 2026?",
                True,
            ),
            (
                "single_distinctive_object_with_go_trap",
                [
                    ("Alice bought a bike in March 2026.", d_mar),
                    ("Bob went to Paris in April 2026 after seeing a car.", d_apr),
                ],
                "Did Alice buy a car in March 2026 and Bob go to Paris in April 2026?",
                True,
            ),
            (
                "bare_continuation_third_person_bike_trap",
                [
                    ("Alice bought a bike on 2025-06-01.", d_jun),
                    ("Alice bought a car on 2026-02-01.", d_feb),
                ],
                "Did Alice buy a bike on 2025-06-01 and 2026-02-01?",
                True,
            ),
            (
                "bare_continuation_third_person_bike_ok",
                [
                    ("Alice bought a bike on 2025-06-01.", d_jun),
                    ("Alice bought a bike on 2026-02-01.", d_feb),
                ],
                "Did Alice buy a bike on 2025-06-01 and 2026-02-01?",
                False,
            ),
            (
                "bare_continuation_multiword_driver_license_trap",
                [
                    ("I renewed my driver license on 2025-06-01.", d_jun),
                    ("I renewed my software license on 2026-02-01.", d_feb),
                ],
                "Did I renew my driver license on 2025-06-01 and 2026-02-01?",
                True,
            ),
            (
                "bare_continuation_multiword_driver_license_ok",
                [
                    ("I renewed my driver license on 2025-06-01.", d_jun),
                    ("I renewed my driver license on 2026-02-01.", d_feb),
                ],
                "Did I renew my driver license on 2025-06-01 and 2026-02-01?",
                False,
            ),
            (
                "post_entity_pp_cafe_trap",
                [
                    ("Alice met Bob on 2026-03-14.", d1),
                    ("Bob met Carol at the cafe on 2026-03-15.", d2),
                ],
                "Did Alice meet Bob on 2026-03-14 and Carol at the cafe on 2026-03-15?",
                True,
            ),
            (
                "post_entity_pp_cafe_ok",
                [
                    ("Alice met Bob on 2026-03-14.", d1),
                    ("Alice met Carol at the cafe on 2026-03-15.", d2),
                ],
                "Did Alice meet Bob on 2026-03-14 and Carol at the cafe on 2026-03-15?",
                False,
            ),
            (
                "post_entity_pp_train_trap",
                [
                    ("Alice visited London on 2026-03-14.", d1),
                    ("Bob visited Paris by train on 2025-01-10.", d3),
                ],
                "Did Alice visit London on 2026-03-14 and Paris by train on 2025-01-10?",
                True,
            ),
            (
                "post_entity_adverb_twice_trap",
                [
                    ("Alice visited London on 2026-03-14.", d1),
                    ("Bob visited Paris twice on 2025-01-10.", d3),
                ],
                "Did Alice visit London on 2026-03-14 and Paris twice on 2025-01-10?",
                True,
            ),
            (
                "gapping_go_to_paris_ok",
                [
                    ("Alice went to London on 2026-03-14.", d1),
                    ("Bob went to Paris on 2025-01-10.", d3),
                ],
                "Did Alice go to London on 2026-03-14 and Bob to Paris on 2025-01-10?",
                False,
            ),
            (
                "gapping_attend_ok",
                [
                    ("Alice attended on 2026-03-14.", d1),
                    ("Bob attended on 2026-03-15.", d2),
                ],
                "Did Alice attend on 2026-03-14 and Bob on 2026-03-15?",
                False,
            ),
            (
                "trailing_for_alice_wrong_topic_trap",
                [
                    ("Alice ran 5 miles in March 2026.", d_mar),
                    ("Alice averaged 6 hours of sleep in April 2026.", d_apr),
                ],
                "Compare sleep in March 2026 vs April 2026 for Alice",
                True,
            ),
            (
                "possessive_sleep_wrong_topic_trap",
                [
                    ("Alice ran 5 miles in March 2026.", d_mar),
                    ("Alice averaged 6 hours of sleep in April 2026.", d_apr),
                ],
                "Compare Alice's sleep in March 2026 vs April 2026",
                True,
            ),
            (
                "trailing_for_alice_with_clause0_pp_place_ok",
                [
                    ("Alice visited London in March 2026.", d_mar),
                    ("Alice visited London in April 2026.", d_apr),
                ],
                "Compare visits to London in March 2026 vs April 2026 for Alice",
                False,
            ),
            (
                "trailing_for_alice_with_clause0_pp_place_trap",
                [
                    ("Bob visited London in March 2026.", d_mar),
                    ("Alice visited London in April 2026.", d_apr),
                ],
                "Compare visits to London in March 2026 vs April 2026 for Alice",
                True,
            ),
            (
                "compare_with_bob_to_her_meeting_ok",
                [
                    ("Alice had a meeting with Bob on 2026-03-14.", d1),
                    ("Alice had a meeting with Carol on 2026-03-15.", d2),
                ],
                "Compare Alice's meeting on 2026-03-14 with Bob to her meeting on 2026-03-15 with Carol",
                False,
            ),
            (
                "compare_with_bob_to_carols_meeting_ok",
                [
                    ("Alice had a meeting with Bob on 2026-03-14.", d1),
                    ("Carol had a meeting with Dave on 2026-03-15.", d2),
                ],
                "Compare Alice's meeting on 2026-03-14 with Bob to Carol's meeting on 2026-03-15 with Dave",
                False,
            ),
            (
                "compare_to_paris_with_her_trip_ok",
                [
                    ("Alice took a trip to Paris on 2026-03-14.", d1),
                    ("Alice took a trip to London on 2025-01-10.", d3),
                ],
                "Compare Alice's trip on 2026-03-14 to Paris with her trip on 2025-01-10 to London",
                False,
            ),
            (
                "contrasting_non_light_verbs_swapped_trap",
                [
                    ("Alice drove to Paris on 2026-03-14.", d1),
                    ("Alice flew to London on 2025-01-10.", d3),
                ],
                "Did Alice fly to Paris on 2026-03-14 and drive to London on 2025-01-10?",
                True,
            ),
            (
                "three_date_place_trap",
                [
                    ("Alice visited London on 2025-01-10.", d3),
                    ("Bob visited Paris on 2025-06-15.", datetime(2025, 6, 15, 15, 0, tzinfo=UTC)),
                    ("Alice visited Rome on 2026-03-14.", d1),
                ],
                "Did Alice visit London on 2025-01-10, Paris on 2025-06-15, and Rome on 2026-03-14?",
                True,
            ),
            (
                "than_bob_ran_trap",
                [
                    ("Alice ran 10 miles in March 2026 and Bob ran 2 miles in March 2026.", d_mar),
                    ("Alice ran 8 miles in April 2026.", d_apr),
                ],
                "Did Alice run more miles in March 2026 than Bob ran in April 2026?",
                True,
            ),
            (
                "than_charlie_did_ok",
                [
                    ("Alice slept 8 hours on 2026-03-14.", d1),
                    ("Charlie slept 6 hours on 2026-03-15.", d2),
                ],
                "Did Alice sleep better on 2026-03-14 than Charlie did on 2026-03-15?",
                False,
            ),
            (
                "but_bob_visited_ok",
                [
                    ("Alice visited Paris on 2026-03-14.", d1),
                    ("Bob visited London on 2026-03-15.", d2),
                ],
                "Did Alice visit Paris on 2026-03-14 but Bob visited London on 2026-03-15?",
                False,
            ),
            (
                "how_far_run_ok",
                [
                    ("Alice ran 5 miles on 2026-03-14.", d1),
                    ("Alice ran 3 miles on 2026-03-15.", d2),
                ],
                "How far did Alice run on 2026-03-14 vs 2026-03-15?",
                False,
            ),
            (
                "more_miles_than_ok",
                [
                    ("Alice ran 5 miles on 2026-03-14.", d1),
                    ("Alice ran 3 miles on 2026-03-15.", d2),
                ],
                "Did Alice run more miles on 2026-03-14 than on 2026-03-15?",
                False,
            ),
            (
                "possessive_object_carol_studio_trap",
                [
                    ("Alice visited Bob's office on 2026-03-14.", d1),
                    ("Eve visited Carol's studio on 2026-03-15.", d2),
                ],
                "Did Alice visit Bob's office on 2026-03-14 and Carol's studio on 2026-03-15?",
                True,
            ),
            (
                "with_bob_and_carol_to_her_meeting_ok",
                [
                    ("Alice had a meeting with Bob and Carol on 2026-03-14.", d1),
                    ("Alice had a meeting with Dave on 2026-03-15.", d2),
                ],
                "Compare Alice's meeting on 2026-03-14 with Bob and Carol to her meeting on 2026-03-15 with Dave",
                False,
            ),
            (
                "irregular_swim_swam_ok",
                [
                    ("Alice swam in March 2026.", d_mar),
                    ("Alice swam in April 2026.", d_apr),
                ],
                "Did Alice swim in March 2026 vs April 2026?",
                False,
            ),
            (
                "same_non_light_pred_fly_vs_drove_trap",
                [
                    ("Alice drove to Paris on 2026-03-14.", d1),
                    ("Bob drove to London on 2025-01-10.", d3),
                ],
                "Did Alice fly to Paris on 2026-03-14 and Bob fly to London on 2025-01-10?",
                True,
            ),
            (
                "non_light_fly_vs_light_go_trap",
                [
                    ("Alice drove to Paris on 2026-03-14.", d1),
                    ("Bob went to London on 2025-01-10.", d3),
                ],
                "Did Alice fly to Paris on 2026-03-14 and Bob go to London on 2025-01-10?",
                True,
            ),
            (
                "homograph_red_book_vs_red_shirt_trap",
                [
                    ("Alice bought a red book in March 2026.", d_mar),
                    ("Bob bought a red shirt in April 2026.", d_apr),
                ],
                "Did Alice buy a red book in March 2026 and Bob buy a red book in April 2026?",
                True,
            ),
            (
                "compare_april_to_march_missing_march_trap",
                [
                    ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
                ],
                "How did Alice's sleep in April 2026 compare to March?",
                True,
            ),
            # Iteration 8 structural regression cases
            (
                "np_unenumerated_gold_ring_vs_watch_trap",
                [
                    ("Alice bought a gold ring in March 2026.", d_mar),
                    ("Bob bought a gold watch in April 2026.", d_apr),
                ],
                "Did Alice buy a gold ring in March 2026 and Bob buy a gold ring in April 2026?",
                True,
            ),
            (
                "np_unenumerated_kitchen_sink_vs_table_trap",
                [
                    ("Alice bought a kitchen sink in March 2026.", d_mar),
                    ("Bob bought a kitchen table in April 2026.", d_apr),
                ],
                "Did Alice buy a kitchen sink in March 2026 and Bob buy a kitchen sink in April 2026?",
                True,
            ),
            (
                "np_unenumerated_walking_stick_vs_cane_trap",
                [
                    ("Alice bought a walking stick in March 2026.", d_mar),
                    ("Bob bought a walking cane in April 2026.", d_apr),
                ],
                "Did Alice buy a walking stick in March 2026 and Bob buy a walking stick in April 2026?",
                True,
            ),
            (
                "np_unenumerated_busy_schedule_vs_week_trap",
                [
                    ("Alice kept a busy schedule in March 2026.", d_mar),
                    ("Bob kept a busy week in April 2026.", d_apr),
                ],
                "Did Alice keep a busy schedule in March 2026 and Bob keep a busy schedule in April 2026?",
                True,
            ),
            (
                "np_numeral_two_red_books_vs_shirts_trap",
                [
                    ("Alice got two red books and kept a pen in March 2026.", d_mar),
                    ("Bob got two red shirts and kept a pen in April 2026.", d_apr),
                ],
                "Did Alice get two red books and keep a pen in March 2026 and Bob get two red books and keep a pen in April 2026?",
                True,
            ),
            (
                "multi_non_light_choose_to_fly_vs_drive_trap",
                [
                    ("Alice chose to drive to Paris on 2026-03-14.", d1),
                    ("Bob chose to drive to London on 2025-01-10.", d3),
                ],
                "Did Alice choose to fly to Paris on 2026-03-14 and Bob choose to fly to London on 2025-01-10?",
                True,
            ),
            (
                "multi_non_light_forget_to_bring_vs_leave_trap",
                [
                    ("Alice forgot to leave her passport in March 2026.", d_mar),
                    ("Bob forgot to leave his passport in April 2026.", d_apr),
                ],
                "Did Alice forget to bring her passport in March 2026 and Bob forget to bring his passport in April 2026?",
                True,
            ),
            (
                "comparative_than_bob_with_bare_measure_object_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Bob ran 8 miles in April 2026.", d_apr),
                ],
                "Did Alice run more miles in March 2026 than Bob in April 2026?",
                False,
            ),
            (
                "comparative_than_bob_with_bare_measure_object_trap",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Alice ran 8 miles in April 2026.", d_apr),
                ],
                "Did Alice run more miles in March 2026 than Bob in April 2026?",
                True,
            ),
            (
                "and_bob_bare_entity_object_continuation_ok",
                [
                    ("Alice met Carol in March 2026.", d_mar),
                    ("Alice met Bob in April 2026.", d_apr),
                ],
                "Did Alice meet Carol in March 2026 and Bob in April 2026?",
                False,
            ),
            (
                "and_bob_bare_entity_object_continuation_trap",
                [
                    ("Alice met Carol in March 2026.", d_mar),
                    ("Bob met Carol in April 2026.", d_apr),
                ],
                "Did Alice meet Carol in March 2026 and Bob in April 2026?",
                True,
            ),
            (
                "possessive_prep_companion_does_not_block_c1_possessive_subj_ok",
                [
                    ("Alice had a meeting with Bob's team on 2026-03-14.", d1),
                    ("Carol had a meeting with Dave's team on 2026-03-15.", d2),
                ],
                "Compare Alice's meeting with Bob's team on 2026-03-14 to Carol's meeting with Dave's team on 2026-03-15",
                False,
            ),
            (
                "quantifier_more_than_5_miles_vs_3_miles_ok",
                [
                    ("Alice ran more than 5 miles on 2026-03-14.", d1),
                    ("Alice ran 3 miles on 2026-03-15.", d2),
                ],
                "Did Alice run on 2026-03-14 more than 5 miles vs 3 miles on 2026-03-15?",
                False,
            ),
            (
                "priority2_nested_pp_to_meeting_with_dave_trap",
                [
                    ("Alice had a meeting with Bob and Carol on 2026-03-14.", d1),
                    ("Alice had lunch with Dave on 2026-03-15.", d2),
                ],
                "Compare Alice's meeting on 2026-03-14 with Bob and Carol to the meeting with Dave on 2026-03-15",
                True,
            ),
            (
                "priority2_nested_pp_with_bobs_visit_to_london_ok",
                [
                    ("Alice visited Paris on 2026-03-14.", d1),
                    ("Bob visited London on 2026-03-15.", d2),
                ],
                "Compare Alice's visit to Paris on 2026-03-14 with Bob's visit to London on 2026-03-15",
                False,
            ),
            (
                "three_date_prev_subject_inheritance_ok",
                [
                    ("Alice bought a bike on 2026-03-14.", d1),
                    ("Bob bought a car on 2026-03-15.", d2),
                    ("Bob bought a helmet on 2026-03-16.", datetime(2026, 3, 16, 15, 0, tzinfo=UTC)),
                ],
                "Did Alice buy a bike on 2026-03-14, and did Bob buy a car on 2026-03-15 and a helmet on 2026-03-16?",
                False,
            ),
            (
                "three_date_prev_subject_inheritance_trap",
                [
                    ("Alice bought a bike on 2026-03-14.", d1),
                    ("Bob bought a car on 2026-03-15.", d2),
                    ("Alice bought a helmet on 2026-03-16.", datetime(2026, 3, 16, 15, 0, tzinfo=UTC)),
                ],
                "Did Alice buy a bike on 2026-03-14, and did Bob buy a car on 2026-03-15 and a helmet on 2026-03-16?",
                True,
            ),
            (
                "cross_predicate_instead_of_flying_no_object_leak_ok",
                [
                    ("Alice took the train on 2026-03-14.", d1),
                    ("Alice flew on 2026-03-15.", d2),
                ],
                "Did Alice take the train on 2026-03-14 instead of flying on 2026-03-15?",
                False,
            ),
            (
                "sentence_initial_relative_to_april_ok",
                [
                    ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
                    ("Alice averaged 7 hours of sleep in March 2026.", d_mar),
                ],
                "Relative to April 2026, how did Alice sleep in March 2026?",
                False,
            ),
            (
                "sentence_initial_compared_to_april_ok",
                [
                    ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
                    ("Alice averaged 7 hours of sleep in March 2026.", d_mar),
                ],
                "Compared to April 2026, how did Alice sleep in March 2026?",
                False,
            ),
            (
                "sentence_initial_unlike_april_ok",
                [
                    ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
                    ("Alice averaged 7 hours of sleep in March 2026.", d_mar),
                ],
                "Unlike April 2026, how did Alice sleep in March 2026?",
                False,
            ),
            # Iteration 9 structural regression cases (Tasks 1-14)
            (
                "det_subject_the_team_get_ok",
                [
                    ("The team received a bike in March 2026.", d_mar),
                    ("The team received a car in April 2026.", d_apr),
                ],
                "Did the team get a bike in March 2026 and the team get a car in April 2026?",
                False,
            ),
            (
                "det_subject_the_boy_go_girl_fly_ok",
                [
                    ("The boy traveled to Paris in March 2026.", d_mar),
                    ("The girl flew to London in April 2026.", d_apr),
                ],
                "Did the boy go to Paris in March 2026 and the girl fly to London in April 2026?",
                False,
            ),
            (
                "post_verb_np_homograph_red_rose_trap",
                [
                    ("Alice bought a red rose in March 2026.", d_mar),
                    ("Bob rose early and bought a red tulip in April 2026.", d_apr),
                ],
                "Did Alice buy a red rose in March 2026 and Bob buy a red rose in April 2026?",
                True,
            ),
            (
                "post_verb_np_homograph_red_rose_ok",
                [
                    ("Alice bought a red rose in March 2026.", d_mar),
                    ("Bob bought a red rose in April 2026.", d_apr),
                ],
                "Did Alice buy a red rose in March 2026 and Bob buy a red rose in April 2026?",
                False,
            ),
            (
                "post_verb_np_homograph_hand_saw_trap",
                [
                    ("Alice bought a hand saw in March 2026.", d_mar),
                    ("Bob saw Alice and bought a hand drill in April 2026.", d_apr),
                ],
                "Did Alice buy a hand saw in March 2026 and Bob buy a hand saw in April 2026?",
                True,
            ),
            (
                "ing_stem_swimming_ok",
                [
                    ("Alice bought a car on 2026-03-14.", d1),
                    ("Alice went swimming on 2026-03-15.", d2),
                ],
                "Did Alice buy a car on 2026-03-14 before swimming on 2026-03-15?",
                False,
            ),
            (
                "ing_stem_running_swimming_ok",
                [
                    ("Alice was running on 2026-03-14.", d1),
                    ("Alice was swimming on 2026-03-15.", d2),
                ],
                "Did Alice run on 2026-03-14 and swim on 2026-03-15?",
                False,
            ),
            (
                "gerund_rather_than_calling_ok",
                [
                    ("Alice met Bob on 2026-03-14.", d1),
                    ("Alice called Carol on 2026-03-15.", d2),
                ],
                "Did Alice meet Bob on 2026-03-14 rather than calling Carol on 2026-03-15?",
                False,
            ),
            (
                "gerund_instead_of_renting_ok",
                [
                    ("Alice bought a car on 2026-03-14.", d1),
                    ("Alice rented a bike on 2026-03-15.", d2),
                ],
                "Did Alice buy a car on 2026-03-14 instead of renting a bike on 2026-03-15?",
                False,
            ),
            (
                "distinct_light_verb_buy_and_go_no_leak_ok",
                [
                    ("Alice bought a bike on 2026-03-14.", d1),
                    ("Alice went on 2026-03-15.", d2),
                ],
                "Did Alice buy a bike on 2026-03-14 and go on 2026-03-15?",
                False,
            ),
            (
                "fronted_date_comma_guard_march_april_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Bob ran 8 miles in April 2026.", d_apr),
                ],
                "In March 2026, Alice ran 10 miles, and in April 2026, Bob ran 8 miles.",
                False,
            ),
            (
                "fronted_date_comma_guard_iso_ok",
                [
                    ("Alice met Bob on 2026-03-14.", d1),
                    ("Carol met Dave on 2026-03-15.", d2),
                ],
                "On 2026-03-14, Alice met Bob, and on 2026-03-15, Carol met Dave.",
                False,
            ),
            (
                "fronted_date_comma_guard_or_ok",
                [
                    ("Alice bought a gold ring in March 2026.", d_mar),
                    ("Bob bought a gold ring in April 2026.", d_apr),
                ],
                "In March 2026, did Alice buy a gold ring or did Bob buy a gold ring in April 2026?",
                False,
            ),
            (
                "nondigit_quantifier_than_half_an_hour_ok",
                [
                    ("Alice ran more than half an hour on 2026-03-14.", d1),
                    ("Bob ran on 2026-03-15.", d2),
                ],
                "Did Alice run on 2026-03-14 for more than half an hour and Bob run on 2026-03-15?",
                False,
            ),
            (
                "priority2_nested_pp_with_the_manager_to_the_meeting_ok",
                [
                    ("Alice had a meeting with the manager on 2026-03-14.", d1),
                    ("Alice had a meeting with the director on 2026-03-15.", d2),
                ],
                "Compare Alice's meeting on 2026-03-14 with the manager to the meeting with the director on 2026-03-15",
                False,
            ),
            (
                "priority2_nested_pp_with_the_manager_to_the_meeting_trap",
                [
                    ("Alice had a meeting with Bob on 2026-03-14.", d1),
                    ("Alice had a meeting with the manager and the director on 2026-03-15.", d2),
                ],
                "Compare Alice's meeting on 2026-03-14 with the manager to the meeting with the director on 2026-03-15",
                True,
            ),
            (
                "inanimate_focal_dog_comparative_subj_promotion_ok",
                [
                    ("Alice walked the dog in March 2026.", d_mar),
                    ("Bob walked the dog in April 2026.", d_apr),
                ],
                "Did Alice walk the dog in March 2026 rather than Bob in April 2026?",
                False,
            ),
            (
                "inanimate_focal_piano_comparative_subj_promotion_ok",
                [
                    ("Alice played the piano in March 2026.", d_mar),
                    ("Bob played the piano in April 2026.", d_apr),
                ],
                "Did Alice play the piano more in March 2026 than Bob in April 2026?",
                False,
            ),
            (
                "inanimate_focal_bicycle_comparative_subj_promotion_ok",
                [
                    ("Alice rode a bicycle in March 2026.", d_mar),
                    ("Bob rode a bicycle in April 2026.", d_apr),
                ],
                "Did Alice ride a bicycle in March 2026 instead of Bob in April 2026?",
                False,
            ),
            (
                "place_contrast_fly_paris_instead_of_london_ok",
                [
                    ("Alice flew to Paris in March 2026.", d_mar),
                    ("Alice flew to London in April 2026.", d_apr),
                ],
                "Did Alice fly to Paris in March 2026 instead of London in April 2026?",
                False,
            ),
            (
                "place_contrast_travel_boston_rather_than_chicago_ok",
                [
                    ("Alice traveled to Boston in March 2026.", d_mar),
                    ("Alice traveled to Chicago in April 2026.", d_apr),
                ],
                "Did Alice travel to Boston in March 2026 rather than Chicago in April 2026?",
                False,
            ),
            (
                "numeric_gapping_vs_bob_3_miles_ok",
                [
                    ("Alice ran 5 miles on 2026-03-14.", d1),
                    ("Bob ran 3 miles on 2026-03-15.", d2),
                ],
                "Did Alice run on 2026-03-14 more than 5 miles vs Bob 3 miles on 2026-03-15?",
                False,
            ),
            (
                "adverb_before_verb_while_bob_also_ran_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Bob ran 5 miles in April 2026.", d_apr),
                ],
                "Did Alice run 10 miles in March 2026, while Bob also ran 5 miles in April 2026?",
                False,
            ),
            (
                "adverb_before_verb_and_bob_only_ran_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Bob ran 5 miles in April 2026.", d_apr),
                ],
                "Alice ran 10 miles in March 2026 and Bob only ran 5 miles in April 2026.",
                False,
            ),
            (
                "decoupled_obj_and_number_comparative_vs_bob_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Bob ran 8 miles in April 2026.", d_apr),
                ],
                "Did Alice run 10 miles in March 2026 vs Bob in April 2026?",
                False,
            ),
            (
                "decoupled_obj_inherited_with_new_number_trap",
                [
                    ("Alice bought 2 books in March 2026.", d_mar),
                    ("Bob bought 3 shirts in April 2026.", d_apr),
                ],
                "Did Alice buy 2 books in March 2026 and Bob buy 3 in April 2026?",
                True,
            ),
            (
                "sentence_initial_in_contrast_to_april_ok",
                [
                    ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
                    ("Alice averaged 7 hours of sleep in March 2026.", d_mar),
                ],
                "In contrast to April 2026, how did Alice sleep in March 2026?",
                False,
            ),
            (
                "sentence_initial_as_opposed_to_april_ok",
                [
                    ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
                    ("Alice averaged 7 hours of sleep in March 2026.", d_mar),
                ],
                "As opposed to April 2026, how did Alice sleep in March 2026?",
                False,
            ),
            (
                "qtw_ellipsis_than_april_did_e2e_ok",
                [
                    ("Alice slept 7 hours in March 2026.", d_mar),
                    ("Alice slept 8 hours in April 2026.", d_apr),
                ],
                "Did Alice sleep better in March 2026 than April did?",
                False,
            ),
            # Iteration 10 structural remediation cases (Tasks 1-12)
            (
                "bare_det_homograph_a_rose_trap",
                [
                    ("Alice bought a rose in March 2026.", d_mar),
                    ("Bob rose early and bought a tulip in April 2026.", d_apr),
                ],
                "Did Alice buy a rose in March 2026 and Bob buy a rose in April 2026?",
                True,
            ),
            (
                "bare_det_homograph_a_rose_ok",
                [
                    ("Alice bought a rose in March 2026.", d_mar),
                    ("Bob bought a rose in April 2026.", d_apr),
                ],
                "Did Alice buy a rose in March 2026 and Bob buy a rose in April 2026?",
                False,
            ),
            (
                "bare_det_homograph_a_saw_trap",
                [
                    ("Alice bought a saw in March 2026.", d_mar),
                    ("Bob saw Alice and bought a hammer in April 2026.", d_apr),
                ],
                "Did Alice buy a saw in March 2026 and Bob buy a saw in April 2026?",
                True,
            ),
            (
                "bare_det_homograph_a_saw_ok",
                [
                    ("Alice bought a saw in March 2026.", d_mar),
                    ("Bob bought a saw in April 2026.", d_apr),
                ],
                "Did Alice buy a saw in March 2026 and Bob buy a saw in April 2026?",
                False,
            ),
            (
                "homograph_sharp_left_trap",
                [
                    ("Alice took a sharp left in March 2026.", d_mar),
                    ("Bob took a sharp turn and left early in April 2026.", d_apr),
                ],
                "Did Alice take a sharp left in March 2026 and Bob take a sharp left in April 2026?",
                True,
            ),
            (
                "homograph_sharp_left_ok",
                [
                    ("Alice took a sharp left in March 2026.", d_mar),
                    ("Bob took a sharp left in April 2026.", d_apr),
                ],
                "Did Alice take a sharp left in March 2026 and Bob take a sharp left in April 2026?",
                False,
            ),
            (
                "bare_det_homograph_a_watch_trap",
                [
                    ("Alice bought a watch in March 2026.", d_mar),
                    ("Bob watched TV in April 2026.", d_apr),
                ],
                "Did Alice buy a watch in March 2026 and Bob buy a watch in April 2026?",
                True,
            ),
            (
                "det_subject_manager_and_director_ok",
                [
                    ("The manager sent an email in March 2026.", d_mar),
                    ("The director sent a memo in April 2026.", d_apr),
                ],
                "Did the manager send an email in March 2026 and the director send a memo in April 2026?",
                False,
            ),
            (
                "det_subject_manager_and_director_trap",
                [
                    ("The manager sent an email in March 2026.", d_mar),
                    ("The manager sent a memo in April 2026.", d_apr),
                ],
                "Did the manager send an email in March 2026 and the director send a memo in April 2026?",
                True,
            ),
            (
                "possessive_subject_alices_team_get_ok",
                [
                    ("Alice's team received a bike in March 2026.", d_mar),
                    ("Bob's team received a car in April 2026.", d_apr),
                ],
                "Did Alice's team get a bike in March 2026 and Bob's team get a car in April 2026?",
                False,
            ),
            (
                "person_contrast_unlisted_elena_ok",
                [
                    ("Alice flew to Paris in March 2026.", d_mar),
                    ("Elena flew to Paris in April 2026.", d_apr),
                ],
                "Did Alice fly to Paris in March 2026 instead of Elena in April 2026?",
                False,
            ),
            (
                "person_contrast_unlisted_marcus_ok",
                [
                    ("Alice flew to Paris in March 2026.", d_mar),
                    ("Marcus flew to Paris in April 2026.", d_apr),
                ],
                "Did Alice fly to Paris in March 2026 rather than Marcus in April 2026?",
                False,
            ),
            (
                "place_contrast_san_francisco_ok",
                [
                    ("Alice flew to Paris in March 2026.", d_mar),
                    ("Alice flew to San Francisco in April 2026.", d_apr),
                ],
                "Did Alice fly to Paris in March 2026 instead of San Francisco in April 2026?",
                False,
            ),
            (
                "fronted_date_oxford_comma_ok",
                [
                    ("Alice bought apples, bananas, and pears in March 2026.", d_mar),
                    ("Bob bought oranges in April 2026.", d_apr),
                ],
                "In March 2026, Alice bought apples, bananas, and pears, and in April 2026, Bob bought oranges.",
                False,
            ),
            (
                "fronted_date_back_in_march_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Bob ran 8 miles in April 2026.", d_apr),
                ],
                "Back in March 2026, Alice ran 10 miles, and in April 2026, Bob ran 8 miles.",
                False,
            ),
            (
                "fronted_date_throughout_march_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Bob ran 8 miles in April 2026.", d_apr),
                ],
                "Throughout March 2026, Alice ran 10 miles, and in April 2026, Bob ran 8 miles.",
                False,
            ),
            (
                "two_sent_comparative_exceeded_ok",
                [
                    ("Alice slept 7 hours in March 2026.", d_mar),
                    ("Alice slept 9 hours in April 2026.", d_apr),
                ],
                "How much did Alice sleep in March 2026? That exceeded April.",
                False,
            ),
            (
                "two_sent_comparative_surpassed_ok",
                [
                    ("Alice scored 80 points in March 2026.", d_mar),
                    ("Alice scored 95 points in April 2026.", d_apr),
                ],
                "How much did Alice score in March 2026? That surpassed April.",
                False,
            ),
            (
                "two_sent_comparative_differ_from_ok",
                [
                    ("Alice slept 7 hours in March 2026.", d_mar),
                    ("Alice slept 9 hours in April 2026.", d_apr),
                ],
                "How did Alice sleep in March 2026? Did it differ from April?",
                False,
            ),
            (
                "qtw_person_verb_than_june_hiked_e2e_ok",
                [
                    ("Alice slept 8 hours in March 2026.", d_mar),
                    ("June hiked 5 miles in March 2026.", d_mar),
                ],
                "Did Alice sleep better in March 2026 than June hiked?",
                False,
            ),
            (
                "priority2_with_bobs_team_to_the_meeting_ok",
                [
                    ("Alice had a meeting with Bob's team on 2026-03-14.", d1),
                    ("Alice had a meeting with Carol on 2026-03-15.", d2),
                ],
                "Compare Alice's meeting on 2026-03-14 with Bob's team to the meeting with Carol on 2026-03-15",
                False,
            ),
            (
                "priority2_with_bobs_team_to_the_meeting_trap",
                [
                    ("Alice had a meeting with Bob's team on 2026-03-14.", d1),
                    ("Alice had lunch with Carol on 2026-03-15.", d2),
                ],
                "Compare Alice's meeting on 2026-03-14 with Bob's team to the meeting with Carol on 2026-03-15",
                True,
            ),
            (
                "priority2_multi_pp_trip_museum_to_trip_gallery_ok",
                [
                    ("Alice took a trip to the museum with the guide on 2026-03-14.", d1),
                    ("Alice took a trip to the gallery with the curator on 2026-03-15.", d2),
                ],
                "Compare Alice's trip on 2026-03-14 to the museum with the guide to the trip to the gallery with the curator on 2026-03-15",
                False,
            ),
            (
                "short_silent_e_hike_hiking_hiked_ok",
                [
                    ("Alice went hiking in March 2026.", d_mar),
                    ("Bob hiked in April 2026.", d_apr),
                ],
                "Did Alice hike in March 2026 and Bob hike in April 2026?",
                False,
            ),
            (
                "short_silent_e_bike_biking_biked_ok",
                [
                    ("Alice went biking in March 2026.", d_mar),
                    ("Bob biked in April 2026.", d_apr),
                ],
                "Did Alice bike in March 2026 and Bob bike in April 2026?",
                False,
            ),
            (
                "cvc_log_logged_e2e_ok",
                [
                    ("Alice logged 10 hours in March 2026.", d_mar),
                    ("June logged 8 hours in March 2026.", d_mar),
                ],
                "Did Alice log more hours in March 2026 than June logged?",
                False,
            ),
            (
                "prep_gerund_before_cooking_ok",
                [
                    ("Alice bought a car on 2026-03-14.", d1),
                    ("Alice cooked dinner on 2026-03-15.", d2),
                ],
                "Did Alice buy a car on 2026-03-14 before cooking dinner on 2026-03-15?",
                False,
            ),
            (
                "prep_gerund_by_calling_ok",
                [
                    ("Alice closed the deal on 2026-03-14.", d1),
                    ("Alice called Carol on 2026-03-15.", d2),
                ],
                "Did Alice close the deal on 2026-03-14 by calling Carol on 2026-03-15?",
                False,
            ),
            (
                "asymmetric_pre_than_in_april_than_march_2026_ok",
                [
                    ("Alice slept 8 hours in April 2026.", d_apr),
                    ("Alice slept 6 hours in March 2026.", d_mar),
                ],
                "In April, did Alice sleep better than in March 2026?",
                False,
            ),
            (
                "asymmetric_pre_than_in_april_than_march_2026_trap",
                [
                    ("Alice slept 8 hours in May 2026.", datetime(2026, 5, 15, 15, 0, tzinfo=UTC)),
                    ("Alice slept 6 hours in March 2026.", d_mar),
                ],
                "In April, did Alice sleep better than in March 2026?",
                True,
            ),
            (
                "comparative_farther_had_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Alice ran 6 miles in April 2026.", d_apr),
                ],
                "Did Alice run farther in March 2026 than April had?",
                False,
            ),
            (
                "coord_subj_more_than_bob_and_carol_did_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Bob and Carol ran 5 miles in April 2026.", d_apr),
                ],
                "Did Alice run in March 2026 more than Bob and Carol did in April 2026?",
                False,
            ),
            (
                "coord_subj_more_than_bob_and_carol_did_trap",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("Bob ran 5 miles in April 2026.", d_apr),
                ],
                "Did Alice run in March 2026 more than Bob and Carol did in April 2026?",
                True,
            ),
        ]

        for label, docs, query, expect_abstain in cases:
            t_case = f"t_md_{label}_{backend}_{uuid4().hex[:6]}"
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            res = eng.retrieve(query, tenant_id=t_case, record_access=False)
            assert res.abstained is expect_abstain, (
                f"[{backend}] {label}: expected abstained={expect_abstain}, got {res.abstained}"
            )
    finally:
        eng.close()







def test_segment_multi_date_clauses_never_splits_words_mid_token() -> None:
    from mnemosyne.retrieval import _extract_query_date_specs, _segment_multi_date_clauses

    for q in (
        "Did Alice sleep better on 2026-03-14 than Charlie did on 2026-03-15?",
        "Did Alice visit Paris on 2026-03-14 but Bob visited London on 2026-03-15?",
        "Did Alice run more miles in March 2026 than Bob ran in April 2026?",
        "Did Alice visit on 2026-03-14 regarding Charlie on 2026-03-15?",
    ):
        specs = _extract_query_date_specs(q)
        _, clauses = _segment_multi_date_clauses(q, specs)
        assert len(clauses) == 2
        reconstructed_words = [
            w for c in clauses for w in c.replace("__DATE__", " ").split()
        ]
        # No token is broken into single-letter fragments or partial stems like Char/lie
        assert "Char" not in reconstructed_words
        assert "lie" not in reconstructed_words
        assert "visi" not in reconstructed_words
        assert "ted" not in reconstructed_words
        assert "regarding" in reconstructed_words or "regarding" not in q


def test_segment_multi_date_clauses_quantifier_and_nested_pp_boundaries() -> None:
    from mnemosyne.retrieval import _extract_query_date_specs, _segment_multi_date_clauses

    q_quant = "Did Alice run on 2026-03-14 more than 5 miles vs 3 miles on 2026-03-15?"
    _, c_quant = _segment_multi_date_clauses(q_quant, _extract_query_date_specs(q_quant))
    assert "more than 5 miles" in c_quant[0]
    assert "3 miles" in c_quant[1]

    q_quant_and = (
        "Did Alice run on 2026-03-14 more than 5 miles and on 2026-03-15 less than 3 miles?"
    )
    _, c_quant_and = _segment_multi_date_clauses(
        q_quant_and, _extract_query_date_specs(q_quant_and)
    )
    assert "more than 5 miles" in c_quant_and[0]
    assert "less than 3 miles" in c_quant_and[1]

    q_pp1 = (
        "Compare Alice's meeting on 2026-03-14 with Bob and Carol to the meeting with Dave on 2026-03-15"
    )
    _, c_pp1 = _segment_multi_date_clauses(q_pp1, _extract_query_date_specs(q_pp1))
    assert "with Bob and Carol" in c_pp1[0]
    assert "the meeting with Dave" in c_pp1[1]

    q_pp2 = (
        "Compare Alice's visit to Paris on 2026-03-14 with Bob's visit to London on 2026-03-15"
    )
    _, c_pp2 = _segment_multi_date_clauses(q_pp2, _extract_query_date_specs(q_pp2))
    assert "to Paris" in c_pp2[0]
    assert "Bob's visit to London" in c_pp2[1]

    q_pp3 = (
        "Compare Alice's meeting on 2026-03-14 with the manager to the meeting with the director on 2026-03-15"
    )
    _, c_pp3 = _segment_multi_date_clauses(q_pp3, _extract_query_date_specs(q_pp3))
    assert "with the manager" in c_pp3[0]
    assert "the meeting with the director" in c_pp3[1]

    q_front = "In March 2026, Alice ran 10 miles, and in April 2026, Bob ran 8 miles."
    _, c_front = _segment_multi_date_clauses(q_front, _extract_query_date_specs(q_front))
    assert "Alice ran 10 miles" in c_front[0]
    assert "Bob ran 8 miles" in c_front[1]

    q_half = (
        "Did Alice run on 2026-03-14 for more than half an hour and Bob run on 2026-03-15?"
    )
    _, c_half = _segment_multi_date_clauses(q_half, _extract_query_date_specs(q_half))
    assert "more than half an hour" in c_half[0]
    assert "Bob run" in c_half[1]

    q_ox = "In March 2026, Alice bought apples, bananas, and pears, and in April 2026, Bob bought oranges."
    _, c_ox = _segment_multi_date_clauses(q_ox, _extract_query_date_specs(q_ox))
    assert "apples, bananas, and pears" in c_ox[0]
    assert "Bob bought oranges" in c_ox[1]

    q_pp4 = "Compare Alice's meeting on 2026-03-14 with Bob's team to the meeting with Carol on 2026-03-15"
    _, c_pp4 = _segment_multi_date_clauses(q_pp4, _extract_query_date_specs(q_pp4))
    assert "with Bob's team" in c_pp4[0]
    assert "the meeting with Carol" in c_pp4[1]

    q_pp5 = "Compare Alice's trip on 2026-03-14 to the museum with the guide to the trip to the gallery with the curator on 2026-03-15"
    _, c_pp5 = _segment_multi_date_clauses(q_pp5, _extract_query_date_specs(q_pp5))
    assert "to the museum with the guide" in c_pp5[0]
    assert "the trip to the gallery with the curator" in c_pp5[1]

    q_ger1 = "Did Alice buy a car on 2026-03-14 before cooking dinner on 2026-03-15?"
    _, c_ger1 = _segment_multi_date_clauses(q_ger1, _extract_query_date_specs(q_ger1))
    assert "before cooking dinner" in c_ger1[1]

    q_ger2 = "Did Alice close the deal on 2026-03-14 by calling Carol on 2026-03-15?"
    _, c_ger2 = _segment_multi_date_clauses(q_ger2, _extract_query_date_specs(q_ger2))
    assert "by calling Carol" in c_ger2[1]

    q_coord = "Did Alice run in March 2026 more than Bob and Carol did in April 2026?"
    _, c_coord = _segment_multi_date_clauses(q_coord, _extract_query_date_specs(q_coord))
    assert "Bob and Carol did" in c_coord[1]


def test_r10_qtw_person_ed_lowercase_may_and_cvc_silent_e_stemming() -> None:
    from mnemosyne.retrieval import normalise_query_term, similar_query_terms

    now = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)
    for q in (
        "Did Alice sleep better in March 2026 than June hiked?",
        "Did Alice sleep better in March 2026 than June biked?",
        "Did Alice sleep better in March 2026 than June skied?",
        "Did Alice sleep better in March 2026 than June trained?",
        "What happened in March 2026 and may AI explain why?",
        "What happened in March 2026 and may O'Brien ask why?",
        "What happened in March 2026 and may both users check?",
        "What happened in March 2026 and may several teams join?",
        "What happened in March 2026 and may two users test?",
        "What happened in March 2026 and may 2 users test?",
    ):
        win = query_time_window(q, now, query_timezone="UTC")
        assert win is not None and win.label == "march 2026", f"{q!r} -> {win!r}"

    for word, expected in (
        ("logged", "log"),
        ("logging", "log"),
        ("jogged", "jog"),
        ("jogging", "jog"),
        ("hiked", "hike"),
        ("hiking", "hike"),
        ("biked", "bike"),
        ("biking", "bike"),
        ("baked", "bake"),
        ("baking", "bake"),
        ("skated", "skate"),
        ("skating", "skate"),
        ("closed", "close"),
        ("closing", "close"),
        ("voted", "vote"),
        ("voting", "vote"),
        ("king", "king"),
        ("ring", "ring"),
        ("wing", "wing"),
        ("thing", "thing"),
        ("bed", "bed"),
        ("red", "red"),
        ("shed", "shed"),
        ("during", "during"),
    ):
        assert normalise_query_term(word) == expected

    assert similar_query_terms("hike", "hiking") is True
    assert similar_query_terms("log", "logged") is True
    assert similar_query_terms("hamster", "hamstring") is False


def test_r11_cluster_a_qtw_cased_rest_and_modal_verb_disambiguation() -> None:
    from mnemosyne.retrieval import window_support_query

    now = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)

    # window.rest stays strictly lowercase while window.cased_rest & window_support_query preserve casing
    win_rest = query_time_window("What did I ask you in March 2026?", now, query_timezone="UTC")
    assert win_rest is not None
    assert win_rest.rest == "what did i ask you"
    assert win_rest.cased_rest is not None and "What" in win_rest.cased_rest
    assert "What" in window_support_query(win_rest)

    # Protecting "Do May" / "Did May" from shifting "May" to sentence start
    win_did_may = query_time_window("Did May hike in March 2026?", now, query_timezone="UTC")
    assert win_did_may is not None
    sup_q = window_support_query(win_did_may)
    assert sup_q.startswith("Did May")

    # Single-period positive disambiguation (modal May, verb march, person-months, from-Month)
    for q in (
        "Did Alice march 5 miles in March 2026?",
        "Did Alice march further in March 2026 than Bob did?",
        "Did Alice sleep better in March 2026 than June slept?",
        "Did Alice sleep better in March 2026 than April swam?",
        "Did Alice sleep better in March 2026 than June built a deck?",
        "May Alice have mentioned hiking in March 2026?",
        "May Alice have visited Paris in March 2026?",
        "May I check what Alice did in March 2026?",
        "What happened in March 2026 and may users check?",
        "What happened in March 2026 and may something happen?",
        "What happened in March 2026 and may rain fall?",
        "What happened in March 2026 and may him rest?",
        "Did Alice do more in March 2026 than may happen?",
        "Did Alice get a card from June in March 2026?",
        "Did Bob run better in March 2026 than he heard from April?",
    ):
        win = query_time_window(q, now, query_timezone="UTC")
        assert win is not None and win.label == "march 2026", f"{q!r} -> {win!r}"

    # Multi-period / comparative traps must still return None
    for q in (
        "How did Alice sleep from March 2026 to April?",
        "How did Alice perform from March to April 2026?",
        "Did Alice sleep better in March 2026 than April did?",
        "Before March 2026, what happened in February 2026?",
    ):
        assert query_time_window(q, now, query_timezone="UTC") is None, q

    # Modal "may" excluded from query_support query_terms, while person "May" is kept
    sup_modal = query_support(
        "May Alice have hiked in March 2026?",
        [
            Hit(
                id="m1",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Alice hiked in March 2026.",
                score=0.9,
                channel="lex",
                provenance={},
            )
        ],
    )
    assert "may" not in sup_modal["query_terms"]
    assert sup_modal["score"] >= QUERY_SUPPORT_THRESHOLD

    sup_person_may = query_support(
        "Did May hike in March 2026?",
        [
            Hit(
                id="m2",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Alice hiked in March 2026.",
                score=0.9,
                channel="lex",
                provenance={},
            )
        ],
    )
    assert "may" in sup_person_may["query_terms"]
    assert sup_person_may["score"] < QUERY_SUPPORT_THRESHOLD

    # Evidence-aware pro-verb <PersonMonth> disambiguation in query_support
    sup_june_person = query_support(
        "Did Alice sleep better in March 2026 than June did?",
        [
            Hit(
                id="j1",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Alice slept 8 hours in March 2026.",
                score=0.9,
                channel="lex",
                provenance={},
            ),
            Hit(
                id="j2",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="June slept 6 hours in March 2026.",
                score=0.9,
                channel="lex",
                provenance={},
            ),
        ],
    )
    assert sup_june_person["score"] >= QUERY_SUPPORT_THRESHOLD

    sup_june_month = query_support(
        "Did Alice sleep better in March 2026 than June did?",
        [
            Hit(
                id="j3",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Alice slept 8 hours in March 2026.",
                score=0.9,
                channel="lex",
                provenance={},
            ),
            Hit(
                id="j4",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Alice slept 6 hours in June 2026.",
                score=0.9,
                channel="lex",
                provenance={},
            ),
        ],
    )
    assert sup_june_month["score"] >= QUERY_SUPPORT_THRESHOLD

    sup_june_person_missing = query_support(
        "Did Alice sleep better in March 2026 than June slept?",
        [
            Hit(
                id="j5",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Alice slept 8 hours in March 2026.",
                score=0.9,
                channel="lex",
                provenance={},
            ),
            Hit(
                id="j6",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Alice slept 6 hours in June 2026.",
                score=0.9,
                channel="lex",
                provenance={},
            ),
        ],
    )
    assert sup_june_person_missing["score"] < QUERY_SUPPORT_THRESHOLD


def test_r11_cluster_b_clause_seg_fronting_and_scoped_exceed_cues() -> None:
    from mnemosyne.retrieval import _extract_query_date_specs, _segment_multi_date_clauses

    # Canonical fronted modifiers + prepositions
    q_front = "Right before January 10, 2026 did Alice visit Berlin and only after February 10, 2026 did Bob visit Tokyo?"
    _, c_front = _segment_multi_date_clauses(q_front, _extract_query_date_specs(q_front))
    assert len(c_front) == 2
    assert "Right before" in c_front[0] and "Alice" in c_front[0]
    assert "only after" in c_front[1] and "Bob" in c_front[1]

    # Oxford comma with NP-internal comma vs clause boundary comma-conjunction
    q_ox2 = "In March 2026, Alice bought apples, bananas, and pears, and Bob sold grapes in April 2026."
    _, c_ox2 = _segment_multi_date_clauses(q_ox2, _extract_query_date_specs(q_ox2))
    assert "apples, bananas, and pears" in c_ox2[0]
    assert "Bob sold grapes" in c_ox2[1]

    # Gerunds (without + overt subject, and gerund/subord over non-comp with PP)
    q_wo = "Did Alice run a marathon in March 2026 without Bob stretching in April 2026?"
    _, c_wo = _segment_multi_date_clauses(q_wo, _extract_query_date_specs(q_wo))
    assert "without Bob stretching" in c_wo[1]

    q_sub = "Did Alice solve the bug with Bob in March 2026 before Carol restarted the server in April 2026?"
    _, c_sub = _segment_multi_date_clauses(q_sub, _extract_query_date_specs(q_sub))
    assert "with Bob" in c_sub[0]
    assert "before Carol restarted" in c_sub[1]

    # Priority 2 outer with <Owner> tie-breaker vs nested to <Owner>
    q_outer_with = "Did Alice meet in March 2026 with Bob's team in London with Carol's team in Paris in April 2026?"
    _, c_outer = _segment_multi_date_clauses(
        q_outer_with, _extract_query_date_specs(q_outer_with)
    )
    assert "Bob's team in London" in c_outer[0]
    assert "Carol's team in Paris" in c_outer[1]

    # Coordinated determiner subject NP
    q_coord_det = "Did the engineer ship more in January 2026 than the manager and the director did in February 2026?"
    _, c_cd = _segment_multi_date_clauses(q_coord_det, _extract_query_date_specs(q_coord_det))
    assert "the manager and the director did" in c_cd[1]

    # Scoped "top" and "stack" must NOT drop from single-date non-comparative query_support
    s_top = query_support(
        "What is on the top shelf?",
        [
            Hit(
                id="t1",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="The shelf is dusty.",
                score=0.9,
                channel="lex",
                provenance={},
            )
        ],
    )
    assert s_top["score"] < QUERY_SUPPORT_THRESHOLD
    s_stack = query_support(
        "Which tech stack uses Python?",
        [
            Hit(
                id="s1",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Python is popular.",
                score=0.9,
                channel="lex",
                provenance={},
            )
        ],
    )
    assert s_stack["score"] < QUERY_SUPPORT_THRESHOLD
    assert (
        query_time_window(
            "Did Alice's sleep in March 2026 stack up against April?",
            datetime(2026, 5, 8, 12, 0, tzinfo=UTC),
            query_timezone="UTC",
        )
        is None
    )


def test_r11_cluster_c_morphology_homographs_and_irregulars() -> None:
    from mnemosyne.retrieval import normalise_query_term, similar_query_terms

    for word, expected in (
        ("creating", "create"),
        ("created", "create"),
        ("dancing", "dance"),
        ("danced", "dance"),
        ("serving", "serve"),
        ("served", "serve"),
        ("cancelled", "cancel"),
        ("cancelling", "cancel"),
        ("controlled", "control"),
        ("controlling", "control"),
        ("travelled", "travel"),
        ("travelling", "travel"),
        ("dug", "dig"),
        ("digging", "dig"),
        ("closes", "close"),
        ("called", "call"),
    ):
        assert normalise_query_term(word) == expected, f"{word} -> {normalise_query_term(word)}"

    for a, b in (
        ("create", "creating"),
        ("dance", "dancing"),
        ("serve", "serving"),
        ("cancel", "cancelled"),
        ("control", "controlled"),
        ("dig", "dug"),
        ("close", "closes"),
        ("compare", "comparing"),
        ("compared", "comparing"),
        ("schedule", "scheduling"),
        ("scheduled", "scheduling"),
    ):
        assert similar_query_terms(a, b) is True, f"{a} vs {b}"

    for a, b in (
        ("hamster", "hamstring"),
        ("korea", "korean"),
        ("butter", "butterfly"),
        ("scrape", "scrapping"),
        ("scrap", "scraping"),
        ("bit", "bite"),
    ):
        assert similar_query_terms(a, b) is False, f"{a} vs {b}"


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r11_unified_3backend_regression_matrix(backend: str, tmp_path: Path) -> None:
    eng = _make_engine(backend, tmp_path)
    d_jan = datetime(2026, 1, 10, 15, 0, tzinfo=UTC)
    d_feb = datetime(2026, 2, 10, 15, 0, tzinfo=UTC)
    d_mar = datetime(2026, 3, 10, 15, 0, tzinfo=UTC)
    d_apr = datetime(2026, 4, 10, 15, 0, tzinfo=UTC)
    d_jun = datetime(2026, 6, 10, 15, 0, tzinfo=UTC)
    try:
        cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
            # Cluster A: 1-date comparative multi-subject & modal May / verb march / person-month
            (
                "a_proverb_june_person_ok",
                [
                    ("Alice slept 8 hours in March 2026.", d_mar),
                    ("June slept 6 hours in March 2026.", d_mar),
                ],
                "Did Alice sleep better in March 2026 than June did?",
                False,
            ),
            (
                "a_proverb_june_month_ok",
                [
                    ("Alice slept 8 hours in March 2026.", d_mar),
                    ("Alice slept 6 hours in June 2026.", d_jun),
                ],
                "Did Alice sleep better in March 2026 than June did?",
                False,
            ),
            (
                "a_proverb_june_did_bob_trap",
                [
                    ("Alice slept 8 hours in March 2026.", d_mar),
                    ("Bob slept 6 hours in June 2026.", d_jun),
                ],
                "Did Alice sleep better in March 2026 than June did?",
                True,
            ),
            (
                "a_june_slept_trap",
                [
                    ("Alice slept 8 hours in March 2026.", d_mar),
                    ("Alice slept 6 hours in June 2026.", d_jun),
                ],
                "Did Alice sleep better in March 2026 than June slept?",
                True,
            ),
            (
                "a_modal_may_hiked_ok",
                [
                    ("Alice hiked the ridge in March 2026.", d_mar),
                ],
                "May Alice have hiked the ridge in March 2026?",
                False,
            ),
            (
                "a_verb_march_ok",
                [
                    ("Alice marched 5 miles in March 2026.", d_mar),
                ],
                "Did Alice march 5 miles in March 2026?",
                False,
            ),
            # Cluster B: Fronted modifiers, Oxford comma, gerund without, outer with, coord det, open-class places
            (
                "b_right_before_multi_ok",
                [
                    ("Alice visited Berlin on January 10, 2026.", d_jan),
                    ("Bob visited Tokyo on February 10, 2026.", d_feb),
                ],
                "Right before January 10, 2026 did Alice visit Berlin and only after February 10, 2026 did Bob visit Tokyo?",
                False,
            ),
            (
                "b_oxford_three_items_ok",
                [
                    ("Alice bought apples, bananas, and pears in March 2026.", d_mar),
                    ("Bob sold grapes in April 2026.", d_apr),
                ],
                "In March 2026, Alice bought apples, bananas, and pears, and Bob sold grapes in April 2026.",
                False,
            ),
            (
                "b_without_using_hints_ok",
                [
                    ("Alice solved the puzzle in March 2026.", d_mar),
                    ("Alice used hints in April 2026.", d_apr),
                ],
                "Did Alice solve the puzzle in March 2026 without using hints in April 2026?",
                False,
            ),
            (
                "b_without_bob_stretching_ok",
                [
                    ("Alice ran a marathon in March 2026.", d_mar),
                    ("Bob stretched properly in April 2026.", d_apr),
                ],
                "Did Alice run a marathon in March 2026 without Bob stretching in April 2026?",
                False,
            ),
            (
                "b_without_bob_stretching_trap",
                [
                    ("Alice ran a marathon in March 2026.", d_mar),
                    ("Alice stretched properly in April 2026.", d_apr),
                ],
                "Did Alice run a marathon in March 2026 without Bob stretching in April 2026?",
                True,
            ),
            (
                "b_coord_det_subj_ok",
                [
                    ("The engineer shipped 10 patches in January 2026.", d_jan),
                    ("The manager and the director shipped 5 patches in February 2026.", d_feb),
                ],
                "Did the engineer ship more in January 2026 than the manager and the director did in February 2026?",
                False,
            ),
            (
                "b_coord_det_subj_trap",
                [
                    ("The engineer shipped 10 patches in January 2026.", d_jan),
                    ("The manager shipped 5 patches in February 2026.", d_feb),
                ],
                "Did the engineer ship more in January 2026 than the manager and the director did in February 2026?",
                True,
            ),
            (
                "b_open_class_places_ok",
                [
                    ("Alice flew to Reykjavik in January 2026.", d_jan),
                    ("Alice flew to Tallinn in February 2026.", d_feb),
                ],
                "Did Alice fly to Reykjavik in January 2026 instead of Tallinn in February 2026?",
                False,
            ),
            # Cluster C: Morphology (dug/cancelled, created/danced), homograph NP vs verb, inflection guard
            (
                "c_dug_cancelled_ok",
                [
                    ("Bob dug a trench in March 2026.", d_mar),
                    ("Carol cancelled the picnic in April 2026.", d_apr),
                ],
                "Was Bob digging a trench in March 2026 and was Carol cancelling the picnic in April 2026?",
                False,
            ),
            (
                "c_created_danced_ok",
                [
                    ("Alice created a painting in January 2026.", d_jan),
                    ("Bob danced at the gala in February 2026.", d_feb),
                ],
                "Was Alice creating a painting in January 2026 and was Bob dancing at the gala in February 2026?",
                False,
            ),
            (
                "c_tie_and_watch_ok",
                [
                    ("Alice bought a tie and watch in January 2026.", d_jan),
                    ("Bob fixed the stove in February 2026.", d_feb),
                ],
                "Did Alice buy a tie and watch in January 2026 and did Bob fix the stove in February 2026?",
                False,
            ),
            (
                "c_tie_and_watch_vs_take_a_break_trap",
                [
                    ("Alice bought a tie and watch in January 2026.", d_jan),
                    ("Bob broke his ankle in February 2026.", d_feb),
                ],
                "Did Alice buy a tie and watch in January 2026 and did Bob take a break in February 2026?",
                True,
            ),
            (
                "c_broke_vs_a_break_trap",
                [
                    ("Bob took a walk in January 2026.", d_jan),
                    ("Bob broke his ankle in February 2026.", d_feb),
                ],
                "Did Bob take a walk in January 2026 and take a break in February 2026?",
                True,
            ),
            (
                "c_broke_vs_a_break_ok",
                [
                    ("Bob took a walk in January 2026.", d_jan),
                    ("Bob took a break in February 2026.", d_feb),
                ],
                "Did Bob take a walk in January 2026 and take a break in February 2026?",
                False,
            ),
        ]

        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r11_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            res = eng.retrieve(query, tenant_id=t_case, record_access=False)
            assert res.abstained is expect_abstain, (
                f"[{backend}] {label}: expected abstained={expect_abstain}, got {res.abstained}"
            )
            for hit in res.hits:
                assert hit.text in ingested_texts, (
                    f"[{backend}] {label}: Hit.text mutated: {hit.text!r}"
                )
    finally:
        eng.close()






def test_r12_group1_modal_may_person_months_and_morphology() -> None:
    from mnemosyne.retrieval import (
        _extract_query_date_specs,
        normalise_query_term,
        similar_query_terms,
        window_support_query,
    )

    now = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)

    # window_support_query protects capitalized May before framing verbs and after Remember
    win_asked = query_time_window(
        "Yesterday, May asked Bob about Paris?", now, query_timezone="UTC"
    )
    assert win_asked is not None
    sup_asked = window_support_query(win_asked)
    assert "May asked Bob" in sup_asked
    sup_asked_res = query_support(
        sup_asked,
        [
            Hit(
                id="a1",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Bob talked about Paris yesterday.",
                score=0.9,
                channel="lex",
                provenance={},
            )
        ],
    )
    assert "May" in sup_asked_res["anchor_grounding"]["missing_proper"]
    assert sup_asked_res["score"] < QUERY_SUPPORT_THRESHOLD

    for q_may, expect_qtw in (
        ("Remember May hiked the ridge in March 2026?", True),
        ("May hiked the ridge in March 2026?", True),
        ("May visited the park in March 2026?", True),
    ):
        win_m = query_time_window(q_may, now, query_timezone="UTC")
        if expect_qtw:
            assert win_m is not None and win_m.label == "march 2026"
            q_check = window_support_query(win_m)
        else:
            assert win_m is None
            q_check = q_may
        sup_m = query_support(
            q_check,
            [
                Hit(
                    id="m1",
                    kind="evidence",
                    tenant_id="t1",
                    branch="main",
                    text="Bob hiked the ridge and visited the park in March 2026.",
                    score=0.9,
                    channel="lex",
                    provenance={},
                )
            ],
        )
        assert "May" in sup_m["anchor_grounding"]["missing_proper"]
        assert sup_m["score"] < QUERY_SUPPORT_THRESHOLD

    # Single-period disambiguation for Group 1 open-class patterns
    for q_single, expected_label in (
        ("Did June finish faster than Alice did in March 2026?", "march 2026"),
        ("Did April complete earlier than Bob did in January 2026?", "january 2026"),
        ("Did Alice hike more in March 2026 than May's brother?", "march 2026"),
        ("Did Alice swim farther in March 2026 than June's cousin?", "march 2026"),
        ("Did Alice score higher in March 2026 than Bob may?", "march 2026"),
        ("What happened in March 2026 and may 2025 users check?", "march 2026"),
        ("Did Alice sing and march with Bob vs Carol in April 2026?", "april 2026"),
        ("Did Alice march 2026 yards in April 2026?", "april 2026"),
        ("Did Alice march 2024 laps in April 2026?", "april 2026"),
    ):
        win_s = query_time_window(q_single, now, query_timezone="UTC")
        assert win_s is not None and win_s.label == expected_label, f"{q_single!r} -> {win_s!r}"

    # Month possessives must remain comparative (query_time_window -> None)
    for q_comp in (
        "What was Alice's sleep in March 2026 vs April's?",
        "What was March 2026's budget vs April's?",
        "What was Bob's sprint in February 2026 vs August's?",
    ):
        assert query_time_window(q_comp, now, query_timezone="UTC") is None, q_comp
        assert len(_extract_query_date_specs(q_comp)) == 2, q_comp
    assert (
        query_time_window(
            "Was March's budget better than April's?", now, query_timezone="UTC"
        )
        is None
    )

    # Possessive Alice's + Month must not form multiword_proper ['Alice March']
    sup_poss = query_support(
        "How did Alice's March 2026 score stack up against April?",
        [
            Hit(
                id="p1",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Alice scored 90 points in March 2026.",
                score=0.9,
                channel="lex",
                provenance={},
                metadata={"temporal_anchors": ["2026-03-15"]},
            ),
            Hit(
                id="p2",
                kind="evidence",
                tenant_id="t1",
                branch="main",
                text="Alice scored 75 points in April 2026.",
                score=0.9,
                channel="lex",
                provenance={},
                metadata={"temporal_anchors": ["2026-04-15"]},
            ),
        ],
    )
    assert sup_poss["anchor_grounding"]["satisfied"] is True
    assert sup_poss["score"] >= QUERY_SUPPORT_THRESHOLD

    # Group 3 morphology: silent-e 3sg -s/-es vs -ing, and short -ies -> -y with guards
    for a, b in (
        ("changes", "changing"),
        ("raises", "raising"),
        ("evaluates", "evaluating"),
        ("decides", "deciding"),
        ("increases", "increasing"),
        ("charges", "charging"),
        ("releases", "releasing"),
        ("chooses", "choosing"),
        ("produces", "producing"),
        ("manages", "managing"),
        ("copy", "copies"),
        ("try", "tries"),
        ("fly", "flies"),
        ("study", "studies"),
        ("reply", "replies"),
    ):
        assert similar_query_terms(a, b) is True, f"{a} vs {b}"

    assert normalise_query_term("series") == "series"
    assert normalise_query_term("species") == "species"
    for a_ie, b_ie in (
        ("movie", "movies"),
        ("selfie", "selfies"),
        ("beanie", "beanies"),
        ("hoodie", "hoodies"),
        ("cookie", "cookies"),
        ("calorie", "calories"),
        ("age", "ages"),
        ("age", "aged"),
        ("age", "aging"),
        ("use", "used"),
        ("use", "using"),
        ("owe", "owed"),
        ("owe", "owing"),
        ("ice", "iced"),
        ("ice", "icing"),
    ):
        assert similar_query_terms(a_ie, b_ie) is True, f"{a_ie} vs {b_ie}"
    assert similar_query_terms("julie", "july") is False
    assert similar_query_terms("marie", "mary") is False
    assert normalise_query_term("copies") == "copy"
    assert normalise_query_term("tries") == "try"
    assert normalise_query_term("flies") == "fly"


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r12_unified_3backend_open_class_regression_matrix(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    d_jan = datetime(2026, 1, 10, 15, 0, tzinfo=UTC)
    d_feb = datetime(2026, 2, 10, 15, 0, tzinfo=UTC)
    d_mar = datetime(2026, 3, 10, 15, 0, tzinfo=UTC)
    d_apr = datetime(2026, 4, 10, 15, 0, tzinfo=UTC)
    d_aug = datetime(2026, 8, 10, 15, 0, tzinfo=UTC)
    try:
        cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
            # Group 1
            (
                "g1_remember_may_hiked_trap",
                [("Bob hiked the ridge in March 2026.", d_mar)],
                "Remember May hiked the ridge in March 2026?",
                True,
            ),
            (
                "g1_remember_may_hiked_ok",
                [("May hiked the ridge in March 2026.", d_mar)],
                "Remember May hiked the ridge in March 2026?",
                False,
            ),
            (
                "g1_may_hiked_direct_trap",
                [("Bob hiked the ridge in March 2026.", d_mar)],
                "May hiked the ridge in March 2026?",
                True,
            ),
            (
                "g1_did_june_finish_ok",
                [
                    ("June finished faster in March 2026.", d_mar),
                    ("Alice finished slower in March 2026.", d_mar),
                ],
                "Did June finish faster than Alice did in March 2026?",
                False,
            ),
            (
                "g1_than_june_finished_ok",
                [
                    ("Alice slept 8 hours in March 2026.", d_mar),
                    ("June finished a book in March 2026.", d_mar),
                ],
                "Did Alice sleep better in March 2026 than June finished?",
                False,
            ),
            (
                "g1_than_june_finished_trap",
                [
                    ("Alice slept 8 hours in March 2026.", d_mar),
                    ("June ate lunch in March 2026.", d_mar),
                ],
                "Did Alice sleep better in March 2026 than June finished?",
                True,
            ),
            (
                "g1_may_and_june_did_ok",
                [
                    ("Alice slept 8 hours in March 2026.", d_mar),
                    ("May slept 6 hours in March 2026.", d_mar),
                    ("June slept 7 hours in March 2026.", d_mar),
                ],
                "Did Alice sleep more in March 2026 than May and June did?",
                False,
            ),
            (
                "g1_may_and_june_did_trap",
                [
                    ("Alice slept 8 hours in March 2026.", d_mar),
                    ("May slept 6 hours in March 2026.", d_mar),
                    ("Bob slept 7 hours in March 2026.", d_mar),
                ],
                "Did Alice sleep more in March 2026 than May and June did?",
                True,
            ),
            (
                "g1_mays_brother_ok",
                [
                    ("Alice hiked 10 miles in March 2026.", d_mar),
                    ("May's brother hiked 5 miles in March 2026.", d_mar),
                ],
                "Did Alice hike more in March 2026 than May's brother?",
                False,
            ),
            (
                "g1_augusts_month_ok",
                [
                    ("Bob sprinted 100m in February 2026.", d_feb),
                    ("Bob sprinted 120m in August 2026.", d_aug),
                ],
                "What was Bob's sprint in February 2026 vs August's?",
                False,
            ),
            (
                "g1_than_bob_may_ok",
                [("Alice scored 95 and Bob scored 80 in March 2026.", d_mar)],
                "Did Alice score higher in March 2026 than Bob may?",
                False,
            ),
            (
                "g1_may_2025_users_ok",
                [("Deployment happened on 2026-03-10 and 2025 users checked it.", d_mar)],
                "What happened in March 2026 and may 2025 users check?",
                False,
            ),
            (
                "g1_sing_and_march_ok",
                [("Alice sang and marched with Bob and Carol in April 2026.", d_apr)],
                "Did Alice sing and march with Bob vs Carol in April 2026?",
                False,
            ),
            (
                "g1_march_2026_yards_ok",
                [("Alice marched 2026 yards in April 2026.", d_apr)],
                "Did Alice march 2026 yards in April 2026?",
                False,
            ),
            # Group 2
            (
                "g2_without_talking_ok",
                [
                    ("Alice deployed in March 2026.", d_mar),
                    ("Alice talked to Carol in April 2026.", d_apr),
                ],
                "Did Alice deploy in March 2026 without talking to Carol in April 2026?",
                False,
            ),
            (
                "g2_without_talking_trap",
                [
                    ("Alice deployed in March 2026.", d_mar),
                    ("Alice deployed with Carol in April 2026.", d_apr),
                ],
                "Did Alice deploy in March 2026 without talking to Carol in April 2026?",
                True,
            ),
            (
                "g2_without_manager_checking_ok",
                [
                    ("Alice deployed in March 2026.", d_mar),
                    ("The manager checked logs in April 2026.", d_apr),
                ],
                "Did Alice deploy in March 2026 without the manager checking logs in April 2026?",
                False,
            ),
            (
                "g2_without_manager_checking_trap",
                [
                    ("Alice deployed in March 2026.", d_mar),
                    ("Alice checked logs in April 2026.", d_apr),
                ],
                "Did Alice deploy in March 2026 without the manager checking logs in April 2026?",
                True,
            ),
            (
                "g2_bob_wants_oranges_ok",
                [
                    ("Alice bought apples, bananas, and pears in March 2026.", d_mar),
                    ("Bob wants oranges in April 2026.", d_apr),
                ],
                "In March 2026, Alice bought apples, bananas, and pears, and Bob wants oranges in April 2026.",
                False,
            ),
            (
                "g2_bob_wants_oranges_trap",
                [
                    ("Alice bought apples, bananas, and pears in March 2026.", d_mar),
                    ("Bob bought oranges in April 2026.", d_apr),
                ],
                "In March 2026, Alice bought apples, bananas, and pears, and Bob wants oranges in April 2026.",
                True,
            ),
            (
                "g2_carol_dave_need_markers_ok",
                [
                    ("Alice packed books, pens, and folders in March 2026.", d_mar),
                    ("Carol and Dave need markers in April 2026.", d_apr),
                ],
                "In March 2026, Alice packed books, pens, and folders, and Carol and Dave need markers in April 2026.",
                False,
            ),
            (
                "g2_mary_jones_los_angeles_ok",
                [
                    ("Alice invited Tom, Jerry, and Mary Jones in March 2026.", d_mar),
                    ("Bob visited Los Angeles in April 2026.", d_apr),
                ],
                "In March 2026, Alice invited Tom, Jerry, and Mary Jones, and Bob visited Los Angeles in April 2026.",
                False,
            ),
            (
                "g2_los_angeles_oxford_ok",
                [
                    ("Alice visited Texas, Florida, and Los Angeles in March 2026.", d_mar),
                    ("Bob visited Seattle in April 2026.", d_apr),
                ],
                "In March 2026, Alice visited Texas, Florida, and Los Angeles, and Bob visited Seattle in April 2026.",
                False,
            ),
            (
                "g2_united_states_oxford_ok",
                [
                    ("Alice visited Canada, Mexico, and the United States in March 2026.", d_mar),
                    ("Bob visited Japan in April 2026.", d_apr),
                ],
                "In March 2026, Alice visited Canada, Mexico, and the United States, and Bob visited Japan in April 2026.",
                False,
            ),
            (
                "g2_stack_up_against_ok",
                [
                    ("Alice scored 90 points in March 2026.", d_mar),
                    ("Alice scored 75 points in April 2026.", d_apr),
                ],
                "How did Alice's score in March 2026 stack up against April?",
                False,
            ),
            (
                "g2_beat_april_ok",
                [
                    ("Alice scored 90 points in March 2026.", d_mar),
                    ("Alice scored 75 points in April 2026.", d_apr),
                ],
                "How did Alice's score in March 2026 beat April?",
                False,
            ),
            (
                "g2_engineer_architect_ok",
                [
                    ("The engineer inspected the bridge in March 2026.", d_mar),
                    ("The architect inspected the bridge in April 2026.", d_apr),
                ],
                "Did the engineer inspect the bridge in March 2026 and the architect in April 2026?",
                False,
            ),
            (
                "g2_engineer_check_trap",
                [
                    ("The engineer checked the bridge in March 2026.", d_mar),
                    ("The architect ate lunch in April 2026.", d_apr),
                ],
                "Did the engineer check the bridge in March 2026 and the architect in April 2026?",
                True,
            ),
            (
                "g2_dig_trench_ok",
                [
                    ("Alice dug a trench in March 2026.", d_mar),
                    ("Bob was digging a trench in April 2026.", d_apr),
                ],
                "Did Alice dig a trench in March 2026 and Bob in April 2026?",
                False,
            ),
            (
                "g2_long_coord_det_ok",
                [
                    ("Alice ran 10 miles in March 2026.", d_mar),
                    ("The senior software quality engineer and the director ran 5 miles in April 2026.", d_apr),
                ],
                "Did Alice run in March 2026 more than the senior software quality engineer and the director did in April 2026?",
                False,
            ),
            (
                "g2_krakow_bavaria_georgia_ok",
                [
                    ("Alice flew to Germany in March 2026.", d_mar),
                    ("Alice flew to Krakow in April 2026.", d_apr),
                ],
                "Did Alice fly to Germany in March 2026 instead of Krakow in April 2026?",
                False,
            ),
            (
                "g2_bavaria_trap",
                [
                    ("Alice flew to Germany in March 2026.", d_mar),
                    ("Bob flew to Bavaria in April 2026.", d_apr),
                ],
                "Did Alice fly to Germany in March 2026 instead of Bavaria in April 2026?",
                True,
            ),
            (
                "g2_georgia_ok",
                [
                    ("Alice flew to Germany in March 2026.", d_mar),
                    ("Alice flew to Georgia in April 2026.", d_apr),
                ],
                "Did Alice fly to Germany in March 2026 instead of Georgia in April 2026?",
                False,
            ),
            # Group 3
            (
                "g3_on_leave_trap",
                [
                    ("Alice walked in March 2026.", d_mar),
                    ("Bob's colleague left early in April 2026.", d_apr),
                ],
                "Did Alice take a walk in March 2026 and was Bob on leave in April 2026?",
                True,
            ),
            (
                "g3_take_leave_ok",
                [
                    ("Alice walked in March 2026.", d_mar),
                    ("Bob took leave in April 2026.", d_apr),
                ],
                "Did Alice take a walk in March 2026 and did Bob take leave in April 2026?",
                False,
            ),
            (
                "g3_let_dog_run_fast_trap",
                [
                    ("Alice went for a run in March 2026.", d_mar),
                    ("Bob let the dog run fast in April 2026.", d_apr),
                ],
                "Did Alice go for a run in March 2026 and Bob go for a run in April 2026?",
                True,
            ),
            (
                "g3_saw_yesterday_left_trap",
                [
                    ("Alice walked in January 2026.", d_jan),
                    ("Alice saw yesterday a neighbor left in February 2026.", d_feb),
                ],
                "Did Alice walk in January 2026 and go to the left in February 2026?",
                True,
            ),
            (
                "g3_copy_notes_ok",
                [
                    ("Alice copied notes in March 2026.", d_mar),
                    ("Bob copies notes in April 2026.", d_apr),
                ],
                "Did Alice copy notes in March 2026 and Bob in April 2026?",
                False,
            ),
        ]

        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r12_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            res = eng.retrieve(query, tenant_id=t_case, record_access=False)
            assert res.abstained is expect_abstain, (
                f"[{backend}] {label}: expected abstained={expect_abstain}, got {res.abstained}"
            )
            for hit in res.hits:
                assert hit.text in ingested_texts, (
                    f"[{backend}] {label}: Hit.text mutated: {hit.text!r}"
                )
    finally:
        eng.close()






def test_r13_unit_open_class_temporal_and_morphology_helpers() -> None:
    """Direct unit checks for Iteration 13 open-class temporal & morphological rules."""
    from mnemosyne.retrieval import (
        _is_sentence_initial_modal_may_after,
        normalise_query_term,
        query_time_window,
        similar_query_terms,
        window_support_query,
    )

    now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)

    # Cluster A.1: ANY capitalized non-stopword proper-noun subject in window_support_query
    w_july = query_time_window("July wrote in March 2026?", now, query_timezone="UTC")
    assert w_july is not None
    assert "July wrote" in window_support_query(w_july)

    w_may = query_time_window("May asked about Paris in March 2026?", now, query_timezone="UTC")
    assert w_may is not None
    assert "May asked" in window_support_query(w_may)

    w_aug = query_time_window("Did August write in March 2026?", now, query_timezone="UTC")
    assert w_aug is not None
    assert "Did August write" in window_support_query(w_aug)

    w_who = query_time_window("What did I ask in March 2026?", now, query_timezone="UTC")
    assert w_who is not None
    assert "ask" not in window_support_query(w_who).lower()

    # Cluster A.2: possessive May's / 3sg -s / <adv>+<past/3sg> never treated as modal may
    assert _is_sentence_initial_modal_may_after("'s the winner") is False
    assert _is_sentence_initial_modal_may_after(" asks a question") is False
    assert _is_sentence_initial_modal_may_after(" often hikes alone") is False
    assert _is_sentence_initial_modal_may_after(" always hiked alone") is False
    assert _is_sentence_initial_modal_may_after(" always hike alone?") is True
    assert _is_sentence_initial_modal_may_after(" perhaps go now?") is True

    # Open-class finite past detection in query_time_window
    assert query_time_window("May hiked the ridge in March 2026?", now) is not None
    assert query_time_window("May wrote notes in March 2026?", now) is not None
    assert query_time_window("I'm tired today", now) is None

    # Cluster C.4: open-class 3-letter VCe / Cue / Cie & -ies without closed wordlists
    assert normalise_query_term("age") == "age"
    assert similar_query_terms("age", "ages") is True
    assert similar_query_terms("age", "aged") is True
    assert similar_query_terms("age", "aging") is True
    assert similar_query_terms("cue", "cued") is True
    assert similar_query_terms("cue", "cueing") is True
    assert similar_query_terms("selfie", "selfies") is True
    assert similar_query_terms("beanie", "beanies") is True
    assert similar_query_terms("movie", "movies") is True
    assert similar_query_terms("julie", "july") is False
    assert similar_query_terms("marie", "mary") is False


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r13_open_class_clusters_abc_and_unseen_variants(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 13 3-backend open-class structural regression matrix across Clusters A, B, and C."""
    d_feb25 = datetime(2025, 2, 15, 10, 0, tzinfo=UTC)
    d_apr25 = datetime(2025, 4, 15, 10, 0, tzinfo=UTC)
    d_may25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
    d_jun25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
    d_jul25 = datetime(2025, 7, 15, 10, 0, tzinfo=UTC)
    d_sep25 = datetime(2025, 9, 15, 10, 0, tzinfo=UTC)
    d_oct25 = datetime(2025, 10, 15, 10, 0, tzinfo=UTC)
    d_mar26 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)
    d_apr26 = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster A.1: open-class proper-noun framing + implicit created_at + multi-subject comparative
        (
            "a1_july_wrote_ok",
            [("July wrote a travel journal in March 2026.", d_mar26)],
            "July wrote in March 2026?",
            False,
        ),
        (
            "a1_may_implicit_created_at_ok",
            [("May hiked the ridge.", d_mar26)],
            "May hiked the ridge in March 2026?",
            False,
        ),
        (
            "a1_alice_bob_comp_ok",
            [("Alice won 5 medals, while Bob won 3 medals.", d_mar26)],
            "Did Alice win more medals than Bob?",
            False,
        ),
        (
            "a1_alice_bob_comp_trap",
            [("Alice won 5 medals, while Carol won 3 medals.", d_mar26)],
            "Did Alice win more medals than Bob?",
            True,
        ),
        (
            "a1_may_june_comp_ok",
            [("May completed 40 puzzles, while June completed 25 puzzles.", d_mar26)],
            "Did May complete more puzzles than June?",
            False,
        ),
        # Cluster A.3: elided & Oxford-comma coordinated person-months vs calendar month comparison
        (
            "a3_elided_may_june_ok",
            [
                ("May painted 8 portraits in March 2026.", d_mar26),
                ("June painted 6 portraits in March 2026.", d_mar26),
            ],
            "Did May paint more portraits in March 2026 than June?",
            False,
        ),
        (
            "a3_oxford_june_july_august_ok",
            [
                ("May sketched 9 landscapes in March 2026.", d_mar26),
                ("June sketched 4 landscapes in March 2026.", d_mar26),
                ("July sketched 4 landscapes in March 2026.", d_mar26),
                ("August sketched 4 landscapes in March 2026.", d_mar26),
            ],
            "Did May sketch more landscapes in March 2026 than June, July, and August did?",
            False,
        ),
        (
            "a3_oxford_trap_missing_august",
            [
                ("May sketched 9 landscapes in March 2026.", d_mar26),
                ("June sketched 4 landscapes in March 2026.", d_mar26),
                ("July sketched 4 landscapes in March 2026.", d_mar26),
            ],
            "Did May sketch more landscapes in March 2026 than June, July, and August did?",
            True,
        ),
        (
            "a3_march2026_vs_may_june_calendar_trap",
            [("March 2026 saw 12 workshops, whereas June saw 15 workshops.", d_mar26)],
            "Did March 2026 see more workshops than May and June?",
            True,
        ),
        # Cluster A.4: anchored _COMP_C1_FWD_RE, post_vs_pat, open-class possessive attrs, year-count units, comma lowercase march
        (
            "a4_aprils_score_mays_spending_ok",
            [
                ("April scored 72 points.", d_apr26),
                ("May spent 40 dollars.", d_apr26),
            ],
            "What was April's score and May's spending?",
            False,
        ),
        (
            "a4_mays_brother_ok",
            [("May's brother arrived on Tuesday.", d_mar26)],
            "Who was May's brother?",
            False,
        ),
        (
            "a4_instead_of_june_in_march2026_trap",
            [("We met in May in March 2026.", d_mar26)],
            "Did we meet in June in March 2026?",
            True,
        ),
        (
            "a4_march_2026_paces_ok",
            [("The team marched 2026 paces in March 2026.", d_mar26)],
            "Did the team march 2026 paces in March 2026?",
            False,
        ),
        (
            "a4_comma_lowercase_march_not_date_trap",
            [("Alice, march downtown in January 2026!", datetime(2026, 1, 15, 10, 0, tzinfo=UTC))],
            "Did Alice, march downtown in March 2026?",
            True,
        ),
        # Cluster B.1: unseen places + strict locative + no person false-positive alt
        (
            "b1_bruges_alsace_surface_ok",
            [
                ("Alice lived in Bruges in January 2025.", datetime(2025, 1, 15, 10, 0, tzinfo=UTC)),
                ("Alice lived in Alsace in February 2025.", d_feb25),
            ],
            "Did Alice live in Bruges in January 2025 instead of Alsace in February 2025?",
            False,
        ),
        (
            "b1_bruges_alsace_wrong_subj_trap",
            [
                ("Alice lived in Bruges in January 2025.", datetime(2025, 1, 15, 10, 0, tzinfo=UTC)),
                ("Bob lived in Alsace in February 2025.", d_feb25),
            ],
            "Did Alice live in Bruges in January 2025 instead of Alsace in February 2025?",
            True,
        ),
        (
            "b1_unlisted_person_visit_strict_loc_trap",
            [
                ("Alice lived in Bavaria in May 2025.", d_may25),
                ("Alice visited Elena in June 2025.", d_jun25),
            ],
            "Did Alice live in Bavaria in May 2025 instead of Elena in June 2025?",
            True,
        ),
        (
            "b1_unlisted_person_in_prep_still_rejected_trap",
            [
                ("Alice lived in Bavaria in May 2025.", d_may25),
                ("Alice met Marcus in June 2025.", d_jun25),
            ],
            "Did Alice live in Bavaria in May 2025 instead of in Marcus in June 2025?",
            True,
        ),
        # Cluster B.2-B.6: preverbal adverbs, infinitive, exceed possessive, det subject, multi-word gerund, inanimate vs person
        (
            "b2_preverbal_still_wants_ok",
            [("Bob still wants oranges.", d_jun25)],
            "Does Bob still want oranges?",
            False,
        ),
        (
            "b2_prefer_to_hike_ok",
            [("Carol and Dave prefer to hike in June 2025.", d_jun25)],
            "Did Carol and Dave prefer to hike in June 2025?",
            False,
        ),
        (
            "b3_beat_bobs_score_ok",
            [("Alice beat Bob's score in April 2025.", d_apr25)],
            "Did Alice beat Bob's score in April 2025?",
            False,
        ),
        (
            "b4_the_manager_and_the_architect_ok",
            [("The manager and the architect reviewed it in April 2025.", d_apr25)],
            "Did the manager and the architect review it in April 2025?",
            False,
        ),
        (
            "b5_multiword_gerund_mary_jones_ok",
            [("They deployed without Mary Jones checking logs in July 2025.", d_jul25)],
            "Did they deploy without Mary Jones checking logs in July 2025?",
            False,
        ),
        (
            "b6_learn_python_and_bob_subject_ok",
            [
                ("I learned Python in August 2025.", datetime(2025, 8, 15, 10, 0, tzinfo=UTC)),
                ("Bob learned Rust in September 2025.", d_sep25),
            ],
            "Did I learn Python in August 2025 and Bob in September 2025?",
            False,
        ),
        (
            "b6_learn_python_and_bob_wrong_person_trap",
            [
                ("I learned Python in August 2025.", datetime(2025, 8, 15, 10, 0, tzinfo=UTC)),
                ("Carol learned Rust in September 2025.", d_sep25),
            ],
            "Did I learn Python in August 2025 and Bob in September 2025?",
            True,
        ),
        (
            "b6_meet_alice_and_bob_obj_continuation_ok",
            [
                ("I met Alice in August 2025.", datetime(2025, 8, 15, 10, 0, tzinfo=UTC)),
                ("I met Bob in September 2025.", d_sep25),
            ],
            "Did I meet Alice in August 2025 and Bob in September 2025?",
            False,
        ),
        (
            "b6_meet_alice_and_bob_unrelated_verb_trap",
            [
                ("I met Alice in August 2025.", datetime(2025, 8, 15, 10, 0, tzinfo=UTC)),
                ("Bob hiked alone in September 2025.", d_sep25),
            ],
            "Did I meet Alice in August 2025 and Bob in September 2025?",
            True,
        ),
        # Cluster C.1-C.4: possessive homographs, causative/perception, multi-word temporal lookback, 3-letter VCe & -ies
        (
            "c1_carols_run_possessive_event_ok",
            [
                ("Carol hiked in September 2025.", d_sep25),
                ("Carol's run was fast in October 2025.", d_oct25),
            ],
            "Did Carol hike in September 2025 and run in October 2025?",
            False,
        ),
        (
            "c1_bobs_swim_possessive_event_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob's swim lasted an hour in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and swim in October 2025?",
            False,
        ),
        (
            "c1_carols_watch_non_action_trap",
            [
                ("Carol hiked in September 2025.", d_sep25),
                ("Carol's watch stopped in October 2025.", d_oct25),
            ],
            "Did Carol hike in September 2025 and watch the parade in October 2025?",
            True,
        ),
        (
            "c1_query_possessive_watch_non_action_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Carol watched closely in October 2025.", d_oct25),
            ],
            "How was Bob's hike in September 2025 and Carol's watch in October 2025?",
            True,
        ),
        (
            "c1_query_possessive_run_exempt_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Carol ran fast in October 2025.", d_oct25),
            ],
            "How was Bob's hike in September 2025 and Carol's run in October 2025?",
            False,
        ),
        (
            "c1_bobs_ring_non_action_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob's ring fell off in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and ring the bell in October 2025?",
            True,
        ),
        (
            "c2_had_a_friend_run_verb_vs_noun_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob had a friend run a marathon in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and go for a run in October 2025?",
            True,
        ),
        (
            "c2_had_a_terrible_swim_noun_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob had a terrible swim in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and go for a swim in October 2025?",
            False,
        ),
        (
            "c2_had_a_coffee_break_noun_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob had a coffee break in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and take a break in October 2025?",
            False,
        ),
        (
            "c2_let_neighbor_break_verb_vs_noun_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob let a neighbor break the lock in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and take a break in October 2025?",
            True,
        ),
        (
            "c3_last_week_neighbor_left_verb_not_noun_trap",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice saw last week a neighbor left a blue beanie in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and go to the left in October 2025?",
            True,
        ),
        (
            "c3_on_the_left_noun_ok",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice went to the left in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and go to the left in October 2025?",
            False,
        ),
        (
            "c4_selfies_beanie_aging_ok",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice took selfies in October 2025 as the cheese was aging.", d_oct25),
            ],
            "Did Alice hike in September 2025 and take a selfie as the cheese aged in October 2025?",
            False,
        ),
        (
            "c4_julie_july_never_conflated_trap",
            [("July went to the store in October 2025.", d_oct25)],
            "Did Julie go to the store in October 2025?",
            True,
        ),
        (
            "c4_marie_mary_never_conflated_trap",
            [("Mary went to the store in October 2025.", d_oct25)],
            "Did Marie go to the store in October 2025?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r13_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()











def test_r14_unit_clusters_abc_helpers_and_morphology() -> None:
    """Direct unit checks for Iteration 14 open-class helpers across Clusters A, B, and C."""
    from mnemosyne.models import Hit
    from mnemosyne.retrieval import (
        _is_sentence_initial_modal_may_after,
        normalise_query_term,
        query_support,
        query_time_window,
        similar_query_terms,
        window_support_query,
    )

    now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)

    # Cluster A.2: modal auxiliaries & 3sg auxiliary verbs + contractions
    assert _is_sentence_initial_modal_may_after(" will hike in March 2026?") is False
    assert _is_sentence_initial_modal_may_after(" can swim in March 2026?") is False
    assert _is_sentence_initial_modal_may_after(" could run in March 2026?") is False
    assert _is_sentence_initial_modal_may_after(" also has a bike?") is False
    assert _is_sentence_initial_modal_may_after(" also doesn't like coffee?") is False
    assert _is_sentence_initial_modal_may_after(" I ask?") is True
    assert _is_sentence_initial_modal_may_after(" Alice hike?") is True
    assert _is_sentence_initial_modal_may_after(" something happen?") is True
    assert _is_sentence_initial_modal_may_after(" always hike alone?") is True
    assert _is_sentence_initial_modal_may_after(" perhaps go now?") is True

    # Cluster A.3: window_support_query retains framing verbs after overt third-party subjects
    for w_q in (
        "Did Nora sleep better in January 2026 than July's brother wrote?",
        "Did Nora sleep better in January 2026 than the manager wrote?",
        "Did Nora sleep better in January 2026 than July also wrote?",
        "Did Nora sleep better in January 2026 than July originally wrote?",
    ):
        win = query_time_window(w_q, now, query_timezone="UTC")
        assert win is not None
        assert "wrote" in window_support_query(win).lower(), w_q

    # Cluster A.4: _has_query_past_cue participial -ed adjectives & curly apostrophes
    for non_past_q in (
        "I'm very tired today",
        "I\u2019m very tired today",
        "She's really excited today",
        "Why is she so excited today?",
        "Can you recommend a good used bike today?",
        "Can you recommend the suggested fix today?",
    ):
        assert query_time_window(non_past_q, now) is None, non_past_q

    for past_q in (
        "What happened today?",
        "The manager used a bike today?",
        "What was the suggested fix today?",
        "Bob thinks a friend baked bread yesterday?",
    ):
        assert query_time_window(past_q, now) is not None, past_q

    # Cluster A.5: curly-apostrophe conj_matches in query_support
    hit_ap = Hit(
        id="h1",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="April scored 72 points and May spent 40 dollars.",
        score=1.0,
        channel="source",
    )
    sup_ok = query_support("What was April\u2019s score and May\u2019s spending?", [hit_ap])
    assert sup_ok["anchor_grounding"]["satisfied"] is True
    assert sup_ok["anchor_grounding"]["missing_conjunctions"] == []

    # Cluster C.4: Cye / Vye 3-letter stem normalization & similarity
    assert normalise_query_term("dyed") == "dye"
    assert normalise_query_term("dyeing") == "dye"
    assert normalise_query_term("eyed") == "eye"
    assert normalise_query_term("eying") == "eye"
    assert normalise_query_term("eyeing") == "eye"
    assert normalise_query_term("dying") == "die"
    assert normalise_query_term("died") == "die"
    assert normalise_query_term("played") == "play"
    assert normalise_query_term("red") == "red"
    assert similar_query_terms("dyed", "dyeing") is True
    assert similar_query_terms("dye", "dyes") is True
    assert similar_query_terms("eyed", "eyeing") is True
    assert similar_query_terms("eye", "eyes") is True
    assert similar_query_terms("dye", "dying") is False
    assert similar_query_terms("died", "dyed") is False


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r14_3backend_dual_tz_clusters_abc_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 14 3-backend x Dual-TZ open-class matrix across Clusters A, B, and C."""
    d_may25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
    d_jun25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
    d_sep25 = datetime(2025, 9, 15, 10, 0, tzinfo=UTC)
    d_oct25 = datetime(2025, 10, 15, 10, 0, tzinfo=UTC)
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar26 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)
    d_apr26 = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster A.1: sentence-initial "May's"
        (
            "a1_mays_winner_trap",
            [("Bob is the winner in March 2026.", d_mar26)],
            "May's the winner in March 2026?",
            True,
        ),
        (
            "a1_mays_winner_ok",
            [("May is the winner in March 2026.", d_mar26)],
            "May's the winner in March 2026?",
            False,
        ),
        (
            "a1_mays_fast_trap",
            [("Bob is fast in March 2026.", d_mar26)],
            "May's fast in March 2026?",
            True,
        ),
        (
            "a1_mays_in_paris_trap",
            [("Bob is in Paris in March 2026.", d_mar26)],
            "May's in Paris in March 2026?",
            True,
        ),
        (
            "a1_mays_doctor_trap",
            [("Bob is a doctor in March 2026.", d_mar26)],
            "May's a doctor in March 2026?",
            True,
        ),
        # Cluster A.2: Modal "May" vs modal auxiliaries & 3sg aux
        (
            "a2_may_will_hike_trap",
            [("Bob will hike in March 2026.", d_mar26)],
            "May will hike in March 2026?",
            True,
        ),
        (
            "a2_may_can_swim_trap",
            [("Bob can swim fast in March 2026.", d_mar26)],
            "May can swim in March 2026?",
            True,
        ),
        (
            "a2_may_could_run_trap",
            [("Bob could run fast in March 2026.", d_mar26)],
            "May could run in March 2026?",
            True,
        ),
        (
            "a2_may_also_has_bike_trap",
            [("Alice has a bike.", d_mar26)],
            "May also has a bike?",
            True,
        ),
        (
            "a2_may_i_ask_modal_ok",
            [("Alice hiked in March 2026.", d_mar26)],
            "May I ask what Alice did in March 2026?",
            False,
        ),
        # Cluster A.3: Comparative subject-verb binding + NP/adverb subjects
        (
            "a3_comp_swapped_subj_verb_trap",
            [
                ("Nora wrote 3 pages in January 2026.", d_jan26),
                ("July slept 9 hours in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than July wrote?",
            True,
        ),
        (
            "a3_comp_matching_subj_verb_ok",
            [
                ("Nora slept 9 hours in January 2026.", d_jan26),
                ("July wrote 3 pages in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than July wrote?",
            False,
        ),
        (
            "a3_comp_julys_brother_trap",
            [
                ("Nora slept 9 hours in January 2026.", d_jan26),
                ("July's brother drank tea in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than July's brother wrote?",
            True,
        ),
        (
            "a3_comp_julys_brother_ok",
            [
                ("Nora slept 9 hours in January 2026.", d_jan26),
                ("July's brother wrote 3 pages in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than July's brother wrote?",
            False,
        ),
        (
            "a3_comp_manager_trap",
            [
                ("Nora slept 9 hours in January 2026.", d_jan26),
                ("The manager drank tea in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than the manager wrote?",
            True,
        ),
        (
            "a3_comp_manager_ok",
            [
                ("Nora slept 9 hours in January 2026.", d_jan26),
                ("The manager wrote 3 pages in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than the manager wrote?",
            False,
        ),
        (
            "a3_comp_july_also_wrote_trap",
            [
                ("Nora slept 9 hours in January 2026.", d_jan26),
                ("July also slept 7 hours in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than July also wrote?",
            True,
        ),
        # Cluster B.1: Open-class coordinated verbs
        (
            "b1_read_story_and_dye_fabric_ok",
            [
                ("Alice read stories in May 2025.", d_may25),
                ("Alice was dyeing fabric in June 2025.", d_jun25),
            ],
            "Did Alice read a story in May 2025 and dye fabric in June 2025?",
            False,
        ),
        (
            "b1_age_cheese_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice was aging cheese in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and age cheese in February 2026?",
            False,
        ),
        (
            "b1_cue_actors_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice was cueing actors in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and cue actors in February 2026?",
            False,
        ),
        (
            "b1_climb_mountains_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice climbed mountains in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and climb mountains in February 2026?",
            False,
        ),
        (
            "b1_glue_boards_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice was gluing boards in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and glue boards in February 2026?",
            False,
        ),
        (
            "b1_cue_songs_hoodie_ok",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice wore hoodies while cueing songs in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and cue songs in a hoodie in October 2025?",
            False,
        ),
        (
            "b1_climb_mountain_kayak_river_ok",
            [
                ("Alice climbed a mountain in September 2025.", d_sep25),
                ("Alice kayaked a river in October 2025.", d_oct25),
            ],
            "Did Alice climb a mountain in September 2025 and kayak a river in October 2025?",
            False,
        ),
        (
            "b1_and_also_climb_ok",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice climbed in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and also climb in October 2025?",
            False,
        ),
        (
            "b1_and_climb_everest_ok",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice climbed Everest in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and climb Everest in October 2025?",
            False,
        ),
        (
            "b1_comma_and_climb_ok",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice climbed in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025, and climb in October 2025?",
            False,
        ),
        (
            "b1_coffee_and_tea_np_trap",
            [
                ("Alice bought coffee in March 2026.", d_mar26),
                ("Alice drank tea in April 2026.", d_apr26),
            ],
            "Did Alice buy coffee in March 2026 and tea in April 2026?",
            True,
        ),
        # Cluster B.2: Unseen places + person-contrast traps
        *(
            (
                f"b2_unseen_place_{city.lower()}_ok",
                [
                    ("Nora flew to France in March 2026.", d_mar26),
                    (f"Nora flew to {city} in April 2026.", d_apr26),
                ],
                f"Did Nora fly to France in March 2026 instead of {city} in April 2026?",
                False,
            )
            for city in ("Delft", "Siena", "Dijon", "Girona", "Avignon", "Galway", "Oxford")
        ),
        (
            "b2_unseen_delft_wrong_subj_trap",
            [
                ("Nora flew to France in March 2026.", d_mar26),
                ("Bob flew to Delft in April 2026.", d_apr26),
            ],
            "Did Nora fly to France in March 2026 instead of Delft in April 2026?",
            True,
        ),
        *(
            (
                f"b2_person_contrast_{person.lower()}_to_visit_trap",
                [
                    ("Alice flew to Paris in March 2026.", d_mar26),
                    (f"Alice flew to Berlin to visit {person} in April 2026.", d_apr26),
                ],
                f"Did Alice fly to Paris in March 2026 instead of {person} in April 2026?",
                True,
            )
            for person in ("Elena", "Sora", "Nadia", "Marcus", "Kieran")
        ),
        *(
            (
                f"b2_person_contrast_{person.lower()}_direct_to_trap",
                [
                    ("Alice flew to Paris in March 2026.", d_mar26),
                    (f"Alice flew to {person} in April 2026.", d_apr26),
                ],
                f"Did Alice fly to Paris in March 2026 instead of {person} in April 2026?",
                True,
            )
            for person in ("Elena", "Sora", "Nadia", "Marcus")
        ),
        (
            "b2_person_contrast_kieran_direct_to_trap",
            [
                ("Alice flew to Paris in March 2026.", d_mar26),
                ("Alice flew to Berlin and met Kieran in April 2026.", d_apr26),
            ],
            "Did Alice fly to Paris in March 2026 instead of Kieran in April 2026?",
            True,
        ),
        # Cluster B.3: to <verb> infinitives + go to work
        (
            "b3_prefer_to_run_ok",
            [
                ("Alice packed books, pens, and folders in March 2026.", d_mar26),
                ("Carol and Dave prefer to run in April 2026.", d_apr26),
            ],
            "In March 2026, Alice packed books, pens, and folders, and Carol and Dave prefer to run in April 2026?",
            False,
        ),
        (
            "b3_hope_to_win_ok",
            [
                ("Alice packed books in March 2026.", d_mar26),
                ("Carol and Dave hope to win in April 2026.", d_apr26),
            ],
            "Did Alice pack books in March 2026 and Carol and Dave hope to win in April 2026?",
            False,
        ),
        (
            "b3_hope_to_swim_ok",
            [
                ("Alice packed books in March 2026.", d_mar26),
                ("Carol and Dave hope to swim in April 2026.", d_apr26),
            ],
            "Did Alice pack books in March 2026 and Carol and Dave hope to swim in April 2026?",
            False,
        ),
        (
            "b3_want_to_drive_ok",
            [
                ("Alice packed books in March 2026.", d_mar26),
                ("Carol and Dave want to drive in April 2026.", d_apr26),
            ],
            "Did Alice pack books in March 2026 and Carol and Dave want to drive in April 2026?",
            False,
        ),
        (
            "b3_go_to_work_ok",
            [
                ("Alice hiked in March 2026.", d_mar26),
                ("Bob went to work in April 2026.", d_apr26),
            ],
            "Did Alice hike in March 2026 and Bob go to work in April 2026?",
            False,
        ),
        # Cluster B.4: was_coord_np_pending VP vs NP
        (
            "b4_bake_cake_and_drink_tea_ok",
            [
                ("Alice baked a cake and drank tea in February 2026.", d_feb26),
                ("Alice baked a cake and drank tea in March 2026.", d_mar26),
            ],
            "Did Alice bake a cake and drink tea in February 2026 compared to March 2026?",
            False,
        ),
        (
            "b4_tie_and_watch_np_trap",
            [
                ("Alice hiked in February 2026.", d_feb26),
                ("Alice bought a tie and watched TV in March 2026.", d_mar26),
            ],
            "Did Alice hike in February 2026 and buy a tie and watch in March 2026?",
            True,
        ),
        (
            "b4_red_tie_blue_watch_np_trap",
            [
                ("Alice hiked in February 2026.", d_feb26),
                ("Alice bought a red tie and watched TV in March 2026.", d_mar26),
            ],
            "Did Alice hike in February 2026 and buy a red tie and blue watch in March 2026?",
            True,
        ),
        (
            "b4_apple_pie_cherry_pie_np_ok",
            [
                ("Alice hiked in February 2026.", d_feb26),
                ("Alice baked an apple pie and cherry pie in March 2026.", d_mar26),
            ],
            "Did Alice hike in February 2026 and bake an apple pie and cherry pie in March 2026?",
            False,
        ),
        (
            "b4_tulips_and_roses_np_trap",
            [
                ("Alice hiked in February 2026.", d_feb26),
                ("Alice planted tulips in March 2026.", d_mar26),
            ],
            "Did Alice hike in February 2026 and plant tulips and roses in March 2026?",
            True,
        ),
        # Cluster B.5: multiword_proper separator reset
        (
            "b5_june_slash_july_ok",
            [
                ("June attended the summit in March 2026.", d_mar26),
                ("July attended the summit in March 2026.", d_mar26),
            ],
            "Did June / July attend the summit in March 2026?",
            False,
        ),
        (
            "b5_alice_amp_bob_ok",
            [
                ("Alice attended the summit in March 2026.", d_mar26),
                ("Bob attended the summit in March 2026.", d_mar26),
            ],
            "Did Alice & Bob attend the summit in March 2026?",
            False,
        ),
        # Cluster C.1: open-class causatives & perception
        (
            "c1_go_for_jump_saw_friend_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob saw a friend jump in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and go for a jump in October 2025?",
            True,
        ),
        (
            "c1_take_stroll_watched_neighbor_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob watched a neighbor stroll in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and take a stroll in October 2025?",
            True,
        ),
        (
            "c1_take_nap_had_baby_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob had the baby nap in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and take a nap in October 2025?",
            True,
        ),
        (
            "c1_take_walk_watched_friend_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob watched a friend walk in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and take a walk in October 2025?",
            True,
        ),
        (
            "c1_saw_tom_jump_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob saw Tom jump in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and go for a jump in October 2025?",
            True,
        ),
        (
            "c1_watched_her_stroll_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob watched her stroll in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and take a stroll in October 2025?",
            True,
        ),
        (
            "c1_go_for_jump_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob went for a jump in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and go for a jump in October 2025?",
            False,
        ),
        (
            "c1_take_long_stroll_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob took a long stroll in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and take a stroll in October 2025?",
            False,
        ),
        (
            "c1_made_birthday_cake_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob made a birthday cake in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and make a birthday cake in October 2025?",
            False,
        ),
        # Cluster C.2: p1 == "s" pre-nominal modifier guard
        (
            "c2_bobs_left_hand_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's left hand hurt in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go to the left in February 2026?",
            True,
        ),
        (
            "c2_alices_left_arm_trap",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice's left arm ached in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and go to the left in February 2026?",
            True,
        ),
        # Cluster C.3: Pattern 2 multi-word temporal phrase lookback
        (
            "c3_more_than_two_weeks_ago_trap",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice saw more than two weeks ago a neighbor left in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and go to the left in February 2026?",
            True,
        ),
        (
            "c3_little_over_three_days_ago_trap",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice heard a little over three days ago a guest left in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and go to the left in February 2026?",
            True,
        ),
        # Cluster C.4: Cye / Vye stems
        (
            "c4_dyed_dyeing_ok",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice ate brownies while dyeing fabric in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and eat a brownie as she dyed fabric in October 2025?",
            False,
        ),
        (
            "c4_she_dyed_fabric_ok",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice was dyeing fabric in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and she dyed fabric in October 2025?",
            False,
        ),
        (
            "c4_eyed_eyeing_ok",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice was eyeing the cake in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and eye the cake in October 2025?",
            False,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r14_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()











def test_r15_unit_clusters_abc_structural_fixes() -> None:
    """Direct unit checks for Iteration 15 open-class structural fixes across Clusters A, B, and C."""
    from mnemosyne.retrieval import (
        _canonical_clause_term,
        _is_sentence_initial_modal_may_after,
        normalise_query_term,
        query_time_window,
        similar_query_terms,
        window_support_query,
    )

    now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)

    # Cluster A.4: multi-adverb modal "May" scan
    assert _is_sentence_initial_modal_may_after(" also really liked baking in March 2026?") is False
    assert _is_sentence_initial_modal_may_after(" probably still has a bike?") is False
    assert _is_sentence_initial_modal_may_after(" always hike alone?") is True
    assert _is_sentence_initial_modal_may_after(" always hike in March 2026?") is True
    assert _is_sentence_initial_modal_may_after(" perhaps go now?") is True
    assert _is_sentence_initial_modal_may_after(" I ask?") is True

    # Cluster A.3: 5+-token det-NP subjects in window_support_query
    win = query_time_window(
        "Did Nora sleep better in January 2026 than the senior backend engineering manager wrote?",
        now,
        query_timezone="UTC",
    )
    assert win is not None
    assert "wrote" in window_support_query(win).lower()

    # Cluster A.5: _has_query_past_cue copula, irregular participles, degree adverbials, wh-contractions
    for non_past_q in (
        "Why is my friend so excited today?",
        "Why are the kids tired today?",
        "Why\u2019s she excited today?",
        "Why's she excited today?",
        "How is the team excited today?",
        "When is the suggested fix needed today?",
        "I'm a bit tired today.",
        "I'm a little bit tired today.",
        "Why is the suggested fix broken today?",
    ):
        assert query_time_window(non_past_q, now) is None, non_past_q

    for past_q in (
        "Did Bob think a friend baked bread today?",
        "Bob thinks a friend baked bread yesterday?",
        "The manager used a bike today?",
        "What happened today?",
        "What was the suggested fix today?",
        "Why is she saying a friend baked bread today?",
    ):
        assert query_time_window(past_q, now) is not None, past_q

    # Cluster C.4 & B.3 morphology
    assert normalise_query_term("hoed") == "hoe"
    assert normalise_query_term("toed") == "toe"
    assert normalise_query_term("shoed") == "shoe"
    assert normalise_query_term("dyes") == "dye"
    assert normalise_query_term("eyes") == "eye"
    assert normalise_query_term("yes") == "yes"
    assert normalise_query_term("going") == "going"
    assert normalise_query_term("doing") == "doing"
    assert normalise_query_term("ground") == "ground"
    assert _canonical_clause_term("ground") == "grind"
    assert similar_query_terms("hoe", "hoed") is True
    assert similar_query_terms("shoed", "shoeing") is True
    assert similar_query_terms("canoed", "canoeing") is True
    assert similar_query_terms("tiptoed", "tiptoeing") is True
    assert similar_query_terms("do", "does") is False
    assert similar_query_terms("go", "goes") is False


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r15_3backend_dual_tz_clusters_abc_matrix(
    backend: str, tmp_path: Path
) -> None:
    """3-backend x Dual-TZ regression matrix covering all Iteration 15 Cluster A, B, and C fixes."""
    d_may25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
    d_jun25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
    d_sep25 = datetime(2025, 9, 15, 10, 0, tzinfo=UTC)
    d_oct25 = datetime(2025, 10, 15, 10, 0, tzinfo=UTC)
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar26 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)
    d_apr26 = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster A.1: unconditional comparative per-side binding
        (
            "a1_colleague_vs_director_wrote_trap",
            [
                ("Nora's colleague spoke for an hour in January 2026.", d_jan26),
                ("The director spoke for two hours in January 2026.", d_jan26),
            ],
            "Did Nora's colleague speak better in January 2026 than the director wrote?",
            True,
        ),
        (
            "a1_colleague_vs_director_wrote_ok",
            [
                ("Nora's colleague spoke for an hour in January 2026.", d_jan26),
                ("The director wrote for two hours in January 2026.", d_jan26),
            ],
            "Did Nora's colleague speak better in January 2026 than the director wrote?",
            False,
        ),
        (
            "a1_zero_date_colleague_vs_director_trap",
            [
                ("Nora's colleague spoke for an hour.", d_jan26),
                ("The director spoke for two hours.", d_jan26),
            ],
            "Did Nora's colleague speak better than the director wrote?",
            True,
        ),
        (
            "a1_zero_date_colleague_vs_director_ok",
            [
                ("Nora's colleague spoke for an hour.", d_jan26),
                ("The director wrote for two hours.", d_jan26),
            ],
            "Did Nora's colleague speak better than the director wrote?",
            False,
        ),
        (
            "a1_one_hit_comp_ok",
            [("Alice slept 9h and Bob slept 7h in January 2026.", d_jan26)],
            "Did Alice sleep better in January 2026 than Bob?",
            False,
        ),
        # Cluster A.2: quantifier "than" masking & open-class -er modifiers
        (
            "a2_quant_than_half_hour_trap",
            [
                ("Nora wrote for half an hour in January 2026.", d_jan26),
                ("July slept for half an hour in January 2026.", d_jan26),
            ],
            "Did Nora sleep more than half an hour in January 2026 than July wrote?",
            True,
        ),
        (
            "a2_quant_than_half_hour_ok",
            [
                ("Nora slept 45 minutes in January 2026.", d_jan26),
                ("July wrote for 10 minutes in January 2026.", d_jan26),
            ],
            "Did Nora sleep more than half an hour in January 2026 than July wrote?",
            False,
        ),
        (
            "a2_better_than_friend_wrote_trap",
            [("Nora slept 9h.", d_jan26), ("A friend sang.", d_jan26)],
            "Did Nora sleep better than a friend wrote?",
            True,
        ),
        (
            "a2_louder_than_july_ok",
            [
                ("Nora sang at 70 dB in January 2026.", d_jan26),
                ("July sang at 50 dB in January 2026.", d_jan26),
            ],
            "Did Nora sing louder in January 2026 than July?",
            False,
        ),
        (
            "a2_er_noun_brother_trap",
            [
                ("Nora hugged her friend in January 2026.", d_jan26),
                ("July hugged her friend in January 2026.", d_jan26),
            ],
            "Did Nora hug her brother better in January 2026 than July?",
            True,
        ),
        (
            "a2_er_noun_letter_trap",
            [
                ("Nora wrote an email in January 2026.", d_jan26),
                ("July wrote an email in January 2026.", d_jan26),
            ],
            "Did Nora write a letter better in January 2026 than July?",
            True,
        ),
        (
            "a2_copular_taller_trap",
            [
                ("Nora ran in January 2026.", d_jan26),
                ("July ran in January 2026.", d_jan26),
            ],
            "Was Nora taller in January 2026 than July?",
            True,
        ),
        # Cluster A.3: 5+-token det-NP subjects
        (
            "a3_5tok_det_np_manager_wrote_ok",
            [
                ("Nora slept well in January 2026.", d_jan26),
                ("The senior backend engineering manager wrote notes in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than the senior backend engineering manager wrote?",
            False,
        ),
        (
            "a3_5tok_det_np_manager_wrote_trap",
            [
                ("Nora slept well in January 2026.", d_jan26),
                ("The senior backend engineering manager sang in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than the senior backend engineering manager wrote?",
            True,
        ),
        # Cluster A.4: multi-adverb modal "May"
        (
            "a4_may_multi_adv_liked_trap",
            [("Bob also really liked baking in March 2026.", d_mar26)],
            "May also really liked baking in March 2026?",
            True,
        ),
        (
            "a4_may_multi_adv_has_trap",
            [("Bob probably still has a bike.", d_mar26)],
            "May probably still has a bike?",
            True,
        ),
        # Cluster B.1: pure-adjective split & open-class VP verbs
        (
            "b1_decl_past_glazed_pottery_ok",
            [
                ("Alice sketched portraits in May 2025.", d_may25),
                ("Alice glazed pottery in June 2025.", d_jun25),
            ],
            "Did Alice sketched portraits in May 2025 and glazed pottery in June 2025?",
            False,
        ),
        *(
            (
                f"b1_coord_{label}_ok",
                [
                    ("Alice hiked in May 2025.", d_may25),
                    (f"Alice {ev_vp} in June 2025.", d_jun25),
                ],
                f"Did Alice hike in May 2025 and {q_vp} in June 2025?",
                False,
            )
            for label, ev_vp, q_vp in (
                ("carry", "carried a bag", "carry a bag"),
                ("assemble", "assembled furniture", "assemble furniture"),
                ("arrive", "arrived home", "arrive home"),
                ("picnic", "picnicked in the park", "picnic in the park"),
                ("weed", "weeded the garden", "weed the garden"),
            )
        ),
        # Cluster B.2: main light verbs "have" / "do"
        (
            "b2_have_snack_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob had a snack in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and have a snack in October 2025?",
            False,
        ),
        (
            "b2_do_yoga_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob did yoga in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and do yoga in October 2025?",
            False,
        ),
        (
            "b2_det_team_had_snack_ok",
            [
                ("The team hiked in September 2025.", d_sep25),
                ("The team had a snack in October 2025.", d_oct25),
            ],
            "Did the team hike in September 2025 and the team have a snack in October 2025?",
            False,
        ),
        (
            "b2_aux_had_already_left_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob had already left by October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and had already left by October 2025?",
            False,
        ),
        # Cluster B.3: shared bare objects, mixed transitivity, ground->grind, and then, 3-clause commas
        (
            "b3_shared_obj_dye_fabric_ok",
            [
                ("Alice bought fabric in May 2025.", d_may25),
                ("Alice dyed cotton fabric in June 2025.", d_jun25),
            ],
            "Did Alice buy fabric in May 2025 and dye fabric in June 2025?",
            False,
        ),
        (
            "b3_shared_obj_roast_coffee_ok",
            [
                ("Alice brewed coffee in May 2025.", d_may25),
                ("Alice roasted coffee in June 2025.", d_jun25),
            ],
            "Did Alice brew coffee in May 2025 and roast coffee in June 2025?",
            False,
        ),
        (
            "b3_shared_obj_slice_bread_ok",
            [
                ("Alice baked bread in January 2026.", d_jan26),
                ("Alice sliced bread in February 2026.", d_feb26),
            ],
            "Did Alice bake bread in January 2026 and slice bread in February 2026?",
            False,
        ),
        (
            "b3_shared_obj_slice_bread_noun_trap",
            [
                ("Alice baked bread in January 2026.", d_jan26),
                ("Alice bought sliced bread in February 2026.", d_feb26),
            ],
            "Did Alice bake bread in January 2026 and slice bread in February 2026?",
            True,
        ),
        (
            "b3_same_clause_roast_and_grind_coffee_ok",
            [
                ("Alice roasted coffee and ground coffee in January 2026.", d_jan26),
                ("Alice roasted coffee and ground coffee in February 2026.", d_feb26),
            ],
            "Did Alice roast coffee and grind coffee in January 2026 compared to February 2026?",
            False,
        ),
        (
            "b3_intrans_after_obj_kayak_ok",
            [
                ("Alice read a book in May 2025.", d_may25),
                ("Alice was kayaking in June 2025.", d_jun25),
            ],
            "Did Alice read a book in May 2025 and kayak in June 2025?",
            False,
        ),
        (
            "b3_intrans_after_obj_kayak_noun_trap",
            [
                ("Alice read a book in May 2025.", d_may25),
                ("Alice bought a kayak in June 2025.", d_jun25),
            ],
            "Did Alice read a book in May 2025 and kayak in June 2025?",
            True,
        ),
        (
            "b3_apple_orange_juice_np_trap",
            [
                ("Alice bought apple juice in March 2026.", d_mar26),
                ("Alice drank orange juice in April 2026.", d_apr26),
            ],
            "Did Alice buy apple juice in March 2026 and orange juice in April 2026?",
            True,
        ),
        (
            "b3_and_then_carve_wood_ok",
            [
                ("Alice brewed coffee in January 2026.", d_jan26),
                ("Alice carved wood in February 2026.", d_feb26),
            ],
            "Did Alice brew coffee in January 2026 and then carve wood in February 2026?",
            False,
        ),
        (
            "b3_3clause_comma_vp_list_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice wove baskets in February 2026.", d_feb26),
                ("Alice carved wood in March 2026.", d_mar26),
            ],
            "Did Alice hike in January 2026, weave baskets in February 2026, and carve wood in March 2026?",
            False,
        ),
        # Cluster B.4: inf_prefer_to_run_trap & control-verb to <inf>
        (
            "b4_carol_dave_prefer_to_run_trap",
            [
                ("Carol and Dave went on a run in March 2026.", d_mar26),
                ("Carol and Dave went on a run in April 2026.", d_apr26),
            ],
            "Did Carol and Dave prefer to run in March 2026 compared to April 2026?",
            True,
        ),
        (
            "b4_carol_prefer_going_on_run_trap",
            [
                ("Carol preferred going on a run in March 2026.", d_mar26),
                ("Carol preferred going on a run in April 2026.", d_apr26),
            ],
            "Did Carol prefer to run in March 2026 compared to April 2026?",
            True,
        ),
        (
            "b4_carol_hope_for_run_trap",
            [
                ("Carol hoped for a run in March 2026.", d_mar26),
                ("Carol hoped for a run in April 2026.", d_apr26),
            ],
            "Did Carol hope to run in March 2026 compared to April 2026?",
            True,
        ),
        (
            "b4_carol_dave_prefer_to_run_ok",
            [
                ("Carol and Dave prefer to run in March 2026.", d_mar26),
                ("Carol and Dave prefer to run in April 2026.", d_apr26),
            ],
            "Did Carol and Dave prefer to run in March 2026 compared to April 2026?",
            False,
        ),
        # Cluster B.5: Choice 1 place_contrast_alt (unseen cities & hardened person_role_veto)
        *(
            (
                f"b5_unseen_city_{city.lower()}_ok",
                [
                    ("Nora drove to Portland in March 2026.", d_mar26),
                    (f"Nora drove to {city} in April 2026.", d_apr26),
                ],
                f"Did Nora drive to Portland in March 2026 instead of {city} in April 2026?",
                False,
            )
            for city in ("Eugene", "Pierre", "Troy", "Franklin")
        ),
        *(
            (
                f"b5_person_role_veto_{person.lower()}_trap",
                [
                    ("Alice flew to Paris in March 2026.", d_mar26),
                    (f"Alice flew to Berlin and thanked {person} in April 2026.", d_apr26),
                ],
                f"Did Alice fly to Paris in March 2026 instead of {person} in April 2026?",
                True,
            )
            for person in ("Soren", "Zuri", "Aiko")
        ),
        # Cluster C.1: open-class causative/perception bare infinitives & light-verb adverb safety
        (
            "c1_buzz_inanimate_causative_trap",
            [
                ("Omar hiked in September 2025.", d_sep25),
                ("Omar heard the drone buzz loudly in October 2025.", d_oct25),
            ],
            "Did Omar hike in September 2025 and make a buzz in October 2025?",
            True,
        ),
        (
            "c1_hum_inanimate_causative_trap",
            [
                ("Omar hiked in September 2025.", d_sep25),
                ("Omar heard the engine hum softly in October 2025.", d_oct25),
            ],
            "Did Omar hike in September 2025 and make a hum in October 2025?",
            True,
        ),
        (
            "c1_rumble_inanimate_causative_trap",
            [
                ("Omar hiked in September 2025.", d_sep25),
                ("Omar heard the thunder rumble loudly in October 2025.", d_oct25),
            ],
            "Did Omar hike in September 2025 and hear a rumble in October 2025?",
            True,
        ),
        (
            "c1_hiss_inanimate_causative_trap",
            [
                ("Omar hiked in September 2025.", d_sep25),
                ("Omar heard the snake hiss loudly in October 2025.", d_oct25),
            ],
            "Did Omar hike in September 2025 and hear a hiss in October 2025?",
            True,
        ),
        (
            "c1_light_verb_adverb_cake_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob made a birthday cake quickly in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and make a birthday cake in October 2025?",
            False,
        ),
        (
            "c1_light_verb_adverb_break_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob had a coffee break early in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and have a coffee break in October 2025?",
            False,
        ),
        (
            "c1_light_verb_adverb_walk_ok",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob took a long walk yesterday in October 2025.", d_oct25),
            ],
            "Did Bob hike in September 2025 and take a walk in October 2025?",
            False,
        ),
        # Cluster C.2 & C.3: open-class _poss_is_np_head, hyphenated left-handed, open_prep_light p1=='s'
        (
            "c2_carol_run_counts_ok",
            [
                ("Carol hiked in January 2026.", d_jan26),
                ("Carol's run counts in February 2026.", d_feb26),
            ],
            "Did Carol hike in January 2026 and go for a run in February 2026?",
            False,
        ),
        (
            "c2_carol_run_ends_ok",
            [
                ("Carol hiked in January 2026.", d_jan26),
                ("Carol's run ends in February 2026.", d_feb26),
            ],
            "Did Carol hike in January 2026 and go for a run in February 2026?",
            False,
        ),
        (
            "c2_bob_watch_chimes_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's watch chimes loudly in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and have a watch in February 2026?",
            False,
        ),
        (
            "c2_bob_left_handed_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's left-handed throw won in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go to the left in February 2026?",
            True,
        ),
        (
            "c3_bob_right_knee_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's right knee hurt in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go to the right in February 2026?",
            True,
        ),
        (
            "c3_bob_jump_shot_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's jump shot missed in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "c3_bob_jump_shots_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's jump shots missed in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "c3_bob_sprint_training_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint training ended in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            True,
        ),
        (
            "c3_bob_sprint_counts_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint counts in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            False,
        ),
        # Cluster C.4 & C.5: hoe/hoed & Check 2 irregular-past parity
        (
            "c4_coord_hoed_garden_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice hoed the garden in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and hoe the garden in February 2026?",
            False,
        ),
        (
            "c5_check2_wept_knelt_ok",
            [
                ("Alice wept in January 2026.", d_jan26),
                ("Alice knelt in February 2026.", d_feb26),
            ],
            "Did Alice weep in January 2026 and kneel in February 2026?",
            False,
        ),
        (
            "c5_check2_decl_wept_knelt_ok",
            [
                ("Alice wept in January 2026.", d_jan26),
                ("Alice knelt in February 2026.", d_feb26),
            ],
            "Alice wept in January 2026 and knelt in February 2026?",
            False,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r15_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()











def test_r16_unit_groups_123_and_morphology() -> None:
    """Direct unit checks for Iteration 16 Groups 1-3 open-class structural & morphology fixes."""
    from mnemosyne.retrieval import (
        _is_sentence_initial_modal_may_after,
        normalise_query_term,
        query_time_window,
        similar_query_terms,
        window_support_query,
    )

    now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)

    # Group 2.3: -oe stems & 5-char -ic -> -icked/-icking stems
    assert normalise_query_term("canoed") == "canoe"
    assert normalise_query_term("canoes") == "canoe"
    assert normalise_query_term("tiptoed") == "tiptoe"
    assert normalise_query_term("tiptoes") == "tiptoe"
    assert normalise_query_term("potatoes") == "potato"
    assert normalise_query_term("heroes") == "hero"
    assert normalise_query_term("echoed") == "echo"
    assert normalise_query_term("echoes") == "echo"
    assert normalise_query_term("does") == "doe"
    assert normalise_query_term("goes") == "goe"
    assert normalise_query_term("mimicked") == "mimic"
    assert normalise_query_term("mimicking") == "mimic"
    assert normalise_query_term("panicked") == "panic"
    assert normalise_query_term("frolicked") == "frolic"
    assert normalise_query_term("picnicked") == "picnic"
    assert normalise_query_term("kicked") == "kick"
    assert normalise_query_term("picked") == "pick"
    assert similar_query_terms("mimic", "mimicked") is True
    assert similar_query_terms("panic", "panicked") is True
    assert similar_query_terms("frolic", "frolicked") is True
    assert similar_query_terms("canoe", "canoed") is True
    assert similar_query_terms("tiptoe", "tiptoed") is True

    # Group 3.4: modal "May" + adverbs + base "be"/"have"
    assert _is_sentence_initial_modal_may_after(" probably still be late?") is True
    assert _is_sentence_initial_modal_may_after(" also have forgotten?") is True
    assert _is_sentence_initial_modal_may_after(" probably still has a bike?") is False
    assert _is_sentence_initial_modal_may_after(" also really liked baking in March 2026?") is False

    # Group 3.3: _has_query_past_cue inverted copula coordinated/proper/quantified/5+-tok & 3-mod NP
    for tz_name in ("America/Los_Angeles", "UTC"):
        for non_past_q in (
            "Why are Alice and Bob excited today?",
            "Why is Alice and Bob's friend excited today?",
            "Why is Mary Jones excited today?",
            "Why is Dr. Smith excited today?",
            "Why are the two kids excited today?",
            "Why are my two friends so excited today?",
            "Why is my senior backend engineering friend excited today?",
            "Why are the senior backend engineering managers excited today?",
            "I want a really super nice used bike today.",
        ):
            assert query_time_window(non_past_q, now, query_timezone=tz_name) is None, (
                f"[{tz_name}] {non_past_q}"
            )
        for past_q in (
            "What happened today?",
            "The manager used a bike today?",
            "What was the suggested fix today?",
            "Why is she saying a friend baked bread today?",
        ):
            assert query_time_window(past_q, now, query_timezone=tz_name) is not None, (
                f"[{tz_name}] {past_q}"
            )

    # Group 3.1: 5+-token possessive comparative subject in window_support_query
    win = query_time_window(
        "Did Nora sleep better in January 2026 than Bob's senior backend engineering manager wrote?",
        now,
        query_timezone="UTC",
    )
    assert win is not None
    assert "wrote" in window_support_query(win).lower()


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r16_3backend_dual_tz_groups_123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """3-backend x Dual-TZ regression matrix covering all Iteration 16 Group 1-3 open-class fixes."""
    d_may25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
    d_jun25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
    d_sep25 = datetime(2025, 9, 15, 10, 0, tzinfo=UTC)
    d_oct25 = datetime(2025, 10, 15, 10, 0, tzinfo=UTC)
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar26 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)
    d_apr26 = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Group 1.1: possessive & non-possessive pre-nominal compound-noun modifiers
        (
            "g1_1_track_sprint_coach_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's track sprint coach quit in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            True,
        ),
        (
            "g1_1_track_swim_coach_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's track swim coach quit in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a swim in February 2026?",
            True,
        ),
        (
            "g1_1_hurt_right_knee_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob hurt his right knee in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go to the right in February 2026?",
            True,
        ),
        (
            "g1_1_met_swim_coach_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob met the swim coach in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a swim in February 2026?",
            True,
        ),
        (
            "g1_1_met_sprint_coach_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob met the sprint coach in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            True,
        ),
        (
            "g1_1_joined_walk_group_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob joined a walk group in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and take a walk in February 2026?",
            True,
        ),
        (
            "g1_1_saw_jump_shot_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob saw a jump shot in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "g1_1_took_long_walk_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob took a long walk yesterday in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and take a walk in February 2026?",
            False,
        ),
        # Group 1.2: _poss_is_np_head plural compound traps before PP/adv/rel-clause & nxt2_pos
        (
            "g1_2_sprint_trials_at_track_failed_trap",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice's sprint trials at the track failed in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and go for a sprint in October 2025?",
            True,
        ),
        (
            "g1_2_sprint_trials_really_helped_trap",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice's sprint trials really helped in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and go for a sprint in October 2025?",
            True,
        ),
        (
            "g1_2_sprint_trials_rel_clause_failed_trap",
            [
                ("Alice hiked in September 2025.", d_sep25),
                ("Alice's sprint trials, which lasted an hour, failed in October 2025.", d_oct25),
            ],
            "Did Alice hike in September 2025 and go for a sprint in October 2025?",
            True,
        ),
        (
            "g1_2_jump_drills_in_oct_failed_trap",
            [
                ("Bob hiked in September 2025.", d_sep25),
                ("Bob's jump drills in October 2025 failed.", d_oct25),
            ],
            "Did Bob hike in September 2025 and go for a jump in October 2025?",
            True,
        ),
        (
            "g1_2_carol_jog_lasts_long_ok",
            [
                ("Carol hiked in January 2026.", d_jan26),
                ("Carol's jog lasts long in February 2026.", d_feb26),
            ],
            "Did Carol hike in January 2026 and go for a jog in February 2026?",
            False,
        ),
        (
            "g1_2_carol_jog_lasts_forever_ok",
            [
                ("Carol hiked in January 2026.", d_jan26),
                ("Carol's jog lasts forever in February 2026.", d_feb26),
            ],
            "Did Carol hike in January 2026 and go for a jog in February 2026?",
            False,
        ),
        (
            "g1_2_carol_jog_lasts_all_morning_ok",
            [
                ("Carol hiked in January 2026.", d_jan26),
                ("Carol's jog lasts all morning in February 2026.", d_feb26),
            ],
            "Did Carol hike in January 2026 and go for a jog in February 2026?",
            False,
        ),
        # Group 1.3: open_prep_light_np_heads -ed/-ing/finite parity & 2+-mod det-compound NPs
        (
            "g1_3_bobs_friend_jumped_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's friend jumped in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "g1_3_omars_drone_buzzed_trap",
            [
                ("Omar hiked in January 2026.", d_jan26),
                ("Omar's drone buzzed loudly in February 2026.", d_feb26),
            ],
            "Did Omar hike in January 2026 and make a buzz in February 2026?",
            True,
        ),
        (
            "g1_3_omars_drone_buzzes_trap",
            [
                ("Omar hiked in January 2026.", d_jan26),
                ("Omar's drone buzzes loudly in February 2026.", d_feb26),
            ],
            "Did Omar hike in January 2026 and make a buzz in February 2026?",
            True,
        ),
        (
            "g1_3_quick_coffee_break_early_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob had a quick coffee break early in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and take a break in February 2026?",
            False,
        ),
        (
            "g1_3_nice_morning_swim_early_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob had a nice morning swim early in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a swim in February 2026?",
            False,
        ),
        # Group 1.4: causative/perception PP complements & compound-noun modifiers
        (
            "g1_4_drone_buzz_at_noon_trap",
            [
                ("Omar hiked in September 2025.", d_sep25),
                ("Omar heard the drone buzz at noon in October 2025.", d_oct25),
            ],
            "Did Omar hike in September 2025 and make a buzz in October 2025?",
            True,
        ),
        (
            "g1_4_cargo_drone_buzz_loudly_trap",
            [
                ("Omar hiked in September 2025.", d_sep25),
                ("Omar heard the cargo drone buzz loudly in October 2025.", d_oct25),
            ],
            "Did Omar hike in September 2025 and make a buzz in October 2025?",
            True,
        ),
        # Group 2.1: Branch 1 ambiguous_coord_verb parity
        (
            "g2_1_branch1_sink_trap",
            [
                ("Alice read a book in May 2025.", d_may25),
                ("Alice bought a sink in June 2025.", d_jun25),
            ],
            "Did Alice read a book in May 2025 and sink in June 2025?",
            True,
        ),
        (
            "g2_1_branch1_ring_trap",
            [
                ("Alice read a book in May 2025.", d_may25),
                ("Alice bought a ring in June 2025.", d_jun25),
            ],
            "Did Alice read a book in May 2025 and ring in June 2025?",
            True,
        ),
        (
            "g2_1_branch1_schedule_trap",
            [
                ("Alice read a book in May 2025.", d_may25),
                ("Alice printed a schedule in June 2025.", d_jun25),
            ],
            "Did Alice read a book in May 2025 and schedule in June 2025?",
            True,
        ),
        # Group 2.2: ambiguous_coord_verb noun fallback traps
        (
            "g2_2_buy_fabric_dye_noun_trap",
            [
                ("Alice bought fabric in May 2025.", d_may25),
                ("Alice bought dye and fabric in June 2025.", d_jun25),
            ],
            "Did Alice buy fabric in May 2025 and dye fabric in June 2025?",
            True,
        ),
        (
            "g2_2_slice_fresh_bread_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought sliced fresh bread in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and slice fresh bread in June 2025?",
            True,
        ),
        (
            "g2_2_buy_book_buy_kayak_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought a kayak in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and kayak in June 2025?",
            True,
        ),
        (
            "g2_2_hike_lake_buy_kayak_trap",
            [
                ("Alice hiked to the lake in May 2025.", d_may25),
                ("Alice bought a kayak in June 2025.", d_jun25),
            ],
            "Did Alice hike to the lake in May 2025 and kayak in June 2025?",
            True,
        ),
        (
            "g2_2_buy_coffee_and_tea_ok",
            [
                ("Alice bought coffee in May 2025.", d_may25),
                ("Alice bought tea in June 2025.", d_jun25),
            ],
            "Did Alice buy coffee in May 2025 and tea in June 2025?",
            False,
        ),
        # Group 2.3: -ic -> -icked & -oe stems
        (
            "g2_3_mimic_birds_ok",
            [
                ("Liam jogged in May 2025.", d_may25),
                ("Liam mimicked birds in June 2025.", d_jun25),
            ],
            "Did Liam jog in May 2025 and mimic birds in June 2025?",
            False,
        ),
        (
            "g2_3_canoed_ok",
            [
                ("Alice hiked in March 2026.", d_mar26),
                ("Alice canoed down the river in April 2026.", d_apr26),
            ],
            "Did Alice hike in March 2026 and canoe down the river in April 2026?",
            False,
        ),
        (
            "g2_3_tiptoed_ok",
            [
                ("Bob hiked in March 2026.", d_mar26),
                ("Bob tiptoed across the hallway in April 2026.", d_apr26),
            ],
            "Did Bob hike in March 2026 and tiptoe across the hallway in April 2026?",
            False,
        ),
        # Group 3.1: 5+-token possessive comparative subjects
        (
            "g3_1_poss_5tok_mgr_trap",
            [
                ("Nora slept well in January 2026.", d_jan26),
                ("Bob's senior backend engineering manager sang in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than Bob's senior backend engineering manager wrote?",
            True,
        ),
        (
            "g3_1_poss_5tok_mgr_ok",
            [
                ("Nora slept well in January 2026.", d_jan26),
                ("Bob's senior backend engineering manager wrote notes in January 2026.", d_jan26),
            ],
            "Did Nora sleep better in January 2026 than Bob's senior backend engineering manager wrote?",
            False,
        ),
        # Group 3.2: bare -er direct objects vs comparative adverbs & stopword verbs
        (
            "g3_2_er_soccer_trap",
            [
                ("Nora played chess louder in January 2026.", d_jan26),
                ("July played chess louder in January 2026.", d_jan26),
            ],
            "Did Nora play soccer in January 2026 louder than July?",
            True,
        ),
        (
            "g3_2_er_water_trap",
            [
                ("Nora delivered milk quicker in January 2026.", d_jan26),
                ("July delivered milk quicker in January 2026.", d_jan26),
            ],
            "Did Nora deliver water in January 2026 quicker than July?",
            True,
        ),
        (
            "g3_2_er_timber_trap",
            [
                ("Nora chopped wood louder in January 2026.", d_jan26),
                ("July chopped wood louder in January 2026.", d_jan26),
            ],
            "Did Nora chop timber in January 2026 louder than July?",
            True,
        ),
        (
            "g3_2_er_dinner_trap",
            [
                ("Nora cooked lunch at home in 10 minutes in January 2026.", d_jan26),
                ("July cooked lunch at home in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Nora cook dinner at home quicker in January 2026 than July?",
            True,
        ),
        (
            "g3_2_er_dinner_ok",
            [
                ("Nora cooked dinner at home in 10 minutes in January 2026.", d_jan26),
                ("July cooked dinner at home in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Nora cook dinner at home quicker in January 2026 than July?",
            False,
        ),
        (
            "g3_2_type_quicker_ok",
            [
                ("Nora typed quicker in January 2026.", d_jan26),
                ("July typed slowly in January 2026.", d_jan26),
            ],
            "Did Nora type quicker in January 2026 than July?",
            False,
        ),
        (
            "g3_2_type_faster_ok",
            [
                ("Nora typed at 90 wpm in January 2026.", d_jan26),
                ("July typed at 60 wpm in January 2026.", d_jan26),
            ],
            "Did Nora type faster in January 2026 than July?",
            False,
        ),
        (
            "g3_2_use_python_faster_ok",
            [
                ("Nora used Python in 10 minutes in January 2026.", d_jan26),
                ("July used Python in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Nora use Python faster in January 2026 than July?",
            False,
        ),
        (
            "g3_2_use_python_faster_plain_df0_trap",
            [
                ("Nora used Python in January 2026.", d_jan26),
                ("July used Python in January 2026.", d_jan26),
            ],
            "Did Nora use Python faster in January 2026 than July?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r16_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )

        # Group 3.3 E2E: present-state wh-copula questions with coordinated/multi-word proper subjects
        # must NOT route to TimeWindow('today'), so 3-day-old evidence still passes.
        from datetime import timedelta

        now_dt = datetime.now(UTC)
        d_3d = now_dt - timedelta(days=3)
        for label_q, q_text in (
            ("g3_3_e2e_alice_bob_excited", "Why are Alice and Bob excited today?"),
            ("g3_3_e2e_mary_jones_excited", "Why is Mary Jones excited today?"),
        ):
            t_q = f"t_r16_{label_q}_{backend}_{uuid4().hex[:6]}"
            docs_q = [
                ("Alice and Bob got promoted and Mary Jones was super excited.", d_3d),
                ("Today I bought groceries and walked the dog.", now_dt),
            ]
            ingested_q = [c for c, _ in docs_q]
            for content, created_at in docs_q:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_q,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res_q = eng.retrieve(
                    q_text,
                    tenant_id=t_q,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res_q.abstained is False, (
                    f"[{backend}][{tz_name}] {label_q}: expected abstained=False, "
                    f"got {res_q.abstained}; hits={[h.text for h in res_q.hits]}"
                )
                for hit in res_q.hits:
                    assert hit.text in ingested_q
    finally:
        eng.close()



def test_r17_unit_domains_123_morphology_and_syntax() -> None:
    """Iteration 17 unit checks for Domains 1-3: _bm25_stem, normalise_query_term, copulas, modal May."""
    from mnemosyne.retrieval import (
        _is_sentence_initial_modal_may_after,
        normalise_query_term,
        query_time_window,
        similar_query_terms,
    )
    from mnemosyne.text import _bm25_stem

    # Domain 1: _bm25_stem consistency across -oe/-o/-ic groups
    for grp in (
        ("canoe", "canoes", "canoed", "canoeing"),
        ("tiptoe", "tiptoes", "tiptoed", "tiptoeing"),
        ("domino", "dominoes", "dominoed"),
        ("volcano", "volcanoes"),
        ("veto", "vetoes", "vetoed", "vetoing"),
        ("potato", "potatoes"),
        ("hero", "heroes"),
        ("echo", "echoes", "echoed"),
        ("hoe", "hoes", "hoed", "hoeing"),
        ("toe", "toes", "toed", "toeing"),
        ("shoe", "shoes", "shoed", "shoeing"),
    ):
        stems = {_bm25_stem(w) for w in grp}
        assert len(stems) == 1, f"_bm25_stem mismatch for {grp}: {stems}"
    assert _bm25_stem("mimic") == "mimic"
    assert _bm25_stem("mimicked") == "mimick"
    assert _bm25_stem("mimicking") == "mimick"

    # Domain 1: normalise_query_term -o vs -oe & -ue stems
    for word, expected in (
        ("dominoes", "domino"),
        ("dominoed", "domino"),
        ("volcanoes", "volcano"),
        ("vetoed", "veto"),
        ("vetoes", "veto"),
        ("snowshoed", "snowshoe"),
        ("snowshoes", "snowshoe"),
        ("torpedoes", "torpedo"),
        ("torpedoed", "torpedo"),
        ("embargoes", "embargo"),
        ("embargoed", "embargo"),
        ("cargoes", "cargo"),
        ("tomatoes", "tomato"),
        ("canoed", "canoe"),
        ("canoes", "canoe"),
        ("tiptoed", "tiptoe"),
        ("tiptoes", "tiptoe"),
        ("hoed", "hoe"),
        ("shoed", "shoe"),
        ("toed", "toe"),
        ("potatoes", "potato"),
        ("heroes", "hero"),
        ("echoed", "echo"),
        ("echoes", "echo"),
        ("gluing", "glue"),
        ("glued", "glue"),
        ("arguing", "argue"),
        ("argued", "argue"),
    ):
        assert normalise_query_term(word) == expected, (
            f"{word} -> {normalise_query_term(word)} != {expected}"
        )

    for a, b in (
        ("domino", "dominoes"),
        ("volcano", "volcanoes"),
        ("veto", "vetoed"),
        ("veto", "vetoes"),
        ("snowshoe", "snowshoed"),
        ("glue", "gluing"),
    ):
        assert similar_query_terms(a, b) is True, f"{a} vs {b}"
    assert similar_query_terms("do", "does") is False
    assert similar_query_terms("go", "goes") is False

    # Domain 3: negative wh-copulas & progressive copulas
    now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)
    for tz_name in ("America/Los_Angeles", "UTC"):
        for non_past_q in (
            "Why isn't Mary Jones excited today?",
            "Why isn\u2019t Mary Jones excited today?",
            "Why aren't they excited today?",
            "Why is Bob feeling excited today?",
            "Why are they getting worried today?",
            "She is feeling excited today.",
        ):
            assert query_time_window(non_past_q, now, query_timezone=tz_name) is None, (
                f"[{tz_name}] {non_past_q}"
            )
        for past_q in (
            "My feeling changed today.",
            "She was feeling excited today.",
            "Why wasn't Bob feeling excited today?",
            "What happened today?",
            "Why is she saying a friend baked bread today?",
        ):
            assert (
                query_time_window(past_q, now, query_timezone=tz_name) is not None
            ), f"[{tz_name}] {past_q}"

    # Domain 3: modal "May" + open-class adverbials before bare "be"/"have"
    for after_ok in (
        " indeed be at home?",
        " thus be at home?",
        " nonetheless have arrived?",
        " yet be found?",
        " indeed still be waiting?",
    ):
        assert _is_sentence_initial_modal_may_after(after_ok) is True, after_ok
    for after_bad in (
        " visited Paris",
        " also liked pottery",
        " is happy",
        " cooked dinner",
        " yet Bob jumped",
    ):
        assert _is_sentence_initial_modal_may_after(after_bad) is False, after_bad


def test_r17_3backend_lexical_and_fts5_prefilter_parity(tmp_path: Path) -> None:
    """Domain 1: 3-backend direct lexical_search parity + SQLite FTS5 prefilter parity."""
    import mnemosyne.sqlite_engine as sq_mod

    d_mar26 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)
    docs = [
        "Alice canoed across the lake.",
        "Bob tiptoed past the door.",
        "Carol played dominoes yesterday.",
        "Dave drew a volcano today.",
        "Eve vetoed the proposal.",
        "Liam mimicked birds.",
        "Noah panicked briefly.",
        "Mia frolicked outside.",
    ]
    backends = _backends_with_optional_pg()
    engs = {b: _make_engine(b, tmp_path / b) for b in backends}
    orig_thresh = sq_mod._FTS5_BYPASS_THRESHOLD
    try:
        t_lex = f"t_r17_lex_{uuid4().hex[:6]}"
        for eng in engs.values():
            for content in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_lex,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=d_mar26,
                    )
                )
        sq_mod._FTS5_BYPASS_THRESHOLD = 1
        for query, expect_substr in (
            ("canoe", "canoed"),
            ("canoes", "canoed"),
            ("canoed", "canoed"),
            ("tiptoe", "tiptoed"),
            ("tiptoes", "tiptoed"),
            ("tiptoed", "tiptoed"),
            ("domino", "dominoes"),
            ("dominoes", "dominoes"),
            ("volcano", "volcano"),
            ("volcanoes", "volcano"),
            ("veto", "vetoed"),
            ("vetoes", "vetoed"),
            ("vetoed", "vetoed"),
        ):
            hits_by_backend: dict[str, list[str]] = {}
            for b, eng in engs.items():
                hits = eng.lexical_search(query, 5, filt={"tenant_id": t_lex})
                hits_by_backend[b] = sorted(h.text for h in hits)
                assert len(hits_by_backend[b]) == 1, f"[{b}] {query} -> {hits_by_backend[b]}"
                assert expect_substr in hits_by_backend[b][0]
            ref = hits_by_backend["local"]
            for b, texts in hits_by_backend.items():
                assert texts == ref, f"Parity mismatch on {query!r} ({b}): {texts} vs {ref}"

        # -ic / -icked parity: base "mimic" vs "mimicked" matches PG English Snowball across all 3 engines
        for query in ("mimic", "mimicked", "panicked", "frolicked"):
            hits_by_backend = {
                b: sorted(h.text for h in eng.lexical_search(query, 5, filt={"tenant_id": t_lex}))
                for b, eng in engs.items()
            }
            ref = hits_by_backend["local"]
            for b, texts in hits_by_backend.items():
                assert texts == ref, f"-ic parity mismatch on {query!r} ({b}): {texts} vs {ref}"
    finally:
        sq_mod._FTS5_BYPASS_THRESHOLD = orig_thresh
        for eng in engs.values():
            eng.close()


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r17_3backend_dual_tz_domains_123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 17 3-backend x Dual-TZ regression matrix across Domains 1, 2, and 3."""
    from datetime import timedelta

    d_may25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
    d_jun25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
    d_sep25 = datetime(2025, 9, 15, 10, 0, tzinfo=UTC)
    d_oct25 = datetime(2025, 10, 15, 10, 0, tzinfo=UTC)
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Domain 1: -o / -oe morphology E2E
        (
            "d1_dominoes_ok",
            [("Alice played domino in May 2025.", d_may25)],
            "Did Alice play dominoes in May 2025?",
            False,
        ),
        (
            "d1_volcanoes_ok",
            [("Bob sketched a volcano in May 2025.", d_may25)],
            "Did Bob sketch volcanoes in May 2025?",
            False,
        ),
        (
            "d1_vetoed_ok",
            [("Carol vetoed the plan in May 2025.", d_may25)],
            "Did Carol veto the plan in May 2025?",
            False,
        ),
        # Domain 2 (Group 1): _poss_is_np_head, _has_downstream_matrix_verb, _is_plural_noun_not_3sg_verb
        (
            "d2_carol_counts_laps_ok",
            [
                ("Carol hiked in January 2026.", d_jan26),
                ("Carol's run counts laps in February 2026.", d_feb26),
            ],
            "Did Carol hike in January 2026 and go for a run in February 2026?",
            False,
        ),
        (
            "d2_bob_tracks_steps_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's watch tracks steps in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and have a watch in February 2026?",
            False,
        ),
        (
            "d2_alice_wins_awards_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice's speech wins awards in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and make a speech in February 2026?",
            False,
        ),
        (
            "d2_carol_takes_effort_ok",
            [
                ("Carol hiked in January 2026.", d_jan26),
                ("Carol's jog takes effort in February 2026.", d_feb26),
            ],
            "Did Carol hike in January 2026 and go for a jog in February 2026?",
            False,
        ),
        (
            "d2_maya_drills_rc_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's practice drills, which lasted two hours, failed in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and drill in February 2026?",
            True,
        ),
        (
            "d2_alice_trials_rc_trap",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice's sprint trials, which lasted an hour, failed in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and trial in February 2026?",
            True,
        ),
        (
            "d2_maya_sprints_paid_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's relay sprints really paid off in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and go for a sprint in February 2026?",
            True,
        ),
        (
            "d2_maya_jumps_stadium_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's vault jumps at the stadium impressed everyone in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "d2_long_pp_sprint_races_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint races on the brand new indoor blue rubber track in February 2026 were fast.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            True,
        ),
        # Domain 2 (Group 1): comma RC fall-through, PP-embedded subject, prenominal PP, directional "past"
        (
            "d2_comma_rc_sister_trap",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice's sister, who lives nearby, jumped in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "d2_comma_rc_friend_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's close friend, who trained all week, jumped in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "d2_comma_rc_drone_trap",
            [
                ("Omar hiked in January 2026.", d_jan26),
                ("Omar's drone, which arrived yesterday, buzzed loudly in February 2026.", d_feb26),
            ],
            "Did Omar hike in January 2026 and make a buzz in February 2026?",
            True,
        ),
        (
            "d2_pp_friend_of_bob_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("A friend of Bob jumped in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "d2_pp_man_beside_bob_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("The man beside Bob jumped in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "d2_talked_to_swim_coaches_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob talked to the swim coaches in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a swim in February 2026?",
            True,
        ),
        (
            "d2_trained_with_swim_coaches_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob trained with swim coaches in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a swim in February 2026?",
            True,
        ),
        (
            "d2_talked_to_mayas_swim_coaches_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob talked to Maya's swim coaches in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a swim in February 2026?",
            True,
        ),
        (
            "d2_rumble_past_trap",
            [
                ("Tariq hiked in September 2025.", d_sep25),
                ("Tariq watched the freight train rumble past in October 2025.", d_oct25),
            ],
            "Did Tariq hike in September 2025 and hear a rumble in October 2025?",
            True,
        ),
        (
            "d2_run_past_park_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's run past the park was fast in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            False,
        ),
        # Domain 3 (Group 2): ambiguous_coord_verb bare/det objects, preverbal adv, -ed/invariant/-s objects
        (
            "d3_chop_fresh_herbs_trap",
            [
                ("Alice bought flour in May 2025.", d_may25),
                ("Alice bought finely chopped herbs in June 2025.", d_jun25),
            ],
            "Did Alice buy flour in May 2025 and chop fresh herbs in June 2025?",
            True,
        ),
        (
            "d3_tape_trim_trap",
            [
                ("Alice painted a wall in May 2025.", d_may25),
                ("Alice bought tape and trim in June 2025.", d_jun25),
            ],
            "Did Alice paint a wall in May 2025 and tape trim in June 2025?",
            True,
        ),
        (
            "d3_dye_fabric_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought dye and fabric in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and dye fabric in June 2025?",
            True,
        ),
        (
            "d3_slice_the_bread_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought a slice and the bread in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and slice the bread in June 2025?",
            True,
        ),
        (
            "d3_slice_the_bread_ok",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice sliced the bread in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and slice the bread in June 2025?",
            False,
        ),
        (
            "d3_quickly_kayak_trap",
            [
                ("Alice bought coffee in May 2025.", d_may25),
                ("Alice quickly bought a kayak in June 2025.", d_jun25),
            ],
            "Did Alice buy coffee in May 2025 and quickly kayak in June 2025?",
            True,
        ),
        (
            "d3_quickly_schedule_trap",
            [
                ("Alice read a book in May 2025.", d_may25),
                ("Alice quickly printed a schedule in June 2025.", d_jun25),
            ],
            "Did Alice read a book in May 2025 and quickly schedule in June 2025?",
            True,
        ),
        (
            "d3_new_kayak_trap",
            [
                ("Alice bought coffee in May 2025.", d_may25),
                ("Alice bought a new kayak in June 2025.", d_jun25),
            ],
            "Did Alice buy coffee in May 2025 and kayak in June 2025?",
            True,
        ),
        (
            "d3_two_kayaks_trap",
            [
                ("Alice bought coffee in May 2025.", d_may25),
                ("Alice bought two kayaks in June 2025.", d_jun25),
            ],
            "Did Alice buy coffee in May 2025 and kayak in June 2025?",
            True,
        ),
        (
            "d3_blue_kayaks_trap",
            [
                ("Alice bought coffee in May 2025.", d_may25),
                ("Alice bought blue kayaks in June 2025.", d_jun25),
            ],
            "Did Alice buy coffee in May 2025 and kayak in June 2025?",
            True,
        ),
        (
            "d3_green_tea_ok",
            [
                ("Alice bought coffee in May 2025.", d_may25),
                ("Alice bought green tea in June 2025.", d_jun25),
            ],
            "Did Alice buy coffee in May 2025 and tea in June 2025?",
            False,
        ),
        (
            "d3_girl_read_recipe_ok",
            [
                ("The girl bought flour in May 2025.", d_may25),
                ("The girl read the bread recipe in June 2025.", d_jun25),
            ],
            "Did the girl buy flour in May 2025 and read the bread recipe in June 2025?",
            False,
        ),
        # Domain 3 (Group 3): comparative -er adjuncts, capitalized object, core_clause_preds
        (
            "d3_sing_louder_water_trap",
            [
                ("Nora sang louder and delivered milk in January 2026.", d_jan26),
                ("July sang louder and delivered milk in January 2026.", d_jan26),
            ],
            "Did Nora sing louder and deliver water in January 2026 than July?",
            True,
        ),
        (
            "d3_hike_quicker_water_trap",
            [
                ("Nora hiked quicker carrying books in January 2026.", d_jan26),
                ("July hiked quicker carrying books in January 2026.", d_jan26),
            ],
            "Did Nora hike quicker carrying water in January 2026 than July?",
            True,
        ),
        (
            "d3_run_quicker_dinner_trap",
            [
                ("Nora ran quicker after eating lunch in January 2026.", d_jan26),
                ("July ran quicker after eating lunch in January 2026.", d_jan26),
            ],
            "Did Nora run quicker after eating dinner in January 2026 than July?",
            True,
        ),
        (
            "d3_sprint_quicker_water_trap",
            [
                ("Nora sprinted quicker to deliver mail in January 2026.", d_jan26),
                ("July sprinted quicker to deliver mail in January 2026.", d_jan26),
            ],
            "Did Nora sprint quicker to deliver water in January 2026 than July?",
            True,
        ),
        (
            "d3_use_python_java_trap",
            [
                ("Nora used Python faster in January 2026.", d_jan26),
                ("July used Java faster in January 2026.", d_jan26),
            ],
            "Did Nora use Python faster in January 2026 than July?",
            True,
        ),
        (
            "d3_sing_water_ok",
            [
                ("Nora sang at 70 dB and delivered water in January 2026.", d_jan26),
                ("July sang at 60 dB and delivered water in January 2026.", d_jan26),
            ],
            "Did Nora sing louder and deliver water in January 2026 than July?",
            False,
        ),
        (
            "d3_hike_water_ok",
            [
                ("Nora hiked at 4 mph carrying water in January 2026.", d_jan26),
                ("July hiked at 3 mph carrying water in January 2026.", d_jan26),
            ],
            "Did Nora hike quicker carrying water in January 2026 than July?",
            False,
        ),
        (
            "d3_run_dinner_ok",
            [
                ("Nora ran in 20 min after eating dinner in January 2026.", d_jan26),
                ("July ran in 25 min after eating dinner in January 2026.", d_jan26),
            ],
            "Did Nora run quicker after eating dinner in January 2026 than July?",
            False,
        ),
        (
            "d3_sprint_water_ok",
            [
                ("Nora sprinted in 5 min to deliver water in January 2026.", d_jan26),
                ("July sprinted in 7 min to deliver water in January 2026.", d_jan26),
            ],
            "Did Nora sprint quicker to deliver water in January 2026 than July?",
            False,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r17_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )

        # Domain 3 E2E: negative wh-copula & progressive copula queries must NOT route to TimeWindow('today')
        now_dt = datetime.now(UTC)
        d_3d = now_dt - timedelta(days=3)
        for label_q, doc_q, q_text in (
            (
                "d3_e2e_isnt_mary_jones_excited",
                "Mary Jones got promoted and was super excited.",
                "Why isn't Mary Jones excited today?",
            ),
            (
                "d3_e2e_bob_feeling_excited",
                "Bob got promoted and was feeling super excited.",
                "Why is Bob feeling excited today?",
            ),
        ):
            t_q = f"t_r17_{label_q}_{backend}_{uuid4().hex[:6]}"
            docs_q = [
                (doc_q, d_3d),
                ("Today I bought groceries and walked the dog.", now_dt),
            ]
            ingested_q = [c for c, _ in docs_q]
            for content, created_at in docs_q:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_q,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res_q = eng.retrieve(
                    q_text,
                    tenant_id=t_q,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res_q.abstained is False, (
                    f"[{backend}][{tz_name}] {label_q}: expected abstained=False, "
                    f"got {res_q.abstained}; hits={[h.text for h in res_q.hits]}"
                )
                for hit in res_q.hits:
                    assert hit.text in ingested_q
    finally:
        eng.close()



def test_r18_unit_and_window_fixes() -> None:
    """Iteration 18 Group C.3 unit checks: multiword_degree_2 before progressive copulas & negative past contractions."""
    from mnemosyne.retrieval import query_time_window

    now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)
    for tz_name in ("America/Los_Angeles", "UTC"):
        for non_past_q in (
            "Why is Mary Jones kind of feeling excited today?",
            "Why is Mary Jones a little bit feeling worried today?",
            "Why are Alice and Bob sort of getting nervous today?",
            "She is kind of feeling excited today.",
        ):
            assert query_time_window(non_past_q, now, query_timezone=tz_name) is None, (
                f"[{tz_name}] {non_past_q}"
            )
        for past_q in (
            "Why wasn't Leo getting anxious today?",
            "Why wasn\u2019t Leo getting anxious today?",
            "Why weren't they getting anxious today?",
            "Why didn't Leo call today?",
            "Why hadn't Leo arrived today?",
        ):
            win = query_time_window(past_q, now, query_timezone=tz_name)
            assert win is not None and win.label == "today", (
                f"[{tz_name}] {past_q} -> {win!r}"
            )


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r18_3backend_dual_tz_groups_abc_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 18 3-backend x Dual-TZ regression matrix across Groups A, B, and C."""
    from datetime import timedelta

    d_may25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
    d_jun25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
    d_sep25 = datetime(2025, 9, 15, 10, 0, tzinfo=UTC)
    d_oct25 = datetime(2025, 10, 15, 10, 0, tzinfo=UTC)
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar26 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)
    d_jul26 = datetime(2026, 7, 15, 10, 0, tzinfo=UTC)
    d_aug26 = datetime(2026, 8, 15, 10, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Group A.1: _has_downstream_matrix_verb bare-object -ed after plural head / RC
        (
            "a1_drills_rc_improved_coord_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's practice drills, which lasted two hours, improved coordination in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and drill in February 2026?",
            True,
        ),
        (
            "a1_drills_rc_improved_coord_light_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's practice drills, which lasted two hours, improved coordination in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and go for a drill in February 2026?",
            True,
        ),
        (
            "a1_vault_jumps_impressed_judges_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's vault jumps impressed judges in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "a1_piano_practices_bored_bob_trap",
            [
                ("Elena hiked in July 2026.", d_jul26),
                ("Elena's piano practices bored Bob in August 2026.", d_aug26),
            ],
            "Did Elena hike in July 2026 and go to a practice in August 2026?",
            True,
        ),
        (
            "a1_carol_run_counts_missed_laps_ok",
            [
                ("Carol hiked in January 2026.", d_jan26),
                ("Carol's run counts missed laps in February 2026.", d_feb26),
            ],
            "Did Carol hike in January 2026 and go for a run in February 2026?",
            False,
        ),
        # Group A.2: <prep> <det> [<adv>] <adj-ed> <noun> inside PP
        (
            "a2_bob_sprint_counts_newly_paved_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint counts on the newly paved track in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            False,
        ),
        (
            "a2_carol_run_counts_laps_newly_paved_ok",
            [
                ("Carol hiked in January 2026.", d_jan26),
                ("Carol's run counts laps on the newly paved track in February 2026.", d_feb26),
            ],
            "Did Carol hike in January 2026 and go for a run in February 2026?",
            False,
        ),
        # Group A.3: non-RC comma parentheticals
        (
            "a3_maya_drills_unfortunately_failed_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's practice drills, unfortunately, failed in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and drill in February 2026?",
            True,
        ),
        (
            "a3_maya_drills_in_fact_failed_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's practice drills, in fact, failed in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and drill in February 2026?",
            True,
        ),
        (
            "a3_bob_drills_for_some_reason_failed_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint drills, for some reason, failed in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and drill in February 2026?",
            True,
        ),
        # Group A.4: base/plural present-tense matrix verbs
        (
            "a4_sam_design_plans_save_time_trap",
            [
                ("Sam hiked in January 2026.", d_jan26),
                ("Sam's design plans save time in February 2026.", d_feb26),
            ],
            "Did Sam hike in January 2026 and plan in February 2026?",
            True,
        ),
        (
            "a4_dan_repair_bills_cost_money_trap",
            [
                ("Dan hiked in January 2026.", d_jan26),
                ("Dan's repair bills cost money in February 2026.", d_feb26),
            ],
            "Did Dan hike in January 2026 and bill in February 2026?",
            True,
        ),
        (
            "a4_maya_drills_last_two_hours_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's practice drills last two hours in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and drill in February 2026?",
            True,
        ),
        (
            "a4_maya_drills_require_focus_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's practice drills require focus in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and drill in February 2026?",
            True,
        ),
        # Group A.5: homograph_det_np_heads plural -s matrix verb + bare inf perception
        (
            "a5_elena_morning_runs_rc_ended_trap",
            [
                ("Elena hiked in January 2026.", d_jan26),
                ("Elena's morning runs, which covered ten miles, ended early in February 2026.", d_feb26),
            ],
            "Did Elena hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "a5_bob_fast_runs_failed_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs failed in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "a5_bob_new_runs_track_were_fast_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's new runs on the indoor track in February 2026 were fast.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "a5_bob_long_rides_failed_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's long rides at the park failed in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a ride in February 2026?",
            True,
        ),
        (
            "a5_bob_fast_drives_were_fun_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast drives on the track in February 2026 were fun.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a drive in February 2026?",
            True,
        ),
        (
            "a5_elena_morning_run_ok",
            [
                ("Elena hiked in January 2026.", d_jan26),
                ("Elena's morning run was fast in February 2026.", d_feb26),
            ],
            "Did Elena hike in January 2026 and go for a run in February 2026?",
            False,
        ),
        (
            "a5_leo_bell_swing_outside_trap",
            [
                ("Leo hiked in September 2025.", d_sep25),
                ("Leo watched the bronze bell swing outside in October 2025.", d_oct25),
            ],
            "Did Leo hike in September 2025 and do a swing in October 2025?",
            True,
        ),
        (
            "a5_leo_did_swing_ok",
            [
                ("Leo hiked in September 2025.", d_sep25),
                ("Leo did a swing in October 2025.", d_oct25),
            ],
            "Did Leo hike in September 2025 and do a swing in October 2025?",
            False,
        ),
        # Group A.6: perception-verb plural object traps vs reporting positive
        (
            "a6_maya_watched_bobs_jumps_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya watched Bob's vault jumps in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and jump in February 2026?",
            True,
        ),
        (
            "a6_maya_saw_vault_jumps_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya saw vault jumps in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and jump in February 2026?",
            True,
        ),
        (
            "a6_bob_said_watch_chimes_ok",
            [
                ("Maya's watch ticked in January 2026.", d_jan26),
                ("Bob said Maya's watch chimes loudly in February 2026.", d_feb26),
            ],
            "Did Maya's watch tick in January 2026 and chime in February 2026?",
            False,
        ),
        # Group A.7: widened 8-step prenominal modifier scans
        (
            "a7_4mod_kayak_trap",
            [
                ("Alice bought coffee in May 2025.", d_may25),
                ("Alice bought a brand new shiny red kayak in June 2025.", d_jun25),
            ],
            "Did Alice buy coffee in May 2025 and kayak in June 2025?",
            True,
        ),
        (
            "a7_4mod_swim_coaches_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob talked to the brand new senior head swim coaches in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a swim in February 2026?",
            True,
        ),
        (
            "a7_4mod_drills_trap",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice bought four brand new shiny red drills in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and drill in February 2026?",
            True,
        ),
        # Group B.1 & B.2: RC internal commas & direct coordinated predicate_topics distinct subject
        (
            "b1_rc_apples_pears_plums_trap",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice's sister, who bought apples, pears, and plums, jumped in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "b1_rc_boston_ma_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's close friend, who moved from Boston, MA, jumped in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a jump in February 2026?",
            True,
        ),
        (
            "b1_rc_same_subject_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice, who bought apples, pears, and plums, jumped in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and go for a jump in February 2026?",
            False,
        ),
        (
            "b2_elena_mentor_skated_trap",
            [
                ("Elena hiked in January 2026.", d_jan26),
                ("Elena's mentor, who lives downtown, skated in March 2026.", d_mar26),
            ],
            "Did Elena hike in January 2026 and skate in March 2026?",
            True,
        ),
        (
            "b2_colleague_of_elena_skated_trap",
            [
                ("Elena hiked in January 2026.", d_jan26),
                ("A colleague of Elena skated in March 2026.", d_mar26),
            ],
            "Did Elena hike in January 2026 and skate in March 2026?",
            True,
        ),
        (
            "b2_runner_behind_omar_sprinted_trap",
            [
                ("Omar hiked in January 2026.", d_jan26),
                ("The runner behind Omar sprinted in March 2026.", d_mar26),
            ],
            "Did Omar hike in January 2026 and sprint in March 2026?",
            True,
        ),
        (
            "b2_elena_and_bob_skated_ok",
            [
                ("Elena hiked in January 2026.", d_jan26),
                ("Elena and Bob skated in March 2026.", d_mar26),
            ],
            "Did Elena hike in January 2026 and skate in March 2026?",
            False,
        ),
        # Group C.1: ALL determiner-headed Clause 1 objects trigger ambiguous_coord_verb
        (
            "c1_chop_the_herbs_trap",
            [
                ("Alice bought flour in May 2025.", d_may25),
                ("Alice bought the chopped fresh herbs in June 2025.", d_jun25),
            ],
            "Did Alice buy flour in May 2025 and chop the fresh herbs in June 2025?",
            True,
        ),
        (
            "c1_chop_the_herbs_ok",
            [
                ("Alice bought flour in May 2025.", d_may25),
                ("Alice chopped the fresh herbs in June 2025.", d_jun25),
            ],
            "Did Alice buy flour in May 2025 and chop the fresh herbs in June 2025?",
            False,
        ),
        (
            "c1_stamp_the_envelope_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought a stamp and the envelope in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and stamp the envelope in June 2025?",
            True,
        ),
        (
            "c1_stamp_the_envelope_ok",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice stamped the envelope in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and stamp the envelope in June 2025?",
            False,
        ),
        (
            "c1_paint_the_fence_trap",
            [
                ("Alice bought a brush in May 2025.", d_may25),
                ("Alice bought paint and the fence in June 2025.", d_jun25),
            ],
            "Did Alice buy a brush in May 2025 and paint the fence in June 2025?",
            True,
        ),
        (
            "c1_paint_the_fence_ok",
            [
                ("Alice bought a brush in May 2025.", d_may25),
                ("Alice painted the fence in June 2025.", d_jun25),
            ],
            "Did Alice buy a brush in May 2025 and paint the fence in June 2025?",
            False,
        ),
        (
            "c1_whisk_the_dough_trap",
            [
                ("Elena baked cookies in May 2025.", d_may25),
                ("Elena bought a whisk and the dough in June 2025.", d_jun25),
            ],
            "Did Elena bake cookies in May 2025 and whisk the dough in June 2025?",
            True,
        ),
        (
            "c1_whisk_the_dough_ok",
            [
                ("Elena baked cookies in May 2025.", d_may25),
                ("Elena whisked the dough in June 2025.", d_jun25),
            ],
            "Did Elena bake cookies in May 2025 and whisk the dough in June 2025?",
            False,
        ),
        (
            "c1_slice_the_bread_unshared_trap",
            [
                ("Alice baked a cake in January 2026.", d_jan26),
                ("Alice bought a slice and the bread in February 2026.", d_feb26),
            ],
            "Did Alice bake a cake in January 2026 and slice the bread in February 2026?",
            True,
        ),
        (
            "c1_slice_the_bread_unshared_ok",
            [
                ("Alice baked a cake in January 2026.", d_jan26),
                ("Alice sliced the bread in February 2026.", d_feb26),
            ],
            "Did Alice bake a cake in January 2026 and slice the bread in February 2026?",
            False,
        ),
        # Group C.2: comparative -er modified adjuncts, PP-separated and, declarative plural-subject verbs
        (
            "c2_swifter_carrying_cold_water_trap",
            [
                ("Nora hiked swifter carrying milk in January 2026.", d_jan26),
                ("July hiked swifter carrying milk in January 2026.", d_jan26),
            ],
            "Did Nora hike swifter carrying cold water in January 2026 than July?",
            True,
        ),
        (
            "c2_brisker_while_carrying_cold_water_trap",
            [
                ("Nora hiked brisker while carrying milk in January 2026.", d_jan26),
                ("July hiked brisker while carrying milk in January 2026.", d_jan26),
            ],
            "Did Nora hike brisker while carrying cold water in January 2026 than July?",
            True,
        ),
        (
            "c2_neater_after_eating_hot_dinner_trap",
            [
                ("Nora ran neater after eating lunch in January 2026.", d_jan26),
                ("July ran neater after eating lunch in January 2026.", d_jan26),
            ],
            "Did Nora run neater after eating hot dinner in January 2026 than July?",
            True,
        ),
        (
            "c2_swifter_to_deliver_cold_water_trap",
            [
                ("Nora sprinted swifter to deliver mail in January 2026.", d_jan26),
                ("July sprinted swifter to deliver mail in January 2026.", d_jan26),
            ],
            "Did Nora sprint swifter to deliver cold water in January 2026 than July?",
            True,
        ),
        (
            "c2_neater_on_stage_buy_primer_trap",
            [
                ("Nora painted neater on stage and bought varnish in January 2026.", d_jan26),
                ("July painted neater on stage and bought varnish in January 2026.", d_jan26),
            ],
            "Did Nora paint neater on stage and buy primer in January 2026 than July?",
            True,
        ),
        (
            "c2_nora_and_bob_use_python_trap",
            [
                ("Nora and Bob used Java faster in January 2026.", d_jan26),
                ("July used Java faster in January 2026.", d_jan26),
            ],
            "Nora and Bob use Python faster in January 2026 than July.",
            True,
        ),
        (
            "c2_nora_and_bob_use_python_ok",
            [
                ("Nora and Bob used Python faster in January 2026.", d_jan26),
                ("July used Python slower in January 2026.", d_jan26),
            ],
            "Nora and Bob use Python faster in January 2026 than July.",
            False,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r18_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )

        # Group C.3 E2E: kind of feeling -> no 'today' window; wasn't getting anxious -> 'today' window
        now_dt = datetime.now(UTC)
        d_3d = now_dt - timedelta(days=3)
        for label_q, docs_q, q_text, expect_abs in (
            (
                "c3_e2e_kind_of_feeling_ok",
                [
                    ("Mary Jones got promoted and was super excited.", d_3d),
                    ("Today I bought groceries and walked the dog.", now_dt),
                ],
                "Why is Mary Jones kind of feeling excited today?",
                False,
            ),
            (
                "c3_e2e_wasnt_anxious_today_trap",
                [
                    ("Leo got promoted and was super anxious.", d_3d),
                    ("Today I bought groceries and walked the dog.", now_dt),
                ],
                "Why wasn't Leo getting anxious today?",
                True,
            ),
            (
                "c3_e2e_wasnt_anxious_today_ok",
                [
                    ("Leo wasn't getting anxious when the meeting ended.", now_dt),
                ],
                "Why wasn't Leo getting anxious today?",
                False,
            ),
        ):
            t_q = f"t_r18_{label_q}_{backend}_{uuid4().hex[:6]}"
            ingested_q = [c for c, _ in docs_q]
            for content, created_at in docs_q:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_q,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res_q = eng.retrieve(
                    q_text,
                    tenant_id=t_q,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res_q.abstained is expect_abs, (
                    f"[{backend}][{tz_name}] {label_q}: expected abstained={expect_abs}, "
                    f"got {res_q.abstained}; hits={[h.text for h in res_q.hits]}"
                )
                for hit in res_q.hits:
                    assert hit.text in ingested_q
    finally:
        eng.close()



@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r19_3backend_dual_tz_clusters_123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 19 3-backend x Dual-TZ regression matrix across Clusters 1, 2, and 3."""
    d_may25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
    d_jun25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar26 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)
    d_apr26 = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)
    d_may26 = datetime(2026, 5, 15, 10, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster 1.1: 3sg verb + 2-word bare NN / missed laps / simple PP (Iter-18 regressions + positives)
        (
            "c1_1_carol_run_counts_lap_times_ok",
            [
                ("Carol's run started in January 2026.", d_jan26),
                ("Carol's run counts lap times in February 2026.", d_feb26),
            ],
            "Did Carol's run start in January 2026 and count lap times in February 2026?",
            False,
        ),
        (
            "c1_1_alice_speech_wins_cash_prizes_ok",
            [
                ("Alice's speech started in January 2026.", d_jan26),
                ("Alice's speech wins cash prizes in February 2026.", d_feb26),
            ],
            "Did Alice's speech start in January 2026 and win cash prizes in February 2026?",
            False,
        ),
        (
            "c1_1_carol_jog_builds_muscle_strength_ok",
            [
                ("Carol's jog started in January 2026.", d_jan26),
                ("Carol's jog builds muscle strength in February 2026.", d_feb26),
            ],
            "Did Carol's jog start in January 2026 and build muscle strength in February 2026?",
            False,
        ),
        (
            "c1_1_carol_run_counts_marathon_laps_ok",
            [
                ("Carol's run started in January 2026.", d_jan26),
                ("Carol's run counts marathon laps in February 2026.", d_feb26),
            ],
            "Did Carol's run start in January 2026 and count marathon laps in February 2026?",
            False,
        ),
        (
            "c1_1_carol_run_counts_missed_laps_ok",
            [
                ("Carol's run started in January 2026.", d_jan26),
                ("Carol's run counts missed laps in February 2026.", d_feb26),
            ],
            "Did Carol's run start in January 2026 and count missed laps in February 2026?",
            False,
        ),
        (
            "c1_1_bob_watch_tracks_fitness_steps_ok",
            [
                ("Bob's watch started in January 2026.", d_jan26),
                ("Bob's watch tracks fitness steps in February 2026.", d_feb26),
            ],
            "Did Bob's watch start in January 2026 and track fitness steps in February 2026?",
            False,
        ),
        (
            "c1_1_carol_jog_takes_effort_ok",
            [
                ("Carol's jog started in January 2026.", d_jan26),
                ("Carol's jog takes effort in February 2026.", d_feb26),
            ],
            "Did Carol's jog start in January 2026 and take effort in February 2026?",
            False,
        ),
        (
            "c1_1_carol_run_counts_in_feb_ok",
            [
                ("Carol's run started in January 2026.", d_jan26),
                ("Carol's run counts in February 2026.", d_feb26),
            ],
            "Did Carol's run start in January 2026 and count in February 2026?",
            False,
        ),
        (
            "c1_1_carol_run_counts_at_park_ok",
            [
                ("Carol's run started in January 2026.", d_jan26),
                ("Carol's run counts at the community park in February 2026.", d_feb26),
            ],
            "Did Carol's run start in January 2026 and count at the community park in February 2026?",
            False,
        ),
        # Cluster 1.2: PP possessive + hyphenated + positive control
        (
            "c1_2_bob_sprint_mayas_painted_room_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint counts in Maya's freshly painted room in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            False,
        ),
        (
            "c1_2_bob_sprint_mayas_paved_track_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint counts on Maya's paved track in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            False,
        ),
        (
            "c1_2_bob_sprint_mayas_hyphen_painted_ok",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint counts in Maya's freshly-painted room in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            False,
        ),
        (
            "c1_2_mayas_painted_room_sold_trap",
            [
                ("Maya hiked in January 2026.", d_jan26),
                ("Maya's freshly painted room sold in February 2026.", d_feb26),
            ],
            "Did Maya hike in January 2026 and paint in February 2026?",
            True,
        ),
        (
            "c1_2_mayas_painted_room_sold_pos_ok",
            [
                ("Maya's freshly painted room sold in February 2026.", d_feb26),
            ],
            "Did Maya's freshly painted room sell in February 2026?",
            False,
        ),
        # Cluster 1.3: plural-head + end/start/fail/PP-complement traps
        (
            "c1_3_bob_fast_runs_end_feb_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs end in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_3_bob_fast_runs_start_feb_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs start in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_3_bob_fast_runs_end_early_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs end early in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_3_bob_fast_runs_end_season_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs end the season in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_3_elena_morning_runs_end_noon_trap",
            [
                ("Elena hiked in January 2026.", d_jan26),
                ("Elena's morning runs end at noon in February 2026.", d_feb26),
            ],
            "Did Elena hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_3_bob_long_rides_start_dawn_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's long rides start at dawn in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a ride in February 2026?",
            True,
        ),
        (
            "c1_3_bob_fast_drives_end_near_park_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast drives end near the park in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a drive in February 2026?",
            True,
        ),
        (
            "c1_3_elena_runs_rc_end_early_trap",
            [
                ("Elena hiked in January 2026.", d_jan26),
                ("Elena's morning runs, which covered ten miles, end early in February 2026.", d_feb26),
            ],
            "Did Elena hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_3_bob_runs_rc_fail_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs, which began late, fail in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_3_in_feb_bob_runs_end_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("In February 2026, Bob's fast runs end.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_3_bob_runs_in_feb_end_noon_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs in February 2026 end at noon.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_3_bob_sprint_drills_end_noon_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint drills end at noon in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and drill in February 2026?",
            True,
        ),
        # Cluster 2.1: Coordinated-VP invariant-past/base verbs (Iter-18 regressions + traps)
        (
            "c2_1_read_review_ok",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought a book and read the review in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and read the review in June 2025?",
            False,
        ),
        (
            "c2_1_cut_fresh_herbs_ok",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought flour and cut the fresh herbs in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and cut the fresh herbs in June 2025?",
            False,
        ),
        (
            "c2_1_set_table_ok",
            [
                ("Alice cooked soup in May 2025.", d_may25),
                ("Alice bought plates and set the table in June 2025.", d_jun25),
            ],
            "Did Alice cook soup in May 2025 and set the table in June 2025?",
            False,
        ),
        (
            "c2_1_put_lamp_ok",
            [
                ("Alice painted a chair in May 2025.", d_may25),
                ("Alice bought a desk and put the lamp there in June 2025.", d_jun25),
            ],
            "Did Alice paint a chair in May 2025 and put the lamp there in June 2025?",
            False,
        ),
        (
            "c2_1_then_read_review_ok",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought a book and then read the review in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and read the review in June 2025?",
            False,
        ),
        (
            "c2_1_sat_down_and_read_quietly_ok",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice sat down and read quietly in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and read in June 2025?",
            False,
        ),
        (
            "c2_1_comma_vp_list_ok",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought a book, read the review, and left in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and read the review in June 2025?",
            False,
        ),
        (
            "c2_1_brush_paint_cans_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought a brush and paint cans in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "c2_1_brush_paint_that_dried_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought a brush and paint that dried in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "c2_1_alices_friend_read_review_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice's friend bought a book and read the review in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and read the review in June 2025?",
            True,
        ),
        # Cluster 2.2: non_light_preds (Clause 0 multi-date, overt-aux Clause 1, declarative) + positives
        (
            "c2_2_elena_skate_and_bob_skated_c0_trap",
            [
                ("Elena bought a skate and Bob skated in March 2026.", d_mar26),
                ("Elena hiked in April 2026.", d_apr26),
            ],
            "Did Elena skate in March 2026 and hike in April 2026?",
            True,
        ),
        (
            "c2_2_elena_skate_and_bob_skated_c1_trap",
            [
                ("Elena hiked in January 2026.", d_jan26),
                ("Elena bought a skate and Bob skated in March 2026.", d_mar26),
            ],
            "Did Elena hike in January 2026 and did she skate in March 2026?",
            True,
        ),
        (
            "c2_2_elena_skate_and_bob_skated_decl_trap",
            [
                ("Elena hiked in January 2026.", d_jan26),
                ("Elena bought a skate and Bob skated in March 2026.", d_mar26),
            ],
            "Elena hiked in January 2026 and skated in March 2026.",
            True,
        ),
        (
            "c2_2_elena_bought_a_skate_c0_trap",
            [
                ("Elena bought a skate in March 2026.", d_mar26),
                ("Elena hiked in April 2026.", d_apr26),
            ],
            "Did Elena skate in March 2026 and hike in April 2026?",
            True,
        ),
        (
            "c2_2_elena_bought_helmet_and_skate_c0_trap",
            [
                ("Elena bought a helmet and skate in March 2026.", d_mar26),
                ("Elena hiked in April 2026.", d_apr26),
            ],
            "Did Elena skate in March 2026 and hike in April 2026?",
            True,
        ),
        (
            "c2_2_elena_skate_broke_c0_trap",
            [
                ("Elena's skate broke in March 2026.", d_mar26),
                ("Elena hiked in April 2026.", d_apr26),
            ],
            "Did Elena skate in March 2026 and hike in April 2026?",
            True,
        ),
        (
            "c2_2_elena_bought_skate_and_skated_ok",
            [
                ("Elena bought a skate and skated in March 2026.", d_mar26),
                ("Elena hiked in April 2026.", d_apr26),
            ],
            "Did Elena skate in March 2026 and hike in April 2026?",
            False,
        ),
        (
            "c2_2_elena_won_by_skating_ok",
            [
                ("Elena won by skating fast in March 2026.", d_mar26),
                ("Elena hiked in April 2026.", d_apr26),
            ],
            "Did Elena win by skating in March 2026 and hike in April 2026?",
            False,
        ),
        (
            "c2_2_person_that_skated_ok",
            [
                ("The person that skated won in March 2026.", d_mar26),
                ("The person hiked in April 2026.", d_apr26),
            ],
            "Did the person skate in March 2026 and hike in April 2026?",
            False,
        ),
        # Cluster 2.3: _matches_coord_subject index-0
        (
            "c2_3_alice_bob_carol_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice, Bob, and Carol jumped in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "c2_3_alice_bob_carol_dave_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice, Bob, Carol, and Dave jumped in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "c2_3_bob_carol_dave_trap",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Bob, Carol, and Dave jumped in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and jump in February 2026?",
            True,
        ),
        # Cluster 2.4: RC uppercase abbreviations
        (
            "c2_4_portland_or_trap",
            [
                ("Marcus hiked in January 2026.", d_jan26),
                ("Marcus's neighbor, who moved from Portland, OR, biked in May 2026.", d_may26),
            ],
            "Did Marcus hike in January 2026 and bike in May 2026?",
            True,
        ),
        (
            "c2_4_bloomington_in_trap",
            [
                ("Marcus hiked in January 2026.", d_jan26),
                ("Marcus's neighbor, who moved from Bloomington, IN, biked in May 2026.", d_may26),
            ],
            "Did Marcus hike in January 2026 and bike in May 2026?",
            True,
        ),
        (
            "c2_4_portland_or_same_ok",
            [
                ("Marcus hiked in January 2026.", d_jan26),
                ("Marcus, who moved from Portland, OR, biked in May 2026.", d_may26),
            ],
            "Did Marcus hike in January 2026 and bike in May 2026?",
            False,
        ),
        # Cluster 3.1: Clause 0 ambiguous_coord_verb
        (
            "c3_1_c0_slice_bread_trap",
            [
                ("Alice bought a slice and the bread in January 2026.", d_jan26),
                ("Alice baked a cake in February 2026.", d_feb26),
            ],
            "Did Alice slice the bread in January 2026 and bake a cake in February 2026?",
            True,
        ),
        (
            "c3_1_c0_chop_herbs_trap",
            [
                ("Alice bought the chopped fresh herbs in January 2026.", d_jan26),
                ("Alice baked a cake in February 2026.", d_feb26),
            ],
            "Did Alice chop the fresh herbs in January 2026 and bake a cake in February 2026?",
            True,
        ),
        (
            "c3_1_c0_slice_bread_ok",
            [
                ("Alice sliced the bread in January 2026.", d_jan26),
                ("Alice baked a cake in February 2026.", d_feb26),
            ],
            "Did Alice slice the bread in January 2026 and bake a cake in February 2026?",
            False,
        ),
        (
            "c3_1_c0_read_review_coord_ok",
            [
                ("Alice bought a book and read the review in January 2026.", d_jan26),
                ("Alice baked a cake in February 2026.", d_feb26),
            ],
            "Did Alice read the review in January 2026 and bake a cake in February 2026?",
            False,
        ),
        (
            "c3_1_c0_sisters_cut_bread_ok",
            [
                ("Alice's sister cut the bread in January 2026.", d_jan26),
                ("Alice's sister baked a cake in February 2026.", d_feb26),
            ],
            "Did Alice's sister cut the bread in January 2026 and bake a cake in February 2026?",
            False,
        ),
        # Cluster 3.2: Comparative -er PP adjuncts & prenominal / coord objects + positive controls
        (
            "c3_2_swifter_cold_water_trap",
            [
                ("Nora hiked swifter with milk in January 2026.", d_jan26),
                ("July hiked slower with milk in January 2026.", d_jan26),
            ],
            "Did Nora hike swifter with cold water in January 2026 than July?",
            True,
        ),
        (
            "c3_2_swifter_cold_water_ok",
            [
                ("Nora hiked swifter with cold water in January 2026.", d_jan26),
                ("July hiked slower with cold water in January 2026.", d_jan26),
            ],
            "Did Nora hike swifter with cold water in January 2026 than July?",
            False,
        ),
        (
            "c3_2_swifter_cold_river_trap",
            [
                ("Nora hiked swifter by a warm lake in January 2026.", d_jan26),
                ("July hiked slower by a warm lake in January 2026.", d_jan26),
            ],
            "Did Nora hike swifter by a cold river in January 2026 than July?",
            True,
        ),
        (
            "c3_2_swifter_without_cold_water_trap",
            [
                ("Nora hiked swifter without milk in January 2026.", d_jan26),
                ("July hiked slower without milk in January 2026.", d_jan26),
            ],
            "Did Nora hike swifter without cold water in January 2026 than July?",
            True,
        ),
        (
            "c3_2_brisker_warm_weather_trap",
            [
                ("Nora ran brisker in cold rain in January 2026.", d_jan26),
                ("July ran slower in cold rain in January 2026.", d_jan26),
            ],
            "Did Nora run brisker in warm weather in January 2026 than July?",
            True,
        ),
        (
            "c3_2_calmer_silver_cover_trap",
            [
                ("Nora slept calmer under a blue blanket in January 2026.", d_jan26),
                ("July slept worse under a blue blanket in January 2026.", d_jan26),
            ],
            "Did Nora sleep calmer under a silver cover in January 2026 than July?",
            True,
        ),
        (
            "c3_2_cleaner_code_buy_paper_trap",
            [
                ("Nora wrote cleaner code and bought ink in January 2026.", d_jan26),
                ("July wrote cleaner code and bought ink in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner code and buy paper in January 2026 than July?",
            True,
        ),
        (
            "c3_2_sharper_lines_buy_paper_ok",
            [
                ("Nora drew sharper lines and bought paper in January 2026.", d_jan26),
                ("July drew dull lines and bought paper in January 2026.", d_jan26),
            ],
            "Did Nora draw sharper lines and buy paper in January 2026 than July?",
            False,
        ),
        (
            "c3_2_neater_songs_buy_primer_trap",
            [
                ("Nora sang neater songs and bought varnish in January 2026.", d_jan26),
                ("July sang neater songs and bought varnish in January 2026.", d_jan26),
            ],
            "Did Nora sing neater songs and buy primer in January 2026 than July?",
            True,
        ),
        (
            "c3_2_cleaner_code_quickly_buy_paper_trap",
            [
                ("Nora wrote cleaner code and quickly bought ink in January 2026.", d_jan26),
                ("July wrote cleaner code and quickly bought ink in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner code and quickly buy paper in January 2026 than July?",
            True,
        ),
        (
            "c3_2_hike_and_swim_swifter_ok",
            [
                ("Nora hiked and swam swifter in January 2026.", d_jan26),
                ("July hiked and swam slower in January 2026.", d_jan26),
            ],
            "Did Nora hike and swim swifter in January 2026 than July?",
            False,
        ),
        (
            "c3_2_cook_dinner_at_home_quicker_ok",
            [
                ("Nora cooked dinner at home in 10 minutes in January 2026.", d_jan26),
                ("July cooked dinner at home in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Nora cook dinner at home quicker in January 2026 than July?",
            False,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r19_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()











@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r20_3backend_dual_tz_open_class_clusters_123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """3-backend x Dual-TZ regression matrix covering Iteration 20 open-class Cluster 1-3 fixes."""
    d_may25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
    d_jun25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar26 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)
    d_apr26 = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster 1: Subject-modifying lowercase PPs, noun-adjuncts, & PP prenominal participles
        (
            "c1_fast_runs_in_park_end_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs in the park end in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_morning_runs_in_park_end_at_noon_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's morning runs in the park end at noon in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_fast_drives_through_woods_end_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast drives through the woods end near the lake in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a drive in February 2026?",
            True,
        ),
        (
            "c1_fast_runs_at_gym_start_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs at the gym start in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_fast_runs_for_charity_fail_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's fast runs for charity fail in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            True,
        ),
        (
            "c1_sprint_drills_at_gym_fail_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint drills at the gym fail in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and drill in February 2026?",
            True,
        ),
        (
            "c1_carol_run_in_park_counts_ok",
            [
                ("Carol's run started in January 2026.", d_jan26),
                ("Carol's run in the park counts in February 2026.", d_feb26),
            ],
            "Did Carol's run start in January 2026 and count in February 2026?",
            False,
        ),
        (
            "c1_bob_watch_on_desk_tracks_ok",
            [
                ("Bob's watch started in January 2026.", d_jan26),
                ("Bob's watch on the desk tracks fitness steps in February 2026.", d_feb26),
            ],
            "Did Bob's watch start in January 2026 and track fitness steps in February 2026?",
            False,
        ),
        (
            "c1_bob_cat_on_maya_sofa_sleeps_ok",
            [
                ("Bob's cat started in January 2026.", d_jan26),
                ("Bob's cat on Maya's sofa sleeps all day in February 2026.", d_feb26),
            ],
            "Did Bob's cat start in January 2026 and sleep all day in February 2026?",
            False,
        ),
        (
            "c1_carol_friend_who_lives_in_park_counts_ok",
            [
                ("Carol's friend hiked in January 2026.", d_jan26),
                ("Carol's friend who lives in the park counts laps in February 2026.", d_feb26),
            ],
            "Did Carol's friend hike in January 2026 and count laps in February 2026?",
            False,
        ),
        (
            "c1_carol_run_counts_at_community_park_omit_obj_ok",
            [
                ("Carol's run started in January 2026.", d_jan26),
                ("Carol's run counts at the community park in February 2026.", d_feb26),
            ],
            "Did Carol's run start in January 2026 and count in February 2026?",
            False,
        ),
        (
            "c1_marathon_runs_cost_money_trap",
            [
                ("The marathon started in January 2026.", d_jan26),
                ("The marathon runs cost money in February 2026.", d_feb26),
            ],
            "Did the marathon start in January 2026 and run in February 2026?",
            True,
        ),
        (
            "c1_marathon_runs_end_trap",
            [
                ("The marathon started in January 2026.", d_jan26),
                ("The marathon runs end in February 2026.", d_feb26),
            ],
            "Did the marathon start in January 2026 and run in February 2026?",
            True,
        ),
        (
            "c1_marathon_runs_in_feb_ok",
            [
                ("The marathon started in January 2026.", d_jan26),
                ("The marathon runs in February 2026.", d_feb26),
            ],
            "Did the marathon start in January 2026 and run in February 2026?",
            False,
        ),
        (
            "c1_sams_hike_burns_extra_fuel_omit_obj_ok",
            [
                ("Sam's hike started in January 2026.", d_jan26),
                ("Sam's hike burns extra fuel in February 2026.", d_feb26),
            ],
            "Did Sam's hike start in January 2026 and burn in February 2026?",
            False,
        ),
        (
            "c1_bobs_sprint_two_story_painted_ok",
            [
                ("Bob's sprint started in January 2026.", d_jan26),
                ("Bob's sprint counts in Maya's two-story painted house in February 2026.", d_feb26),
            ],
            "Did Bob's sprint start in January 2026 and count in February 2026?",
            False,
        ),
        (
            "c1_bobs_sprint_brand_new_painted_ok",
            [
                ("Bob's sprint started in January 2026.", d_jan26),
                ("Bob's sprint counts in Maya's brand new painted room in February 2026.", d_feb26),
            ],
            "Did Bob's sprint start in January 2026 and count in February 2026?",
            False,
        ),
        (
            "c1_bobs_sprint_dark_oak_trimmed_ok",
            [
                ("Bob's sprint started in January 2026.", d_jan26),
                ("Bob's sprint counts in Maya's dark oak trimmed room in February 2026.", d_feb26),
            ],
            "Did Bob's sprint start in January 2026 and count in February 2026?",
            False,
        ),
        (
            "c1_bobs_sprint_drills_near_cul_de_sac_failed_trap",
            [
                ("Bob hiked in January 2026.", d_jan26),
                ("Bob's sprint drills near Maya's cul-de-sac failed in February 2026.", d_feb26),
            ],
            "Did Bob hike in January 2026 and drill in February 2026?",
            True,
        ),
        # Cluster 2: Coordinated VPs, perception bare-infinitives, duration, & multi-word proper names
        (
            "c2_hammer_and_nails_for_shed_trap",
            [
                ("Alice bought a hammer in May 2025.", d_may25),
                ("Alice bought a hammer and nails for the shed in June 2025.", d_jun25),
            ],
            "Did Alice buy a hammer in May 2025 and nail in June 2025?",
            True,
        ),
        (
            "c2_alice_wears_hat_and_runs_ok",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice wears a hat and runs in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and run in June 2025?",
            False,
        ),
        (
            "c2_alice_hiked_and_runs_ok",
            [
                ("Alice hiked in January 2026 and runs in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and run in February 2026?",
            False,
        ),
        (
            "c2_paint_that_afternoon_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought a brush and paint that afternoon in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "c2_paint_that_bob_liked_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought a brush and paint that Bob liked in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "c2_paint_bob_brought_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought a brush and paint Bob brought in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "c2_mat_bob_liked_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought a frame and mat Bob liked in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and mat in June 2025?",
            True,
        ),
        (
            "c2_paint_bob_wanted_comma_trap",
            [
                ("Alice bought a book in May 2025.", d_may25),
                ("Alice bought a brush, paint Bob wanted, and tape in June 2025.", d_jun25),
            ],
            "Did Alice buy a book in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "c2_cut_bread_bare_ok",
            [
                ("Alice baked a cake in May 2025.", d_may25),
                ("Alice bought a knife and cut bread in June 2025.", d_jun25),
            ],
            "Did Alice bake a cake in May 2025 and cut bread in June 2025?",
            False,
        ),
        (
            "c2_read_reviews_bare_ok",
            [
                ("Alice baked a cake in May 2025.", d_may25),
                ("Alice bought a book and read reviews in June 2025.", d_jun25),
            ],
            "Did Alice bake a cake in May 2025 and read reviews in June 2025?",
            False,
        ),
        (
            "c2_cut_fresh_herbs_bare_ok",
            [
                ("Alice baked a cake in May 2025.", d_may25),
                ("Alice bought flour and cut fresh herbs in June 2025.", d_jun25),
            ],
            "Did Alice bake a cake in May 2025 and cut fresh herbs in June 2025?",
            False,
        ),
        (
            "c2_cut_herbs_omit_adj_ok",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought flour and cut fresh herbs in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and cut herbs in June 2025?",
            False,
        ),
        (
            "c2_saw_friend_buy_read_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice saw a friend buy a book and read the review in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and read the review in June 2025?",
            True,
        ),
        (
            "c2_watched_brother_buy_cut_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice watched her brother buy flour and cut the fresh herbs in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and cut the fresh herbs in June 2025?",
            True,
        ),
        (
            "c2_watched_bobs_brother_buy_cut_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice watched Bob's brother buy flour and cut the fresh herbs in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and cut the fresh herbs in June 2025?",
            True,
        ),
        (
            "c2_saw_library_book_about_space_read_ok",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice saw a library book about space and read it in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and read it in June 2025?",
            False,
        ),
        (
            "c2_skipped_7_5_hours_sleep_trap",
            [
                ("Alice skipped 7.5 hours of sleep in March 2026.", d_mar26),
                ("Alice hiked in April 2026.", d_apr26),
            ],
            "Did Alice sleep in March 2026 and hike in April 2026?",
            True,
        ),
        (
            "c2_read_about_7_5_hours_sleep_trap",
            [
                ("Alice read about 7.5 hours of sleep in January 2026.", d_jan26),
                ("Alice hiked in February 2026.", d_feb26),
            ],
            "Did Alice sleep in January 2026 and hike in February 2026?",
            True,
        ),
        (
            "c2_didnt_get_7_5_hours_sleep_trap",
            [
                ("Alice didn't get 7.5 hours of sleep in March 2026.", d_mar26),
                ("Alice hiked in April 2026.", d_apr26),
            ],
            "Did Alice sleep in March 2026 and hike in April 2026?",
            True,
        ),
        (
            "c2_averaged_7_5_hours_sleep_ok",
            [
                ("Alice averaged 7.5 hours of sleep in March 2026.", d_mar26),
                ("Alice hiked in April 2026.", d_apr26),
            ],
            "Did Alice sleep in March 2026 and hike in April 2026?",
            False,
        ),
        (
            "c2_mary_smith_standalone_ok",
            [
                ("Mary Smith hiked in January 2026.", d_jan26),
                ("Mary Smith jumped in February 2026.", d_feb26),
            ],
            "Did Mary Smith hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "c2_mary_smith_vs_mary_jones_trap",
            [
                ("Mary Smith hiked in January 2026.", d_jan26),
                ("Mary Jones jumped in February 2026.", d_feb26),
            ],
            "Did Mary Smith hike in January 2026 and jump in February 2026?",
            True,
        ),
        (
            "c2_mary_jones_coord_start_ok",
            [
                ("Mary Jones hiked in January 2026.", d_jan26),
                ("Mary Jones, Bob, and Carol jumped in February 2026.", d_feb26),
            ],
            "Did Mary Jones hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "c2_alice_bob_carol_lee_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice, Bob, and Carol Lee jumped in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "c2_alice_smith_bob_jones_carol_lee_ok",
            [
                ("Alice Smith hiked in January 2026.", d_jan26),
                ("Alice Smith, Bob Jones, and Carol Lee jumped in February 2026.", d_feb26),
            ],
            "Did Alice Smith hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "c2_alice_bob_carol_mary_jones_ok",
            [
                ("Alice hiked in January 2026.", d_jan26),
                ("Alice, Bob, Carol, and Mary Jones jumped in February 2026.", d_feb26),
            ],
            "Did Alice hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "c2_dr_maya_patel_ok",
            [
                ("Dr. Maya Patel hiked in January 2026.", d_jan26),
                ("Dr. Maya Patel jumped in February 2026.", d_feb26),
            ],
            "Did Dr. Maya Patel hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "c2_mary_smiths_sister_ok",
            [
                ("Mary Smith's sister hiked in January 2026.", d_jan26),
                ("Mary Smith's sister jumped in February 2026.", d_feb26),
            ],
            "Did Mary Smith's sister hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "c2_mary_smiths_sister_vs_jones_trap",
            [
                ("Mary Smith's sister hiked in January 2026.", d_jan26),
                ("Mary Jones's sister jumped in February 2026.", d_feb26),
            ],
            "Did Mary Smith's sister hike in January 2026 and jump in February 2026?",
            True,
        ),
        # Cluster 3: Open-class comparative -er (zero closed adj_set)
        (
            "c3_cleaner_code_buy_paper_ok",
            [
                ("Nora wrote cleaner code and bought paper in January 2026.", d_jan26),
                ("July wrote messy code and bought paper in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner code and buy paper in January 2026 than July?",
            False,
        ),
        (
            "c3_neater_songs_buy_primer_ok",
            [
                ("Nora sang neater songs and bought primer in January 2026.", d_jan26),
                ("July sang sloppy songs and bought primer in January 2026.", d_jan26),
            ],
            "Did Nora sing neater songs and buy primer in January 2026 than July?",
            False,
        ),
        (
            "c3_sturdier_crates_buy_timber_ok",
            [
                ("Tara crafted sturdier crates and bought timber in January 2026.", d_jan26),
                ("Omar crafted fragile crates and bought timber in January 2026.", d_jan26),
            ],
            "Did Tara craft sturdier crates and buy timber in January 2026 than Omar?",
            False,
        ),
        (
            "c3_sturdier_crates_buy_timber_trap",
            [
                ("Tara crafted sturdier crates and bought plaster in January 2026.", d_jan26),
                ("Omar crafted sturdier crates and bought plaster in January 2026.", d_jan26),
            ],
            "Did Tara craft sturdier crates and buy timber in January 2026 than Omar?",
            True,
        ),
        (
            "c3_safer_routes_buy_maps_ok",
            [
                ("Nora mapped safer routes and bought maps in January 2026.", d_jan26),
                ("July mapped risky routes and bought maps in January 2026.", d_jan26),
            ],
            "Did Nora map safer routes and buy maps in January 2026 than July?",
            False,
        ),
        (
            "c3_steeper_trail_ok",
            [
                ("Nora climbed a steeper trail in January 2026.", d_jan26),
                ("July climbed a flat trail in January 2026.", d_jan26),
            ],
            "Did Nora climb a steeper trail in January 2026 than July?",
            False,
        ),
        (
            "c3_brighter_lamp_ok",
            [
                ("Nora bought a brighter lamp in January 2026.", d_jan26),
                ("July bought a dim lamp in January 2026.", d_jan26),
            ],
            "Did Nora buy a brighter lamp in January 2026 than July?",
            False,
        ),
        (
            "c3_quieter_cafe_ok",
            [
                ("Nora chose a quieter cafe in January 2026.", d_jan26),
                ("July chose a noisy cafe in January 2026.", d_jan26),
            ],
            "Did Nora choose a quieter cafe in January 2026 than July?",
            False,
        ),
        (
            "c3_brisker_beside_quiet_harbor_ok",
            [
                ("Tara rowed brisker beside a quiet harbor in January 2026.", d_jan26),
                ("Omar rowed slower beside a quiet harbor in January 2026.", d_jan26),
            ],
            "Did Tara row brisker beside a quiet harbor in January 2026 than Omar?",
            False,
        ),
        (
            "c3_brisker_beside_quiet_harbor_trap",
            [
                ("Tara rowed brisker beside a noisy pier in January 2026.", d_jan26),
                ("Omar rowed slower beside a noisy pier in January 2026.", d_jan26),
            ],
            "Did Tara row brisker beside a quiet harbor in January 2026 than Omar?",
            True,
        ),
        (
            "c3_buy_paper_write_cleaner_code_trap",
            [
                ("Nora bought ink and wrote cleaner code in January 2026.", d_jan26),
                ("July bought ink and wrote cleaner code in January 2026.", d_jan26),
            ],
            "Did Nora buy paper and write cleaner code in January 2026 than July?",
            True,
        ),
        (
            "c3_buy_paper_write_cleaner_code_ok",
            [
                ("Nora bought paper and wrote cleaner code in January 2026.", d_jan26),
                ("July bought paper and wrote messy code in January 2026.", d_jan26),
            ],
            "Did Nora buy paper and write cleaner code in January 2026 than July?",
            False,
        ),
        (
            "c3_buy_primer_sing_neater_songs_trap",
            [
                ("Nora bought varnish and sang neater songs in January 2026.", d_jan26),
                ("July bought varnish and sang neater songs in January 2026.", d_jan26),
            ],
            "Did Nora buy primer and sing neater songs in January 2026 than July?",
            True,
        ),
        (
            "c3_deliver_water_bake_crisper_bread_trap",
            [
                ("Nora delivered milk and baked crisper bread in January 2026.", d_jan26),
                ("July delivered milk and baked crisper bread in January 2026.", d_jan26),
            ],
            "Did Nora deliver water and bake crisper bread in January 2026 than July?",
            True,
        ),
        (
            "c3_write_cleaner_code_bigger_hammer_trap",
            [
                ("Nora wrote cleaner code and bought a small hammer in January 2026.", d_jan26),
                ("July wrote messy code and bought a small hammer in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner code and buy a bigger hammer in January 2026 than July?",
            True,
        ),
        (
            "c3_write_cleaner_code_bigger_hammer_july_only_trap",
            [
                ("Nora wrote cleaner code and bought a small hammer in January 2026.", d_jan26),
                ("July wrote cleaner code and bought a bigger hammer in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner code and buy a bigger hammer in January 2026 than July?",
            True,
        ),
        (
            "c3_fast_by_mountain_river_trap",
            [
                ("Nora hiked fast by the calm lake in January 2026.", d_jan26),
                ("July hiked slow by the calm lake in January 2026.", d_jan26),
            ],
            "Did Nora hike fast by the mountain river in January 2026 than July?",
            True,
        ),
        (
            "c3_by_river_water_and_swim_swifter_ok",
            [
                ("Nora hiked by river water and swam swifter in January 2026.", d_jan26),
                ("July hiked by river water and swam slower in January 2026.", d_jan26),
            ],
            "Did Nora hike by river water and swim swifter in January 2026 than July?",
            False,
        ),
        (
            "c3_by_river_water_swifter_trap",
            [
                ("Nora hiked by lake water swifter in January 2026.", d_jan26),
                ("July hiked by lake water slower in January 2026.", d_jan26),
            ],
            "Did Nora hike by river water swifter in January 2026 than July?",
            True,
        ),
        (
            "c3_deliver_fresher_bread_ok",
            [
                ("Nora delivered fresher bread in January 2026.", d_jan26),
                ("July delivered stale bread in January 2026.", d_jan26),
            ],
            "Did Nora deliver fresher bread in January 2026 than July?",
            False,
        ),
        (
            "c3_offer_safer_routes_sold_trap",
            [
                ("Nora sold safer routes in January 2026.", d_jan26),
                ("July sold risky routes in January 2026.", d_jan26),
            ],
            "Did Nora offer safer routes in January 2026 than July?",
            True,
        ),
        (
            "c3_deliver_water_and_swim_swifter_ok",
            [
                ("Nora delivered water and swam swifter in January 2026.", d_jan26),
                ("July delivered water and swam slower in January 2026.", d_jan26),
            ],
            "Did Nora deliver water and swim swifter in January 2026 than July?",
            False,
        ),
        (
            "c3_cleaner_neater_code_ok",
            [
                ("Nora wrote cleaner, neater code in January 2026.", d_jan26),
                ("July wrote messy, sloppy code in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner, neater code in January 2026 than July?",
            False,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r20_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()











@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r21_3backend_dual_tz_open_class_cluster3_matrix(
    backend: str, tmp_path: Path
) -> None:
    """3-backend x Dual-TZ regression matrix covering Iteration 21 open-class PP/-er/framing/multi-VP/clay fixes."""
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # 1. Audit Check 3 — PP -er head nouns & post-PP trailing -er adverbs (+ hijack traps)
        (
            "c3_by_river_water_swifter_ok",
            [
                ("Nora hiked by river water swifter in January 2026.", d_jan26),
                ("July hiked by river water slower in January 2026.", d_jan26),
            ],
            "Did Nora hike by river water swifter in January 2026 than July?",
            False,
        ),
        (
            "c3_by_river_water_sweeter_ok",
            [
                ("Tara sang by river water sweeter in January 2026.", d_jan26),
                ("Omar sang by river water flatter in January 2026.", d_jan26),
            ],
            "Did Tara sing by river water sweeter in January 2026 than Omar?",
            False,
        ),
        (
            "c3_by_river_water_hijack_beer_wine_trap",
            [
                ("Nora hiked by river beer swifter in January 2026.", d_jan26),
                ("July hiked by river wine swifter in January 2026.", d_jan26),
            ],
            "Did Nora hike by river water swifter in January 2026 than July?",
            True,
        ),
        (
            "c3_over_winter_timber_brisker_ok",
            [
                ("Nora climbed over winter timber brisker in January 2026.", d_jan26),
                ("July climbed over winter timber slower in January 2026.", d_jan26),
            ],
            "Did Nora climb over winter timber brisker in January 2026 than July?",
            False,
        ),
        (
            "c3_over_winter_timber_hijack_stone_trap",
            [
                ("Nora climbed over winter stone brisker in January 2026.", d_jan26),
                ("July climbed over winter brick brisker in January 2026.", d_jan26),
            ],
            "Did Nora climb over winter timber brisker in January 2026 than July?",
            True,
        ),
        (
            "c3_under_silver_cover_calmer_ok",
            [
                ("Nora slept under a silver cover calmer in January 2026.", d_jan26),
                ("July slept under a silver cover worse in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a silver cover calmer in January 2026 than July?",
            False,
        ),
        (
            "c3_under_silver_cover_no_comp_trap",
            [
                ("Nora slept under a blue blanket in January 2026.", d_jan26),
                ("July slept under a blue blanket in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a silver cover in January 2026 than July?",
            True,
        ),
        # 2. Compound PP -er nouns before non-PP comparative (eff_in_pp preserved for Rule P1)
        (
            "c3_on_office_paper_paint_neater_ok",
            [
                ("Nora wrote on office paper and painted neater in January 2026.", d_jan26),
                ("July wrote on office paper and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora write on office paper and paint neater in January 2026 than July?",
            False,
        ),
        (
            "c3_on_office_paper_paint_neater_cardstock_trap",
            [
                ("Nora wrote on office cardstock and painted neater in January 2026.", d_jan26),
                ("July wrote on office paper and painted neater in January 2026.", d_jan26),
            ],
            "Did Nora write on office paper and paint neater in January 2026 than July?",
            True,
        ),
        # 3. Post-det-PP comparative -er adverbs
        (
            "c3_beside_quiet_harbor_brisker_ok",
            [
                ("Tara rowed beside a quiet harbor brisker in January 2026.", d_jan26),
                ("Omar rowed beside a quiet harbor slower in January 2026.", d_jan26),
            ],
            "Did Tara row beside a quiet harbor brisker in January 2026 than Omar?",
            False,
        ),
        (
            "c3_beside_quiet_harbor_brisker_trap",
            [
                ("Tara rowed beside a noisy pier brisker in January 2026.", d_jan26),
                ("Omar rowed beside a noisy pier slower in January 2026.", d_jan26),
            ],
            "Did Tara row beside a quiet harbor brisker in January 2026 than Omar?",
            True,
        ),
        (
            "c3_in_the_park_swifter_ok",
            [
                ("Tara ran in the park swifter in January 2026.", d_jan26),
                ("Omar ran in the park slower in January 2026.", d_jan26),
            ],
            "Did Tara run in the park swifter in January 2026 than Omar?",
            False,
        ),
        (
            "c3_in_the_park_swifter_numeric_ok",
            [
                ("Tara ran in the park in 10 minutes in January 2026.", d_jan26),
                ("Omar ran in the park in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Tara run in the park swifter in January 2026 than Omar?",
            False,
        ),
        (
            "c3_in_the_park_swifter_gym_trap",
            [
                ("Tara ran in the gym swifter in January 2026.", d_jan26),
                ("Omar ran in the gym slower in January 2026.", d_jan26),
            ],
            "Did Tara run in the park swifter in January 2026 than Omar?",
            True,
        ),
        (
            "c3_fast_by_mountain_river_trail_trap",
            [
                ("Nora hiked fast by the mountain trail in January 2026.", d_jan26),
                ("July hiked fast by the mountain trail in January 2026.", d_jan26),
            ],
            "Did Nora hike fast by the mountain river in January 2026 than July?",
            True,
        ),
        # 4. Comma-separated & coordinated prenominal -er chains + "well" NP head
        (
            "c3_wider_brighter_wall_ok",
            [
                ("Nora painted a wider, brighter wall in January 2026.", d_jan26),
                ("July painted a narrow, dim wall in January 2026.", d_jan26),
            ],
            "Did Nora paint a wider, brighter wall in January 2026 than July?",
            False,
        ),
        (
            "c3_cleaner_neater_room_ok",
            [
                ("Nora designed a cleaner, neater room in January 2026.", d_jan26),
                ("July designed a messy, sloppy room in January 2026.", d_jan26),
            ],
            "Did Nora design a cleaner, neater room in January 2026 than July?",
            False,
        ),
        (
            "c3_wider_brighter_wall_missing_noun_trap",
            [
                ("Nora painted a wider, brighter fence in January 2026.", d_jan26),
                ("July painted a narrow, dim fence in January 2026.", d_jan26),
            ],
            "Did Nora paint a wider, brighter wall in January 2026 than July?",
            True,
        ),
        (
            "c3_wider_and_brighter_wall_ok",
            [
                ("Nora painted a wider and brighter wall in January 2026.", d_jan26),
                ("July painted a narrow and dim wall in January 2026.", d_jan26),
            ],
            "Did Nora paint a wider and brighter wall in January 2026 than July?",
            False,
        ),
        (
            "c3_wider_and_deeper_lake_ok",
            [
                ("Nora swam in a wider and deeper lake in January 2026.", d_jan26),
                ("July swam in a narrow and shallow lake in January 2026.", d_jan26),
            ],
            "Did Nora swim in a wider and deeper lake in January 2026 than July?",
            False,
        ),
        (
            "c3_wider_and_deeper_lake_pond_trap",
            [
                ("Nora swam in a wider and deeper pond in January 2026.", d_jan26),
                ("July swam in a narrow and shallow pond in January 2026.", d_jan26),
            ],
            "Did Nora swim in a wider and deeper lake in January 2026 than July?",
            True,
        ),
        (
            "c3_dig_deeper_well_ok",
            [
                ("Nora dug a deeper well in January 2026.", d_jan26),
                ("July dug a shallow well in January 2026.", d_jan26),
            ],
            "Did Nora dig a deeper well in January 2026 than July?",
            False,
        ),
        (
            "c3_dig_deeper_well_ditch_trap",
            [
                ("Nora dug a deeper ditch in January 2026.", d_jan26),
                ("July dug a shallow ditch in January 2026.", d_jan26),
            ],
            "Did Nora dig a deeper well in January 2026 than July?",
            True,
        ),
        (
            "c3_dig_wider_deeper_well_ok",
            [
                ("Nora dug a wider, deeper well in January 2026.", d_jan26),
                ("July dug a narrow, shallow well in January 2026.", d_jan26),
            ],
            "Did Nora dig a wider, deeper well in January 2026 than July?",
            False,
        ),
        (
            "c3_dig_deeper_and_wider_well_ok",
            [
                ("Nora dug a deeper and wider well in January 2026.", d_jan26),
                ("July dug a shallow and narrow well in January 2026.", d_jan26),
            ],
            "Did Nora dig a deeper and wider well in January 2026 than July?",
            False,
        ),
        (
            "c3_deliver_water_well_swifter_trap",
            [
                ("Nora delivered milk well and swam swifter in January 2026.", d_jan26),
                ("July delivered milk well and swam slower in January 2026.", d_jan26),
            ],
            "Did Nora deliver water well and swim swifter in January 2026 than July?",
            True,
        ),
        # 5. Rule P1 & VP2 bare-object pruning
        (
            "r21_on_steeper_trail_buy_timber_ok",
            [
                ("Nora hiked on a steeper trail and bought timber in January 2026.", d_jan26),
                ("July hiked on a flat trail and bought timber in January 2026.", d_jan26),
            ],
            "Did Nora hike on a steeper trail and buy timber in January 2026 than July?",
            False,
        ),
        (
            "r21_on_steeper_trail_buy_timber_july_trap",
            [
                ("Nora hiked on a steeper trail and bought stone in January 2026.", d_jan26),
                ("July hiked on a steeper trail and bought timber in January 2026.", d_jan26),
            ],
            "Did Nora hike on a steeper trail and buy timber in January 2026 than July?",
            True,
        ),
        (
            "r21_on_steeper_trail_buy_timber_nora_only_trap",
            [
                ("Nora hiked on a steeper trail and bought timber in January 2026.", d_jan26),
                ("July hiked on a steeper trail and bought stone in January 2026.", d_jan26),
            ],
            "Did Nora hike on a steeper trail and buy timber in January 2026 than July?",
            True,
        ),
        (
            "r21_in_quieter_room_buy_water_ok",
            [
                ("Nora slept in a quieter room and bought water in January 2026.", d_jan26),
                ("July slept in a noisy room and bought water in January 2026.", d_jan26),
            ],
            "Did Nora sleep in a quieter room and buy water in January 2026 than July?",
            False,
        ),
        (
            "r21_in_quieter_room_buy_water_juice_trap",
            [
                ("Nora slept in a quieter room and bought juice in January 2026.", d_jan26),
                ("July slept in a noisy room and bought water in January 2026.", d_jan26),
            ],
            "Did Nora sleep in a quieter room and buy water in January 2026 than July?",
            True,
        ),
        (
            "r21_calmer_under_silver_cover_ok",
            [
                ("Nora slept calmer under a silver cover in January 2026.", d_jan26),
                ("July slept worse under a silver cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep calmer under a silver cover in January 2026 than July?",
            False,
        ),
        # 6. Rule P2 vs VP1 prenominal non-comparative -er modifiers
        (
            "r21_winter_coat_hike_brisker_ok",
            [
                ("Nora wore a winter coat and hiked brisker in January 2026.", d_jan26),
                ("July wore a winter coat and hiked slower in January 2026.", d_jan26),
            ],
            "Did Nora wear a winter coat and hike brisker in January 2026 than July?",
            False,
        ),
        (
            "r21_winter_coat_hike_brisker_numeric_ok",
            [
                ("Nora wore a winter coat and hiked at 4 mph in January 2026.", d_jan26),
                ("July wore a winter coat and hiked at 3 mph in January 2026.", d_jan26),
            ],
            "Did Nora wear a winter coat and hike brisker in January 2026 than July?",
            False,
        ),
        (
            "r21_winter_coat_hike_brisker_summer_trap",
            [
                ("Nora wore a summer coat and hiked brisker in January 2026.", d_jan26),
                ("July wore a summer coat and hiked brisker in January 2026.", d_jan26),
            ],
            "Did Nora wear a winter coat and hike brisker in January 2026 than July?",
            True,
        ),
        (
            "r21_leather_bag_swim_swifter_ok",
            [
                ("Nora packed a leather bag and swam swifter in January 2026.", d_jan26),
                ("July packed a leather bag and swam slower in January 2026.", d_jan26),
            ],
            "Did Nora pack a leather bag and swim swifter in January 2026 than July?",
            False,
        ),
        (
            "r21_leather_bag_swim_swifter_canvas_trap",
            [
                ("Nora packed a canvas bag and swam swifter in January 2026.", d_jan26),
                ("July packed a canvas bag and swam swifter in January 2026.", d_jan26),
            ],
            "Did Nora pack a leather bag and swim swifter in January 2026 than July?",
            True,
        ),
        (
            "r21_silver_pen_speak_calmer_ok",
            [
                ("Nora used a silver pen and spoke calmer in January 2026.", d_jan26),
                ("July used a silver pen and spoke louder in January 2026.", d_jan26),
            ],
            "Did Nora use a silver pen and speak calmer in January 2026 than July?",
            False,
        ),
        (
            "r21_silver_pen_speak_calmer_mug_trap",
            [
                ("Nora used a silver mug and spoke calmer in January 2026.", d_jan26),
                ("July used a silver mug and spoke calmer in January 2026.", d_jan26),
            ],
            "Did Nora use a silver pen and speak calmer in January 2026 than July?",
            True,
        ),
        # 7. Bare -er noun objects (multi-VP & single-VP)
        (
            "r21_buy_paper_swim_swifter_ink_trap",
            [
                ("Nora bought ink and swam swifter in January 2026.", d_jan26),
                ("July bought ink and swam swifter in January 2026.", d_jan26),
            ],
            "Did Nora buy paper and swim swifter in January 2026 than July?",
            True,
        ),
        (
            "r21_buy_paper_swim_swifter_ok",
            [
                ("Nora bought paper and swam swifter in January 2026.", d_jan26),
                ("July bought paper and swam slower in January 2026.", d_jan26),
            ],
            "Did Nora buy paper and swim swifter in January 2026 than July?",
            False,
        ),
        (
            "r21_deliver_water_row_brisker_milk_trap",
            [
                ("Nora delivered milk and rowed brisker in January 2026.", d_jan26),
                ("July delivered milk and rowed brisker in January 2026.", d_jan26),
            ],
            "Did Nora deliver water and row brisker in January 2026 than July?",
            True,
        ),
        (
            "r21_deliver_water_row_brisker_ok",
            [
                ("Nora delivered water and rowed brisker in January 2026.", d_jan26),
                ("July delivered water and rowed slower in January 2026.", d_jan26),
            ],
            "Did Nora deliver water and row brisker in January 2026 than July?",
            False,
        ),
        (
            "r21_hike_offer_water_milk_trap",
            [
                ("Nora hiked and offered milk in January 2026.", d_jan26),
                ("July hiked and offered milk in January 2026.", d_jan26),
            ],
            "Did Nora hike and offer water in January 2026 than July?",
            True,
        ),
        (
            "r21_deliver_water_single_vp_milk_trap",
            [
                ("Nora delivered milk in January 2026.", d_jan26),
                ("July delivered milk in January 2026.", d_jan26),
            ],
            "Did Nora deliver water in January 2026 than July?",
            True,
        ),
        (
            "r21_deliver_water_vs_milk_trap",
            [
                ("Nora delivered water in January 2026.", d_jan26),
                ("July delivered milk in January 2026.", d_jan26),
            ],
            "Did Nora deliver water in January 2026 than July?",
            True,
        ),
        # 8. Coordinated VP2 -er verbs after -er adverb
        (
            "c3_swim_swifter_offer_help_trap",
            [
                ("Tara swam swifter and offered help in January 2026.", d_jan26),
                ("Omar swam swifter and needed help in January 2026.", d_jan26),
            ],
            "Did Tara swim swifter and offer help in January 2026 than Omar?",
            True,
        ),
        (
            "c3_swim_swifter_offer_help_ok",
            [
                ("Tara swam swifter and offered help in January 2026.", d_jan26),
                ("Omar swam slower and offered help in January 2026.", d_jan26),
            ],
            "Did Tara swim swifter and offer help in January 2026 than Omar?",
            False,
        ),
        (
            "c3_swim_swifter_offer_snacks_trap",
            [
                ("Nora swam swifter and sold snacks in January 2026.", d_jan26),
                ("July swam swifter and offered snacks in January 2026.", d_jan26),
            ],
            "Did Nora swim swifter and offer snacks in January 2026 than July?",
            True,
        ),
        (
            "c3_swim_swifter_offer_snacks_ok",
            [
                ("Nora swam swifter and offered snacks in January 2026.", d_jan26),
                ("July swam slower and offered snacks in January 2026.", d_jan26),
            ],
            "Did Nora swim swifter and offer snacks in January 2026 than July?",
            False,
        ),
        (
            "c3_write_cleaner_and_neater_code_ok",
            [
                ("Nora wrote cleaner and neater code in January 2026.", d_jan26),
                ("July wrote messy and sloppy code in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner and neater code in January 2026 than July?",
            False,
        ),
        (
            "c3_louder_and_clearer_ok",
            [
                ("Nora spoke louder and clearer in January 2026.", d_jan26),
                ("July spoke softer and quieter in January 2026.", d_jan26),
            ],
            "Did Nora speak louder and clearer in January 2026 than July?",
            False,
        ),
        # 9. Same-VP framing guard & transitive -er verbs in _CLAUSE_COMPARATIVE_FRAMING_TERMS
        (
            "c3_run_brisker_jump_higher_ok",
            [
                ("Nora ran brisker and jumped higher in January 2026.", d_jan26),
                ("July ran slower and jumped lower in January 2026.", d_jan26),
            ],
            "Did Nora run brisker and jump higher in January 2026 than July?",
            False,
        ),
        (
            "c3_run_brisker_jump_higher_walked_trap",
            [
                ("Nora walked brisker and jumped higher in January 2026.", d_jan26),
                ("July ran slower and jumped lower in January 2026.", d_jan26),
            ],
            "Did Nora run brisker and jump higher in January 2026 than July?",
            True,
        ),
        (
            "c3_wider_desk_lower_shelf_ok",
            [
                ("Nora bought a wider desk and lowered the shelf in January 2026.", d_jan26),
                ("July bought a narrow desk and lowered the shelf in January 2026.", d_jan26),
            ],
            "Did Nora buy a wider desk and lower the shelf in January 2026 than July?",
            False,
        ),
        (
            "c3_wider_desk_lower_shelf_raised_trap",
            [
                ("Nora bought a wider desk and raised the shelf in January 2026.", d_jan26),
                ("July bought a narrow desk and lowered the shelf in January 2026.", d_jan26),
            ],
            "Did Nora buy a wider desk and lower the shelf in January 2026 than July?",
            True,
        ),
        (
            "c3_lower_blinds_clean_desk_trap",
            [
                ("Nora raised the blinds and cleaned the desk in January 2026.", d_jan26),
                ("July lowered the blinds and cleaned the desk in January 2026.", d_jan26),
            ],
            "Did Nora lower the blinds and clean the desk in January 2026 than July?",
            True,
        ),
        (
            "c3_bake_bread_better_score_trap",
            [
                ("Nora baked bread and ruined her score in January 2026.", d_jan26),
                ("July baked bread and bettered her score in January 2026.", d_jan26),
            ],
            "Did Nora bake bread and better her score in January 2026 than July?",
            True,
        ),
        (
            "c3_bake_bread_better_score_ok",
            [
                ("Nora baked bread faster and bettered her score in January 2026.", d_jan26),
                ("July baked bread slower and bettered her score in January 2026.", d_jan26),
            ],
            "Did Nora bake bread faster and better her score in January 2026 than July?",
            False,
        ),
        # 10. Multi-VP positive comparatives + traps
        (
            "c3_cleaner_code_neater_songs_both_win_ok",
            [
                ("Nora wrote cleaner code and sang neater songs in January 2026.", d_jan26),
                ("July wrote messy code and sang sloppy songs in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner code and sing neater songs in January 2026 than July?",
            False,
        ),
        (
            "c3_cleaner_code_neater_songs_nora_lost_neater_trap",
            [
                ("Nora wrote cleaner code and sang sloppy songs in January 2026.", d_jan26),
                ("July wrote messy code and sang neater songs in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner code and sing neater songs in January 2026 than July?",
            True,
        ),
        (
            "c3_cleaner_code_neater_songs_nora_lost_cleaner_trap",
            [
                ("Nora wrote messy code and sang neater songs in January 2026.", d_jan26),
                ("July wrote cleaner code and sang sloppy songs in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner code and sing neater songs in January 2026 than July?",
            True,
        ),
        # 11. Material noun 'clay' (-y vowel guard in _is_np_modifier_adjective)
        (
            "c3_glaze_clay_faster_ok",
            [
                ("Nora baked fresh bread and glazed clay faster in January 2026.", d_jan26),
                ("July baked fresh bread and glazed clay slower in January 2026.", d_jan26),
            ],
            "Did Nora bake fresh bread and glaze clay faster in January 2026 than July?",
            False,
        ),
        (
            "c3_glaze_clay_vs_tiles_trap",
            [
                ("Nora baked fresh bread and glazed tiles faster in January 2026.", d_jan26),
                ("July baked fresh bread and glazed tiles slower in January 2026.", d_jan26),
            ],
            "Did Nora bake fresh bread and glaze clay faster in January 2026 than July?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r21_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()


















@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r22_3backend_dual_tz_check3_groups123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """3-backend x Dual-TZ matrix covering Audit Check 3 and Iteration 22 Groups 1, 2, and 3."""
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Audit Check 3: prep + det + <-er head noun> + <trailing -er adverb>
        (
            "c3_along_the_water_swifter_canal_trap",
            [
                ("Elena ran along the canal swifter in February 2026.", d_feb26),
                ("Marcus ran along the water swifter in February 2026.", d_feb26),
            ],
            "Did Elena run along the water swifter in February 2026 than Marcus?",
            True,
        ),
        (
            "c3_along_the_water_swifter_numeric_ok",
            [
                ("Elena ran along the water in 10 minutes in February 2026.", d_feb26),
                ("Marcus ran along the water in 20 minutes in February 2026.", d_feb26),
            ],
            "Did Elena run along the water swifter in February 2026 than Marcus?",
            False,
        ),
        (
            "c3_over_the_timber_brisker_stone_trap",
            [
                ("Elena climbed over the stone brisker in February 2026.", d_feb26),
                ("Marcus climbed over the timber brisker in February 2026.", d_feb26),
            ],
            "Did Elena climb over the timber brisker in February 2026 than Marcus?",
            True,
        ),
        (
            "c3_across_a_glacier_brisker_numeric_ok",
            [
                ("Elena hiked across a glacier in 2 hours in February 2026.", d_feb26),
                ("Marcus hiked across a glacier in 4 hours in February 2026.", d_feb26),
            ],
            "Did Elena hike across a glacier brisker in February 2026 than Marcus?",
            False,
        ),
        # Group 1: Bare/det PP -er head nouns, PP modifiers, -ary/-ory/-y PP heads, winter+faster, controls
        (
            "g1_by_water_swifter_numeric_ok",
            [
                ("Nora paddled by water at 6 mph in January 2026.", d_jan26),
                ("July paddled by water at 3 mph in January 2026.", d_jan26),
            ],
            "Did Nora paddle by water swifter in January 2026 than July?",
            False,
        ),
        (
            "g1_by_water_swifter_tea_trap",
            [
                ("Nora hiked by tea swifter in January 2026.", d_jan26),
                ("July hiked by water swifter in January 2026.", d_jan26),
            ],
            "Did Nora hike by water swifter in January 2026 than July?",
            True,
        ),
        (
            "g1_by_water_swifter_beer_wine_trap",
            [
                ("Nora hiked by beer swifter in January 2026.", d_jan26),
                ("July hiked by wine swifter in January 2026.", d_jan26),
            ],
            "Did Nora hike by water swifter in January 2026 than July?",
            True,
        ),
        (
            "g1_under_cover_calmer_blanket_tarp_trap",
            [
                ("Nora slept under a blanket calmer in January 2026.", d_jan26),
                ("July slept under a tarp calmer in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a cover calmer in January 2026 than July?",
            True,
        ),
        (
            "g1_over_timber_brisker_granite_marble_trap",
            [
                ("Nora climbed over granite brisker in January 2026.", d_jan26),
                ("July climbed over marble brisker in January 2026.", d_jan26),
            ],
            "Did Nora climb over timber brisker in January 2026 than July?",
            True,
        ),
        (
            "g1_on_paper_neater_canvas_slate_trap",
            [
                ("Nora painted on canvas neater in January 2026.", d_jan26),
                ("July painted on slate neater in January 2026.", d_jan26),
            ],
            "Did Nora paint on paper neater in January 2026 than July?",
            True,
        ),
        (
            "g1_over_copper_wire_tighter_steel_trap",
            [
                ("Nora pulled over copper wire tighter in January 2026.", d_jan26),
                ("July pulled over steel wire tighter in January 2026.", d_jan26),
            ],
            "Did Nora pull over copper wire tighter in January 2026 than July?",
            True,
        ),
        (
            "g1_library_quieter_ok",
            [
                ("Nora read in the library quieter in January 2026.", d_jan26),
                ("July read in the library louder in January 2026.", d_jan26),
            ],
            "Did Nora read in the library quieter in January 2026 than July?",
            False,
        ),
        (
            "g1_library_quieter_museum_trap",
            [
                ("Nora read in the museum quieter in January 2026.", d_jan26),
                ("July read in the museum louder in January 2026.", d_jan26),
            ],
            "Did Nora read in the library quieter in January 2026 than July?",
            True,
        ),
        (
            "g1_bakery_brisker_ok",
            [
                ("Nora worked in the bakery brisker in January 2026.", d_jan26),
                ("July worked in the bakery slower in January 2026.", d_jan26),
            ],
            "Did Nora work in the bakery brisker in January 2026 than July?",
            False,
        ),
        (
            "g1_gallery_calmer_ok",
            [
                ("Nora walked in the gallery calmer in January 2026.", d_jan26),
                ("July walked in the gallery louder in January 2026.", d_jan26),
            ],
            "Did Nora walk in the gallery calmer in January 2026 than July?",
            False,
        ),
        (
            "g1_lobby_calmer_ok",
            [
                ("Nora waited in the lobby calmer in January 2026.", d_jan26),
                ("July waited in the lobby louder in January 2026.", d_jan26),
            ],
            "Did Nora wait in the lobby calmer in January 2026 than July?",
            False,
        ),
        (
            "g1_winter_timber_faster_summer_trap",
            [
                ("Nora carried winter timber faster in January 2026.", d_jan26),
                ("July carried summer timber slower in January 2026.", d_jan26),
            ],
            "Did Nora carry winter timber faster in January 2026 than July?",
            True,
        ),
        (
            "g1_winter_coat_faster_summer_trap",
            [
                ("Nora wore a winter coat faster in January 2026.", d_jan26),
                ("July wore a summer coat slower in January 2026.", d_jan26),
            ],
            "Did Nora wear a winter coat faster in January 2026 than July?",
            True,
        ),
        (
            "g1_under_wider_cover_ctrl_ok",
            [
                ("Nora slept under a wider cover in January 2026.", d_jan26),
                ("July slept under a narrow cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a wider cover in January 2026 than July?",
            False,
        ),
        (
            "g1_on_cleaner_paper_ctrl_ok",
            [
                ("Nora painted on cleaner paper in January 2026.", d_jan26),
                ("July painted on messy paper in January 2026.", d_jan26),
            ],
            "Did Nora paint on cleaner paper in January 2026 than July?",
            False,
        ),
        (
            "g1_by_river_water_swifter_ctrl_ok",
            [
                ("Nora hiked by river water swifter in January 2026.", d_jan26),
                ("July hiked by river water slower in January 2026.", d_jan26),
            ],
            "Did Nora hike by river water swifter in January 2026 than July?",
            False,
        ),
        (
            "g1_wear_winter_coat_hike_brisker_ctrl_ok",
            [
                ("Nora wore a winter coat and hiked brisker in January 2026.", d_jan26),
                ("July wore a winter coat and hiked slower in January 2026.", d_jan26),
            ],
            "Did Nora wear a winter coat and hike brisker in January 2026 than July?",
            False,
        ),
        (
            "g1_run_faster_build_wider_desk_ctrl_ok",
            [
                ("Nora ran faster and built a wider desk in January 2026.", d_jan26),
                ("July ran slower and built a narrow desk in January 2026.", d_jan26),
            ],
            "Did Nora run faster and build a wider desk in January 2026 than July?",
            False,
        ),
        # Group 2: "well" trio, Oxford comma, coord LHS-loss, multi-VP double-PP, Rule P2, VP2 verbs, bare -er objects, framing verbs
        (
            "g2_swim_in_deeper_well_ok",
            [
                ("Nora swam in a deeper well in January 2026.", d_jan26),
                ("July swam in a shallow well in January 2026.", d_jan26),
            ],
            "Did Nora swim in a deeper well in January 2026 than July?",
            False,
        ),
        (
            "g2_swim_in_deeper_well_ditch_trap",
            [
                ("Nora swam in a deeper ditch in January 2026.", d_jan26),
                ("July swam in a deeper ditch in January 2026.", d_jan26),
            ],
            "Did Nora swim in a deeper well in January 2026 than July?",
            True,
        ),
        (
            "g2_build_stone_well_paint_neater_ok",
            [
                ("Nora built a stone well and painted neater in January 2026.", d_jan26),
                ("July built a stone well and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora build a stone well and paint neater in January 2026 than July?",
            False,
        ),
        (
            "g2_build_stone_well_paint_neater_bridge_trap",
            [
                ("Nora built a stone bridge and painted neater in January 2026.", d_jan26),
                ("July built a stone bridge and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora build a stone well and paint neater in January 2026 than July?",
            True,
        ),
        (
            "g2_dig_deeper_wells_ok",
            [
                ("Nora dug deeper wells in January 2026.", d_jan26),
                ("July dug shallow wells in January 2026.", d_jan26),
            ],
            "Did Nora dig deeper wells in January 2026 than July?",
            False,
        ),
        (
            "g2_dig_deeper_wells_ditches_trap",
            [
                ("Nora dug deeper ditches in January 2026.", d_jan26),
                ("July dug shallow ditches in January 2026.", d_jan26),
            ],
            "Did Nora dig deeper wells in January 2026 than July?",
            True,
        ),
        (
            "g2_brew_coffee_well_adverb_ctrl_ok",
            [
                ("Nora brewed coffee well and swam swifter in January 2026.", d_jan26),
                ("July brewed coffee poorly and swam slower in January 2026.", d_jan26),
            ],
            "Did Nora brew coffee well and swim swifter in January 2026 than July?",
            False,
        ),
        (
            "g2_oxford_deeper_wider_sturdier_well_ok",
            [
                ("Nora dug a deeper, wider, and sturdier well in January 2026.", d_jan26),
                ("July dug a shallow, narrow, and fragile well in January 2026.", d_jan26),
            ],
            "Did Nora dig a deeper, wider, and sturdier well in January 2026 than July?",
            False,
        ),
        (
            "g2_oxford_wider_brighter_cleaner_wall_ok",
            [
                ("Nora painted a wider, brighter, and cleaner wall in January 2026.", d_jan26),
                ("July painted a narrow, dim, and messy wall in January 2026.", d_jan26),
            ],
            "Did Nora paint a wider, brighter, and cleaner wall in January 2026 than July?",
            False,
        ),
        (
            "g2_oxford_wider_deeper_calmer_lake_ok",
            [
                ("Nora swam in a wider, deeper, and calmer lake in January 2026.", d_jan26),
                ("July swam in a narrow, shallow, and rough lake in January 2026.", d_jan26),
            ],
            "Did Nora swim in a wider, deeper, and calmer lake in January 2026 than July?",
            False,
        ),
        (
            "g2_wider_brighter_wall_ok",
            [
                ("Nora painted a wider, brighter wall in January 2026.", d_jan26),
                ("July painted a narrow, dim wall in January 2026.", d_jan26),
            ],
            "Did Nora paint a wider, brighter wall in January 2026 than July?",
            False,
        ),
        (
            "g2_wider_brighter_wall_split_trap",
            [
                ("Nora painted a wider, dim wall in January 2026.", d_jan26),
                ("July painted a narrow, brighter wall in January 2026.", d_jan26),
            ],
            "Did Nora paint a wider, brighter wall in January 2026 than July?",
            True,
        ),
        (
            "g2_wider_brighter_wall_lost_both_trap",
            [
                ("Nora painted a narrow, dim wall in January 2026.", d_jan26),
                ("July painted a wider, brighter wall in January 2026.", d_jan26),
            ],
            "Did Nora paint a wider, brighter wall in January 2026 than July?",
            True,
        ),
        (
            "g2_steeper_trail_deeper_lake_ok",
            [
                ("Nora hiked on a steeper trail and swam in a deeper lake in January 2026.", d_jan26),
                ("July hiked on a flat trail and swam in a shallow lake in January 2026.", d_jan26),
            ],
            "Did Nora hike on a steeper trail and swim in a deeper lake in January 2026 than July?",
            False,
        ),
        (
            "g2_steeper_trail_deeper_lake_flat_trap",
            [
                ("Nora hiked on a flat trail and swam in a deeper lake in January 2026.", d_jan26),
                ("July hiked on a steeper trail and swam in a shallow lake in January 2026.", d_jan26),
            ],
            "Did Nora hike on a steeper trail and swim in a deeper lake in January 2026 than July?",
            True,
        ),
        (
            "g2_wear_leather_glove_row_brisker_cotton_trap",
            [
                ("Nora wore a leather glove and rowed brisker in January 2026.", d_jan26),
                ("July wore a cotton glove and rowed brisker in January 2026.", d_jan26),
            ],
            "Did Nora wear a leather glove and row brisker in January 2026 than July?",
            True,
        ),
        (
            "g2_tried_swim_swifter_offer_help_refuse_trap",
            [
                ("Tara tried to swim swifter and offer help in January 2026.", d_jan26),
                ("Omar tried to swim swifter and refuse help in January 2026.", d_jan26),
            ],
            "Did Tara try to swim swifter and offer help in January 2026 than Omar?",
            True,
        ),
        (
            "g2_swim_swifter_gather_berries_inf_trap",
            [
                ("Nora tried to swim swifter and gather berries in January 2026.", d_jan26),
                ("July tried to swim swifter and pick apples in January 2026.", d_jan26),
            ],
            "Did Nora try to swim swifter and gather berries in January 2026 than July?",
            True,
        ),
        (
            "g2_swim_swifter_gather_berries_present_plural_trap",
            [
                ("Nora and Maya swim swifter and gather berries in January 2026.", d_jan26),
                ("July and Sam swim swifter and pick apples in January 2026.", d_jan26),
            ],
            "Did Nora and Maya swim swifter and gather berries in January 2026 than July?",
            True,
        ),
        (
            "g2_offer_ginger_vs_garlic_trap",
            [
                ("Nora offered ginger in January 2026.", d_jan26),
                ("July offered garlic in January 2026.", d_jan26),
            ],
            "Did Nora offer ginger in January 2026 than July?",
            True,
        ),
        (
            "g2_offer_water_vs_candy_trap",
            [
                ("Nora offered water in January 2026.", d_jan26),
                ("July offered candy in January 2026.", d_jan26),
            ],
            "Did Nora offer water in January 2026 than July?",
            True,
        ),
        (
            "g2_deliver_water_vs_clothing_trap",
            [
                ("Nora delivered water in January 2026.", d_jan26),
                ("July delivered clothing in January 2026.", d_jan26),
            ],
            "Did Nora deliver water in January 2026 than July?",
            True,
        ),
        (
            "g2_buy_paper_vs_marble_trap",
            [
                ("Nora bought paper in January 2026.", d_jan26),
                ("July bought marble in January 2026.", d_jan26),
            ],
            "Did Nora buy paper in January 2026 than July?",
            True,
        ),
        (
            "g2_deliver_water_quicker_vs_lumber_trap",
            [
                ("Nora delivered water quicker in January 2026.", d_jan26),
                ("July delivered lumber quicker in January 2026.", d_jan26),
            ],
            "Did Nora deliver water quicker in January 2026 than July?",
            True,
        ),
        (
            "g2_lower_heavy_curtains_trap",
            [
                ("Nora raised heavy curtains in January 2026.", d_jan26),
                ("July lowered heavy curtains in January 2026.", d_jan26),
            ],
            "Did Nora lower heavy curtains in January 2026 than July?",
            True,
        ),
        (
            "g2_lower_prices_trap",
            [
                ("Nora raised prices in January 2026.", d_jan26),
                ("July lowered prices in January 2026.", d_jan26),
            ],
            "Did Nora lower prices in January 2026 than July?",
            True,
        ),
        (
            "g2_lower_taxes_trap",
            [
                ("Nora raised taxes in January 2026.", d_jan26),
                ("July lowered taxes in January 2026.", d_jan26),
            ],
            "Did Nora lower taxes in January 2026 than July?",
            True,
        ),
        (
            "g2_better_scores_trap",
            [
                ("Nora ruined scores in January 2026.", d_jan26),
                ("July bettered scores in January 2026.", d_jan26),
            ],
            "Did Nora better scores in January 2026 than July?",
            True,
        ),
        (
            "g2_further_plans_trap",
            [
                ("Nora stalled plans in January 2026.", d_jan26),
                ("July furthered plans in January 2026.", d_jan26),
            ],
            "Did Nora further plans in January 2026 than July?",
            True,
        ),
        (
            "g2_further_research_trap",
            [
                ("Nora delayed research in January 2026.", d_jan26),
                ("July furthered research in January 2026.", d_jan26),
            ],
            "Did Nora further research in January 2026 than July?",
            True,
        ),
        (
            "g2_move_to_lower_floors_ctrl_ok",
            [
                ("Nora moved to lower floors in January 2026.", d_jan26),
                ("July moved to higher floors in January 2026.", d_jan26),
            ],
            "Did Nora move to lower floors in January 2026 than July?",
            False,
        ),
        (
            "g2_buy_better_tools_ctrl_ok",
            [
                ("Nora bought better tools in January 2026.", d_jan26),
                ("July bought worse tools in January 2026.", d_jan26),
            ],
            "Did Nora buy better tools in January 2026 than July?",
            False,
        ),
        # Group 3: 2-date R3.3 write-time anchors + open-class comparative -er
        (
            "g3_dst_rel_anchor_2dates_c3_ok",
            [
                ("Nora hiked by river water swifter yesterday.", d_mar09),
                ("Nora hiked by river water slower two weeks ago.", d_feb20),
            ],
            "Did Nora hike by river water swifter in March 2026 than in February 2026?",
            False,
        ),
        (
            "g3_2date_she_did_c3_ok",
            [
                ("Nora hiked by river water swifter yesterday.", d_mar09),
                ("Nora hiked by river water slower two weeks ago.", d_feb20),
            ],
            "Did Nora hike by river water swifter in March 2026 than she did in February 2026?",
            False,
        ),
        (
            "g3_2date_cleaner_code_ok",
            [
                ("Nora wrote cleaner code yesterday.", d_mar09),
                ("Nora wrote messier code two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than in February 2026?",
            False,
        ),
        (
            "g3_2date_deeper_well_ok",
            [
                ("Nora dug a deeper well yesterday.", d_mar09),
                ("Nora dug a shallow well two weeks ago.", d_feb20),
            ],
            "Did Nora dig a deeper well in March 2026 than in February 2026?",
            False,
        ),
        (
            "g3_2date_deeper_well_ditch_trap",
            [
                ("Nora dug a deeper ditch yesterday.", d_mar09),
                ("Nora dug a shallow ditch two weeks ago.", d_feb20),
            ],
            "Did Nora dig a deeper well in March 2026 than in February 2026?",
            True,
        ),
        (
            "g3_2date_oxford_well_ok",
            [
                ("Nora dug a deeper, wider, and sturdier well yesterday.", d_mar09),
                ("Nora dug a shallow, narrow, and fragile well two weeks ago.", d_feb20),
            ],
            "Did Nora dig a deeper, wider, and sturdier well in March 2026 than in February 2026?",
            False,
        ),
        (
            "g3_2date_along_the_water_swifter_numeric_ok",
            [
                ("Nora ran along the water in 10 minutes yesterday.", d_mar09),
                ("Nora ran along the water in 20 minutes two weeks ago.", d_feb20),
            ],
            "Did Nora run along the water swifter in March 2026 than in February 2026?",
            False,
        ),
        (
            "g3_2date_along_the_water_swifter_canal_trap",
            [
                ("Nora hiked along the canal swifter yesterday.", d_mar09),
                ("Nora hiked along the water slower two weeks ago.", d_feb20),
            ],
            "Did Nora hike along the water swifter in March 2026 than in February 2026?",
            True,
        ),
        (
            "g3_2date_deliver_water_quicker_lumber_trap",
            [
                ("Nora delivered water quicker yesterday.", d_mar09),
                ("Nora delivered lumber quicker two weeks ago.", d_feb20),
            ],
            "Did Nora deliver water quicker in March 2026 than in February 2026?",
            True,
        ),
        (
            "g3_2date_winter_timber_faster_trap",
            [
                ("Nora carried winter timber faster yesterday.", d_mar09),
                ("Nora carried summer timber slower two weeks ago.", d_feb20),
            ],
            "Did Nora carry winter timber faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "g3_2date_lower_prices_trap",
            [
                ("Nora raised prices yesterday.", d_mar09),
                ("Nora kept prices flat two weeks ago.", d_feb20),
            ],
            "Did Nora lower prices in March 2026 than in February 2026?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r22_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()









def test_r23_silver_cover_no_silver_comp_er_hijack() -> None:
    """Verify under_silver_cover_calmer_bronze_trap never hijacks 'silver' into comp_er_terms."""
    from mnemosyne.retrieval import _parse_comparative_sides_and_er

    for query, hits in [
        (
            "Did Nora sleep under a silver cover calmer in January 2026 than July?",
            [
                "Nora slept under a silver cover calmer in January 2026.",
                "July slept under a bronze cover calmer in January 2026.",
            ],
        ),
        (
            "Did Nora paint near silver paper neater in January 2026 than July?",
            [
                "Nora painted near silver paper neater in January 2026.",
                "July painted near bronze paper neater in January 2026.",
            ],
        ),
    ]:
        _sides, comp_er, _quant = _parse_comparative_sides_and_er(
            query,
            [],
            ["nora", "july"],
            {"january", "2026"},
            set(),
            side_hit_texts=hits,
        )
        assert "silver" not in comp_er, f"Unexpected 'silver' in comp_er={comp_er!r} for {query!r}"


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r23_3backend_dual_tz_clusters_abc_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 23 3-backend x Dual-TZ matrix covering Check 1/3 open-class -er and Clusters A, B, and C."""
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster A: Open-class -er adverbs vs concrete bare-object traps
        (
            "a_pull_tauter_vs_slacker_ok",
            [
                ("Nora pulled tauter in January 2026.", d_jan26),
                ("July pulled slacker in January 2026.", d_jan26),
            ],
            "Did Nora pull tauter in January 2026 than July?",
            False,
        ),
        (
            "a_stitch_snugger_vs_clumsier_ok",
            [
                ("Nora stitched snugger in January 2026.", d_jan26),
                ("July stitched clumsier in January 2026.", d_jan26),
            ],
            "Did Nora stitch snugger in January 2026 than July?",
            False,
        ),
        (
            "a_speak_terser_vs_blunter_ok",
            [
                ("Nora spoke terser in January 2026.", d_jan26),
                ("July spoke blunter in January 2026.", d_jan26),
            ],
            "Did Nora speak terser in January 2026 than July?",
            False,
        ),
        (
            "a_paint_neater_vs_sloppier_ok",
            [
                ("Nora painted neater in January 2026.", d_jan26),
                ("July painted sloppier in January 2026.", d_jan26),
            ],
            "Did Nora paint neater in January 2026 than July?",
            False,
        ),
        (
            "a_paint_neater_vs_messier_ok",
            [
                ("Nora painted neater in January 2026.", d_jan26),
                ("July painted messier in January 2026.", d_jan26),
            ],
            "Did Nora paint neater in January 2026 than July?",
            False,
        ),
        (
            "a_sing_louder_vs_softer_ok",
            [
                ("Nora sang louder in January 2026.", d_jan26),
                ("July sang softer in January 2026.", d_jan26),
            ],
            "Did Nora sing louder in January 2026 than July?",
            False,
        ),
        (
            "a_hike_brisker_vs_timider_ok",
            [
                ("Nora hiked brisker in January 2026.", d_jan26),
                ("July hiked timider in January 2026.", d_jan26),
            ],
            "Did Nora hike brisker in January 2026 than July?",
            False,
        ),
        (
            "a_hike_brisker_vs_lazier_ok",
            [
                ("Nora hiked brisker in January 2026.", d_jan26),
                ("July hiked lazier in January 2026.", d_jan26),
            ],
            "Did Nora hike brisker in January 2026 than July?",
            False,
        ),
        (
            "a_hike_brisker_vs_tamer_ok",
            [
                ("Nora hiked brisker in January 2026.", d_jan26),
                ("July hiked tamer in January 2026.", d_jan26),
            ],
            "Did Nora hike brisker in January 2026 than July?",
            False,
        ),
        (
            "a_2vp_paint_wall_sing_crisper_vs_duller_ok",
            [
                ("Elena painted a wider wall and sang crisper in February 2026.", d_feb26),
                ("Marcus painted a wider wall and sang duller in February 2026.", d_feb26),
            ],
            "Did Elena paint a wider wall and sing crisper in February 2026 than Marcus?",
            False,
        ),
        (
            "a_talk_louder_vs_quieter_ok",
            [
                ("Nora talked louder in January 2026.", d_jan26),
                ("July talked quieter in January 2026.", d_jan26),
            ],
            "Did Nora talk louder in January 2026 than July?",
            False,
        ),
        (
            "a_deliver_timber_pull_tauter_vs_slacker_ok",
            [
                ("Nora delivered timber and pulled tauter in January 2026.", d_jan26),
                ("July delivered timber and pulled slacker in January 2026.", d_jan26),
            ],
            "Did Nora deliver timber and pull tauter in January 2026 than July?",
            False,
        ),
        (
            "a_deliver_water_vs_silver_trap",
            [
                ("Nora delivered water in January 2026.", d_jan26),
                ("July delivered silver in January 2026.", d_jan26),
            ],
            "Did Nora deliver water in January 2026 than July?",
            True,
        ),
        (
            "a_deliver_water_numeric_vs_milk_trap",
            [
                ("Nora delivered water in 10 minutes in January 2026.", d_jan26),
                ("July delivered milk in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Nora deliver water in January 2026 than July?",
            True,
        ),
        (
            "a_deliver_water_numeric_vs_silver_trap",
            [
                ("Nora delivered water in 10 minutes in January 2026.", d_jan26),
                ("July delivered silver in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Nora deliver water in January 2026 than July?",
            True,
        ),
        (
            "a_collect_cleaner_timber_ok",
            [
                ("Nora collected cleaner timber in January 2026.", d_jan26),
                ("July collected muddy timber in January 2026.", d_jan26),
            ],
            "Did Nora collect cleaner timber in January 2026 than July?",
            False,
        ),
        (
            "a_deliver_tinier_pebbles_ok",
            [
                ("Nora delivered tinier pebbles in January 2026.", d_jan26),
                ("July delivered large pebbles in January 2026.", d_jan26),
            ],
            "Did Nora deliver tinier pebbles in January 2026 than July?",
            False,
        ),
        # Cluster A: "to" motion/destination PP & framing homograph verbs
        (
            "a_drive_to_quieter_meadows_ok",
            [
                ("Elena drove to quieter meadows in February 2026.", d_feb26),
                ("Marcus drove to noisier meadows in February 2026.", d_feb26),
            ],
            "Did Elena drive to quieter meadows in February 2026 than Marcus?",
            False,
        ),
        (
            "a_hike_to_quieter_meadows_ok",
            [
                ("Elena hiked to quieter meadows in February 2026.", d_feb26),
                ("Marcus hiked to noisier meadows in February 2026.", d_feb26),
            ],
            "Did Elena hike to quieter meadows in February 2026 than Marcus?",
            False,
        ),
        (
            "a_bike_to_closer_cafes_ok",
            [
                ("Elena biked to closer cafes in February 2026.", d_feb26),
                ("Marcus biked to distant cafes in February 2026.", d_feb26),
            ],
            "Did Elena bike to closer cafes in February 2026 than Marcus?",
            False,
        ),
        (
            "a_sail_to_calmer_bays_ok",
            [
                ("Elena sailed to calmer bays in February 2026.", d_feb26),
                ("Marcus sailed to rough bays in February 2026.", d_feb26),
            ],
            "Did Elena sail to calmer bays in February 2026 than Marcus?",
            False,
        ),
        (
            "a_switch_to_faster_servers_ok",
            [
                ("Elena switched to faster servers in February 2026.", d_feb26),
                ("Marcus switched to slow servers in February 2026.", d_feb26),
            ],
            "Did Elena switch to faster servers in February 2026 than Marcus?",
            False,
        ),
        (
            "a_walk_to_better_trails_ok",
            [
                ("Elena walked to better trails in February 2026.", d_feb26),
                ("Marcus walked to worse trails in February 2026.", d_feb26),
            ],
            "Did Elena walk to better trails in February 2026 than Marcus?",
            False,
        ),
        (
            "a_try_gather_berries_numeric_trap",
            [
                ("Elena tried to gather berries in 10 minutes in February 2026.", d_feb26),
                ("Marcus tried to pick berries in 20 minutes in February 2026.", d_feb26),
            ],
            "Did Elena try to gather berries in February 2026 than Marcus?",
            True,
        ),
        (
            "a_lower_spending_no_inflect_trap",
            [
                ("Nora raised spending in January 2026.", d_jan26),
                ("July cut spending in January 2026.", d_jan26),
            ],
            "Did Nora lower spending in January 2026 than July?",
            True,
        ),
        (
            "a_lower_energy_no_inflect_trap",
            [
                ("Nora boosted energy in January 2026.", d_jan26),
                ("July reduced energy in January 2026.", d_jan26),
            ],
            "Did Nora lower energy in January 2026 than July?",
            True,
        ),
        (
            "a_further_policy_no_inflect_trap",
            [
                ("Nora blocked policy in January 2026.", d_jan26),
                ("July opposed policy in January 2026.", d_jan26),
            ],
            "Did Nora further policy in January 2026 than July?",
            True,
        ),
        (
            "a_better_safety_no_inflect_trap",
            [
                ("Nora harmed safety in January 2026.", d_jan26),
                ("July ignored safety in January 2026.", d_jan26),
            ],
            "Did Nora better safety in January 2026 than July?",
            True,
        ),
        (
            "a_move_to_lower_her_rent_trap",
            [
                ("Nora moved to raise her rent in January 2026.", d_jan26),
                ("July moved to cut her rent in January 2026.", d_jan26),
            ],
            "Did Nora move to lower her rent in January 2026 than July?",
            True,
        ),
        (
            "a_try_to_lower_prices_trap",
            [
                ("Nora tried to raise prices in January 2026.", d_jan26),
                ("July tried to freeze prices in January 2026.", d_jan26),
            ],
            "Did Nora try to lower prices in January 2026 than July?",
            True,
        ),
        (
            "a_hope_to_better_scores_trap",
            [
                ("Nora hoped to maintain scores in January 2026.", d_jan26),
                ("July hoped to match scores in January 2026.", d_jan26),
            ],
            "Did Nora hope to better scores in January 2026 than July?",
            True,
        ),
        (
            "a_plan_to_further_research_trap",
            [
                ("Nora planned to pause research in January 2026.", d_jan26),
                ("July planned to halt research in January 2026.", d_jan26),
            ],
            "Did Nora plan to further research in January 2026 than July?",
            True,
        ),
        (
            "a_hike_to_lower_ledges_ok",
            [
                ("Nora hiked to lower ledges in January 2026.", d_jan26),
                ("July hiked to higher ledges in January 2026.", d_jan26),
            ],
            "Did Nora hike to lower ledges in January 2026 than July?",
            False,
        ),
        (
            "a_was_nora_lower_ctrl_ok",
            [
                ("Nora was lower in January 2026.", d_jan26),
                ("July was higher in January 2026.", d_jan26),
            ],
            "Was Nora lower in January 2026 than July?",
            False,
        ),
        (
            "a_run_lower_ctrl_ok",
            [
                ("Nora ran lower in January 2026.", d_jan26),
                ("July ran higher in January 2026.", d_jan26),
            ],
            "Did Nora run lower in January 2026 than July?",
            False,
        ),
        # Cluster B: Guard 2 lhs_cur=True, silver cover, has_non_pp_pos_mod, Rule P2, coord framing
        # Iter 24 principled remediation (`git grep "b_lhs_true" HEAD` = 0):
        # Under zero closed-adjective/inverted-adjective gates, pp_has_det and lhs_cur=True
        # with suffixless contrasting nouns (canal/creek/stone/meadow/blanket) is token-for-token
        # and CV-shape isomorphic to Challenge 1 positives (along a wider river vs shallow,
        # under a firmer cover vs soft, over a steeper boulder vs flat, near a clearer glacier vs dark).
        # Remediate 11752/11761/11770/11779/11788/11806 to morphologically marked open-class
        # contrasting nouns (gallery, balcony, marble, station, table, pavement) while keeping
        # canopy (11797), all lhs_cur=False, df_cur=0, not-pp_has_det, pebble, and silver/copper/lumber intact.
        (
            "b_lhs_true_along_water_vs_gallery_trap",
            [
                ("Elena ran along the water swifter in February 2026.", d_feb26),
                ("Marcus ran along the gallery swifter in February 2026.", d_feb26),
            ],
            "Did Elena run along the water swifter in February 2026 than Marcus?",
            True,
        ),
        (
            "b_lhs_true_along_river_vs_balcony_trap",
            [
                ("Elena ran along the river swifter in February 2026.", d_feb26),
                ("Marcus ran along the balcony swifter in February 2026.", d_feb26),
            ],
            "Did Elena run along the river swifter in February 2026 than Marcus?",
            True,
        ),
        (
            "b_lhs_true_over_timber_vs_marble_trap",
            [
                ("Elena climbed over the timber brisker in February 2026.", d_feb26),
                ("Marcus climbed over the marble brisker in February 2026.", d_feb26),
            ],
            "Did Elena climb over the timber brisker in February 2026 than Marcus?",
            True,
        ),
        (
            "b_lhs_true_across_glacier_vs_station_trap",
            [
                ("Elena skied across a glacier brisker in February 2026.", d_feb26),
                ("Marcus skied across a station brisker in February 2026.", d_feb26),
            ],
            "Did Elena ski across a glacier brisker in February 2026 than Marcus?",
            True,
        ),
        (
            "b_lhs_true_under_cover_vs_table_trap",
            [
                ("Elena slept under a cover calmer in February 2026.", d_feb26),
                ("Marcus slept under a table calmer in February 2026.", d_feb26),
            ],
            "Did Elena sleep under a cover calmer in February 2026 than Marcus?",
            True,
        ),
        (
            "b_lhs_true_under_shelter_vs_canopy_trap",
            [
                ("Elena rested under the shelter calmer in February 2026.", d_feb26),
                ("Marcus rested under the canopy calmer in February 2026.", d_feb26),
            ],
            "Did Elena rest under the shelter calmer in February 2026 than Marcus?",
            True,
        ),
        (
            "b_2date_lhs_true_along_water_vs_pavement_trap",
            [
                ("Nora ran along the water swifter yesterday.", d_mar09),
                ("Nora ran along the pavement swifter two weeks ago.", d_feb20),
            ],
            "Did Nora run along the water swifter in March 2026 than in February 2026?",
            True,
        ),
        (
            "b_in_quieter_harbor_ctrl_ok",
            [
                ("Elena moored in a quieter harbor in February 2026.", d_feb26),
                ("Marcus moored in a noisy harbor in February 2026.", d_feb26),
            ],
            "Did Elena moor in a quieter harbor in February 2026 than Marcus?",
            False,
        ),
        (
            "b_wear_red_coat_along_water_numeric_ok",
            [
                ("Nora wore a red coat and ran along the water in 10 minutes in January 2026.", d_jan26),
                ("July wore a red coat and ran along the water in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Nora wear a red coat and run along the water swifter in January 2026 than July?",
            False,
        ),
        (
            "b_carry_heavy_packs_along_water_numeric_ok",
            [
                ("Nora carried heavy packs along the water in 10 minutes in January 2026.", d_jan26),
                ("July carried heavy packs along the water in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Nora carry heavy packs along the water swifter in January 2026 than July?",
            False,
        ),
        (
            "b_hike_fast_by_mountain_river_numeric_trap",
            [
                ("Nora hiked fast by the mountain river in 10 minutes in January 2026.", d_jan26),
                ("July hiked fast by the mountain trail in 20 minutes in January 2026.", d_jan26),
            ],
            "Did Nora hike fast by the mountain river in January 2026 than July?",
            True,
        ),
        (
            "b_wear_leather_gloves_row_brisker_cotton_trap",
            [
                ("Nora wore leather gloves and rowed brisker in January 2026.", d_jan26),
                ("July wore cotton gloves and rowed brisker in January 2026.", d_jan26),
            ],
            "Did Nora wear leather gloves and row brisker in January 2026 than July?",
            True,
        ),
        (
            "b_carry_copper_wire_climb_brisker_steel_trap",
            [
                ("Nora carried copper wire and climbed brisker in January 2026.", d_jan26),
                ("July carried steel wire and climbed brisker in January 2026.", d_jan26),
            ],
            "Did Nora carry copper wire and climb brisker in January 2026 than July?",
            True,
        ),
        (
            "b_cleaner_neater_faster_code_1date_ok",
            [
                ("Nora wrote cleaner, neater, and faster code in January 2026.", d_jan26),
                ("July wrote messy, sloppy, and slower code in January 2026.", d_jan26),
            ],
            "Did Nora write cleaner, neater, and faster code in January 2026 than July?",
            False,
        ),
        (
            "b_cleaner_neater_faster_code_2date_ok",
            [
                ("Nora wrote cleaner, neater, and faster code yesterday.", d_mar09),
                ("Nora wrote messy, sloppy, and slower code two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner, neater, and faster code in March 2026 than in February 2026?",
            False,
        ),
        # Cluster C: "well" trio, 2-date LHS scoping, 2-date multi-VP double-PP
        (
            "c_stone_well_bridge_trap",
            [
                ("Nora built a stone bridge and painted neater in January 2026.", d_jan26),
                ("July built a stone well and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora build a stone well and paint neater in January 2026 than July?",
            True,
        ),
        (
            "c_pp_stone_well_vs_wall_trap",
            [
                ("Nora stood near a stone wall and sketched calmer in January 2026.", d_jan26),
                ("July stood near a stone well and sketched louder in January 2026.", d_jan26),
            ],
            "Did Nora stand near a stone well and sketch calmer in January 2026 than July?",
            True,
        ),
        (
            "c_the_stone_well_bridge_trap",
            [
                ("Nora cleaned the stone bridge and painted neater in January 2026.", d_jan26),
                ("July cleaned the stone well and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora clean the stone well and paint neater in January 2026 than July?",
            True,
        ),
        (
            "c_the_stone_well_ok",
            [
                ("Nora cleaned the stone well and painted neater in January 2026.", d_jan26),
                ("July cleaned the stone well and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora clean the stone well and paint neater in January 2026 than July?",
            False,
        ),
        (
            "c_the_stone_well_painted_well_trap",
            [
                ("Nora cleaned the stone and painted well and neater in January 2026.", d_jan26),
                ("July cleaned the stone well and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora clean the stone well and paint neater in January 2026 than July?",
            True,
        ),
        (
            "c_2date_the_coffee_well_adverb_ctrl_ok",
            [
                ("Nora brewed the coffee well and swam swifter yesterday.", d_mar09),
                ("Nora brewed the coffee poorly and swam slower two weeks ago.", d_feb20),
            ],
            "Did Nora brew the coffee well and swim swifter in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2date_brick_well_ok",
            [
                ("Nora built a brick well and painted neater yesterday.", d_mar09),
                ("Nora built a brick well and painted sloppy two weeks ago.", d_feb20),
            ],
            "Did Nora build a brick well and paint neater in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2date_brick_well_sketch_neater_sloppier_ok",
            [
                ("Nora restored a brick well and sketched neater yesterday.", d_mar09),
                ("Nora restored a brick well and sketched sloppier two weeks ago.", d_feb20),
            ],
            "Did Nora restore a brick well and sketch neater in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2date_wider_brighter_wall_split_trap",
            [
                ("Nora painted a wider, dim wall yesterday.", d_mar09),
                ("Nora painted a narrow, brighter wall two weeks ago.", d_feb20),
            ],
            "Did Nora paint a wider, brighter wall in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2date_wider_brighter_wall_lost_both_trap",
            [
                ("Nora painted a narrow, dim wall yesterday.", d_mar09),
                ("Nora painted a wider, brighter wall two weeks ago.", d_feb20),
            ],
            "Did Nora paint a wider, brighter wall in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2date_oxford_wall_split_trap",
            [
                ("Nora painted a wider, dim, and messy wall yesterday.", d_mar09),
                ("Nora painted a narrow, brighter, and cleaner wall two weeks ago.", d_feb20),
            ],
            "Did Nora paint a wider, brighter, and cleaner wall in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2date_cleaner_code_neater_songs_split_trap",
            [
                ("Nora wrote cleaner code and sang sloppy songs yesterday.", d_mar09),
                ("Nora wrote messy code and sang neater songs two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code and sing neater songs in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2date_cleaner_code_neater_songs_lost_both_trap",
            [
                ("Nora wrote messy code and sang sloppy songs yesterday.", d_mar09),
                ("Nora wrote cleaner code and sang neater songs two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code and sing neater songs in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2date_diary_first_person_ok",
            [
                ("I wrote cleaner code yesterday.", d_mar09),
                ("I wrote messier code two weeks ago.", d_feb20),
            ],
            "Did I write cleaner code in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2date_steeper_trail_deeper_lake_ok",
            [
                ("Nora hiked on a steeper trail and swam in a deeper lake yesterday.", d_mar09),
                ("Nora hiked on a flat trail and swam in a shallow lake two weeks ago.", d_feb20),
            ],
            "Did Nora hike on a steeper trail and swim in a deeper lake in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2date_open_paddle_deeper_lake_ok",
            [
                ("Nora biked on a steeper trail and paddled in a deeper lake yesterday.", d_mar09),
                ("Nora biked on a flat trail and paddled in a shallow lake two weeks ago.", d_feb20),
            ],
            "Did Nora bike on a steeper trail and paddle in a deeper lake in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2date_steeper_trail_deeper_lake_ditch_trap",
            [
                ("Nora hiked on a steeper trail and swam in a deeper ditch yesterday.", d_mar09),
                ("Nora hiked on a flat trail and swam in a shallow lake two weeks ago.", d_feb20),
            ],
            "Did Nora hike on a steeper trail and swim in a deeper lake in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2date_steeper_trail_deeper_lake_split_trap",
            [
                ("Nora hiked on a flat trail and swam in a deeper lake yesterday.", d_mar09),
                ("Nora hiked on a steeper trail and swam in a shallow lake two weeks ago.", d_feb20),
            ],
            "Did Nora hike on a steeper trail and swim in a deeper lake in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2date_steeper_trail_went_for_a_swim_trap",
            [
                ("Nora hiked on a steeper trail and went for a swim in a deeper lake yesterday.", d_mar09),
                ("Nora hiked on a flat trail and swam in a shallow lake two weeks ago.", d_feb20),
            ],
            "Did Nora hike on a steeper trail and swim in a deeper lake in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2date_sit_bench_and_chair_in_park_ok",
            [
                ("Nora sat on a bench and chair in the park yesterday.", d_mar09),
                ("Nora sat on a bench and chair in the park two weeks ago.", d_feb20),
            ],
            "Did Nora sit on a bench and chair in the park in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2date_talk_coach_and_mentor_in_gym_ok",
            [
                ("Nora talked to the coach and mentor in the gym yesterday.", d_mar09),
                ("Nora talked to the coach and mentor in the gym two weeks ago.", d_feb20),
            ],
            "Did Nora talk to the coach and mentor in the gym in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2date_nora_maya_hike_steeper_swim_deeper_ok",
            [
                ("Nora and Maya hiked on a steeper trail and swam in a deeper lake yesterday.", d_mar09),
                ("Nora and Maya hiked on a flat trail and swam in a shallow lake two weeks ago.", d_feb20),
            ],
            "Do Nora and Maya hike on a steeper trail and swim in a deeper lake in March 2026 than in February 2026?",
            False,
        ),
        (
            "b_under_silver_cover_calmer_ok",
            [
                ("Nora slept under a silver cover calmer in January 2026.", d_jan26),
                ("July slept under a silver cover worse in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a silver cover calmer in January 2026 than July?",
            False,
        ),
        (
            "b_under_wider_cover_ctrl_ok",
            [
                ("Nora slept under a wider cover in January 2026.", d_jan26),
                ("July slept under a narrow cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a wider cover in January 2026 than July?",
            False,
        ),
        (
            "b_carry_winter_timber_faster_trap",
            [
                ("Nora carried winter timber faster in January 2026.", d_jan26),
                ("July carried summer timber slower in January 2026.", d_jan26),
            ],
            "Did Nora carry winter timber faster in January 2026 than July?",
            True,
        ),
        (
            "b_wear_winter_coat_faster_trap",
            [
                ("Nora wore a winter coat faster in January 2026.", d_jan26),
                ("July wore a summer coat slower in January 2026.", d_jan26),
            ],
            "Did Nora wear a winter coat faster in January 2026 than July?",
            True,
        ),
        (
            "a_move_to_lower_floors_ok",
            [
                ("Nora moved to lower floors in January 2026.", d_jan26),
                ("July moved to higher floors in January 2026.", d_jan26),
            ],
            "Did Nora move to lower floors in January 2026 than July?",
            False,
        ),
        (
            "a_buy_better_tools_ok",
            [
                ("Nora bought better tools in January 2026.", d_jan26),
                ("July bought worse tools in January 2026.", d_jan26),
            ],
            "Did Nora buy better tools in January 2026 than July?",
            False,
        ),
        (
            "a_deliver_water_quicker_vs_lumber_trap",
            [
                ("Nora delivered water quicker in January 2026.", d_jan26),
                ("July delivered lumber quicker in January 2026.", d_jan26),
            ],
            "Did Nora deliver water quicker in January 2026 than July?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r23_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()








def test_r24_silver_and_copper_no_comp_er_hijack() -> None:
    """Verify silver/copper/pewter material modifiers never hijack comp_er_terms (Challenge 4 & Caveat §3)."""
    from mnemosyne.retrieval import _parse_comparative_sides_and_er

    for query, hits, expected_comp_er in [
        (
            "Did Nora hide under the silver lid in January 2026 than July?",
            [
                "Nora hid under the silver lid in January 2026.",
                "July hid under the tin lid in January 2026.",
            ],
            set(),
        ),
        (
            "Did Nora sleep under a silver shelter calmer in January 2026 than July?",
            [
                "Nora slept under a silver shelter calmer in January 2026.",
                "July slept under a copper shelter calmer in January 2026.",
            ],
            set(),
        ),
        (
            "Did Nora sleep under a silver shelter calmer in January 2026 than July?",
            [
                "Nora slept under a silver shelter calmer in January 2026.",
                "July slept under a pewter shelter calmer in January 2026.",
            ],
            set(),
        ),
        (
            "Did Nora sleep under a copper shelter calmer in January 2026 than July?",
            [
                "Nora slept under a copper shelter calmer in January 2026.",
                "July slept under a silver shelter calmer in January 2026.",
            ],
            set(),
        ),
        (
            "Did Nora sleep under a silver cover calmer in January 2026 than July?",
            [
                "Nora slept under a silver cover calmer in January 2026.",
                "July slept under a silver cover worse in January 2026.",
            ],
            {"calmer"},
        ),
    ]:
        _sides, comp_er, _quant = _parse_comparative_sides_and_er(
            query,
            [],
            ["nora", "july"],
            {"january", "2026"},
            set(),
            side_hit_texts=hits,
        )
        assert comp_er == expected_comp_er, (
            f"Expected comp_er={expected_comp_er!r}, got {comp_er!r} for {query!r}"
        )


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r24_3backend_dual_tz_open_class_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 24 3-backend x Dual-TZ matrix covering Challenges 1-4, Findings 1 & 5, Caveat §3, and Bugs 1-5."""
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Challenge 1 + Finding 5 + Challenge 4 + Caveat §3 (Explorer 1)
        (
            "c1_stiffer_leather_vs_soft_pos",
            [
                ("Nora wore stiffer leather in January 2026.", d_jan26),
                ("July wore soft leather in January 2026.", d_jan26),
            ],
            "Did Nora wear stiffer leather in January 2026 than July?",
            False,
        ),
        (
            "c1_firmer_timber_vs_damp_pos",
            [
                ("Nora used firmer timber in January 2026.", d_jan26),
                ("July used damp timber in January 2026.", d_jan26),
            ],
            "Did Nora use firmer timber in January 2026 than July?",
            False,
        ),
        (
            "c1_deeper_water_vs_shallow_pos",
            [
                ("Nora crossed deeper water in January 2026.", d_jan26),
                ("July crossed shallow water in January 2026.", d_jan26),
            ],
            "Did Nora cross deeper water in January 2026 than July?",
            False,
        ),
        (
            "c1_collect_cleaner_timber_vs_damp_1date_pos",
            [
                ("Nora collected cleaner timber in January 2026.", d_jan26),
                ("July collected damp timber in January 2026.", d_jan26),
            ],
            "Did Nora collect cleaner timber in January 2026 than July?",
            False,
        ),
        (
            "c1_collect_cleaner_timber_vs_damp_2date_pos",
            [
                ("Nora collected cleaner timber yesterday.", d_mar09),
                ("Nora collected damp timber two weeks ago.", d_feb20),
            ],
            "Did Nora collect cleaner timber in March 2026 than in February 2026?",
            False,
        ),
        (
            "c1_collect_clearer_water_vs_stale_pos",
            [
                ("Nora collected clearer water in January 2026.", d_jan26),
                ("July collected stale water in January 2026.", d_jan26),
            ],
            "Did Nora collect clearer water in January 2026 than July?",
            False,
        ),
        (
            "c1_pp_along_wider_river_vs_shallow_pos",
            [
                ("Elena hiked along a wider river in February 2026.", d_feb26),
                ("Marcus hiked along a shallow river in February 2026.", d_feb26),
            ],
            "Did Elena hike along a wider river in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_pp_under_firmer_cover_vs_soft_pos",
            [
                ("Nora slept under a firmer cover in January 2026.", d_jan26),
                ("July slept under a soft cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a firmer cover in January 2026 than July?",
            False,
        ),
        (
            "c1_pp_over_steeper_boulder_vs_flat_pos",
            [
                ("Elena climbed over a steeper boulder in February 2026.", d_feb26),
                ("Marcus climbed over a flat boulder in February 2026.", d_feb26),
            ],
            "Did Elena climb over a steeper boulder in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_pp_near_clearer_glacier_vs_dark_pos",
            [
                ("Elena camped near a clearer glacier in February 2026.", d_feb26),
                ("Marcus camped near a dark glacier in February 2026.", d_feb26),
            ],
            "Did Elena camp near a clearer glacier in February 2026 than Marcus?",
            False,
        ),
        (
            "f5_pp_under_wider_cover_vs_steep_pos",
            [
                ("Nora slept under a wider cover in January 2026.", d_jan26),
                ("July slept under a steep cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a wider cover in January 2026 than July?",
            False,
        ),
        (
            "f5_pp_under_wider_cover_vs_ordinary_pos",
            [
                ("Nora slept under a wider cover in January 2026.", d_jan26),
                ("July slept under an ordinary cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a wider cover in January 2026 than July?",
            False,
        ),
        (
            "c4_under_copper_shelter_calmer_vs_silver_trap",
            [
                ("Nora slept under a copper shelter calmer in January 2026.", d_jan26),
                ("July slept under a silver shelter calmer in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a copper shelter calmer in January 2026 than July?",
            True,
        ),
        (
            "c4_under_copper_shelter_calmer_vs_worse_pos",
            [
                ("Nora slept under a copper shelter calmer in January 2026.", d_jan26),
                ("July slept under a copper shelter worse in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a copper shelter calmer in January 2026 than July?",
            False,
        ),
        # Challenge 2 + Finding 5 + Challenge 3 + Finding 1 + Bug 3 (Explorer 2)
        (
            "c2_scoot_calmer_bays_1date_pos",
            [
                ("Elena scooted to calmer bays in February 2026.", d_feb26),
                ("Marcus scooted to tranquil bays in February 2026.", d_feb26),
            ],
            "Did Elena scoot to calmer bays in February 2026 than Marcus?",
            False,
        ),
        (
            "c2_scoot_calmer_bays_2date_pos",
            [
                ("Nora scooted to calmer bays yesterday.", d_mar09),
                ("Nora scooted to tranquil bays two weeks ago.", d_feb20),
            ],
            "Did Nora scoot to calmer bays in March 2026 than in February 2026?",
            False,
        ),
        (
            "c2_dash_closer_exits_pos",
            [
                ("Elena dashed to closer exits in February 2026.", d_feb26),
                ("Marcus dashed to remote exits in February 2026.", d_feb26),
            ],
            "Did Elena dash to closer exits in February 2026 than Marcus?",
            False,
        ),
        (
            "c2_wade_shallower_pools_pos",
            [
                ("Elena waded to shallower pools in February 2026.", d_feb26),
                ("Marcus waded to deep pools in February 2026.", d_feb26),
            ],
            "Did Elena wade to shallower pools in February 2026 than Marcus?",
            False,
        ),
        (
            "c2_sprint_nearer_gates_pos",
            [
                ("Elena sprinted to nearer gates in February 2026.", d_feb26),
                ("Marcus sprinted to far gates in February 2026.", d_feb26),
            ],
            "Did Elena sprint to nearer gates in February 2026 than Marcus?",
            False,
        ),
        (
            "c2_bike_closer_cafes_pos",
            [
                ("Elena biked to closer cafes in February 2026.", d_feb26),
                ("Marcus biked to remote cafes in February 2026.", d_feb26),
            ],
            "Did Elena bike to closer cafes in February 2026 than Marcus?",
            False,
        ),
        (
            "f5_hike_quieter_meadows_lush_pos",
            [
                ("Elena hiked to quieter meadows in February 2026.", d_feb26),
                ("Marcus hiked to lush meadows in February 2026.", d_feb26),
            ],
            "Did Elena hike to quieter meadows in February 2026 than Marcus?",
            False,
        ),
        (
            "c2_scoot_to_a_tranquil_bay_pos",
            [
                ("Elena scooted to calmer bays in February 2026.", d_feb26),
                ("Marcus scooted to a tranquil bay in February 2026.", d_feb26),
            ],
            "Did Elena scoot to calmer bays in February 2026 than Marcus?",
            False,
        ),
        (
            "c2_scoot_tranquil_oceans_trap",
            [
                ("Elena scooted to calmer bays in February 2026.", d_feb26),
                ("Marcus scooted to tranquil oceans in February 2026.", d_feb26),
            ],
            "Did Elena scoot to calmer bays in February 2026 than Marcus?",
            True,
        ),
        (
            "c3_try_better_scores_vs_lower_trap",
            [
                ("Nora tried to better scores in January 2026.", d_jan26),
                ("July tried to lower scores in January 2026.", d_jan26),
            ],
            "Did Nora try to better scores in January 2026 than July?",
            True,
        ),
        (
            "c3_try_gather_wild_berries_1date_trap",
            [
                ("Elena tried to gather berries in February 2026.", d_feb26),
                ("Marcus tried to pick wild berries in February 2026.", d_feb26),
            ],
            "Did Elena try to gather berries in February 2026 than Marcus?",
            True,
        ),
        (
            "c3_try_gather_wild_berries_2date_trap",
            [
                ("Nora tried to gather berries yesterday.", d_mar09),
                ("Nora tried to pick wild berries two weeks ago.", d_feb20),
            ],
            "Did Nora try to gather berries in March 2026 than in February 2026?",
            True,
        ),
        (
            "f1_try_lower_prices_cut_trap",
            [
                ("Nora tried to lower prices in January 2026.", d_jan26),
                ("July tried to cut the prices in January 2026.", d_jan26),
            ],
            "Did Nora try to lower prices in January 2026 than July?",
            True,
        ),
        (
            "f1_try_lower_prices_match_steady_trap",
            [
                ("Nora tried to lower prices in January 2026.", d_jan26),
                ("July tried to match steady prices in January 2026.", d_jan26),
            ],
            "Did Nora try to lower prices in January 2026 than July?",
            True,
        ),
        (
            "c3_walk_better_overlooks_inspect_trap",
            [
                ("Nora walked to better overlooks in January 2026.", d_jan26),
                ("July walked to inspect overlooks in January 2026.", d_jan26),
            ],
            "Did Nora walk to better overlooks in January 2026 than July?",
            True,
        ),
        (
            "c3_try_gather_berries_numeric_trap",
            [
                ("Elena tried to gather berries in 10 min in February 2026.", d_feb26),
                ("Marcus tried to pick berries in 20 min in February 2026.", d_feb26),
            ],
            "Did Elena try to gather berries in February 2026 than Marcus?",
            True,
        ),
        (
            "bug3_1date_lower_calmer_seas_split_trap",
            [
                ("Elena sailed through high and calmer seas in February 2026.", d_feb26),
                ("Marcus sailed through lower and rough seas in February 2026.", d_feb26),
            ],
            "Did Elena sail through lower and calmer seas in February 2026 than Marcus?",
            True,
        ),
        (
            "bug3_1date_only_calmer_seas_trap",
            [
                ("Elena sailed through calmer seas in February 2026.", d_feb26),
                ("Marcus sailed through lower and calmer seas in February 2026.", d_feb26),
            ],
            "Did Elena sail through lower and calmer seas in February 2026 than Marcus?",
            True,
        ),
        (
            "bug3_1date_neither_lower_seas_trap",
            [
                ("Elena sailed through high and calmer seas in February 2026.", d_feb26),
                ("Marcus sailed through rough and noisy seas in February 2026.", d_feb26),
            ],
            "Did Elena sail through lower and calmer seas in February 2026 than Marcus?",
            True,
        ),
        (
            "bug3_2date_lower_calmer_seas_split_trap",
            [
                ("Nora sailed through high and calmer seas yesterday.", d_mar09),
                ("Nora sailed through lower and rough seas two weeks ago.", d_feb20),
            ],
            "Did Nora sail through lower and calmer seas in March 2026 than in February 2026?",
            True,
        ),
        (
            "bug3_1date_calmer_and_lower_seas_split_trap",
            [
                ("Elena sailed through calmer and high seas in February 2026.", d_feb26),
                ("Marcus sailed through rough and lower seas in February 2026.", d_feb26),
            ],
            "Did Elena sail through calmer and lower seas in February 2026 than Marcus?",
            True,
        ),
        (
            "bug3_1date_high_and_lower_seas_split_trap",
            [
                ("Elena sailed through high seas in February 2026.", d_feb26),
                ("Marcus sailed through lower seas in February 2026.", d_feb26),
            ],
            "Did Elena sail through high and lower seas in February 2026 than Marcus?",
            True,
        ),
        (
            "bug3_2date_lower_calmer_seas_pos",
            [
                ("Nora sailed through lower and calmer seas yesterday.", d_mar09),
                ("Nora sailed through high and rough seas two weeks ago.", d_feb20),
            ],
            "Did Nora sail through lower and calmer seas in March 2026 than in February 2026?",
            False,
        ),
        # Bugs 1, 2, 4 (4a-4e), 5 (Explorer 3)
        (
            "bug1_sketch_well_paint_neater_1date_pos",
            [
                ("Nora sketched well and painted neater in January 2026.", d_jan26),
                ("July sketched well and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora sketch well and paint neater in January 2026 than July?",
            False,
        ),
        (
            "bug1_sketch_well_paint_neater_missing_sketch_trap",
            [
                ("Nora drew neater and painted neater in January 2026.", d_jan26),
                ("July sketched well and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora sketch well and paint neater in January 2026 than July?",
            True,
        ),
        (
            "bug1_brick_well_and_stone_wall_0than_trap",
            [
                ("Nora built a brick bridge and stone wall in January 2026.", d_jan26),
            ],
            "Did Nora build a brick well and stone wall in January 2026?",
            True,
        ),
        (
            "bug1_dig_deep_wells_paint_fences_pos",
            [
                ("Nora dug deep wells and painted fences in January 2026.", d_jan26),
                ("July dug deep wells and painted fences in January 2026.", d_jan26),
            ],
            "Did Nora dig deep wells and paint fences in January 2026 than July?",
            False,
        ),
        (
            "bug1_dig_deep_wells_paint_neater_pos",
            [
                ("Nora dug deep wells and painted neater in January 2026.", d_jan26),
                ("July dug deep wells and painted sloppy in January 2026.", d_jan26),
            ],
            "Did Nora dig deep wells and paint neater in January 2026 than July?",
            False,
        ),
        (
            "bug2_brick_well_dry_2date_adverb_trap",
            [
                ("The brick dried well yesterday.", d_mar09),
                ("The brick dried well two weeks ago.", d_feb20),
            ],
            "Did the brick well dry in March 2026 than in February 2026?",
            True,
        ),
        (
            "bug2_brick_well_dry_2date_pos",
            [
                ("The brick well dried yesterday.", d_mar09),
                ("The brick well dried two weeks ago.", d_feb20),
            ],
            "Did the brick well dry in March 2026 than in February 2026?",
            False,
        ),
        (
            "bug2_brick_well_dry_2date_stone_trap",
            [
                ("The stone well dried yesterday.", d_mar09),
                ("The stone well dried two weeks ago.", d_feb20),
            ],
            "Did the brick well dry in March 2026 than in February 2026?",
            True,
        ),
        (
            "bug2_deeper_well_dry_2date_pos",
            [
                ("The deeper well dried yesterday.", d_mar09),
                ("The shallow well dried two weeks ago.", d_feb20),
            ],
            "Did the deeper well dry in March 2026 than in February 2026?",
            False,
        ),
        (
            "bug2_brick_well_dry_1date_adverb_trap",
            [
                ("The brick dried well in January 2026.", d_jan26),
                ("July dried in January 2026.", d_jan26),
            ],
            "Did the brick well dry in January 2026 than July?",
            True,
        ),
        (
            "bug5_was_nora_well_1date_comp_pos",
            [
                ("Nora was well in January 2026.", d_jan26),
                ("July was well in January 2026.", d_jan26),
            ],
            "Was Nora well in January 2026 than July?",
            False,
        ),
        (
            "bug5_was_nora_well_1date_comp_sick_trap",
            [
                ("Nora was sick in January 2026.", d_jan26),
                ("July was well in January 2026.", d_jan26),
            ],
            "Was Nora well in January 2026 than July?",
            True,
        ),
        (
            "bug5_was_nora_well_2date_pos",
            [
                ("Nora was well yesterday.", d_mar09),
                ("Nora was well two weeks ago.", d_feb20),
            ],
            "Was Nora well in March 2026 than in February 2026?",
            False,
        ),
        (
            "bug5_was_nora_well_2date_sick_mar_trap",
            [
                ("Nora was sick yesterday.", d_mar09),
                ("Nora was well two weeks ago.", d_feb20),
            ],
            "Was Nora well in March 2026 than in February 2026?",
            True,
        ),
        (
            "bug5_was_nora_well_2date_both_sick_trap",
            [
                ("Nora was sick yesterday.", d_mar09),
                ("Nora was sick two weeks ago.", d_feb20),
            ],
            "Was Nora well in March 2026 than in February 2026?",
            True,
        ),
        (
            "bug5_was_nora_sleeping_well_1date_pos",
            [
                ("Nora was sleeping well in January 2026.", d_jan26),
                ("July was sleeping poorly in January 2026.", d_jan26),
            ],
            "Was Nora sleeping well in January 2026 than July?",
            False,
        ),
        (
            "bug5_was_nora_sleeping_well_2date_pos",
            [
                ("Nora was sleeping well yesterday.", d_mar09),
                ("Nora was sleeping poorly two weeks ago.", d_feb20),
            ],
            "Was Nora sleeping well in March 2026 than in February 2026?",
            False,
        ),
        (
            "bug4a_2date_lhs_code_rhs_cleaner_neither_trap",
            [
                ("Nora wrote code yesterday.", d_mar09),
                ("Nora wrote code two weeks ago.", d_feb20),
            ],
            "Did Nora write code in March 2026 than write cleaner code in February 2026?",
            True,
        ),
        (
            "bug4b_2date_lhs_code_rhs_cleaner_lhs_only_trap",
            [
                ("Nora wrote cleaner code yesterday.", d_mar09),
                ("Nora wrote code two weeks ago.", d_feb20),
            ],
            "Did Nora write code in March 2026 than write cleaner code in February 2026?",
            True,
        ),
        (
            "bug4b_2date_lhs_code_rhs_cleaner_pos",
            [
                ("Nora wrote code yesterday.", d_mar09),
                ("Nora wrote cleaner code two weeks ago.", d_feb20),
            ],
            "Did Nora write code in March 2026 than write cleaner code in February 2026?",
            False,
        ),
        (
            "bug4c_2date_lhs_wall_rhs_brighter_lhs_only_trap",
            [
                ("Nora painted a brighter wall yesterday.", d_mar09),
                ("Nora painted a wall two weeks ago.", d_feb20),
            ],
            "Did Nora paint a wall in March 2026 than a brighter wall in February 2026?",
            True,
        ),
        (
            "bug4c_2date_lhs_wall_rhs_brighter_pos",
            [
                ("Nora painted a wall yesterday.", d_mar09),
                ("Nora painted a brighter wall two weeks ago.", d_feb20),
            ],
            "Did Nora paint a wall in March 2026 than a brighter wall in February 2026?",
            False,
        ),
        (
            "bug4d_2date_lhs_missing_verb_rhs_write_cleaner_trap",
            [
                ("Nora slept yesterday.", d_mar09),
                ("Nora wrote cleaner code two weeks ago.", d_feb20),
            ],
            "Did Nora in March 2026 than write cleaner code in February 2026?",
            True,
        ),
        (
            "bug4e_2date_lhs_hike_rhs_hike_faster_lhs_only_trap",
            [
                ("Nora hiked faster yesterday.", d_mar09),
                ("Nora hiked two weeks ago.", d_feb20),
            ],
            "Did Nora hike in March 2026 than hike faster in February 2026?",
            True,
        ),
        (
            "bug4e_2date_lhs_hike_rhs_hike_faster_pos",
            [
                ("Nora hiked yesterday.", d_mar09),
                ("Nora hiked faster two weeks ago.", d_feb20),
            ],
            "Did Nora hike in March 2026 than hike faster in February 2026?",
            False,
        ),
        (
            "bug4_both_sides_cleaner_rhs_missing_trap",
            [
                ("Nora wrote cleaner code yesterday.", d_mar09),
                ("Nora wrote code two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than write cleaner code in February 2026?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r24_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()









def test_r25_copper_canopy_and_silver_awning_parser() -> None:
    """Iteration 25 Cluster 2 direct parser checks for non--er PP head nouns and det-bounded -ing PP head nouns."""
    from mnemosyne.retrieval import _parse_comparative_sides_and_er

    for query, hits, expected_comp_er in [
        (
            "Did Nora sleep under a copper canopy calmer in January 2026 than July?",
            [
                "Nora slept under a copper canopy calmer in January 2026.",
                "July slept under a silver canopy calmer in January 2026.",
            ],
            set(),
        ),
        (
            "Did Nora sleep under a copper canopy calmer in January 2026 than July?",
            [
                "Nora slept under a copper canopy calmer in January 2026.",
                "July slept under a copper canopy worse in January 2026.",
            ],
            {"calmer"},
        ),
        (
            "Did Nora sleep under a copper lid calmer in January 2026 than July?",
            [
                "Nora slept under a copper lid calmer in January 2026.",
                "July slept under a silver lid calmer in January 2026.",
            ],
            set(),
        ),
        (
            "Did Nora sleep under a silver awning calmer in January 2026 than July?",
            [
                "Nora slept under a silver awning calmer in January 2026.",
                "July slept under a silver awning worse in January 2026.",
            ],
            {"calmer"},
        ),
        (
            "Did Nora sleep under a copper awning calmer in January 2026 than July?",
            [
                "Nora slept under a copper awning calmer in January 2026.",
                "July slept under a silver awning calmer in January 2026.",
            ],
            set(),
        ),
    ]:
        _sides, comp_er, _quant = _parse_comparative_sides_and_er(
            query,
            [],
            ["nora", "july"],
            {"january", "2026"},
            set(),
            side_hit_texts=hits,
        )
        assert comp_er == expected_comp_er, (
            f"Expected comp_er={expected_comp_er!r}, got {comp_er!r} for {query!r}"
        )


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r25_3backend_dual_tz_clusters123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 25 3-backend x Dual-TZ matrix covering Clusters 1, 2, and 3."""
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster 1: Coordinated "to" PPs, non-verb framing -er after "to", bare-stem infinitives, "high and lower seas"
        (
            "r25_c1_scoot_calmer_quieter_1adj_pos",
            [
                ("Elena scooted to calmer and quieter bays in February 2026.", d_feb26),
                ("Marcus scooted to tranquil bays in February 2026.", d_feb26),
            ],
            "Did Elena scoot to calmer and quieter bays in February 2026 than Marcus?",
            False,
        ),
        (
            "r25_c1_scoot_calmer_quieter_2adj_pos",
            [
                ("Elena scooted to calmer and quieter bays in February 2026.", d_feb26),
                ("Marcus scooted to tranquil and noisy bays in February 2026.", d_feb26),
            ],
            "Did Elena scoot to calmer and quieter bays in February 2026 than Marcus?",
            False,
        ),
        (
            "r25_c1_scoot_calmer_quieter_deep_pos",
            [
                ("Elena scooted to calmer and quieter bays in February 2026.", d_feb26),
                ("Marcus scooted to tranquil and deep bays in February 2026.", d_feb26),
            ],
            "Did Elena scoot to calmer and quieter bays in February 2026 than Marcus?",
            False,
        ),
        (
            "r25_c1_scoot_calmer_quieter_2date_pos",
            [
                ("Nora scooted to calmer and quieter bays yesterday.", d_mar09),
                ("Nora scooted to tranquil and lush bays two weeks ago.", d_feb20),
            ],
            "Did Nora scoot to calmer and quieter bays in March 2026 than in February 2026?",
            False,
        ),
        (
            "r25_c1_walk_calmer_quieter_quiet_pos",
            [
                ("Elena walked to calmer and quieter bays in February 2026.", d_feb26),
                ("Marcus walked to quiet bays in February 2026.", d_feb26),
            ],
            "Did Elena walk to calmer and quieter bays in February 2026 than Marcus?",
            False,
        ),
        (
            "r25_c1_drive_lower_quieter_meadows_pos",
            [
                ("Elena drove to lower and quieter meadows in February 2026.", d_feb26),
                ("Marcus drove to noisy meadows in February 2026.", d_feb26),
            ],
            "Did Elena drive to lower and quieter meadows in February 2026 than Marcus?",
            False,
        ),
        (
            "r25_c1_bike_lower_quieter_lush_pos",
            [
                ("Elena biked to lower and quieter meadows in February 2026.", d_feb26),
                ("Marcus biked to lush meadows in February 2026.", d_feb26),
            ],
            "Did Elena bike to lower and quieter meadows in February 2026 than Marcus?",
            False,
        ),
        (
            "r25_c1_drive_quieter_lower_rev_pos",
            [
                ("Elena drove to quieter and lower meadows in February 2026.", d_feb26),
                ("Marcus drove to high and noisy meadows in February 2026.", d_feb26),
            ],
            "Did Elena drive to quieter and lower meadows in February 2026 than Marcus?",
            False,
        ),
        (
            "r25_c1_scoot_calmer_quieter_oceans_trap",
            [
                ("Elena scooted to calmer and quieter bays in February 2026.", d_feb26),
                ("Marcus scooted to tranquil and noisy oceans in February 2026.", d_feb26),
            ],
            "Did Elena scoot to calmer and quieter bays in February 2026 than Marcus?",
            True,
        ),
        (
            "r25_c2_trek_higher_ridges_vs_steep_pos",
            [
                ("Elena trekked to higher ridges in February 2026.", d_feb26),
                ("Marcus trekked to steep ridges in February 2026.", d_feb26),
            ],
            "Did Elena trek to higher ridges in February 2026 than Marcus?",
            False,
        ),
        (
            "r25_c2_dash_shorter_exits_swapped_trap",
            [
                ("Elena dashed to far exits in February 2026.", d_feb26),
                ("Marcus dashed to shorter exits in February 2026.", d_feb26),
            ],
            "Did Elena dash to shorter exits in February 2026 than Marcus?",
            True,
        ),
        (
            "r25_c3_try_gather_vs_forage_trap",
            [
                ("Elena tried to gather berries in February 2026.", d_feb26),
                ("Marcus tried to forage berries in February 2026.", d_feb26),
            ],
            "Did Elena try to gather berries in February 2026 than Marcus?",
            True,
        ),
        (
            "r25_c3_hope_gather_vs_forage_trap",
            [
                ("Elena hoped to gather berries in February 2026.", d_feb26),
                ("Marcus hoped to forage berries in February 2026.", d_feb26),
            ],
            "Did Elena hope to gather berries in February 2026 than Marcus?",
            True,
        ),
        (
            "r25_c3_plan_deliver_vs_dispatch_trap",
            [
                ("Elena planned to deliver parcels in February 2026.", d_feb26),
                ("Marcus planned to dispatch parcels in February 2026.", d_feb26),
            ],
            "Did Elena plan to deliver parcels in February 2026 than Marcus?",
            True,
        ),
        (
            "r25_c3_strive_recover_vs_restore_trap",
            [
                ("Elena strove to recover files in February 2026.", d_feb26),
                ("Marcus strove to restore files in February 2026.", d_feb26),
            ],
            "Did Elena strive to recover files in February 2026 than Marcus?",
            True,
        ),
        (
            "r25_c4_high_and_lower_seas_1date_pos",
            [
                ("Elena sailed through high and lower seas in February 2026.", d_feb26),
                ("Marcus sailed through rough and choppy seas in February 2026.", d_feb26),
            ],
            "Did Elena sail through high and lower seas in February 2026 than Marcus?",
            False,
        ),
        (
            "r25_c4_high_and_lower_seas_2date_split_trap",
            [
                ("Nora sailed through high and rough seas yesterday.", d_mar09),
                ("Nora sailed through calm and lower seas two weeks ago.", d_feb20),
            ],
            "Did Nora sail through high and lower seas in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_c4_high_and_lower_seas_neither_trap",
            [
                ("Elena sailed through high and rough seas in February 2026.", d_feb26),
                ("Marcus sailed through calm and choppy seas in February 2026.", d_feb26),
            ],
            "Did Elena sail through high and lower seas in February 2026 than Marcus?",
            True,
        ),
        # Cluster 2: Copular "well", "well <participle>", inanimate RHS "well", 2-date "better", copper canopy & silver awning
        (
            "r25_bugA_is_nora_well_vs_july_sick_1date_pos",
            [
                ("Nora is well in January 2026.", d_jan26),
                ("July is sick in January 2026.", d_jan26),
            ],
            "Is Nora well in January 2026 than July?",
            False,
        ),
        (
            "r25_bugA_was_nora_well_vs_july_sick_1date_pos",
            [
                ("Nora was well in January 2026.", d_jan26),
                ("July was sick in January 2026.", d_jan26),
            ],
            "Was Nora well in January 2026 than July?",
            False,
        ),
        (
            "r25_bugA_was_nora_well_vs_july_biked_1date_trap",
            [
                ("Nora was well in January 2026.", d_jan26),
                ("July biked in January 2026.", d_jan26),
            ],
            "Was Nora well in January 2026 than July?",
            True,
        ),
        (
            "r25_bugA_was_nora_sick_vs_july_well_1date_trap",
            [
                ("Nora was sick in January 2026.", d_jan26),
                ("July was well in January 2026.", d_jan26),
            ],
            "Was Nora well in January 2026 than July?",
            True,
        ),
        (
            "r25_bugA_was_nora_well_vs_sick_2date_pos",
            [
                ("Nora was well yesterday.", d_mar09),
                ("Nora was sick two weeks ago.", d_feb20),
            ],
            "Was Nora well in March 2026 than in February 2026?",
            False,
        ),
        (
            "r25_bugA_was_nora_sick_vs_well_2date_trap",
            [
                ("Nora was sick yesterday.", d_mar09),
                ("Nora was well two weeks ago.", d_feb20),
            ],
            "Was Nora well in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_bugA_was_nora_well_vs_ate_lunch_2date_trap",
            [
                ("Nora was well yesterday.", d_mar09),
                ("Nora ate lunch two weeks ago.", d_feb20),
            ],
            "Was Nora well in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_bugB1_nora_well_built_vs_poorly_built_1date_pos",
            [
                ("Nora was well built in January 2026.", d_jan26),
                ("July was poorly built in January 2026.", d_jan26),
            ],
            "Was Nora well built in January 2026 than July?",
            False,
        ),
        (
            "r25_bugB1_nora_poorly_built_vs_well_built_1date_trap",
            [
                ("Nora was poorly built in January 2026.", d_jan26),
                ("July was well built in January 2026.", d_jan26),
            ],
            "Was Nora well built in January 2026 than July?",
            True,
        ),
        (
            "r25_bugB1_nora_well_built_vs_poorly_painted_1date_trap",
            [
                ("Nora was well built in January 2026.", d_jan26),
                ("July was poorly painted in January 2026.", d_jan26),
            ],
            "Was Nora well built in January 2026 than July?",
            True,
        ),
        (
            "r25_bugB2_cabin_well_built_vs_poorly_built_2date_pos",
            [
                ("The cabin was well built yesterday.", d_mar09),
                ("The cabin was poorly built two weeks ago.", d_feb20),
            ],
            "Was the cabin well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "r25_bugB2_cabin_poorly_built_vs_well_built_2date_trap",
            [
                ("The cabin was poorly built yesterday.", d_mar09),
                ("The cabin was well built two weeks ago.", d_feb20),
            ],
            "Was the cabin well built in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_bugB3_cabin_well_built_than_shed_swapped_trap",
            [
                ("The cabin was poorly built in January 2026.", d_jan26),
                ("The shed was well built in January 2026.", d_jan26),
            ],
            "Was the cabin well built in January 2026 than the shed?",
            True,
        ),
        (
            "r25_bugB3_cabin_well_built_than_shed_pos",
            [
                ("The cabin was well built in January 2026.", d_jan26),
                ("The shed was poorly built in January 2026.", d_jan26),
            ],
            "Was the cabin well built in January 2026 than the shed?",
            False,
        ),
        (
            "r25_bugB_cabin_well_made_1date_pos",
            [
                ("The cabin was well made in January 2026.", d_jan26),
                ("The shed was poorly made in January 2026.", d_jan26),
            ],
            "Was the cabin well made in January 2026 than the shed?",
            False,
        ),
        (
            "r25_bugB_cabin_well_made_swapped_trap",
            [
                ("The cabin was poorly made in January 2026.", d_jan26),
                ("The shed was well made in January 2026.", d_jan26),
            ],
            "Was the cabin well made in January 2026 than the shed?",
            True,
        ),
        (
            "r25_bugB_cabin_well_kept_1date_pos",
            [
                ("The cabin was well kept in January 2026.", d_jan26),
                ("The shed was poorly kept in January 2026.", d_jan26),
            ],
            "Was the cabin well kept in January 2026 than the shed?",
            False,
        ),
        (
            "r25_bugB_nora_well_led_1date_pos",
            [
                ("Nora was well led in January 2026.", d_jan26),
                ("July was poorly led in January 2026.", d_jan26),
            ],
            "Was Nora well led in January 2026 than July?",
            False,
        ),
        (
            "r25_bugB_nora_well_known_1date_pos",
            [
                ("Nora was well known in January 2026.", d_jan26),
                ("July was poorly known in January 2026.", d_jan26),
            ],
            "Was Nora well known in January 2026 than July?",
            False,
        ),
        (
            "r25_bugB_nora_well_read_1date_pos",
            [
                ("Nora was well read in January 2026.", d_jan26),
                ("July was poorly read in January 2026.", d_jan26),
            ],
            "Was Nora well read in January 2026 than July?",
            False,
        ),
        (
            "r25_bugB_cabin_well_cut_1date_pos",
            [
                ("The cabin was well cut in January 2026.", d_jan26),
                ("The shed was poorly cut in January 2026.", d_jan26),
            ],
            "Was the cabin well cut in January 2026 than the shed?",
            False,
        ),
        (
            "r25_bugC_brick_well_dry_than_stone_well_adverb_trap",
            [
                ("The stone well dried in January 2026.", d_jan26),
                ("The brick dried well in January 2026.", d_jan26),
            ],
            "Did the brick well dry in January 2026 than the stone well?",
            True,
        ),
        (
            "r25_bugC_brick_well_dry_than_stone_well_pos",
            [
                ("The brick well dried in January 2026.", d_jan26),
                ("The stone well dried in January 2026.", d_jan26),
            ],
            "Did the brick well dry in January 2026 than the stone well?",
            False,
        ),
        (
            "r25_bugC_brick_well_dry_than_stone_dried_well_trap",
            [
                ("The brick well dried in January 2026.", d_jan26),
                ("The stone dried well in January 2026.", d_jan26),
            ],
            "Did the brick well dry in January 2026 than the stone well?",
            True,
        ),
        (
            "r25_fB_2date_better_scores_ruined_trap",
            [
                ("Nora ruined her scores yesterday.", d_mar09),
                ("Nora bettered her scores two weeks ago.", d_feb20),
            ],
            "Did Nora better her scores in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_fB_2date_better_scores_pos",
            [
                ("Nora bettered her scores yesterday.", d_mar09),
                ("Nora bettered her scores two weeks ago.", d_feb20),
            ],
            "Did Nora better her scores in March 2026 than in February 2026?",
            False,
        ),
        (
            "r25_fB_2date_sleep_better_ctrl_pos",
            [
                ("Nora slept better yesterday.", d_mar09),
                ("Nora slept poorly two weeks ago.", d_feb20),
            ],
            "Did Nora sleep better in March 2026 than in February 2026?",
            False,
        ),
        (
            "r25_f2_copper_canopy_calmer_vs_silver_trap",
            [
                ("Nora slept under a copper canopy calmer in January 2026.", d_jan26),
                ("July slept under a silver canopy calmer in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a copper canopy calmer in January 2026 than July?",
            True,
        ),
        (
            "r25_f2_copper_canopy_calmer_vs_worse_pos",
            [
                ("Nora slept under a copper canopy calmer in January 2026.", d_jan26),
                ("July slept under a copper canopy worse in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a copper canopy calmer in January 2026 than July?",
            False,
        ),
        (
            "r25_f4_silver_awning_calmer_vs_worse_pos",
            [
                ("Nora slept under a silver awning calmer in January 2026.", d_jan26),
                ("July slept under a silver awning worse in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a silver awning calmer in January 2026 than July?",
            False,
        ),
        (
            "r25_f4_silver_awning_calmer_vs_worse_swapped_trap",
            [
                ("Nora slept under a silver awning worse in January 2026.", d_jan26),
                ("July slept under a silver awning calmer in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a silver awning calmer in January 2026 than July?",
            True,
        ),
        (
            "r25_f4_copper_awning_calmer_vs_silver_trap",
            [
                ("Nora slept under a copper awning calmer in January 2026.", d_jan26),
                ("July slept under a silver awning calmer in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a copper awning calmer in January 2026 than July?",
            True,
        ),
        # Cluster 3: Open-class bug4d, new_bugE1-E3, new_bugF1
        (
            "r25_bug4d_open_bake_fresher_bread_trap",
            [
                ("Maya slept yesterday.", d_mar09),
                ("Maya baked fresher bread two weeks ago.", d_feb20),
            ],
            "Did Maya in March 2026 than bake fresher bread in February 2026?",
            True,
        ),
        (
            "r25_bug4d_open_bake_bread_no_er_trap",
            [
                ("Maya slept yesterday.", d_mar09),
                ("Maya baked bread two weeks ago.", d_feb20),
            ],
            "Did Maya in March 2026 than bake bread in February 2026?",
            True,
        ),
        (
            "r25_bug4d_open_kayak_intrans_trap",
            [
                ("Maya slept yesterday.", d_mar09),
                ("Maya kayaked two weeks ago.", d_feb20),
            ],
            "Did Maya in March 2026 than kayak in February 2026?",
            True,
        ),
        (
            "r25_e1_write_cleaner_than_paint_neater_walls_pos",
            [
                ("Nora wrote cleaner code yesterday.", d_mar09),
                ("Nora painted neater walls two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than paint neater walls in February 2026?",
            False,
        ),
        (
            "r25_e1_write_cleaner_than_paint_neater_walls_rhs_missing_trap",
            [
                ("Nora wrote cleaner code yesterday.", d_mar09),
                ("Nora painted messy walls two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than paint neater walls in February 2026?",
            True,
        ),
        (
            "r25_e1_write_code_than_bake_bread_no_er_pos",
            [
                ("Nora wrote code yesterday.", d_mar09),
                ("Nora baked bread two weeks ago.", d_feb20),
            ],
            "Did Nora write code in March 2026 than bake bread in February 2026?",
            False,
        ),
        (
            "r25_e1_damp_timber_non_verb_ctrl_pos",
            [
                ("Nora used firmer timber yesterday.", d_mar09),
                ("Nora used damp timber two weeks ago.", d_feb20),
            ],
            "Did Nora use firmer timber in March 2026 than damp timber in February 2026?",
            False,
        ),
        (
            "r25_e2_write_cleaner_than_write_neater_lhs_missing_trap",
            [
                ("Nora wrote code yesterday.", d_mar09),
                ("Nora wrote neater notes two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than write neater notes in February 2026?",
            True,
        ),
        (
            "r25_e3_write_cleaner_than_run_faster_lhs_missing_trap",
            [
                ("Nora wrote code yesterday.", d_mar09),
                ("Nora ran faster two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than run faster in February 2026?",
            True,
        ),
        (
            "r25_e3_rev_run_faster_than_write_cleaner_lhs_missing_trap",
            [
                ("Nora ran yesterday.", d_mar09),
                ("Nora wrote cleaner code two weeks ago.", d_feb20),
            ],
            "Did Nora run faster in March 2026 than write cleaner code in February 2026?",
            True,
        ),
        (
            "r25_e3_2date_run_faster_swapped_trap",
            [
                ("Nora ran yesterday.", d_mar09),
                ("Nora ran faster two weeks ago.", d_feb20),
            ],
            "Did Nora run faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_f1_2date_double_pp_steeper_quicker_wider_faster_pos",
            [
                (
                    "Nora biked over the steeper hill quicker and ran through the wider tunnel faster yesterday.",
                    d_mar09,
                ),
                (
                    "Nora biked over the flatter hill slower and ran through the narrow tunnel slower two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            False,
        ),
        (
            "r25_f1_2date_double_pp_swifter_brisker_pos",
            [
                (
                    "Nora biked over the steeper hill swifter and ran through the wider tunnel brisker yesterday.",
                    d_mar09,
                ),
                (
                    "Nora biked over the flatter hill slower and ran through the narrow tunnel slower two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora bike over the steeper hill swifter and run through the wider tunnel brisker in March 2026 than in February 2026?",
            False,
        ),
        (
            "r25_f1_1date_1vp_wider_tunnel_swifter_pos",
            [
                ("Nora ran through the wider tunnel swifter in January 2026.", d_jan26),
                ("July ran through the narrow tunnel slower in January 2026.", d_jan26),
            ],
            "Did Nora run through the wider tunnel swifter in January 2026 than July?",
            False,
        ),
        (
            "r25_f1_1date_1vp_wider_tunnel_faster_pos",
            [
                ("Nora ran through the wider tunnel faster in January 2026.", d_jan26),
                ("July ran through the narrow tunnel slower in January 2026.", d_jan26),
            ],
            "Did Nora run through the wider tunnel faster in January 2026 than July?",
            False,
        ),
        (
            "r25_f1_2date_double_pp_lost_steeper_trap",
            [
                (
                    "Nora biked over the flatter hill quicker and ran through the wider tunnel faster yesterday.",
                    d_mar09,
                ),
                (
                    "Nora biked over the steeper hill slower and ran through the narrow tunnel slower two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_f1_2date_double_pp_lost_wider_trap",
            [
                (
                    "Nora biked over the steeper hill quicker and ran through the narrow tunnel faster yesterday.",
                    d_mar09,
                ),
                (
                    "Nora biked over the flatter hill slower and ran through the wider tunnel slower two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_f1_2date_double_pp_lost_quicker_trap",
            [
                (
                    "Nora biked over the steeper hill slower and ran through the wider tunnel faster yesterday.",
                    d_mar09,
                ),
                (
                    "Nora biked over the flatter hill quicker and ran through the narrow tunnel slower two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_f1_2date_double_pp_lost_faster_trap",
            [
                (
                    "Nora biked over the steeper hill quicker and ran through the wider tunnel slower yesterday.",
                    d_mar09,
                ),
                (
                    "Nora biked over the flatter hill slower and ran through the narrow tunnel faster two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "r25_f1_1date_mountain_river_swim_swifter_trap",
            [
                ("Nora hiked along the mountain river and swam swifter in January 2026.", d_jan26),
                ("July hiked along the mountain creek and swam slower in January 2026.", d_jan26),
            ],
            "Did Nora hike along the mountain river and swim swifter in January 2026 than July?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r25_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()







@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r26_3backend_dual_tz_clusters123_audit_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 26 3-backend x Dual-TZ matrix covering Audit Defects A/B and Clusters 1-3."""
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Audit Defect A (Option B aligned): morphologically marked open-class PP nouns (1d & 2d) + preserves
        *[
            (
                f"r26_audit_a_along_water_swifter_{noun}_1d_trap",
                [
                    ("Clara ran along the water swifter in February 2026.", d_feb26),
                    (f"David ran along the {noun} swifter in February 2026.", d_feb26),
                ],
                "Did Clara run along the water swifter in February 2026 than David?",
                True,
            )
            for noun in ("gallery", "balcony", "marble", "station", "table", "canopy")
        ],
        (
            "r26_audit_a_over_timber_brisker_bakery_1d_trap",
            [
                ("Clara climbed over the timber brisker in February 2026.", d_feb26),
                ("David climbed over the bakery brisker in February 2026.", d_feb26),
            ],
            "Did Clara climb over the timber brisker in February 2026 than David?",
            True,
        ),
        (
            "r26_audit_a_under_shelter_calmer_junction_1d_trap",
            [
                ("Clara rested under the shelter calmer in February 2026.", d_feb26),
                ("David rested under the junction calmer in February 2026.", d_feb26),
            ],
            "Did Clara rest under the shelter calmer in February 2026 than David?",
            True,
        ),
        (
            "r26_audit_a_along_water_swifter_pavement_2d_trap",
            [
                ("Clara ran along the water swifter yesterday.", d_mar09),
                ("Clara ran along the pavement swifter two weeks ago.", d_feb20),
            ],
            "Did Clara run along the water swifter in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_audit_a_preserve_wider_river_vs_shallow_pos",
            [
                ("Clara ran along a wider river in February 2026.", d_feb26),
                ("David ran along a shallow river in February 2026.", d_feb26),
            ],
            "Did Clara run along a wider river in February 2026 than David?",
            False,
        ),
        (
            "r26_audit_a_preserve_firmer_cover_vs_soft_pos",
            [
                ("Nora slept under a firmer cover in January 2026.", d_jan26),
                ("July slept under a soft cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a firmer cover in January 2026 than July?",
            False,
        ),
        (
            "r26_audit_a_preserve_silver_canopy_calmer_worse_pos",
            [
                ("Nora slept under a silver canopy calmer in January 2026.", d_jan26),
                ("July slept under a silver canopy worse in January 2026.", d_jan26),
            ],
            "Did Nora sleep under a silver canopy calmer in January 2026 than July?",
            False,
        ),
        (
            "r26_audit_a_preserve_by_river_water_swifter_trap",
            [
                ("Nora hiked by river water swifter in January 2026.", d_jan26),
                ("July hiked by canal water swifter in January 2026.", d_jan26),
            ],
            "Did Nora hike by river water swifter in January 2026 than July?",
            True,
        ),
        # Audit Defect B: 2-date "well <irregular_participle>" across all 10 + traps
        (
            "r26_audit_b_parsley_well_cut_2d_pos",
            [
                ("The fresh parsley was well cut yesterday.", d_mar09),
                ("The fresh parsley was unevenly cut two weeks ago.", d_feb20),
            ],
            "Was the fresh parsley well cut in March 2026 than in February 2026?",
            False,
        ),
        *[
            (
                f"r26_audit_b_cabin_well_{part}_2d_pos",
                [
                    (f"The cabin was well {part} yesterday.", d_mar09),
                    (f"The cabin was poorly {part} two weeks ago.", d_feb20),
                ],
                f"Was the cabin well {part} in March 2026 than in February 2026?",
                False,
            )
            for part in (
                "cut",
                "read",
                "set",
                "split",
                "spread",
                "cast",
                "led",
                "put",
                "shut",
                "hit",
            )
        ],
        (
            "r26_audit_b_wood_very_well_split_2d_pos",
            [
                ("The wood was very well split yesterday.", d_mar09),
                ("The wood was unevenly split two weeks ago.", d_feb20),
            ],
            "Was the wood well split in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_audit_b_cabin_painted_vs_cut_2d_trap",
            [
                ("The cabin was painted yesterday.", d_mar09),
                ("The cabin was well cut two weeks ago.", d_feb20),
            ],
            "Was the cabin well cut in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_audit_b_cabin_neat_cut_noun_2d_trap",
            [
                ("The cabin had a neat cut yesterday.", d_mar09),
                ("The cabin was poorly cut two weeks ago.", d_feb20),
            ],
            "Was the cabin well cut in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_audit_b_stone_well_wrong_subj_2d_trap",
            [
                ("The stone well was poorly cut yesterday.", d_mar09),
                ("The cabin was well cut two weeks ago.", d_feb20),
            ],
            "Was the cabin well cut in March 2026 than in February 2026?",
            True,
        ),
        # Cluster 1: "to" motion infinitive guard & open-class coordinated PP / non-PP modifiers
        (
            "r26_c1_walk_to_deliver_trap",
            [
                ("Nora walked to deliver parcels in February 2026.", d_feb26),
                ("Maya walked to dispatch parcels in February 2026.", d_feb26),
            ],
            "Did Nora walk to deliver parcels in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_walk_to_discover_trap",
            [
                ("Nora walked to discover clues in February 2026.", d_feb26),
                ("Maya walked to invent clues in February 2026.", d_feb26),
            ],
            "Did Nora walk to discover clues in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_run_to_recover_trap",
            [
                ("Nora ran to recover files in February 2026.", d_feb26),
                ("Maya ran to delete files in February 2026.", d_feb26),
            ],
            "Did Nora run to recover files in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_walk_to_consider_trap",
            [
                ("Nora walked to consider options in February 2026.", d_feb26),
                ("Maya walked to reject options in February 2026.", d_feb26),
            ],
            "Did Nora walk to consider options in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_walk_to_offer_trap",
            [
                ("Nora walked to offer help in February 2026.", d_feb26),
                ("Maya walked to refuse help in February 2026.", d_feb26),
            ],
            "Did Nora walk to offer help in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_run_to_enter_inflected_trap",
            [
                ("Nora ran to enter rooms in February 2026.", d_feb26),
                ("Maya entered rooms in February 2026.", d_feb26),
            ],
            "Did Nora run to enter rooms in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_walk_to_better_overlooks_trap",
            [
                ("Nora walked to better overlooks in February 2026.", d_feb26),
                ("Maya walked to inspect overlooks in February 2026.", d_feb26),
            ],
            "Did Nora walk to better overlooks in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_walk_to_lower_ledges_pos",
            [
                ("Nora walked to lower ledges in February 2026.", d_feb26),
                ("Maya walked to higher ledges in February 2026.", d_feb26),
            ],
            "Did Nora walk to lower ledges in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_bike_to_better_trails_pos",
            [
                ("Nora biked to better trails in February 2026.", d_feb26),
                ("Maya biked to worse trails in February 2026.", d_feb26),
            ],
            "Did Nora bike to better trails in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_run_to_further_trails_pos",
            [
                ("Nora ran to further trails in February 2026.", d_feb26),
                ("Maya ran to nearer trails in February 2026.", d_feb26),
            ],
            "Did Nora run to further trails in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_hike_to_higher_ridges_pos",
            [
                ("Nora hiked to higher ridges in February 2026.", d_feb26),
                ("Maya hiked to steep ridges in February 2026.", d_feb26),
            ],
            "Did Nora hike to higher ridges in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_walk_to_longer_trails_pos",
            [
                ("Nora walked to longer trails in February 2026.", d_feb26),
                ("Maya walked to short trails in February 2026.", d_feb26),
            ],
            "Did Nora walk to longer trails in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_sail_steep_lower_waves_pos",
            [
                ("Nora sailed through steep and lower waves in February 2026.", d_feb26),
                ("Maya sailed through calm and gentle waves in February 2026.", d_feb26),
            ],
            "Did Nora sail through steep and lower waves in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_sail_deep_lower_canals_pos",
            [
                ("Elena sailed through deep and lower canals in February 2026.", d_feb26),
                ("Marcus sailed through shallow and high canals in February 2026.", d_feb26),
            ],
            "Did Elena sail through deep and lower canals in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_sail_deep_calmer_bays_1d_pos",
            [
                ("Elena sailed through deep and calmer bays in February 2026.", d_feb26),
                ("Marcus sailed through shallow and rough bays in February 2026.", d_feb26),
            ],
            "Did Elena sail through deep and calmer bays in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_sail_deep_calmer_bays_2d_pos",
            [
                ("Nora sailed through deep and calmer bays yesterday.", d_mar09),
                ("Nora sailed through deep and rough bays two weeks ago.", d_feb20),
            ],
            "Did Nora sail through deep and calmer bays in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c1_hike_along_steep_wider_pos",
            [
                ("Elena hiked along steep and wider trails in February 2026.", d_feb26),
                ("Marcus hiked along flat and narrow trails in February 2026.", d_feb26),
            ],
            "Did Elena hike along steep and wider trails in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_hike_on_steep_calmer_pos",
            [
                ("Elena hiked on steep and calmer trails in February 2026.", d_feb26),
                ("Marcus hiked on flat and rough trails in February 2026.", d_feb26),
            ],
            "Did Elena hike on steep and calmer trails in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_hike_on_steep_lower_pos",
            [
                ("Elena hiked on steep and lower trails in February 2026.", d_feb26),
                ("Marcus hiked on flat and rough trails in February 2026.", d_feb26),
            ],
            "Did Elena hike on steep and lower trails in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_swim_quiet_faster_pos",
            [
                ("Elena swam in quiet and faster streams in February 2026.", d_feb26),
                ("Marcus swam in loud and slow streams in February 2026.", d_feb26),
            ],
            "Did Elena swim in quiet and faster streams in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_walk_over_wide_shorter_pos",
            [
                ("Elena walked over wide and shorter bridges in February 2026.", d_feb26),
                ("Marcus walked over narrow and long bridges in February 2026.", d_feb26),
            ],
            "Did Elena walk over wide and shorter bridges in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_hike_to_steep_calmer_pos",
            [
                ("Elena hiked to steep and calmer trails in February 2026.", d_feb26),
                ("Marcus hiked to flat and rough trails in February 2026.", d_feb26),
            ],
            "Did Elena hike to steep and calmer trails in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_hike_to_steep_lower_pos",
            [
                ("Elena hiked to steep and lower trails in February 2026.", d_feb26),
                ("Marcus hiked to flat and rough trails in February 2026.", d_feb26),
            ],
            "Did Elena hike to steep and lower trails in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_build_steep_lower_nonpp_pos",
            [
                ("Elena built steep and lower trails in February 2026.", d_feb26),
                ("Marcus built flat and rough trails in February 2026.", d_feb26),
            ],
            "Did Elena build steep and lower trails in February 2026 than Marcus?",
            False,
        ),
        (
            "r26_c1_bike_to_lower_better_vs_flat_steep_pos",
            [
                ("Nora biked to lower and better trails in February 2026.", d_feb26),
                ("Maya biked to flat and steep trails in February 2026.", d_feb26),
            ],
            "Did Nora bike to lower and better trails in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_unseen_bright_crisp_wider_pos",
            [
                ("Nora walked along bright, crisp, and wider paths in February 2026.", d_feb26),
                ("Maya walked along dark, damp, and narrow paths in February 2026.", d_feb26),
            ],
            "Did Nora walk along bright, crisp, and wider paths in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_unseen_tall_lower_nonpp_pos",
            [
                ("Nora built tall and lower towers in February 2026.", d_feb26),
                ("Maya built short and wide towers in February 2026.", d_feb26),
            ],
            "Did Nora build tall and lower towers in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_unseen_calmer_dry_caves_rev_pos",
            [
                ("Nora walked through calmer and dry caves in February 2026.", d_feb26),
                ("Maya walked through loud and damp caves in February 2026.", d_feb26),
            ],
            "Did Nora walk through calmer and dry caves in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_unseen_wider_taller_vs_deep_pos",
            [
                ("Nora built wider and taller walls in February 2026.", d_feb26),
                ("Maya built wider and deep walls in February 2026.", d_feb26),
            ],
            "Did Nora build wider and taller walls in February 2026 than Maya?",
            False,
        ),
        (
            "r26_c1_trap_river_buy_timber_2d",
            [
                ("Nora hiked along the river and bought timber yesterday.", d_mar09),
                ("Nora hiked along the river and painted fences two weeks ago.", d_feb20),
            ],
            "Did Nora hike along the river and buy timber in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c1_trap_canals_lower_sails",
            [
                ("Nora sailed through canals and lowered sails in February 2026.", d_feb26),
                ("Maya sailed through canals and raised sails in February 2026.", d_feb26),
            ],
            "Did Nora sail through canals and lower sails in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_trap_the_canal_lower_sails",
            [
                ("Nora sailed through the canal and lowered sails in February 2026.", d_feb26),
                ("Maya sailed through the canal and raised sails in February 2026.", d_feb26),
            ],
            "Did Nora sail through the canal and lower sails in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_trap_trails_build_bridges",
            [
                ("Nora walked to trails and built bridges in February 2026.", d_feb26),
                ("Maya walked to trails and painted bridges in February 2026.", d_feb26),
            ],
            "Did Nora walk to trails and build bridges in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_trap_boat_lower_sails",
            [
                ("Nora built a boat and lowered sails in February 2026.", d_feb26),
                ("Maya built a boat and raised sails in February 2026.", d_feb26),
            ],
            "Did Nora build a boat and lower sails in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_trap_code_lower_costs",
            [
                ("Nora wrote code and lowered costs in February 2026.", d_feb26),
                ("Maya wrote code and raised costs in February 2026.", d_feb26),
            ],
            "Did Nora write code and lower costs in February 2026 than Maya?",
            True,
        ),
        (
            "r26_c1_trap_steep_lower_neither",
            [
                ("Elena sailed through steep and rough waves in February 2026.", d_feb26),
                ("Marcus sailed through calm and gentle waves in February 2026.", d_feb26),
            ],
            "Did Elena sail through steep and lower waves in February 2026 than Marcus?",
            True,
        ),
        (
            "r26_c1_trap_steep_lower_swapped",
            [
                ("Elena sailed through calm and gentle waves in February 2026.", d_feb26),
                ("Marcus sailed through steep and lower waves in February 2026.", d_feb26),
            ],
            "Did Elena sail through steep and lower waves in February 2026 than Marcus?",
            True,
        ),
        (
            "r26_c1_trap_steep_calmer_wrong_head",
            [
                ("Elena sailed through steep and calmer bays in February 2026.", d_feb26),
                ("Marcus sailed through shallow and rough oceans in February 2026.", d_feb26),
            ],
            "Did Elena sail through steep and calmer bays in February 2026 than Marcus?",
            True,
        ),
        (
            "r26_c1_trap_mountain_river_swim_swifter",
            [
                ("Nora hiked along the mountain river and swam swifter in February 2026.", d_feb26),
                ("Maya hiked along the mountain creek and swam swifter in February 2026.", d_feb26),
            ],
            "Did Nora hike along the mountain river and swim swifter in February 2026 than Maya?",
            True,
        ),
        # Cluster 2: 2-date framing swapped traps, df_c==0 elliptic/person-RHS, stone well at noon, copular well cut/dug/built/set/lit
        (
            "r26_c2_run_longer_swapped_trap",
            [
                ("Nora ran yesterday.", d_mar09),
                ("Nora ran longer two weeks ago.", d_feb20),
            ],
            "Did Nora run longer in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c2_sleep_better_swapped_trap",
            [
                ("Nora slept yesterday.", d_mar09),
                ("Nora slept better two weeks ago.", d_feb20),
            ],
            "Did Nora sleep better in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c2_hike_further_swapped_trap",
            [
                ("Nora hiked yesterday.", d_mar09),
                ("Nora hiked further two weeks ago.", d_feb20),
            ],
            "Did Nora hike further in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c2_walk_longer_than_run_faster_trap",
            [
                ("Nora walked yesterday.", d_mar09),
                ("Nora ran faster two weeks ago.", d_feb20),
            ],
            "Did Nora walk longer in March 2026 than run faster in February 2026?",
            True,
        ),
        (
            "r26_c2_sleep_better_well_vs_poorly_pos",
            [
                ("Nora slept well yesterday.", d_mar09),
                ("Nora slept poorly two weeks ago.", d_feb20),
            ],
            "Did Nora sleep better in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c2_run_longer_numeric_pos",
            [
                ("Nora ran 10 miles yesterday.", d_mar09),
                ("Nora ran 5 miles two weeks ago.", d_feb20),
            ],
            "Did Nora run longer in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c2_df0_elliptic_plain_trap",
            [
                ("Nora wrote code yesterday.", d_mar09),
                ("Nora wrote code two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c2_df0_elliptic_both_clean_trap",
            [
                ("Nora wrote clean code yesterday.", d_mar09),
                ("Nora wrote clean code two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c2_df0_elliptic_swapped_clean_trap",
            [
                ("Nora wrote code yesterday.", d_mar09),
                ("Nora wrote clean code two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c2_df0_person_rhs_plain_trap",
            [
                ("Nora wrote code yesterday.", d_mar09),
                ("Alice wrote code two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than Alice did in February 2026?",
            True,
        ),
        (
            "r26_c2_df0_run_faster_plain_trap",
            [
                ("Nora ran yesterday.", d_mar09),
                ("Nora ran two weeks ago.", d_feb20),
            ],
            "Did Nora run faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c2_df0_elliptic_clean_vs_messy_pos",
            [
                ("Nora wrote clean code yesterday.", d_mar09),
                ("Nora wrote messy code two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c2_df0_fresher_bread_fresh_vs_stale_pos",
            [
                ("Nora baked fresh bread yesterday.", d_mar09),
                ("Alice baked stale bread two weeks ago.", d_feb20),
            ],
            "Did Nora bake fresher bread in March 2026 than Alice did in February 2026?",
            False,
        ),
        (
            "r26_c2_df0_carefully_vs_sloppily_pos",
            [
                ("Nora wrote code carefully yesterday.", d_mar09),
                ("Nora wrote code sloppily two weeks ago.", d_feb20),
            ],
            "Did Nora write cleaner code in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c2_stone_well_at_noon_trap",
            [
                ("The stone well dried at noon in January 2026.", d_jan26),
                ("The brick dried well at noon in January 2026.", d_jan26),
            ],
            "Did the brick well dry in January 2026 than the stone well at noon?",
            True,
        ),
        (
            "r26_c2_stone_well_at_noon_pos",
            [
                ("The brick well dried at noon in January 2026.", d_jan26),
                ("The stone well dried at noon in January 2026.", d_jan26),
            ],
            "Did the brick well dry in January 2026 than the stone well at noon?",
            False,
        ),
        (
            "r26_c2_stone_well_near_woods_pos",
            [
                ("The brick well dried near the woods in January 2026.", d_jan26),
                ("The stone well dried near the woods in January 2026.", d_jan26),
            ],
            "Did the brick well dry in January 2026 than the stone well near the woods?",
            False,
        ),
        (
            "r26_c2_cop_stone_well_cut_trap",
            [
                ("The stone well was poorly cut in January 2026.", d_jan26),
                ("The brick well was well cut in January 2026.", d_jan26),
            ],
            "Was the stone well cut in January 2026 than the brick well?",
            True,
        ),
        *[
            (
                f"r26_c2_cop_stone_well_{part}_trap",
                [
                    (f"The stone well was poorly {part} in January 2026.", d_jan26),
                    (f"The brick well was well {part} in January 2026.", d_jan26),
                ],
                f"Was the stone well {part} in January 2026 than the brick well?",
                True,
            )
            for part in ("dug", "built", "set", "lit")
        ],
        (
            "r26_c2_cop_stone_well_well_cut_swapped_trap",
            [
                ("The stone well was poorly cut in January 2026.", d_jan26),
                ("The brick well was well cut in January 2026.", d_jan26),
            ],
            "Was the stone well well cut in January 2026 than the brick well?",
            True,
        ),
        (
            "r26_c2_cop_stone_well_well_cut_pos",
            [
                ("The stone well was well cut in January 2026.", d_jan26),
                ("The brick well was poorly cut in January 2026.", d_jan26),
            ],
            "Was the stone well well cut in January 2026 than the brick well?",
            False,
        ),
        (
            "r26_c2_cop_granite_well_well_lit_2d_pos",
            [
                ("The granite well was well lit yesterday.", d_mar09),
                ("The granite well was poorly lit two weeks ago.", d_feb20),
            ],
            "Was the granite well well lit in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c2_cop_granite_well_well_lit_2d_trap",
            [
                ("The granite well was poorly lit yesterday.", d_mar09),
                ("The granite well was well lit two weeks ago.", d_feb20),
            ],
            "Was the granite well well lit in March 2026 than in February 2026?",
            True,
        ),
        # Cluster 3: Cross-VP post-PP -er, directional prepositions, double-PP -er head nouns
        (
            "r26_c3_row_calmer_lake_swifter_hike_up_ridge_brisker_pos",
            [
                (
                    "Nora rowed across the calmer lake swifter and hiked up the steeper ridge brisker yesterday.",
                    d_mar09,
                ),
                (
                    "Nora rowed across the rougher lake slower and hiked up the flatter ridge slower two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora row across the calmer lake swifter and hike up the steeper ridge brisker in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c3_row_calmer_lake_swifter_hike_up_lost_swifter_trap",
            [
                (
                    "Nora rowed across the calmer lake slower and hiked up the steeper ridge brisker yesterday.",
                    d_mar09,
                ),
                (
                    "Nora rowed across the rougher lake swifter and hiked up the flatter ridge slower two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora row across the calmer lake swifter and hike up the steeper ridge brisker in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c3_bike_steeper_hill_quicker_swim_swifter_pos",
            [
                ("Nora biked over the steeper hill quicker and swam swifter yesterday.", d_mar09),
                ("Nora biked over the flatter hill slower and swam slower two weeks ago.", d_feb20),
            ],
            "Did Nora bike over the steeper hill quicker and swim swifter in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c3_bike_steeper_hill_swifter_build_wider_tunnel_pos",
            [
                ("Nora biked over the steeper hill swifter and built a wider tunnel yesterday.", d_mar09),
                ("Nora biked over the flatter hill slower and built a narrow tunnel two weeks ago.", d_feb20),
            ],
            "Did Nora bike over the steeper hill swifter and build a wider tunnel in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c3_bike_steeper_hill_swifter_swim_wider_river_brisker_pos",
            [
                (
                    "Nora biked over the steeper hill swifter and swam across the wider river brisker yesterday.",
                    d_mar09,
                ),
                (
                    "Nora biked over the flatter hill slower and swam across the narrow river slower two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora bike over the steeper hill swifter and swim across the wider river brisker in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c3_bike_steeper_hill_swifter_climb_up_taller_ladder_faster_pos",
            [
                (
                    "Nora biked over the steeper hill swifter and climbed up the taller ladder faster yesterday.",
                    d_mar09,
                ),
                (
                    "Nora biked over the flatter hill slower and climbed up the shorter ladder slower two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora bike over the steeper hill swifter and climb up the taller ladder faster in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c3_climb_up_taller_ladder_faster_vs_fast_pos",
            [
                ("Nora climbed up the taller ladder faster yesterday.", d_mar09),
                ("Nora climbed up the shorter ladder fast two weeks ago.", d_feb20),
            ],
            "Did Nora climb up the taller ladder faster in March 2026 than in February 2026?",
            False,
        ),
        (
            "r26_c3_bike_steeper_hill_swifter_climb_up_taller_ladder_lost_faster_trap",
            [
                (
                    "Nora biked over the steeper hill swifter and climbed up the taller ladder slower yesterday.",
                    d_mar09,
                ),
                (
                    "Nora biked over the flatter hill slower and climbed up the shorter ladder faster two weeks ago.",
                    d_feb20,
                ),
            ],
            "Did Nora bike over the steeper hill swifter and climb up the taller ladder faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "r26_c3_swim_across_wider_river_brisker_1d_pos",
            [
                ("Nora swam across the wider river brisker in January 2026.", d_jan26),
                ("July swam across the narrow river slower in January 2026.", d_jan26),
            ],
            "Did Nora swim across the wider river brisker in January 2026 than July?",
            False,
        ),
        (
            "r26_c3_along_mountain_river_and_swim_no_adv_trap",
            [
                ("Nora hiked along the mountain river and swam in January 2026.", d_jan26),
                ("July hiked along the mountain creek and swam in January 2026.", d_jan26),
            ],
            "Did Nora hike along the mountain river and swim in January 2026 than July?",
            True,
        ),
        (
            "r26_c3_by_river_water_vs_juice_no_adv_trap",
            [
                ("Nora hiked by river water in January 2026.", d_jan26),
                ("July hiked by river juice in January 2026.", d_jan26),
            ],
            "Did Nora hike by river water in January 2026 than July?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r26_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()






@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r27_3backend_dual_tz_option_b_and_clusters123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 27 3-backend x Dual-TZ matrix covering Option B Guard 2 and Clusters 1-3."""
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster 1: Disyllabic -er motion infinitives vs destination PPs
        (
            "c1_d1_walk_render_aid_1d_trap",
            [
                ("Nora walked to render aid in February 2026.", d_feb26),
                ("Maya walked to refuse aid in February 2026.", d_feb26),
            ],
            "Did Nora walk to render aid in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d1_walk_render_aid_2d_trap",
            [
                ("Nora walked to render aid yesterday.", d_mar09),
                ("Nora walked to refuse aid two weeks ago.", d_feb20),
            ],
            "Did Nora walk to render aid in March 2026 than in February 2026?",
            True,
        ),
        (
            "c1_d1_run_gather_supplies_1d_trap",
            [
                ("Nora ran to gather supplies in February 2026.", d_feb26),
                ("Maya ran to scatter supplies in February 2026.", d_feb26),
            ],
            "Did Nora run to gather supplies in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d1_run_gather_supplies_2d_trap",
            [
                ("Nora ran to gather supplies yesterday.", d_mar09),
                ("Nora ran to scatter supplies two weeks ago.", d_feb20),
            ],
            "Did Nora run to gather supplies in March 2026 than in February 2026?",
            True,
        ),
        (
            "c1_d1_run_enter_rooms_1d_trap",
            [
                ("Nora ran to enter rooms in February 2026.", d_feb26),
                ("Maya ran to leave rooms in February 2026.", d_feb26),
            ],
            "Did Nora run to enter rooms in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d1_walk_alter_plans_1d_trap",
            [
                ("Nora walked to alter plans in February 2026.", d_feb26),
                ("Maya walked to keep plans in February 2026.", d_feb26),
            ],
            "Did Nora walk to alter plans in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d1_walk_filter_water_1d_trap",
            [
                ("Nora walked to filter water in February 2026.", d_feb26),
                ("Maya walked to dump water in February 2026.", d_feb26),
            ],
            "Did Nora walk to filter water in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d1_walk_muster_troops_trap",
            [
                ("Nora walked to muster troops in February 2026.", d_feb26),
                ("Maya walked to deploy troops in February 2026.", d_feb26),
            ],
            "Did Nora walk to muster troops in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d1_coord_render_vs_refuse_alter_trap",
            [
                ("Nora walked to render and alter plans in February 2026.", d_feb26),
                ("Maya walked to refuse and alter plans in February 2026.", d_feb26),
            ],
            "Did Nora walk to render and alter plans in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d1_walk_lower_ledges_pos",
            [
                ("Nora walked to lower ledges in February 2026.", d_feb26),
                ("Maya walked to higher ledges in February 2026.", d_feb26),
            ],
            "Did Nora walk to lower ledges in February 2026 than Maya?",
            False,
        ),
        (
            "c1_d1_hike_higher_ridges_steep_pos",
            [
                ("Nora hiked to higher ridges in February 2026.", d_feb26),
                ("Maya hiked to steep ridges in February 2026.", d_feb26),
            ],
            "Did Nora hike to higher ridges in February 2026 than Maya?",
            False,
        ),
        (
            "c1_d1_walk_longer_trails_short_pos",
            [
                ("Nora walked to longer trails in February 2026.", d_feb26),
                ("Maya walked to short trails in February 2026.", d_feb26),
            ],
            "Did Nora walk to longer trails in February 2026 than Maya?",
            False,
        ),
        (
            "c1_d1_bike_better_trails_worse_pos",
            [
                ("Nora biked to better trails in February 2026.", d_feb26),
                ("Maya biked to worse trails in February 2026.", d_feb26),
            ],
            "Did Nora bike to better trails in February 2026 than Maya?",
            False,
        ),
        (
            "c1_d1_sail_calmer_bays_rough_pos",
            [
                ("Nora sailed to calmer bays in February 2026.", d_feb26),
                ("Maya sailed to rough bays in February 2026.", d_feb26),
            ],
            "Did Nora sail to calmer bays in February 2026 than Maya?",
            False,
        ),
        (
            "c1_d1_sail_the_calmer_bays_pos",
            [
                ("Nora sailed to the calmer bays in February 2026.", d_feb26),
                ("Maya sailed to the rough bays in February 2026.", d_feb26),
            ],
            "Did Nora sail to the calmer bays in February 2026 than Maya?",
            False,
        ),
        (
            "c1_d1_bike_lower_better_flat_steep_pos",
            [
                ("Nora biked to lower and better trails in February 2026.", d_feb26),
                ("Maya biked to flat and steep trails in February 2026.", d_feb26),
            ],
            "Did Nora bike to lower and better trails in February 2026 than Maya?",
            False,
        ),
        (
            "c1_d1_drive_to_paved_wider_roads_pos",
            [
                ("Elena drove to paved and wider roads in February 2026.", d_feb26),
                ("Marcus drove to dirt and narrow roads in February 2026.", d_feb26),
            ],
            "Did Elena drive to paved and wider roads in February 2026 than Marcus?",
            False,
        ),
        # Cluster 1: Coordinated -ed participial positive adjectives
        (
            "c1_d2_on_paved_wider_1d_pos",
            [
                ("Elena drove on paved and wider roads in February 2026.", d_feb26),
                ("Marcus drove on dirt and narrow roads in February 2026.", d_feb26),
            ],
            "Did Elena drive on paved and wider roads in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_on_shaded_cooler_1d_pos",
            [
                ("Elena walked on shaded and cooler paths in February 2026.", d_feb26),
                ("Marcus walked on sunny and warm paths in February 2026.", d_feb26),
            ],
            "Did Elena walk on shaded and cooler paths in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_along_shaded_wider_1d_pos",
            [
                ("Elena hiked along shaded and wider trails in February 2026.", d_feb26),
                ("Marcus hiked along sunny and narrow trails in February 2026.", d_feb26),
            ],
            "Did Elena hike along shaded and wider trails in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_along_curved_wider_1d_pos",
            [
                ("Elena biked along curved and wider paths in February 2026.", d_feb26),
                ("Marcus biked along straight and narrow paths in February 2026.", d_feb26),
            ],
            "Did Elena bike along curved and wider paths in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_along_paved_wider_1d_pos",
            [
                ("Elena drove along paved and wider roads in February 2026.", d_feb26),
                ("Marcus drove along dirt and narrow roads in February 2026.", d_feb26),
            ],
            "Did Elena drive along paved and wider roads in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_nonpp_build_paved_lower_pos",
            [
                ("Elena built paved and lower roads in February 2026.", d_feb26),
                ("Marcus built dirt and high roads in February 2026.", d_feb26),
            ],
            "Did Elena build paved and lower roads in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_rev_on_wider_paved_pos",
            [
                ("Elena drove on wider and paved roads in February 2026.", d_feb26),
                ("Marcus drove on narrow and dirt roads in February 2026.", d_feb26),
            ],
            "Did Elena drive on wider and paved roads in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_rev_build_wider_paved_pos",
            [
                ("Elena built wider and paved roads in February 2026.", d_feb26),
                ("Marcus built narrow and stained roads in February 2026.", d_feb26),
            ],
            "Did Elena build wider and paved roads in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_3mod_paved_shaded_wider_pos",
            [
                ("Elena drove on paved, shaded, and wider roads in February 2026.", d_feb26),
                ("Marcus drove on dirt, sunny, and narrow roads in February 2026.", d_feb26),
            ],
            "Did Elena drive on paved, shaded, and wider roads in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_4char_dyed_wider_pos",
            [
                ("Elena walked on dyed and wider cloth in February 2026.", d_feb26),
                ("Marcus walked on plain and narrow cloth in February 2026.", d_feb26),
            ],
            "Did Elena walk on dyed and wider cloth in February 2026 than Marcus?",
            False,
        ),
        (
            "c1_d2_2d_paved_wider_pos",
            [
                ("Nora drove on paved and wider roads yesterday.", d_mar09),
                ("Nora drove on paved and narrow roads two weeks ago.", d_feb20),
            ],
            "Did Nora drive on paved and wider roads in March 2026 than in February 2026?",
            False,
        ),
        (
            "c1_d2_vp_trap_painted_fences",
            [
                ("Nora hiked along the river and painted fences in February 2026.", d_feb26),
                ("Maya hiked along the river and stained fences in February 2026.", d_feb26),
            ],
            "Did Nora hike along the river and paint fences in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d2_vp_trap_built_bridges",
            [
                ("Nora walked to trails and built bridges in February 2026.", d_feb26),
                ("Maya walked to trails and painted bridges in February 2026.", d_feb26),
            ],
            "Did Nora walk to trails and build bridges in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d2_vp_trap_lowered_sails",
            [
                ("Nora sailed through canals and lowered sails in February 2026.", d_feb26),
                ("Maya sailed through canals and raised sails in February 2026.", d_feb26),
            ],
            "Did Nora sail through canals and lower sails in February 2026 than Maya?",
            True,
        ),
        (
            "c1_d2_vp_trap_ran_swifter_painted",
            [
                ("Nora ran swifter and stained fences yesterday.", d_mar09),
                ("Nora ran slower and painted fences two weeks ago.", d_feb20),
            ],
            "Did Nora run swifter and paint fences in March 2026 than in February 2026?",
            True,
        ),
        # Cluster 1: _is_finite_verb_use "two weeks ago"
        (
            "c1_d3_clara_reef_cramped_cabin_2w_pos",
            [
                ("Clara sailed past the narrower reef swifter and painted a wider cabin yesterday.", d_mar09),
                ("Clara sailed past the broad reef slower and painted a cramped cabin two weeks ago.", d_feb20),
            ],
            "Did Clara sail past the narrower reef swifter and paint a wider cabin in March 2026 than in February 2026?",
            False,
        ),
        (
            "c1_d3_nora_sealed_tunnel_2w_pos",
            [
                ("Nora built a wider tunnel yesterday.", d_mar09),
                ("Nora built a sealed tunnel two weeks ago.", d_feb20),
            ],
            "Did Nora build a wider tunnel in March 2026 than in February 2026?",
            False,
        ),
        (
            "c1_d3_locked_camp_2w_pos",
            [
                ("Nora built a wider camp yesterday.", d_mar09),
                ("Nora built a locked camp two weeks ago.", d_feb20),
            ],
            "Did Nora build a wider camp in March 2026 than in February 2026?",
            False,
        ),
        (
            "c1_d3_plural_sealed_camps_2w_pos",
            [
                ("Nora built wider camps yesterday.", d_mar09),
                ("Nora built sealed camps two weeks ago.", d_feb20),
            ],
            "Did Nora build wider camps in March 2026 than in February 2026?",
            False,
        ),
        (
            "c1_d3_swapped_cabin_trap",
            [
                ("Clara sailed past the narrower reef swifter and painted a cramped cabin yesterday.", d_mar09),
                ("Clara sailed past the broad reef slower and painted a wider cabin two weeks ago.", d_feb20),
            ],
            "Did Clara sail past the narrower reef swifter and paint a wider cabin in March 2026 than in February 2026?",
            True,
        ),
        # Cluster 2: Audit Defect B (degree adverbs + "well" in query+hit), linking verbs, deeper well, framing/polarity
        (
            "c2_audit_b_oak_beam_very_well_split_2d_pos",
            [
                ("The oak beam was very well split yesterday.", d_mar09),
                ("The oak beam was unevenly split two weeks ago.", d_feb20),
            ],
            "Was the oak beam very well split in March 2026 than in February 2026?",
            False,
        ),
        (
            "c2_audit_b_oak_beam_very_well_split_2d_trap",
            [
                ("The oak beam was unevenly split yesterday.", d_mar09),
                ("The oak beam was very well split two weeks ago.", d_feb20),
            ],
            "Was the oak beam very well split in March 2026 than in February 2026?",
            True,
        ),
        *[
            (
                f"c2_audit_b_parsley_{adv}_well_cut_2d_pos",
                [
                    (f"The fresh parsley was {adv} well cut yesterday.", d_mar09),
                    ("The fresh parsley was unevenly cut two weeks ago.", d_feb20),
                ],
                f"Was the fresh parsley {adv} well cut in March 2026 than in February 2026?",
                False,
            )
            for adv in ("quite", "fairly", "so")
        ],
        (
            "c2_audit_b_stone_well_very_well_built_2d_pos",
            [
                ("The stone well was very well built yesterday.", d_mar09),
                ("The stone well was poorly built two weeks ago.", d_feb20),
            ],
            "Was the stone well very well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c2_audit_b_stone_well_very_well_built_2d_trap",
            [
                ("The stone well was poorly built yesterday.", d_mar09),
                ("The stone well was very well built two weeks ago.", d_feb20),
            ],
            "Was the stone well very well built in March 2026 than in February 2026?",
            True,
        ),
        (
            "c2_audit_b_stone_well_very_well_cut_1d_pos",
            [
                ("The stone well was very well cut in January 2026.", d_jan26),
                ("The brick well was poorly cut in January 2026.", d_jan26),
            ],
            "Was the stone well very well cut in January 2026 than the brick well?",
            False,
        ),
        (
            "c2_audit_b_stone_well_very_well_cut_1d_trap",
            [
                ("The stone well was poorly cut in January 2026.", d_jan26),
                ("The brick well was very well cut in January 2026.", d_jan26),
            ],
            "Was the stone well very well cut in January 2026 than the brick well?",
            True,
        ),
        (
            "c2_letter_seem_well_written_2d_pos",
            [
                ("The letter seemed well written yesterday.", d_mar09),
                ("The letter seemed poorly written two weeks ago.", d_feb20),
            ],
            "Did the letter seem well written in March 2026 than in February 2026?",
            False,
        ),
        (
            "c2_letter_seem_well_written_2d_trap",
            [
                ("The letter seemed poorly written yesterday.", d_mar09),
                ("The letter seemed well written two weeks ago.", d_feb20),
            ],
            "Did the letter seem well written in March 2026 than in February 2026?",
            True,
        ),
        *[
            (
                f"c2_poster_{v_base}_well_drawn_2d_pos",
                [
                    (f"The poster {v_past} well drawn yesterday.", d_mar09),
                    (f"The poster {v_past} poorly drawn two weeks ago.", d_feb20),
                ],
                f"Did the poster {v_base} well drawn in March 2026 than in February 2026?",
                False,
            )
            for v_base, v_past in (
                ("seem", "seemed"),
                ("look", "looked"),
                ("feel", "felt"),
                ("remain", "remained"),
                ("stay", "stayed"),
                ("become", "became"),
            )
        ],
        (
            "c2_letter_seem_well_written_1d_pos",
            [
                ("The letter seemed well written in January 2026.", d_jan26),
                ("The memo seemed poorly written in January 2026.", d_jan26),
            ],
            "Did the letter seem well written in January 2026 than the memo?",
            False,
        ),
        (
            "c2_letter_seem_well_written_1d_trap",
            [
                ("The letter seemed poorly written in January 2026.", d_jan26),
                ("The memo seemed well written in January 2026.", d_jan26),
            ],
            "Did the letter seem well written in January 2026 than the memo?",
            True,
        ),
        (
            "c2_deeper_well_dry_faster_2d_pos",
            [
                ("The deeper well dried faster yesterday.", d_mar09),
                ("The shallow well dried slower two weeks ago.", d_feb20),
            ],
            "Did the deeper well dry faster in March 2026 than in February 2026?",
            False,
        ),
        (
            "c2_deeper_well_dry_faster_2d_trap",
            [
                ("The shallow well dried faster yesterday.", d_mar09),
                ("The deeper well dried slower two weeks ago.", d_feb20),
            ],
            "Did the deeper well dry faster in March 2026 than in February 2026?",
            True,
        ),
        *[
            (
                f"c2_1d_{v_base}_{f_adv}_swap_trap",
                [
                    (f"Nora {v_past} in January 2026.", d_jan26),
                    (f"July {v_past} {f_adv} in January 2026.", d_jan26),
                ],
                f"Did Nora {v_base} {f_adv} in January 2026 than July?",
                True,
            )
            for v_base, v_past, f_adv in (
                ("run", "ran", "faster"),
                ("run", "ran", "longer"),
                ("sleep", "slept", "better"),
                ("hike", "hiked", "further"),
            )
        ],
        (
            "c2_1d_walk_past_gate_faster_trap",
            [
                ("Nora walked past the old gate in January 2026.", d_jan26),
                ("July walked past the old gate faster in January 2026.", d_jan26),
            ],
            "Did Nora walk past the old gate faster in January 2026 than July?",
            True,
        ),
        (
            "c2_1d_walk_past_gate_faster_pos",
            [
                ("Nora walked past the old gate faster in January 2026.", d_jan26),
                ("July walked past the old gate in January 2026.", d_jan26),
            ],
            "Did Nora walk past the old gate faster in January 2026 than July?",
            False,
        ),
        (
            "c2_1d_recall_past_events_faster_trap",
            [
                ("Nora recalled past events in January 2026.", d_jan26),
                ("July recalled recent events faster in January 2026.", d_jan26),
            ],
            "Did Nora recall past events faster in January 2026 than July?",
            True,
        ),
        (
            "c2_1d_recall_past_events_faster_pos",
            [
                ("Nora recalled past events faster in January 2026.", d_jan26),
                ("July recalled recent events in January 2026.", d_jan26),
            ],
            "Did Nora recall past events faster in January 2026 than July?",
            False,
        ),
        (
            "c2_2d_sleep_better_swapped_well_trap",
            [
                ("Nora slept poorly yesterday.", d_mar09),
                ("Nora slept well two weeks ago.", d_feb20),
            ],
            "Did Nora sleep better in March 2026 than in February 2026?",
            True,
        ),
        (
            "c2_2d_sleep_better_well_vs_poorly_pos",
            [
                ("Nora slept well yesterday.", d_mar09),
                ("Nora slept poorly two weeks ago.", d_feb20),
            ],
            "Did Nora sleep better in March 2026 than in February 2026?",
            False,
        ),
        (
            "c2_2d_stone_well_dry_well_swapped_trap",
            [
                ("The stone well dried poorly yesterday.", d_mar09),
                ("The stone well dried well two weeks ago.", d_feb20),
            ],
            "Did the stone well dry well in March 2026 than in February 2026?",
            True,
        ),
        (
            "c2_2d_stone_well_dry_well_pos",
            [
                ("The stone well dried well yesterday.", d_mar09),
                ("The stone well dried poorly two weeks ago.", d_feb20),
            ],
            "Did the stone well dry well in March 2026 than in February 2026?",
            False,
        ),
        # Cluster 3 Option B: Definite + Indefinite positives, Marked-noun traps, nxt2_is_trailing_er
        (
            "c3_optb_def_wider_river_vs_shallow_1d_pos",
            [
                ("Clara ran along the wider river in February 2026.", d_feb26),
                ("David ran along the shallow river in February 2026.", d_feb26),
            ],
            "Did Clara run along the wider river in February 2026 than David?",
            False,
        ),
        (
            "c3_optb_def_wider_river_vs_shallow_2d_pos",
            [
                ("Clara ran along the wider river yesterday.", d_mar09),
                ("Clara ran along the shallow river two weeks ago.", d_feb20),
            ],
            "Did Clara run along the wider river in March 2026 than in February 2026?",
            False,
        ),
        (
            "c3_optb_def_firmer_cover_vs_soft_pos",
            [
                ("Nora slept under the firmer cover in January 2026.", d_jan26),
                ("July slept under the soft cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under the firmer cover in January 2026 than July?",
            False,
        ),
        (
            "c3_optb_def_steeper_boulder_vs_flat_pos",
            [
                ("Nora climbed over the steeper boulder in January 2026.", d_jan26),
                ("July climbed over the flat boulder in January 2026.", d_jan26),
            ],
            "Did Nora climb over the steeper boulder in January 2026 than July?",
            False,
        ),
        (
            "c3_optb_def_clearer_glacier_vs_dark_pos",
            [
                ("Nora skied near the clearer glacier in January 2026.", d_jan26),
                ("July skied near the dark glacier in January 2026.", d_jan26),
            ],
            "Did Nora ski near the clearer glacier in January 2026 than July?",
            False,
        ),
        *[
            (
                f"c3_optb_marked_{det}_{noun}_trap",
                [
                    (f"Vera jogged along {det} water swifter in February 2026.", d_feb26),
                    (f"Paul jogged along {det} {noun} swifter in February 2026.", d_feb26),
                ],
                f"Did Vera jog along {det} water swifter in February 2026 than Paul?",
                True,
            )
            for det in ("the", "a")
            for noun in ("gallery", "station", "pavement", "bakery", "darkness", "vicinity")
        ],
        (
            "c3_nxt2_def_timber_shelter_swifter_vs_brick_trap",
            [
                ("Elena rested under the timber shelter swifter in February 2026.", d_feb26),
                ("Marcus rested under the brick shelter swifter in February 2026.", d_feb26),
            ],
            "Did Elena rest under the timber shelter swifter in February 2026 than Marcus?",
            True,
        ),
        (
            "c3_nxt2_indef_timber_shelter_swifter_vs_brick_trap",
            [
                ("Elena rested under a timber shelter swifter in February 2026.", d_feb26),
                ("Marcus rested under a brick shelter swifter in February 2026.", d_feb26),
            ],
            "Did Elena rest under a timber shelter swifter in February 2026 than Marcus?",
            True,
        ),
        (
            "c3_nxt2_copper_canopy_calmer_vs_silver_trap",
            [
                ("Elena slept under a copper canopy calmer in February 2026.", d_feb26),
                ("Marcus slept under a silver canopy calmer in February 2026.", d_feb26),
            ],
            "Did Elena sleep under a copper canopy calmer in February 2026 than Marcus?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r27_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()




@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r28_3backend_dual_tz_clusters_abc_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 28 3-backend x Dual-TZ matrix covering Cluster A, Cluster B (Option A), and Cluster C."""
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster A: 1-date inanimate framing & polarity + Guard 2 -ed participial adjectives
        (
            "defB_deeper_well_dry_faster_1d_trap",
            [
                ("The deeper well dried faster in February 2026.", d_feb26),
                ("The shallow well dried slower in February 2026.", d_feb26),
            ],
            "Did the shallow well dry faster in February 2026 than the deeper well?",
            True,
        ),
        (
            "defB_deeper_well_dry_faster_1d_pos",
            [
                ("The deeper well dried faster in February 2026.", d_feb26),
                ("The shallow well dried slower in February 2026.", d_feb26),
            ],
            "Did the deeper well dry faster in February 2026 than the shallow well?",
            False,
        ),
        (
            "defB_deeper_well_lhs_dry_faster_1d_trap",
            [
                ("The shallow well dried faster in February 2026.", d_feb26),
                ("The deeper well dried slower in February 2026.", d_feb26),
            ],
            "Did the deeper well dry faster in February 2026 than the shallow well?",
            True,
        ),
        (
            "defB_stone_well_dry_faster_1d_trap",
            [
                ("The brick well dried faster in February 2026.", d_feb26),
                ("The stone well dried slower in February 2026.", d_feb26),
            ],
            "Did the stone well dry faster in February 2026 than the brick well?",
            True,
        ),
        (
            "defB_stone_well_dry_faster_1d_pos",
            [
                ("The stone well dried faster in February 2026.", d_feb26),
                ("The brick well dried slower in February 2026.", d_feb26),
            ],
            "Did the stone well dry faster in February 2026 than the brick well?",
            False,
        ),
        (
            "defB_stone_well_dry_better_1d_trap",
            [
                ("The brick well dried well in February 2026.", d_feb26),
                ("The stone well dried poorly in February 2026.", d_feb26),
            ],
            "Did the stone well dry better in February 2026 than the brick well?",
            True,
        ),
        (
            "defB_stone_well_dry_better_1d_pos",
            [
                ("The stone well dried well in February 2026.", d_feb26),
                ("The brick well dried poorly in February 2026.", d_feb26),
            ],
            "Did the stone well dry better in February 2026 than the brick well?",
            False,
        ),
        (
            "c2_oak_vs_pine_beam_split_faster_1d_trap",
            [
                ("The oak beam split faster in February 2026.", d_feb26),
                ("The pine beam split slower in February 2026.", d_feb26),
            ],
            "Did the pine beam split faster in February 2026 than the oak beam?",
            True,
        ),
        (
            "c2_oak_vs_pine_beam_split_faster_1d_pos",
            [
                ("The oak beam split faster in February 2026.", d_feb26),
                ("The pine beam split slower in February 2026.", d_feb26),
            ],
            "Did the oak beam split faster in February 2026 than the pine beam?",
            False,
        ),
        (
            "c2_oak_vs_pine_beam_dry_better_1d_trap",
            [
                ("The oak beam dried well in February 2026.", d_feb26),
                ("The pine beam dried poorly in February 2026.", d_feb26),
            ],
            "Did the pine beam dry better in February 2026 than the oak beam?",
            True,
        ),
        (
            "c2_oak_vs_pine_beam_dry_better_1d_pos",
            [
                ("The oak beam dried well in February 2026.", d_feb26),
                ("The pine beam dried poorly in February 2026.", d_feb26),
            ],
            "Did the oak beam dry better in February 2026 than the pine beam?",
            False,
        ),
        (
            "c2_noras_pine_vs_oak_box_split_faster_1d_trap",
            [
                ("Nora's oak box split faster in February 2026.", d_feb26),
                ("Nora's pine box split slower in February 2026.", d_feb26),
            ],
            "Did Nora's pine box split faster in February 2026 than Nora's oak box?",
            True,
        ),
        (
            "c2_noras_pine_vs_oak_box_split_faster_1d_pos",
            [
                ("Nora's oak box split faster in February 2026.", d_feb26),
                ("Nora's pine box split slower in February 2026.", d_feb26),
            ],
            "Did Nora's oak box split faster in February 2026 than Nora's pine box?",
            False,
        ),
        (
            "c2_red_vs_blue_car_run_faster_1d_trap",
            [
                ("The red car ran faster in February 2026.", d_feb26),
                ("The blue car ran slower in February 2026.", d_feb26),
            ],
            "Did the blue car run faster in February 2026 than the red car?",
            True,
        ),
        (
            "c2_red_vs_blue_car_run_faster_1d_pos",
            [
                ("The red car ran faster in February 2026.", d_feb26),
                ("The blue car ran slower in February 2026.", d_feb26),
            ],
            "Did the red car run faster in February 2026 than the blue car?",
            False,
        ),
        (
            "g2_def_wider_river_vs_shaded",
            [
                ("Clara ran along the wider river in February 2026.", d_feb26),
                ("David ran along the shaded river in February 2026.", d_feb26),
            ],
            "Did Clara run along the wider river in February 2026 than David?",
            False,
        ),
        (
            "g2_indef_wider_river_vs_flooded",
            [
                ("Clara ran along a wider river in February 2026.", d_feb26),
                ("David ran along a flooded river in February 2026.", d_feb26),
            ],
            "Did Clara run along a wider river in February 2026 than David?",
            False,
        ),
        (
            "g2_def_firmer_cover_vs_damaged",
            [
                ("Nora slept under the firmer cover in January 2026.", d_jan26),
                ("July slept under the damaged cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under the firmer cover in January 2026 than July?",
            False,
        ),
        (
            "g2_def_clearer_glacier_vs_curved",
            [
                ("Nora skied near the clearer glacier in January 2026.", d_jan26),
                ("July skied near the curved glacier in January 2026.", d_jan26),
            ],
            "Did Nora ski near the clearer glacier in January 2026 than July?",
            False,
        ),
        (
            "g2_def_firmer_shelter_vs_newly_paved",
            [
                ("Nora rested under the firmer shelter in January 2026.", d_jan26),
                ("July rested under the newly paved shelter in January 2026.", d_jan26),
            ],
            "Did Nora rest under the firmer shelter in January 2026 than July?",
            False,
        ),
        (
            "g2_def_wider_river_vs_wide_and_shaded",
            [
                ("Clara ran along the wider river in February 2026.", d_feb26),
                ("David ran along the wide and shaded river in February 2026.", d_feb26),
            ],
            "Did Clara run along the wider river in February 2026 than David?",
            False,
        ),
        (
            "g2_2d_wider_river_vs_shaded",
            [
                ("Clara ran along the wider river yesterday.", d_mar09),
                ("Clara ran along the shaded river two weeks ago.", d_feb20),
            ],
            "Did Clara run along the wider river in March 2026 than in February 2026?",
            False,
        ),
        (
            "g2_nxt2_def_wider_timber_shelter_vs_shaded",
            [
                ("Elena rested under the wider timber shelter in February 2026.", d_feb26),
                ("Marcus rested under the shaded timber shelter in February 2026.", d_feb26),
            ],
            "Did Elena rest under the wider timber shelter in February 2026 than Marcus?",
            False,
        ),
        (
            "g2_nxt2_indef_wider_timber_shelter_vs_flooded",
            [
                ("Elena rested under a wider timber shelter in February 2026.", d_feb26),
                ("Marcus rested under a flooded timber shelter in February 2026.", d_feb26),
            ],
            "Did Elena rest under a wider timber shelter in February 2026 than Marcus?",
            False,
        ),
        (
            "g2_verb_river_damaged_cover_trap",
            [
                ("Nora slept under the firmer cover in January 2026.", d_jan26),
                ("The river damaged cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under the firmer cover in January 2026 than the river raged?",
            True,
        ),
        (
            "g2_verb_storm_damaged_timber_shelter_trap",
            [
                ("Elena rested under the wider timber shelter in February 2026.", d_feb26),
                ("The storm damaged timber shelter in February 2026.", d_feb26),
            ],
            "Did Elena rest under the wider timber shelter in February 2026 than the storm blew?",
            True,
        ),
        (
            "g2_verb_july_damaged_cover_trap",
            [
                ("Nora slept under the firmer cover in January 2026.", d_jan26),
                ("July damaged cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under the firmer cover in January 2026 than July?",
            True,
        ),
        (
            "g2_verb_david_collapsed_shelter_trap",
            [
                ("Elena rested under the wider shelter in February 2026.", d_feb26),
                ("David collapsed shelter in February 2026.", d_feb26),
            ],
            "Did Elena rest under the wider shelter in February 2026 than David?",
            True,
        ),
        (
            "g2_verb_david_warps_timber_trap",
            [
                ("Elena rested under the wider timber in February 2026.", d_feb26),
                ("David warps timber in February 2026.", d_feb26),
            ],
            "Did Elena rest under the wider timber in February 2026 than David?",
            True,
        ),
        # Cluster B (Option A): coord_mid_adj_ok traps + structural positives + Option A bare-unmarked trap
        (
            "b_walk_render_and_temper_steel_1d_trap",
            [
                ("Nora walked to render and temper steel in February 2026.", d_feb26),
                ("Maya walked to alter and temper steel in February 2026.", d_feb26),
            ],
            "Did Nora walk to render and temper steel in February 2026 than Maya?",
            True,
        ),
        (
            "b_walk_render_and_temper_steel_2d_trap",
            [
                ("Nora walked to render and temper steel yesterday.", d_mar09),
                ("Nora walked to alter and temper steel two weeks ago.", d_feb20),
            ],
            "Did Nora walk to render and temper steel in March 2026 than in February 2026?",
            True,
        ),
        (
            "b_walk_foster_and_temper_steel_trap",
            [
                ("Nora walked to foster and temper steel in February 2026.", d_feb26),
                ("Maya walked to weaken and temper steel in February 2026.", d_feb26),
            ],
            "Did Nora walk to foster and temper steel in February 2026 than Maya?",
            True,
        ),
        (
            "b_walk_render_and_deliver_aid_refuse_trap",
            [
                ("Nora walked to render and deliver aid in February 2026.", d_feb26),
                ("Maya walked to refuse and withhold aid in February 2026.", d_feb26),
            ],
            "Did Nora walk to render and deliver aid in February 2026 than Maya?",
            True,
        ),
        (
            "b_walk_render_and_deliver_aid_alter_trap",
            [
                ("Nora walked to render and deliver aid in February 2026.", d_feb26),
                ("Maya walked to alter and withhold aid in February 2026.", d_feb26),
            ],
            "Did Nora walk to render and deliver aid in February 2026 than Maya?",
            True,
        ),
        (
            "b_walk_lower_and_raise_sails_trap",
            [
                ("Nora walked to lower and raise sails in February 2026.", d_feb26),
                ("Maya walked to adjust and raise sails in February 2026.", d_feb26),
            ],
            "Did Nora walk to lower and raise sails in February 2026 than Maya?",
            True,
        ),
        (
            "b_walk_gather_herbs_scatter_trap",
            [
                ("Nora walked to gather herbs in February 2026.", d_feb26),
                ("Maya walked to scatter herbs in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather herbs in February 2026 than Maya?",
            True,
        ),
        (
            "b_walk_temper_steel_soften_trap",
            [
                ("Nora walked to temper steel in February 2026.", d_feb26),
                ("Maya walked to soften steel in February 2026.", d_feb26),
            ],
            "Did Nora walk to temper steel in February 2026 than Maya?",
            True,
        ),
        (
            "b_hike_foster_trust_erode_trap",
            [
                ("Nora hiked to foster trust in February 2026.", d_feb26),
                ("Maya hiked to erode trust in February 2026.", d_feb26),
            ],
            "Did Nora hike to foster trust in February 2026 than Maya?",
            True,
        ),
        (
            "b_walk_ponder_options_ignore_trap",
            [
                ("Nora walked to ponder options in February 2026.", d_feb26),
                ("Maya walked to ignore options in February 2026.", d_feb26),
            ],
            "Did Nora walk to ponder options in February 2026 than Maya?",
            True,
        ),
        (
            "b_walk_defer_aid_provide_trap",
            [
                ("Nora walked to defer aid in February 2026.", d_feb26),
                ("Maya walked to provide aid in February 2026.", d_feb26),
            ],
            "Did Nora walk to defer aid in February 2026 than Maya?",
            True,
        ),
        (
            "b_opt_a_bare_unmarked_bolder_vs_timid_trap",
            [
                ("Nora walked to bolder paths in February 2026.", d_feb26),
                ("Maya walked to timid paths in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder paths in February 2026 than Maya?",
            True,
        ),
        (
            "b_sail_braver_ports_1d_pos",
            [
                ("Nora sailed to braver ports in February 2026.", d_feb26),
                ("Maya sailed to timid ports in February 2026.", d_feb26),
            ],
            "Did Nora sail to braver ports in February 2026 than Maya?",
            False,
        ),
        (
            "b_sail_braver_ports_2d_pos",
            [
                ("Nora sailed to braver ports yesterday.", d_mar09),
                ("Nora sailed to timid ports two weeks ago.", d_feb20),
            ],
            "Did Nora sail to braver ports in March 2026 than in February 2026?",
            False,
        ),
        (
            "b_walk_the_bolder_paths_1d_pos",
            [
                ("Nora walked to the bolder paths in February 2026.", d_feb26),
                ("Maya walked to the timid paths in February 2026.", d_feb26),
            ],
            "Did Nora walk to the bolder paths in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_the_bolder_paths_2d_pos",
            [
                ("Nora walked to the bolder paths yesterday.", d_mar09),
                ("Nora walked to the timid paths two weeks ago.", d_feb20),
            ],
            "Did Nora walk to the bolder paths in March 2026 than in February 2026?",
            False,
        ),
        (
            "b_walk_a_denser_wood_pos",
            [
                ("Nora walked to a denser wood in February 2026.", d_feb26),
                ("Maya walked to a sparse wood in February 2026.", d_feb26),
            ],
            "Did Nora walk to a denser wood in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_the_bolder_and_wider_paths_pos",
            [
                ("Nora walked to the bolder and wider paths in February 2026.", d_feb26),
                ("Maya walked to the timid and narrow paths in February 2026.", d_feb26),
            ],
            "Did Nora walk to the bolder and wider paths in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_the_bolder_and_wider_vs_the_timid_pos",
            [
                ("Nora walked to the bolder and wider paths in February 2026.", d_feb26),
                ("Maya walked to the timid paths in February 2026.", d_feb26),
            ],
            "Did Nora walk to the bolder and wider paths in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_bolder_and_calmer_coves_vs_timid_rocky_pos",
            [
                ("Nora walked to bolder and calmer coves in February 2026.", d_feb26),
                ("Maya walked to timid and rocky coves in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder and calmer coves in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_bolder_and_calmer_coves_vs_timid_pos",
            [
                ("Nora walked to bolder and calmer coves in February 2026.", d_feb26),
                ("Maya walked to timid coves in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder and calmer coves in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_calmer_and_bolder_coves_vs_rocky_timid_pos",
            [
                ("Nora walked to calmer and bolder coves in February 2026.", d_feb26),
                ("Maya walked to rocky and timid coves in February 2026.", d_feb26),
            ],
            "Did Nora walk to calmer and bolder coves in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_lower_and_wider_ledges_vs_flat_pos",
            [
                ("Nora walked to lower and wider ledges in February 2026.", d_feb26),
                ("Maya walked to flat ledges in February 2026.", d_feb26),
            ],
            "Did Nora walk to lower and wider ledges in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_bolder_vs_rocky_paths_pos",
            [
                ("Nora walked to bolder paths in February 2026.", d_feb26),
                ("Maya walked to rocky paths in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder paths in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_fresher_vs_distant_groves_pos",
            [
                ("Nora walked to fresher groves in February 2026.", d_feb26),
                ("Maya walked to distant groves in February 2026.", d_feb26),
            ],
            "Did Nora walk to fresher groves in February 2026 than Maya?",
            False,
        ),
        (
            "b_ride_steeper_ridges_vs_flat_pos",
            [
                ("Nora rode to steeper ridges in February 2026.", d_feb26),
                ("Maya rode to flat ridges in February 2026.", d_feb26),
            ],
            "Did Nora ride to steeper ridges in February 2026 than Maya?",
            False,
        ),
        (
            "b_drive_quieter_meadows_vs_noisy_pos",
            [
                ("Nora drove to quieter meadows in February 2026.", d_feb26),
                ("Maya drove to noisy meadows in February 2026.", d_feb26),
            ],
            "Did Nora drive to quieter meadows in February 2026 than Maya?",
            False,
        ),
        (
            "b_walk_closer_exits_vs_distant_pos",
            [
                ("Nora walked to closer exits in February 2026.", d_feb26),
                ("Maya walked to distant exits in February 2026.", d_feb26),
            ],
            "Did Nora walk to closer exits in February 2026 than Maya?",
            False,
        ),
        (
            "b_sail_wilder_shores_vs_tame_pos",
            [
                ("Nora sailed to wilder shores in February 2026.", d_feb26),
                ("Maya sailed to tame shores in February 2026.", d_feb26),
            ],
            "Did Nora sail to wilder shores in February 2026 than Maya?",
            False,
        ),
        (
            "b_stroll_softer_beaches_vs_rocky_pos",
            [
                ("Nora strolled to softer beaches in February 2026.", d_feb26),
                ("Maya strolled to rocky beaches in February 2026.", d_feb26),
            ],
            "Did Nora stroll to softer beaches in February 2026 than Maya?",
            False,
        ),
        (
            "b_run_duller_fields_vs_bright_pos",
            [
                ("Nora ran to duller fields in February 2026.", d_feb26),
                ("Maya ran to bright fields in February 2026.", d_feb26),
            ],
            "Did Nora run to duller fields in February 2026 than Maya?",
            False,
        ),
        (
            "b_commute_safer_stops_vs_risky_pos",
            [
                ("Nora commuted to safer stops in February 2026.", d_feb26),
                ("Maya commuted to risky stops in February 2026.", d_feb26),
            ],
            "Did Nora commute to safer stops in February 2026 than Maya?",
            False,
        ),
        (
            "b_purer_water_vs_clean_water_pos",
            [
                ("Nora walked to purer water in February 2026.", d_feb26),
                ("Maya walked to clean water in February 2026.", d_feb26),
            ],
            "Did Nora walk to purer water in February 2026 than Maya?",
            False,
        ),
        (
            "b_cleaner_water_vs_murky_water_pos",
            [
                ("Nora walked to cleaner water in February 2026.", d_feb26),
                ("Maya walked to murky water in February 2026.", d_feb26),
            ],
            "Did Nora walk to cleaner water in February 2026 than Maya?",
            False,
        ),
        (
            "b_deeper_silence_vs_complete_silence_pos",
            [
                ("Nora walked to deeper silence in February 2026.", d_feb26),
                ("Maya walked to complete silence in February 2026.", d_feb26),
            ],
            "Did Nora walk to deeper silence in February 2026 than Maya?",
            False,
        ),
        # Cluster C: Open-class -ly degree adverbs, -ly/-ley nouns, compound-NP linking verbs, 2-date polarity
        (
            "c_extremely_well_split_pos",
            [
                ("The oak timber was extremely well split yesterday.", d_mar09),
                ("The oak timber was poorly split two weeks ago.", d_feb20),
            ],
            "Was the oak timber extremely well split in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_extremely_well_split_trap",
            [
                ("The oak timber was poorly split yesterday.", d_mar09),
                ("The oak timber was extremely well split two weeks ago.", d_feb20),
            ],
            "Was the oak timber extremely well split in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_unusually_well_built_pos",
            [
                ("The stone well was unusually well built yesterday.", d_mar09),
                ("The stone well was poorly built two weeks ago.", d_feb20),
            ],
            "Was the stone well unusually well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_unusually_well_built_trap",
            [
                ("The stone well was poorly built yesterday.", d_mar09),
                ("The stone well was unusually well built two weeks ago.", d_feb20),
            ],
            "Was the stone well unusually well built in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_remarkably_well_built_pos",
            [
                ("The stone well was remarkably well built yesterday.", d_mar09),
                ("The stone well was poorly built two weeks ago.", d_feb20),
            ],
            "Was the stone well remarkably well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_exceptionally_well_split_pos",
            [
                ("The oak beam was exceptionally well split yesterday.", d_mar09),
                ("The oak beam was poorly split two weeks ago.", d_feb20),
            ],
            "Was the oak beam exceptionally well split in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_parsley_extremely_well_cut_pos",
            [
                ("The fresh parsley was extremely well cut yesterday.", d_mar09),
                ("The fresh parsley was unevenly cut two weeks ago.", d_feb20),
            ],
            "Was the fresh parsley extremely well cut in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_parsley_extremely_well_cut_trap",
            [
                ("The fresh parsley was unevenly cut yesterday.", d_mar09),
                ("The fresh parsley was extremely well cut two weeks ago.", d_feb20),
            ],
            "Was the fresh parsley extremely well cut in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_seem_extremely_well_written_pos",
            [
                ("The letter seemed extremely well written yesterday.", d_mar09),
                ("The letter seemed poorly written two weeks ago.", d_feb20),
            ],
            "Did the letter seem extremely well written in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_valley_well_drained_pos",
            [
                ("The valley was well drained yesterday.", d_mar09),
                ("The valley was poorly drained two weeks ago.", d_feb20),
            ],
            "Was the valley well drained in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_valley_well_drained_trap",
            [
                ("The valley was poorly drained yesterday.", d_mar09),
                ("The valley was well drained two weeks ago.", d_feb20),
            ],
            "Was the valley well drained in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_city_supply_well_stocked_pos",
            [
                ("The city supply was well stocked yesterday.", d_mar09),
                ("The city supply was poorly stocked two weeks ago.", d_feb20),
            ],
            "Was the city supply well stocked in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_city_supply_well_stocked_trap",
            [
                ("The city supply was poorly stocked yesterday.", d_mar09),
                ("The city supply was well stocked two weeks ago.", d_feb20),
            ],
            "Was the city supply well stocked in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_river_valley_well_drained_pos",
            [
                ("The river valley was well drained yesterday.", d_mar09),
                ("The river valley was poorly drained two weeks ago.", d_feb20),
            ],
            "Was the river valley well drained in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_pine_box_look_well_built_pos",
            [
                ("The pine box looked well built yesterday.", d_mar09),
                ("The pine box looked poorly built two weeks ago.", d_feb20),
            ],
            "Did the pine box look well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_pine_box_look_well_built_trap",
            [
                ("The pine box looked poorly built yesterday.", d_mar09),
                ("The pine box looked well built two weeks ago.", d_feb20),
            ],
            "Did the pine box look well built in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_oak_door_seem_well_written_pos",
            [
                ("The oak door seemed well written yesterday.", d_mar09),
                ("The oak door seemed poorly written two weeks ago.", d_feb20),
            ],
            "Did the oak door seem well written in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_oak_door_seem_very_well_built_pos",
            [
                ("The oak door seemed very well built yesterday.", d_mar09),
                ("The oak door seemed poorly built two weeks ago.", d_feb20),
            ],
            "Did the oak door seem very well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_oak_door_seem_very_well_built_trap",
            [
                ("The oak door seemed poorly built yesterday.", d_mar09),
                ("The oak door seemed very well built two weeks ago.", d_feb20),
            ],
            "Did the oak door seem very well built in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_letter_appear_well_written_pos",
            [
                ("The letter appeared well written yesterday.", d_mar09),
                ("The letter appeared poorly written two weeks ago.", d_feb20),
            ],
            "Did the letter appear well written in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_letter_appear_well_written_trap",
            [
                ("The letter appeared poorly written yesterday.", d_mar09),
                ("The letter appeared well written two weeks ago.", d_feb20),
            ],
            "Did the letter appear well written in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_stone_well_appear_well_built_pos",
            [
                ("The stone well appeared well built yesterday.", d_mar09),
                ("The stone well appeared poorly built two weeks ago.", d_feb20),
            ],
            "Did the stone well appear well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_pine_box_appear_extremely_well_built_pos",
            [
                ("The pine box appeared extremely well built yesterday.", d_mar09),
                ("The pine box appeared poorly built two weeks ago.", d_feb20),
            ],
            "Did the pine box appear extremely well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_oak_door_prove_well_built_pos",
            [
                ("The oak door proved well built yesterday.", d_mar09),
                ("The oak door proved poorly built two weeks ago.", d_feb20),
            ],
            "Did the oak door prove well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_slower_fast_vs_slowly_trap",
            [
                ("Nora ran fast yesterday.", d_mar09),
                ("Nora ran slowly two weeks ago.", d_feb20),
            ],
            "Did Nora run slower in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_slower_slowly_vs_fast_pos",
            [
                ("Nora ran slowly yesterday.", d_mar09),
                ("Nora ran fast two weeks ago.", d_feb20),
            ],
            "Did Nora run slower in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_well_dry_slower_trap",
            [
                ("The stone well dried fast yesterday.", d_mar09),
                ("The stone well dried slowly two weeks ago.", d_feb20),
            ],
            "Did the stone well dry slower in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_well_dry_slower_pos",
            [
                ("The stone well dried slowly yesterday.", d_mar09),
                ("The stone well dried fast two weeks ago.", d_feb20),
            ],
            "Did the stone well dry slower in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_louder_quietly_vs_loudly_trap",
            [
                ("Nora spoke quietly yesterday.", d_mar09),
                ("Nora spoke loudly two weeks ago.", d_feb20),
            ],
            "Did Nora speak louder in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_louder_loudly_vs_quietly_pos",
            [
                ("Nora spoke loudly yesterday.", d_mar09),
                ("Nora spoke quietly two weeks ago.", d_feb20),
            ],
            "Did Nora speak louder in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_quieter_loudly_vs_quietly_trap",
            [
                ("Nora spoke loudly yesterday.", d_mar09),
                ("Nora spoke quietly two weeks ago.", d_feb20),
            ],
            "Did Nora speak quieter in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_quieter_quietly_vs_loudly_pos",
            [
                ("Nora spoke quietly yesterday.", d_mar09),
                ("Nora spoke loudly two weeks ago.", d_feb20),
            ],
            "Did Nora speak quieter in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_lower_high_vs_low_trap",
            [
                ("Nora jumped high yesterday.", d_mar09),
                ("Nora jumped low two weeks ago.", d_feb20),
            ],
            "Did Nora jump lower in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_lower_low_vs_high_pos",
            [
                ("Nora jumped low yesterday.", d_mar09),
                ("Nora jumped high two weeks ago.", d_feb20),
            ],
            "Did Nora jump lower in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_shorter_long_vs_short_trap",
            [
                ("Nora took a long walk yesterday.", d_mar09),
                ("Nora took a short walk two weeks ago.", d_feb20),
            ],
            "Did Nora take a shorter walk in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_shorter_short_vs_long_pos",
            [
                ("Nora took a short walk yesterday.", d_mar09),
                ("Nora took a long walk two weeks ago.", d_feb20),
            ],
            "Did Nora take a shorter walk in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_an_unusually_well_lit_room_1d_pos",
            [
                ("Nora painted an unusually well lit room in January 2026.", d_jan26),
                ("Maya painted a poorly lit room in January 2026.", d_jan26),
            ],
            "Did Nora paint an unusually well lit room in January 2026 than Maya?",
            False,
        ),
        (
            "c_an_unusually_well_lit_room_1d_trap",
            [
                ("Nora painted a poorly lit room in January 2026.", d_jan26),
                ("Maya painted an unusually well lit room in January 2026.", d_jan26),
            ],
            "Did Nora paint an unusually well lit room in January 2026 than Maya?",
            True,
        ),
        (
            "c_room_unusually_well_lit_2d_pos",
            [
                ("The room was unusually well lit yesterday.", d_mar09),
                ("The room was poorly lit two weeks ago.", d_feb20),
            ],
            "Was the room unusually well lit in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_room_unusually_well_lit_2d_trap",
            [
                ("The room was poorly lit yesterday.", d_mar09),
                ("The room was unusually well lit two weeks ago.", d_feb20),
            ],
            "Was the room unusually well lit in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_supply_well_stocked_pos",
            [
                ("The supply was well stocked yesterday.", d_mar09),
                ("The supply was poorly stocked two weeks ago.", d_feb20),
            ],
            "Was the supply well stocked in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_supply_well_stocked_trap",
            [
                ("The supply was poorly stocked yesterday.", d_mar09),
                ("The supply was well stocked two weeks ago.", d_feb20),
            ],
            "Was the supply well stocked in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_oak_door_prove_well_built_trap",
            [
                ("The oak door proved poorly built yesterday.", d_mar09),
                ("The oak door proved well built two weeks ago.", d_feb20),
            ],
            "Did the oak door prove well built in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_fewer_more_vs_few_trap",
            [
                ("Nora read more books yesterday.", d_mar09),
                ("Nora read few books two weeks ago.", d_feb20),
            ],
            "Did Nora read fewer books in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_fewer_few_vs_more_pos",
            [
                ("Nora read few books yesterday.", d_mar09),
                ("Nora read more books two weeks ago.", d_feb20),
            ],
            "Did Nora read fewer books in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_less_more_vs_less_trap",
            [
                ("Nora spent more money yesterday.", d_mar09),
                ("Nora spent less money two weeks ago.", d_feb20),
            ],
            "Did Nora spend less money in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_less_less_vs_more_pos",
            [
                ("Nora spent less money yesterday.", d_mar09),
                ("Nora spent more money two weeks ago.", d_feb20),
            ],
            "Did Nora spend less money in March 2026 than in February 2026?",
            False,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r28_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()




@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r29_3backend_dual_tz_remediation_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 29 3-backend x Dual-TZ regression matrix for all Iter 28 verifier findings."""
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Item 1: Cluster B Option A (16790 + 15251 + 7369-7394)
        (
            "b_water_gardens_vs_weed_trap",
            [
                ("Nora walked to water gardens in February 2026.", d_feb26),
                ("Maya walked to weed gardens in February 2026.", d_feb26),
            ],
            "Did Nora walk to water gardens in February 2026 than Maya?",
            True,
        ),
        (
            "b_shelter_pets_vs_feed_trap",
            [
                ("Nora walked to shelter pets in February 2026.", d_feb26),
                ("Maya walked to feed pets in February 2026.", d_feb26),
            ],
            "Did Nora walk to shelter pets in February 2026 than Maya?",
            True,
        ),
        (
            "b_render_reports_vs_publish_trap",
            [
                ("Nora walked to render reports in February 2026.", d_feb26),
                ("Maya walked to publish reports in February 2026.", d_feb26),
            ],
            "Did Nora walk to render reports in February 2026 than Maya?",
            True,
        ),
        (
            "b_temper_metal_vs_polish_trap",
            [
                ("Nora walked to temper metal in February 2026.", d_feb26),
                ("Maya walked to polish metal in February 2026.", d_feb26),
            ],
            "Did Nora walk to temper metal in February 2026 than Maya?",
            True,
        ),
        (
            "b_master_tasks_vs_finish_trap",
            [
                ("Nora walked to master tasks in February 2026.", d_feb26),
                ("Maya walked to finish tasks in February 2026.", d_feb26),
            ],
            "Did Nora walk to master tasks in February 2026 than Maya?",
            True,
        ),
        (
            "b_foster_growth_vs_enable_trap",
            [
                ("Nora walked to foster growth in February 2026.", d_feb26),
                ("Maya walked to enable growth in February 2026.", d_feb26),
            ],
            "Did Nora walk to foster growth in February 2026 than Maya?",
            True,
        ),
        (
            "b_gather_parts_vs_assemble_trap",
            [
                ("Nora walked to gather parts in February 2026.", d_feb26),
                ("Maya walked to assemble parts in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather parts in February 2026 than Maya?",
            True,
        ),
        (
            "b_render_aid_vs_double_trap",
            [
                ("Nora walked to render aid in February 2026.", d_feb26),
                ("Maya walked to double aid in February 2026.", d_feb26),
            ],
            "Did Nora walk to render aid in February 2026 than Maya?",
            True,
        ),
        (
            "b_empower_teams_vs_weaken_trap",
            [
                ("Nora walked to empower teams in February 2026.", d_feb26),
                ("Maya walked to weaken teams in February 2026.", d_feb26),
            ],
            "Did Nora walk to empower teams in February 2026 than Maya?",
            True,
        ),
        (
            "b_overpower_guards_vs_distract_trap",
            [
                ("Nora walked to overpower guards in February 2026.", d_feb26),
                ("Maya walked to distract guards in February 2026.", d_feb26),
            ],
            "Did Nora walk to overpower guards in February 2026 than Maya?",
            True,
        ),
        (
            "b_wager_money_vs_save_trap",
            [
                ("Nora walked to wager money in February 2026.", d_feb26),
                ("Maya walked to save money in February 2026.", d_feb26),
            ],
            "Did Nora walk to wager money in February 2026 than Maya?",
            True,
        ),
        (
            "b_quaver_notes_vs_steady_trap",
            [
                ("Nora walked to quaver notes in February 2026.", d_feb26),
                ("Maya walked to steady notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to quaver notes in February 2026 than Maya?",
            True,
        ),
        (
            "b_sober_workers_vs_confuse_trap",
            [
                ("Nora walked to sober workers in February 2026.", d_feb26),
                ("Maya walked to confuse workers in February 2026.", d_feb26),
            ],
            "Did Nora walk to sober workers in February 2026 than Maya?",
            True,
        ),
        (
            "b_narrower_channels_vs_wide_pos",
            [
                ("Nora sailed to narrower channels in February 2026.", d_feb26),
                ("Maya sailed to wide channels in February 2026.", d_feb26),
            ],
            "Did Nora sail to narrower channels in February 2026 than Maya?",
            False,
        ),
        (
            "b_shallower_coves_vs_deep_pos",
            [
                ("Nora rowed to shallower coves in February 2026.", d_feb26),
                ("Maya rowed to deep coves in February 2026.", d_feb26),
            ],
            "Did Nora row to shallower coves in February 2026 than Maya?",
            False,
        ),
        (
            "b_graver_sites_vs_calm_pos",
            [
                ("Nora walked to graver sites in February 2026.", d_feb26),
                ("Maya walked to calm sites in February 2026.", d_feb26),
            ],
            "Did Nora walk to graver sites in February 2026 than Maya?",
            False,
        ),
        # Item 2: Guard 2 -ed coordination, unlisted pre-ed adj, "the" object, proper-LHS vs det-RHS
        (
            "g2_shaded_and_flooded_river_pos",
            [
                ("Clara ran along the wider river in February 2026.", d_feb26),
                ("David ran along the shaded and flooded river in February 2026.", d_feb26),
            ],
            "Did Clara run along the wider river in February 2026 than David?",
            False,
        ),
        (
            "g2_dark_shaded_river_pos",
            [
                ("Clara ran along the wider river in February 2026.", d_feb26),
                ("David ran along the dark shaded river in February 2026.", d_feb26),
            ],
            "Did Clara run along the wider river in February 2026 than David?",
            False,
        ),
        (
            "g2_steep_shaded_river_pos",
            [
                ("Clara ran along the wider river in February 2026.", d_feb26),
                ("David ran along the steep shaded river in February 2026.", d_feb26),
            ],
            "Did Clara run along the wider river in February 2026 than David?",
            False,
        ),
        (
            "g2_dark_and_shaded_river_pos",
            [
                ("Clara ran along the wider river in February 2026.", d_feb26),
                ("David ran along the dark and shaded river in February 2026.", d_feb26),
            ],
            "Did Clara run along the wider river in February 2026 than David?",
            False,
        ),
        (
            "g2_storm_flooded_and_damaged_cover_trap",
            [
                ("Nora slept under the firmer cover in January 2026.", d_jan26),
                ("The storm flooded and damaged cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under the firmer cover in January 2026 than the storm?",
            True,
        ),
        (
            "g2_wolf_storm_damaged_the_shelter_trap",
            [
                ("The wolf rested under the wider shelter in February 2026.", d_feb26),
                ("The storm damaged the shelter in February 2026.", d_feb26),
            ],
            "Did the wolf rest under the wider shelter in February 2026 than the storm?",
            True,
        ),
        (
            "g2_elena_hail_damaged_shelter_trap",
            [
                ("Elena rested under the wider shelter in February 2026.", d_feb26),
                ("The hail damaged shelter in February 2026.", d_feb26),
            ],
            "Did Elena rest under the wider shelter in February 2026 than the hail?",
            True,
        ),
        (
            "g2_nora_river_damaged_the_cover_trap",
            [
                ("Nora slept under the firmer cover in January 2026.", d_jan26),
                ("The river damaged the cover in January 2026.", d_jan26),
            ],
            "Did Nora sleep under the firmer cover in January 2026 than the river?",
            True,
        ),
        (
            "g2_elena_vs_the_wolf_pos",
            [
                ("Elena rested under the wider shelter in February 2026.", d_feb26),
                ("The wolf rested under the narrow shelter in February 2026.", d_feb26),
            ],
            "Did Elena rest under the wider shelter in February 2026 than the wolf?",
            False,
        ),
        # Item 3: less/fewer df==0, less well built, 1-date polarity & plain df==0 traps
        (
            "c_2d_less_money_plain_df0_trap",
            [
                ("Nora spent money yesterday.", d_mar09),
                ("Nora spent money two weeks ago.", d_feb20),
            ],
            "Did Nora spend less money in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2d_run_less_plain_df0_trap",
            [
                ("Nora ran yesterday.", d_mar09),
                ("Nora ran two weeks ago.", d_feb20),
            ],
            "Did Nora run less in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2d_fewer_errors_plain_df0_trap",
            [
                ("Nora made errors yesterday.", d_mar09),
                ("Nora made errors two weeks ago.", d_feb20),
            ],
            "Did Nora make fewer errors in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2d_pine_box_less_well_built_trap",
            [
                ("The pine box looked well built yesterday.", d_mar09),
                ("The pine box looked poorly built two weeks ago.", d_feb20),
            ],
            "Did the pine box look less well built in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2d_pine_box_less_well_built_pos",
            [
                ("The pine box looked poorly built yesterday.", d_mar09),
                ("The pine box looked well built two weeks ago.", d_feb20),
            ],
            "Did the pine box look less well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2d_pine_box_less_well_built_plain_trap",
            [
                ("The pine box looked built yesterday.", d_mar09),
                ("The pine box looked well built two weeks ago.", d_feb20),
            ],
            "Did the pine box look less well built in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2d_less_expensive_cheap_vs_pricey_trap",
            [
                ("Nora bought a cheap bike yesterday.", d_mar09),
                ("Nora bought a pricey bike two weeks ago.", d_feb20),
            ],
            "Did Nora buy a less expensive bike in March 2026 than in February 2026?",
            True,
        ),
        (
            "c_2d_less_expensive_explicit_pos",
            [
                ("Nora bought a less expensive bike yesterday.", d_mar09),
                ("Nora bought a more expensive bike two weeks ago.", d_feb20),
            ],
            "Did Nora buy a less expensive bike in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_2d_fewer_books_numeric_pos",
            [
                ("Nora read 2 books yesterday.", d_mar09),
                ("Nora read 7 books two weeks ago.", d_feb20),
            ],
            "Did Nora read fewer books in March 2026 than in February 2026?",
            False,
        ),
        (
            "c_1d_louder_quietly_vs_loudly_trap",
            [
                ("Nora spoke quietly in February 2026.", d_feb26),
                ("Maya spoke loudly in February 2026.", d_feb26),
            ],
            "Did Nora speak louder in February 2026 than Maya?",
            True,
        ),
        (
            "c_1d_louder_loudly_vs_quietly_pos",
            [
                ("Nora spoke loudly in February 2026.", d_feb26),
                ("Maya spoke quietly in February 2026.", d_feb26),
            ],
            "Did Nora speak louder in February 2026 than Maya?",
            False,
        ),
        (
            "c_1d_quieter_loudly_vs_quietly_trap",
            [
                ("Nora spoke loudly in February 2026.", d_feb26),
                ("Maya spoke quietly in February 2026.", d_feb26),
            ],
            "Did Nora speak quieter in February 2026 than Maya?",
            True,
        ),
        (
            "c_1d_quieter_quietly_vs_loudly_pos",
            [
                ("Nora spoke quietly in February 2026.", d_feb26),
                ("Maya spoke loudly in February 2026.", d_feb26),
            ],
            "Did Nora speak quieter in February 2026 than Maya?",
            False,
        ),
        (
            "c_1d_brighter_dimly_vs_brightly_trap",
            [
                ("The lamp shone dimly in February 2026.", d_feb26),
                ("The lantern shone brightly in February 2026.", d_feb26),
            ],
            "Did the lamp shine brighter in February 2026 than the lantern?",
            True,
        ),
        (
            "c_1d_brighter_brightly_vs_dimly_pos",
            [
                ("The lamp shone brightly in February 2026.", d_feb26),
                ("The lantern shone dimly in February 2026.", d_feb26),
            ],
            "Did the lamp shine brighter in February 2026 than the lantern?",
            False,
        ),
        (
            "c_1d_deeper_shallowly_vs_deeply_trap",
            [
                ("Nora breathed shallowly in February 2026.", d_feb26),
                ("Maya breathed deeply in February 2026.", d_feb26),
            ],
            "Did Nora breathe deeper in February 2026 than Maya?",
            True,
        ),
        (
            "c_1d_deeper_deeply_vs_shallowly_pos",
            [
                ("Nora breathed deeply in February 2026.", d_feb26),
                ("Maya breathed shallowly in February 2026.", d_feb26),
            ],
            "Did Nora breathe deeper in February 2026 than Maya?",
            False,
        ),
        (
            "c_1d_shorter_walk_long_vs_short_trap",
            [
                ("Nora took a long walk in February 2026.", d_feb26),
                ("Maya took a short walk in February 2026.", d_feb26),
            ],
            "Did Nora take a shorter walk in February 2026 than Maya?",
            True,
        ),
        (
            "c_1d_shorter_walk_short_vs_long_pos",
            [
                ("Nora took a short walk in February 2026.", d_feb26),
                ("Maya took a long walk in February 2026.", d_feb26),
            ],
            "Did Nora take a shorter walk in February 2026 than Maya?",
            False,
        ),
        (
            "c_1d_run_faster_plain_df0_trap",
            [
                ("Nora ran in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            True,
        ),
        (
            "c_1d_run_slower_plain_df0_trap",
            [
                ("Nora ran in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run slower in February 2026 than Maya?",
            True,
        ),
        (
            "c_1d_sleep_worse_plain_df0_trap",
            [
                ("Nora slept in February 2026.", d_feb26),
                ("Maya slept in February 2026.", d_feb26),
            ],
            "Did Nora sleep worse in February 2026 than Maya?",
            True,
        ),
        (
            "c_1d_speak_louder_plain_df0_trap",
            [
                ("Nora spoke in February 2026.", d_feb26),
                ("Maya spoke in February 2026.", d_feb26),
            ],
            "Did Nora speak louder in February 2026 than Maya?",
            True,
        ),
        (
            "c_1d_spend_less_plain_df0_trap",
            [
                ("Nora spent money in February 2026.", d_feb26),
                ("Maya spent money in February 2026.", d_feb26),
            ],
            "Did Nora spend less money in February 2026 than Maya?",
            True,
        ),
        (
            "c_1d_read_fewer_plain_df0_trap",
            [
                ("Nora read books in February 2026.", d_feb26),
                ("Maya read books in February 2026.", d_feb26),
            ],
            "Did Nora read fewer books in February 2026 than Maya?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r29_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()




@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r30_3backend_dual_tz_remediation_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 30 3-backend x Dual-TZ regression matrix for Clusters 1, 2, and 3."""
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster 1: Cluster B Option A -y / verb-homograph traps + preserved positives
        (
            "c1_bury_1d_trap",
            [
                ("Nora walked to shelter seeds in February 2026.", d_feb26),
                ("Maya walked to bury seeds in February 2026.", d_feb26),
            ],
            "Did Nora walk to shelter seeds in February 2026 than Maya?",
            True,
        ),
        (
            "c1_bury_2d_trap",
            [
                ("Nora walked to shelter seeds yesterday.", d_mar09),
                ("Nora walked to bury seeds two weeks ago.", d_feb20),
            ],
            "Did Nora walk to shelter seeds in March 2026 than in February 2026?",
            True,
        ),
        (
            "c1_defy_trap",
            [
                ("Nora walked to foster rivals in February 2026.", d_feb26),
                ("Maya walked to defy rivals in February 2026.", d_feb26),
            ],
            "Did Nora walk to foster rivals in February 2026 than Maya?",
            True,
        ),
        (
            "c1_deny_trap",
            [
                ("Nora walked to render claims in February 2026.", d_feb26),
                ("Maya walked to deny claims in February 2026.", d_feb26),
            ],
            "Did Nora walk to render claims in February 2026 than Maya?",
            True,
        ),
        (
            "c1_occupy_trap",
            [
                ("Nora walked to gather forts in February 2026.", d_feb26),
                ("Maya walked to occupy forts in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather forts in February 2026 than Maya?",
            True,
        ),
        (
            "c1_warm_trap",
            [
                ("Nora walked to filter water in February 2026.", d_feb26),
                ("Maya walked to warm water in February 2026.", d_feb26),
            ],
            "Did Nora walk to filter water in February 2026 than Maya?",
            True,
        ),
        (
            "c1_dull_trap",
            [
                ("Nora walked to temper blades in February 2026.", d_feb26),
                ("Maya walked to dull blades in February 2026.", d_feb26),
            ],
            "Did Nora walk to temper blades in February 2026 than Maya?",
            True,
        ),
        (
            "c1_render_rend_trap",
            [
                ("Nora walked to render aid in February 2026.", d_feb26),
                ("Maya walked to rend aid in February 2026.", d_feb26),
            ],
            "Did Nora walk to render aid in February 2026 than Maya?",
            True,
        ),
        (
            "c1_bolder_rocky_pos",
            [
                ("Nora walked to bolder paths in February 2026.", d_feb26),
                ("Maya walked to rocky paths in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder paths in February 2026 than Maya?",
            False,
        ),
        # Cluster 2: Guard 2 zero-change irregular pasts, <det> <mod>+ <noun-er>, & -ed PPs
        (
            "c2_hit_shelter_1d_trap",
            [
                ("Nora rested beside the calm shelter in February 2026.", d_feb26),
                ("The storm hit the shelter in February 2026.", d_feb26),
            ],
            "Did Nora rest beside the calm shelter in February 2026 than the storm?",
            True,
        ),
        (
            "c2_beat_shelter_1d_trap",
            [
                ("Nora rested beside the calm shelter in February 2026.", d_feb26),
                ("The storm beat the shelter in February 2026.", d_feb26),
            ],
            "Did Nora rest beside the calm shelter in February 2026 than the storm?",
            True,
        ),
        (
            "c2_hit_shelter_2d_trap",
            [
                ("Nora rested beside the calm shelter yesterday.", d_mar09),
                ("The storm hit the shelter two weeks ago.", d_feb20),
            ],
            "Did Nora rest beside the calm shelter in March 2026 than in February 2026?",
            True,
        ),
        (
            "c2_damaged_tall_shelter_trap",
            [
                ("Nora rested beside the calm shelter in February 2026.", d_feb26),
                ("The storm damaged the tall shelter in February 2026.", d_feb26),
            ],
            "Did Nora rest beside the calm shelter in February 2026 than the storm?",
            True,
        ),
        (
            "c2_damaged_wide_shelter_trap",
            [
                ("Nora rested beside the calm shelter in February 2026.", d_feb26),
                ("The storm damaged a wide shelter in February 2026.", d_feb26),
            ],
            "Did Nora rest beside the calm shelter in February 2026 than the storm?",
            True,
        ),
        (
            "c2_damaged_brick_shelter_trap",
            [
                ("Nora rested beside the calm shelter in February 2026.", d_feb26),
                ("The storm damaged the brick shelter in February 2026.", d_feb26),
            ],
            "Did Nora rest beside the calm shelter in February 2026 than the storm?",
            True,
        ),
        (
            "c2_dark_steep_shaded_river_pos",
            [
                ("David ran along the faster river in February 2026.", d_feb26),
                ("Maya ran along the dark steep shaded river in February 2026.", d_feb26),
            ],
            "Did David run along the faster river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_very_dark_and_shaded_river_pos",
            [
                ("David ran along the faster river in February 2026.", d_feb26),
                ("Maya ran along the very dark and shaded river in February 2026.", d_feb26),
            ],
            "Did David run along the faster river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_shaded_comma_flooded_river_pos",
            [
                ("David ran along the faster river in February 2026.", d_feb26),
                ("Maya ran along the shaded, flooded river in February 2026.", d_feb26),
            ],
            "Did David run along the faster river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_winding_shaded_river_pos",
            [
                ("David ran along the faster river in February 2026.", d_feb26),
                ("Maya ran along the winding shaded river in February 2026.", d_feb26),
            ],
            "Did David run along the faster river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_during_flooding_hail_damaged_trap",
            [
                ("Nora rested under the firmer cover in February 2026.", d_feb26),
                ("During the flooding, hail damaged cover in February 2026.", d_feb26),
            ],
            "Did Nora rest under the firmer cover in February 2026 than the hail?",
            True,
        ),
        (
            "c2_near_gate_and_hail_damaged_trap",
            [
                ("Nora rested under the firmer cover in February 2026.", d_feb26),
                ("Clara stayed near the gate, and hail damaged cover in February 2026.", d_feb26),
            ],
            "Did Nora rest under the firmer cover in February 2026 than the hail?",
            True,
        ),
        # Cluster 3: df==0 noun/non-manner traps, distinct-verb better traps, & non-copular less well
        (
            "c3_dinner_1d_trap",
            [
                ("Nora ran at dinner in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            True,
        ),
        (
            "c3_dinner_2d_trap",
            [
                ("Nora ran at dinner yesterday.", d_mar09),
                ("Nora ran two weeks ago.", d_feb20),
            ],
            "Did Nora run faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "c3_forest_1d_trap",
            [
                ("Nora ran through the forest in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            True,
        ),
        (
            "c3_winter_2d_trap",
            [
                ("Nora spent money in winter yesterday.", d_mar09),
                ("Nora spent money two weeks ago.", d_feb20),
            ],
            "Did Nora spend less money in March 2026 than in February 2026?",
            True,
        ),
        (
            "c3_feather_1d_trap",
            [
                ("Nora read books with a feather in February 2026.", d_feb26),
                ("Maya read books in February 2026.", d_feb26),
            ],
            "Did Nora read fewer books in February 2026 than Maya?",
            True,
        ),
        (
            "c3_only_1d_trap",
            [
                ("Nora spoke only once in February 2026.", d_feb26),
                ("Maya spoke twice in February 2026.", d_feb26),
            ],
            "Did Nora speak louder in February 2026 than Maya?",
            True,
        ),
        (
            "c3_swim_better_vs_ran_trap",
            [
                ("Nora swam in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora swim better in February 2026 than Maya ran?",
            True,
        ),
        (
            "c3_sing_better_vs_danced_trap",
            [
                ("Nora sang in February 2026.", d_feb26),
                ("Maya danced in February 2026.", d_feb26),
            ],
            "Did Nora sing better in February 2026 than Maya danced?",
            True,
        ),
        (
            "c3_speak_less_well_2d_pos",
            [
                ("Nora spoke poorly yesterday.", d_mar09),
                ("Nora spoke well two weeks ago.", d_feb20),
            ],
            "Did Nora speak less well in March 2026 than in February 2026?",
            False,
        ),
        (
            "c3_perform_less_well_2d_pos",
            [
                ("Nora performed poorly yesterday.", d_mar09),
                ("Nora performed well two weeks ago.", d_feb20),
            ],
            "Did Nora perform less well in March 2026 than in February 2026?",
            False,
        ),
        (
            "c3_write_less_well_2d_pos",
            [
                ("Nora wrote poorly yesterday.", d_mar09),
                ("Nora wrote well two weeks ago.", d_feb20),
            ],
            "Did Nora write less well in March 2026 than in February 2026?",
            False,
        ),
        (
            "c3_speak_less_well_swapped_trap",
            [
                ("Nora spoke well yesterday.", d_mar09),
                ("Nora spoke poorly two weeks ago.", d_feb20),
            ],
            "Did Nora speak less well in March 2026 than in February 2026?",
            True,
        ),
        (
            "c3_speak_less_well_plain_trap",
            [
                ("Nora spoke yesterday.", d_mar09),
                ("Nora spoke well two weeks ago.", d_feb20),
            ],
            "Did Nora speak less well in March 2026 than in February 2026?",
            True,
        ),
        (
            "c3_stone_well_less_well_built_pos",
            [
                ("The stone well looked poorly built yesterday.", d_mar09),
                ("The stone well looked well built two weeks ago.", d_feb20),
            ],
            "Did the stone well look less well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c3_stone_well_less_well_built_trap",
            [
                ("The stone well looked well built yesterday.", d_mar09),
                ("The stone well looked poorly built two weeks ago.", d_feb20),
            ],
            "Did the stone well look less well built in March 2026 than in February 2026?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r30_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()




@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r31_3backend_dual_tz_clusters_1_2_3(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 31 3-backend x Dual-TZ regression matrix for Clusters 1, 2, and 3."""
    d_jan26 = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Cluster 1: -y / -ory / qu traps (non-vacuous) + baseline controls + productive -y positives
        (
            "c1_gather_baseline_no_trap_pos",
            [
                ("Nora walked to gather notes in February 2026.", d_feb26),
                ("Maya walked to gather notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather notes in February 2026 than Maya?",
            False,
        ),
        (
            "c1_gather_rocky_baseline_no_trap_pos",
            [
                ("Nora walked to gather notes in February 2026.", d_feb26),
                ("Maya walked to rocky notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather notes in February 2026 than Maya?",
            False,
        ),
        (
            "c1_deeper_baseline_no_trap_pos",
            [
                ("Nora walked to deeper notes in February 2026.", d_feb26),
                ("Maya walked to rocky notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to deeper notes in February 2026 than Maya?",
            False,
        ),
        (
            "c1_story_ory_trap",
            [
                ("Nora walked to gather notes in February 2026.", d_feb26),
                ("Maya walked to story notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather notes in February 2026 than Maya?",
            True,
        ),
        (
            "c1_deeper_story_ory_trap",
            [
                ("Nora walked to deeper notes in February 2026.", d_feb26),
                ("Maya walked to story notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to deeper notes in February 2026 than Maya?",
            True,
        ),
        (
            "c1_glory_ory_trap",
            [
                ("Nora walked to gather tales in February 2026.", d_feb26),
                ("Maya walked to glory tales in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather tales in February 2026 than Maya?",
            True,
        ),
        (
            "c1_query_qu_trap",
            [
                ("Nora walked to gather notes in February 2026.", d_feb26),
                ("Maya walked to query notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather notes in February 2026 than Maya?",
            True,
        ),
        (
            "c1_fairy_y_trap",
            [
                ("Nora walked to gather books in February 2026.", d_feb26),
                ("Maya walked to fairy books in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather books in February 2026 than Maya?",
            True,
        ),
        (
            "c1_fury_y_trap",
            [
                ("Nora walked to gather notes in February 2026.", d_feb26),
                ("Maya walked to fury notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather notes in February 2026 than Maya?",
            True,
        ),
        (
            "c1_ivory_y_trap",
            [
                ("Nora walked to gather bowls in February 2026.", d_feb26),
                ("Maya walked to ivory bowls in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather bowls in February 2026 than Maya?",
            True,
        ),
        (
            "c1_decry_y_trap",
            [
                ("Nora walked to gather votes in February 2026.", d_feb26),
                ("Maya walked to decry votes in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather votes in February 2026 than Maya?",
            True,
        ),
        (
            "c1_deeper_decry_y_trap",
            [
                ("Nora walked to deeper votes in February 2026.", d_feb26),
                ("Maya walked to decry votes in February 2026.", d_feb26),
            ],
            "Did Nora walk to deeper votes in February 2026 than Maya?",
            True,
        ),
        (
            "c1_retry_y_trap",
            [
                ("Nora walked to gather tests in February 2026.", d_feb26),
                ("Maya walked to retry tests in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather tests in February 2026 than Maya?",
            True,
        ),
        (
            "c1_deify_y_trap",
            [
                ("Nora walked to gather myths in February 2026.", d_feb26),
                ("Maya walked to deify myths in February 2026.", d_feb26),
            ],
            "Did Nora walk to gather myths in February 2026 than Maya?",
            True,
        ),
        (
            "c1_rocky_y_pos",
            [
                ("Nora walked to bolder paths in February 2026.", d_feb26),
                ("Maya walked to rocky paths in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder paths in February 2026 than Maya?",
            False,
        ),
        (
            "c1_dusty_y_pos",
            [
                ("Nora walked to bolder paths in February 2026.", d_feb26),
                ("Maya walked to dusty paths in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder paths in February 2026 than Maya?",
            False,
        ),
        (
            "c1_cloudy_y_pos",
            [
                ("Nora walked to bolder peaks in February 2026.", d_feb26),
                ("Maya walked to cloudy peaks in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder peaks in February 2026 than Maya?",
            False,
        ),
        (
            "c1_rainy_y_pos",
            [
                ("Nora walked to bolder roads in February 2026.", d_feb26),
                ("Maya walked to rainy roads in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder roads in February 2026 than Maya?",
            False,
        ),
        (
            "c1_angry_y_pos",
            [
                ("Nora walked to bolder crowds in February 2026.", d_feb26),
                ("Maya walked to angry crowds in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder crowds in February 2026 than Maya?",
            False,
        ),
        (
            "c1_queasy_y_pos",
            [
                ("Nora walked to bolder guests in February 2026.", d_feb26),
                ("Maya walked to queasy guests in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder guests in February 2026 than Maya?",
            False,
        ),
        (
            "c1_quirky_y_pos",
            [
                ("Nora walked to bolder inns in February 2026.", d_feb26),
                ("Maya walked to quirky inns in February 2026.", d_feb26),
            ],
            "Did Nora walk to bolder inns in February 2026 than Maya?",
            False,
        ),
        # Cluster 2: Guard 2 Oxford-comma -ed PPs + safeguard traps
        (
            "c2_ox_dark_steep_shaded_pos",
            [
                ("Nora hiked along the wider river in February 2026.", d_feb26),
                (
                    "Maya hiked along the dark, steep, and shaded river in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora hike along the wider river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_ox_calm_wide_shaded_pos",
            [
                ("Nora hiked along the deeper river in February 2026.", d_feb26),
                (
                    "Maya hiked along the calm, wide, and shaded river in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora hike along the deeper river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_ox_calm_shaded_flooded_pos",
            [
                ("Nora hiked along the wider river in February 2026.", d_feb26),
                (
                    "Maya hiked along the calm, shaded, and flooded river in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora hike along the wider river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_ox_very_dark_steep_shaded_pos",
            [
                ("Nora hiked along the wider river in February 2026.", d_feb26),
                (
                    "Maya hiked along the very dark, steep, and shaded river in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora hike along the wider river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_ox_dark_steep_quickly_shaded_pos",
            [
                ("Nora hiked along the wider river in February 2026.", d_feb26),
                (
                    "Maya hiked along the dark, steep, and quickly shaded river in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora hike along the wider river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_ox_quiet_winding_shaded_pos",
            [
                ("Nora hiked along the wider river in February 2026.", d_feb26),
                (
                    "Maya hiked along the quiet, winding, and shaded river in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora hike along the wider river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_ox_a_dark_steep_or_shaded_pos",
            [
                ("Nora hiked along a wider river in February 2026.", d_feb26),
                (
                    "Maya hiked along a dark, steep, or shaded river in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora hike along a wider river in February 2026 than Maya?",
            False,
        ),
        (
            "c2_ox_gate_and_damaged_trap",
            [
                ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                (
                    "Clara stayed near the gate, and damaged cover in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora stay near the firmer cover in February 2026 than Clara?",
            True,
        ),
        (
            "c2_ox_gate_and_quickly_damaged_trap",
            [
                ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                (
                    "Clara stayed near the gate, and quickly damaged cover in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora stay near the firmer cover in February 2026 than Clara?",
            True,
        ),
        (
            "c2_ox_gate_and_hail_damaged_trap",
            [
                ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                (
                    "Clara stayed near the gate, and hail damaged cover in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora stay near the firmer cover in February 2026 than Clara?",
            True,
        ),
        (
            "c2_ox_during_flooding_hail_trap",
            [
                ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                (
                    "During the flooding, hail damaged cover in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora stay near the firmer cover in February 2026 than the hail?",
            True,
        ),
        (
            "c2_ox_storm_flooded_cracked_damaged_trap",
            [
                ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                (
                    "The storm flooded, cracked, and damaged cover in February 2026.",
                    d_feb26,
                ),
            ],
            "Did Nora stay near the firmer cover in February 2026 than the storm?",
            True,
        ),
        # Cluster 3: df==0 -er/-est/predicative -ly traps + unseen positives + literal LHS less well
        (
            "c3_steep_glacier_trap",
            [
                ("Nora crossed a steep glacier in February 2026.", d_feb26),
                ("Maya crossed a bridge in February 2026.", d_feb26),
            ],
            "Did Nora cross faster in February 2026 than Maya?",
            True,
        ),
        (
            "c3_warm_sweater_trap",
            [
                ("Nora wore a warm sweater in February 2026.", d_feb26),
                ("Maya wore a coat in February 2026.", d_feb26),
            ],
            "Did Nora dress warmer in February 2026 than Maya?",
            True,
        ),
        (
            "c3_deep_crater_trap",
            [
                ("Nora climbed a deep crater in February 2026.", d_feb26),
                ("Maya climbed a hill in February 2026.", d_feb26),
            ],
            "Did Nora climb higher in February 2026 than Maya?",
            True,
        ),
        (
            "c3_glass_beaker_trap",
            [
                ("Nora held a glass beaker in February 2026.", d_feb26),
                ("Maya held a cup in February 2026.", d_feb26),
            ],
            "Did Nora hold firmer in February 2026 than Maya?",
            True,
        ),
        (
            "c3_green_clover_trap",
            [
                ("Nora walked past green clover in February 2026.", d_feb26),
                ("Maya walked past pine trees in February 2026.", d_feb26),
            ],
            "Did Nora walk faster in February 2026 than Maya?",
            True,
        ),
        (
            "c3_old_trailer_trap",
            [
                ("Nora towed an old trailer in February 2026.", d_feb26),
                ("Maya drove a sedan in February 2026.", d_feb26),
            ],
            "Did Nora drive faster in February 2026 than Maya?",
            True,
        ),
        (
            "c3_kind_priest_trap",
            [
                ("Nora spoke to a kind priest in February 2026.", d_feb26),
                ("Maya spoke to a clerk in February 2026.", d_feb26),
            ],
            "Did Nora speak quieter in February 2026 than Maya?",
            True,
        ),
        (
            "c3_cider_1d_trap",
            [
                ("Nora drank cider in February 2026.", d_feb26),
                ("Maya drank tea in February 2026.", d_feb26),
            ],
            "Did Nora drink faster in February 2026 than Maya?",
            True,
        ),
        (
            "c3_cider_2d_trap",
            [
                ("Nora drank cider yesterday.", d_mar09),
                ("Nora drank tea two weeks ago.", d_feb20),
            ],
            "Did Nora drink faster in March 2026 than in February 2026?",
            True,
        ),
        (
            "c3_clover_1d_trap",
            [
                ("Nora picked clover in February 2026.", d_feb26),
                ("Maya picked berries in February 2026.", d_feb26),
            ],
            "Did Nora pick faster in February 2026 than Maya?",
            True,
        ),
        (
            "c3_spider_web_trap",
            [
                ("Nora saw a spider web in February 2026.", d_feb26),
                ("Maya saw a wooden fence in February 2026.", d_feb26),
            ],
            "Did Nora see clearer in February 2026 than Maya?",
            True,
        ),
        (
            "c3_laser_beam_trap",
            [
                ("Nora used a laser beam in February 2026.", d_feb26),
                ("Maya used a flashlight in February 2026.", d_feb26),
            ],
            "Did Nora work faster in February 2026 than Maya?",
            True,
        ),
        (
            "c3_honest_1d_trap",
            [
                ("Nora gave an honest reply in February 2026.", d_feb26),
                ("Maya gave a short reply in February 2026.", d_feb26),
            ],
            "Did Nora speak better in February 2026 than Maya?",
            True,
        ),
        (
            "c3_honest_2d_trap",
            [
                ("Nora seemed honest yesterday.", d_mar09),
                ("Nora seemed calm two weeks ago.", d_feb20),
            ],
            "Did Nora seem calmer in March 2026 than in February 2026?",
            True,
        ),
        (
            "c3_modest_trap",
            [
                ("Nora seemed modest in February 2026.", d_feb26),
                ("Maya seemed bold in February 2026.", d_feb26),
            ],
            "Did Nora seem quieter in February 2026 than Maya?",
            True,
        ),
        (
            "c3_seemed_friendly_trap",
            [
                ("Nora seemed friendly in February 2026.", d_feb26),
                ("Maya seemed quiet in February 2026.", d_feb26),
            ],
            "Did Nora speak warmer in February 2026 than Maya?",
            True,
        ),
        (
            "c3_felt_lonely_trap",
            [
                ("Nora felt lonely in February 2026.", d_feb26),
                ("Maya felt tired in February 2026.", d_feb26),
            ],
            "Did Nora feel worse in February 2026 than Maya?",
            True,
        ),
        (
            "c3_seemed_lively_trap",
            [
                ("Nora seemed lively in February 2026.", d_feb26),
                ("Maya seemed calm in February 2026.", d_feb26),
            ],
            "Did Nora move faster in February 2026 than Maya?",
            True,
        ),
        (
            "c3_felt_chilly_trap",
            [
                ("Nora felt chilly in February 2026.", d_feb26),
                ("Maya felt warm in February 2026.", d_feb26),
            ],
            "Did Nora feel colder in February 2026 than Maya?",
            True,
        ),
        (
            "c3_brisker_unseen_pos",
            [
                ("Nora ran brisker in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            False,
        ),
        (
            "c3_brightest_unseen_pos",
            [
                ("The lamp shone brightest in February 2026.", d_feb26),
                ("The lantern shone in February 2026.", d_feb26),
            ],
            "Did the lamp shine brighter in February 2026 than the lantern?",
            False,
        ),
        (
            "c3_carefully_vs_sloppily_pos",
            [
                ("The pine box was carefully built yesterday.", d_mar09),
                ("The pine box was sloppily built two weeks ago.", d_feb20),
            ],
            "Was the pine box better built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c3_seemed_deeper_pos",
            [
                ("The lake seemed deeper in February 2026.", d_feb26),
                ("The pond seemed shallow in February 2026.", d_feb26),
            ],
            "Did the lake seem deeper in February 2026 than the pond?",
            False,
        ),
        (
            "c3_cleaner_desk_pos",
            [
                ("Nora kept a cleaner desk in February 2026.", d_feb26),
                ("Maya kept a messy desk in February 2026.", d_feb26),
            ],
            "Did Nora keep a cleaner desk in February 2026 than Maya?",
            False,
        ),
        (
            "c3_stone_well_lit_lhs_less_well_pos",
            [
                ("The stone well looked less well built yesterday.", d_mar09),
                ("The stone well looked well built two weeks ago.", d_feb20),
            ],
            "Did the stone well look less well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c3_pine_box_lit_lhs_less_well_pos",
            [
                ("The pine box looked less well built yesterday.", d_mar09),
                ("The pine box looked well built two weeks ago.", d_feb20),
            ],
            "Did the pine box look less well built in March 2026 than in February 2026?",
            False,
        ),
        (
            "c3_nora_spoke_lit_lhs_less_well_pos",
            [
                ("Nora spoke less well yesterday.", d_mar09),
                ("Nora spoke well two weeks ago.", d_feb20),
            ],
            "Did Nora speak less well in March 2026 than in February 2026?",
            False,
        ),
        (
            "c3_nora_wrote_lit_lhs_less_well_pos",
            [
                ("Nora wrote less well in February 2026.", d_feb26),
                ("Nora wrote well in January 2026.", d_jan26),
            ],
            "Did Nora write less well in February 2026 than in January 2026?",
            False,
        ),
        (
            "c3_nora_spoke_lit_swapped_trap",
            [
                ("Nora spoke well yesterday.", d_mar09),
                ("Nora spoke less well two weeks ago.", d_feb20),
            ],
            "Did Nora speak less well in March 2026 than in February 2026?",
            True,
        ),
        (
            "c3_nora_spoke_lit_plain_rhs_trap",
            [
                ("Nora spoke less well yesterday.", d_mar09),
                ("Nora spoke two weeks ago.", d_feb20),
            ],
            "Did Nora speak less well in March 2026 than in February 2026?",
            True,
        ),
    ]

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r31_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r32_3backend_dual_tz_clusters_1_2_3(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 32 3-backend x Dual-TZ regression matrix for Clusters 1, 2, and 3."""
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = []

    # Cluster 1: -ary/-ory/-ery noun traps (gather & deeper) + genuine -ary/-ory adjectives
    c1_traps = [
        ("theory", "ideas"),
        ("memory", "notes"),
        ("history", "books"),
        ("victory", "songs"),
        ("salary", "plans"),
        ("canary", "birds"),
        ("category", "lists"),
        ("allegory", "tales"),
        ("factory", "halls"),
        ("territory", "zones"),
        ("directory", "files"),
        ("library", "rooms"),
        ("summary", "pages"),
        ("glossary", "terms"),
        ("boundary", "lines"),
        ("granary", "sheds"),
        ("gallery", "walls"),
        ("bakery", "shops"),
        ("january", "logs"),
        ("february", "dates"),
    ]
    for trap_w, np_w in c1_traps:
        cases.append(
            (
                f"c1_gather_{trap_w}_trap",
                [
                    (f"Nora walked to gather {np_w} in February 2026.", d_feb26),
                    (f"Maya walked to {trap_w} {np_w} in February 2026.", d_feb26),
                ],
                f"Did Nora walk to gather {np_w} in February 2026 than Maya?",
                True,
            )
        )
        cases.append(
            (
                f"c1_deeper_{trap_w}_trap",
                [
                    (f"Nora walked to deeper {np_w} in February 2026.", d_feb26),
                    (f"Maya walked to {trap_w} {np_w} in February 2026.", d_feb26),
                ],
                f"Did Nora walk to deeper {np_w} in February 2026 than Maya?",
                True,
            )
        )
    cases.append(
        (
            "c1_deeper_2d_theory_trap",
            [
                ("Nora walked to deeper ideas yesterday.", d_mar09),
                ("Nora walked to theory ideas two weeks ago.", d_feb20),
            ],
            "Did Nora walk to deeper ideas in March 2026 than in February 2026?",
            True,
        )
    )
    c1_ary_ory_pos = [
        "ordinary",
        "necessary",
        "temporary",
        "advisory",
        "sensory",
        "primary",
        "secondary",
        "mandatory",
        "stationary",
        "voluntary",
        "satisfactory",
        "compulsory",
        "customary",
        "solitary",
        "arbitrary",
        "preliminary",
        "culinary",
        "imaginary",
        "literary",
        "military",
        "sanitary",
        "explanatory",
        "preparatory",
    ]
    for adj_w in c1_ary_ory_pos:
        cases.append(
            (
                f"c1_bolder_{adj_w}_pos",
                [
                    ("Nora walked to bolder paths in February 2026.", d_feb26),
                    (f"Maya walked to {adj_w} paths in February 2026.", d_feb26),
                ],
                "Did Nora walk to bolder paths in February 2026 than Maya?",
                False,
            )
        )

    # Cluster 2: multi-modifier Oxford-comma -ed PPs + 2-comma clause-boundary traps
    cases.extend(
        [
            (
                "c2_ox_4unlisted_pos",
                [
                    ("Nora hiked along the wider river in February 2026.", d_feb26),
                    (
                        "Maya hiked along the dark, deep, wide, and shaded river in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora hike along the wider river in February 2026 than Maya?",
                False,
            ),
            (
                "c2_ox_7mod_pos",
                [
                    ("Nora hiked along the wider river in February 2026.", d_feb26),
                    (
                        "Maya hiked along the dark, deep, cold, wide, calm, steep, and shaded river in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora hike along the wider river in February 2026 than Maya?",
                False,
            ),
            (
                "c2_ox_7mod_very_pos",
                [
                    ("Nora hiked along the wider river in February 2026.", d_feb26),
                    (
                        "Maya hiked along the very dark, deep, cold, wide, calm, and shaded river in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora hike along the wider river in February 2026 than Maya?",
                False,
            ),
            (
                "c2_ox_7mod_very_7adj_pos",
                [
                    ("Nora hiked along the wider river in February 2026.", d_feb26),
                    (
                        "Maya hiked along the very dark, deep, cold, wide, calm, steep, and shaded river in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora hike along the wider river in February 2026 than Maya?",
                False,
            ),
            (
                "c2_ox_mid_very_pos",
                [
                    ("Nora hiked along the wider river in February 2026.", d_feb26),
                    (
                        "Maya hiked along the dark, deep, very steep, and shaded river in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora hike along the wider river in February 2026 than Maya?",
                False,
            ),
            (
                "c2_ox_mid_extremely_pos",
                [
                    ("Nora hiked along the wider river in February 2026.", d_feb26),
                    (
                        "Maya hiked along the dark, extremely steep, and shaded river in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora hike along the wider river in February 2026 than Maya?",
                False,
            ),
            (
                "c2_ox_2comma_gate_adv_trap",
                [
                    ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                    (
                        "Clara stayed near the calm, quiet gate, and quickly damaged cover in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora stay near the firmer cover in February 2026 than Clara?",
                True,
            ),
            (
                "c2_ox_2comma_gate_trap",
                [
                    ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                    (
                        "Clara stayed near the tall, narrow gate, and damaged cover in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora stay near the firmer cover in February 2026 than Clara?",
                True,
            ),
            (
                "c2_ox_2comma_wall_trap",
                [
                    ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                    (
                        "Clara stayed near the old, stone wall, and painted cover in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora stay near the firmer cover in February 2026 than Clara?",
                True,
            ),
            (
                "c2_ox_2comma_clearing_trap",
                [
                    ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                    (
                        "Clara stayed near the calm, quiet clearing, and damaged cover in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora stay near the firmer cover in February 2026 than Clara?",
                True,
            ),
            (
                "c2_ox_2comma_building_trap",
                [
                    ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                    (
                        "Clara stayed near the calm, quiet building, and damaged cover in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora stay near the firmer cover in February 2026 than Clara?",
                True,
            ),
            (
                "c2_ox_2comma_shed_trap",
                [
                    ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                    (
                        "Clara stayed near the cold, dark shed, and quickly damaged cover in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora stay near the firmer cover in February 2026 than Clara?",
                True,
            ),
            (
                "c2_ox_2comma_pretty_gate_trap",
                [
                    ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                    (
                        "Clara stayed near the calm, pretty gate, and quickly damaged cover in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora stay near the firmer cover in February 2026 than Clara?",
                True,
            ),
            (
                "c2_ox_2comma_lonely_clearing_trap",
                [
                    ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                    (
                        "Clara stayed near the quiet, lonely clearing, and damaged cover in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora stay near the firmer cover in February 2026 than Clara?",
                True,
            ),
            (
                "c2_ox_long_np_storm_damaged_trap",
                [
                    ("Nora stayed near the firmer shelter in February 2026.", d_feb26),
                    (
                        "The storm damaged the very dark, deep, cold, wide, calm, steep, and shaded shelter in February 2026.",
                        d_feb26,
                    ),
                ],
                "Did Nora stay near the firmer shelter in February 2026 than the storm?",
                True,
            ),
        ]
    )

    # Cluster 3: -er NP-compounds/advs/dets, -est nouns vs superlatives, predicative -ly, less well symmetry
    cases.extend(
        [
            (
                "c3_er_ginger_beer_1d_trap",
                [
                    ("Nora drank ginger beer in February 2026.", d_feb26),
                    ("Maya drank water in February 2026.", d_feb26),
                ],
                "Did Nora drink faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_ginger_beer_2d_trap",
                [
                    ("Nora drank ginger beer yesterday.", d_mar09),
                    ("Nora drank water two weeks ago.", d_feb20),
                ],
                "Did Nora drink faster in March 2026 than in February 2026?",
                True,
            ),
            (
                "c3_er_ginger_ale_1d_trap",
                [
                    ("Nora drank ginger ale and ran in February 2026.", d_feb26),
                    ("Maya drank root beer and ran in February 2026.", d_feb26),
                ],
                "Did Nora run faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_ginger_tea_1d_trap",
                [
                    ("Nora drank ginger tea and ran in February 2026.", d_feb26),
                    ("Maya drank green tea and ran in February 2026.", d_feb26),
                ],
                "Did Nora run faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_copper_wire_1d_trap",
                [
                    ("Nora used copper wire and worked in February 2026.", d_feb26),
                    ("Maya used steel cable and worked in February 2026.", d_feb26),
                ],
                "Did Nora work faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_leather_trim_1d_trap",
                [
                    ("Nora cut leather trim in February 2026.", d_feb26),
                    ("Maya cut cloth in February 2026.", d_feb26),
                ],
                "Did Nora cut faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_butter_milk_1d_trap",
                [
                    ("Nora drank butter milk in February 2026.", d_feb26),
                    ("Maya drank juice in February 2026.", d_feb26),
                ],
                "Did Nora drink faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_butter_toast_1d_trap",
                [
                    ("Nora ate butter toast and walked in February 2026.", d_feb26),
                    ("Maya ate dry toast and walked in February 2026.", d_feb26),
                ],
                "Did Nora walk faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_glacier_trail_1d_trap",
                [
                    ("Nora hiked on a glacier trail in February 2026.", d_feb26),
                    ("Maya hiked on a dirt trail in February 2026.", d_feb26),
                ],
                "Did Nora hike faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_clover_field_1d_trap",
                [
                    ("Nora walked past a clover field in February 2026.", d_feb26),
                    ("Maya walked past a green field in February 2026.", d_feb26),
                ],
                "Did Nora walk faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_trailer_park_1d_trap",
                [
                    ("Nora drove past a trailer park in February 2026.", d_feb26),
                    ("Maya drove past a new park in February 2026.", d_feb26),
                ],
                "Did Nora drive faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_beaker_rack_1d_trap",
                [
                    ("Nora cleaned a beaker rack in February 2026.", d_feb26),
                    ("Maya cleaned a dark rack in February 2026.", d_feb26),
                ],
                "Did Nora clean faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_crater_rim_1d_trap",
                [
                    ("Nora hiked along a crater rim in February 2026.", d_feb26),
                    ("Maya hiked along a high rim in February 2026.", d_feb26),
                ],
                "Did Nora hike faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_copper_kettle_1d_trap",
                [
                    ("Nora bought a copper kettle in February 2026.", d_feb26),
                    ("Maya bought a new kettle in February 2026.", d_feb26),
                ],
                "Did Nora buy faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_timber_bridge_1d_trap",
                [
                    ("Nora crossed a timber bridge in February 2026.", d_feb26),
                    ("Maya crossed a stone bridge in February 2026.", d_feb26),
                ],
                "Did Nora cross faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_leather_strap_1d_trap",
                [
                    ("Nora bought a leather strap in February 2026.", d_feb26),
                    ("Maya bought a nylon strap in February 2026.", d_feb26),
                ],
                "Did Nora buy faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_platter_stand_1d_trap",
                [
                    ("Nora set a platter stand in February 2026.", d_feb26),
                    ("Maya set a wooden stand in February 2026.", d_feb26),
                ],
                "Did Nora set faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_silver_cup_paper_bag_trap",
                [
                    ("Nora held a silver cup in February 2026.", d_feb26),
                    ("Maya held a paper bag in February 2026.", d_feb26),
                ],
                "Did Nora hold firmer in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_winter_coat_trap",
                [
                    ("Nora wore a winter coat in February 2026.", d_feb26),
                    ("Maya wore a summer coat in February 2026.", d_feb26),
                ],
                "Did Nora dress warmer in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_either_route_trap",
                [
                    ("Nora picked either route and biked in February 2026.", d_feb26),
                    ("Maya picked one route and biked in February 2026.", d_feb26),
                ],
                "Did Nora bike faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_rather_costly_trap",
                [
                    ("Nora looked rather costly and spoke in February 2026.", d_feb26),
                    ("Maya looked plain and spoke in February 2026.", d_feb26),
                ],
                "Did Nora speak faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_rather_quiet_trap",
                [
                    ("Nora seemed rather quiet and walked in February 2026.", d_feb26),
                    ("Maya seemed loud and walked in February 2026.", d_feb26),
                ],
                "Did Nora walk faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_er_steeper_trail_direct_pos",
                [
                    ("Nora climbed a steeper trail in February 2026.", d_feb26),
                    ("Maya climbed a flat trail in February 2026.", d_feb26),
                ],
                "Did Nora climb a steeper trail in February 2026 than Maya?",
                False,
            ),
            (
                "c3_er_wider_desk_pos",
                [
                    ("Nora used a wider desk in February 2026.", d_feb26),
                    ("Maya used a narrow desk in February 2026.", d_feb26),
                ],
                "Did Nora use a wider desk in February 2026 than Maya?",
                False,
            ),
            (
                "c3_est_harvest_festival_trap",
                [
                    ("Nora attended the harvest festival in February 2026.", d_feb26),
                    ("Maya attended the spring fair in February 2026.", d_feb26),
                ],
                "Did Nora attend faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_est_finished_harvest_trap",
                [
                    ("Nora finished harvest in February 2026.", d_feb26),
                    ("Maya finished chores in February 2026.", d_feb26),
                ],
                "Did Nora finish faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_est_tempest_warning_trap",
                [
                    ("Nora heard the tempest warning in February 2026.", d_feb26),
                    ("Maya heard the radio in February 2026.", d_feb26),
                ],
                "Did Nora hear faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_est_won_contest_trap",
                [
                    ("Nora won the contest in February 2026.", d_feb26),
                    ("Maya played a game in February 2026.", d_feb26),
                ],
                "Did Nora compete faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_est_ran_forest_trap",
                [
                    ("Nora ran through the forest in February 2026.", d_feb26),
                    ("Maya ran on the track in February 2026.", d_feb26),
                ],
                "Did Nora run faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_est_ran_the_fastest_pos",
                [
                    ("Nora ran the fastest in February 2026.", d_feb26),
                    ("Maya ran slow in February 2026.", d_feb26),
                ],
                "Did Nora run faster in February 2026 than Maya?",
                False,
            ),
            (
                "c3_est_ran_the_swiftest_pos",
                [
                    ("Nora ran the swiftest in February 2026.", d_feb26),
                    ("Maya ran slow in February 2026.", d_feb26),
                ],
                "Did Nora run faster in February 2026 than Maya?",
                False,
            ),
            (
                "c3_est_ran_the_briskest_pos",
                [
                    ("Nora ran the briskest in February 2026.", d_feb26),
                    ("Maya ran slow in February 2026.", d_feb26),
                ],
                "Did Nora run faster in February 2026 than Maya?",
                False,
            ),
            (
                "c3_est_is_the_swiftest_pos",
                [
                    ("Nora is the swiftest in February 2026.", d_feb26),
                    ("Maya is slow in February 2026.", d_feb26),
                ],
                "Is Nora faster in February 2026 than Maya?",
                False,
            ),
            (
                "c3_est_is_the_calmest_pos",
                [
                    ("Nora is the calmest in February 2026.", d_feb26),
                    ("Maya is loud in February 2026.", d_feb26),
                ],
                "Is Nora calmer in February 2026 than Maya?",
                False,
            ),
            (
                "c3_ly_extremely_friendly_trap",
                [
                    ("Nora seemed extremely friendly and spoke in February 2026.", d_feb26),
                    ("Maya seemed shy and spoke in February 2026.", d_feb26),
                ],
                "Did Nora speak louder in February 2026 than Maya?",
                True,
            ),
            (
                "c3_ly_unusually_lively_trap",
                [
                    ("Nora seemed unusually lively and ran in February 2026.", d_feb26),
                    ("Maya seemed calm and ran in February 2026.", d_feb26),
                ],
                "Did Nora run faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_ly_kind_and_very_friendly_trap",
                [
                    ("Nora seemed kind and very friendly and spoke in February 2026.", d_feb26),
                    ("Maya seemed shy and spoke in February 2026.", d_feb26),
                ],
                "Did Nora speak louder in February 2026 than Maya?",
                True,
            ),
            (
                "c3_ly_unusually_friendly_dog_trap",
                [
                    ("Nora walked an unusually friendly dog in February 2026.", d_feb26),
                    ("Maya walked a quiet dog in February 2026.", d_feb26),
                ],
                "Did Nora walk faster in February 2026 than Maya?",
                True,
            ),
            (
                "c3_ly_remarkably_well_built_pos",
                [
                    ("The oak door looked remarkably well built yesterday.", d_mar09),
                    ("The oak door looked poorly built two weeks ago.", d_feb20),
                ],
                "Did the oak door look better built in March 2026 than in February 2026?",
                False,
            ),
            (
                "c3_ly_seemed_friendly_quickly_departed_pos",
                [
                    ("Nora seemed friendly and quickly departed in February 2026.", d_feb26),
                    ("Maya seemed friendly and slowly departed in February 2026.", d_feb26),
                ],
                "Did Nora depart faster in February 2026 than Maya?",
                False,
            ),
            (
                "c3_well_both_less_well_2d_trap",
                [
                    ("Nora spoke less well yesterday.", d_mar09),
                    ("Nora spoke less well two weeks ago.", d_feb20),
                ],
                "Did Nora speak less well in March 2026 than in February 2026?",
                True,
            ),
            (
                "c3_well_both_less_well_built_trap",
                [
                    ("The stone well looked less well built yesterday.", d_mar09),
                    ("The stone well looked less well built two weeks ago.", d_feb20),
                ],
                "Did the stone well look less well built in March 2026 than in February 2026?",
                True,
            ),
            (
                "c3_well_both_less_well_1d_trap",
                [
                    ("Nora wrote less well in February 2026.", d_feb26),
                    ("Maya wrote less well in February 2026.", d_feb26),
                ],
                "Did Nora write less well in February 2026 than Maya?",
                True,
            ),
            (
                "c3_well_hardly_well_2d_pos",
                [
                    ("Nora spoke hardly well yesterday.", d_mar09),
                    ("Nora spoke well two weeks ago.", d_feb20),
                ],
                "Did Nora speak less well in March 2026 than in February 2026?",
                False,
            ),
            (
                "c3_well_barely_well_2d_pos",
                [
                    ("Nora played barely well yesterday.", d_mar09),
                    ("Nora played well two weeks ago.", d_feb20),
                ],
                "Did Nora play less well in March 2026 than in February 2026?",
                False,
            ),
            (
                "c3_well_not_very_well_2d_pos",
                [
                    ("Nora spoke not very well in March 2026.", d_mar09),
                    ("Nora spoke well in February 2026.", d_feb20),
                ],
                "Did Nora speak less well in March 2026 than in February 2026?",
                False,
            ),
            (
                "c3_well_stone_well_hardly_well_built_pos",
                [
                    ("The stone well looked hardly well built yesterday.", d_mar09),
                    ("The stone well looked well built two weeks ago.", d_feb20),
                ],
                "Did the stone well look less well built in March 2026 than in February 2026?",
                False,
            ),
            (
                "c3_well_hardly_well_1d_pos",
                [
                    ("Nora wrote hardly well in February 2026.", d_feb26),
                    ("Maya wrote well in February 2026.", d_feb26),
                ],
                "Did Nora write less well in February 2026 than Maya?",
                False,
            ),
        ]
    )

    eng = _make_engine(backend, tmp_path)
    try:
        for label, docs, query, expect_abstain in cases:
            t_case = f"t_r32_{label}_{backend}_{uuid4().hex[:6]}"
            ingested_texts = [content for content, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_case,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=t_case,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; hits={[h.text for h in res.hits]}"
                )
                for hit in res.hits:
                    assert hit.text in ingested_texts, (
                        f"[{backend}][{tz_name}] {label}: Hit.text mutated: {hit.text!r}"
                    )
    finally:
        eng.close()
