"""Unit, routing, redaction, M2-compatibility, and cross-engine parity tests for R3.3 write-time temporal anchors."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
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
from tests.records import sample_hit, seed_assertion, seed_evidence
from tests.temporal_cases import (
    CalendarCase as _CalendarCase,
    abstain as _abstain,
    answer as _answer,
    check_cases as _check_calendar_cases,
    make_engine as _make_engine,
)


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

    plain_hit = sample_hit(
        "c1", "I renewed my passport four weeks ago.", 0.0, channel="candidate",
        metadata={"temporal_anchors": ["2026-03-14"]},
    )
    assert ta.lexical_index_text_for_hit(plain_hit) == (
        "I renewed my passport four weeks ago.\n2026-03-14 2026 03 14 March 2026"
    )
    assert plain_hit.text == "I renewed my passport four weeks ago."

    dlg_hit = sample_hit(
        "c2", "User: I renewed my passport four weeks ago.\nAssistant: Great!", 0.0, channel="candidate",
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
    cid = seed_evidence(eng1, tenant, "u1", "Day before yesterday we rotated API keys.", created_at=ts)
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
    sq_cid = seed_evidence(
        sq, tenant, "u1", "Rotated TLS certs two weeks ago.",
        created_at=datetime(2026, 4, 15, 10, 0, tzinfo=UTC),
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
        cid_main = seed_evidence(eng, tenant, "u1", "Renewed passport a week ago.", created_at=ts)
        eng.branch("feature", frm="main", tenant_id=tenant)
        branch_hits = eng.lexical_search(
            "2026-05-01", 5, {"tenant_id": tenant, "branch": "feature"}
        )
        assert branch_hits and branch_hits[0].id == cid_main

        cid_feat = seed_evidence(
            eng, tenant, "u1", "Booked flight yesterday.",
            created_at=ts, store_branch="feature",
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
        cid_visible = seed_evidence(
            eng, tenant, "u1", "Rotated root token a week ago; secret: top-secret-val",
            created_at=ts,
            access_policy={
                "tenant": tenant,
                "redact_fields": ["secret"],
                "min_role_for_raw": "operator",
            },
        )
        cid_redacted_date = seed_evidence(
            eng, tenant, "u1", "Note saved; secret: happened yesterday secret-val",
            created_at=ts,
            access_policy={
                "tenant": tenant,
                "redact_fields": ["secret"],
                "min_role_for_raw": "operator",
            },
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
    hit = sample_hit(
        "desk", "User: I bought an oak desk.\nAssistant: Your delivery is next month.", 1.0,
        channel="candidate", metadata={"temporal_anchors": ["2026-06-08"]},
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
    hit_anchored = sample_hit(
        "h1", "I switched to Blue Bottle Coffee a week ago.", 1.0, channel="candidate",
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
    hit_bare = sample_hit("h2", "A workshop was discussed.", 1.0, channel="candidate", metadata={})
    assert (
        _hit_window_bounds(
            hit_bare, window, {"h2": datetime(2026, 5, 1, 10, 0, tzinfo=UTC)}, bare_happen=True
        )
        is None
    )


def test_query_support_date_scoping_and_standalone_numeric_safety() -> None:
    hit = sample_hit(
        "h1", "I renewed my passport four weeks ago.", 1.0,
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
    cid = seed_evidence(eng, tenant, "u1", "I renewed my passport four weeks ago.", created_at=ts)
    req_cid = seed_evidence(
        eng, tenant, "u1", "Did I renew my passport four weeks ago?",
        created_at=ts, metadata={"memory_role": "conversational_request"},
    )

    res = eng.retrieve("2026-03-14 passport", tenant_id=tenant, record_access=False)
    assert not res.abstained
    assert res.hits[0].id == cid
    assert res.hits[0].metadata.get("rerank_is_neural") is True

    # context_composer still excludes conversational_request when query is not history request
    req_hit = sample_hit(
        req_cid, "Did I renew my passport four weeks ago?", 0.9, tenant_id=tenant,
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
        cid = seed_evidence(
            eng, tenant, "u1", "Note saved; secret: happened yesterday secretval",
            created_at=ts,
            access_policy={
                "tenant": tenant,
                "redact_fields": ["secret"],
                "min_role_for_raw": "operator",
            },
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
        seed_evidence(
            eng, t_dec, "u1", "I renewed my gym membership on 2026-12-01.",
            created_at=datetime(2026, 12, 1, 18, 0, tzinfo=UTC),
        )
        res_dec = eng.retrieve(
            "What did I renew in November 2026?",
            tenant_id=t_dec,
            record_access=False,
            filt={"evaluated_at": "2026-12-15T12:00:00+00:00"},
        )
        assert res_dec.abstained

        cid_nov = seed_evidence(
            eng, t_nov, "u1", "I renewed my gym membership on 2026-11-30.",
            created_at=datetime(2026, 11, 30, 18, 0, tzinfo=UTC),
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
    dec_hit = sample_hit(
        "h_dec", "I renewed my gym membership on 2026-12-01.", 1.0, channel="candidate",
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
        seed_evidence(
            eng, tenant, "u1", "I flew to Paris four weeks ago.",
            created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, tenant, "u1", "I renewed my passport on 2025-01-10.",
            created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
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
    hit_paris = sample_hit(
        "h_paris", "I flew to Paris four weeks ago.", 1.0, channel="candidate",
        metadata={"temporal_anchors": ["2026-03-14"]},
    )
    hit_passport = sample_hit(
        "h_pass", "I renewed my passport on 2025-01-10.", 1.0, channel="candidate",
        metadata={"temporal_anchors": ["2025-01-10"]},
    )
    qs_disjoint = query_support("Did I renew my passport on 2026-03-14?", [hit_passport, hit_paris])
    assert qs_disjoint["anchor_grounding"]["satisfied"] is False
    assert qs_disjoint["score"] <= 0.35

    hit_same = sample_hit(
        "h_same", "I renewed my passport four weeks ago.", 1.0, channel="candidate",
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
        cid = seed_evidence(
            eng, tenant, "u1", "I renewed my passport four weeks ago.",
            created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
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
    asst_only = sample_hit(
        "h_asst", "User: passport renewal?\nAssistant: You renewed your passport four weeks ago.", 1.0,
        channel="candidate", metadata={"temporal_anchors": ["2026-03-14"]},
    )
    qs_fail = query_support("When did I renew my passport on 2026-03-14?", [asst_only])
    assert qs_fail["anchor_grounding"]["satisfied"] is False
    assert qs_fail["score"] <= 0.35

    # Explicit calendar date on user line without created_at still grounds
    user_explicit = sample_hit(
        "h_user_exp", "User: I renewed my passport on 2026-03-14.\nAssistant: Noted.", 1.0,
        channel="candidate", metadata={"temporal_anchors": ["2026-03-14"]},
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
        ev_cid = seed_evidence(
            pg, tenant, ext_user, "Alice prefers pour-over coffee.",
            created_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
        )
        a_id = seed_assertion(
            pg, tenant, "Alice", "prefers", "pour-over coffee",
            user_id=ext_user, source_evidence_cids=[ev_cid],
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
        c1 = seed_evidence(
            eng, tenant, "u1", "Renewed passport four weeks ago.",
            created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
        )
        _ = eng.passage_candidates({"tenant_id": tenant, "branch": "main"})
        assert len(eng._scan_oracle_memo) == 1
        scope_key = next(iter(eng._scan_oracle_memo))
        prior_oracle = eng._scan_oracle_memo[scope_key]["oracle"]
        prior_keys = set(prior_oracle._temporal_anchors_cache().keys())

        c2 = seed_evidence(
            eng, tenant, "u1", "Booked hotel yesterday.",
            created_at=datetime(2026, 5, 8, 10, 0, tzinfo=UTC),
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
            seed_evidence(eng, t_out, "u1", out_content, created_at=out_ts)
            res_out = eng.retrieve(
                query,
                tenant_id=t_out,
                record_access=False,
                filt={"evaluated_at": eval_at, "query_timezone": tz_name},
            )
            assert res_out.abstained, f"{backend} {tz_name} falsely matched {out_content}"

            t_in = f"t_zin_{backend}_{uuid4().hex[:8]}"
            cid_in = seed_evidence(eng, t_in, "u1", in_content, created_at=in_ts)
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
        c_pass = seed_evidence(
            eng, tenant, "u1", "I renewed my passport four weeks ago.",
            created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
        )
        c_visa = seed_evidence(
            eng, tenant, "u1", "I renewed my visa on 2025-01-10.",
            created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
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
        h_2025 = sample_hit(
            "h_2025", "I renewed my passport on 2025-01-10.", 1.0, tenant_id=tenant, channel="candidate",
            metadata={"temporal_anchors": ["2025-01-10"]},
        )
        h_2026 = sample_hit(
            "h_2026", "I renewed my passport four weeks ago.", 1.0, tenant_id=tenant, channel="candidate",
            metadata={"temporal_anchors": ["2026-03-14"]},
        )
        qs_vs = query_support(
            "Compare my passport renewals on 2025-01-10 vs 2026-03-14",
            [h_2025, h_2026],
        )
        assert qs_vs["anchor_grounding"]["satisfied"] is True
        assert qs_vs["score"] >= QUERY_SUPPORT_THRESHOLD

        # Multi-date trap where one date hit is completely unrelated to query entities must abstain
        seed_evidence(
            eng, trap_tenant, "u1", "I flew to Paris four weeks ago.",
            created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, trap_tenant, "u1", "I renewed my passport and visa on 2025-01-10.",
            created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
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
        cid_other = seed_evidence(
            eng, tenant, "u1", "Note saved; secret: otherval",
            created_at=ts,
            access_policy={
                "tenant": tenant,
                "redact_fields": ["secret"],
                "min_role_for_raw": "operator",
            },
        )
        cid_secret = seed_evidence(
            eng, tenant, "u1", "Note saved; secret: secretval",
            created_at=ts,
            access_policy={
                "tenant": tenant,
                "redact_fields": ["secret"],
                "min_role_for_raw": "operator",
            },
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
        ev_cid = seed_evidence(eng, tenant, "u1", "Background context.", created_at=ts)
        seed_assertion(
            eng, tenant, "Alice", "secret_code", "alpha99",
            user_id="u1", source_evidence_cids=[ev_cid],
            access_policy={
                "tenant": tenant,
                "redact_fields": ["object"],
                "min_role_for_raw": "operator",
            },
        )
        seed_assertion(
            eng, tenant, "Alice", "secret_date", "2026-05-07",
            user_id="u1", source_evidence_cids=[ev_cid],
            access_policy={
                "tenant": tenant,
                "redact_fields": ["object"],
                "min_role_for_raw": "operator",
            },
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
        ev_pol = seed_evidence(
            eng, t_role, "u1", "Restricted origin",
            created_at=ts, access_policy={"tenant": t_role, "min_role_for_raw": "operator"},
        )
        ev_open = seed_evidence(
            eng, t_role, "u1", "ProjectZ " + " ".join(f"pad{i}" for i in range(40)),
            created_at=ts,
        )
        seed_assertion(
            eng, t_role, "ProjectZ", "secret", "secretval",
            user_id="u1", source_evidence_cids=[ev_pol], sensitivity=0, access_policy={}, confidence=0.5,
        )
        a_open = seed_assertion(
            eng, t_role, "ProjectZ", "status", "tok99",
            user_id="u1", source_evidence_cids=[ev_open], sensitivity=0, access_policy={},
            confidence=0.95,
        )
        rf_role = {"tenant_id": t_role, "branch": "main", "role": "reader"}
        hs_role = eng.lexical_search("ProjectZ secretval tok99", 1, rf_role)
        ho_role = eng.lexical_search("ProjectZ otherval tok99", 1, rf_role)
        assert [h.id for h in hs_role] == [a_open] == [h.id for h in ho_role]
        assert eng.lexical_search("ProjectZ tok99", 5, {"tenant_id": t_role, "branch": "main", "role": "admin"}) == []

        # 2. Source evidence restricted by sensitivity=3, assertion itself sensitivity=0
        t_sens = f"t_src_sens_{backend}_{uuid4().hex[:8]}"
        ev_priv = seed_evidence(
            eng, t_sens, "u1", "Private origin",
            created_at=ts, sensitivity=3, access_policy={},
        )
        ev_open_w = seed_evidence(
            eng, t_sens, "u1", "ProjectW " + " ".join(f"pad{i}" for i in range(40)),
            created_at=ts,
        )
        seed_assertion(
            eng, t_sens, "ProjectW", "secret", "secretval",
            user_id="u1", source_evidence_cids=[ev_priv], sensitivity=0, access_policy={}, confidence=0.5,
        )
        a_open_w = seed_assertion(
            eng, t_sens, "ProjectW", "status", "tok99",
            user_id="u1", source_evidence_cids=[ev_open_w], sensitivity=0, access_policy={},
            confidence=0.95,
        )
        rf_sens = {"tenant_id": t_sens, "branch": "main", "role": "reader"}
        hs_sens = eng.lexical_search("ProjectW secretval tok99", 1, rf_sens)
        ho_sens = eng.lexical_search("ProjectW otherval tok99", 1, rf_sens)
        assert [h.id for h in hs_sens] == [a_open_w] == [h.id for h in ho_sens]

        # 3. Derived evidence referencing sensitivity=3 source via metadata.derived_from / summary
        t_der = f"t_src_der_{backend}_{uuid4().hex[:8]}"
        ev_priv_d = seed_evidence(
            eng, t_der, "u1", "Private base",
            created_at=ts, sensitivity=3, access_policy={},
        )
        seed_evidence(
            eng, t_der, "u1", "ProjectD secretval tok99 summary",
            source_type="summary", created_at=ts,
            metadata={
                "derived_from": [ev_priv_d],
                "summary": {"status": "active", "source_evidence_cids": [ev_priv_d]},
            },
            sensitivity=0, access_policy={},
        )
        ev_pub_d = seed_evidence(eng, t_der, "u1", "ProjectD status tok99", created_at=ts)
        seed_assertion(
            eng, t_der, "ProjectD", "note", " ".join(f"w{i}" for i in range(20)),
            user_id="u1", source_evidence_cids=[ev_pub_d], confidence=0.5,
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
        c_mar = seed_evidence(
            eng, tenant, "u1", "Alice averaged 7.5 hours of sleep in March 2026.",
            created_at=datetime(2026, 3, 28, 12, 0, tzinfo=UTC),
        )
        c_apr = seed_evidence(
            eng, tenant, "u1", "Alice averaged 6.2 hours of sleep in April 2026.",
            created_at=datetime(2026, 4, 28, 12, 0, tzinfo=UTC),
        )
        c_2025 = seed_evidence(
            eng, tenant, "u1", "I renewed my visa in 2025.",
            created_at=datetime(2025, 6, 1, 12, 0, tzinfo=UTC),
        )
        c_2026 = seed_evidence(
            eng, tenant, "u1", "I renewed my passport in 2026.",
            created_at=datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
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
        seed_evidence(
            eng, t_we, "u1", "Alice attended a meeting on 2026-03-01.",
            created_at=datetime(2026, 3, 1, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_we, "u1", "Bob attended a meeting on 2026-03-15.",
            created_at=datetime(2026, 3, 15, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_we, "u1", "Alice got good sleep in March 2026.",
            created_at=datetime(2026, 3, 28, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_we, "u1", "Bob got good sleep in April 2026.",
            created_at=datetime(2026, 4, 28, 15, 0, tzinfo=UTC),
        )
        for q in (
            "Alice meeting on 2026-03-01 and 2026-03-15",
            "Did Alice attend a meeting on 2026-03-01 and 2026-03-15?",
            "Compare sleep for Alice in March 2026 vs April 2026",
        ):
            res = eng.retrieve(q, tenant_id=t_we, record_access=False)
            assert res.abstained, f"{backend} failed to abstain on wrong-entity trap {q!r}"

        # 2. Swapped-date trap abstains while legitimate comparative passes
        c_paris = seed_evidence(
            eng, t_swap, "u1", "I visited Paris on 2026-03-14.",
            created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
        )
        c_london = seed_evidence(
            eng, t_swap, "u1", "I visited London on 2025-01-10.",
            created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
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
        seed_evidence(
            eng, t_miss, "u1", "Alice averaged 7.5 hours of sleep in March 2026.",
            created_at=datetime(2026, 3, 28, 15, 0, tzinfo=UTC),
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
def test_missing_cid_and_sourceless_summary_stay_out_of_search(
    backend: str, tmp_path: Path
) -> None:
    eng = _make_engine(backend, tmp_path)
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    try:
        # 1. Missing-CID assertion (all existing evidence rows clean) at k=1 and k=2
        t_miss_a = f"t_miss_a_{backend}_{uuid4().hex[:8]}"
        ev_open = seed_evidence(
            eng, t_miss_a, "u1", "ProjectA " + " ".join(f"pad{i}" for i in range(40)),
            created_at=ts,
        )
        seed_assertion(
            eng, t_miss_a, "ProjectA", "secretval", "alpha99 beta99",
            user_id="u1", source_evidence_cids=["f" * 64], confidence=0.99,
        )
        a_open = seed_assertion(
            eng, t_miss_a, "ProjectA", "status", "tok99",
            user_id="u1", source_evidence_cids=[ev_open], confidence=0.95,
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
        seed_evidence(
            eng, t_miss_d, "u1", "ProjectB secretval alpha99 beta99",
            source_type="summary", created_at=ts,
            metadata={
                "summary": {
                    "status": "active",
                    "source_evidence_cids": ["f" * 64],
                }
            },
        )
        ev_pub_b = seed_evidence(eng, t_miss_d, "u1", "ProjectB status tok99", created_at=ts)
        seed_assertion(
            eng, t_miss_d, "ProjectB", "note", " ".join(f"w{i}" for i in range(20)),
            user_id="u1", source_evidence_cids=[ev_pub_b], confidence=0.5,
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
            seed_evidence(
                eng, t_sl, "u1", "ProjectC secretval alpha99 beta99",
                source_type="consolidation-summary", created_at=ts, metadata=meta,
            )
            ev_pub_c = seed_evidence(eng, t_sl, "u1", "ProjectC status tok99", created_at=ts)
            seed_assertion(
                eng, t_sl, "ProjectC", "note", " ".join(f"w{i}" for i in range(20)),
                user_id="u1", source_evidence_cids=[ev_pub_c], confidence=0.5,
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
        seed_evidence(
            eng, t_with, "u1", "Alice met with Bob on 2026-03-14.",
            created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_with, "u1", "Alice met with Carol on 2026-03-15.",
            created_at=datetime(2026, 3, 15, 15, 0, tzinfo=UTC),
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
        seed_evidence(
            eng, t_trip_with, "u1", "I visited Paris on 2026-03-14 with Alice.",
            created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_trip_with, "u1", "I visited London on 2025-01-10 with Bob.",
            created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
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
        seed_evidence(
            eng, t_subj_obj, "u1", "Alice renewed her passport on 2026-03-14.",
            created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_subj_obj, "u1", "Bob renewed his visa on 2025-01-10.",
            created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
        )
        assert eng.retrieve(
            "Did Alice renew her passport on 2026-03-14 and visa on 2025-01-10?",
            tenant_id=t_subj_obj,
            record_access=False,
        ).abstained

        t_subj_place = f"t_subj_place_{backend}_{uuid4().hex[:8]}"
        seed_evidence(
            eng, t_subj_place, "u1", "Alice visited London on 2026-03-14.",
            created_at=datetime(2026, 3, 14, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_subj_place, "u1", "Bob visited Paris on 2025-01-10.",
            created_at=datetime(2025, 1, 10, 15, 0, tzinfo=UTC),
        )
        assert eng.retrieve(
            "Did Alice visit London on 2026-03-14 and Paris on 2025-01-10?",
            tenant_id=t_subj_place,
            record_access=False,
        ).abstained

        # 3. Trailing "for <Entity>" and bare continuation after non-anchor topic
        t_tail = f"t_tail_{backend}_{uuid4().hex[:8]}"
        seed_evidence(
            eng, t_tail, "u1", "Bob averaged 7 hours of sleep in March 2026.",
            created_at=datetime(2026, 3, 20, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_tail, "u1", "Alice averaged 6 hours of sleep in April 2026.",
            created_at=datetime(2026, 4, 20, 15, 0, tzinfo=UTC),
        )
        assert eng.retrieve(
            "Compare sleep in March 2026 vs April 2026 for Alice",
            tenant_id=t_tail,
            record_access=False,
        ).abstained

        t_bare = f"t_bare_{backend}_{uuid4().hex[:8]}"
        seed_evidence(
            eng, t_bare, "u1", "I renewed my visa on 2025-06-01.",
            created_at=datetime(2025, 6, 1, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_bare, "u1", "I renewed my gym membership on 2026-02-01.",
            created_at=datetime(2026, 2, 1, 15, 0, tzinfo=UTC),
        )
        assert eng.retrieve(
            "Did I renew my visa on 2025-06-01 and 2026-02-01?",
            tenant_id=t_bare,
            record_access=False,
        ).abstained

        # 4. Non-proper-noun objects and numeric values across two entities/dates
        t_obj_num = f"t_obj_num_{backend}_{uuid4().hex[:8]}"
        seed_evidence(
            eng, t_obj_num, "u1", "Alice bought a bike in March 2026.",
            created_at=datetime(2026, 3, 15, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_obj_num, "u1", "Bob bought a car in April 2026.",
            created_at=datetime(2026, 4, 15, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_obj_num, "u1", "Alice scored 50 points in March 2026.",
            created_at=datetime(2026, 3, 15, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_obj_num, "u1", "Bob scored 90 points in April 2026.",
            created_at=datetime(2026, 4, 15, 15, 0, tzinfo=UTC),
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
        seed_evidence(
            eng, t_adv, "u1", "Alice averaged 7.5 hours of sleep in March 2026.",
            created_at=datetime(2026, 3, 20, 15, 0, tzinfo=UTC),
        )
        seed_evidence(
            eng, t_adv, "u1", "Alice averaged 4.5 hours of sleep in April 2026.",
            created_at=datetime(2026, 4, 20, 15, 0, tzinfo=UTC),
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
        ev_inc = seed_evidence(
            eng, t_dsc, "u1", "Irrelevant",
            metadata={"derived_source_custody": "incomplete"}, created_at=ts,
        )
        ev_open = seed_evidence(
            eng, t_dsc, "u1", "ProjectZ " + " ".join(f"pad{i}" for i in range(40)),
            created_at=ts,
        )
        seed_assertion(
            eng, t_dsc, "ProjectZ", "secretval", "alpha99 beta99",
            user_id="u1", source_evidence_cids=[ev_inc], confidence=0.99,
        )
        a_open = seed_assertion(
            eng, t_dsc, "ProjectZ", "status", "tok99",
            user_id="u1", source_evidence_cids=[ev_open], confidence=0.95,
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
            ev_mal = seed_evidence(eng, t_mal, "u1", "Irrelevant", metadata=bad_meta, created_at=ts)
            ev_open_m = seed_evidence(
                eng, t_mal, "u1", "ProjectM " + " ".join(f"pad{i}" for i in range(40)),
                created_at=ts,
            )
            seed_assertion(
                eng, t_mal, "ProjectM", "secretval", "alpha99 beta99",
                user_id="u1", source_evidence_cids=[ev_mal], confidence=0.99,
            )
            a_open_m = seed_assertion(
                eng, t_mal, "ProjectM", "status", "tok99",
                user_id="u1", source_evidence_cids=[ev_open_m], confidence=0.95,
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

        # 3. Multi-batch keyset refill across > k unreadable rows with identical full-text scores
        t_refill = f"t_refill_{backend}_{uuid4().hex[:8]}"
        for idx in range(6):
            seed_evidence(
                eng, t_refill, "u1", f"Quartz refilltoken item{idx}",
                access_policy={"restricted": True}, created_at=ts,
            )
        ev_valid = seed_evidence(eng, t_refill, "u1", "Quartz refilltoken visible", created_at=ts)
        for idx in range(6):
            seed_assertion(
                eng, t_refill, "Quartz", "refilltoken", f"blocked{idx}",
                user_id="u1", source_evidence_cids=[ev_valid], access_policy={"restricted": True},
                confidence=0.95,
            )
        a_valid = seed_assertion(
            eng, t_refill, "Quartz", "refilltoken", "open",
            user_id="u1", source_evidence_cids=[ev_valid], confidence=0.95,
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
        ev_conf = seed_evidence(eng, t_conf, "u1", "anchor", created_at=ts)
        a_low_conf = seed_assertion(
            eng, t_conf, "ConfQ", "note_low", "alpha alpha alpha",
            user_id="u1", source_evidence_cids=[ev_conf], confidence=0.10,
        )
        a_high_conf = seed_assertion(
            eng, t_conf, "ConfQ", "note_high", "alpha",
            user_id="u1", source_evidence_cids=[ev_conf], confidence=0.99,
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
        ev_red = seed_evidence(
            eng, t_mix, "u1", "Cobalt publicnote; secret: hidden_tok_ev",
            access_policy={
                "tenant": t_mix,
                "redact_fields": ["secret"],
                "min_role_for_raw": "operator",
            },
            created_at=ts,
        )
        ev_src_open = seed_evidence(eng, t_mix, "u1", "Cobalt source open", created_at=ts)
        a_open_mix = seed_assertion(
            eng, t_mix, "Cobalt", "publicnote", "visible_as",
            user_id="u1", source_evidence_cids=[ev_src_open], confidence=0.95,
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


# Each row supplies the expected outcome, label, question verb phrase,
# and both evidence phrases. Keep inflection and word choice independent
# of the production parser, including deliberate mismatches.
type _Contrast = tuple[Callable[..., _CalendarCase], str, str, str, str]
type _PairedActions = tuple[Callable[..., _CalendarCase], str, str, str, str, str]


def _two_month_actions(first: str, first_at: datetime, second: str, second_at: datetime,
                       *rows: _PairedActions) -> list[_CalendarCase]:
    return [
        verdict(label, f"{left} in {first} and {right} in {second}?",
                (f"{one} in {first}.", first_at), (f"{two} in {second}.", second_at))
        for verdict, label, left, right, one, two in rows
    ]


def _same_month_comparisons(month: str, at: datetime, *rows: _PairedActions) -> list[_CalendarCase]:
    return [
        verdict(label, f"{left} in {month} than {right}?", (f"{one} in {month}.", at), (f"{two} in {month}.", at))
        for verdict, label, left, right, one, two in rows
    ]


def _relative_month_comparisons(*rows: _Contrast) -> list[_CalendarCase]:
    return [
        verdict(label, f"{question} in March 2026 than in February 2026?",
                (f"{march} yesterday.", _MAR_9_2026), (f"{february} two weeks ago.", _FEB_20_2026))
        for verdict, label, question, march, february in rows
    ]


def _compare_people(left: str, right: str, month: str, at: datetime, *rows: _Contrast) -> list[_CalendarCase]:
    return [
        verdict(label, f"Did {left} {question} in {month} than {right}?",
                (f"{left} {first} in {month}.", at), (f"{right} {second} in {month}.", at))
        for verdict, label, question, first, second in rows
    ]


def _march_vs_february(who: str, *rows: _Contrast) -> list[_CalendarCase]:
    return [
        verdict(label, f"Did {who} {question} in March 2026 than in February 2026?",
                (f"{who} {march} yesterday.", _MAR_9_2026),
                (f"{who} {february} two weeks ago.", _FEB_20_2026))
        for verdict, label, question, march, february in rows
    ]


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_multi_date_unified_clause_parser_regression_matrix(
    backend: str, tmp_path: Path
) -> None:
    d1 = datetime(2026, 3, 14, 15, 0, tzinfo=UTC)
    d2 = datetime(2026, 3, 15, 15, 0, tzinfo=UTC)
    d3 = datetime(2025, 1, 10, 15, 0, tzinfo=UTC)
    d_jun = datetime(2025, 6, 1, 15, 0, tzinfo=UTC)
    d_feb = datetime(2026, 2, 1, 15, 0, tzinfo=UTC)
    d_mar = datetime(2026, 3, 20, 15, 0, tzinfo=UTC)
    d_apr = datetime(2026, 4, 20, 15, 0, tzinfo=UTC)
    cases = [
        _abstain("same_object_bike_trap",
            "Did Alice buy a bike in March 2026 and Bob buy a bike in April 2026?",
            ("Alice bought a bike in March 2026.", d_mar),
            ("Bob bought a car in April 2026.", d_apr)),
        _abstain("single_distinctive_object_with_go_trap",
            "Did Alice buy a car in March 2026 and Bob go to Paris in April 2026?",
            ("Alice bought a bike in March 2026.", d_mar),
            ("Bob went to Paris in April 2026 after seeing a car.", d_apr)),
        _abstain("bare_continuation_third_person_bike_trap",
            "Did Alice buy a bike on 2025-06-01 and 2026-02-01?",
            ("Alice bought a bike on 2025-06-01.", d_jun),
            ("Alice bought a car on 2026-02-01.", d_feb)),
        _answer("bare_continuation_third_person_bike_ok",
            "Did Alice buy a bike on 2025-06-01 and 2026-02-01?",
            ("Alice bought a bike on 2025-06-01.", d_jun),
            ("Alice bought a bike on 2026-02-01.", d_feb)),
        _abstain("bare_continuation_multiword_driver_license_trap",
            "Did I renew my driver license on 2025-06-01 and 2026-02-01?",
            ("I renewed my driver license on 2025-06-01.", d_jun),
            ("I renewed my software license on 2026-02-01.", d_feb)),
        _answer("bare_continuation_multiword_driver_license_ok",
            "Did I renew my driver license on 2025-06-01 and 2026-02-01?",
            ("I renewed my driver license on 2025-06-01.", d_jun),
            ("I renewed my driver license on 2026-02-01.", d_feb)),
        _abstain("post_entity_pp_cafe_trap",
            "Did Alice meet Bob on 2026-03-14 and Carol at the cafe on 2026-03-15?",
            ("Alice met Bob on 2026-03-14.", d1),
            ("Bob met Carol at the cafe on 2026-03-15.", d2)),
        _answer("post_entity_pp_cafe_ok",
            "Did Alice meet Bob on 2026-03-14 and Carol at the cafe on 2026-03-15?",
            ("Alice met Bob on 2026-03-14.", d1),
            ("Alice met Carol at the cafe on 2026-03-15.", d2)),
        _abstain("post_entity_pp_train_trap",
            "Did Alice visit London on 2026-03-14 and Paris by train on 2025-01-10?",
            ("Alice visited London on 2026-03-14.", d1),
            ("Bob visited Paris by train on 2025-01-10.", d3)),
        _abstain("post_entity_adverb_twice_trap",
            "Did Alice visit London on 2026-03-14 and Paris twice on 2025-01-10?",
            ("Alice visited London on 2026-03-14.", d1),
            ("Bob visited Paris twice on 2025-01-10.", d3)),
        _answer("gapping_go_to_paris_ok",
            "Did Alice go to London on 2026-03-14 and Bob to Paris on 2025-01-10?",
            ("Alice went to London on 2026-03-14.", d1),
            ("Bob went to Paris on 2025-01-10.", d3)),
        _answer("gapping_attend_ok",
            "Did Alice attend on 2026-03-14 and Bob on 2026-03-15?",
            ("Alice attended on 2026-03-14.", d1),
            ("Bob attended on 2026-03-15.", d2)),
        _abstain("trailing_for_alice_wrong_topic_trap",
            "Compare sleep in March 2026 vs April 2026 for Alice",
            ("Alice ran 5 miles in March 2026.", d_mar),
            ("Alice averaged 6 hours of sleep in April 2026.", d_apr)),
        _abstain("possessive_sleep_wrong_topic_trap",
            "Compare Alice's sleep in March 2026 vs April 2026",
            ("Alice ran 5 miles in March 2026.", d_mar),
            ("Alice averaged 6 hours of sleep in April 2026.", d_apr)),
        _answer("trailing_for_alice_with_clause0_pp_place_ok",
            "Compare visits to London in March 2026 vs April 2026 for Alice",
            ("Alice visited London in March 2026.", d_mar),
            ("Alice visited London in April 2026.", d_apr)),
        _abstain("trailing_for_alice_with_clause0_pp_place_trap",
            "Compare visits to London in March 2026 vs April 2026 for Alice",
            ("Bob visited London in March 2026.", d_mar),
            ("Alice visited London in April 2026.", d_apr)),
        _answer("compare_with_bob_to_her_meeting_ok",
            "Compare Alice's meeting on 2026-03-14 with Bob to her meeting on 2026-03-15 with Carol",
            ("Alice had a meeting with Bob on 2026-03-14.", d1),
            ("Alice had a meeting with Carol on 2026-03-15.", d2)),
        _answer("compare_with_bob_to_carols_meeting_ok",
            "Compare Alice's meeting on 2026-03-14 with Bob to Carol's meeting on 2026-03-15 with Dave",
            ("Alice had a meeting with Bob on 2026-03-14.", d1),
            ("Carol had a meeting with Dave on 2026-03-15.", d2)),
        _answer("compare_to_paris_with_her_trip_ok",
            "Compare Alice's trip on 2026-03-14 to Paris with her trip on 2025-01-10 to London",
            ("Alice took a trip to Paris on 2026-03-14.", d1),
            ("Alice took a trip to London on 2025-01-10.", d3)),
        _abstain("contrasting_non_light_verbs_swapped_trap",
            "Did Alice fly to Paris on 2026-03-14 and drive to London on 2025-01-10?",
            ("Alice drove to Paris on 2026-03-14.", d1),
            ("Alice flew to London on 2025-01-10.", d3)),
        _abstain("three_date_place_trap",
            "Did Alice visit London on 2025-01-10, Paris on 2025-06-15, and Rome on 2026-03-14?",
            ("Alice visited London on 2025-01-10.", d3),
            ("Bob visited Paris on 2025-06-15.", datetime(2025, 6, 15, 15, 0, tzinfo=UTC)),
            ("Alice visited Rome on 2026-03-14.", d1)),
        _abstain("than_bob_ran_trap",
            "Did Alice run more miles in March 2026 than Bob ran in April 2026?",
            ("Alice ran 10 miles in March 2026 and Bob ran 2 miles in March 2026.", d_mar),
            ("Alice ran 8 miles in April 2026.", d_apr)),
        _answer("than_charlie_did_ok",
            "Did Alice sleep better on 2026-03-14 than Charlie did on 2026-03-15?",
            ("Alice slept 8 hours on 2026-03-14.", d1),
            ("Charlie slept 6 hours on 2026-03-15.", d2)),
        _answer("but_bob_visited_ok",
            "Did Alice visit Paris on 2026-03-14 but Bob visited London on 2026-03-15?",
            ("Alice visited Paris on 2026-03-14.", d1),
            ("Bob visited London on 2026-03-15.", d2)),
        _answer("how_far_run_ok",
            "How far did Alice run on 2026-03-14 vs 2026-03-15?",
            ("Alice ran 5 miles on 2026-03-14.", d1),
            ("Alice ran 3 miles on 2026-03-15.", d2)),
        _answer("more_miles_than_ok",
            "Did Alice run more miles on 2026-03-14 than on 2026-03-15?",
            ("Alice ran 5 miles on 2026-03-14.", d1),
            ("Alice ran 3 miles on 2026-03-15.", d2)),
        _abstain("possessive_object_carol_studio_trap",
            "Did Alice visit Bob's office on 2026-03-14 and Carol's studio on 2026-03-15?",
            ("Alice visited Bob's office on 2026-03-14.", d1),
            ("Eve visited Carol's studio on 2026-03-15.", d2)),
        _answer("with_bob_and_carol_to_her_meeting_ok",
            "Compare Alice's meeting on 2026-03-14 with Bob and Carol to her meeting on 2026-03-15 with Dave",
            ("Alice had a meeting with Bob and Carol on 2026-03-14.", d1),
            ("Alice had a meeting with Dave on 2026-03-15.", d2)),
        _answer("irregular_swim_swam_ok",
            "Did Alice swim in March 2026 vs April 2026?",
            ("Alice swam in March 2026.", d_mar),
            ("Alice swam in April 2026.", d_apr)),
        _abstain("same_non_light_pred_fly_vs_drove_trap",
            "Did Alice fly to Paris on 2026-03-14 and Bob fly to London on 2025-01-10?",
            ("Alice drove to Paris on 2026-03-14.", d1),
            ("Bob drove to London on 2025-01-10.", d3)),
        _abstain("non_light_fly_vs_light_go_trap",
            "Did Alice fly to Paris on 2026-03-14 and Bob go to London on 2025-01-10?",
            ("Alice drove to Paris on 2026-03-14.", d1),
            ("Bob went to London on 2025-01-10.", d3)),
        _abstain("homograph_red_book_vs_red_shirt_trap",
            "Did Alice buy a red book in March 2026 and Bob buy a red book in April 2026?",
            ("Alice bought a red book in March 2026.", d_mar),
            ("Bob bought a red shirt in April 2026.", d_apr)),
        _abstain("compare_april_to_march_missing_march_trap",
            "How did Alice's sleep in April 2026 compare to March?",
            ("Alice averaged 8 hours of sleep in April 2026.", d_apr)),
        # Iteration 8 structural regression cases
        *_two_month_actions("March 2026", d_mar, "April 2026", d_apr,
            (_abstain, "np_unenumerated_gold_ring_vs_watch_trap",
                "Did Alice buy a gold ring", "Bob buy a gold ring",
                "Alice bought a gold ring", "Bob bought a gold watch"),
            (_abstain, "np_unenumerated_kitchen_sink_vs_table_trap",
                "Did Alice buy a kitchen sink", "Bob buy a kitchen sink",
                "Alice bought a kitchen sink", "Bob bought a kitchen table"),
            (_abstain, "np_unenumerated_walking_stick_vs_cane_trap",
                "Did Alice buy a walking stick", "Bob buy a walking stick",
                "Alice bought a walking stick", "Bob bought a walking cane"),
            (_abstain, "np_unenumerated_busy_schedule_vs_week_trap",
                "Did Alice keep a busy schedule", "Bob keep a busy schedule",
                "Alice kept a busy schedule", "Bob kept a busy week"),
            (_abstain, "np_numeral_two_red_books_vs_shirts_trap",
                "Did Alice get two red books and keep a pen", "Bob get two red books and keep a pen",
                "Alice got two red books and kept a pen", "Bob got two red shirts and kept a pen"),
        ),
        _abstain("multi_non_light_choose_to_fly_vs_drive_trap",
            "Did Alice choose to fly to Paris on 2026-03-14 and Bob choose to fly to London on 2025-01-10?",
            ("Alice chose to drive to Paris on 2026-03-14.", d1),
            ("Bob chose to drive to London on 2025-01-10.", d3)),
        _abstain("multi_non_light_forget_to_bring_vs_leave_trap",
            "Did Alice forget to bring her passport in March 2026 and Bob forget to bring his passport in April 2026?",
            ("Alice forgot to leave her passport in March 2026.", d_mar),
            ("Bob forgot to leave his passport in April 2026.", d_apr)),
        _answer("comparative_than_bob_with_bare_measure_object_ok",
            "Did Alice run more miles in March 2026 than Bob in April 2026?",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Bob ran 8 miles in April 2026.", d_apr)),
        _abstain("comparative_than_bob_with_bare_measure_object_trap",
            "Did Alice run more miles in March 2026 than Bob in April 2026?",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Alice ran 8 miles in April 2026.", d_apr)),
        *_two_month_actions("March 2026", d_mar, "April 2026", d_apr,
            (_answer, "and_bob_bare_entity_object_continuation_ok", "Did Alice meet Carol", "Bob",
                "Alice met Carol", "Alice met Bob"),
            (_abstain, "and_bob_bare_entity_object_continuation_trap", "Did Alice meet Carol", "Bob",
                "Alice met Carol", "Bob met Carol"),
        ),
        _answer("possessive_prep_companion_does_not_block_c1_possessive_subj_ok",
            "Compare Alice's meeting with Bob's team on 2026-03-14 to Carol's meeting with Dave's team on 2026-03-15",
            ("Alice had a meeting with Bob's team on 2026-03-14.", d1),
            ("Carol had a meeting with Dave's team on 2026-03-15.", d2)),
        _answer("quantifier_more_than_5_miles_vs_3_miles_ok",
            "Did Alice run on 2026-03-14 more than 5 miles vs 3 miles on 2026-03-15?",
            ("Alice ran more than 5 miles on 2026-03-14.", d1),
            ("Alice ran 3 miles on 2026-03-15.", d2)),
        _abstain("priority2_nested_pp_to_meeting_with_dave_trap",
            "Compare Alice's meeting on 2026-03-14 with Bob and Carol to the meeting with Dave on 2026-03-15",
            ("Alice had a meeting with Bob and Carol on 2026-03-14.", d1),
            ("Alice had lunch with Dave on 2026-03-15.", d2)),
        _answer("priority2_nested_pp_with_bobs_visit_to_london_ok",
            "Compare Alice's visit to Paris on 2026-03-14 with Bob's visit to London on 2026-03-15",
            ("Alice visited Paris on 2026-03-14.", d1),
            ("Bob visited London on 2026-03-15.", d2)),
        _answer("three_date_prev_subject_inheritance_ok",
            "Did Alice buy a bike on 2026-03-14, and did Bob buy a car on 2026-03-15 and a helmet on 2026-03-16?",
            ("Alice bought a bike on 2026-03-14.", d1),
            ("Bob bought a car on 2026-03-15.", d2),
            ("Bob bought a helmet on 2026-03-16.", datetime(2026, 3, 16, 15, 0, tzinfo=UTC))),
        _abstain("three_date_prev_subject_inheritance_trap",
            "Did Alice buy a bike on 2026-03-14, and did Bob buy a car on 2026-03-15 and a helmet on 2026-03-16?",
            ("Alice bought a bike on 2026-03-14.", d1),
            ("Bob bought a car on 2026-03-15.", d2),
            ("Alice bought a helmet on 2026-03-16.", datetime(2026, 3, 16, 15, 0, tzinfo=UTC))),
        _answer("cross_predicate_instead_of_flying_no_object_leak_ok",
            "Did Alice take the train on 2026-03-14 instead of flying on 2026-03-15?",
            ("Alice took the train on 2026-03-14.", d1),
            ("Alice flew on 2026-03-15.", d2)),
        _answer("sentence_initial_relative_to_april_ok",
            "Relative to April 2026, how did Alice sleep in March 2026?",
            ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
            ("Alice averaged 7 hours of sleep in March 2026.", d_mar)),
        _answer("sentence_initial_compared_to_april_ok",
            "Compared to April 2026, how did Alice sleep in March 2026?",
            ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
            ("Alice averaged 7 hours of sleep in March 2026.", d_mar)),
        _answer("sentence_initial_unlike_april_ok",
            "Unlike April 2026, how did Alice sleep in March 2026?",
            ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
            ("Alice averaged 7 hours of sleep in March 2026.", d_mar)),
        # Iteration 9 structural regression cases (Tasks 1-14)
        *_two_month_actions("March 2026", d_mar, "April 2026", d_apr,
            (_answer, "det_subject_the_team_get_ok", "Did the team get a bike", "the team get a car",
                "The team received a bike", "The team received a car"),
            (_answer, "det_subject_the_boy_go_girl_fly_ok", "Did the boy go to Paris", "the girl fly to London",
                "The boy traveled to Paris", "The girl flew to London"),
            (_abstain, "post_verb_np_homograph_red_rose_trap", "Did Alice buy a red rose", "Bob buy a red rose",
                "Alice bought a red rose", "Bob rose early and bought a red tulip"),
            (_answer, "post_verb_np_homograph_red_rose_ok", "Did Alice buy a red rose", "Bob buy a red rose",
                "Alice bought a red rose", "Bob bought a red rose"),
            (_abstain, "post_verb_np_homograph_hand_saw_trap", "Did Alice buy a hand saw", "Bob buy a hand saw",
                "Alice bought a hand saw", "Bob saw Alice and bought a hand drill"),
        ),
        _answer("ing_stem_swimming_ok",
            "Did Alice buy a car on 2026-03-14 before swimming on 2026-03-15?",
            ("Alice bought a car on 2026-03-14.", d1),
            ("Alice went swimming on 2026-03-15.", d2)),
        _answer("ing_stem_running_swimming_ok",
            "Did Alice run on 2026-03-14 and swim on 2026-03-15?",
            ("Alice was running on 2026-03-14.", d1),
            ("Alice was swimming on 2026-03-15.", d2)),
        _answer("gerund_rather_than_calling_ok",
            "Did Alice meet Bob on 2026-03-14 rather than calling Carol on 2026-03-15?",
            ("Alice met Bob on 2026-03-14.", d1),
            ("Alice called Carol on 2026-03-15.", d2)),
        _answer("gerund_instead_of_renting_ok",
            "Did Alice buy a car on 2026-03-14 instead of renting a bike on 2026-03-15?",
            ("Alice bought a car on 2026-03-14.", d1),
            ("Alice rented a bike on 2026-03-15.", d2)),
        _answer("distinct_light_verb_buy_and_go_no_leak_ok",
            "Did Alice buy a bike on 2026-03-14 and go on 2026-03-15?",
            ("Alice bought a bike on 2026-03-14.", d1),
            ("Alice went on 2026-03-15.", d2)),
        _answer("fronted_date_comma_guard_march_april_ok",
            "In March 2026, Alice ran 10 miles, and in April 2026, Bob ran 8 miles.",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Bob ran 8 miles in April 2026.", d_apr)),
        _answer("fronted_date_comma_guard_iso_ok",
            "On 2026-03-14, Alice met Bob, and on 2026-03-15, Carol met Dave.",
            ("Alice met Bob on 2026-03-14.", d1),
            ("Carol met Dave on 2026-03-15.", d2)),
        _answer("fronted_date_comma_guard_or_ok",
            "In March 2026, did Alice buy a gold ring or did Bob buy a gold ring in April 2026?",
            ("Alice bought a gold ring in March 2026.", d_mar),
            ("Bob bought a gold ring in April 2026.", d_apr)),
        _answer("nondigit_quantifier_than_half_an_hour_ok",
            "Did Alice run on 2026-03-14 for more than half an hour and Bob run on 2026-03-15?",
            ("Alice ran more than half an hour on 2026-03-14.", d1),
            ("Bob ran on 2026-03-15.", d2)),
        _answer("priority2_nested_pp_with_the_manager_to_the_meeting_ok",
            "Compare Alice's meeting on 2026-03-14 with the manager to the meeting with the director on 2026-03-15",
            ("Alice had a meeting with the manager on 2026-03-14.", d1),
            ("Alice had a meeting with the director on 2026-03-15.", d2)),
        _abstain("priority2_nested_pp_with_the_manager_to_the_meeting_trap",
            "Compare Alice's meeting on 2026-03-14 with the manager to the meeting with the director on 2026-03-15",
            ("Alice had a meeting with Bob on 2026-03-14.", d1),
            ("Alice had a meeting with the manager and the director on 2026-03-15.", d2)),
        _answer("inanimate_focal_dog_comparative_subj_promotion_ok",
            "Did Alice walk the dog in March 2026 rather than Bob in April 2026?",
            ("Alice walked the dog in March 2026.", d_mar),
            ("Bob walked the dog in April 2026.", d_apr)),
        _answer("inanimate_focal_piano_comparative_subj_promotion_ok",
            "Did Alice play the piano more in March 2026 than Bob in April 2026?",
            ("Alice played the piano in March 2026.", d_mar),
            ("Bob played the piano in April 2026.", d_apr)),
        _answer("inanimate_focal_bicycle_comparative_subj_promotion_ok",
            "Did Alice ride a bicycle in March 2026 instead of Bob in April 2026?",
            ("Alice rode a bicycle in March 2026.", d_mar),
            ("Bob rode a bicycle in April 2026.", d_apr)),
        _answer("place_contrast_fly_paris_instead_of_london_ok",
            "Did Alice fly to Paris in March 2026 instead of London in April 2026?",
            ("Alice flew to Paris in March 2026.", d_mar),
            ("Alice flew to London in April 2026.", d_apr)),
        _answer("place_contrast_travel_boston_rather_than_chicago_ok",
            "Did Alice travel to Boston in March 2026 rather than Chicago in April 2026?",
            ("Alice traveled to Boston in March 2026.", d_mar),
            ("Alice traveled to Chicago in April 2026.", d_apr)),
        _answer("numeric_gapping_vs_bob_3_miles_ok",
            "Did Alice run on 2026-03-14 more than 5 miles vs Bob 3 miles on 2026-03-15?",
            ("Alice ran 5 miles on 2026-03-14.", d1),
            ("Bob ran 3 miles on 2026-03-15.", d2)),
        _answer("adverb_before_verb_while_bob_also_ran_ok",
            "Did Alice run 10 miles in March 2026, while Bob also ran 5 miles in April 2026?",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Bob ran 5 miles in April 2026.", d_apr)),
        _answer("adverb_before_verb_and_bob_only_ran_ok",
            "Alice ran 10 miles in March 2026 and Bob only ran 5 miles in April 2026.",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Bob ran 5 miles in April 2026.", d_apr)),
        _answer("decoupled_obj_and_number_comparative_vs_bob_ok",
            "Did Alice run 10 miles in March 2026 vs Bob in April 2026?",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Bob ran 8 miles in April 2026.", d_apr)),
        _abstain("decoupled_obj_inherited_with_new_number_trap",
            "Did Alice buy 2 books in March 2026 and Bob buy 3 in April 2026?",
            ("Alice bought 2 books in March 2026.", d_mar),
            ("Bob bought 3 shirts in April 2026.", d_apr)),
        _answer("sentence_initial_in_contrast_to_april_ok",
            "In contrast to April 2026, how did Alice sleep in March 2026?",
            ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
            ("Alice averaged 7 hours of sleep in March 2026.", d_mar)),
        _answer("sentence_initial_as_opposed_to_april_ok",
            "As opposed to April 2026, how did Alice sleep in March 2026?",
            ("Alice averaged 8 hours of sleep in April 2026.", d_apr),
            ("Alice averaged 7 hours of sleep in March 2026.", d_mar)),
        _answer("qtw_ellipsis_than_april_did_e2e_ok",
            "Did Alice sleep better in March 2026 than April did?",
            ("Alice slept 7 hours in March 2026.", d_mar),
            ("Alice slept 8 hours in April 2026.", d_apr)),
        # Iteration 10 structural remediation cases (Tasks 1-12)
        *_two_month_actions("March 2026", d_mar, "April 2026", d_apr,
            (_abstain, "bare_det_homograph_a_rose_trap", "Did Alice buy a rose", "Bob buy a rose",
                "Alice bought a rose", "Bob rose early and bought a tulip"),
            (_answer, "bare_det_homograph_a_rose_ok", "Did Alice buy a rose", "Bob buy a rose",
                "Alice bought a rose", "Bob bought a rose"),
            (_abstain, "bare_det_homograph_a_saw_trap", "Did Alice buy a saw", "Bob buy a saw",
                "Alice bought a saw", "Bob saw Alice and bought a hammer"),
            (_answer, "bare_det_homograph_a_saw_ok", "Did Alice buy a saw", "Bob buy a saw",
                "Alice bought a saw", "Bob bought a saw"),
            (_abstain, "homograph_sharp_left_trap", "Did Alice take a sharp left", "Bob take a sharp left",
                "Alice took a sharp left", "Bob took a sharp turn and left early"),
            (_answer, "homograph_sharp_left_ok", "Did Alice take a sharp left", "Bob take a sharp left",
                "Alice took a sharp left", "Bob took a sharp left"),
            (_abstain, "bare_det_homograph_a_watch_trap", "Did Alice buy a watch", "Bob buy a watch",
                "Alice bought a watch", "Bob watched TV"),
            (_answer, "det_subject_manager_and_director_ok",
                "Did the manager send an email", "the director send a memo",
                "The manager sent an email", "The director sent a memo"),
            (_abstain, "det_subject_manager_and_director_trap",
                "Did the manager send an email", "the director send a memo",
                "The manager sent an email", "The manager sent a memo"),
            (_answer, "possessive_subject_alices_team_get_ok",
                "Did Alice's team get a bike", "Bob's team get a car",
                "Alice's team received a bike", "Bob's team received a car"),
        ),
        _answer("person_contrast_unlisted_elena_ok",
            "Did Alice fly to Paris in March 2026 instead of Elena in April 2026?",
            ("Alice flew to Paris in March 2026.", d_mar),
            ("Elena flew to Paris in April 2026.", d_apr)),
        _answer("person_contrast_unlisted_marcus_ok",
            "Did Alice fly to Paris in March 2026 rather than Marcus in April 2026?",
            ("Alice flew to Paris in March 2026.", d_mar),
            ("Marcus flew to Paris in April 2026.", d_apr)),
        _answer("place_contrast_san_francisco_ok",
            "Did Alice fly to Paris in March 2026 instead of San Francisco in April 2026?",
            ("Alice flew to Paris in March 2026.", d_mar),
            ("Alice flew to San Francisco in April 2026.", d_apr)),
        _answer("fronted_date_oxford_comma_ok",
            "In March 2026, Alice bought apples, bananas, and pears, and in April 2026, Bob bought oranges.",
            ("Alice bought apples, bananas, and pears in March 2026.", d_mar),
            ("Bob bought oranges in April 2026.", d_apr)),
        _answer("fronted_date_back_in_march_ok",
            "Back in March 2026, Alice ran 10 miles, and in April 2026, Bob ran 8 miles.",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Bob ran 8 miles in April 2026.", d_apr)),
        _answer("fronted_date_throughout_march_ok",
            "Throughout March 2026, Alice ran 10 miles, and in April 2026, Bob ran 8 miles.",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Bob ran 8 miles in April 2026.", d_apr)),
        _answer("two_sent_comparative_exceeded_ok",
            "How much did Alice sleep in March 2026? That exceeded April.",
            ("Alice slept 7 hours in March 2026.", d_mar),
            ("Alice slept 9 hours in April 2026.", d_apr)),
        _answer("two_sent_comparative_surpassed_ok",
            "How much did Alice score in March 2026? That surpassed April.",
            ("Alice scored 80 points in March 2026.", d_mar),
            ("Alice scored 95 points in April 2026.", d_apr)),
        _answer("two_sent_comparative_differ_from_ok",
            "How did Alice sleep in March 2026? Did it differ from April?",
            ("Alice slept 7 hours in March 2026.", d_mar),
            ("Alice slept 9 hours in April 2026.", d_apr)),
        _answer("qtw_person_verb_than_june_hiked_e2e_ok",
            "Did Alice sleep better in March 2026 than June hiked?",
            ("Alice slept 8 hours in March 2026.", d_mar),
            ("June hiked 5 miles in March 2026.", d_mar)),
        _answer("priority2_with_bobs_team_to_the_meeting_ok",
            "Compare Alice's meeting on 2026-03-14 with Bob's team to the meeting with Carol on 2026-03-15",
            ("Alice had a meeting with Bob's team on 2026-03-14.", d1),
            ("Alice had a meeting with Carol on 2026-03-15.", d2)),
        _abstain("priority2_with_bobs_team_to_the_meeting_trap",
            "Compare Alice's meeting on 2026-03-14 with Bob's team to the meeting with Carol on 2026-03-15",
            ("Alice had a meeting with Bob's team on 2026-03-14.", d1),
            ("Alice had lunch with Carol on 2026-03-15.", d2)),
        _answer("priority2_multi_pp_trip_museum_to_trip_gallery_ok",
            "Compare Alice's trip on 2026-03-14 to the museum with the guide to the trip to the gallery with the curator on 2026-03-15",
            ("Alice took a trip to the museum with the guide on 2026-03-14.", d1),
            ("Alice took a trip to the gallery with the curator on 2026-03-15.", d2)),
        *_two_month_actions("March 2026", d_mar, "April 2026", d_apr,
            (_answer, "short_silent_e_hike_hiking_hiked_ok", "Did Alice hike", "Bob hike",
                "Alice went hiking", "Bob hiked"),
            (_answer, "short_silent_e_bike_biking_biked_ok", "Did Alice bike", "Bob bike",
                "Alice went biking", "Bob biked"),
        ),
        _answer("cvc_log_logged_e2e_ok",
            "Did Alice log more hours in March 2026 than June logged?",
            ("Alice logged 10 hours in March 2026.", d_mar),
            ("June logged 8 hours in March 2026.", d_mar)),
        _answer("prep_gerund_before_cooking_ok",
            "Did Alice buy a car on 2026-03-14 before cooking dinner on 2026-03-15?",
            ("Alice bought a car on 2026-03-14.", d1),
            ("Alice cooked dinner on 2026-03-15.", d2)),
        _answer("prep_gerund_by_calling_ok",
            "Did Alice close the deal on 2026-03-14 by calling Carol on 2026-03-15?",
            ("Alice closed the deal on 2026-03-14.", d1),
            ("Alice called Carol on 2026-03-15.", d2)),
        _answer("asymmetric_pre_than_in_april_than_march_2026_ok",
            "In April, did Alice sleep better than in March 2026?",
            ("Alice slept 8 hours in April 2026.", d_apr),
            ("Alice slept 6 hours in March 2026.", d_mar)),
        _abstain("asymmetric_pre_than_in_april_than_march_2026_trap",
            "In April, did Alice sleep better than in March 2026?",
            ("Alice slept 8 hours in May 2026.", datetime(2026, 5, 15, 15, 0, tzinfo=UTC)),
            ("Alice slept 6 hours in March 2026.", d_mar)),
        _answer("comparative_farther_had_ok",
            "Did Alice run farther in March 2026 than April had?",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Alice ran 6 miles in April 2026.", d_apr)),
        _answer("coord_subj_more_than_bob_and_carol_did_ok",
            "Did Alice run in March 2026 more than Bob and Carol did in April 2026?",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Bob and Carol ran 5 miles in April 2026.", d_apr)),
        _abstain("coord_subj_more_than_bob_and_carol_did_trap",
            "Did Alice run in March 2026 more than Bob and Carol did in April 2026?",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("Bob ran 5 miles in April 2026.", d_apr)),
    ]
    _check_calendar_cases(backend, tmp_path, "md", cases, zones=(None,))


def test_long_object_phrase_keeps_order_without_rescanning_each_prefix(monkeypatch):
    from mnemosyne import retrieval

    tokenize = retrieval._tokenize_clause_state_machine

    class Tokens(list):
        reads = 0

        def __getitem__(self, item):
            Tokens.reads += 1
            return super().__getitem__(item)

    monkeypatch.setattr(retrieval, "_tokenize_clause_state_machine", lambda text: Tokens(tokenize(text)))
    objects = ["kettle", "cabinet", "furniture", "ticket", "chair", "moose", "bench"]

    def parse(repeats):
        query = f"Did I buy the {' '.join(objects * repeats)} in March 2026 and April 2026?"
        specs = retrieval._extract_query_date_specs(query)
        order, parts, separators = retrieval._segment_multi_date_clauses_with_seps(query, specs)
        Tokens.reads = 0
        clauses = retrieval._parse_multi_date_clauses(
            query, order, parts, proper_nouns=[], query_terms=[], date_spec_norms=set(), clause_separators=separators,
        )
        assert [part.objects_and_modifiers for part in clauses] == [objects, objects]
        return Tokens.reads

    # Count accesses instead of timing CI. A quadratic scan grows roughly 16x.
    assert parse(32) <= 6 * parse(8)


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
            sample_hit("m1", "Alice hiked in March 2026.", 0.9, tenant_id="t1", channel="lex", provenance={})
        ],
    )
    assert "may" not in sup_modal["query_terms"]
    assert sup_modal["score"] >= QUERY_SUPPORT_THRESHOLD

    sup_person_may = query_support(
        "Did May hike in March 2026?",
        [
            sample_hit("m2", "Alice hiked in March 2026.", 0.9, tenant_id="t1", channel="lex", provenance={})
        ],
    )
    assert "may" in sup_person_may["query_terms"]
    assert sup_person_may["score"] < QUERY_SUPPORT_THRESHOLD

    # Evidence-aware pro-verb <PersonMonth> disambiguation in query_support
    sup_june_person = query_support(
        "Did Alice sleep better in March 2026 than June did?",
        [
            sample_hit(
                "j1", "Alice slept 8 hours in March 2026.", 0.9, tenant_id="t1", channel="lex",
                provenance={},
            ),
            sample_hit(
                "j2", "June slept 6 hours in March 2026.", 0.9, tenant_id="t1", channel="lex",
                provenance={},
            ),
        ],
    )
    assert sup_june_person["score"] >= QUERY_SUPPORT_THRESHOLD

    sup_june_month = query_support(
        "Did Alice sleep better in March 2026 than June did?",
        [
            sample_hit(
                "j3", "Alice slept 8 hours in March 2026.", 0.9, tenant_id="t1", channel="lex",
                provenance={},
            ),
            sample_hit(
                "j4", "Alice slept 6 hours in June 2026.", 0.9, tenant_id="t1", channel="lex",
                provenance={},
            ),
        ],
    )
    assert sup_june_month["score"] >= QUERY_SUPPORT_THRESHOLD

    sup_june_person_missing = query_support(
        "Did Alice sleep better in March 2026 than June slept?",
        [
            sample_hit(
                "j5", "Alice slept 8 hours in March 2026.", 0.9, tenant_id="t1", channel="lex",
                provenance={},
            ),
            sample_hit(
                "j6", "Alice slept 6 hours in June 2026.", 0.9, tenant_id="t1", channel="lex",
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
            sample_hit("t1", "The shelf is dusty.", 0.9, tenant_id="t1", channel="lex", provenance={})
        ],
    )
    assert s_top["score"] < QUERY_SUPPORT_THRESHOLD
    s_stack = query_support(
        "Which tech stack uses Python?",
        [
            sample_hit("s1", "Python is popular.", 0.9, tenant_id="t1", channel="lex", provenance={})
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
    d_jan = datetime(2026, 1, 10, 15, 0, tzinfo=UTC)
    d_feb = datetime(2026, 2, 10, 15, 0, tzinfo=UTC)
    d_mar = datetime(2026, 3, 10, 15, 0, tzinfo=UTC)
    d_apr = datetime(2026, 4, 10, 15, 0, tzinfo=UTC)
    d_jun = datetime(2026, 6, 10, 15, 0, tzinfo=UTC)
    cases = [
        # Cluster A: 1-date comparative multi-subject & modal May / verb march / person-month
        _answer("a_proverb_june_person_ok",
            "Did Alice sleep better in March 2026 than June did?",
            ("Alice slept 8 hours in March 2026.", d_mar),
            ("June slept 6 hours in March 2026.", d_mar)),
        _answer("a_proverb_june_month_ok",
            "Did Alice sleep better in March 2026 than June did?",
            ("Alice slept 8 hours in March 2026.", d_mar),
            ("Alice slept 6 hours in June 2026.", d_jun)),
        _abstain("a_proverb_june_did_bob_trap",
            "Did Alice sleep better in March 2026 than June did?",
            ("Alice slept 8 hours in March 2026.", d_mar),
            ("Bob slept 6 hours in June 2026.", d_jun)),
        _abstain("a_june_slept_trap",
            "Did Alice sleep better in March 2026 than June slept?",
            ("Alice slept 8 hours in March 2026.", d_mar),
            ("Alice slept 6 hours in June 2026.", d_jun)),
        _answer("a_modal_may_hiked_ok",
            "May Alice have hiked the ridge in March 2026?",
            ("Alice hiked the ridge in March 2026.", d_mar)),
        _answer("a_verb_march_ok",
            "Did Alice march 5 miles in March 2026?",
            ("Alice marched 5 miles in March 2026.", d_mar)),
        # Cluster B: Fronted modifiers, Oxford comma, gerund without, outer with, coord det, open-class places
        _answer("b_right_before_multi_ok",
            "Right before January 10, 2026 did Alice visit Berlin and only after February 10, 2026 did Bob visit Tokyo?",
            ("Alice visited Berlin on January 10, 2026.", d_jan),
            ("Bob visited Tokyo on February 10, 2026.", d_feb)),
        _answer("b_oxford_three_items_ok",
            "In March 2026, Alice bought apples, bananas, and pears, and Bob sold grapes in April 2026.",
            ("Alice bought apples, bananas, and pears in March 2026.", d_mar),
            ("Bob sold grapes in April 2026.", d_apr)),
        _answer("b_without_using_hints_ok",
            "Did Alice solve the puzzle in March 2026 without using hints in April 2026?",
            ("Alice solved the puzzle in March 2026.", d_mar),
            ("Alice used hints in April 2026.", d_apr)),
        _answer("b_without_bob_stretching_ok",
            "Did Alice run a marathon in March 2026 without Bob stretching in April 2026?",
            ("Alice ran a marathon in March 2026.", d_mar),
            ("Bob stretched properly in April 2026.", d_apr)),
        _abstain("b_without_bob_stretching_trap",
            "Did Alice run a marathon in March 2026 without Bob stretching in April 2026?",
            ("Alice ran a marathon in March 2026.", d_mar),
            ("Alice stretched properly in April 2026.", d_apr)),
        _answer("b_coord_det_subj_ok",
            "Did the engineer ship more in January 2026 than the manager and the director did in February 2026?",
            ("The engineer shipped 10 patches in January 2026.", d_jan),
            ("The manager and the director shipped 5 patches in February 2026.", d_feb)),
        _abstain("b_coord_det_subj_trap",
            "Did the engineer ship more in January 2026 than the manager and the director did in February 2026?",
            ("The engineer shipped 10 patches in January 2026.", d_jan),
            ("The manager shipped 5 patches in February 2026.", d_feb)),
        _answer("b_open_class_places_ok",
            "Did Alice fly to Reykjavik in January 2026 instead of Tallinn in February 2026?",
            ("Alice flew to Reykjavik in January 2026.", d_jan),
            ("Alice flew to Tallinn in February 2026.", d_feb)),
        # Cluster C: Morphology (dug/cancelled, created/danced), homograph NP vs verb, inflection guard
        _answer("c_dug_cancelled_ok",
            "Was Bob digging a trench in March 2026 and was Carol cancelling the picnic in April 2026?",
            ("Bob dug a trench in March 2026.", d_mar),
            ("Carol cancelled the picnic in April 2026.", d_apr)),
        *_two_month_actions("January 2026", d_jan, "February 2026", d_feb,
            (_answer, "c_created_danced_ok", "Was Alice creating a painting", "was Bob dancing at the gala",
                "Alice created a painting", "Bob danced at the gala"),
            (_answer, "c_tie_and_watch_ok", "Did Alice buy a tie and watch", "did Bob fix the stove",
                "Alice bought a tie and watch", "Bob fixed the stove"),
            (_abstain, "c_tie_and_watch_vs_take_a_break_trap",
                "Did Alice buy a tie and watch", "did Bob take a break",
                "Alice bought a tie and watch", "Bob broke his ankle"),
            (_abstain, "c_broke_vs_a_break_trap", "Did Bob take a walk", "take a break",
                "Bob took a walk", "Bob broke his ankle"),
            (_answer, "c_broke_vs_a_break_ok", "Did Bob take a walk", "take a break",
                "Bob took a walk", "Bob took a break"),
        ),
    ]
    _check_calendar_cases(backend, tmp_path, "r11", cases, zones=(None,))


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
            sample_hit(
                "a1", "Bob talked about Paris yesterday.", 0.9, tenant_id="t1", channel="lex",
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
                sample_hit(
                    "m1", "Bob hiked the ridge and visited the park in March 2026.", 0.9, tenant_id="t1",
                    channel="lex", provenance={},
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
            sample_hit(
                "p1", "Alice scored 90 points in March 2026.", 0.9, tenant_id="t1", channel="lex",
                provenance={}, metadata={"temporal_anchors": ["2026-03-15"]},
            ),
            sample_hit(
                "p2", "Alice scored 75 points in April 2026.", 0.9, tenant_id="t1", channel="lex",
                provenance={}, metadata={"temporal_anchors": ["2026-04-15"]},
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
    d_jan = datetime(2026, 1, 10, 15, 0, tzinfo=UTC)
    d_feb = datetime(2026, 2, 10, 15, 0, tzinfo=UTC)
    d_mar = datetime(2026, 3, 10, 15, 0, tzinfo=UTC)
    d_apr = datetime(2026, 4, 10, 15, 0, tzinfo=UTC)
    d_aug = datetime(2026, 8, 10, 15, 0, tzinfo=UTC)
    cases = [
        # Group 1
        _abstain("g1_remember_may_hiked_trap",
            "Remember May hiked the ridge in March 2026?",
            ("Bob hiked the ridge in March 2026.", d_mar)),
        _answer("g1_remember_may_hiked_ok",
            "Remember May hiked the ridge in March 2026?",
            ("May hiked the ridge in March 2026.", d_mar)),
        _abstain("g1_may_hiked_direct_trap",
            "May hiked the ridge in March 2026?",
            ("Bob hiked the ridge in March 2026.", d_mar)),
        _answer("g1_did_june_finish_ok",
            "Did June finish faster than Alice did in March 2026?",
            ("June finished faster in March 2026.", d_mar),
            ("Alice finished slower in March 2026.", d_mar)),
        *_same_month_comparisons("March 2026", d_mar,
            (_answer, "g1_than_june_finished_ok", "Did Alice sleep better", "June finished",
                "Alice slept 8 hours", "June finished a book"),
            (_abstain, "g1_than_june_finished_trap", "Did Alice sleep better", "June finished",
                "Alice slept 8 hours", "June ate lunch"),
        ),
        _answer("g1_may_and_june_did_ok",
            "Did Alice sleep more in March 2026 than May and June did?",
            ("Alice slept 8 hours in March 2026.", d_mar),
            ("May slept 6 hours in March 2026.", d_mar),
            ("June slept 7 hours in March 2026.", d_mar)),
        _abstain("g1_may_and_june_did_trap",
            "Did Alice sleep more in March 2026 than May and June did?",
            ("Alice slept 8 hours in March 2026.", d_mar),
            ("May slept 6 hours in March 2026.", d_mar),
            ("Bob slept 7 hours in March 2026.", d_mar)),
        _answer("g1_mays_brother_ok",
            "Did Alice hike more in March 2026 than May's brother?",
            ("Alice hiked 10 miles in March 2026.", d_mar),
            ("May's brother hiked 5 miles in March 2026.", d_mar)),
        _answer("g1_augusts_month_ok",
            "What was Bob's sprint in February 2026 vs August's?",
            ("Bob sprinted 100m in February 2026.", d_feb),
            ("Bob sprinted 120m in August 2026.", d_aug)),
        _answer("g1_than_bob_may_ok",
            "Did Alice score higher in March 2026 than Bob may?",
            ("Alice scored 95 and Bob scored 80 in March 2026.", d_mar)),
        _answer("g1_may_2025_users_ok",
            "What happened in March 2026 and may 2025 users check?",
            ("Deployment happened on 2026-03-10 and 2025 users checked it.", d_mar)),
        _answer("g1_sing_and_march_ok",
            "Did Alice sing and march with Bob vs Carol in April 2026?",
            ("Alice sang and marched with Bob and Carol in April 2026.", d_apr)),
        _answer("g1_march_2026_yards_ok",
            "Did Alice march 2026 yards in April 2026?",
            ("Alice marched 2026 yards in April 2026.", d_apr)),
        # Group 2
        _answer("g2_without_talking_ok",
            "Did Alice deploy in March 2026 without talking to Carol in April 2026?",
            ("Alice deployed in March 2026.", d_mar),
            ("Alice talked to Carol in April 2026.", d_apr)),
        _abstain("g2_without_talking_trap",
            "Did Alice deploy in March 2026 without talking to Carol in April 2026?",
            ("Alice deployed in March 2026.", d_mar),
            ("Alice deployed with Carol in April 2026.", d_apr)),
        _answer("g2_without_manager_checking_ok",
            "Did Alice deploy in March 2026 without the manager checking logs in April 2026?",
            ("Alice deployed in March 2026.", d_mar),
            ("The manager checked logs in April 2026.", d_apr)),
        _abstain("g2_without_manager_checking_trap",
            "Did Alice deploy in March 2026 without the manager checking logs in April 2026?",
            ("Alice deployed in March 2026.", d_mar),
            ("Alice checked logs in April 2026.", d_apr)),
        _answer("g2_bob_wants_oranges_ok",
            "In March 2026, Alice bought apples, bananas, and pears, and Bob wants oranges in April 2026.",
            ("Alice bought apples, bananas, and pears in March 2026.", d_mar),
            ("Bob wants oranges in April 2026.", d_apr)),
        _abstain("g2_bob_wants_oranges_trap",
            "In March 2026, Alice bought apples, bananas, and pears, and Bob wants oranges in April 2026.",
            ("Alice bought apples, bananas, and pears in March 2026.", d_mar),
            ("Bob bought oranges in April 2026.", d_apr)),
        _answer("g2_carol_dave_need_markers_ok",
            "In March 2026, Alice packed books, pens, and folders, and Carol and Dave need markers in April 2026.",
            ("Alice packed books, pens, and folders in March 2026.", d_mar),
            ("Carol and Dave need markers in April 2026.", d_apr)),
        _answer("g2_mary_jones_los_angeles_ok",
            "In March 2026, Alice invited Tom, Jerry, and Mary Jones, and Bob visited Los Angeles in April 2026.",
            ("Alice invited Tom, Jerry, and Mary Jones in March 2026.", d_mar),
            ("Bob visited Los Angeles in April 2026.", d_apr)),
        _answer("g2_los_angeles_oxford_ok",
            "In March 2026, Alice visited Texas, Florida, and Los Angeles, and Bob visited Seattle in April 2026.",
            ("Alice visited Texas, Florida, and Los Angeles in March 2026.", d_mar),
            ("Bob visited Seattle in April 2026.", d_apr)),
        _answer("g2_united_states_oxford_ok",
            "In March 2026, Alice visited Canada, Mexico, and the United States, and Bob visited Japan in April 2026.",
            ("Alice visited Canada, Mexico, and the United States in March 2026.", d_mar),
            ("Bob visited Japan in April 2026.", d_apr)),
        _answer("g2_stack_up_against_ok",
            "How did Alice's score in March 2026 stack up against April?",
            ("Alice scored 90 points in March 2026.", d_mar),
            ("Alice scored 75 points in April 2026.", d_apr)),
        _answer("g2_beat_april_ok",
            "How did Alice's score in March 2026 beat April?",
            ("Alice scored 90 points in March 2026.", d_mar),
            ("Alice scored 75 points in April 2026.", d_apr)),
        *_two_month_actions("March 2026", d_mar, "April 2026", d_apr,
            (_answer, "g2_engineer_architect_ok", "Did the engineer inspect the bridge", "the architect",
                "The engineer inspected the bridge", "The architect inspected the bridge"),
            (_abstain, "g2_engineer_check_trap", "Did the engineer check the bridge", "the architect",
                "The engineer checked the bridge", "The architect ate lunch"),
            (_answer, "g2_dig_trench_ok", "Did Alice dig a trench", "Bob",
                "Alice dug a trench", "Bob was digging a trench"),
        ),
        _answer("g2_long_coord_det_ok",
            "Did Alice run in March 2026 more than the senior software quality engineer and the director did in April 2026?",
            ("Alice ran 10 miles in March 2026.", d_mar),
            ("The senior software quality engineer and the director ran 5 miles in April 2026.", d_apr)),
        _answer("g2_krakow_bavaria_georgia_ok",
            "Did Alice fly to Germany in March 2026 instead of Krakow in April 2026?",
            ("Alice flew to Germany in March 2026.", d_mar),
            ("Alice flew to Krakow in April 2026.", d_apr)),
        _abstain("g2_bavaria_trap",
            "Did Alice fly to Germany in March 2026 instead of Bavaria in April 2026?",
            ("Alice flew to Germany in March 2026.", d_mar),
            ("Bob flew to Bavaria in April 2026.", d_apr)),
        _answer("g2_georgia_ok",
            "Did Alice fly to Germany in March 2026 instead of Georgia in April 2026?",
            ("Alice flew to Germany in March 2026.", d_mar),
            ("Alice flew to Georgia in April 2026.", d_apr)),
        # Group 3
        *_two_month_actions("March 2026", d_mar, "April 2026", d_apr,
            (_abstain, "g3_on_leave_trap", "Did Alice take a walk", "was Bob on leave",
                "Alice walked", "Bob's colleague left early"),
            (_answer, "g3_take_leave_ok", "Did Alice take a walk", "did Bob take leave",
                "Alice walked", "Bob took leave"),
            (_abstain, "g3_let_dog_run_fast_trap", "Did Alice go for a run", "Bob go for a run",
                "Alice went for a run", "Bob let the dog run fast"),
        ),
        _abstain("g3_saw_yesterday_left_trap",
            "Did Alice walk in January 2026 and go to the left in February 2026?",
            ("Alice walked in January 2026.", d_jan),
            ("Alice saw yesterday a neighbor left in February 2026.", d_feb)),
        _answer("g3_copy_notes_ok",
            "Did Alice copy notes in March 2026 and Bob in April 2026?",
            ("Alice copied notes in March 2026.", d_mar),
            ("Bob copies notes in April 2026.", d_apr)),
    ]
    _check_calendar_cases(backend, tmp_path, "r12", cases, zones=(None,))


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


_JAN_2025 = datetime(2025, 1, 15, 10, 0, tzinfo=UTC)
_FEB_2025 = datetime(2025, 2, 15, 10, 0, tzinfo=UTC)
_APR_2025 = datetime(2025, 4, 15, 10, 0, tzinfo=UTC)
_MAY_2025 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
_JUN_2025 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
_JUL_2025 = datetime(2025, 7, 15, 10, 0, tzinfo=UTC)
_AUG_2025 = datetime(2025, 8, 15, 10, 0, tzinfo=UTC)
_SEP_2025 = datetime(2025, 9, 15, 10, 0, tzinfo=UTC)
_OCT_2025 = datetime(2025, 10, 15, 10, 0, tzinfo=UTC)
_JAN_10_2026 = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
_JAN_2026 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
_FEB_2026 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
_FEB_20_2026 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)
_MAR_9_2026 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
_MAR_2026 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)
_APR_2026 = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)
_MAY_2026 = datetime(2026, 5, 15, 10, 0, tzinfo=UTC)
_JUL_2026 = datetime(2026, 7, 15, 10, 0, tzinfo=UTC)
_AUG_2026 = datetime(2026, 8, 15, 10, 0, tzinfo=UTC)

@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r13_open_class_clusters_abc_and_unseen_variants(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 13 3-backend open-class structural regression matrix across Clusters A, B, and C."""

    cases: list[_CalendarCase] = [
        # Cluster A.1: open-class proper-noun framing + implicit created_at + multi-subject comparative
        _answer("a1_july_wrote_ok",
            "July wrote in March 2026?",
            ("July wrote a travel journal in March 2026.", _MAR_2026)),
        _answer("a1_may_implicit_created_at_ok",
            "May hiked the ridge in March 2026?",
            ("May hiked the ridge.", _MAR_2026)),
        _answer("a1_alice_bob_comp_ok",
            "Did Alice win more medals than Bob?",
            ("Alice won 5 medals, while Bob won 3 medals.", _MAR_2026)),
        _abstain("a1_alice_bob_comp_trap",
            "Did Alice win more medals than Bob?",
            ("Alice won 5 medals, while Carol won 3 medals.", _MAR_2026)),
        _answer("a1_may_june_comp_ok",
            "Did May complete more puzzles than June?",
            ("May completed 40 puzzles, while June completed 25 puzzles.", _MAR_2026)),
        # Cluster A.3: elided & Oxford-comma coordinated person-months vs calendar month comparison
        _answer("a3_elided_may_june_ok",
            "Did May paint more portraits in March 2026 than June?",
            ("May painted 8 portraits in March 2026.", _MAR_2026),
            ("June painted 6 portraits in March 2026.", _MAR_2026)),
        _answer("a3_oxford_june_july_august_ok",
            "Did May sketch more landscapes in March 2026 than June, July, and August did?",
            ("May sketched 9 landscapes in March 2026.", _MAR_2026),
            ("June sketched 4 landscapes in March 2026.", _MAR_2026),
            ("July sketched 4 landscapes in March 2026.", _MAR_2026),
            ("August sketched 4 landscapes in March 2026.", _MAR_2026)),
        _abstain("a3_oxford_trap_missing_august",
            "Did May sketch more landscapes in March 2026 than June, July, and August did?",
            ("May sketched 9 landscapes in March 2026.", _MAR_2026),
            ("June sketched 4 landscapes in March 2026.", _MAR_2026),
            ("July sketched 4 landscapes in March 2026.", _MAR_2026)),
        _abstain("a3_march2026_vs_may_june_calendar_trap",
            "Did March 2026 see more workshops than May and June?",
            ("March 2026 saw 12 workshops, whereas June saw 15 workshops.", _MAR_2026)),
        # Cluster A.4: anchored _COMP_C1_FWD_RE, post_vs_pat, open-class possessive attrs, year-count units, comma lowercase march
        _answer("a4_aprils_score_mays_spending_ok",
            "What was April's score and May's spending?",
            ("April scored 72 points.", _APR_2026),
            ("May spent 40 dollars.", _APR_2026)),
        _answer("a4_mays_brother_ok",
            "Who was May's brother?",
            ("May's brother arrived on Tuesday.", _MAR_2026)),
        _abstain("a4_instead_of_june_in_march2026_trap",
            "Did we meet in June in March 2026?",
            ("We met in May in March 2026.", _MAR_2026)),
        _answer("a4_march_2026_paces_ok",
            "Did the team march 2026 paces in March 2026?",
            ("The team marched 2026 paces in March 2026.", _MAR_2026)),
        _abstain("a4_comma_lowercase_march_not_date_trap",
            "Did Alice, march downtown in March 2026?",
            ("Alice, march downtown in January 2026!", _JAN_2026)),
        # Cluster B.1: unseen places + strict locative + no person false-positive alt
        _answer("b1_bruges_alsace_surface_ok",
            "Did Alice live in Bruges in January 2025 instead of Alsace in February 2025?",
            ("Alice lived in Bruges in January 2025.", _JAN_2025),
            ("Alice lived in Alsace in February 2025.", _FEB_2025)),
        _abstain("b1_bruges_alsace_wrong_subj_trap",
            "Did Alice live in Bruges in January 2025 instead of Alsace in February 2025?",
            ("Alice lived in Bruges in January 2025.", _JAN_2025),
            ("Bob lived in Alsace in February 2025.", _FEB_2025)),
        _abstain("b1_unlisted_person_visit_strict_loc_trap",
            "Did Alice live in Bavaria in May 2025 instead of Elena in June 2025?",
            ("Alice lived in Bavaria in May 2025.", _MAY_2025),
            ("Alice visited Elena in June 2025.", _JUN_2025)),
        _abstain("b1_unlisted_person_in_prep_still_rejected_trap",
            "Did Alice live in Bavaria in May 2025 instead of in Marcus in June 2025?",
            ("Alice lived in Bavaria in May 2025.", _MAY_2025),
            ("Alice met Marcus in June 2025.", _JUN_2025)),
        # Cluster B.2-B.6: preverbal adverbs, infinitive, exceed possessive, det subject, multi-word gerund, inanimate vs person
        _answer("b2_preverbal_still_wants_ok",
            "Does Bob still want oranges?",
            ("Bob still wants oranges.", _JUN_2025)),
        _answer("b2_prefer_to_hike_ok",
            "Did Carol and Dave prefer to hike in June 2025?",
            ("Carol and Dave prefer to hike in June 2025.", _JUN_2025)),
        _answer("b3_beat_bobs_score_ok",
            "Did Alice beat Bob's score in April 2025?",
            ("Alice beat Bob's score in April 2025.", _APR_2025)),
        _answer("b4_the_manager_and_the_architect_ok",
            "Did the manager and the architect review it in April 2025?",
            ("The manager and the architect reviewed it in April 2025.", _APR_2025)),
        _answer("b5_multiword_gerund_mary_jones_ok",
            "Did they deploy without Mary Jones checking logs in July 2025?",
            ("They deployed without Mary Jones checking logs in July 2025.", _JUL_2025)),
        *_two_month_actions("August 2025", _AUG_2025, "September 2025", _SEP_2025,
            (_answer, "b6_learn_python_and_bob_subject_ok", "Did I learn Python", "Bob",
                "I learned Python", "Bob learned Rust"),
            (_abstain, "b6_learn_python_and_bob_wrong_person_trap", "Did I learn Python", "Bob",
                "I learned Python", "Carol learned Rust"),
            (_answer, "b6_meet_alice_and_bob_obj_continuation_ok", "Did I meet Alice", "Bob",
                "I met Alice", "I met Bob"),
            (_abstain, "b6_meet_alice_and_bob_unrelated_verb_trap", "Did I meet Alice", "Bob",
                "I met Alice", "Bob hiked alone"),
        ),
        # Cluster C.1-C.4: possessive homographs, causative/perception, multi-word temporal lookback, 3-letter VCe & -ies
        *_two_month_actions("September 2025", _SEP_2025, "October 2025", _OCT_2025,
            (_answer, "c1_carols_run_possessive_event_ok", "Did Carol hike", "run",
                "Carol hiked", "Carol's run was fast"),
            (_answer, "c1_bobs_swim_possessive_event_ok", "Did Bob hike", "swim",
                "Bob hiked", "Bob's swim lasted an hour"),
            (_abstain, "c1_carols_watch_non_action_trap", "Did Carol hike", "watch the parade",
                "Carol hiked", "Carol's watch stopped"),
            (_abstain, "c1_query_possessive_watch_non_action_trap", "How was Bob's hike", "Carol's watch",
                "Bob hiked", "Carol watched closely"),
            (_answer, "c1_query_possessive_run_exempt_ok", "How was Bob's hike", "Carol's run",
                "Bob hiked", "Carol ran fast"),
            (_abstain, "c1_bobs_ring_non_action_trap", "Did Bob hike", "ring the bell",
                "Bob hiked", "Bob's ring fell off"),
            (_abstain, "c2_had_a_friend_run_verb_vs_noun_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob had a friend run a marathon"),
            (_answer, "c2_had_a_terrible_swim_noun_ok", "Did Bob hike", "go for a swim",
                "Bob hiked", "Bob had a terrible swim"),
            (_answer, "c2_had_a_coffee_break_noun_ok", "Did Bob hike", "take a break",
                "Bob hiked", "Bob had a coffee break"),
            (_abstain, "c2_let_neighbor_break_verb_vs_noun_trap", "Did Bob hike", "take a break",
                "Bob hiked", "Bob let a neighbor break the lock"),
            (_abstain, "c3_last_week_neighbor_left_verb_not_noun_trap", "Did Alice hike", "go to the left",
                "Alice hiked", "Alice saw last week a neighbor left a blue beanie"),
            (_answer, "c3_on_the_left_noun_ok", "Did Alice hike", "go to the left",
                "Alice hiked", "Alice went to the left"),
        ),
        _answer("c4_selfies_beanie_aging_ok",
            "Did Alice hike in September 2025 and take a selfie as the cheese aged in October 2025?",
            ("Alice hiked in September 2025.", _SEP_2025),
            ("Alice took selfies in October 2025 as the cheese was aging.", _OCT_2025)),
        _abstain("c4_julie_july_never_conflated_trap",
            "Did Julie go to the store in October 2025?",
            ("July went to the store in October 2025.", _OCT_2025)),
        _abstain("c4_marie_mary_never_conflated_trap",
            "Did Marie go to the store in October 2025?",
            ("Mary went to the store in October 2025.", _OCT_2025)),
    ]

    _check_calendar_cases(backend, tmp_path, "r13", cases)


def test_r14_unit_clusters_abc_helpers_and_morphology() -> None:
    """Direct unit checks for Iteration 14 open-class helpers across Clusters A, B, and C."""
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
    hit_ap = sample_hit("h1", "April scored 72 points and May spent 40 dollars.", 1.0, channel="source")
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

    cases: list[_CalendarCase] = [
        # Cluster A.1: sentence-initial "May's"
        _abstain("a1_mays_winner_trap",
            "May's the winner in March 2026?",
            ("Bob is the winner in March 2026.", _MAR_2026)),
        _answer("a1_mays_winner_ok",
            "May's the winner in March 2026?",
            ("May is the winner in March 2026.", _MAR_2026)),
        _abstain("a1_mays_fast_trap",
            "May's fast in March 2026?",
            ("Bob is fast in March 2026.", _MAR_2026)),
        _abstain("a1_mays_in_paris_trap",
            "May's in Paris in March 2026?",
            ("Bob is in Paris in March 2026.", _MAR_2026)),
        _abstain("a1_mays_doctor_trap",
            "May's a doctor in March 2026?",
            ("Bob is a doctor in March 2026.", _MAR_2026)),
        # Cluster A.2: Modal "May" vs modal auxiliaries & 3sg aux
        _abstain("a2_may_will_hike_trap",
            "May will hike in March 2026?",
            ("Bob will hike in March 2026.", _MAR_2026)),
        _abstain("a2_may_can_swim_trap",
            "May can swim in March 2026?",
            ("Bob can swim fast in March 2026.", _MAR_2026)),
        _abstain("a2_may_could_run_trap",
            "May could run in March 2026?",
            ("Bob could run fast in March 2026.", _MAR_2026)),
        _abstain("a2_may_also_has_bike_trap",
            "May also has a bike?",
            ("Alice has a bike.", _MAR_2026)),
        _answer("a2_may_i_ask_modal_ok",
            "May I ask what Alice did in March 2026?",
            ("Alice hiked in March 2026.", _MAR_2026)),
        # Cluster A.3: Comparative subject-verb binding + NP/adverb subjects
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_abstain, "a3_comp_swapped_subj_verb_trap", "Did Nora sleep better", "July wrote",
                "Nora wrote 3 pages", "July slept 9 hours"),
            (_answer, "a3_comp_matching_subj_verb_ok", "Did Nora sleep better", "July wrote",
                "Nora slept 9 hours", "July wrote 3 pages"),
            (_abstain, "a3_comp_julys_brother_trap", "Did Nora sleep better", "July's brother wrote",
                "Nora slept 9 hours", "July's brother drank tea"),
            (_answer, "a3_comp_julys_brother_ok", "Did Nora sleep better", "July's brother wrote",
                "Nora slept 9 hours", "July's brother wrote 3 pages"),
            (_abstain, "a3_comp_manager_trap", "Did Nora sleep better", "the manager wrote",
                "Nora slept 9 hours", "The manager drank tea"),
            (_answer, "a3_comp_manager_ok", "Did Nora sleep better", "the manager wrote",
                "Nora slept 9 hours", "The manager wrote 3 pages"),
            (_abstain, "a3_comp_july_also_wrote_trap", "Did Nora sleep better", "July also wrote",
                "Nora slept 9 hours", "July also slept 7 hours"),
        ),
        # Cluster B.1: Open-class coordinated verbs
        _answer("b1_read_story_and_dye_fabric_ok",
            "Did Alice read a story in May 2025 and dye fabric in June 2025?",
            ("Alice read stories in May 2025.", _MAY_2025),
            ("Alice was dyeing fabric in June 2025.", _JUN_2025)),
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "b1_age_cheese_ok", "Did Alice hike", "age cheese",
                "Alice hiked", "Alice was aging cheese"),
            (_answer, "b1_cue_actors_ok", "Did Alice hike", "cue actors",
                "Alice hiked", "Alice was cueing actors"),
            (_answer, "b1_climb_mountains_ok", "Did Alice hike", "climb mountains",
                "Alice hiked", "Alice climbed mountains"),
            (_answer, "b1_glue_boards_ok", "Did Alice hike", "glue boards",
                "Alice hiked", "Alice was gluing boards"),
        ),
        *_two_month_actions("September 2025", _SEP_2025, "October 2025", _OCT_2025,
            (_answer, "b1_cue_songs_hoodie_ok", "Did Alice hike", "cue songs in a hoodie",
                "Alice hiked", "Alice wore hoodies while cueing songs"),
            (_answer, "b1_climb_mountain_kayak_river_ok", "Did Alice climb a mountain", "kayak a river",
                "Alice climbed a mountain", "Alice kayaked a river"),
            (_answer, "b1_and_also_climb_ok", "Did Alice hike", "also climb", "Alice hiked", "Alice climbed"),
            (_answer, "b1_and_climb_everest_ok", "Did Alice hike", "climb Everest",
                "Alice hiked", "Alice climbed Everest"),
        ),
        _answer("b1_comma_and_climb_ok",
            "Did Alice hike in September 2025, and climb in October 2025?",
            ("Alice hiked in September 2025.", _SEP_2025),
            ("Alice climbed in October 2025.", _OCT_2025)),
        _abstain("b1_coffee_and_tea_np_trap",
            "Did Alice buy coffee in March 2026 and tea in April 2026?",
            ("Alice bought coffee in March 2026.", _MAR_2026),
            ("Alice drank tea in April 2026.", _APR_2026)),
        # Cluster B.2: Unseen places + person-contrast traps
        *(
            _answer(f'b2_unseen_place_{city.lower()}_ok',
                f'Did Nora fly to France in March 2026 instead of {city} in April 2026?',
                ("Nora flew to France in March 2026.", _MAR_2026),
                (f'Nora flew to {city} in April 2026.', _APR_2026))
            for city in ("Delft", "Siena", "Dijon", "Girona", "Avignon", "Galway", "Oxford")
        ),
        _abstain("b2_unseen_delft_wrong_subj_trap",
            "Did Nora fly to France in March 2026 instead of Delft in April 2026?",
            ("Nora flew to France in March 2026.", _MAR_2026),
            ("Bob flew to Delft in April 2026.", _APR_2026)),
        *(
            _abstain(f'b2_person_contrast_{person.lower()}_to_visit_trap',
                f'Did Alice fly to Paris in March 2026 instead of {person} in April 2026?',
                ("Alice flew to Paris in March 2026.", _MAR_2026),
                (f'Alice flew to Berlin to visit {person} in April 2026.', _APR_2026))
            for person in ("Elena", "Sora", "Nadia", "Marcus", "Kieran")
        ),
        *(
            _abstain(f'b2_person_contrast_{person.lower()}_direct_to_trap',
                f'Did Alice fly to Paris in March 2026 instead of {person} in April 2026?',
                ("Alice flew to Paris in March 2026.", _MAR_2026),
                (f'Alice flew to {person} in April 2026.', _APR_2026))
            for person in ("Elena", "Sora", "Nadia", "Marcus")
        ),
        _abstain("b2_person_contrast_kieran_direct_to_trap",
            "Did Alice fly to Paris in March 2026 instead of Kieran in April 2026?",
            ("Alice flew to Paris in March 2026.", _MAR_2026),
            ("Alice flew to Berlin and met Kieran in April 2026.", _APR_2026)),
        # Cluster B.3: to <verb> infinitives + go to work
        _answer("b3_prefer_to_run_ok",
            "In March 2026, Alice packed books, pens, and folders, and Carol and Dave prefer to run in April 2026?",
            ("Alice packed books, pens, and folders in March 2026.", _MAR_2026),
            ("Carol and Dave prefer to run in April 2026.", _APR_2026)),
        *_two_month_actions("March 2026", _MAR_2026, "April 2026", _APR_2026,
            (_answer, "b3_hope_to_win_ok", "Did Alice pack books", "Carol and Dave hope to win",
                "Alice packed books", "Carol and Dave hope to win"),
            (_answer, "b3_hope_to_swim_ok", "Did Alice pack books", "Carol and Dave hope to swim",
                "Alice packed books", "Carol and Dave hope to swim"),
            (_answer, "b3_want_to_drive_ok", "Did Alice pack books", "Carol and Dave want to drive",
                "Alice packed books", "Carol and Dave want to drive"),
            (_answer, "b3_go_to_work_ok", "Did Alice hike", "Bob go to work", "Alice hiked", "Bob went to work"),
        ),
        # Cluster B.4: was_coord_np_pending VP vs NP
        _answer("b4_bake_cake_and_drink_tea_ok",
            "Did Alice bake a cake and drink tea in February 2026 compared to March 2026?",
            ("Alice baked a cake and drank tea in February 2026.", _FEB_2026),
            ("Alice baked a cake and drank tea in March 2026.", _MAR_2026)),
        *_two_month_actions("February 2026", _FEB_2026, "March 2026", _MAR_2026,
            (_abstain, "b4_tie_and_watch_np_trap", "Did Alice hike", "buy a tie and watch",
                "Alice hiked", "Alice bought a tie and watched TV"),
            (_abstain, "b4_red_tie_blue_watch_np_trap", "Did Alice hike", "buy a red tie and blue watch",
                "Alice hiked", "Alice bought a red tie and watched TV"),
            (_answer, "b4_apple_pie_cherry_pie_np_ok", "Did Alice hike", "bake an apple pie and cherry pie",
                "Alice hiked", "Alice baked an apple pie and cherry pie"),
            (_abstain, "b4_tulips_and_roses_np_trap", "Did Alice hike", "plant tulips and roses",
                "Alice hiked", "Alice planted tulips"),
        ),
        # Cluster B.5: multiword_proper separator reset
        _answer("b5_june_slash_july_ok",
            "Did June / July attend the summit in March 2026?",
            ("June attended the summit in March 2026.", _MAR_2026),
            ("July attended the summit in March 2026.", _MAR_2026)),
        _answer("b5_alice_amp_bob_ok",
            "Did Alice & Bob attend the summit in March 2026?",
            ("Alice attended the summit in March 2026.", _MAR_2026),
            ("Bob attended the summit in March 2026.", _MAR_2026)),
        # Cluster C.1: open-class causatives & perception
        *_two_month_actions("September 2025", _SEP_2025, "October 2025", _OCT_2025,
            (_abstain, "c1_go_for_jump_saw_friend_trap", "Did Bob hike", "go for a jump",
                "Bob hiked", "Bob saw a friend jump"),
            (_abstain, "c1_take_stroll_watched_neighbor_trap", "Did Bob hike", "take a stroll",
                "Bob hiked", "Bob watched a neighbor stroll"),
            (_abstain, "c1_take_nap_had_baby_trap", "Did Bob hike", "take a nap",
                "Bob hiked", "Bob had the baby nap"),
            (_abstain, "c1_take_walk_watched_friend_trap", "Did Bob hike", "take a walk",
                "Bob hiked", "Bob watched a friend walk"),
            (_abstain, "c1_saw_tom_jump_trap", "Did Bob hike", "go for a jump", "Bob hiked", "Bob saw Tom jump"),
            (_abstain, "c1_watched_her_stroll_trap", "Did Bob hike", "take a stroll",
                "Bob hiked", "Bob watched her stroll"),
            (_answer, "c1_go_for_jump_ok", "Did Bob hike", "go for a jump", "Bob hiked", "Bob went for a jump"),
            (_answer, "c1_take_long_stroll_ok", "Did Bob hike", "take a stroll",
                "Bob hiked", "Bob took a long stroll"),
            (_answer, "c1_made_birthday_cake_ok", "Did Bob hike", "make a birthday cake",
                "Bob hiked", "Bob made a birthday cake"),
        ),
        # Cluster C.2: p1 == "s" pre-nominal modifier guard
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "c2_bobs_left_hand_trap", "Did Bob hike", "go to the left",
                "Bob hiked", "Bob's left hand hurt"),
            (_abstain, "c2_alices_left_arm_trap", "Did Alice hike", "go to the left",
                "Alice hiked", "Alice's left arm ached"),
        ),
        # Cluster C.3: Pattern 2 multi-word temporal phrase lookback
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "c3_more_than_two_weeks_ago_trap", "Did Alice hike", "go to the left",
                "Alice hiked", "Alice saw more than two weeks ago a neighbor left"),
            (_abstain, "c3_little_over_three_days_ago_trap", "Did Alice hike", "go to the left",
                "Alice hiked", "Alice heard a little over three days ago a guest left"),
        ),
        # Cluster C.4: Cye / Vye stems
        *_two_month_actions("September 2025", _SEP_2025, "October 2025", _OCT_2025,
            (_answer, "c4_dyed_dyeing_ok", "Did Alice hike", "eat a brownie as she dyed fabric",
                "Alice hiked", "Alice ate brownies while dyeing fabric"),
            (_answer, "c4_she_dyed_fabric_ok", "Did Alice hike", "she dyed fabric",
                "Alice hiked", "Alice was dyeing fabric"),
            (_answer, "c4_eyed_eyeing_ok", "Did Alice hike", "eye the cake",
                "Alice hiked", "Alice was eyeing the cake"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r14", cases)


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

    cases: list[_CalendarCase] = [
        # Cluster A.1: unconditional comparative per-side binding
        _abstain("a1_colleague_vs_director_wrote_trap",
            "Did Nora's colleague speak better in January 2026 than the director wrote?",
            ("Nora's colleague spoke for an hour in January 2026.", _JAN_2026),
            ("The director spoke for two hours in January 2026.", _JAN_2026)),
        _answer("a1_colleague_vs_director_wrote_ok",
            "Did Nora's colleague speak better in January 2026 than the director wrote?",
            ("Nora's colleague spoke for an hour in January 2026.", _JAN_2026),
            ("The director wrote for two hours in January 2026.", _JAN_2026)),
        _abstain("a1_zero_date_colleague_vs_director_trap",
            "Did Nora's colleague speak better than the director wrote?",
            ("Nora's colleague spoke for an hour.", _JAN_2026),
            ("The director spoke for two hours.", _JAN_2026)),
        _answer("a1_zero_date_colleague_vs_director_ok",
            "Did Nora's colleague speak better than the director wrote?",
            ("Nora's colleague spoke for an hour.", _JAN_2026),
            ("The director wrote for two hours.", _JAN_2026)),
        _answer("a1_one_hit_comp_ok",
            "Did Alice sleep better in January 2026 than Bob?",
            ("Alice slept 9h and Bob slept 7h in January 2026.", _JAN_2026)),
        # Cluster A.2: quantifier "than" masking & open-class -er modifiers
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_abstain, "a2_quant_than_half_hour_trap", "Did Nora sleep more than half an hour", "July wrote",
                "Nora wrote for half an hour", "July slept for half an hour"),
            (_answer, "a2_quant_than_half_hour_ok", "Did Nora sleep more than half an hour", "July wrote",
                "Nora slept 45 minutes", "July wrote for 10 minutes"),
        ),
        _abstain("a2_better_than_friend_wrote_trap",
            "Did Nora sleep better than a friend wrote?",
            ("Nora slept 9h.", _JAN_2026),
            ("A friend sang.", _JAN_2026)),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "a2_louder_than_july_ok", "sing louder", "sang at 70 dB", "sang at 50 dB"),
            (_abstain, "a2_er_noun_brother_trap", "hug her brother better", "hugged her friend", "hugged her friend"),
            (_abstain, "a2_er_noun_letter_trap", "write a letter better", "wrote an email", "wrote an email"),
        ),
        _abstain("a2_copular_taller_trap",
            "Was Nora taller in January 2026 than July?",
            ("Nora ran in January 2026.", _JAN_2026),
            ("July ran in January 2026.", _JAN_2026)),
        # Cluster A.3: 5+-token det-NP subjects
        _answer("a3_5tok_det_np_manager_wrote_ok",
            "Did Nora sleep better in January 2026 than the senior backend engineering manager wrote?",
            ("Nora slept well in January 2026.", _JAN_2026),
            ("The senior backend engineering manager wrote notes in January 2026.", _JAN_2026)),
        _abstain("a3_5tok_det_np_manager_wrote_trap",
            "Did Nora sleep better in January 2026 than the senior backend engineering manager wrote?",
            ("Nora slept well in January 2026.", _JAN_2026),
            ("The senior backend engineering manager sang in January 2026.", _JAN_2026)),
        # Cluster A.4: multi-adverb modal "May"
        _abstain("a4_may_multi_adv_liked_trap",
            "May also really liked baking in March 2026?",
            ("Bob also really liked baking in March 2026.", _MAR_2026)),
        _abstain("a4_may_multi_adv_has_trap",
            "May probably still has a bike?",
            ("Bob probably still has a bike.", _MAR_2026)),
        # Cluster B.1: pure-adjective split & open-class VP verbs
        _answer("b1_decl_past_glazed_pottery_ok",
            "Did Alice sketched portraits in May 2025 and glazed pottery in June 2025?",
            ("Alice sketched portraits in May 2025.", _MAY_2025),
            ("Alice glazed pottery in June 2025.", _JUN_2025)),
        *(
            _answer(f'b1_coord_{label}_ok',
                f'Did Alice hike in May 2025 and {q_vp} in June 2025?',
                ("Alice hiked in May 2025.", _MAY_2025),
                (f'Alice {ev_vp} in June 2025.', _JUN_2025))
            for label, ev_vp, q_vp in (
                ("carry", "carried a bag", "carry a bag"),
                ("assemble", "assembled furniture", "assemble furniture"),
                ("arrive", "arrived home", "arrive home"),
                ("picnic", "picnicked in the park", "picnic in the park"),
                ("weed", "weeded the garden", "weed the garden"),
            )
        ),
        # Cluster B.2: main light verbs "have" / "do"
        *_two_month_actions("September 2025", _SEP_2025, "October 2025", _OCT_2025,
            (_answer, "b2_have_snack_ok", "Did Bob hike", "have a snack", "Bob hiked", "Bob had a snack"),
            (_answer, "b2_do_yoga_ok", "Did Bob hike", "do yoga", "Bob hiked", "Bob did yoga"),
            (_answer, "b2_det_team_had_snack_ok", "Did the team hike", "the team have a snack",
                "The team hiked", "The team had a snack"),
        ),
        _answer("b2_aux_had_already_left_ok",
            "Did Bob hike in September 2025 and had already left by October 2025?",
            ("Bob hiked in September 2025.", _SEP_2025),
            ("Bob had already left by October 2025.", _OCT_2025)),
        # Cluster B.3: shared bare objects, mixed transitivity, ground->grind, and then, 3-clause commas
        *_two_month_actions("May 2025", _MAY_2025, "June 2025", _JUN_2025,
            (_answer, "b3_shared_obj_dye_fabric_ok", "Did Alice buy fabric", "dye fabric",
                "Alice bought fabric", "Alice dyed cotton fabric"),
            (_answer, "b3_shared_obj_roast_coffee_ok", "Did Alice brew coffee", "roast coffee",
                "Alice brewed coffee", "Alice roasted coffee"),
        ),
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "b3_shared_obj_slice_bread_ok", "Did Alice bake bread", "slice bread",
                "Alice baked bread", "Alice sliced bread"),
            (_abstain, "b3_shared_obj_slice_bread_noun_trap", "Did Alice bake bread", "slice bread",
                "Alice baked bread", "Alice bought sliced bread"),
        ),
        _answer("b3_same_clause_roast_and_grind_coffee_ok",
            "Did Alice roast coffee and grind coffee in January 2026 compared to February 2026?",
            ("Alice roasted coffee and ground coffee in January 2026.", _JAN_2026),
            ("Alice roasted coffee and ground coffee in February 2026.", _FEB_2026)),
        *_two_month_actions("May 2025", _MAY_2025, "June 2025", _JUN_2025,
            (_answer, "b3_intrans_after_obj_kayak_ok", "Did Alice read a book", "kayak",
                "Alice read a book", "Alice was kayaking"),
            (_abstain, "b3_intrans_after_obj_kayak_noun_trap", "Did Alice read a book", "kayak",
                "Alice read a book", "Alice bought a kayak"),
        ),
        _abstain("b3_apple_orange_juice_np_trap",
            "Did Alice buy apple juice in March 2026 and orange juice in April 2026?",
            ("Alice bought apple juice in March 2026.", _MAR_2026),
            ("Alice drank orange juice in April 2026.", _APR_2026)),
        _answer("b3_and_then_carve_wood_ok",
            "Did Alice brew coffee in January 2026 and then carve wood in February 2026?",
            ("Alice brewed coffee in January 2026.", _JAN_2026),
            ("Alice carved wood in February 2026.", _FEB_2026)),
        _answer("b3_3clause_comma_vp_list_ok",
            "Did Alice hike in January 2026, weave baskets in February 2026, and carve wood in March 2026?",
            ("Alice hiked in January 2026.", _JAN_2026),
            ("Alice wove baskets in February 2026.", _FEB_2026),
            ("Alice carved wood in March 2026.", _MAR_2026)),
        # Cluster B.4: inf_prefer_to_run_trap & control-verb to <inf>
        _abstain("b4_carol_dave_prefer_to_run_trap",
            "Did Carol and Dave prefer to run in March 2026 compared to April 2026?",
            ("Carol and Dave went on a run in March 2026.", _MAR_2026),
            ("Carol and Dave went on a run in April 2026.", _APR_2026)),
        _abstain("b4_carol_prefer_going_on_run_trap",
            "Did Carol prefer to run in March 2026 compared to April 2026?",
            ("Carol preferred going on a run in March 2026.", _MAR_2026),
            ("Carol preferred going on a run in April 2026.", _APR_2026)),
        _abstain("b4_carol_hope_for_run_trap",
            "Did Carol hope to run in March 2026 compared to April 2026?",
            ("Carol hoped for a run in March 2026.", _MAR_2026),
            ("Carol hoped for a run in April 2026.", _APR_2026)),
        _answer("b4_carol_dave_prefer_to_run_ok",
            "Did Carol and Dave prefer to run in March 2026 compared to April 2026?",
            ("Carol and Dave prefer to run in March 2026.", _MAR_2026),
            ("Carol and Dave prefer to run in April 2026.", _APR_2026)),
        # Cluster B.5: Choice 1 place_contrast_alt (unseen cities & hardened person_role_veto)
        *(
            _answer(f'b5_unseen_city_{city.lower()}_ok',
                f'Did Nora drive to Portland in March 2026 instead of {city} in April 2026?',
                ("Nora drove to Portland in March 2026.", _MAR_2026),
                (f'Nora drove to {city} in April 2026.', _APR_2026))
            for city in ("Eugene", "Pierre", "Troy", "Franklin")
        ),
        *(
            _abstain(f'b5_person_role_veto_{person.lower()}_trap',
                f'Did Alice fly to Paris in March 2026 instead of {person} in April 2026?',
                ("Alice flew to Paris in March 2026.", _MAR_2026),
                (f'Alice flew to Berlin and thanked {person} in April 2026.', _APR_2026))
            for person in ("Soren", "Zuri", "Aiko")
        ),
        # Cluster C.1: open-class causative/perception bare infinitives & light-verb adverb safety
        *_two_month_actions("September 2025", _SEP_2025, "October 2025", _OCT_2025,
            (_abstain, "c1_buzz_inanimate_causative_trap", "Did Omar hike", "make a buzz",
                "Omar hiked", "Omar heard the drone buzz loudly"),
            (_abstain, "c1_hum_inanimate_causative_trap", "Did Omar hike", "make a hum",
                "Omar hiked", "Omar heard the engine hum softly"),
            (_abstain, "c1_rumble_inanimate_causative_trap", "Did Omar hike", "hear a rumble",
                "Omar hiked", "Omar heard the thunder rumble loudly"),
            (_abstain, "c1_hiss_inanimate_causative_trap", "Did Omar hike", "hear a hiss",
                "Omar hiked", "Omar heard the snake hiss loudly"),
            (_answer, "c1_light_verb_adverb_cake_ok", "Did Bob hike", "make a birthday cake",
                "Bob hiked", "Bob made a birthday cake quickly"),
            (_answer, "c1_light_verb_adverb_break_ok", "Did Bob hike", "have a coffee break",
                "Bob hiked", "Bob had a coffee break early"),
            (_answer, "c1_light_verb_adverb_walk_ok", "Did Bob hike", "take a walk",
                "Bob hiked", "Bob took a long walk yesterday"),
        ),
        # Cluster C.2 & C.3: open-class _poss_is_np_head, hyphenated left-handed, open_prep_light p1=='s'
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "c2_carol_run_counts_ok", "Did Carol hike", "go for a run",
                "Carol hiked", "Carol's run counts"),
            (_answer, "c2_carol_run_ends_ok", "Did Carol hike", "go for a run",
                "Carol hiked", "Carol's run ends"),
            (_answer, "c2_bob_watch_chimes_ok", "Did Bob hike", "have a watch",
                "Bob hiked", "Bob's watch chimes loudly"),
            (_abstain, "c2_bob_left_handed_trap", "Did Bob hike", "go to the left",
                "Bob hiked", "Bob's left-handed throw won"),
            (_abstain, "c3_bob_right_knee_trap", "Did Bob hike", "go to the right",
                "Bob hiked", "Bob's right knee hurt"),
            (_abstain, "c3_bob_jump_shot_trap", "Did Bob hike", "go for a jump",
                "Bob hiked", "Bob's jump shot missed"),
            (_abstain, "c3_bob_jump_shots_trap", "Did Bob hike", "go for a jump",
                "Bob hiked", "Bob's jump shots missed"),
            (_abstain, "c3_bob_sprint_training_trap", "Did Bob hike", "go for a sprint",
                "Bob hiked", "Bob's sprint training ended"),
            (_answer, "c3_bob_sprint_counts_ok", "Did Bob hike", "go for a sprint",
                "Bob hiked", "Bob's sprint counts"),
        ),
        # Cluster C.4 & C.5: hoe/hoed & Check 2 irregular-past parity
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "c4_coord_hoed_garden_ok", "Did Alice hike", "hoe the garden",
                "Alice hiked", "Alice hoed the garden"),
            (_answer, "c5_check2_wept_knelt_ok", "Did Alice weep", "kneel", "Alice wept", "Alice knelt"),
            (_answer, "c5_check2_decl_wept_knelt_ok", "Alice wept", "knelt", "Alice wept", "Alice knelt"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r15", cases)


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

    cases: list[_CalendarCase] = [
        # Group 1.1: possessive & non-possessive pre-nominal compound-noun modifiers
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "g1_1_track_sprint_coach_trap", "Did Bob hike", "go for a sprint",
                "Bob hiked", "Bob's track sprint coach quit"),
            (_abstain, "g1_1_track_swim_coach_trap", "Did Bob hike", "go for a swim",
                "Bob hiked", "Bob's track swim coach quit"),
            (_abstain, "g1_1_hurt_right_knee_trap", "Did Bob hike", "go to the right",
                "Bob hiked", "Bob hurt his right knee"),
            (_abstain, "g1_1_met_swim_coach_trap", "Did Bob hike", "go for a swim",
                "Bob hiked", "Bob met the swim coach"),
            (_abstain, "g1_1_met_sprint_coach_trap", "Did Bob hike", "go for a sprint",
                "Bob hiked", "Bob met the sprint coach"),
            (_abstain, "g1_1_joined_walk_group_trap", "Did Bob hike", "take a walk",
                "Bob hiked", "Bob joined a walk group"),
            (_abstain, "g1_1_saw_jump_shot_trap", "Did Bob hike", "go for a jump",
                "Bob hiked", "Bob saw a jump shot"),
            (_answer, "g1_1_took_long_walk_ok", "Did Bob hike", "take a walk",
                "Bob hiked", "Bob took a long walk yesterday"),
        ),
        # Group 1.2: _poss_is_np_head plural compound traps before PP/adv/rel-clause & nxt2_pos
        *_two_month_actions("September 2025", _SEP_2025, "October 2025", _OCT_2025,
            (_abstain, "g1_2_sprint_trials_at_track_failed_trap", "Did Alice hike", "go for a sprint",
                "Alice hiked", "Alice's sprint trials at the track failed"),
            (_abstain, "g1_2_sprint_trials_really_helped_trap", "Did Alice hike", "go for a sprint",
                "Alice hiked", "Alice's sprint trials really helped"),
            (_abstain, "g1_2_sprint_trials_rel_clause_failed_trap", "Did Alice hike", "go for a sprint",
                "Alice hiked", "Alice's sprint trials, which lasted an hour, failed"),
        ),
        _abstain("g1_2_jump_drills_in_oct_failed_trap",
            "Did Bob hike in September 2025 and go for a jump in October 2025?",
            ("Bob hiked in September 2025.", _SEP_2025),
            ("Bob's jump drills in October 2025 failed.", _OCT_2025)),
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "g1_2_carol_jog_lasts_long_ok", "Did Carol hike", "go for a jog",
                "Carol hiked", "Carol's jog lasts long"),
            (_answer, "g1_2_carol_jog_lasts_forever_ok", "Did Carol hike", "go for a jog",
                "Carol hiked", "Carol's jog lasts forever"),
            (_answer, "g1_2_carol_jog_lasts_all_morning_ok", "Did Carol hike", "go for a jog",
                "Carol hiked", "Carol's jog lasts all morning"),
        ),
        # Group 1.3: open_prep_light_np_heads -ed/-ing/finite parity & 2+-mod det-compound NPs
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "g1_3_bobs_friend_jumped_trap", "Did Bob hike", "go for a jump",
                "Bob hiked", "Bob's friend jumped"),
            (_abstain, "g1_3_omars_drone_buzzed_trap", "Did Omar hike", "make a buzz",
                "Omar hiked", "Omar's drone buzzed loudly"),
            (_abstain, "g1_3_omars_drone_buzzes_trap", "Did Omar hike", "make a buzz",
                "Omar hiked", "Omar's drone buzzes loudly"),
            (_answer, "g1_3_quick_coffee_break_early_ok", "Did Bob hike", "take a break",
                "Bob hiked", "Bob had a quick coffee break early"),
            (_answer, "g1_3_nice_morning_swim_early_ok", "Did Bob hike", "go for a swim",
                "Bob hiked", "Bob had a nice morning swim early"),
        ),
        # Group 1.4: causative/perception PP complements & compound-noun modifiers
        *_two_month_actions("September 2025", _SEP_2025, "October 2025", _OCT_2025,
            (_abstain, "g1_4_drone_buzz_at_noon_trap", "Did Omar hike", "make a buzz",
                "Omar hiked", "Omar heard the drone buzz at noon"),
            (_abstain, "g1_4_cargo_drone_buzz_loudly_trap", "Did Omar hike", "make a buzz",
                "Omar hiked", "Omar heard the cargo drone buzz loudly"),
        ),
        # Group 2.1: Branch 1 ambiguous_coord_verb parity
        *_two_month_actions("May 2025", _MAY_2025, "June 2025", _JUN_2025,
            (_abstain, "g2_1_branch1_sink_trap", "Did Alice read a book", "sink",
                "Alice read a book", "Alice bought a sink"),
            (_abstain, "g2_1_branch1_ring_trap", "Did Alice read a book", "ring",
                "Alice read a book", "Alice bought a ring"),
            (_abstain, "g2_1_branch1_schedule_trap", "Did Alice read a book", "schedule",
                "Alice read a book", "Alice printed a schedule"),
        ),
        # Group 2.2: ambiguous_coord_verb noun fallback traps
        *_two_month_actions("May 2025", _MAY_2025, "June 2025", _JUN_2025,
            (_abstain, "g2_2_buy_fabric_dye_noun_trap", "Did Alice buy fabric", "dye fabric",
                "Alice bought fabric", "Alice bought dye and fabric"),
            (_abstain, "g2_2_slice_fresh_bread_trap", "Did Alice bake bread", "slice fresh bread",
                "Alice baked bread", "Alice bought sliced fresh bread"),
            (_abstain, "g2_2_buy_book_buy_kayak_trap", "Did Alice buy a book", "kayak",
                "Alice bought a book", "Alice bought a kayak"),
            (_abstain, "g2_2_hike_lake_buy_kayak_trap", "Did Alice hike to the lake", "kayak",
                "Alice hiked to the lake", "Alice bought a kayak"),
            (_answer, "g2_2_buy_coffee_and_tea_ok", "Did Alice buy coffee", "tea",
                "Alice bought coffee", "Alice bought tea"),
        ),
        # Group 2.3: -ic -> -icked & -oe stems
        _answer("g2_3_mimic_birds_ok",
            "Did Liam jog in May 2025 and mimic birds in June 2025?",
            ("Liam jogged in May 2025.", _MAY_2025),
            ("Liam mimicked birds in June 2025.", _JUN_2025)),
        *_two_month_actions("March 2026", _MAR_2026, "April 2026", _APR_2026,
            (_answer, "g2_3_canoed_ok", "Did Alice hike", "canoe down the river",
                "Alice hiked", "Alice canoed down the river"),
            (_answer, "g2_3_tiptoed_ok", "Did Bob hike", "tiptoe across the hallway",
                "Bob hiked", "Bob tiptoed across the hallway"),
        ),
        # Group 3.1: 5+-token possessive comparative subjects
        _abstain("g3_1_poss_5tok_mgr_trap",
            "Did Nora sleep better in January 2026 than Bob's senior backend engineering manager wrote?",
            ("Nora slept well in January 2026.", _JAN_2026),
            ("Bob's senior backend engineering manager sang in January 2026.", _JAN_2026)),
        _answer("g3_1_poss_5tok_mgr_ok",
            "Did Nora sleep better in January 2026 than Bob's senior backend engineering manager wrote?",
            ("Nora slept well in January 2026.", _JAN_2026),
            ("Bob's senior backend engineering manager wrote notes in January 2026.", _JAN_2026)),
        # Group 3.2: bare -er direct objects vs comparative adverbs & stopword verbs
        _abstain("g3_2_er_soccer_trap",
            "Did Nora play soccer in January 2026 louder than July?",
            ("Nora played chess louder in January 2026.", _JAN_2026),
            ("July played chess louder in January 2026.", _JAN_2026)),
        _abstain("g3_2_er_water_trap",
            "Did Nora deliver water in January 2026 quicker than July?",
            ("Nora delivered milk quicker in January 2026.", _JAN_2026),
            ("July delivered milk quicker in January 2026.", _JAN_2026)),
        _abstain("g3_2_er_timber_trap",
            "Did Nora chop timber in January 2026 louder than July?",
            ("Nora chopped wood louder in January 2026.", _JAN_2026),
            ("July chopped wood louder in January 2026.", _JAN_2026)),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "g3_2_er_dinner_trap",
             "cook dinner at home quicker", "cooked lunch at home in 10 minutes", "cooked lunch at home in 20 minutes"),
            (_answer, "g3_2_er_dinner_ok",
             "cook dinner at home quicker",
             "cooked dinner at home in 10 minutes",
             "cooked dinner at home in 20 minutes"),
            (_answer, "g3_2_type_quicker_ok", "type quicker", "typed quicker", "typed slowly"),
            (_answer, "g3_2_type_faster_ok", "type faster", "typed at 90 wpm", "typed at 60 wpm"),
            (_answer, "g3_2_use_python_faster_ok",
             "use Python faster", "used Python in 10 minutes", "used Python in 20 minutes"),
            (_abstain, "g3_2_use_python_faster_plain_df0_trap", "use Python faster", "used Python", "used Python"),
        ),
    ]

    # Group 3.3 E2E: present-state wh-copula questions with coordinated/multi-word proper subjects
    # must NOT route to TimeWindow('today'), so 3-day-old evidence still passes.
    now_dt = datetime.now(UTC)
    d_3d = now_dt - timedelta(days=3)
    for label_q, q_text in (
        ("g3_3_e2e_alice_bob_excited", "Why are Alice and Bob excited today?"),
        ("g3_3_e2e_mary_jones_excited", "Why is Mary Jones excited today?"),
    ):
        cases.append(_answer(label_q, q_text,
            ("Alice and Bob got promoted and Mary Jones was super excited.", d_3d),
            distractors=(("Today I bought groceries and walked the dog.", now_dt),)))

    _check_calendar_cases(backend, tmp_path, "r16", cases)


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
                seed_evidence(eng, t_lex, "u1", content, created_at=d_mar26)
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

    cases: list[_CalendarCase] = [
        # Domain 1: -o / -oe morphology E2E
        _answer("d1_dominoes_ok",
            "Did Alice play dominoes in May 2025?",
            ("Alice played domino in May 2025.", _MAY_2025)),
        _answer("d1_volcanoes_ok",
            "Did Bob sketch volcanoes in May 2025?",
            ("Bob sketched a volcano in May 2025.", _MAY_2025)),
        _answer("d1_vetoed_ok",
            "Did Carol veto the plan in May 2025?",
            ("Carol vetoed the plan in May 2025.", _MAY_2025)),
        # Domain 2 (Group 1): _poss_is_np_head, _has_downstream_matrix_verb, _is_plural_noun_not_3sg_verb
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "d2_carol_counts_laps_ok", "Did Carol hike", "go for a run",
                "Carol hiked", "Carol's run counts laps"),
            (_answer, "d2_bob_tracks_steps_ok", "Did Bob hike", "have a watch",
                "Bob hiked", "Bob's watch tracks steps"),
            (_answer, "d2_alice_wins_awards_ok", "Did Alice hike", "make a speech",
                "Alice hiked", "Alice's speech wins awards"),
            (_answer, "d2_carol_takes_effort_ok", "Did Carol hike", "go for a jog",
                "Carol hiked", "Carol's jog takes effort"),
            (_abstain, "d2_maya_drills_rc_trap", "Did Maya hike", "drill",
                "Maya hiked", "Maya's practice drills, which lasted two hours, failed"),
            (_abstain, "d2_alice_trials_rc_trap", "Did Alice hike", "trial",
                "Alice hiked", "Alice's sprint trials, which lasted an hour, failed"),
            (_abstain, "d2_maya_sprints_paid_trap", "Did Maya hike", "go for a sprint",
                "Maya hiked", "Maya's relay sprints really paid off"),
            (_abstain, "d2_maya_jumps_stadium_trap", "Did Maya hike", "go for a jump",
                "Maya hiked", "Maya's vault jumps at the stadium impressed everyone"),
        ),
        _abstain("d2_long_pp_sprint_races_trap",
            "Did Bob hike in January 2026 and go for a sprint in February 2026?",
            ("Bob hiked in January 2026.", _JAN_2026),
            ("Bob's sprint races on the brand new indoor blue rubber track in February 2026 were fast.", _FEB_2026)),
        # Domain 2 (Group 1): comma RC fall-through, PP-embedded subject, prenominal PP, directional "past"
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "d2_comma_rc_sister_trap", "Did Alice hike", "go for a jump",
                "Alice hiked", "Alice's sister, who lives nearby, jumped"),
            (_abstain, "d2_comma_rc_friend_trap", "Did Bob hike", "go for a jump",
                "Bob hiked", "Bob's close friend, who trained all week, jumped"),
            (_abstain, "d2_comma_rc_drone_trap", "Did Omar hike", "make a buzz",
                "Omar hiked", "Omar's drone, which arrived yesterday, buzzed loudly"),
            (_abstain, "d2_pp_friend_of_bob_trap", "Did Bob hike", "go for a jump",
                "Bob hiked", "A friend of Bob jumped"),
            (_abstain, "d2_pp_man_beside_bob_trap", "Did Bob hike", "go for a jump",
                "Bob hiked", "The man beside Bob jumped"),
            (_abstain, "d2_talked_to_swim_coaches_trap", "Did Bob hike", "go for a swim",
                "Bob hiked", "Bob talked to the swim coaches"),
            (_abstain, "d2_trained_with_swim_coaches_trap", "Did Bob hike", "go for a swim",
                "Bob hiked", "Bob trained with swim coaches"),
            (_abstain, "d2_talked_to_mayas_swim_coaches_trap", "Did Bob hike", "go for a swim",
                "Bob hiked", "Bob talked to Maya's swim coaches"),
        ),
        _abstain("d2_rumble_past_trap",
            "Did Tariq hike in September 2025 and hear a rumble in October 2025?",
            ("Tariq hiked in September 2025.", _SEP_2025),
            ("Tariq watched the freight train rumble past in October 2025.", _OCT_2025)),
        _answer("d2_run_past_park_ok",
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            ("Bob hiked in January 2026.", _JAN_2026),
            ("Bob's run past the park was fast in February 2026.", _FEB_2026)),
        # Domain 3 (Group 2): ambiguous_coord_verb bare/det objects, preverbal adv, -ed/invariant/-s objects
        *_two_month_actions("May 2025", _MAY_2025, "June 2025", _JUN_2025,
            (_abstain, "d3_chop_fresh_herbs_trap", "Did Alice buy flour", "chop fresh herbs",
                "Alice bought flour", "Alice bought finely chopped herbs"),
            (_abstain, "d3_tape_trim_trap", "Did Alice paint a wall", "tape trim",
                "Alice painted a wall", "Alice bought tape and trim"),
            (_abstain, "d3_dye_fabric_trap", "Did Alice buy a book", "dye fabric",
                "Alice bought a book", "Alice bought dye and fabric"),
            (_abstain, "d3_slice_the_bread_trap", "Did Alice bake bread", "slice the bread",
                "Alice baked bread", "Alice bought a slice and the bread"),
            (_answer, "d3_slice_the_bread_ok", "Did Alice bake bread", "slice the bread",
                "Alice baked bread", "Alice sliced the bread"),
            (_abstain, "d3_quickly_kayak_trap", "Did Alice buy coffee", "quickly kayak",
                "Alice bought coffee", "Alice quickly bought a kayak"),
            (_abstain, "d3_quickly_schedule_trap", "Did Alice read a book", "quickly schedule",
                "Alice read a book", "Alice quickly printed a schedule"),
            (_abstain, "d3_new_kayak_trap", "Did Alice buy coffee", "kayak",
                "Alice bought coffee", "Alice bought a new kayak"),
            (_abstain, "d3_two_kayaks_trap", "Did Alice buy coffee", "kayak",
                "Alice bought coffee", "Alice bought two kayaks"),
            (_abstain, "d3_blue_kayaks_trap", "Did Alice buy coffee", "kayak",
                "Alice bought coffee", "Alice bought blue kayaks"),
            (_answer, "d3_green_tea_ok", "Did Alice buy coffee", "tea",
                "Alice bought coffee", "Alice bought green tea"),
            (_answer, "d3_girl_read_recipe_ok", "Did the girl buy flour", "read the bread recipe",
                "The girl bought flour", "The girl read the bread recipe"),
        ),
        # Domain 3 (Group 3): comparative -er adjuncts, capitalized object, core_clause_preds
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "d3_sing_louder_water_trap",
             "sing louder and deliver water", "sang louder and delivered milk", "sang louder and delivered milk"),
            (_abstain, "d3_hike_quicker_water_trap",
             "hike quicker carrying water", "hiked quicker carrying books", "hiked quicker carrying books"),
            (_abstain, "d3_run_quicker_dinner_trap",
             "run quicker after eating dinner", "ran quicker after eating lunch", "ran quicker after eating lunch"),
            (_abstain, "d3_sprint_quicker_water_trap",
             "sprint quicker to deliver water", "sprinted quicker to deliver mail", "sprinted quicker to deliver mail"),
            (_abstain, "d3_use_python_java_trap", "use Python faster", "used Python faster", "used Java faster"),
            (_answer, "d3_sing_water_ok",
             "sing louder and deliver water", "sang at 70 dB and delivered water", "sang at 60 dB and delivered water"),
            (_answer, "d3_hike_water_ok",
             "hike quicker carrying water", "hiked at 4 mph carrying water", "hiked at 3 mph carrying water"),
            (_answer, "d3_run_dinner_ok",
             "run quicker after eating dinner",
             "ran in 20 min after eating dinner",
             "ran in 25 min after eating dinner"),
            (_answer, "d3_sprint_water_ok",
             "sprint quicker to deliver water",
             "sprinted in 5 min to deliver water",
             "sprinted in 7 min to deliver water"),
        ),
    ]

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
        cases.append(_answer(label_q, q_text,
            (doc_q, d_3d),
            distractors=(("Today I bought groceries and walked the dog.", now_dt),)))

    _check_calendar_cases(backend, tmp_path, "r17", cases)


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

    cases: list[_CalendarCase] = [
        # Group A.1: _has_downstream_matrix_verb bare-object -ed after plural head / RC
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "a1_drills_rc_improved_coord_trap", "Did Maya hike", "drill",
                "Maya hiked", "Maya's practice drills, which lasted two hours, improved coordination"),
            (_abstain, "a1_drills_rc_improved_coord_light_trap", "Did Maya hike", "go for a drill",
                "Maya hiked", "Maya's practice drills, which lasted two hours, improved coordination"),
            (_abstain, "a1_vault_jumps_impressed_judges_trap", "Did Maya hike", "go for a jump",
                "Maya hiked", "Maya's vault jumps impressed judges"),
        ),
        _abstain("a1_piano_practices_bored_bob_trap",
            "Did Elena hike in July 2026 and go to a practice in August 2026?",
            ("Elena hiked in July 2026.", _JUL_2026),
            ("Elena's piano practices bored Bob in August 2026.", _AUG_2026)),
        _answer("a1_carol_run_counts_missed_laps_ok",
            "Did Carol hike in January 2026 and go for a run in February 2026?",
            ("Carol hiked in January 2026.", _JAN_2026),
            ("Carol's run counts missed laps in February 2026.", _FEB_2026)),
        # Group A.2: <prep> <det> [<adv>] <adj-ed> <noun> inside PP
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "a2_bob_sprint_counts_newly_paved_ok", "Did Bob hike", "go for a sprint",
                "Bob hiked", "Bob's sprint counts on the newly paved track"),
            (_answer, "a2_carol_run_counts_laps_newly_paved_ok", "Did Carol hike", "go for a run",
                "Carol hiked", "Carol's run counts laps on the newly paved track"),
        ),
        # Group A.3: non-RC comma parentheticals
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "a3_maya_drills_unfortunately_failed_trap", "Did Maya hike", "drill",
                "Maya hiked", "Maya's practice drills, unfortunately, failed"),
            (_abstain, "a3_maya_drills_in_fact_failed_trap", "Did Maya hike", "drill",
                "Maya hiked", "Maya's practice drills, in fact, failed"),
            (_abstain, "a3_bob_drills_for_some_reason_failed_trap", "Did Bob hike", "drill",
                "Bob hiked", "Bob's sprint drills, for some reason, failed"),
        ),
        # Group A.4: base/plural present-tense matrix verbs
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "a4_sam_design_plans_save_time_trap", "Did Sam hike", "plan",
                "Sam hiked", "Sam's design plans save time"),
            (_abstain, "a4_dan_repair_bills_cost_money_trap", "Did Dan hike", "bill",
                "Dan hiked", "Dan's repair bills cost money"),
            (_abstain, "a4_maya_drills_last_two_hours_trap", "Did Maya hike", "drill",
                "Maya hiked", "Maya's practice drills last two hours"),
            (_abstain, "a4_maya_drills_require_focus_trap", "Did Maya hike", "drill",
                "Maya hiked", "Maya's practice drills require focus"),
        ),
        # Group A.5: homograph_det_np_heads plural -s matrix verb + bare inf perception
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "a5_elena_morning_runs_rc_ended_trap", "Did Elena hike", "go for a run",
                "Elena hiked", "Elena's morning runs, which covered ten miles, ended early"),
            (_abstain, "a5_bob_fast_runs_failed_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's fast runs failed"),
        ),
        _abstain("a5_bob_new_runs_track_were_fast_trap",
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            ("Bob hiked in January 2026.", _JAN_2026),
            ("Bob's new runs on the indoor track in February 2026 were fast.", _FEB_2026)),
        _abstain("a5_bob_long_rides_failed_trap",
            "Did Bob hike in January 2026 and go for a ride in February 2026?",
            ("Bob hiked in January 2026.", _JAN_2026),
            ("Bob's long rides at the park failed in February 2026.", _FEB_2026)),
        _abstain("a5_bob_fast_drives_were_fun_trap",
            "Did Bob hike in January 2026 and go for a drive in February 2026?",
            ("Bob hiked in January 2026.", _JAN_2026),
            ("Bob's fast drives on the track in February 2026 were fun.", _FEB_2026)),
        _answer("a5_elena_morning_run_ok",
            "Did Elena hike in January 2026 and go for a run in February 2026?",
            ("Elena hiked in January 2026.", _JAN_2026),
            ("Elena's morning run was fast in February 2026.", _FEB_2026)),
        *_two_month_actions("September 2025", _SEP_2025, "October 2025", _OCT_2025,
            (_abstain, "a5_leo_bell_swing_outside_trap", "Did Leo hike", "do a swing",
                "Leo hiked", "Leo watched the bronze bell swing outside"),
            (_answer, "a5_leo_did_swing_ok", "Did Leo hike", "do a swing", "Leo hiked", "Leo did a swing"),
        ),
        # Group A.6: perception-verb plural object traps vs reporting positive
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "a6_maya_watched_bobs_jumps_trap", "Did Maya hike", "jump",
                "Maya hiked", "Maya watched Bob's vault jumps"),
            (_abstain, "a6_maya_saw_vault_jumps_trap", "Did Maya hike", "jump",
                "Maya hiked", "Maya saw vault jumps"),
            (_answer, "a6_bob_said_watch_chimes_ok", "Did Maya's watch tick", "chime",
                "Maya's watch ticked", "Bob said Maya's watch chimes loudly"),
        ),
        # Group A.7: widened 8-step prenominal modifier scans
        _abstain("a7_4mod_kayak_trap",
            "Did Alice buy coffee in May 2025 and kayak in June 2025?",
            ("Alice bought coffee in May 2025.", _MAY_2025),
            ("Alice bought a brand new shiny red kayak in June 2025.", _JUN_2025)),
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "a7_4mod_swim_coaches_trap", "Did Bob hike", "go for a swim",
                "Bob hiked", "Bob talked to the brand new senior head swim coaches"),
            (_abstain, "a7_4mod_drills_trap", "Did Alice hike", "drill",
                "Alice hiked", "Alice bought four brand new shiny red drills"),
        ),
        # Group B.1 & B.2: RC internal commas & direct coordinated predicate_topics distinct subject
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "b1_rc_apples_pears_plums_trap", "Did Alice hike", "go for a jump",
                "Alice hiked", "Alice's sister, who bought apples, pears, and plums, jumped"),
            (_abstain, "b1_rc_boston_ma_trap", "Did Bob hike", "go for a jump",
                "Bob hiked", "Bob's close friend, who moved from Boston, MA, jumped"),
            (_answer, "b1_rc_same_subject_ok", "Did Alice hike", "go for a jump",
                "Alice hiked", "Alice, who bought apples, pears, and plums, jumped"),
        ),
        *_two_month_actions("January 2026", _JAN_2026, "March 2026", _MAR_2026,
            (_abstain, "b2_elena_mentor_skated_trap", "Did Elena hike", "skate",
                "Elena hiked", "Elena's mentor, who lives downtown, skated"),
            (_abstain, "b2_colleague_of_elena_skated_trap", "Did Elena hike", "skate",
                "Elena hiked", "A colleague of Elena skated"),
            (_abstain, "b2_runner_behind_omar_sprinted_trap", "Did Omar hike", "sprint",
                "Omar hiked", "The runner behind Omar sprinted"),
            (_answer, "b2_elena_and_bob_skated_ok", "Did Elena hike", "skate",
                "Elena hiked", "Elena and Bob skated"),
        ),
        # Group C.1: ALL determiner-headed Clause 1 objects trigger ambiguous_coord_verb
        *_two_month_actions("May 2025", _MAY_2025, "June 2025", _JUN_2025,
            (_abstain, "c1_chop_the_herbs_trap", "Did Alice buy flour", "chop the fresh herbs",
                "Alice bought flour", "Alice bought the chopped fresh herbs"),
            (_answer, "c1_chop_the_herbs_ok", "Did Alice buy flour", "chop the fresh herbs",
                "Alice bought flour", "Alice chopped the fresh herbs"),
            (_abstain, "c1_stamp_the_envelope_trap", "Did Alice buy a book", "stamp the envelope",
                "Alice bought a book", "Alice bought a stamp and the envelope"),
            (_answer, "c1_stamp_the_envelope_ok", "Did Alice buy a book", "stamp the envelope",
                "Alice bought a book", "Alice stamped the envelope"),
            (_abstain, "c1_paint_the_fence_trap", "Did Alice buy a brush", "paint the fence",
                "Alice bought a brush", "Alice bought paint and the fence"),
            (_answer, "c1_paint_the_fence_ok", "Did Alice buy a brush", "paint the fence",
                "Alice bought a brush", "Alice painted the fence"),
            (_abstain, "c1_whisk_the_dough_trap", "Did Elena bake cookies", "whisk the dough",
                "Elena baked cookies", "Elena bought a whisk and the dough"),
            (_answer, "c1_whisk_the_dough_ok", "Did Elena bake cookies", "whisk the dough",
                "Elena baked cookies", "Elena whisked the dough"),
        ),
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "c1_slice_the_bread_unshared_trap", "Did Alice bake a cake", "slice the bread",
                "Alice baked a cake", "Alice bought a slice and the bread"),
            (_answer, "c1_slice_the_bread_unshared_ok", "Did Alice bake a cake", "slice the bread",
                "Alice baked a cake", "Alice sliced the bread"),
        ),
        # Group C.2: comparative -er modified adjuncts, PP-separated and, declarative plural-subject verbs
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "c2_swifter_carrying_cold_water_trap",
             "hike swifter carrying cold water", "hiked swifter carrying milk", "hiked swifter carrying milk"),
            (_abstain, "c2_brisker_while_carrying_cold_water_trap",
             "hike brisker while carrying cold water",
             "hiked brisker while carrying milk",
             "hiked brisker while carrying milk"),
            (_abstain, "c2_neater_after_eating_hot_dinner_trap",
             "run neater after eating hot dinner", "ran neater after eating lunch", "ran neater after eating lunch"),
            (_abstain, "c2_swifter_to_deliver_cold_water_trap",
             "sprint swifter to deliver cold water",
             "sprinted swifter to deliver mail",
             "sprinted swifter to deliver mail"),
            (_abstain, "c2_neater_on_stage_buy_primer_trap",
             "paint neater on stage and buy primer",
             "painted neater on stage and bought varnish",
             "painted neater on stage and bought varnish"),
        ),
        _abstain("c2_nora_and_bob_use_python_trap",
            "Nora and Bob use Python faster in January 2026 than July.",
            ("Nora and Bob used Java faster in January 2026.", _JAN_2026),
            ("July used Java faster in January 2026.", _JAN_2026)),
        _answer("c2_nora_and_bob_use_python_ok",
            "Nora and Bob use Python faster in January 2026 than July.",
            ("Nora and Bob used Python faster in January 2026.", _JAN_2026),
            ("July used Python slower in January 2026.", _JAN_2026)),
    ]

    # Group C.3 E2E: kind of feeling -> no 'today' window; wasn't getting anxious -> 'today' window
    now_dt = datetime.now(UTC)
    d_3d = now_dt - timedelta(days=3)
    cases.extend([
        _answer("c3_e2e_kind_of_feeling_ok",
            "Why is Mary Jones kind of feeling excited today?",
            ("Mary Jones got promoted and was super excited.", d_3d),
            distractors=(("Today I bought groceries and walked the dog.", now_dt),)),
        _abstain("c3_e2e_wasnt_anxious_today_trap",
            "Why wasn't Leo getting anxious today?",
            ("Leo got promoted and was super anxious.", d_3d),
            ("Today I bought groceries and walked the dog.", now_dt)),
        _answer("c3_e2e_wasnt_anxious_today_ok",
            "Why wasn't Leo getting anxious today?",
            ("Leo wasn't getting anxious when the meeting ended.", now_dt)),
    ])

    _check_calendar_cases(backend, tmp_path, "r18", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r19_3backend_dual_tz_clusters_123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 19 3-backend x Dual-TZ regression matrix across Clusters 1, 2, and 3."""

    cases: list[_CalendarCase] = [
        # Cluster 1.1: 3sg verb + 2-word bare NN / missed laps / simple PP (Iter-18 regressions + positives)
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "c1_1_carol_run_counts_lap_times_ok", "Did Carol's run start", "count lap times",
                "Carol's run started", "Carol's run counts lap times"),
            (_answer, "c1_1_alice_speech_wins_cash_prizes_ok", "Did Alice's speech start", "win cash prizes",
                "Alice's speech started", "Alice's speech wins cash prizes"),
            (_answer, "c1_1_carol_jog_builds_muscle_strength_ok",
                "Did Carol's jog start", "build muscle strength",
                "Carol's jog started", "Carol's jog builds muscle strength"),
            (_answer, "c1_1_carol_run_counts_marathon_laps_ok", "Did Carol's run start", "count marathon laps",
                "Carol's run started", "Carol's run counts marathon laps"),
            (_answer, "c1_1_carol_run_counts_missed_laps_ok", "Did Carol's run start", "count missed laps",
                "Carol's run started", "Carol's run counts missed laps"),
            (_answer, "c1_1_bob_watch_tracks_fitness_steps_ok", "Did Bob's watch start", "track fitness steps",
                "Bob's watch started", "Bob's watch tracks fitness steps"),
            (_answer, "c1_1_carol_jog_takes_effort_ok", "Did Carol's jog start", "take effort",
                "Carol's jog started", "Carol's jog takes effort"),
            (_answer, "c1_1_carol_run_counts_in_feb_ok", "Did Carol's run start", "count",
                "Carol's run started", "Carol's run counts"),
            (_answer, "c1_1_carol_run_counts_at_park_ok", "Did Carol's run start", "count at the community park",
                "Carol's run started", "Carol's run counts at the community park"),
        ),
        # Cluster 1.2: PP possessive + hyphenated + positive control
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "c1_2_bob_sprint_mayas_painted_room_ok", "Did Bob hike", "go for a sprint",
                "Bob hiked", "Bob's sprint counts in Maya's freshly painted room"),
            (_answer, "c1_2_bob_sprint_mayas_paved_track_ok", "Did Bob hike", "go for a sprint",
                "Bob hiked", "Bob's sprint counts on Maya's paved track"),
            (_answer, "c1_2_bob_sprint_mayas_hyphen_painted_ok", "Did Bob hike", "go for a sprint",
                "Bob hiked", "Bob's sprint counts in Maya's freshly-painted room"),
            (_abstain, "c1_2_mayas_painted_room_sold_trap", "Did Maya hike", "paint",
                "Maya hiked", "Maya's freshly painted room sold"),
        ),
        _answer("c1_2_mayas_painted_room_sold_pos_ok",
            "Did Maya's freshly painted room sell in February 2026?",
            ("Maya's freshly painted room sold in February 2026.", _FEB_2026)),
        # Cluster 1.3: plural-head + end/start/fail/PP-complement traps
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "c1_3_bob_fast_runs_end_feb_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's fast runs end"),
            (_abstain, "c1_3_bob_fast_runs_start_feb_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's fast runs start"),
            (_abstain, "c1_3_bob_fast_runs_end_early_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's fast runs end early"),
            (_abstain, "c1_3_bob_fast_runs_end_season_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's fast runs end the season"),
            (_abstain, "c1_3_elena_morning_runs_end_noon_trap", "Did Elena hike", "go for a run",
                "Elena hiked", "Elena's morning runs end at noon"),
            (_abstain, "c1_3_bob_long_rides_start_dawn_trap", "Did Bob hike", "go for a ride",
                "Bob hiked", "Bob's long rides start at dawn"),
            (_abstain, "c1_3_bob_fast_drives_end_near_park_trap", "Did Bob hike", "go for a drive",
                "Bob hiked", "Bob's fast drives end near the park"),
            (_abstain, "c1_3_elena_runs_rc_end_early_trap", "Did Elena hike", "go for a run",
                "Elena hiked", "Elena's morning runs, which covered ten miles, end early"),
            (_abstain, "c1_3_bob_runs_rc_fail_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's fast runs, which began late, fail"),
        ),
        _abstain("c1_3_in_feb_bob_runs_end_trap",
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            ("Bob hiked in January 2026.", _JAN_2026),
            ("In February 2026, Bob's fast runs end.", _FEB_2026)),
        _abstain("c1_3_bob_runs_in_feb_end_noon_trap",
            "Did Bob hike in January 2026 and go for a run in February 2026?",
            ("Bob hiked in January 2026.", _JAN_2026),
            ("Bob's fast runs in February 2026 end at noon.", _FEB_2026)),
        _abstain("c1_3_bob_sprint_drills_end_noon_trap",
            "Did Bob hike in January 2026 and drill in February 2026?",
            ("Bob hiked in January 2026.", _JAN_2026),
            ("Bob's sprint drills end at noon in February 2026.", _FEB_2026)),
        # Cluster 2.1: Coordinated-VP invariant-past/base verbs (Iter-18 regressions + traps)
        *_two_month_actions("May 2025", _MAY_2025, "June 2025", _JUN_2025,
            (_answer, "c2_1_read_review_ok", "Did Alice bake bread", "read the review",
                "Alice baked bread", "Alice bought a book and read the review"),
            (_answer, "c2_1_cut_fresh_herbs_ok", "Did Alice bake bread", "cut the fresh herbs",
                "Alice baked bread", "Alice bought flour and cut the fresh herbs"),
            (_answer, "c2_1_set_table_ok", "Did Alice cook soup", "set the table",
                "Alice cooked soup", "Alice bought plates and set the table"),
            (_answer, "c2_1_put_lamp_ok", "Did Alice paint a chair", "put the lamp there",
                "Alice painted a chair", "Alice bought a desk and put the lamp there"),
            (_answer, "c2_1_then_read_review_ok", "Did Alice bake bread", "read the review",
                "Alice baked bread", "Alice bought a book and then read the review"),
            (_answer, "c2_1_sat_down_and_read_quietly_ok", "Did Alice bake bread", "read",
                "Alice baked bread", "Alice sat down and read quietly"),
            (_answer, "c2_1_comma_vp_list_ok", "Did Alice bake bread", "read the review",
                "Alice baked bread", "Alice bought a book, read the review, and left"),
            (_abstain, "c2_1_brush_paint_cans_trap", "Did Alice buy a book", "paint",
                "Alice bought a book", "Alice bought a brush and paint cans"),
            (_abstain, "c2_1_brush_paint_that_dried_trap", "Did Alice buy a book", "paint",
                "Alice bought a book", "Alice bought a brush and paint that dried"),
            (_abstain, "c2_1_alices_friend_read_review_trap", "Did Alice bake bread", "read the review",
                "Alice baked bread", "Alice's friend bought a book and read the review"),
        ),
        # Cluster 2.2: non_light_preds (Clause 0 multi-date, overt-aux Clause 1, declarative) + positives
        _abstain("c2_2_elena_skate_and_bob_skated_c0_trap",
            "Did Elena skate in March 2026 and hike in April 2026?",
            ("Elena bought a skate and Bob skated in March 2026.", _MAR_2026),
            ("Elena hiked in April 2026.", _APR_2026)),
        _abstain("c2_2_elena_skate_and_bob_skated_c1_trap",
            "Did Elena hike in January 2026 and did she skate in March 2026?",
            ("Elena hiked in January 2026.", _JAN_2026),
            ("Elena bought a skate and Bob skated in March 2026.", _MAR_2026)),
        _abstain("c2_2_elena_skate_and_bob_skated_decl_trap",
            "Elena hiked in January 2026 and skated in March 2026.",
            ("Elena hiked in January 2026.", _JAN_2026),
            ("Elena bought a skate and Bob skated in March 2026.", _MAR_2026)),
        *_two_month_actions("March 2026", _MAR_2026, "April 2026", _APR_2026,
            (_abstain, "c2_2_elena_bought_a_skate_c0_trap", "Did Elena skate", "hike",
                "Elena bought a skate", "Elena hiked"),
            (_abstain, "c2_2_elena_bought_helmet_and_skate_c0_trap", "Did Elena skate", "hike",
                "Elena bought a helmet and skate", "Elena hiked"),
            (_abstain, "c2_2_elena_skate_broke_c0_trap", "Did Elena skate", "hike",
                "Elena's skate broke", "Elena hiked"),
            (_answer, "c2_2_elena_bought_skate_and_skated_ok", "Did Elena skate", "hike",
                "Elena bought a skate and skated", "Elena hiked"),
            (_answer, "c2_2_elena_won_by_skating_ok", "Did Elena win by skating", "hike",
                "Elena won by skating fast", "Elena hiked"),
            (_answer, "c2_2_person_that_skated_ok", "Did the person skate", "hike",
                "The person that skated won", "The person hiked"),
        ),
        # Cluster 2.3: _matches_coord_subject index-0
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "c2_3_alice_bob_carol_ok", "Did Alice hike", "jump",
                "Alice hiked", "Alice, Bob, and Carol jumped"),
            (_answer, "c2_3_alice_bob_carol_dave_ok", "Did Alice hike", "jump",
                "Alice hiked", "Alice, Bob, Carol, and Dave jumped"),
            (_abstain, "c2_3_bob_carol_dave_trap", "Did Alice hike", "jump",
                "Alice hiked", "Bob, Carol, and Dave jumped"),
        ),
        # Cluster 2.4: RC uppercase abbreviations
        *_two_month_actions("January 2026", _JAN_2026, "May 2026", _MAY_2026,
            (_abstain, "c2_4_portland_or_trap", "Did Marcus hike", "bike",
                "Marcus hiked", "Marcus's neighbor, who moved from Portland, OR, biked"),
            (_abstain, "c2_4_bloomington_in_trap", "Did Marcus hike", "bike",
                "Marcus hiked", "Marcus's neighbor, who moved from Bloomington, IN, biked"),
            (_answer, "c2_4_portland_or_same_ok", "Did Marcus hike", "bike",
                "Marcus hiked", "Marcus, who moved from Portland, OR, biked"),
        ),
        # Cluster 3.1: Clause 0 ambiguous_coord_verb
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "c3_1_c0_slice_bread_trap", "Did Alice slice the bread", "bake a cake",
                "Alice bought a slice and the bread", "Alice baked a cake"),
            (_abstain, "c3_1_c0_chop_herbs_trap", "Did Alice chop the fresh herbs", "bake a cake",
                "Alice bought the chopped fresh herbs", "Alice baked a cake"),
            (_answer, "c3_1_c0_slice_bread_ok", "Did Alice slice the bread", "bake a cake",
                "Alice sliced the bread", "Alice baked a cake"),
            (_answer, "c3_1_c0_read_review_coord_ok", "Did Alice read the review", "bake a cake",
                "Alice bought a book and read the review", "Alice baked a cake"),
            (_answer, "c3_1_c0_sisters_cut_bread_ok", "Did Alice's sister cut the bread", "bake a cake",
                "Alice's sister cut the bread", "Alice's sister baked a cake"),
        ),
        # Cluster 3.2: Comparative -er PP adjuncts & prenominal / coord objects + positive controls
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "c3_2_swifter_cold_water_trap",
             "hike swifter with cold water", "hiked swifter with milk", "hiked slower with milk"),
            (_answer, "c3_2_swifter_cold_water_ok",
             "hike swifter with cold water", "hiked swifter with cold water", "hiked slower with cold water"),
            (_abstain, "c3_2_swifter_cold_river_trap",
             "hike swifter by a cold river", "hiked swifter by a warm lake", "hiked slower by a warm lake"),
            (_abstain, "c3_2_swifter_without_cold_water_trap",
             "hike swifter without cold water", "hiked swifter without milk", "hiked slower without milk"),
            (_abstain, "c3_2_brisker_warm_weather_trap",
             "run brisker in warm weather", "ran brisker in cold rain", "ran slower in cold rain"),
            (_abstain, "c3_2_calmer_silver_cover_trap",
             "sleep calmer under a silver cover",
             "slept calmer under a blue blanket",
             "slept worse under a blue blanket"),
            (_abstain, "c3_2_cleaner_code_buy_paper_trap",
             "write cleaner code and buy paper",
             "wrote cleaner code and bought ink",
             "wrote cleaner code and bought ink"),
            (_answer, "c3_2_sharper_lines_buy_paper_ok",
             "draw sharper lines and buy paper",
             "drew sharper lines and bought paper",
             "drew dull lines and bought paper"),
            (_abstain, "c3_2_neater_songs_buy_primer_trap",
             "sing neater songs and buy primer",
             "sang neater songs and bought varnish",
             "sang neater songs and bought varnish"),
            (_abstain, "c3_2_cleaner_code_quickly_buy_paper_trap",
             "write cleaner code and quickly buy paper",
             "wrote cleaner code and quickly bought ink",
             "wrote cleaner code and quickly bought ink"),
            (_answer, "c3_2_hike_and_swim_swifter_ok",
             "hike and swim swifter", "hiked and swam swifter", "hiked and swam slower"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r19", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r20_3backend_dual_tz_open_class_clusters_123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """3-backend x Dual-TZ regression matrix covering Iteration 20 open-class Cluster 1-3 fixes."""

    cases: list[_CalendarCase] = [
        # Cluster 1: Subject-modifying lowercase PPs, noun-adjuncts, & PP prenominal participles
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_abstain, "c1_fast_runs_in_park_end_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's fast runs in the park end"),
            (_abstain, "c1_morning_runs_in_park_end_at_noon_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's morning runs in the park end at noon"),
            (_abstain, "c1_fast_drives_through_woods_end_trap", "Did Bob hike", "go for a drive",
                "Bob hiked", "Bob's fast drives through the woods end near the lake"),
            (_abstain, "c1_fast_runs_at_gym_start_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's fast runs at the gym start"),
            (_abstain, "c1_fast_runs_for_charity_fail_trap", "Did Bob hike", "go for a run",
                "Bob hiked", "Bob's fast runs for charity fail"),
            (_abstain, "c1_sprint_drills_at_gym_fail_trap", "Did Bob hike", "drill",
                "Bob hiked", "Bob's sprint drills at the gym fail"),
            (_answer, "c1_carol_run_in_park_counts_ok", "Did Carol's run start", "count",
                "Carol's run started", "Carol's run in the park counts"),
            (_answer, "c1_bob_watch_on_desk_tracks_ok", "Did Bob's watch start", "track fitness steps",
                "Bob's watch started", "Bob's watch on the desk tracks fitness steps"),
            (_answer, "c1_bob_cat_on_maya_sofa_sleeps_ok", "Did Bob's cat start", "sleep all day",
                "Bob's cat started", "Bob's cat on Maya's sofa sleeps all day"),
            (_answer, "c1_carol_friend_who_lives_in_park_counts_ok", "Did Carol's friend hike", "count laps",
                "Carol's friend hiked", "Carol's friend who lives in the park counts laps"),
            (_answer, "c1_carol_run_counts_at_community_park_omit_obj_ok", "Did Carol's run start", "count",
                "Carol's run started", "Carol's run counts at the community park"),
            (_abstain, "c1_marathon_runs_cost_money_trap", "Did the marathon start", "run",
                "The marathon started", "The marathon runs cost money"),
            (_abstain, "c1_marathon_runs_end_trap", "Did the marathon start", "run",
                "The marathon started", "The marathon runs end"),
            (_answer, "c1_marathon_runs_in_feb_ok", "Did the marathon start", "run",
                "The marathon started", "The marathon runs"),
            (_answer, "c1_sams_hike_burns_extra_fuel_omit_obj_ok", "Did Sam's hike start", "burn",
                "Sam's hike started", "Sam's hike burns extra fuel"),
            (_answer, "c1_bobs_sprint_two_story_painted_ok", "Did Bob's sprint start", "count",
                "Bob's sprint started", "Bob's sprint counts in Maya's two-story painted house"),
            (_answer, "c1_bobs_sprint_brand_new_painted_ok", "Did Bob's sprint start", "count",
                "Bob's sprint started", "Bob's sprint counts in Maya's brand new painted room"),
            (_answer, "c1_bobs_sprint_dark_oak_trimmed_ok", "Did Bob's sprint start", "count",
                "Bob's sprint started", "Bob's sprint counts in Maya's dark oak trimmed room"),
            (_abstain, "c1_bobs_sprint_drills_near_cul_de_sac_failed_trap", "Did Bob hike", "drill",
                "Bob hiked", "Bob's sprint drills near Maya's cul-de-sac failed"),
        ),
        # Cluster 2: Coordinated VPs, perception bare-infinitives, duration, & multi-word proper names
        *_two_month_actions("May 2025", _MAY_2025, "June 2025", _JUN_2025,
            (_abstain, "c2_hammer_and_nails_for_shed_trap", "Did Alice buy a hammer", "nail",
                "Alice bought a hammer", "Alice bought a hammer and nails for the shed"),
            (_answer, "c2_alice_wears_hat_and_runs_ok", "Did Alice bake bread", "run",
                "Alice baked bread", "Alice wears a hat and runs"),
        ),
        _answer("c2_alice_hiked_and_runs_ok",
            "Did Alice hike in January 2026 and run in February 2026?",
            ("Alice hiked in January 2026 and runs in February 2026.", _FEB_2026)),
        *_two_month_actions("May 2025", _MAY_2025, "June 2025", _JUN_2025,
            (_abstain, "c2_paint_that_afternoon_trap", "Did Alice buy a book", "paint",
                "Alice bought a book", "Alice bought a brush and paint that afternoon"),
            (_abstain, "c2_paint_that_bob_liked_trap", "Did Alice buy a book", "paint",
                "Alice bought a book", "Alice bought a brush and paint that Bob liked"),
            (_abstain, "c2_paint_bob_brought_trap", "Did Alice buy a book", "paint",
                "Alice bought a book", "Alice bought a brush and paint Bob brought"),
            (_abstain, "c2_mat_bob_liked_trap", "Did Alice buy a book", "mat",
                "Alice bought a book", "Alice bought a frame and mat Bob liked"),
            (_abstain, "c2_paint_bob_wanted_comma_trap", "Did Alice buy a book", "paint",
                "Alice bought a book", "Alice bought a brush, paint Bob wanted, and tape"),
            (_answer, "c2_cut_bread_bare_ok", "Did Alice bake a cake", "cut bread",
                "Alice baked a cake", "Alice bought a knife and cut bread"),
            (_answer, "c2_read_reviews_bare_ok", "Did Alice bake a cake", "read reviews",
                "Alice baked a cake", "Alice bought a book and read reviews"),
            (_answer, "c2_cut_fresh_herbs_bare_ok", "Did Alice bake a cake", "cut fresh herbs",
                "Alice baked a cake", "Alice bought flour and cut fresh herbs"),
            (_answer, "c2_cut_herbs_omit_adj_ok", "Did Alice bake bread", "cut herbs",
                "Alice baked bread", "Alice bought flour and cut fresh herbs"),
            (_abstain, "c2_saw_friend_buy_read_trap", "Did Alice bake bread", "read the review",
                "Alice baked bread", "Alice saw a friend buy a book and read the review"),
            (_abstain, "c2_watched_brother_buy_cut_trap", "Did Alice bake bread", "cut the fresh herbs",
                "Alice baked bread", "Alice watched her brother buy flour and cut the fresh herbs"),
            (_abstain, "c2_watched_bobs_brother_buy_cut_trap", "Did Alice bake bread", "cut the fresh herbs",
                "Alice baked bread", "Alice watched Bob's brother buy flour and cut the fresh herbs"),
            (_answer, "c2_saw_library_book_about_space_read_ok", "Did Alice bake bread", "read it",
                "Alice baked bread", "Alice saw a library book about space and read it"),
        ),
        _abstain("c2_skipped_7_5_hours_sleep_trap",
            "Did Alice sleep in March 2026 and hike in April 2026?",
            ("Alice skipped 7.5 hours of sleep in March 2026.", _MAR_2026),
            ("Alice hiked in April 2026.", _APR_2026)),
        _abstain("c2_read_about_7_5_hours_sleep_trap",
            "Did Alice sleep in January 2026 and hike in February 2026?",
            ("Alice read about 7.5 hours of sleep in January 2026.", _JAN_2026),
            ("Alice hiked in February 2026.", _FEB_2026)),
        *_two_month_actions("March 2026", _MAR_2026, "April 2026", _APR_2026,
            (_abstain, "c2_didnt_get_7_5_hours_sleep_trap", "Did Alice sleep", "hike",
                "Alice didn't get 7.5 hours of sleep", "Alice hiked"),
            (_answer, "c2_averaged_7_5_hours_sleep_ok", "Did Alice sleep", "hike",
                "Alice averaged 7.5 hours of sleep", "Alice hiked"),
        ),
        *_two_month_actions("January 2026", _JAN_2026, "February 2026", _FEB_2026,
            (_answer, "c2_mary_smith_standalone_ok", "Did Mary Smith hike", "jump",
                "Mary Smith hiked", "Mary Smith jumped"),
            (_abstain, "c2_mary_smith_vs_mary_jones_trap", "Did Mary Smith hike", "jump",
                "Mary Smith hiked", "Mary Jones jumped"),
            (_answer, "c2_mary_jones_coord_start_ok", "Did Mary Jones hike", "jump",
                "Mary Jones hiked", "Mary Jones, Bob, and Carol jumped"),
            (_answer, "c2_alice_bob_carol_lee_ok", "Did Alice hike", "jump",
                "Alice hiked", "Alice, Bob, and Carol Lee jumped"),
            (_answer, "c2_alice_smith_bob_jones_carol_lee_ok", "Did Alice Smith hike", "jump",
                "Alice Smith hiked", "Alice Smith, Bob Jones, and Carol Lee jumped"),
            (_answer, "c2_alice_bob_carol_mary_jones_ok", "Did Alice hike", "jump",
                "Alice hiked", "Alice, Bob, Carol, and Mary Jones jumped"),
            (_answer, "c2_dr_maya_patel_ok", "Did Dr. Maya Patel hike", "jump",
                "Dr. Maya Patel hiked", "Dr. Maya Patel jumped"),
            (_answer, "c2_mary_smiths_sister_ok", "Did Mary Smith's sister hike", "jump",
                "Mary Smith's sister hiked", "Mary Smith's sister jumped"),
            (_abstain, "c2_mary_smiths_sister_vs_jones_trap", "Did Mary Smith's sister hike", "jump",
                "Mary Smith's sister hiked", "Mary Jones's sister jumped"),
        ),
        # Cluster 3: Open-class comparative -er (zero closed adj_set)
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_answer, "c3_cleaner_code_buy_paper_ok", "Did Nora write cleaner code and buy paper", "July",
                "Nora wrote cleaner code and bought paper", "July wrote messy code and bought paper"),
            (_answer, "c3_neater_songs_buy_primer_ok", "Did Nora sing neater songs and buy primer", "July",
                "Nora sang neater songs and bought primer", "July sang sloppy songs and bought primer"),
            (_answer, "c3_sturdier_crates_buy_timber_ok",
                "Did Tara craft sturdier crates and buy timber", "Omar",
                "Tara crafted sturdier crates and bought timber", "Omar crafted fragile crates and bought timber"),
            (_abstain, "c3_sturdier_crates_buy_timber_trap",
                "Did Tara craft sturdier crates and buy timber", "Omar",
                "Tara crafted sturdier crates and bought plaster",
                "Omar crafted sturdier crates and bought plaster"),
        ),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "c3_safer_routes_buy_maps_ok",
             "map safer routes and buy maps",
             "mapped safer routes and bought maps",
             "mapped risky routes and bought maps"),
            (_answer, "c3_steeper_trail_ok",
             "climb a steeper trail", "climbed a steeper trail", "climbed a flat trail"),
            (_answer, "c3_brighter_lamp_ok", "buy a brighter lamp", "bought a brighter lamp", "bought a dim lamp"),
            (_answer, "c3_quieter_cafe_ok", "choose a quieter cafe", "chose a quieter cafe", "chose a noisy cafe"),
        ),
        _answer("c3_brisker_beside_quiet_harbor_ok",
            "Did Tara row brisker beside a quiet harbor in January 2026 than Omar?",
            ("Tara rowed brisker beside a quiet harbor in January 2026.", _JAN_2026),
            ("Omar rowed slower beside a quiet harbor in January 2026.", _JAN_2026)),
        _abstain("c3_brisker_beside_quiet_harbor_trap",
            "Did Tara row brisker beside a quiet harbor in January 2026 than Omar?",
            ("Tara rowed brisker beside a noisy pier in January 2026.", _JAN_2026),
            ("Omar rowed slower beside a noisy pier in January 2026.", _JAN_2026)),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "c3_buy_paper_write_cleaner_code_trap",
             "buy paper and write cleaner code",
             "bought ink and wrote cleaner code",
             "bought ink and wrote cleaner code"),
            (_answer, "c3_buy_paper_write_cleaner_code_ok",
             "buy paper and write cleaner code",
             "bought paper and wrote cleaner code",
             "bought paper and wrote messy code"),
            (_abstain, "c3_buy_primer_sing_neater_songs_trap",
             "buy primer and sing neater songs",
             "bought varnish and sang neater songs",
             "bought varnish and sang neater songs"),
            (_abstain, "c3_deliver_water_bake_crisper_bread_trap",
             "deliver water and bake crisper bread",
             "delivered milk and baked crisper bread",
             "delivered milk and baked crisper bread"),
            (_abstain, "c3_write_cleaner_code_bigger_hammer_trap",
             "write cleaner code and buy a bigger hammer",
             "wrote cleaner code and bought a small hammer",
             "wrote messy code and bought a small hammer"),
            (_abstain, "c3_write_cleaner_code_bigger_hammer_july_only_trap",
             "write cleaner code and buy a bigger hammer",
             "wrote cleaner code and bought a small hammer",
             "wrote cleaner code and bought a bigger hammer"),
            (_abstain, "c3_fast_by_mountain_river_trap",
             "hike fast by the mountain river", "hiked fast by the calm lake", "hiked slow by the calm lake"),
            (_answer, "c3_by_river_water_and_swim_swifter_ok",
             "hike by river water and swim swifter",
             "hiked by river water and swam swifter",
             "hiked by river water and swam slower"),
            (_abstain, "c3_by_river_water_swifter_trap",
             "hike by river water swifter", "hiked by lake water swifter", "hiked by lake water slower"),
            (_answer, "c3_deliver_fresher_bread_ok",
             "deliver fresher bread", "delivered fresher bread", "delivered stale bread"),
            (_abstain, "c3_offer_safer_routes_sold_trap",
             "offer safer routes", "sold safer routes", "sold risky routes"),
            (_answer, "c3_deliver_water_and_swim_swifter_ok",
             "deliver water and swim swifter", "delivered water and swam swifter", "delivered water and swam slower"),
            (_answer, "c3_cleaner_neater_code_ok",
             "write cleaner, neater code", "wrote cleaner, neater code", "wrote messy, sloppy code"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r20", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r21_3backend_dual_tz_open_class_cluster3_matrix(
    backend: str, tmp_path: Path
) -> None:
    """3-backend x Dual-TZ regression matrix covering Iteration 21 open-class PP/-er/framing/multi-VP/clay fixes."""

    cases: list[_CalendarCase] = [
        # 1. Audit Check 3 — PP -er head nouns & post-PP trailing -er adverbs (+ hijack traps)
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_answer, "c3_by_river_water_swifter_ok", "Did Nora hike by river water swifter", "July",
                "Nora hiked by river water swifter", "July hiked by river water slower"),
            (_answer, "c3_by_river_water_sweeter_ok", "Did Tara sing by river water sweeter", "Omar",
                "Tara sang by river water sweeter", "Omar sang by river water flatter"),
        ),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "c3_by_river_water_hijack_beer_wine_trap",
             "hike by river water swifter", "hiked by river beer swifter", "hiked by river wine swifter"),
            (_answer, "c3_over_winter_timber_brisker_ok",
             "climb over winter timber brisker",
             "climbed over winter timber brisker",
             "climbed over winter timber slower"),
            (_abstain, "c3_over_winter_timber_hijack_stone_trap",
             "climb over winter timber brisker",
             "climbed over winter stone brisker",
             "climbed over winter brick brisker"),
            (_answer, "c3_under_silver_cover_calmer_ok",
             "sleep under a silver cover calmer",
             "slept under a silver cover calmer",
             "slept under a silver cover worse"),
            (_abstain, "c3_under_silver_cover_no_comp_trap",
             "sleep under a silver cover", "slept under a blue blanket", "slept under a blue blanket"),
            # 2. Compound PP -er nouns before non-PP comparative (eff_in_pp preserved for Rule P1)
            (_answer, "c3_on_office_paper_paint_neater_ok",
             "write on office paper and paint neater",
             "wrote on office paper and painted neater",
             "wrote on office paper and painted sloppy"),
            (_abstain, "c3_on_office_paper_paint_neater_cardstock_trap",
             "write on office paper and paint neater",
             "wrote on office cardstock and painted neater",
             "wrote on office paper and painted neater"),
        ),
        # 3. Post-det-PP comparative -er adverbs
        *_compare_people("Tara", "Omar", "January 2026", _JAN_2026,
            (_answer, "c3_beside_quiet_harbor_brisker_ok",
             "row beside a quiet harbor brisker",
             "rowed beside a quiet harbor brisker",
             "rowed beside a quiet harbor slower"),
            (_abstain, "c3_beside_quiet_harbor_brisker_trap",
             "row beside a quiet harbor brisker",
             "rowed beside a noisy pier brisker",
             "rowed beside a noisy pier slower"),
            (_answer, "c3_in_the_park_swifter_ok",
             "run in the park swifter", "ran in the park swifter", "ran in the park slower"),
            (_answer, "c3_in_the_park_swifter_numeric_ok",
             "run in the park swifter", "ran in the park in 10 minutes", "ran in the park in 20 minutes"),
            (_abstain, "c3_in_the_park_swifter_gym_trap",
             "run in the park swifter", "ran in the gym swifter", "ran in the gym slower"),
        ),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "c3_fast_by_mountain_river_trail_trap",
             "hike fast by the mountain river", "hiked fast by the mountain trail", "hiked fast by the mountain trail"),
            # 4. Comma-separated & coordinated prenominal -er chains + "well" NP head
            (_answer, "c3_wider_brighter_wall_ok",
             "paint a wider, brighter wall", "painted a wider, brighter wall", "painted a narrow, dim wall"),
            (_answer, "c3_cleaner_neater_room_ok",
             "design a cleaner, neater room", "designed a cleaner, neater room", "designed a messy, sloppy room"),
            (_abstain, "c3_wider_brighter_wall_missing_noun_trap",
             "paint a wider, brighter wall", "painted a wider, brighter fence", "painted a narrow, dim fence"),
            (_answer, "c3_wider_and_brighter_wall_ok",
             "paint a wider and brighter wall", "painted a wider and brighter wall", "painted a narrow and dim wall"),
            (_answer, "c3_wider_and_deeper_lake_ok",
             "swim in a wider and deeper lake", "swam in a wider and deeper lake", "swam in a narrow and shallow lake"),
            (_abstain, "c3_wider_and_deeper_lake_pond_trap",
             "swim in a wider and deeper lake", "swam in a wider and deeper pond", "swam in a narrow and shallow pond"),
            (_answer, "c3_dig_deeper_well_ok", "dig a deeper well", "dug a deeper well", "dug a shallow well"),
            (_abstain, "c3_dig_deeper_well_ditch_trap",
             "dig a deeper well", "dug a deeper ditch", "dug a shallow ditch"),
            (_answer, "c3_dig_wider_deeper_well_ok",
             "dig a wider, deeper well", "dug a wider, deeper well", "dug a narrow, shallow well"),
            (_answer, "c3_dig_deeper_and_wider_well_ok",
             "dig a deeper and wider well", "dug a deeper and wider well", "dug a shallow and narrow well"),
            (_abstain, "c3_deliver_water_well_swifter_trap",
             "deliver water well and swim swifter",
             "delivered milk well and swam swifter",
             "delivered milk well and swam slower"),
            # 5. Rule P1 & VP2 bare-object pruning
            (_answer, "r21_on_steeper_trail_buy_timber_ok",
             "hike on a steeper trail and buy timber",
             "hiked on a steeper trail and bought timber",
             "hiked on a flat trail and bought timber"),
            (_abstain, "r21_on_steeper_trail_buy_timber_july_trap",
             "hike on a steeper trail and buy timber",
             "hiked on a steeper trail and bought stone",
             "hiked on a steeper trail and bought timber"),
            (_abstain, "r21_on_steeper_trail_buy_timber_nora_only_trap",
             "hike on a steeper trail and buy timber",
             "hiked on a steeper trail and bought timber",
             "hiked on a steeper trail and bought stone"),
            (_answer, "r21_in_quieter_room_buy_water_ok",
             "sleep in a quieter room and buy water",
             "slept in a quieter room and bought water",
             "slept in a noisy room and bought water"),
            (_abstain, "r21_in_quieter_room_buy_water_juice_trap",
             "sleep in a quieter room and buy water",
             "slept in a quieter room and bought juice",
             "slept in a noisy room and bought water"),
            (_answer, "r21_calmer_under_silver_cover_ok",
             "sleep calmer under a silver cover",
             "slept calmer under a silver cover",
             "slept worse under a silver cover"),
            # 6. Rule P2 vs VP1 prenominal non-comparative -er modifiers
            (_answer, "r21_winter_coat_hike_brisker_ok",
             "wear a winter coat and hike brisker",
             "wore a winter coat and hiked brisker",
             "wore a winter coat and hiked slower"),
            (_answer, "r21_winter_coat_hike_brisker_numeric_ok",
             "wear a winter coat and hike brisker",
             "wore a winter coat and hiked at 4 mph",
             "wore a winter coat and hiked at 3 mph"),
            (_abstain, "r21_winter_coat_hike_brisker_summer_trap",
             "wear a winter coat and hike brisker",
             "wore a summer coat and hiked brisker",
             "wore a summer coat and hiked brisker"),
            (_answer, "r21_leather_bag_swim_swifter_ok",
             "pack a leather bag and swim swifter",
             "packed a leather bag and swam swifter",
             "packed a leather bag and swam slower"),
            (_abstain, "r21_leather_bag_swim_swifter_canvas_trap",
             "pack a leather bag and swim swifter",
             "packed a canvas bag and swam swifter",
             "packed a canvas bag and swam swifter"),
            (_answer, "r21_silver_pen_speak_calmer_ok",
             "use a silver pen and speak calmer",
             "used a silver pen and spoke calmer",
             "used a silver pen and spoke louder"),
            (_abstain, "r21_silver_pen_speak_calmer_mug_trap",
             "use a silver pen and speak calmer",
             "used a silver mug and spoke calmer",
             "used a silver mug and spoke calmer"),
            # 7. Bare -er noun objects (multi-VP & single-VP)
            (_abstain, "r21_buy_paper_swim_swifter_ink_trap",
             "buy paper and swim swifter", "bought ink and swam swifter", "bought ink and swam swifter"),
            (_answer, "r21_buy_paper_swim_swifter_ok",
             "buy paper and swim swifter", "bought paper and swam swifter", "bought paper and swam slower"),
            (_abstain, "r21_deliver_water_row_brisker_milk_trap",
             "deliver water and row brisker", "delivered milk and rowed brisker", "delivered milk and rowed brisker"),
            (_answer, "r21_deliver_water_row_brisker_ok",
             "deliver water and row brisker", "delivered water and rowed brisker", "delivered water and rowed slower"),
            (_abstain, "r21_hike_offer_water_milk_trap",
             "hike and offer water", "hiked and offered milk", "hiked and offered milk"),
            (_abstain, "r21_deliver_water_single_vp_milk_trap", "deliver water", "delivered milk", "delivered milk"),
            (_abstain, "r21_deliver_water_vs_milk_trap", "deliver water", "delivered water", "delivered milk"),
        ),
        # 8. Coordinated VP2 -er verbs after -er adverb
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_abstain, "c3_swim_swifter_offer_help_trap", "Did Tara swim swifter and offer help", "Omar",
                "Tara swam swifter and offered help", "Omar swam swifter and needed help"),
            (_answer, "c3_swim_swifter_offer_help_ok", "Did Tara swim swifter and offer help", "Omar",
                "Tara swam swifter and offered help", "Omar swam slower and offered help"),
        ),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "c3_swim_swifter_offer_snacks_trap",
             "swim swifter and offer snacks", "swam swifter and sold snacks", "swam swifter and offered snacks"),
            (_answer, "c3_swim_swifter_offer_snacks_ok",
             "swim swifter and offer snacks", "swam swifter and offered snacks", "swam slower and offered snacks"),
            (_answer, "c3_write_cleaner_and_neater_code_ok",
             "write cleaner and neater code", "wrote cleaner and neater code", "wrote messy and sloppy code"),
            (_answer, "c3_louder_and_clearer_ok",
             "speak louder and clearer", "spoke louder and clearer", "spoke softer and quieter"),
            # 9. Same-VP framing guard & transitive -er verbs in _CLAUSE_COMPARATIVE_FRAMING_TERMS
            (_answer, "c3_run_brisker_jump_higher_ok",
             "run brisker and jump higher", "ran brisker and jumped higher", "ran slower and jumped lower"),
            (_abstain, "c3_run_brisker_jump_higher_walked_trap",
             "run brisker and jump higher", "walked brisker and jumped higher", "ran slower and jumped lower"),
            (_answer, "c3_wider_desk_lower_shelf_ok",
             "buy a wider desk and lower the shelf",
             "bought a wider desk and lowered the shelf",
             "bought a narrow desk and lowered the shelf"),
            (_abstain, "c3_wider_desk_lower_shelf_raised_trap",
             "buy a wider desk and lower the shelf",
             "bought a wider desk and raised the shelf",
             "bought a narrow desk and lowered the shelf"),
            (_abstain, "c3_lower_blinds_clean_desk_trap",
             "lower the blinds and clean the desk",
             "raised the blinds and cleaned the desk",
             "lowered the blinds and cleaned the desk"),
            (_abstain, "c3_bake_bread_better_score_trap",
             "bake bread and better her score",
             "baked bread and ruined her score",
             "baked bread and bettered her score"),
            (_answer, "c3_bake_bread_better_score_ok",
             "bake bread faster and better her score",
             "baked bread faster and bettered her score",
             "baked bread slower and bettered her score"),
            # 10. Multi-VP positive comparatives + traps
            (_answer, "c3_cleaner_code_neater_songs_both_win_ok",
             "write cleaner code and sing neater songs",
             "wrote cleaner code and sang neater songs",
             "wrote messy code and sang sloppy songs"),
            (_abstain, "c3_cleaner_code_neater_songs_nora_lost_neater_trap",
             "write cleaner code and sing neater songs",
             "wrote cleaner code and sang sloppy songs",
             "wrote messy code and sang neater songs"),
            (_abstain, "c3_cleaner_code_neater_songs_nora_lost_cleaner_trap",
             "write cleaner code and sing neater songs",
             "wrote messy code and sang neater songs",
             "wrote cleaner code and sang sloppy songs"),
            # 11. Material noun 'clay' (-y vowel guard in _is_np_modifier_adjective)
            (_answer, "c3_glaze_clay_faster_ok",
             "bake fresh bread and glaze clay faster",
             "baked fresh bread and glazed clay faster",
             "baked fresh bread and glazed clay slower"),
            (_abstain, "c3_glaze_clay_vs_tiles_trap",
             "bake fresh bread and glaze clay faster",
             "baked fresh bread and glazed tiles faster",
             "baked fresh bread and glazed tiles slower"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r21", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r22_3backend_dual_tz_check3_groups123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """3-backend x Dual-TZ matrix covering Audit Check 3 and Iteration 22 Groups 1, 2, and 3."""

    cases: list[_CalendarCase] = [
        # Audit Check 3: prep + det + <-er head noun> + <trailing -er adverb>
        *_compare_people("Elena", "Marcus", "February 2026", _FEB_2026,
            (_abstain, "c3_along_the_water_swifter_canal_trap",
             "run along the water swifter", "ran along the canal swifter", "ran along the water swifter"),
            (_answer, "c3_along_the_water_swifter_numeric_ok",
             "run along the water swifter", "ran along the water in 10 minutes", "ran along the water in 20 minutes"),
            (_abstain, "c3_over_the_timber_brisker_stone_trap",
             "climb over the timber brisker", "climbed over the stone brisker", "climbed over the timber brisker"),
            (_answer, "c3_across_a_glacier_brisker_numeric_ok",
             "hike across a glacier brisker", "hiked across a glacier in 2 hours", "hiked across a glacier in 4 hours"),
        ),
        # Group 1: Bare/det PP -er head nouns, PP modifiers, -ary/-ory/-y PP heads, winter+faster, controls
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "g1_by_water_swifter_numeric_ok",
             "paddle by water swifter", "paddled by water at 6 mph", "paddled by water at 3 mph"),
            (_abstain, "g1_by_water_swifter_tea_trap",
             "hike by water swifter", "hiked by tea swifter", "hiked by water swifter"),
            (_abstain, "g1_by_water_swifter_beer_wine_trap",
             "hike by water swifter", "hiked by beer swifter", "hiked by wine swifter"),
            (_abstain, "g1_under_cover_calmer_blanket_tarp_trap",
             "sleep under a cover calmer", "slept under a blanket calmer", "slept under a tarp calmer"),
            (_abstain, "g1_over_timber_brisker_granite_marble_trap",
             "climb over timber brisker", "climbed over granite brisker", "climbed over marble brisker"),
            (_abstain, "g1_on_paper_neater_canvas_slate_trap",
             "paint on paper neater", "painted on canvas neater", "painted on slate neater"),
            (_abstain, "g1_over_copper_wire_tighter_steel_trap",
             "pull over copper wire tighter", "pulled over copper wire tighter", "pulled over steel wire tighter"),
            (_answer, "g1_library_quieter_ok",
             "read in the library quieter", "read in the library quieter", "read in the library louder"),
            (_abstain, "g1_library_quieter_museum_trap",
             "read in the library quieter", "read in the museum quieter", "read in the museum louder"),
            (_answer, "g1_bakery_brisker_ok",
             "work in the bakery brisker", "worked in the bakery brisker", "worked in the bakery slower"),
            (_answer, "g1_gallery_calmer_ok",
             "walk in the gallery calmer", "walked in the gallery calmer", "walked in the gallery louder"),
            (_answer, "g1_lobby_calmer_ok",
             "wait in the lobby calmer", "waited in the lobby calmer", "waited in the lobby louder"),
            (_abstain, "g1_winter_timber_faster_summer_trap",
             "carry winter timber faster", "carried winter timber faster", "carried summer timber slower"),
            (_abstain, "g1_winter_coat_faster_summer_trap",
             "wear a winter coat faster", "wore a winter coat faster", "wore a summer coat slower"),
            (_answer, "g1_under_wider_cover_ctrl_ok",
             "sleep under a wider cover", "slept under a wider cover", "slept under a narrow cover"),
            (_answer, "g1_on_cleaner_paper_ctrl_ok",
             "paint on cleaner paper", "painted on cleaner paper", "painted on messy paper"),
        ),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "g1_run_faster_build_wider_desk_ctrl_ok",
             "run faster and build a wider desk",
             "ran faster and built a wider desk",
             "ran slower and built a narrow desk"),
            # Group 2: "well" trio, Oxford comma, coord LHS-loss, multi-VP double-PP, Rule P2, VP2 verbs, bare -er objects, framing verbs
            (_answer, "g2_swim_in_deeper_well_ok",
             "swim in a deeper well", "swam in a deeper well", "swam in a shallow well"),
            (_abstain, "g2_swim_in_deeper_well_ditch_trap",
             "swim in a deeper well", "swam in a deeper ditch", "swam in a deeper ditch"),
            (_answer, "g2_build_stone_well_paint_neater_ok",
             "build a stone well and paint neater",
             "built a stone well and painted neater",
             "built a stone well and painted sloppy"),
            (_abstain, "g2_build_stone_well_paint_neater_bridge_trap",
             "build a stone well and paint neater",
             "built a stone bridge and painted neater",
             "built a stone bridge and painted sloppy"),
            (_answer, "g2_dig_deeper_wells_ok", "dig deeper wells", "dug deeper wells", "dug shallow wells"),
            (_abstain, "g2_dig_deeper_wells_ditches_trap",
             "dig deeper wells", "dug deeper ditches", "dug shallow ditches"),
            (_answer, "g2_brew_coffee_well_adverb_ctrl_ok",
             "brew coffee well and swim swifter",
             "brewed coffee well and swam swifter",
             "brewed coffee poorly and swam slower"),
            (_answer, "g2_oxford_deeper_wider_sturdier_well_ok",
             "dig a deeper, wider, and sturdier well",
             "dug a deeper, wider, and sturdier well",
             "dug a shallow, narrow, and fragile well"),
            (_answer, "g2_oxford_wider_brighter_cleaner_wall_ok",
             "paint a wider, brighter, and cleaner wall",
             "painted a wider, brighter, and cleaner wall",
             "painted a narrow, dim, and messy wall"),
            (_answer, "g2_oxford_wider_deeper_calmer_lake_ok",
             "swim in a wider, deeper, and calmer lake",
             "swam in a wider, deeper, and calmer lake",
             "swam in a narrow, shallow, and rough lake"),
        ),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "g2_wider_brighter_wall_split_trap",
             "paint a wider, brighter wall", "painted a wider, dim wall", "painted a narrow, brighter wall"),
            (_abstain, "g2_wider_brighter_wall_lost_both_trap",
             "paint a wider, brighter wall", "painted a narrow, dim wall", "painted a wider, brighter wall"),
            (_answer, "g2_steeper_trail_deeper_lake_ok",
             "hike on a steeper trail and swim in a deeper lake",
             "hiked on a steeper trail and swam in a deeper lake",
             "hiked on a flat trail and swam in a shallow lake"),
            (_abstain, "g2_steeper_trail_deeper_lake_flat_trap",
             "hike on a steeper trail and swim in a deeper lake",
             "hiked on a flat trail and swam in a deeper lake",
             "hiked on a steeper trail and swam in a shallow lake"),
            (_abstain, "g2_wear_leather_glove_row_brisker_cotton_trap",
             "wear a leather glove and row brisker",
             "wore a leather glove and rowed brisker",
             "wore a cotton glove and rowed brisker"),
        ),
        _abstain("g2_tried_swim_swifter_offer_help_refuse_trap",
            "Did Tara try to swim swifter and offer help in January 2026 than Omar?",
            ("Tara tried to swim swifter and offer help in January 2026.", _JAN_2026),
            ("Omar tried to swim swifter and refuse help in January 2026.", _JAN_2026)),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "g2_swim_swifter_gather_berries_inf_trap",
             "try to swim swifter and gather berries",
             "tried to swim swifter and gather berries",
             "tried to swim swifter and pick apples"),
            (_abstain, "g2_swim_swifter_gather_berries_present_plural_trap",
             "and Maya swim swifter and gather berries",
             "and Maya swim swifter and gather berries",
             "and Sam swim swifter and pick apples"),
            (_abstain, "g2_offer_ginger_vs_garlic_trap", "offer ginger", "offered ginger", "offered garlic"),
            (_abstain, "g2_offer_water_vs_candy_trap", "offer water", "offered water", "offered candy"),
            (_abstain, "g2_deliver_water_vs_clothing_trap", "deliver water", "delivered water", "delivered clothing"),
            (_abstain, "g2_buy_paper_vs_marble_trap", "buy paper", "bought paper", "bought marble"),
            (_abstain, "g2_deliver_water_quicker_vs_lumber_trap",
             "deliver water quicker", "delivered water quicker", "delivered lumber quicker"),
            (_abstain, "g2_lower_heavy_curtains_trap",
             "lower heavy curtains", "raised heavy curtains", "lowered heavy curtains"),
            (_abstain, "g2_lower_prices_trap", "lower prices", "raised prices", "lowered prices"),
            (_abstain, "g2_lower_taxes_trap", "lower taxes", "raised taxes", "lowered taxes"),
            (_abstain, "g2_better_scores_trap", "better scores", "ruined scores", "bettered scores"),
            (_abstain, "g2_further_plans_trap", "further plans", "stalled plans", "furthered plans"),
            (_abstain, "g2_further_research_trap", "further research", "delayed research", "furthered research"),
            (_answer, "g2_move_to_lower_floors_ctrl_ok",
             "move to lower floors", "moved to lower floors", "moved to higher floors"),
            (_answer, "g2_buy_better_tools_ctrl_ok", "buy better tools", "bought better tools", "bought worse tools"),
        ),
        # Group 3: 2-date R3.3 write-time anchors + open-class comparative -er
        _answer("g3_dst_rel_anchor_2dates_c3_ok",
            "Did Nora hike by river water swifter in March 2026 than in February 2026?",
            ("Nora hiked by river water swifter yesterday.", _MAR_9_2026),
            ("Nora hiked by river water slower two weeks ago.", _FEB_20_2026)),
        _answer("g3_2date_she_did_c3_ok",
            "Did Nora hike by river water swifter in March 2026 than she did in February 2026?",
            ("Nora hiked by river water swifter yesterday.", _MAR_9_2026),
            ("Nora hiked by river water slower two weeks ago.", _FEB_20_2026)),
        *_march_vs_february("Nora",
            (_answer, "g3_2date_cleaner_code_ok", "write cleaner code", "wrote cleaner code", "wrote messier code"),
            (_answer, "g3_2date_deeper_well_ok", "dig a deeper well", "dug a deeper well", "dug a shallow well"),
            (_abstain, "g3_2date_deeper_well_ditch_trap",
             "dig a deeper well", "dug a deeper ditch", "dug a shallow ditch"),
            (_answer, "g3_2date_oxford_well_ok",
             "dig a deeper, wider, and sturdier well",
             "dug a deeper, wider, and sturdier well",
             "dug a shallow, narrow, and fragile well"),
            (_answer, "g3_2date_along_the_water_swifter_numeric_ok",
             "run along the water swifter", "ran along the water in 10 minutes", "ran along the water in 20 minutes"),
            (_abstain, "g3_2date_along_the_water_swifter_canal_trap",
             "hike along the water swifter", "hiked along the canal swifter", "hiked along the water slower"),
            (_abstain, "g3_2date_deliver_water_quicker_lumber_trap",
             "deliver water quicker", "delivered water quicker", "delivered lumber quicker"),
            (_abstain, "g3_2date_winter_timber_faster_trap",
             "carry winter timber faster", "carried winter timber faster", "carried summer timber slower"),
            (_abstain, "g3_2date_lower_prices_trap", "lower prices", "raised prices", "kept prices flat"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r22", cases)


def _january_comparatives(query: str, hits: list[str]) -> set[str]:
    from mnemosyne.retrieval import _parse_comparative_sides_and_er

    return _parse_comparative_sides_and_er(
        query, [], ["nora", "july"], {"january", "2026"}, set(), side_hit_texts=hits,
    ).er_terms


def test_r23_silver_cover_no_silver_comp_er_hijack() -> None:
    """Verify under_silver_cover_calmer_bronze_trap never hijacks 'silver' into comp_er_terms."""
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
        comp_er = _january_comparatives(query, hits)
        assert "silver" not in comp_er, f"Unexpected 'silver' in comp_er={comp_er!r} for {query!r}"


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r23_3backend_dual_tz_clusters_abc_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 23 3-backend x Dual-TZ matrix covering Check 1/3 open-class -er and Clusters A, B, and C."""

    cases: list[_CalendarCase] = [
        # Cluster A: Open-class -er adverbs vs concrete bare-object traps
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "a_pull_tauter_vs_slacker_ok", "pull tauter", "pulled tauter", "pulled slacker"),
            (_answer, "a_stitch_snugger_vs_clumsier_ok", "stitch snugger", "stitched snugger", "stitched clumsier"),
            (_answer, "a_speak_terser_vs_blunter_ok", "speak terser", "spoke terser", "spoke blunter"),
            (_answer, "a_paint_neater_vs_sloppier_ok", "paint neater", "painted neater", "painted sloppier"),
            (_answer, "a_paint_neater_vs_messier_ok", "paint neater", "painted neater", "painted messier"),
            (_answer, "a_sing_louder_vs_softer_ok", "sing louder", "sang louder", "sang softer"),
            (_answer, "a_hike_brisker_vs_timider_ok", "hike brisker", "hiked brisker", "hiked timider"),
            (_answer, "a_hike_brisker_vs_lazier_ok", "hike brisker", "hiked brisker", "hiked lazier"),
            (_answer, "a_hike_brisker_vs_tamer_ok", "hike brisker", "hiked brisker", "hiked tamer"),
        ),
        _answer("a_2vp_paint_wall_sing_crisper_vs_duller_ok",
            "Did Elena paint a wider wall and sing crisper in February 2026 than Marcus?",
            ("Elena painted a wider wall and sang crisper in February 2026.", _FEB_2026),
            ("Marcus painted a wider wall and sang duller in February 2026.", _FEB_2026)),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "a_talk_louder_vs_quieter_ok", "talk louder", "talked louder", "talked quieter"),
            (_answer, "a_deliver_timber_pull_tauter_vs_slacker_ok",
             "deliver timber and pull tauter",
             "delivered timber and pulled tauter",
             "delivered timber and pulled slacker"),
            (_abstain, "a_deliver_water_vs_silver_trap", "deliver water", "delivered water", "delivered silver"),
            (_abstain, "a_deliver_water_numeric_vs_milk_trap",
             "deliver water", "delivered water in 10 minutes", "delivered milk in 20 minutes"),
            (_abstain, "a_deliver_water_numeric_vs_silver_trap",
             "deliver water", "delivered water in 10 minutes", "delivered silver in 20 minutes"),
            (_answer, "a_collect_cleaner_timber_ok",
             "collect cleaner timber", "collected cleaner timber", "collected muddy timber"),
            (_answer, "a_deliver_tinier_pebbles_ok",
             "deliver tinier pebbles", "delivered tinier pebbles", "delivered large pebbles"),
        ),
        # Cluster A: "to" motion/destination PP & framing homograph verbs
        *_compare_people("Elena", "Marcus", "February 2026", _FEB_2026,
            (_answer, "a_drive_to_quieter_meadows_ok",
             "drive to quieter meadows", "drove to quieter meadows", "drove to noisier meadows"),
            (_answer, "a_hike_to_quieter_meadows_ok",
             "hike to quieter meadows", "hiked to quieter meadows", "hiked to noisier meadows"),
            (_answer, "a_bike_to_closer_cafes_ok",
             "bike to closer cafes", "biked to closer cafes", "biked to distant cafes"),
            (_answer, "a_sail_to_calmer_bays_ok",
             "sail to calmer bays", "sailed to calmer bays", "sailed to rough bays"),
            (_answer, "a_switch_to_faster_servers_ok",
             "switch to faster servers", "switched to faster servers", "switched to slow servers"),
            (_answer, "a_walk_to_better_trails_ok",
             "walk to better trails", "walked to better trails", "walked to worse trails"),
            (_abstain, "a_try_gather_berries_numeric_trap",
             "try to gather berries", "tried to gather berries in 10 minutes", "tried to pick berries in 20 minutes"),
        ),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "a_lower_spending_no_inflect_trap", "lower spending", "raised spending", "cut spending"),
            (_abstain, "a_lower_energy_no_inflect_trap", "lower energy", "boosted energy", "reduced energy"),
            (_abstain, "a_further_policy_no_inflect_trap", "further policy", "blocked policy", "opposed policy"),
            (_abstain, "a_better_safety_no_inflect_trap", "better safety", "harmed safety", "ignored safety"),
            (_abstain, "a_move_to_lower_her_rent_trap",
             "move to lower her rent", "moved to raise her rent", "moved to cut her rent"),
            (_abstain, "a_try_to_lower_prices_trap",
             "try to lower prices", "tried to raise prices", "tried to freeze prices"),
            (_abstain, "a_hope_to_better_scores_trap",
             "hope to better scores", "hoped to maintain scores", "hoped to match scores"),
            (_abstain, "a_plan_to_further_research_trap",
             "plan to further research", "planned to pause research", "planned to halt research"),
            (_answer, "a_hike_to_lower_ledges_ok",
             "hike to lower ledges", "hiked to lower ledges", "hiked to higher ledges"),
        ),
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_answer, "a_was_nora_lower_ctrl_ok", "Was Nora lower", "July", "Nora was lower", "July was higher"),
            (_answer, "a_run_lower_ctrl_ok", "Did Nora run lower", "July", "Nora ran lower", "July ran higher"),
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
        *_compare_people("Elena", "Marcus", "February 2026", _FEB_2026,
            (_abstain, "b_lhs_true_along_water_vs_gallery_trap",
             "run along the water swifter", "ran along the water swifter", "ran along the gallery swifter"),
            (_abstain, "b_lhs_true_along_river_vs_balcony_trap",
             "run along the river swifter", "ran along the river swifter", "ran along the balcony swifter"),
            (_abstain, "b_lhs_true_over_timber_vs_marble_trap",
             "climb over the timber brisker", "climbed over the timber brisker", "climbed over the marble brisker"),
            (_abstain, "b_lhs_true_across_glacier_vs_station_trap",
             "ski across a glacier brisker", "skied across a glacier brisker", "skied across a station brisker"),
            (_abstain, "b_lhs_true_under_cover_vs_table_trap",
             "sleep under a cover calmer", "slept under a cover calmer", "slept under a table calmer"),
            (_abstain, "b_lhs_true_under_shelter_vs_canopy_trap",
             "rest under the shelter calmer", "rested under the shelter calmer", "rested under the canopy calmer"),
        ),
        _abstain("b_2date_lhs_true_along_water_vs_pavement_trap",
            "Did Nora run along the water swifter in March 2026 than in February 2026?",
            ("Nora ran along the water swifter yesterday.", _MAR_9_2026),
            ("Nora ran along the pavement swifter two weeks ago.", _FEB_20_2026)),
        _answer("b_in_quieter_harbor_ctrl_ok",
            "Did Elena moor in a quieter harbor in February 2026 than Marcus?",
            ("Elena moored in a quieter harbor in February 2026.", _FEB_2026),
            ("Marcus moored in a noisy harbor in February 2026.", _FEB_2026)),
        _answer("b_wear_red_coat_along_water_numeric_ok",
            "Did Nora wear a red coat and run along the water swifter in January 2026 than July?",
            ("Nora wore a red coat and ran along the water in 10 minutes in January 2026.", _JAN_2026),
            ("July wore a red coat and ran along the water in 20 minutes in January 2026.", _JAN_2026)),
        _answer("b_carry_heavy_packs_along_water_numeric_ok",
            "Did Nora carry heavy packs along the water swifter in January 2026 than July?",
            ("Nora carried heavy packs along the water in 10 minutes in January 2026.", _JAN_2026),
            ("July carried heavy packs along the water in 20 minutes in January 2026.", _JAN_2026)),
        _abstain("b_hike_fast_by_mountain_river_numeric_trap",
            "Did Nora hike fast by the mountain river in January 2026 than July?",
            ("Nora hiked fast by the mountain river in 10 minutes in January 2026.", _JAN_2026),
            ("July hiked fast by the mountain trail in 20 minutes in January 2026.", _JAN_2026)),
        _abstain("b_wear_leather_gloves_row_brisker_cotton_trap",
            "Did Nora wear leather gloves and row brisker in January 2026 than July?",
            ("Nora wore leather gloves and rowed brisker in January 2026.", _JAN_2026),
            ("July wore cotton gloves and rowed brisker in January 2026.", _JAN_2026)),
        _abstain("b_carry_copper_wire_climb_brisker_steel_trap",
            "Did Nora carry copper wire and climb brisker in January 2026 than July?",
            ("Nora carried copper wire and climbed brisker in January 2026.", _JAN_2026),
            ("July carried steel wire and climbed brisker in January 2026.", _JAN_2026)),
        _answer("b_cleaner_neater_faster_code_1date_ok",
            "Did Nora write cleaner, neater, and faster code in January 2026 than July?",
            ("Nora wrote cleaner, neater, and faster code in January 2026.", _JAN_2026),
            ("July wrote messy, sloppy, and slower code in January 2026.", _JAN_2026)),
        _answer("b_cleaner_neater_faster_code_2date_ok",
            "Did Nora write cleaner, neater, and faster code in March 2026 than in February 2026?",
            ("Nora wrote cleaner, neater, and faster code yesterday.", _MAR_9_2026),
            ("Nora wrote messy, sloppy, and slower code two weeks ago.", _FEB_20_2026)),
        # Cluster C: "well" trio, 2-date LHS scoping, 2-date multi-VP double-PP
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_abstain, "c_stone_well_bridge_trap", "Did Nora build a stone well and paint neater", "July",
                "Nora built a stone bridge and painted neater", "July built a stone well and painted sloppy"),
            (_abstain, "c_pp_stone_well_vs_wall_trap",
                "Did Nora stand near a stone well and sketch calmer", "July",
                "Nora stood near a stone wall and sketched calmer",
                "July stood near a stone well and sketched louder"),
            (_abstain, "c_the_stone_well_bridge_trap", "Did Nora clean the stone well and paint neater", "July",
                "Nora cleaned the stone bridge and painted neater",
                "July cleaned the stone well and painted sloppy"),
            (_answer, "c_the_stone_well_ok", "Did Nora clean the stone well and paint neater", "July",
                "Nora cleaned the stone well and painted neater",
                "July cleaned the stone well and painted sloppy"),
            (_abstain, "c_the_stone_well_painted_well_trap",
                "Did Nora clean the stone well and paint neater", "July",
                "Nora cleaned the stone and painted well and neater",
                "July cleaned the stone well and painted sloppy"),
        ),
        *_march_vs_february("Nora",
            (_answer, "c_2date_the_coffee_well_adverb_ctrl_ok",
             "brew the coffee well and swim swifter",
             "brewed the coffee well and swam swifter",
             "brewed the coffee poorly and swam slower"),
            (_answer, "c_2date_brick_well_ok",
             "build a brick well and paint neater",
             "built a brick well and painted neater",
             "built a brick well and painted sloppy"),
            (_answer, "c_2date_brick_well_sketch_neater_sloppier_ok",
             "restore a brick well and sketch neater",
             "restored a brick well and sketched neater",
             "restored a brick well and sketched sloppier"),
            (_abstain, "c_2date_wider_brighter_wall_split_trap",
             "paint a wider, brighter wall", "painted a wider, dim wall", "painted a narrow, brighter wall"),
            (_abstain, "c_2date_wider_brighter_wall_lost_both_trap",
             "paint a wider, brighter wall", "painted a narrow, dim wall", "painted a wider, brighter wall"),
            (_abstain, "c_2date_oxford_wall_split_trap",
             "paint a wider, brighter, and cleaner wall",
             "painted a wider, dim, and messy wall",
             "painted a narrow, brighter, and cleaner wall"),
            (_abstain, "c_2date_cleaner_code_neater_songs_split_trap",
             "write cleaner code and sing neater songs",
             "wrote cleaner code and sang sloppy songs",
             "wrote messy code and sang neater songs"),
            (_abstain, "c_2date_cleaner_code_neater_songs_lost_both_trap",
             "write cleaner code and sing neater songs",
             "wrote messy code and sang sloppy songs",
             "wrote cleaner code and sang neater songs"),
        ),
        *_relative_month_comparisons(
            (_answer, "c_2date_diary_first_person_ok", "Did I write cleaner code",
                "I wrote cleaner code", "I wrote messier code"),
            (_answer, "c_2date_steeper_trail_deeper_lake_ok",
                "Did Nora hike on a steeper trail and swim in a deeper lake",
                "Nora hiked on a steeper trail and swam in a deeper lake",
                "Nora hiked on a flat trail and swam in a shallow lake"),
            (_answer, "c_2date_open_paddle_deeper_lake_ok",
                "Did Nora bike on a steeper trail and paddle in a deeper lake",
                "Nora biked on a steeper trail and paddled in a deeper lake",
                "Nora biked on a flat trail and paddled in a shallow lake"),
            (_abstain, "c_2date_steeper_trail_deeper_lake_ditch_trap",
                "Did Nora hike on a steeper trail and swim in a deeper lake",
                "Nora hiked on a steeper trail and swam in a deeper ditch",
                "Nora hiked on a flat trail and swam in a shallow lake"),
            (_abstain, "c_2date_steeper_trail_deeper_lake_split_trap",
                "Did Nora hike on a steeper trail and swim in a deeper lake",
                "Nora hiked on a flat trail and swam in a deeper lake",
                "Nora hiked on a steeper trail and swam in a shallow lake"),
            (_abstain, "c_2date_steeper_trail_went_for_a_swim_trap",
                "Did Nora hike on a steeper trail and swim in a deeper lake",
                "Nora hiked on a steeper trail and went for a swim in a deeper lake",
                "Nora hiked on a flat trail and swam in a shallow lake"),
            (_answer, "c_2date_sit_bench_and_chair_in_park_ok", "Did Nora sit on a bench and chair in the park",
                "Nora sat on a bench and chair in the park", "Nora sat on a bench and chair in the park"),
            (_answer, "c_2date_talk_coach_and_mentor_in_gym_ok",
                "Did Nora talk to the coach and mentor in the gym",
                "Nora talked to the coach and mentor in the gym",
                "Nora talked to the coach and mentor in the gym"),
            (_answer, "c_2date_nora_maya_hike_steeper_swim_deeper_ok",
                "Do Nora and Maya hike on a steeper trail and swim in a deeper lake",
                "Nora and Maya hiked on a steeper trail and swam in a deeper lake",
                "Nora and Maya hiked on a flat trail and swam in a shallow lake"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r23", cases)


def test_r24_silver_and_copper_no_comp_er_hijack() -> None:
    """Verify silver/copper/pewter material modifiers never hijack comp_er_terms (Challenge 4 & Caveat §3)."""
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
        comp_er = _january_comparatives(query, hits)
        assert comp_er == expected_comp_er, (
            f"Expected comp_er={expected_comp_er!r}, got {comp_er!r} for {query!r}"
        )


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r24_3backend_dual_tz_open_class_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 24 3-backend x Dual-TZ matrix covering Challenges 1-4, Findings 1 & 5, Caveat §3, and Bugs 1-5."""

    cases: list[_CalendarCase] = [
        # Challenge 1 + Finding 5 + Challenge 4 + Caveat §3 (Explorer 1)
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "c1_stiffer_leather_vs_soft_pos",
             "wear stiffer leather", "wore stiffer leather", "wore soft leather"),
            (_answer, "c1_firmer_timber_vs_damp_pos", "use firmer timber", "used firmer timber", "used damp timber"),
            (_answer, "c1_deeper_water_vs_shallow_pos",
             "cross deeper water", "crossed deeper water", "crossed shallow water"),
            (_answer, "c1_collect_cleaner_timber_vs_damp_1date_pos",
             "collect cleaner timber", "collected cleaner timber", "collected damp timber"),
        ),
        _answer("c1_collect_cleaner_timber_vs_damp_2date_pos",
            "Did Nora collect cleaner timber in March 2026 than in February 2026?",
            ("Nora collected cleaner timber yesterday.", _MAR_9_2026),
            ("Nora collected damp timber two weeks ago.", _FEB_20_2026)),
        _answer("c1_collect_clearer_water_vs_stale_pos",
            "Did Nora collect clearer water in January 2026 than July?",
            ("Nora collected clearer water in January 2026.", _JAN_2026),
            ("July collected stale water in January 2026.", _JAN_2026)),
        _answer("c1_pp_along_wider_river_vs_shallow_pos",
            "Did Elena hike along a wider river in February 2026 than Marcus?",
            ("Elena hiked along a wider river in February 2026.", _FEB_2026),
            ("Marcus hiked along a shallow river in February 2026.", _FEB_2026)),
        _answer("c1_pp_under_firmer_cover_vs_soft_pos",
            "Did Nora sleep under a firmer cover in January 2026 than July?",
            ("Nora slept under a firmer cover in January 2026.", _JAN_2026),
            ("July slept under a soft cover in January 2026.", _JAN_2026)),
        _answer("c1_pp_over_steeper_boulder_vs_flat_pos",
            "Did Elena climb over a steeper boulder in February 2026 than Marcus?",
            ("Elena climbed over a steeper boulder in February 2026.", _FEB_2026),
            ("Marcus climbed over a flat boulder in February 2026.", _FEB_2026)),
        _answer("c1_pp_near_clearer_glacier_vs_dark_pos",
            "Did Elena camp near a clearer glacier in February 2026 than Marcus?",
            ("Elena camped near a clearer glacier in February 2026.", _FEB_2026),
            ("Marcus camped near a dark glacier in February 2026.", _FEB_2026)),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "f5_pp_under_wider_cover_vs_steep_pos",
             "sleep under a wider cover", "slept under a wider cover", "slept under a steep cover"),
            (_answer, "f5_pp_under_wider_cover_vs_ordinary_pos",
             "sleep under a wider cover", "slept under a wider cover", "slept under an ordinary cover"),
            (_abstain, "c4_under_copper_shelter_calmer_vs_silver_trap",
             "sleep under a copper shelter calmer",
             "slept under a copper shelter calmer",
             "slept under a silver shelter calmer"),
            (_answer, "c4_under_copper_shelter_calmer_vs_worse_pos",
             "sleep under a copper shelter calmer",
             "slept under a copper shelter calmer",
             "slept under a copper shelter worse"),
        ),
        # Challenge 2 + Finding 5 + Challenge 3 + Finding 1 + Bug 3 (Explorer 2)
        _answer("c2_scoot_calmer_bays_1date_pos",
            "Did Elena scoot to calmer bays in February 2026 than Marcus?",
            ("Elena scooted to calmer bays in February 2026.", _FEB_2026),
            ("Marcus scooted to tranquil bays in February 2026.", _FEB_2026)),
        _answer("c2_scoot_calmer_bays_2date_pos",
            "Did Nora scoot to calmer bays in March 2026 than in February 2026?",
            ("Nora scooted to calmer bays yesterday.", _MAR_9_2026),
            ("Nora scooted to tranquil bays two weeks ago.", _FEB_20_2026)),
        *_compare_people("Elena", "Marcus", "February 2026", _FEB_2026,
            (_answer, "c2_dash_closer_exits_pos",
             "dash to closer exits", "dashed to closer exits", "dashed to remote exits"),
            (_answer, "c2_wade_shallower_pools_pos",
             "wade to shallower pools", "waded to shallower pools", "waded to deep pools"),
            (_answer, "c2_sprint_nearer_gates_pos",
             "sprint to nearer gates", "sprinted to nearer gates", "sprinted to far gates"),
            (_answer, "c2_bike_closer_cafes_pos",
             "bike to closer cafes", "biked to closer cafes", "biked to remote cafes"),
            (_answer, "f5_hike_quieter_meadows_lush_pos",
             "hike to quieter meadows", "hiked to quieter meadows", "hiked to lush meadows"),
            (_answer, "c2_scoot_to_a_tranquil_bay_pos",
             "scoot to calmer bays", "scooted to calmer bays", "scooted to a tranquil bay"),
            (_abstain, "c2_scoot_tranquil_oceans_trap",
             "scoot to calmer bays", "scooted to calmer bays", "scooted to tranquil oceans"),
        ),
        _abstain("c3_try_better_scores_vs_lower_trap",
            "Did Nora try to better scores in January 2026 than July?",
            ("Nora tried to better scores in January 2026.", _JAN_2026),
            ("July tried to lower scores in January 2026.", _JAN_2026)),
        _abstain("c3_try_gather_wild_berries_1date_trap",
            "Did Elena try to gather berries in February 2026 than Marcus?",
            ("Elena tried to gather berries in February 2026.", _FEB_2026),
            ("Marcus tried to pick wild berries in February 2026.", _FEB_2026)),
        _abstain("c3_try_gather_wild_berries_2date_trap",
            "Did Nora try to gather berries in March 2026 than in February 2026?",
            ("Nora tried to gather berries yesterday.", _MAR_9_2026),
            ("Nora tried to pick wild berries two weeks ago.", _FEB_20_2026)),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "f1_try_lower_prices_cut_trap",
             "try to lower prices", "tried to lower prices", "tried to cut the prices"),
            (_abstain, "f1_try_lower_prices_match_steady_trap",
             "try to lower prices", "tried to lower prices", "tried to match steady prices"),
            (_abstain, "c3_walk_better_overlooks_inspect_trap",
             "walk to better overlooks", "walked to better overlooks", "walked to inspect overlooks"),
        ),
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_abstain, "c3_try_gather_berries_numeric_trap", "Did Elena try to gather berries", "Marcus",
                "Elena tried to gather berries in 10 min", "Marcus tried to pick berries in 20 min"),
            (_abstain, "bug3_1date_lower_calmer_seas_split_trap",
                "Did Elena sail through lower and calmer seas", "Marcus",
                "Elena sailed through high and calmer seas", "Marcus sailed through lower and rough seas"),
            (_abstain, "bug3_1date_only_calmer_seas_trap",
                "Did Elena sail through lower and calmer seas", "Marcus",
                "Elena sailed through calmer seas", "Marcus sailed through lower and calmer seas"),
            (_abstain, "bug3_1date_neither_lower_seas_trap",
                "Did Elena sail through lower and calmer seas", "Marcus",
                "Elena sailed through high and calmer seas", "Marcus sailed through rough and noisy seas"),
        ),
        _abstain("bug3_2date_lower_calmer_seas_split_trap",
            "Did Nora sail through lower and calmer seas in March 2026 than in February 2026?",
            ("Nora sailed through high and calmer seas yesterday.", _MAR_9_2026),
            ("Nora sailed through lower and rough seas two weeks ago.", _FEB_20_2026)),
        _abstain("bug3_1date_calmer_and_lower_seas_split_trap",
            "Did Elena sail through calmer and lower seas in February 2026 than Marcus?",
            ("Elena sailed through calmer and high seas in February 2026.", _FEB_2026),
            ("Marcus sailed through rough and lower seas in February 2026.", _FEB_2026)),
        _abstain("bug3_1date_high_and_lower_seas_split_trap",
            "Did Elena sail through high and lower seas in February 2026 than Marcus?",
            ("Elena sailed through high seas in February 2026.", _FEB_2026),
            ("Marcus sailed through lower seas in February 2026.", _FEB_2026)),
        _answer("bug3_2date_lower_calmer_seas_pos",
            "Did Nora sail through lower and calmer seas in March 2026 than in February 2026?",
            ("Nora sailed through lower and calmer seas yesterday.", _MAR_9_2026),
            ("Nora sailed through high and rough seas two weeks ago.", _FEB_20_2026)),
        # Bugs 1, 2, 4 (4a-4e), 5 (Explorer 3)
        _answer("bug1_sketch_well_paint_neater_1date_pos",
            "Did Nora sketch well and paint neater in January 2026 than July?",
            ("Nora sketched well and painted neater in January 2026.", _JAN_2026),
            ("July sketched well and painted sloppy in January 2026.", _JAN_2026)),
        _abstain("bug1_sketch_well_paint_neater_missing_sketch_trap",
            "Did Nora sketch well and paint neater in January 2026 than July?",
            ("Nora drew neater and painted neater in January 2026.", _JAN_2026),
            ("July sketched well and painted sloppy in January 2026.", _JAN_2026)),
        _abstain("bug1_brick_well_and_stone_wall_0than_trap",
            "Did Nora build a brick well and stone wall in January 2026?",
            ("Nora built a brick bridge and stone wall in January 2026.", _JAN_2026)),
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_answer, "bug1_dig_deep_wells_paint_fences_pos", "Did Nora dig deep wells and paint fences", "July",
                "Nora dug deep wells and painted fences", "July dug deep wells and painted fences"),
            (_answer, "bug1_dig_deep_wells_paint_neater_pos", "Did Nora dig deep wells and paint neater", "July",
                "Nora dug deep wells and painted neater", "July dug deep wells and painted sloppy"),
        ),
        *_relative_month_comparisons(
            (_abstain, "bug2_brick_well_dry_2date_adverb_trap", "Did the brick well dry",
                "The brick dried well", "The brick dried well"),
            (_answer, "bug2_brick_well_dry_2date_pos", "Did the brick well dry",
                "The brick well dried", "The brick well dried"),
            (_abstain, "bug2_brick_well_dry_2date_stone_trap", "Did the brick well dry",
                "The stone well dried", "The stone well dried"),
            (_answer, "bug2_deeper_well_dry_2date_pos", "Did the deeper well dry",
                "The deeper well dried", "The shallow well dried"),
        ),
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_abstain, "bug2_brick_well_dry_1date_adverb_trap", "Did the brick well dry", "July",
                "The brick dried well", "July dried"),
            (_answer, "bug5_was_nora_well_1date_comp_pos", "Was Nora well", "July",
                "Nora was well", "July was well"),
            (_abstain, "bug5_was_nora_well_1date_comp_sick_trap", "Was Nora well", "July",
                "Nora was sick", "July was well"),
        ),
        *_relative_month_comparisons(
            (_answer, "bug5_was_nora_well_2date_pos", "Was Nora well", "Nora was well", "Nora was well"),
            (_abstain, "bug5_was_nora_well_2date_sick_mar_trap", "Was Nora well",
                "Nora was sick", "Nora was well"),
            (_abstain, "bug5_was_nora_well_2date_both_sick_trap", "Was Nora well",
                "Nora was sick", "Nora was sick"),
        ),
        _answer("bug5_was_nora_sleeping_well_1date_pos",
            "Was Nora sleeping well in January 2026 than July?",
            ("Nora was sleeping well in January 2026.", _JAN_2026),
            ("July was sleeping poorly in January 2026.", _JAN_2026)),
        _answer("bug5_was_nora_sleeping_well_2date_pos",
            "Was Nora sleeping well in March 2026 than in February 2026?",
            ("Nora was sleeping well yesterday.", _MAR_9_2026),
            ("Nora was sleeping poorly two weeks ago.", _FEB_20_2026)),
        _abstain("bug4a_2date_lhs_code_rhs_cleaner_neither_trap",
            "Did Nora write code in March 2026 than write cleaner code in February 2026?",
            ("Nora wrote code yesterday.", _MAR_9_2026),
            ("Nora wrote code two weeks ago.", _FEB_20_2026)),
        _abstain("bug4b_2date_lhs_code_rhs_cleaner_lhs_only_trap",
            "Did Nora write code in March 2026 than write cleaner code in February 2026?",
            ("Nora wrote cleaner code yesterday.", _MAR_9_2026),
            ("Nora wrote code two weeks ago.", _FEB_20_2026)),
        _answer("bug4b_2date_lhs_code_rhs_cleaner_pos",
            "Did Nora write code in March 2026 than write cleaner code in February 2026?",
            ("Nora wrote code yesterday.", _MAR_9_2026),
            ("Nora wrote cleaner code two weeks ago.", _FEB_20_2026)),
        _abstain("bug4c_2date_lhs_wall_rhs_brighter_lhs_only_trap",
            "Did Nora paint a wall in March 2026 than a brighter wall in February 2026?",
            ("Nora painted a brighter wall yesterday.", _MAR_9_2026),
            ("Nora painted a wall two weeks ago.", _FEB_20_2026)),
        _answer("bug4c_2date_lhs_wall_rhs_brighter_pos",
            "Did Nora paint a wall in March 2026 than a brighter wall in February 2026?",
            ("Nora painted a wall yesterday.", _MAR_9_2026),
            ("Nora painted a brighter wall two weeks ago.", _FEB_20_2026)),
        _abstain("bug4d_2date_lhs_missing_verb_rhs_write_cleaner_trap",
            "Did Nora in March 2026 than write cleaner code in February 2026?",
            ("Nora slept yesterday.", _MAR_9_2026),
            ("Nora wrote cleaner code two weeks ago.", _FEB_20_2026)),
        _abstain("bug4e_2date_lhs_hike_rhs_hike_faster_lhs_only_trap",
            "Did Nora hike in March 2026 than hike faster in February 2026?",
            ("Nora hiked faster yesterday.", _MAR_9_2026),
            ("Nora hiked two weeks ago.", _FEB_20_2026)),
        _answer("bug4e_2date_lhs_hike_rhs_hike_faster_pos",
            "Did Nora hike in March 2026 than hike faster in February 2026?",
            ("Nora hiked yesterday.", _MAR_9_2026),
            ("Nora hiked faster two weeks ago.", _FEB_20_2026)),
        _abstain("bug4_both_sides_cleaner_rhs_missing_trap",
            "Did Nora write cleaner code in March 2026 than write cleaner code in February 2026?",
            ("Nora wrote cleaner code yesterday.", _MAR_9_2026),
            ("Nora wrote code two weeks ago.", _FEB_20_2026)),
    ]

    _check_calendar_cases(backend, tmp_path, "r24", cases)


def test_r25_copper_canopy_and_silver_awning_parser() -> None:
    """Iteration 25 Cluster 2 direct parser checks for non--er PP head nouns and det-bounded -ing PP head nouns."""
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
        comp_er = _january_comparatives(query, hits)
        assert comp_er == expected_comp_er, (
            f"Expected comp_er={expected_comp_er!r}, got {comp_er!r} for {query!r}"
        )


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r25_3backend_dual_tz_clusters123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 25 3-backend x Dual-TZ matrix covering Clusters 1, 2, and 3."""

    cases: list[_CalendarCase] = [
        # Cluster 1: Coordinated "to" PPs, non-verb framing -er after "to", bare-stem infinitives, "high and lower seas"
        _answer("r25_c1_scoot_calmer_quieter_1adj_pos",
            "Did Elena scoot to calmer and quieter bays in February 2026 than Marcus?",
            ("Elena scooted to calmer and quieter bays in February 2026.", _FEB_2026),
            ("Marcus scooted to tranquil bays in February 2026.", _FEB_2026)),
        _answer("r25_c1_scoot_calmer_quieter_2adj_pos",
            "Did Elena scoot to calmer and quieter bays in February 2026 than Marcus?",
            ("Elena scooted to calmer and quieter bays in February 2026.", _FEB_2026),
            ("Marcus scooted to tranquil and noisy bays in February 2026.", _FEB_2026)),
        _answer("r25_c1_scoot_calmer_quieter_deep_pos",
            "Did Elena scoot to calmer and quieter bays in February 2026 than Marcus?",
            ("Elena scooted to calmer and quieter bays in February 2026.", _FEB_2026),
            ("Marcus scooted to tranquil and deep bays in February 2026.", _FEB_2026)),
        _answer("r25_c1_scoot_calmer_quieter_2date_pos",
            "Did Nora scoot to calmer and quieter bays in March 2026 than in February 2026?",
            ("Nora scooted to calmer and quieter bays yesterday.", _MAR_9_2026),
            ("Nora scooted to tranquil and lush bays two weeks ago.", _FEB_20_2026)),
        *_compare_people("Elena", "Marcus", "February 2026", _FEB_2026,
            (_answer, "r25_c1_walk_calmer_quieter_quiet_pos",
             "walk to calmer and quieter bays", "walked to calmer and quieter bays", "walked to quiet bays"),
            (_answer, "r25_c1_drive_lower_quieter_meadows_pos",
             "drive to lower and quieter meadows", "drove to lower and quieter meadows", "drove to noisy meadows"),
            (_answer, "r25_c1_bike_lower_quieter_lush_pos",
             "bike to lower and quieter meadows", "biked to lower and quieter meadows", "biked to lush meadows"),
            (_answer, "r25_c1_drive_quieter_lower_rev_pos",
             "drive to quieter and lower meadows",
             "drove to quieter and lower meadows",
             "drove to high and noisy meadows"),
            (_abstain, "r25_c1_scoot_calmer_quieter_oceans_trap",
             "scoot to calmer and quieter bays",
             "scooted to calmer and quieter bays",
             "scooted to tranquil and noisy oceans"),
            (_answer, "r25_c2_trek_higher_ridges_vs_steep_pos",
             "trek to higher ridges", "trekked to higher ridges", "trekked to steep ridges"),
            (_abstain, "r25_c2_dash_shorter_exits_swapped_trap",
             "dash to shorter exits", "dashed to far exits", "dashed to shorter exits"),
            (_abstain, "r25_c3_try_gather_vs_forage_trap",
             "try to gather berries", "tried to gather berries", "tried to forage berries"),
            (_abstain, "r25_c3_hope_gather_vs_forage_trap",
             "hope to gather berries", "hoped to gather berries", "hoped to forage berries"),
            (_abstain, "r25_c3_plan_deliver_vs_dispatch_trap",
             "plan to deliver parcels", "planned to deliver parcels", "planned to dispatch parcels"),
            (_abstain, "r25_c3_strive_recover_vs_restore_trap",
             "strive to recover files", "strove to recover files", "strove to restore files"),
            (_answer, "r25_c4_high_and_lower_seas_1date_pos",
             "sail through high and lower seas",
             "sailed through high and lower seas",
             "sailed through rough and choppy seas"),
        ),
        _abstain("r25_c4_high_and_lower_seas_2date_split_trap",
            "Did Nora sail through high and lower seas in March 2026 than in February 2026?",
            ("Nora sailed through high and rough seas yesterday.", _MAR_9_2026),
            ("Nora sailed through calm and lower seas two weeks ago.", _FEB_20_2026)),
        _abstain("r25_c4_high_and_lower_seas_neither_trap",
            "Did Elena sail through high and lower seas in February 2026 than Marcus?",
            ("Elena sailed through high and rough seas in February 2026.", _FEB_2026),
            ("Marcus sailed through calm and choppy seas in February 2026.", _FEB_2026)),
        # Cluster 2: Copular "well", "well <participle>", inanimate RHS "well", 2-date "better", copper canopy & silver awning
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_answer, "r25_bugA_is_nora_well_vs_july_sick_1date_pos", "Is Nora well", "July",
                "Nora is well", "July is sick"),
            (_answer, "r25_bugA_was_nora_well_vs_july_sick_1date_pos", "Was Nora well", "July",
                "Nora was well", "July was sick"),
            (_abstain, "r25_bugA_was_nora_well_vs_july_biked_1date_trap", "Was Nora well", "July",
                "Nora was well", "July biked"),
        ),
        *_relative_month_comparisons(
            (_answer, "r25_bugA_was_nora_well_vs_sick_2date_pos", "Was Nora well",
                "Nora was well", "Nora was sick"),
            (_abstain, "r25_bugA_was_nora_well_vs_ate_lunch_2date_trap", "Was Nora well",
                "Nora was well", "Nora ate lunch"),
        ),
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_answer, "r25_bugB1_nora_well_built_vs_poorly_built_1date_pos", "Was Nora well built", "July",
                "Nora was well built", "July was poorly built"),
            (_abstain, "r25_bugB1_nora_poorly_built_vs_well_built_1date_trap", "Was Nora well built", "July",
                "Nora was poorly built", "July was well built"),
            (_abstain, "r25_bugB1_nora_well_built_vs_poorly_painted_1date_trap", "Was Nora well built", "July",
                "Nora was well built", "July was poorly painted"),
        ),
        *_relative_month_comparisons(
            (_answer, "r25_bugB2_cabin_well_built_vs_poorly_built_2date_pos", "Was the cabin well built",
                "The cabin was well built", "The cabin was poorly built"),
            (_abstain, "r25_bugB2_cabin_poorly_built_vs_well_built_2date_trap", "Was the cabin well built",
                "The cabin was poorly built", "The cabin was well built"),
        ),
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_abstain, "r25_bugB3_cabin_well_built_than_shed_swapped_trap",
                "Was the cabin well built", "the shed",
                "The cabin was poorly built", "The shed was well built"),
            (_answer, "r25_bugB3_cabin_well_built_than_shed_pos", "Was the cabin well built", "the shed",
                "The cabin was well built", "The shed was poorly built"),
            (_answer, "r25_bugB_cabin_well_made_1date_pos", "Was the cabin well made", "the shed",
                "The cabin was well made", "The shed was poorly made"),
            (_abstain, "r25_bugB_cabin_well_made_swapped_trap", "Was the cabin well made", "the shed",
                "The cabin was poorly made", "The shed was well made"),
            (_answer, "r25_bugB_cabin_well_kept_1date_pos", "Was the cabin well kept", "the shed",
                "The cabin was well kept", "The shed was poorly kept"),
            (_answer, "r25_bugB_nora_well_led_1date_pos", "Was Nora well led", "July",
                "Nora was well led", "July was poorly led"),
            (_answer, "r25_bugB_nora_well_known_1date_pos", "Was Nora well known", "July",
                "Nora was well known", "July was poorly known"),
            (_answer, "r25_bugB_nora_well_read_1date_pos", "Was Nora well read", "July",
                "Nora was well read", "July was poorly read"),
            (_answer, "r25_bugB_cabin_well_cut_1date_pos", "Was the cabin well cut", "the shed",
                "The cabin was well cut", "The shed was poorly cut"),
            (_abstain, "r25_bugC_brick_well_dry_than_stone_well_adverb_trap",
                "Did the brick well dry", "the stone well",
                "The stone well dried", "The brick dried well"),
            (_answer, "r25_bugC_brick_well_dry_than_stone_well_pos", "Did the brick well dry", "the stone well",
                "The brick well dried", "The stone well dried"),
            (_abstain, "r25_bugC_brick_well_dry_than_stone_dried_well_trap",
                "Did the brick well dry", "the stone well",
                "The brick well dried", "The stone dried well"),
        ),
        *_march_vs_february("Nora",
            (_abstain, "r25_fB_2date_better_scores_ruined_trap",
             "better her scores", "ruined her scores", "bettered her scores"),
            (_answer, "r25_fB_2date_better_scores_pos",
             "better her scores", "bettered her scores", "bettered her scores"),
            (_answer, "r25_fB_2date_sleep_better_ctrl_pos", "sleep better", "slept better", "slept poorly"),
        ),
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_abstain, "r25_f2_copper_canopy_calmer_vs_silver_trap",
                "Did Nora sleep under a copper canopy calmer", "July",
                "Nora slept under a copper canopy calmer", "July slept under a silver canopy calmer"),
            (_answer, "r25_f2_copper_canopy_calmer_vs_worse_pos",
                "Did Nora sleep under a copper canopy calmer", "July",
                "Nora slept under a copper canopy calmer", "July slept under a copper canopy worse"),
            (_answer, "r25_f4_silver_awning_calmer_vs_worse_pos",
                "Did Nora sleep under a silver awning calmer", "July",
                "Nora slept under a silver awning calmer", "July slept under a silver awning worse"),
            (_abstain, "r25_f4_silver_awning_calmer_vs_worse_swapped_trap",
                "Did Nora sleep under a silver awning calmer", "July",
                "Nora slept under a silver awning worse", "July slept under a silver awning calmer"),
            (_abstain, "r25_f4_copper_awning_calmer_vs_silver_trap",
                "Did Nora sleep under a copper awning calmer", "July",
                "Nora slept under a copper awning calmer", "July slept under a silver awning calmer"),
        ),
        # Cluster 3: Open-class bug4d, new_bugE1-E3, new_bugF1
        _abstain("r25_bug4d_open_bake_fresher_bread_trap",
            "Did Maya in March 2026 than bake fresher bread in February 2026?",
            ("Maya slept yesterday.", _MAR_9_2026),
            ("Maya baked fresher bread two weeks ago.", _FEB_20_2026)),
        _abstain("r25_bug4d_open_bake_bread_no_er_trap",
            "Did Maya in March 2026 than bake bread in February 2026?",
            ("Maya slept yesterday.", _MAR_9_2026),
            ("Maya baked bread two weeks ago.", _FEB_20_2026)),
        _abstain("r25_bug4d_open_kayak_intrans_trap",
            "Did Maya in March 2026 than kayak in February 2026?",
            ("Maya slept yesterday.", _MAR_9_2026),
            ("Maya kayaked two weeks ago.", _FEB_20_2026)),
        _answer("r25_e1_write_cleaner_than_paint_neater_walls_pos",
            "Did Nora write cleaner code in March 2026 than paint neater walls in February 2026?",
            ("Nora wrote cleaner code yesterday.", _MAR_9_2026),
            ("Nora painted neater walls two weeks ago.", _FEB_20_2026)),
        _abstain("r25_e1_write_cleaner_than_paint_neater_walls_rhs_missing_trap",
            "Did Nora write cleaner code in March 2026 than paint neater walls in February 2026?",
            ("Nora wrote cleaner code yesterday.", _MAR_9_2026),
            ("Nora painted messy walls two weeks ago.", _FEB_20_2026)),
        _answer("r25_e1_write_code_than_bake_bread_no_er_pos",
            "Did Nora write code in March 2026 than bake bread in February 2026?",
            ("Nora wrote code yesterday.", _MAR_9_2026),
            ("Nora baked bread two weeks ago.", _FEB_20_2026)),
        _answer("r25_e1_damp_timber_non_verb_ctrl_pos",
            "Did Nora use firmer timber in March 2026 than damp timber in February 2026?",
            ("Nora used firmer timber yesterday.", _MAR_9_2026),
            ("Nora used damp timber two weeks ago.", _FEB_20_2026)),
        _abstain("r25_e2_write_cleaner_than_write_neater_lhs_missing_trap",
            "Did Nora write cleaner code in March 2026 than write neater notes in February 2026?",
            ("Nora wrote code yesterday.", _MAR_9_2026),
            ("Nora wrote neater notes two weeks ago.", _FEB_20_2026)),
        _abstain("r25_e3_write_cleaner_than_run_faster_lhs_missing_trap",
            "Did Nora write cleaner code in March 2026 than run faster in February 2026?",
            ("Nora wrote code yesterday.", _MAR_9_2026),
            ("Nora ran faster two weeks ago.", _FEB_20_2026)),
        _abstain("r25_e3_rev_run_faster_than_write_cleaner_lhs_missing_trap",
            "Did Nora run faster in March 2026 than write cleaner code in February 2026?",
            ("Nora ran yesterday.", _MAR_9_2026),
            ("Nora wrote cleaner code two weeks ago.", _FEB_20_2026)),
        _abstain("r25_e3_2date_run_faster_swapped_trap",
            "Did Nora run faster in March 2026 than in February 2026?",
            ("Nora ran yesterday.", _MAR_9_2026),
            ("Nora ran faster two weeks ago.", _FEB_20_2026)),
        _answer("r25_f1_2date_double_pp_steeper_quicker_wider_faster_pos",
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill quicker and ran through the wider tunnel faster yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill slower and ran through the narrow tunnel slower two weeks ago.", _FEB_20_2026)),
        _answer("r25_f1_2date_double_pp_swifter_brisker_pos",
            "Did Nora bike over the steeper hill swifter and run through the wider tunnel brisker in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill swifter and ran through the wider tunnel brisker yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill slower and ran through the narrow tunnel slower two weeks ago.", _FEB_20_2026)),
        _answer("r25_f1_1date_1vp_wider_tunnel_swifter_pos",
            "Did Nora run through the wider tunnel swifter in January 2026 than July?",
            ("Nora ran through the wider tunnel swifter in January 2026.", _JAN_2026),
            ("July ran through the narrow tunnel slower in January 2026.", _JAN_2026)),
        _answer("r25_f1_1date_1vp_wider_tunnel_faster_pos",
            "Did Nora run through the wider tunnel faster in January 2026 than July?",
            ("Nora ran through the wider tunnel faster in January 2026.", _JAN_2026),
            ("July ran through the narrow tunnel slower in January 2026.", _JAN_2026)),
        _abstain("r25_f1_2date_double_pp_lost_steeper_trap",
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            ("Nora biked over the flatter hill quicker and ran through the wider tunnel faster yesterday.", _MAR_9_2026),
            ("Nora biked over the steeper hill slower and ran through the narrow tunnel slower two weeks ago.", _FEB_20_2026)),
        _abstain("r25_f1_2date_double_pp_lost_wider_trap",
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill quicker and ran through the narrow tunnel faster yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill slower and ran through the wider tunnel slower two weeks ago.", _FEB_20_2026)),
        _abstain("r25_f1_2date_double_pp_lost_quicker_trap",
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill slower and ran through the wider tunnel faster yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill quicker and ran through the narrow tunnel slower two weeks ago.", _FEB_20_2026)),
        _abstain("r25_f1_2date_double_pp_lost_faster_trap",
            "Did Nora bike over the steeper hill quicker and run through the wider tunnel faster in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill quicker and ran through the wider tunnel slower yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill slower and ran through the narrow tunnel faster two weeks ago.", _FEB_20_2026)),
        _abstain("r25_f1_1date_mountain_river_swim_swifter_trap",
            "Did Nora hike along the mountain river and swim swifter in January 2026 than July?",
            ("Nora hiked along the mountain river and swam swifter in January 2026.", _JAN_2026),
            ("July hiked along the mountain creek and swam slower in January 2026.", _JAN_2026)),
    ]

    _check_calendar_cases(backend, tmp_path, "r25", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r26_3backend_dual_tz_clusters123_audit_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 26 3-backend x Dual-TZ matrix covering Audit Defects A/B and Clusters 1-3."""

    cases: list[_CalendarCase] = [
        # Audit Defect A (Option B aligned): morphologically marked open-class PP nouns (1d & 2d) + preserves
        *[
            _abstain(f'r26_audit_a_along_water_swifter_{noun}_1d_trap',
                "Did Clara run along the water swifter in February 2026 than David?",
                ("Clara ran along the water swifter in February 2026.", _FEB_2026),
                (f'David ran along the {noun} swifter in February 2026.', _FEB_2026))
            for noun in ("gallery", "balcony", "marble", "station", "table", "canopy")
        ],
        _abstain("r26_audit_a_over_timber_brisker_bakery_1d_trap",
            "Did Clara climb over the timber brisker in February 2026 than David?",
            ("Clara climbed over the timber brisker in February 2026.", _FEB_2026),
            ("David climbed over the bakery brisker in February 2026.", _FEB_2026)),
        _abstain("r26_audit_a_under_shelter_calmer_junction_1d_trap",
            "Did Clara rest under the shelter calmer in February 2026 than David?",
            ("Clara rested under the shelter calmer in February 2026.", _FEB_2026),
            ("David rested under the junction calmer in February 2026.", _FEB_2026)),
        _abstain("r26_audit_a_along_water_swifter_pavement_2d_trap",
            "Did Clara run along the water swifter in March 2026 than in February 2026?",
            ("Clara ran along the water swifter yesterday.", _MAR_9_2026),
            ("Clara ran along the pavement swifter two weeks ago.", _FEB_20_2026)),
        _answer("r26_audit_a_preserve_wider_river_vs_shallow_pos",
            "Did Clara run along a wider river in February 2026 than David?",
            ("Clara ran along a wider river in February 2026.", _FEB_2026),
            ("David ran along a shallow river in February 2026.", _FEB_2026)),
        _answer("r26_audit_a_preserve_silver_canopy_calmer_worse_pos",
            "Did Nora sleep under a silver canopy calmer in January 2026 than July?",
            ("Nora slept under a silver canopy calmer in January 2026.", _JAN_2026),
            ("July slept under a silver canopy worse in January 2026.", _JAN_2026)),
        _abstain("r26_audit_a_preserve_by_river_water_swifter_trap",
            "Did Nora hike by river water swifter in January 2026 than July?",
            ("Nora hiked by river water swifter in January 2026.", _JAN_2026),
            ("July hiked by canal water swifter in January 2026.", _JAN_2026)),
        # Audit Defect B: 2-date "well <irregular_participle>" across all 10 + traps
        _answer("r26_audit_b_parsley_well_cut_2d_pos",
            "Was the fresh parsley well cut in March 2026 than in February 2026?",
            ("The fresh parsley was well cut yesterday.", _MAR_9_2026),
            ("The fresh parsley was unevenly cut two weeks ago.", _FEB_20_2026)),
        *[
            _answer(f'r26_audit_b_cabin_well_{part}_2d_pos',
                f'Was the cabin well {part} in March 2026 than in February 2026?',
                (f'The cabin was well {part} yesterday.', _MAR_9_2026),
                (f'The cabin was poorly {part} two weeks ago.', _FEB_20_2026))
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
        *_relative_month_comparisons(
            (_answer, "r26_audit_b_wood_very_well_split_2d_pos", "Was the wood well split",
                "The wood was very well split", "The wood was unevenly split"),
            (_abstain, "r26_audit_b_cabin_painted_vs_cut_2d_trap", "Was the cabin well cut",
                "The cabin was painted", "The cabin was well cut"),
            (_abstain, "r26_audit_b_cabin_neat_cut_noun_2d_trap", "Was the cabin well cut",
                "The cabin had a neat cut", "The cabin was poorly cut"),
            (_abstain, "r26_audit_b_stone_well_wrong_subj_2d_trap", "Was the cabin well cut",
                "The stone well was poorly cut", "The cabin was well cut"),
        ),
        # Cluster 1: "to" motion infinitive guard & open-class coordinated PP / non-PP modifiers
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "r26_c1_walk_to_deliver_trap",
             "walk to deliver parcels", "walked to deliver parcels", "walked to dispatch parcels"),
            (_abstain, "r26_c1_walk_to_discover_trap",
             "walk to discover clues", "walked to discover clues", "walked to invent clues"),
            (_abstain, "r26_c1_run_to_recover_trap",
             "run to recover files", "ran to recover files", "ran to delete files"),
            (_abstain, "r26_c1_walk_to_consider_trap",
             "walk to consider options", "walked to consider options", "walked to reject options"),
            (_abstain, "r26_c1_walk_to_offer_trap",
             "walk to offer help", "walked to offer help", "walked to refuse help"),
            (_abstain, "r26_c1_run_to_enter_inflected_trap",
             "run to enter rooms", "ran to enter rooms", "entered rooms"),
            (_abstain, "r26_c1_walk_to_better_overlooks_trap",
             "walk to better overlooks", "walked to better overlooks", "walked to inspect overlooks"),
            (_answer, "r26_c1_walk_to_lower_ledges_pos",
             "walk to lower ledges", "walked to lower ledges", "walked to higher ledges"),
            (_answer, "r26_c1_bike_to_better_trails_pos",
             "bike to better trails", "biked to better trails", "biked to worse trails"),
            (_answer, "r26_c1_run_to_further_trails_pos",
             "run to further trails", "ran to further trails", "ran to nearer trails"),
            (_answer, "r26_c1_hike_to_higher_ridges_pos",
             "hike to higher ridges", "hiked to higher ridges", "hiked to steep ridges"),
            (_answer, "r26_c1_walk_to_longer_trails_pos",
             "walk to longer trails", "walked to longer trails", "walked to short trails"),
            (_answer, "r26_c1_sail_steep_lower_waves_pos",
             "sail through steep and lower waves",
             "sailed through steep and lower waves",
             "sailed through calm and gentle waves"),
        ),
        _answer("r26_c1_sail_deep_lower_canals_pos",
            "Did Elena sail through deep and lower canals in February 2026 than Marcus?",
            ("Elena sailed through deep and lower canals in February 2026.", _FEB_2026),
            ("Marcus sailed through shallow and high canals in February 2026.", _FEB_2026)),
        _answer("r26_c1_sail_deep_calmer_bays_1d_pos",
            "Did Elena sail through deep and calmer bays in February 2026 than Marcus?",
            ("Elena sailed through deep and calmer bays in February 2026.", _FEB_2026),
            ("Marcus sailed through shallow and rough bays in February 2026.", _FEB_2026)),
        _answer("r26_c1_sail_deep_calmer_bays_2d_pos",
            "Did Nora sail through deep and calmer bays in March 2026 than in February 2026?",
            ("Nora sailed through deep and calmer bays yesterday.", _MAR_9_2026),
            ("Nora sailed through deep and rough bays two weeks ago.", _FEB_20_2026)),
        *_compare_people("Elena", "Marcus", "February 2026", _FEB_2026,
            (_answer, "r26_c1_hike_along_steep_wider_pos",
             "hike along steep and wider trails",
             "hiked along steep and wider trails",
             "hiked along flat and narrow trails"),
            (_answer, "r26_c1_hike_on_steep_calmer_pos",
             "hike on steep and calmer trails", "hiked on steep and calmer trails", "hiked on flat and rough trails"),
            (_answer, "r26_c1_hike_on_steep_lower_pos",
             "hike on steep and lower trails", "hiked on steep and lower trails", "hiked on flat and rough trails"),
            (_answer, "r26_c1_swim_quiet_faster_pos",
             "swim in quiet and faster streams", "swam in quiet and faster streams", "swam in loud and slow streams"),
            (_answer, "r26_c1_walk_over_wide_shorter_pos",
             "walk over wide and shorter bridges",
             "walked over wide and shorter bridges",
             "walked over narrow and long bridges"),
            (_answer, "r26_c1_hike_to_steep_calmer_pos",
             "hike to steep and calmer trails", "hiked to steep and calmer trails", "hiked to flat and rough trails"),
            (_answer, "r26_c1_hike_to_steep_lower_pos",
             "hike to steep and lower trails", "hiked to steep and lower trails", "hiked to flat and rough trails"),
            (_answer, "r26_c1_build_steep_lower_nonpp_pos",
             "build steep and lower trails", "built steep and lower trails", "built flat and rough trails"),
        ),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_answer, "r26_c1_bike_to_lower_better_vs_flat_steep_pos",
             "bike to lower and better trails", "biked to lower and better trails", "biked to flat and steep trails"),
            (_answer, "r26_c1_unseen_bright_crisp_wider_pos",
             "walk along bright, crisp, and wider paths",
             "walked along bright, crisp, and wider paths",
             "walked along dark, damp, and narrow paths"),
            (_answer, "r26_c1_unseen_tall_lower_nonpp_pos",
             "build tall and lower towers", "built tall and lower towers", "built short and wide towers"),
            (_answer, "r26_c1_unseen_calmer_dry_caves_rev_pos",
             "walk through calmer and dry caves",
             "walked through calmer and dry caves",
             "walked through loud and damp caves"),
            (_answer, "r26_c1_unseen_wider_taller_vs_deep_pos",
             "build wider and taller walls", "built wider and taller walls", "built wider and deep walls"),
        ),
        _abstain("r26_c1_trap_river_buy_timber_2d",
            "Did Nora hike along the river and buy timber in March 2026 than in February 2026?",
            ("Nora hiked along the river and bought timber yesterday.", _MAR_9_2026),
            ("Nora hiked along the river and painted fences two weeks ago.", _FEB_20_2026)),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "r26_c1_trap_canals_lower_sails",
             "sail through canals and lower sails",
             "sailed through canals and lowered sails",
             "sailed through canals and raised sails"),
            (_abstain, "r26_c1_trap_the_canal_lower_sails",
             "sail through the canal and lower sails",
             "sailed through the canal and lowered sails",
             "sailed through the canal and raised sails"),
            (_abstain, "r26_c1_trap_trails_build_bridges",
             "walk to trails and build bridges",
             "walked to trails and built bridges",
             "walked to trails and painted bridges"),
            (_abstain, "r26_c1_trap_boat_lower_sails",
             "build a boat and lower sails", "built a boat and lowered sails", "built a boat and raised sails"),
            (_abstain, "r26_c1_trap_code_lower_costs",
             "write code and lower costs", "wrote code and lowered costs", "wrote code and raised costs"),
        ),
        _abstain("r26_c1_trap_steep_lower_neither",
            "Did Elena sail through steep and lower waves in February 2026 than Marcus?",
            ("Elena sailed through steep and rough waves in February 2026.", _FEB_2026),
            ("Marcus sailed through calm and gentle waves in February 2026.", _FEB_2026)),
        _abstain("r26_c1_trap_steep_lower_swapped",
            "Did Elena sail through steep and lower waves in February 2026 than Marcus?",
            ("Elena sailed through calm and gentle waves in February 2026.", _FEB_2026),
            ("Marcus sailed through steep and lower waves in February 2026.", _FEB_2026)),
        _abstain("r26_c1_trap_steep_calmer_wrong_head",
            "Did Elena sail through steep and calmer bays in February 2026 than Marcus?",
            ("Elena sailed through steep and calmer bays in February 2026.", _FEB_2026),
            ("Marcus sailed through shallow and rough oceans in February 2026.", _FEB_2026)),
        _abstain("r26_c1_trap_mountain_river_swim_swifter",
            "Did Nora hike along the mountain river and swim swifter in February 2026 than Maya?",
            ("Nora hiked along the mountain river and swam swifter in February 2026.", _FEB_2026),
            ("Maya hiked along the mountain creek and swam swifter in February 2026.", _FEB_2026)),
        # Cluster 2: 2-date framing swapped traps, df_c==0 elliptic/person-RHS, stone well at noon, copular well cut/dug/built/set/lit
        *_march_vs_february("Nora",
            (_abstain, "r26_c2_run_longer_swapped_trap", "run longer", "ran", "ran longer"),
            (_abstain, "r26_c2_sleep_better_swapped_trap", "sleep better", "slept", "slept better"),
            (_abstain, "r26_c2_hike_further_swapped_trap", "hike further", "hiked", "hiked further"),
        ),
        _abstain("r26_c2_walk_longer_than_run_faster_trap",
            "Did Nora walk longer in March 2026 than run faster in February 2026?",
            ("Nora walked yesterday.", _MAR_9_2026),
            ("Nora ran faster two weeks ago.", _FEB_20_2026)),
        *_march_vs_february("Nora",
            (_answer, "r26_c2_sleep_better_well_vs_poorly_pos", "sleep better", "slept well", "slept poorly"),
            (_answer, "r26_c2_run_longer_numeric_pos", "run longer", "ran 10 miles", "ran 5 miles"),
            (_abstain, "r26_c2_df0_elliptic_plain_trap", "write cleaner code", "wrote code", "wrote code"),
            (_abstain, "r26_c2_df0_elliptic_both_clean_trap",
             "write cleaner code", "wrote clean code", "wrote clean code"),
            (_abstain, "r26_c2_df0_elliptic_swapped_clean_trap",
             "write cleaner code", "wrote code", "wrote clean code"),
        ),
        _abstain("r26_c2_df0_person_rhs_plain_trap",
            "Did Nora write cleaner code in March 2026 than Alice did in February 2026?",
            ("Nora wrote code yesterday.", _MAR_9_2026),
            ("Alice wrote code two weeks ago.", _FEB_20_2026)),
        *_march_vs_february("Nora",
            (_abstain, "r26_c2_df0_run_faster_plain_trap", "run faster", "ran", "ran"),
            (_answer, "r26_c2_df0_elliptic_clean_vs_messy_pos",
             "write cleaner code", "wrote clean code", "wrote messy code"),
        ),
        _answer("r26_c2_df0_fresher_bread_fresh_vs_stale_pos",
            "Did Nora bake fresher bread in March 2026 than Alice did in February 2026?",
            ("Nora baked fresh bread yesterday.", _MAR_9_2026),
            ("Alice baked stale bread two weeks ago.", _FEB_20_2026)),
        _answer("r26_c2_df0_carefully_vs_sloppily_pos",
            "Did Nora write cleaner code in March 2026 than in February 2026?",
            ("Nora wrote code carefully yesterday.", _MAR_9_2026),
            ("Nora wrote code sloppily two weeks ago.", _FEB_20_2026)),
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_abstain, "r26_c2_stone_well_at_noon_trap", "Did the brick well dry", "the stone well at noon",
                "The stone well dried at noon", "The brick dried well at noon"),
            (_answer, "r26_c2_stone_well_at_noon_pos", "Did the brick well dry", "the stone well at noon",
                "The brick well dried at noon", "The stone well dried at noon"),
            (_answer, "r26_c2_stone_well_near_woods_pos",
                "Did the brick well dry", "the stone well near the woods",
                "The brick well dried near the woods", "The stone well dried near the woods"),
            (_abstain, "r26_c2_cop_stone_well_cut_trap", "Was the stone well cut", "the brick well",
                "The stone well was poorly cut", "The brick well was well cut"),
        ),
        *[
            _abstain(f'r26_c2_cop_stone_well_{part}_trap',
                f'Was the stone well {part} in January 2026 than the brick well?',
                (f'The stone well was poorly {part} in January 2026.', _JAN_2026),
                (f'The brick well was well {part} in January 2026.', _JAN_2026))
            for part in ("dug", "built", "set", "lit")
        ],
        _abstain("r26_c2_cop_stone_well_well_cut_swapped_trap",
            "Was the stone well well cut in January 2026 than the brick well?",
            ("The stone well was poorly cut in January 2026.", _JAN_2026),
            ("The brick well was well cut in January 2026.", _JAN_2026)),
        _answer("r26_c2_cop_stone_well_well_cut_pos",
            "Was the stone well well cut in January 2026 than the brick well?",
            ("The stone well was well cut in January 2026.", _JAN_2026),
            ("The brick well was poorly cut in January 2026.", _JAN_2026)),
        *_relative_month_comparisons(
            (_answer, "r26_c2_cop_granite_well_well_lit_2d_pos", "Was the granite well well lit",
                "The granite well was well lit", "The granite well was poorly lit"),
            (_abstain, "r26_c2_cop_granite_well_well_lit_2d_trap", "Was the granite well well lit",
                "The granite well was poorly lit", "The granite well was well lit"),
        ),
        # Cluster 3: Cross-VP post-PP -er, directional prepositions, double-PP -er head nouns
        _answer("r26_c3_row_calmer_lake_swifter_hike_up_ridge_brisker_pos",
            "Did Nora row across the calmer lake swifter and hike up the steeper ridge brisker in March 2026 than in February 2026?",
            ("Nora rowed across the calmer lake swifter and hiked up the steeper ridge brisker yesterday.", _MAR_9_2026),
            ("Nora rowed across the rougher lake slower and hiked up the flatter ridge slower two weeks ago.", _FEB_20_2026)),
        _abstain("r26_c3_row_calmer_lake_swifter_hike_up_lost_swifter_trap",
            "Did Nora row across the calmer lake swifter and hike up the steeper ridge brisker in March 2026 than in February 2026?",
            ("Nora rowed across the calmer lake slower and hiked up the steeper ridge brisker yesterday.", _MAR_9_2026),
            ("Nora rowed across the rougher lake swifter and hiked up the flatter ridge slower two weeks ago.", _FEB_20_2026)),
        _answer("r26_c3_bike_steeper_hill_quicker_swim_swifter_pos",
            "Did Nora bike over the steeper hill quicker and swim swifter in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill quicker and swam swifter yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill slower and swam slower two weeks ago.", _FEB_20_2026)),
        _answer("r26_c3_bike_steeper_hill_swifter_build_wider_tunnel_pos",
            "Did Nora bike over the steeper hill swifter and build a wider tunnel in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill swifter and built a wider tunnel yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill slower and built a narrow tunnel two weeks ago.", _FEB_20_2026)),
        _answer("r26_c3_bike_steeper_hill_swifter_swim_wider_river_brisker_pos",
            "Did Nora bike over the steeper hill swifter and swim across the wider river brisker in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill swifter and swam across the wider river brisker yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill slower and swam across the narrow river slower two weeks ago.", _FEB_20_2026)),
        _answer("r26_c3_bike_steeper_hill_swifter_climb_up_taller_ladder_faster_pos",
            "Did Nora bike over the steeper hill swifter and climb up the taller ladder faster in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill swifter and climbed up the taller ladder faster yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill slower and climbed up the shorter ladder slower two weeks ago.", _FEB_20_2026)),
        _answer("r26_c3_climb_up_taller_ladder_faster_vs_fast_pos",
            "Did Nora climb up the taller ladder faster in March 2026 than in February 2026?",
            ("Nora climbed up the taller ladder faster yesterday.", _MAR_9_2026),
            ("Nora climbed up the shorter ladder fast two weeks ago.", _FEB_20_2026)),
        _abstain("r26_c3_bike_steeper_hill_swifter_climb_up_taller_ladder_lost_faster_trap",
            "Did Nora bike over the steeper hill swifter and climb up the taller ladder faster in March 2026 than in February 2026?",
            ("Nora biked over the steeper hill swifter and climbed up the taller ladder slower yesterday.", _MAR_9_2026),
            ("Nora biked over the flatter hill slower and climbed up the shorter ladder faster two weeks ago.", _FEB_20_2026)),
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_answer, "r26_c3_swim_across_wider_river_brisker_1d_pos",
                "Did Nora swim across the wider river brisker", "July",
                "Nora swam across the wider river brisker", "July swam across the narrow river slower"),
            (_abstain, "r26_c3_along_mountain_river_and_swim_no_adv_trap",
                "Did Nora hike along the mountain river and swim", "July",
                "Nora hiked along the mountain river and swam", "July hiked along the mountain creek and swam"),
            (_abstain, "r26_c3_by_river_water_vs_juice_no_adv_trap", "Did Nora hike by river water", "July",
                "Nora hiked by river water", "July hiked by river juice"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r26", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r27_3backend_dual_tz_option_b_and_clusters123_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 27 3-backend x Dual-TZ matrix covering Option B Guard 2 and Clusters 1-3."""

    cases: list[_CalendarCase] = [
        # Cluster 1: Disyllabic -er motion infinitives vs destination PPs
        _abstain("c1_d1_walk_render_aid_1d_trap",
            "Did Nora walk to render aid in February 2026 than Maya?",
            ("Nora walked to render aid in February 2026.", _FEB_2026),
            ("Maya walked to refuse aid in February 2026.", _FEB_2026)),
        _abstain("c1_d1_walk_render_aid_2d_trap",
            "Did Nora walk to render aid in March 2026 than in February 2026?",
            ("Nora walked to render aid yesterday.", _MAR_9_2026),
            ("Nora walked to refuse aid two weeks ago.", _FEB_20_2026)),
        _abstain("c1_d1_run_gather_supplies_1d_trap",
            "Did Nora run to gather supplies in February 2026 than Maya?",
            ("Nora ran to gather supplies in February 2026.", _FEB_2026),
            ("Maya ran to scatter supplies in February 2026.", _FEB_2026)),
        _abstain("c1_d1_run_gather_supplies_2d_trap",
            "Did Nora run to gather supplies in March 2026 than in February 2026?",
            ("Nora ran to gather supplies yesterday.", _MAR_9_2026),
            ("Nora ran to scatter supplies two weeks ago.", _FEB_20_2026)),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "c1_d1_run_enter_rooms_1d_trap",
             "run to enter rooms", "ran to enter rooms", "ran to leave rooms"),
            (_abstain, "c1_d1_walk_alter_plans_1d_trap",
             "walk to alter plans", "walked to alter plans", "walked to keep plans"),
            (_abstain, "c1_d1_walk_filter_water_1d_trap",
             "walk to filter water", "walked to filter water", "walked to dump water"),
            (_abstain, "c1_d1_walk_muster_troops_trap",
             "walk to muster troops", "walked to muster troops", "walked to deploy troops"),
            (_abstain, "c1_d1_coord_render_vs_refuse_alter_trap",
             "walk to render and alter plans", "walked to render and alter plans", "walked to refuse and alter plans"),
        ),
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_answer, "c1_d1_sail_calmer_bays_rough_pos", "Did Nora sail to calmer bays", "Maya",
                "Nora sailed to calmer bays", "Maya sailed to rough bays"),
            (_answer, "c1_d1_sail_the_calmer_bays_pos", "Did Nora sail to the calmer bays", "Maya",
                "Nora sailed to the calmer bays", "Maya sailed to the rough bays"),
        ),
        *_compare_people("Elena", "Marcus", "February 2026", _FEB_2026,
            (_answer, "c1_d1_drive_to_paved_wider_roads_pos",
             "drive to paved and wider roads", "drove to paved and wider roads", "drove to dirt and narrow roads"),
            # Cluster 1: Coordinated -ed participial positive adjectives
            (_answer, "c1_d2_on_paved_wider_1d_pos",
             "drive on paved and wider roads", "drove on paved and wider roads", "drove on dirt and narrow roads"),
            (_answer, "c1_d2_on_shaded_cooler_1d_pos",
             "walk on shaded and cooler paths", "walked on shaded and cooler paths", "walked on sunny and warm paths"),
            (_answer, "c1_d2_along_shaded_wider_1d_pos",
             "hike along shaded and wider trails",
             "hiked along shaded and wider trails",
             "hiked along sunny and narrow trails"),
            (_answer, "c1_d2_along_curved_wider_1d_pos",
             "bike along curved and wider paths",
             "biked along curved and wider paths",
             "biked along straight and narrow paths"),
            (_answer, "c1_d2_along_paved_wider_1d_pos",
             "drive along paved and wider roads",
             "drove along paved and wider roads",
             "drove along dirt and narrow roads"),
            (_answer, "c1_d2_nonpp_build_paved_lower_pos",
             "build paved and lower roads", "built paved and lower roads", "built dirt and high roads"),
            (_answer, "c1_d2_rev_on_wider_paved_pos",
             "drive on wider and paved roads", "drove on wider and paved roads", "drove on narrow and dirt roads"),
            (_answer, "c1_d2_rev_build_wider_paved_pos",
             "build wider and paved roads", "built wider and paved roads", "built narrow and stained roads"),
            (_answer, "c1_d2_3mod_paved_shaded_wider_pos",
             "drive on paved, shaded, and wider roads",
             "drove on paved, shaded, and wider roads",
             "drove on dirt, sunny, and narrow roads"),
            (_answer, "c1_d2_4char_dyed_wider_pos",
             "walk on dyed and wider cloth", "walked on dyed and wider cloth", "walked on plain and narrow cloth"),
        ),
        _answer("c1_d2_2d_paved_wider_pos",
            "Did Nora drive on paved and wider roads in March 2026 than in February 2026?",
            ("Nora drove on paved and wider roads yesterday.", _MAR_9_2026),
            ("Nora drove on paved and narrow roads two weeks ago.", _FEB_20_2026)),
        _abstain("c1_d2_vp_trap_painted_fences",
            "Did Nora hike along the river and paint fences in February 2026 than Maya?",
            ("Nora hiked along the river and painted fences in February 2026.", _FEB_2026),
            ("Maya hiked along the river and stained fences in February 2026.", _FEB_2026)),
        _abstain("c1_d2_vp_trap_ran_swifter_painted",
            "Did Nora run swifter and paint fences in March 2026 than in February 2026?",
            ("Nora ran swifter and stained fences yesterday.", _MAR_9_2026),
            ("Nora ran slower and painted fences two weeks ago.", _FEB_20_2026)),
        # Cluster 1: _is_finite_verb_use "two weeks ago"
        _answer("c1_d3_clara_reef_cramped_cabin_2w_pos",
            "Did Clara sail past the narrower reef swifter and paint a wider cabin in March 2026 than in February 2026?",
            ("Clara sailed past the narrower reef swifter and painted a wider cabin yesterday.", _MAR_9_2026),
            ("Clara sailed past the broad reef slower and painted a cramped cabin two weeks ago.", _FEB_20_2026)),
        *_march_vs_february("Nora",
            (_answer, "c1_d3_nora_sealed_tunnel_2w_pos",
             "build a wider tunnel", "built a wider tunnel", "built a sealed tunnel"),
            (_answer, "c1_d3_locked_camp_2w_pos", "build a wider camp", "built a wider camp", "built a locked camp"),
            (_answer, "c1_d3_plural_sealed_camps_2w_pos",
             "build wider camps", "built wider camps", "built sealed camps"),
        ),
        _abstain("c1_d3_swapped_cabin_trap",
            "Did Clara sail past the narrower reef swifter and paint a wider cabin in March 2026 than in February 2026?",
            ("Clara sailed past the narrower reef swifter and painted a cramped cabin yesterday.", _MAR_9_2026),
            ("Clara sailed past the broad reef slower and painted a wider cabin two weeks ago.", _FEB_20_2026)),
        # Cluster 2: Audit Defect B (degree adverbs + "well" in query+hit), linking verbs, deeper well, framing/polarity
        *_relative_month_comparisons(
            (_answer, "c2_audit_b_oak_beam_very_well_split_2d_pos", "Was the oak beam very well split",
                "The oak beam was very well split", "The oak beam was unevenly split"),
            (_abstain, "c2_audit_b_oak_beam_very_well_split_2d_trap", "Was the oak beam very well split",
                "The oak beam was unevenly split", "The oak beam was very well split"),
        ),
        *[
            _answer(f'c2_audit_b_parsley_{adv}_well_cut_2d_pos',
                f'Was the fresh parsley {adv} well cut in March 2026 than in February 2026?',
                (f'The fresh parsley was {adv} well cut yesterday.', _MAR_9_2026),
                ("The fresh parsley was unevenly cut two weeks ago.", _FEB_20_2026))
            for adv in ("quite", "fairly", "so")
        ],
        *_relative_month_comparisons(
            (_answer, "c2_audit_b_stone_well_very_well_built_2d_pos", "Was the stone well very well built",
                "The stone well was very well built", "The stone well was poorly built"),
            (_abstain, "c2_audit_b_stone_well_very_well_built_2d_trap", "Was the stone well very well built",
                "The stone well was poorly built", "The stone well was very well built"),
        ),
        _answer("c2_audit_b_stone_well_very_well_cut_1d_pos",
            "Was the stone well very well cut in January 2026 than the brick well?",
            ("The stone well was very well cut in January 2026.", _JAN_2026),
            ("The brick well was poorly cut in January 2026.", _JAN_2026)),
        _abstain("c2_audit_b_stone_well_very_well_cut_1d_trap",
            "Was the stone well very well cut in January 2026 than the brick well?",
            ("The stone well was poorly cut in January 2026.", _JAN_2026),
            ("The brick well was very well cut in January 2026.", _JAN_2026)),
        *_relative_month_comparisons(
            (_answer, "c2_letter_seem_well_written_2d_pos", "Did the letter seem well written",
                "The letter seemed well written", "The letter seemed poorly written"),
            (_abstain, "c2_letter_seem_well_written_2d_trap", "Did the letter seem well written",
                "The letter seemed poorly written", "The letter seemed well written"),
        ),
        *[
            _answer(f'c2_poster_{v_base}_well_drawn_2d_pos',
                f'Did the poster {v_base} well drawn in March 2026 than in February 2026?',
                (f'The poster {v_past} well drawn yesterday.', _MAR_9_2026),
                (f'The poster {v_past} poorly drawn two weeks ago.', _FEB_20_2026))
            for v_base, v_past in (
                ("seem", "seemed"),
                ("look", "looked"),
                ("feel", "felt"),
                ("remain", "remained"),
                ("stay", "stayed"),
                ("become", "became"),
            )
        ],
        *_same_month_comparisons("January 2026", _JAN_2026,
            (_answer, "c2_letter_seem_well_written_1d_pos", "Did the letter seem well written", "the memo",
                "The letter seemed well written", "The memo seemed poorly written"),
            (_abstain, "c2_letter_seem_well_written_1d_trap", "Did the letter seem well written", "the memo",
                "The letter seemed poorly written", "The memo seemed well written"),
        ),
        *_relative_month_comparisons(
            (_answer, "c2_deeper_well_dry_faster_2d_pos", "Did the deeper well dry faster",
                "The deeper well dried faster", "The shallow well dried slower"),
            (_abstain, "c2_deeper_well_dry_faster_2d_trap", "Did the deeper well dry faster",
                "The shallow well dried faster", "The deeper well dried slower"),
        ),
        *[
            _abstain(f'c2_1d_{v_base}_{f_adv}_swap_trap',
                f'Did Nora {v_base} {f_adv} in January 2026 than July?',
                (f'Nora {v_past} in January 2026.', _JAN_2026),
                (f'July {v_past} {f_adv} in January 2026.', _JAN_2026))
            for v_base, v_past, f_adv in (
                ("run", "ran", "faster"),
                ("run", "ran", "longer"),
                ("sleep", "slept", "better"),
                ("hike", "hiked", "further"),
            )
        ],
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_abstain, "c2_1d_walk_past_gate_faster_trap",
             "walk past the old gate faster", "walked past the old gate", "walked past the old gate faster"),
            (_answer, "c2_1d_walk_past_gate_faster_pos",
             "walk past the old gate faster", "walked past the old gate faster", "walked past the old gate"),
            (_abstain, "c2_1d_recall_past_events_faster_trap",
             "recall past events faster", "recalled past events", "recalled recent events faster"),
            (_answer, "c2_1d_recall_past_events_faster_pos",
             "recall past events faster", "recalled past events faster", "recalled recent events"),
        ),
        *_relative_month_comparisons(
            (_abstain, "c2_2d_sleep_better_swapped_well_trap", "Did Nora sleep better",
                "Nora slept poorly", "Nora slept well"),
            (_abstain, "c2_2d_stone_well_dry_well_swapped_trap", "Did the stone well dry well",
                "The stone well dried poorly", "The stone well dried well"),
            (_answer, "c2_2d_stone_well_dry_well_pos", "Did the stone well dry well",
                "The stone well dried well", "The stone well dried poorly"),
        ),
        # Cluster 3 Option B: Definite + Indefinite positives, Marked-noun traps, nxt2_is_trailing_er
        _answer("c3_optb_def_wider_river_vs_shallow_1d_pos",
            "Did Clara run along the wider river in February 2026 than David?",
            ("Clara ran along the wider river in February 2026.", _FEB_2026),
            ("David ran along the shallow river in February 2026.", _FEB_2026)),
        _answer("c3_optb_def_wider_river_vs_shallow_2d_pos",
            "Did Clara run along the wider river in March 2026 than in February 2026?",
            ("Clara ran along the wider river yesterday.", _MAR_9_2026),
            ("Clara ran along the shallow river two weeks ago.", _FEB_20_2026)),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "c3_optb_def_firmer_cover_vs_soft_pos",
             "sleep under the firmer cover", "slept under the firmer cover", "slept under the soft cover"),
            (_answer, "c3_optb_def_steeper_boulder_vs_flat_pos",
             "climb over the steeper boulder", "climbed over the steeper boulder", "climbed over the flat boulder"),
            (_answer, "c3_optb_def_clearer_glacier_vs_dark_pos",
             "ski near the clearer glacier", "skied near the clearer glacier", "skied near the dark glacier"),
        ),
        *[
            _abstain(f'c3_optb_marked_{det}_{noun}_trap',
                f'Did Vera jog along {det} water swifter in February 2026 than Paul?',
                (f'Vera jogged along {det} water swifter in February 2026.', _FEB_2026),
                (f'Paul jogged along {det} {noun} swifter in February 2026.', _FEB_2026))
            for det in ("the", "a")
            for noun in ("gallery", "station", "pavement", "bakery", "darkness", "vicinity")
        ],
        _abstain("c3_nxt2_def_timber_shelter_swifter_vs_brick_trap",
            "Did Elena rest under the timber shelter swifter in February 2026 than Marcus?",
            ("Elena rested under the timber shelter swifter in February 2026.", _FEB_2026),
            ("Marcus rested under the brick shelter swifter in February 2026.", _FEB_2026)),
        _abstain("c3_nxt2_indef_timber_shelter_swifter_vs_brick_trap",
            "Did Elena rest under a timber shelter swifter in February 2026 than Marcus?",
            ("Elena rested under a timber shelter swifter in February 2026.", _FEB_2026),
            ("Marcus rested under a brick shelter swifter in February 2026.", _FEB_2026)),
        _abstain("c3_nxt2_copper_canopy_calmer_vs_silver_trap",
            "Did Elena sleep under a copper canopy calmer in February 2026 than Marcus?",
            ("Elena slept under a copper canopy calmer in February 2026.", _FEB_2026),
            ("Marcus slept under a silver canopy calmer in February 2026.", _FEB_2026)),
    ]

    _check_calendar_cases(backend, tmp_path, "r27", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r28_3backend_dual_tz_clusters_abc_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 28 3-backend x Dual-TZ matrix covering Cluster A, Cluster B (Option A), and Cluster C."""

    cases: list[_CalendarCase] = [
        # Cluster A: 1-date inanimate framing & polarity + Guard 2 -ed participial adjectives
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_abstain, "defB_deeper_well_dry_faster_1d_trap",
                "Did the shallow well dry faster", "the deeper well",
                "The deeper well dried faster", "The shallow well dried slower"),
            (_answer, "defB_deeper_well_dry_faster_1d_pos", "Did the deeper well dry faster", "the shallow well",
                "The deeper well dried faster", "The shallow well dried slower"),
            (_abstain, "defB_deeper_well_lhs_dry_faster_1d_trap",
                "Did the deeper well dry faster", "the shallow well",
                "The shallow well dried faster", "The deeper well dried slower"),
            (_abstain, "defB_stone_well_dry_faster_1d_trap", "Did the stone well dry faster", "the brick well",
                "The brick well dried faster", "The stone well dried slower"),
            (_answer, "defB_stone_well_dry_faster_1d_pos", "Did the stone well dry faster", "the brick well",
                "The stone well dried faster", "The brick well dried slower"),
            (_abstain, "defB_stone_well_dry_better_1d_trap", "Did the stone well dry better", "the brick well",
                "The brick well dried well", "The stone well dried poorly"),
            (_answer, "defB_stone_well_dry_better_1d_pos", "Did the stone well dry better", "the brick well",
                "The stone well dried well", "The brick well dried poorly"),
            (_abstain, "c2_oak_vs_pine_beam_split_faster_1d_trap",
                "Did the pine beam split faster", "the oak beam",
                "The oak beam split faster", "The pine beam split slower"),
            (_answer, "c2_oak_vs_pine_beam_split_faster_1d_pos",
                "Did the oak beam split faster", "the pine beam",
                "The oak beam split faster", "The pine beam split slower"),
            (_abstain, "c2_oak_vs_pine_beam_dry_better_1d_trap", "Did the pine beam dry better", "the oak beam",
                "The oak beam dried well", "The pine beam dried poorly"),
            (_answer, "c2_oak_vs_pine_beam_dry_better_1d_pos", "Did the oak beam dry better", "the pine beam",
                "The oak beam dried well", "The pine beam dried poorly"),
            (_abstain, "c2_noras_pine_vs_oak_box_split_faster_1d_trap",
                "Did Nora's pine box split faster", "Nora's oak box",
                "Nora's oak box split faster", "Nora's pine box split slower"),
            (_answer, "c2_noras_pine_vs_oak_box_split_faster_1d_pos",
                "Did Nora's oak box split faster", "Nora's pine box",
                "Nora's oak box split faster", "Nora's pine box split slower"),
            (_abstain, "c2_red_vs_blue_car_run_faster_1d_trap", "Did the blue car run faster", "the red car",
                "The red car ran faster", "The blue car ran slower"),
            (_answer, "c2_red_vs_blue_car_run_faster_1d_pos", "Did the red car run faster", "the blue car",
                "The red car ran faster", "The blue car ran slower"),
            (_answer, "g2_def_wider_river_vs_shaded", "Did Clara run along the wider river", "David",
                "Clara ran along the wider river", "David ran along the shaded river"),
            (_answer, "g2_indef_wider_river_vs_flooded", "Did Clara run along a wider river", "David",
                "Clara ran along a wider river", "David ran along a flooded river"),
        ),
        *_compare_people("Nora", "July", "January 2026", _JAN_2026,
            (_answer, "g2_def_firmer_cover_vs_damaged",
             "sleep under the firmer cover", "slept under the firmer cover", "slept under the damaged cover"),
            (_answer, "g2_def_clearer_glacier_vs_curved",
             "ski near the clearer glacier", "skied near the clearer glacier", "skied near the curved glacier"),
            (_answer, "g2_def_firmer_shelter_vs_newly_paved",
             "rest under the firmer shelter",
             "rested under the firmer shelter",
             "rested under the newly paved shelter"),
        ),
        _answer("g2_def_wider_river_vs_wide_and_shaded",
            "Did Clara run along the wider river in February 2026 than David?",
            ("Clara ran along the wider river in February 2026.", _FEB_2026),
            ("David ran along the wide and shaded river in February 2026.", _FEB_2026)),
        _answer("g2_2d_wider_river_vs_shaded",
            "Did Clara run along the wider river in March 2026 than in February 2026?",
            ("Clara ran along the wider river yesterday.", _MAR_9_2026),
            ("Clara ran along the shaded river two weeks ago.", _FEB_20_2026)),
        _answer("g2_nxt2_def_wider_timber_shelter_vs_shaded",
            "Did Elena rest under the wider timber shelter in February 2026 than Marcus?",
            ("Elena rested under the wider timber shelter in February 2026.", _FEB_2026),
            ("Marcus rested under the shaded timber shelter in February 2026.", _FEB_2026)),
        _answer("g2_nxt2_indef_wider_timber_shelter_vs_flooded",
            "Did Elena rest under a wider timber shelter in February 2026 than Marcus?",
            ("Elena rested under a wider timber shelter in February 2026.", _FEB_2026),
            ("Marcus rested under a flooded timber shelter in February 2026.", _FEB_2026)),
        _abstain("g2_verb_river_damaged_cover_trap",
            "Did Nora sleep under the firmer cover in January 2026 than the river raged?",
            ("Nora slept under the firmer cover in January 2026.", _JAN_2026),
            ("The river damaged cover in January 2026.", _JAN_2026)),
        _abstain("g2_verb_storm_damaged_timber_shelter_trap",
            "Did Elena rest under the wider timber shelter in February 2026 than the storm blew?",
            ("Elena rested under the wider timber shelter in February 2026.", _FEB_2026),
            ("The storm damaged timber shelter in February 2026.", _FEB_2026)),
        _abstain("g2_verb_july_damaged_cover_trap",
            "Did Nora sleep under the firmer cover in January 2026 than July?",
            ("Nora slept under the firmer cover in January 2026.", _JAN_2026),
            ("July damaged cover in January 2026.", _JAN_2026)),
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_abstain, "g2_verb_david_collapsed_shelter_trap", "Did Elena rest under the wider shelter", "David",
                "Elena rested under the wider shelter", "David collapsed shelter"),
            (_abstain, "g2_verb_david_warps_timber_trap", "Did Elena rest under the wider timber", "David",
                "Elena rested under the wider timber", "David warps timber"),
        ),
        # Cluster B (Option A): coord_mid_adj_ok traps + structural positives + Option A bare-unmarked trap
        _abstain("b_walk_render_and_temper_steel_1d_trap",
            "Did Nora walk to render and temper steel in February 2026 than Maya?",
            ("Nora walked to render and temper steel in February 2026.", _FEB_2026),
            ("Maya walked to alter and temper steel in February 2026.", _FEB_2026)),
        _abstain("b_walk_render_and_temper_steel_2d_trap",
            "Did Nora walk to render and temper steel in March 2026 than in February 2026?",
            ("Nora walked to render and temper steel yesterday.", _MAR_9_2026),
            ("Nora walked to alter and temper steel two weeks ago.", _FEB_20_2026)),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "b_walk_foster_and_temper_steel_trap",
             "walk to foster and temper steel",
             "walked to foster and temper steel",
             "walked to weaken and temper steel"),
            (_abstain, "b_walk_render_and_deliver_aid_refuse_trap",
             "walk to render and deliver aid", "walked to render and deliver aid", "walked to refuse and withhold aid"),
            (_abstain, "b_walk_render_and_deliver_aid_alter_trap",
             "walk to render and deliver aid", "walked to render and deliver aid", "walked to alter and withhold aid"),
            (_abstain, "b_walk_lower_and_raise_sails_trap",
             "walk to lower and raise sails", "walked to lower and raise sails", "walked to adjust and raise sails"),
            (_abstain, "b_walk_gather_herbs_scatter_trap",
             "walk to gather herbs", "walked to gather herbs", "walked to scatter herbs"),
            (_abstain, "b_walk_temper_steel_soften_trap",
             "walk to temper steel", "walked to temper steel", "walked to soften steel"),
            (_abstain, "b_hike_foster_trust_erode_trap",
             "hike to foster trust", "hiked to foster trust", "hiked to erode trust"),
            (_abstain, "b_walk_ponder_options_ignore_trap",
             "walk to ponder options", "walked to ponder options", "walked to ignore options"),
            (_abstain, "b_walk_defer_aid_provide_trap",
             "walk to defer aid", "walked to defer aid", "walked to provide aid"),
            (_abstain, "b_opt_a_bare_unmarked_bolder_vs_timid_trap",
             "walk to bolder paths", "walked to bolder paths", "walked to timid paths"),
            (_answer, "b_sail_braver_ports_1d_pos",
             "sail to braver ports", "sailed to braver ports", "sailed to timid ports"),
        ),
        _answer("b_sail_braver_ports_2d_pos",
            "Did Nora sail to braver ports in March 2026 than in February 2026?",
            ("Nora sailed to braver ports yesterday.", _MAR_9_2026),
            ("Nora sailed to timid ports two weeks ago.", _FEB_20_2026)),
        _answer("b_walk_the_bolder_paths_1d_pos",
            "Did Nora walk to the bolder paths in February 2026 than Maya?",
            ("Nora walked to the bolder paths in February 2026.", _FEB_2026),
            ("Maya walked to the timid paths in February 2026.", _FEB_2026)),
        _answer("b_walk_the_bolder_paths_2d_pos",
            "Did Nora walk to the bolder paths in March 2026 than in February 2026?",
            ("Nora walked to the bolder paths yesterday.", _MAR_9_2026),
            ("Nora walked to the timid paths two weeks ago.", _FEB_20_2026)),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_answer, "b_walk_a_denser_wood_pos",
             "walk to a denser wood", "walked to a denser wood", "walked to a sparse wood"),
            (_answer, "b_walk_the_bolder_and_wider_paths_pos",
             "walk to the bolder and wider paths",
             "walked to the bolder and wider paths",
             "walked to the timid and narrow paths"),
            (_answer, "b_walk_the_bolder_and_wider_vs_the_timid_pos",
             "walk to the bolder and wider paths", "walked to the bolder and wider paths", "walked to the timid paths"),
            (_answer, "b_walk_bolder_and_calmer_coves_vs_timid_rocky_pos",
             "walk to bolder and calmer coves", "walked to bolder and calmer coves", "walked to timid and rocky coves"),
            (_answer, "b_walk_bolder_and_calmer_coves_vs_timid_pos",
             "walk to bolder and calmer coves", "walked to bolder and calmer coves", "walked to timid coves"),
            (_answer, "b_walk_calmer_and_bolder_coves_vs_rocky_timid_pos",
             "walk to calmer and bolder coves", "walked to calmer and bolder coves", "walked to rocky and timid coves"),
            (_answer, "b_walk_lower_and_wider_ledges_vs_flat_pos",
             "walk to lower and wider ledges", "walked to lower and wider ledges", "walked to flat ledges"),
            (_answer, "b_walk_bolder_vs_rocky_paths_pos",
             "walk to bolder paths", "walked to bolder paths", "walked to rocky paths"),
            (_answer, "b_walk_fresher_vs_distant_groves_pos",
             "walk to fresher groves", "walked to fresher groves", "walked to distant groves"),
            (_answer, "b_ride_steeper_ridges_vs_flat_pos",
             "ride to steeper ridges", "rode to steeper ridges", "rode to flat ridges"),
            (_answer, "b_drive_quieter_meadows_vs_noisy_pos",
             "drive to quieter meadows", "drove to quieter meadows", "drove to noisy meadows"),
            (_answer, "b_walk_closer_exits_vs_distant_pos",
             "walk to closer exits", "walked to closer exits", "walked to distant exits"),
            (_answer, "b_sail_wilder_shores_vs_tame_pos",
             "sail to wilder shores", "sailed to wilder shores", "sailed to tame shores"),
            (_answer, "b_stroll_softer_beaches_vs_rocky_pos",
             "stroll to softer beaches", "strolled to softer beaches", "strolled to rocky beaches"),
            (_answer, "b_run_duller_fields_vs_bright_pos",
             "run to duller fields", "ran to duller fields", "ran to bright fields"),
            (_answer, "b_commute_safer_stops_vs_risky_pos",
             "commute to safer stops", "commuted to safer stops", "commuted to risky stops"),
            (_answer, "b_purer_water_vs_clean_water_pos",
             "walk to purer water", "walked to purer water", "walked to clean water"),
            (_answer, "b_cleaner_water_vs_murky_water_pos",
             "walk to cleaner water", "walked to cleaner water", "walked to murky water"),
            (_answer, "b_deeper_silence_vs_complete_silence_pos",
             "walk to deeper silence", "walked to deeper silence", "walked to complete silence"),
        ),
        # Cluster C: Open-class -ly degree adverbs, -ly/-ley nouns, compound-NP linking verbs, 2-date polarity
        *_relative_month_comparisons(
            (_answer, "c_extremely_well_split_pos", "Was the oak timber extremely well split",
                "The oak timber was extremely well split", "The oak timber was poorly split"),
            (_abstain, "c_extremely_well_split_trap", "Was the oak timber extremely well split",
                "The oak timber was poorly split", "The oak timber was extremely well split"),
            (_answer, "c_unusually_well_built_pos", "Was the stone well unusually well built",
                "The stone well was unusually well built", "The stone well was poorly built"),
            (_abstain, "c_unusually_well_built_trap", "Was the stone well unusually well built",
                "The stone well was poorly built", "The stone well was unusually well built"),
            (_answer, "c_remarkably_well_built_pos", "Was the stone well remarkably well built",
                "The stone well was remarkably well built", "The stone well was poorly built"),
            (_answer, "c_exceptionally_well_split_pos", "Was the oak beam exceptionally well split",
                "The oak beam was exceptionally well split", "The oak beam was poorly split"),
            (_answer, "c_parsley_extremely_well_cut_pos", "Was the fresh parsley extremely well cut",
                "The fresh parsley was extremely well cut", "The fresh parsley was unevenly cut"),
            (_abstain, "c_parsley_extremely_well_cut_trap", "Was the fresh parsley extremely well cut",
                "The fresh parsley was unevenly cut", "The fresh parsley was extremely well cut"),
            (_answer, "c_seem_extremely_well_written_pos", "Did the letter seem extremely well written",
                "The letter seemed extremely well written", "The letter seemed poorly written"),
            (_answer, "c_valley_well_drained_pos", "Was the valley well drained",
                "The valley was well drained", "The valley was poorly drained"),
            (_abstain, "c_valley_well_drained_trap", "Was the valley well drained",
                "The valley was poorly drained", "The valley was well drained"),
            (_answer, "c_city_supply_well_stocked_pos", "Was the city supply well stocked",
                "The city supply was well stocked", "The city supply was poorly stocked"),
            (_abstain, "c_city_supply_well_stocked_trap", "Was the city supply well stocked",
                "The city supply was poorly stocked", "The city supply was well stocked"),
            (_answer, "c_river_valley_well_drained_pos", "Was the river valley well drained",
                "The river valley was well drained", "The river valley was poorly drained"),
            (_answer, "c_pine_box_look_well_built_pos", "Did the pine box look well built",
                "The pine box looked well built", "The pine box looked poorly built"),
            (_abstain, "c_pine_box_look_well_built_trap", "Did the pine box look well built",
                "The pine box looked poorly built", "The pine box looked well built"),
            (_answer, "c_oak_door_seem_well_written_pos", "Did the oak door seem well written",
                "The oak door seemed well written", "The oak door seemed poorly written"),
            (_answer, "c_oak_door_seem_very_well_built_pos", "Did the oak door seem very well built",
                "The oak door seemed very well built", "The oak door seemed poorly built"),
            (_abstain, "c_oak_door_seem_very_well_built_trap", "Did the oak door seem very well built",
                "The oak door seemed poorly built", "The oak door seemed very well built"),
            (_answer, "c_letter_appear_well_written_pos", "Did the letter appear well written",
                "The letter appeared well written", "The letter appeared poorly written"),
            (_abstain, "c_letter_appear_well_written_trap", "Did the letter appear well written",
                "The letter appeared poorly written", "The letter appeared well written"),
            (_answer, "c_stone_well_appear_well_built_pos", "Did the stone well appear well built",
                "The stone well appeared well built", "The stone well appeared poorly built"),
            (_answer, "c_pine_box_appear_extremely_well_built_pos",
                "Did the pine box appear extremely well built",
                "The pine box appeared extremely well built", "The pine box appeared poorly built"),
            (_answer, "c_oak_door_prove_well_built_pos", "Did the oak door prove well built",
                "The oak door proved well built", "The oak door proved poorly built"),
        ),
        *_march_vs_february("Nora",
            (_abstain, "c_slower_fast_vs_slowly_trap", "run slower", "ran fast", "ran slowly"),
            (_answer, "c_slower_slowly_vs_fast_pos", "run slower", "ran slowly", "ran fast"),
        ),
        *_relative_month_comparisons(
            (_abstain, "c_well_dry_slower_trap", "Did the stone well dry slower",
                "The stone well dried fast", "The stone well dried slowly"),
            (_answer, "c_well_dry_slower_pos", "Did the stone well dry slower",
                "The stone well dried slowly", "The stone well dried fast"),
        ),
        *_march_vs_february("Nora",
            (_abstain, "c_louder_quietly_vs_loudly_trap", "speak louder", "spoke quietly", "spoke loudly"),
            (_answer, "c_louder_loudly_vs_quietly_pos", "speak louder", "spoke loudly", "spoke quietly"),
            (_abstain, "c_quieter_loudly_vs_quietly_trap", "speak quieter", "spoke loudly", "spoke quietly"),
            (_answer, "c_quieter_quietly_vs_loudly_pos", "speak quieter", "spoke quietly", "spoke loudly"),
            (_abstain, "c_lower_high_vs_low_trap", "jump lower", "jumped high", "jumped low"),
            (_answer, "c_lower_low_vs_high_pos", "jump lower", "jumped low", "jumped high"),
            (_abstain, "c_shorter_long_vs_short_trap", "take a shorter walk", "took a long walk", "took a short walk"),
            (_answer, "c_shorter_short_vs_long_pos", "take a shorter walk", "took a short walk", "took a long walk"),
        ),
        _answer("c_an_unusually_well_lit_room_1d_pos",
            "Did Nora paint an unusually well lit room in January 2026 than Maya?",
            ("Nora painted an unusually well lit room in January 2026.", _JAN_2026),
            ("Maya painted a poorly lit room in January 2026.", _JAN_2026)),
        _abstain("c_an_unusually_well_lit_room_1d_trap",
            "Did Nora paint an unusually well lit room in January 2026 than Maya?",
            ("Nora painted a poorly lit room in January 2026.", _JAN_2026),
            ("Maya painted an unusually well lit room in January 2026.", _JAN_2026)),
        *_relative_month_comparisons(
            (_answer, "c_room_unusually_well_lit_2d_pos", "Was the room unusually well lit",
                "The room was unusually well lit", "The room was poorly lit"),
            (_abstain, "c_room_unusually_well_lit_2d_trap", "Was the room unusually well lit",
                "The room was poorly lit", "The room was unusually well lit"),
            (_answer, "c_supply_well_stocked_pos", "Was the supply well stocked",
                "The supply was well stocked", "The supply was poorly stocked"),
            (_abstain, "c_supply_well_stocked_trap", "Was the supply well stocked",
                "The supply was poorly stocked", "The supply was well stocked"),
            (_abstain, "c_oak_door_prove_well_built_trap", "Did the oak door prove well built",
                "The oak door proved poorly built", "The oak door proved well built"),
        ),
        *_march_vs_february("Nora",
            (_abstain, "c_fewer_more_vs_few_trap", "read fewer books", "read more books", "read few books"),
            (_answer, "c_fewer_few_vs_more_pos", "read fewer books", "read few books", "read more books"),
            (_abstain, "c_less_more_vs_less_trap", "spend less money", "spent more money", "spent less money"),
            (_answer, "c_less_less_vs_more_pos", "spend less money", "spent less money", "spent more money"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r28", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r29_3backend_dual_tz_remediation_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 29 3-backend x Dual-TZ regression matrix for all Iter 28 verifier findings."""

    cases: list[_CalendarCase] = [
        # Item 1: Cluster B Option A (16790 + 15251 + 7369-7394)
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "b_water_gardens_vs_weed_trap",
             "walk to water gardens", "walked to water gardens", "walked to weed gardens"),
            (_abstain, "b_shelter_pets_vs_feed_trap",
             "walk to shelter pets", "walked to shelter pets", "walked to feed pets"),
            (_abstain, "b_render_reports_vs_publish_trap",
             "walk to render reports", "walked to render reports", "walked to publish reports"),
            (_abstain, "b_temper_metal_vs_polish_trap",
             "walk to temper metal", "walked to temper metal", "walked to polish metal"),
            (_abstain, "b_master_tasks_vs_finish_trap",
             "walk to master tasks", "walked to master tasks", "walked to finish tasks"),
            (_abstain, "b_foster_growth_vs_enable_trap",
             "walk to foster growth", "walked to foster growth", "walked to enable growth"),
            (_abstain, "b_gather_parts_vs_assemble_trap",
             "walk to gather parts", "walked to gather parts", "walked to assemble parts"),
            (_abstain, "b_render_aid_vs_double_trap",
             "walk to render aid", "walked to render aid", "walked to double aid"),
            (_abstain, "b_empower_teams_vs_weaken_trap",
             "walk to empower teams", "walked to empower teams", "walked to weaken teams"),
            (_abstain, "b_overpower_guards_vs_distract_trap",
             "walk to overpower guards", "walked to overpower guards", "walked to distract guards"),
            (_abstain, "b_wager_money_vs_save_trap",
             "walk to wager money", "walked to wager money", "walked to save money"),
            (_abstain, "b_quaver_notes_vs_steady_trap",
             "walk to quaver notes", "walked to quaver notes", "walked to steady notes"),
            (_abstain, "b_sober_workers_vs_confuse_trap",
             "walk to sober workers", "walked to sober workers", "walked to confuse workers"),
            (_answer, "b_narrower_channels_vs_wide_pos",
             "sail to narrower channels", "sailed to narrower channels", "sailed to wide channels"),
            (_answer, "b_shallower_coves_vs_deep_pos",
             "row to shallower coves", "rowed to shallower coves", "rowed to deep coves"),
            (_answer, "b_graver_sites_vs_calm_pos",
             "walk to graver sites", "walked to graver sites", "walked to calm sites"),
        ),
        # Item 2: Guard 2 -ed coordination, unlisted pre-ed adj, "the" object, proper-LHS vs det-RHS
        *_compare_people("Clara", "David", "February 2026", _FEB_2026,
            (_answer, "g2_shaded_and_flooded_river_pos",
             "run along the wider river", "ran along the wider river", "ran along the shaded and flooded river"),
            (_answer, "g2_dark_shaded_river_pos",
             "run along the wider river", "ran along the wider river", "ran along the dark shaded river"),
            (_answer, "g2_steep_shaded_river_pos",
             "run along the wider river", "ran along the wider river", "ran along the steep shaded river"),
            (_answer, "g2_dark_and_shaded_river_pos",
             "run along the wider river", "ran along the wider river", "ran along the dark and shaded river"),
        ),
        _abstain("g2_storm_flooded_and_damaged_cover_trap",
            "Did Nora sleep under the firmer cover in January 2026 than the storm?",
            ("Nora slept under the firmer cover in January 2026.", _JAN_2026),
            ("The storm flooded and damaged cover in January 2026.", _JAN_2026)),
        _abstain("g2_wolf_storm_damaged_the_shelter_trap",
            "Did the wolf rest under the wider shelter in February 2026 than the storm?",
            ("The wolf rested under the wider shelter in February 2026.", _FEB_2026),
            ("The storm damaged the shelter in February 2026.", _FEB_2026)),
        _abstain("g2_elena_hail_damaged_shelter_trap",
            "Did Elena rest under the wider shelter in February 2026 than the hail?",
            ("Elena rested under the wider shelter in February 2026.", _FEB_2026),
            ("The hail damaged shelter in February 2026.", _FEB_2026)),
        _abstain("g2_nora_river_damaged_the_cover_trap",
            "Did Nora sleep under the firmer cover in January 2026 than the river?",
            ("Nora slept under the firmer cover in January 2026.", _JAN_2026),
            ("The river damaged the cover in January 2026.", _JAN_2026)),
        _answer("g2_elena_vs_the_wolf_pos",
            "Did Elena rest under the wider shelter in February 2026 than the wolf?",
            ("Elena rested under the wider shelter in February 2026.", _FEB_2026),
            ("The wolf rested under the narrow shelter in February 2026.", _FEB_2026)),
        # Item 3: less/fewer df==0, less well built, 1-date polarity & plain df==0 traps
        *_march_vs_february("Nora",
            (_abstain, "c_2d_less_money_plain_df0_trap", "spend less money", "spent money", "spent money"),
            (_abstain, "c_2d_run_less_plain_df0_trap", "run less", "ran", "ran"),
            (_abstain, "c_2d_fewer_errors_plain_df0_trap", "make fewer errors", "made errors", "made errors"),
        ),
        *_relative_month_comparisons(
            (_abstain, "c_2d_pine_box_less_well_built_trap", "Did the pine box look less well built",
                "The pine box looked well built", "The pine box looked poorly built"),
            (_answer, "c_2d_pine_box_less_well_built_pos", "Did the pine box look less well built",
                "The pine box looked poorly built", "The pine box looked well built"),
            (_abstain, "c_2d_pine_box_less_well_built_plain_trap", "Did the pine box look less well built",
                "The pine box looked built", "The pine box looked well built"),
        ),
        *_march_vs_february("Nora",
            (_abstain, "c_2d_less_expensive_cheap_vs_pricey_trap",
             "buy a less expensive bike", "bought a cheap bike", "bought a pricey bike"),
            (_answer, "c_2d_less_expensive_explicit_pos",
             "buy a less expensive bike", "bought a less expensive bike", "bought a more expensive bike"),
            (_answer, "c_2d_fewer_books_numeric_pos", "read fewer books", "read 2 books", "read 7 books"),
        ),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "c_1d_louder_quietly_vs_loudly_trap", "speak louder", "spoke quietly", "spoke loudly"),
            (_answer, "c_1d_louder_loudly_vs_quietly_pos", "speak louder", "spoke loudly", "spoke quietly"),
            (_abstain, "c_1d_quieter_loudly_vs_quietly_trap", "speak quieter", "spoke loudly", "spoke quietly"),
            (_answer, "c_1d_quieter_quietly_vs_loudly_pos", "speak quieter", "spoke quietly", "spoke loudly"),
        ),
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_abstain, "c_1d_brighter_dimly_vs_brightly_trap", "Did the lamp shine brighter", "the lantern",
                "The lamp shone dimly", "The lantern shone brightly"),
            (_answer, "c_1d_brighter_brightly_vs_dimly_pos", "Did the lamp shine brighter", "the lantern",
                "The lamp shone brightly", "The lantern shone dimly"),
        ),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "c_1d_deeper_shallowly_vs_deeply_trap",
             "breathe deeper", "breathed shallowly", "breathed deeply"),
            (_answer, "c_1d_deeper_deeply_vs_shallowly_pos", "breathe deeper", "breathed deeply", "breathed shallowly"),
            (_abstain, "c_1d_shorter_walk_long_vs_short_trap",
             "take a shorter walk", "took a long walk", "took a short walk"),
            (_answer, "c_1d_shorter_walk_short_vs_long_pos",
             "take a shorter walk", "took a short walk", "took a long walk"),
            (_abstain, "c_1d_run_faster_plain_df0_trap", "run faster", "ran", "ran"),
            (_abstain, "c_1d_run_slower_plain_df0_trap", "run slower", "ran", "ran"),
            (_abstain, "c_1d_sleep_worse_plain_df0_trap", "sleep worse", "slept", "slept"),
            (_abstain, "c_1d_speak_louder_plain_df0_trap", "speak louder", "spoke", "spoke"),
            (_abstain, "c_1d_spend_less_plain_df0_trap", "spend less money", "spent money", "spent money"),
            (_abstain, "c_1d_read_fewer_plain_df0_trap", "read fewer books", "read books", "read books"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r29", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r30_3backend_dual_tz_remediation_matrix(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 30 3-backend x Dual-TZ regression matrix for Clusters 1, 2, and 3."""

    cases: list[_CalendarCase] = [
        # Cluster 1: Cluster B Option A -y / verb-homograph traps + preserved positives
        _abstain("c1_bury_1d_trap",
            "Did Nora walk to shelter seeds in February 2026 than Maya?",
            ("Nora walked to shelter seeds in February 2026.", _FEB_2026),
            ("Maya walked to bury seeds in February 2026.", _FEB_2026)),
        _abstain("c1_bury_2d_trap",
            "Did Nora walk to shelter seeds in March 2026 than in February 2026?",
            ("Nora walked to shelter seeds yesterday.", _MAR_9_2026),
            ("Nora walked to bury seeds two weeks ago.", _FEB_20_2026)),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "c1_defy_trap", "walk to foster rivals", "walked to foster rivals", "walked to defy rivals"),
            (_abstain, "c1_deny_trap", "walk to render claims", "walked to render claims", "walked to deny claims"),
            (_abstain, "c1_occupy_trap", "walk to gather forts", "walked to gather forts", "walked to occupy forts"),
            (_abstain, "c1_warm_trap", "walk to filter water", "walked to filter water", "walked to warm water"),
            (_abstain, "c1_dull_trap", "walk to temper blades", "walked to temper blades", "walked to dull blades"),
            (_abstain, "c1_render_rend_trap", "walk to render aid", "walked to render aid", "walked to rend aid"),
        ),
        # Cluster 2: Guard 2 zero-change irregular pasts, <det> <mod>+ <noun-er>, & -ed PPs
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_abstain, "c2_hit_shelter_1d_trap", "Did Nora rest beside the calm shelter", "the storm",
                "Nora rested beside the calm shelter", "The storm hit the shelter"),
            (_abstain, "c2_beat_shelter_1d_trap", "Did Nora rest beside the calm shelter", "the storm",
                "Nora rested beside the calm shelter", "The storm beat the shelter"),
        ),
        _abstain("c2_hit_shelter_2d_trap",
            "Did Nora rest beside the calm shelter in March 2026 than in February 2026?",
            ("Nora rested beside the calm shelter yesterday.", _MAR_9_2026),
            ("The storm hit the shelter two weeks ago.", _FEB_20_2026)),
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_abstain, "c2_damaged_tall_shelter_trap", "Did Nora rest beside the calm shelter", "the storm",
                "Nora rested beside the calm shelter", "The storm damaged the tall shelter"),
            (_abstain, "c2_damaged_wide_shelter_trap", "Did Nora rest beside the calm shelter", "the storm",
                "Nora rested beside the calm shelter", "The storm damaged a wide shelter"),
            (_abstain, "c2_damaged_brick_shelter_trap", "Did Nora rest beside the calm shelter", "the storm",
                "Nora rested beside the calm shelter", "The storm damaged the brick shelter"),
        ),
        *_compare_people("David", "Maya", "February 2026", _FEB_2026,
            (_answer, "c2_dark_steep_shaded_river_pos",
             "run along the faster river", "ran along the faster river", "ran along the dark steep shaded river"),
            (_answer, "c2_very_dark_and_shaded_river_pos",
             "run along the faster river", "ran along the faster river", "ran along the very dark and shaded river"),
            (_answer, "c2_shaded_comma_flooded_river_pos",
             "run along the faster river", "ran along the faster river", "ran along the shaded, flooded river"),
            (_answer, "c2_winding_shaded_river_pos",
             "run along the faster river", "ran along the faster river", "ran along the winding shaded river"),
        ),
        _abstain("c2_during_flooding_hail_damaged_trap",
            "Did Nora rest under the firmer cover in February 2026 than the hail?",
            ("Nora rested under the firmer cover in February 2026.", _FEB_2026),
            ("During the flooding, hail damaged cover in February 2026.", _FEB_2026)),
        _abstain("c2_near_gate_and_hail_damaged_trap",
            "Did Nora rest under the firmer cover in February 2026 than the hail?",
            ("Nora rested under the firmer cover in February 2026.", _FEB_2026),
            ("Clara stayed near the gate, and hail damaged cover in February 2026.", _FEB_2026)),
        # Cluster 3: df==0 noun/non-manner traps, distinct-verb better traps, & non-copular less well
        _abstain("c3_dinner_1d_trap",
            "Did Nora run faster in February 2026 than Maya?",
            ("Nora ran at dinner in February 2026.", _FEB_2026),
            ("Maya ran in February 2026.", _FEB_2026)),
        _abstain("c3_dinner_2d_trap",
            "Did Nora run faster in March 2026 than in February 2026?",
            ("Nora ran at dinner yesterday.", _MAR_9_2026),
            ("Nora ran two weeks ago.", _FEB_20_2026)),
        _abstain("c3_forest_1d_trap",
            "Did Nora run faster in February 2026 than Maya?",
            ("Nora ran through the forest in February 2026.", _FEB_2026),
            ("Maya ran in February 2026.", _FEB_2026)),
        _abstain("c3_winter_2d_trap",
            "Did Nora spend less money in March 2026 than in February 2026?",
            ("Nora spent money in winter yesterday.", _MAR_9_2026),
            ("Nora spent money two weeks ago.", _FEB_20_2026)),
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_abstain, "c3_feather_1d_trap", "Did Nora read fewer books", "Maya",
                "Nora read books with a feather", "Maya read books"),
            (_abstain, "c3_only_1d_trap", "Did Nora speak louder", "Maya",
                "Nora spoke only once", "Maya spoke twice"),
            (_abstain, "c3_swim_better_vs_ran_trap", "Did Nora swim better", "Maya ran",
                "Nora swam", "Maya ran"),
            (_abstain, "c3_sing_better_vs_danced_trap", "Did Nora sing better", "Maya danced",
                "Nora sang", "Maya danced"),
        ),
        *_march_vs_february("Nora",
            (_answer, "c3_speak_less_well_2d_pos", "speak less well", "spoke poorly", "spoke well"),
            (_answer, "c3_perform_less_well_2d_pos", "perform less well", "performed poorly", "performed well"),
            (_answer, "c3_write_less_well_2d_pos", "write less well", "wrote poorly", "wrote well"),
            (_abstain, "c3_speak_less_well_swapped_trap", "speak less well", "spoke well", "spoke poorly"),
            (_abstain, "c3_speak_less_well_plain_trap", "speak less well", "spoke", "spoke well"),
        ),
        *_relative_month_comparisons(
            (_answer, "c3_stone_well_less_well_built_pos", "Did the stone well look less well built",
                "The stone well looked poorly built", "The stone well looked well built"),
            (_abstain, "c3_stone_well_less_well_built_trap", "Did the stone well look less well built",
                "The stone well looked well built", "The stone well looked poorly built"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r30", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r31_3backend_dual_tz_clusters_1_2_3(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 31 3-backend x Dual-TZ regression matrix for Clusters 1, 2, and 3."""

    cases: list[_CalendarCase] = [
        # Cluster 1: -y / -ory / qu traps (non-vacuous) + baseline controls + productive -y positives
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_answer, "c1_gather_baseline_no_trap_pos",
             "walk to gather notes", "walked to gather notes", "walked to gather notes"),
            (_answer, "c1_gather_rocky_baseline_no_trap_pos",
             "walk to gather notes", "walked to gather notes", "walked to rocky notes"),
            (_answer, "c1_deeper_baseline_no_trap_pos",
             "walk to deeper notes", "walked to deeper notes", "walked to rocky notes"),
            (_abstain, "c1_story_ory_trap", "walk to gather notes", "walked to gather notes", "walked to story notes"),
            (_abstain, "c1_deeper_story_ory_trap",
             "walk to deeper notes", "walked to deeper notes", "walked to story notes"),
            (_abstain, "c1_glory_ory_trap", "walk to gather tales", "walked to gather tales", "walked to glory tales"),
            (_abstain, "c1_query_qu_trap", "walk to gather notes", "walked to gather notes", "walked to query notes"),
            (_abstain, "c1_fairy_y_trap", "walk to gather books", "walked to gather books", "walked to fairy books"),
            (_abstain, "c1_fury_y_trap", "walk to gather notes", "walked to gather notes", "walked to fury notes"),
            (_abstain, "c1_ivory_y_trap", "walk to gather bowls", "walked to gather bowls", "walked to ivory bowls"),
            (_abstain, "c1_decry_y_trap", "walk to gather votes", "walked to gather votes", "walked to decry votes"),
            (_abstain, "c1_deeper_decry_y_trap",
             "walk to deeper votes", "walked to deeper votes", "walked to decry votes"),
            (_abstain, "c1_retry_y_trap", "walk to gather tests", "walked to gather tests", "walked to retry tests"),
            (_abstain, "c1_deify_y_trap", "walk to gather myths", "walked to gather myths", "walked to deify myths"),
        ),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_answer, "c1_dusty_y_pos", "walk to bolder paths", "walked to bolder paths", "walked to dusty paths"),
            (_answer, "c1_cloudy_y_pos", "walk to bolder peaks", "walked to bolder peaks", "walked to cloudy peaks"),
            (_answer, "c1_rainy_y_pos", "walk to bolder roads", "walked to bolder roads", "walked to rainy roads"),
            (_answer, "c1_angry_y_pos", "walk to bolder crowds", "walked to bolder crowds", "walked to angry crowds"),
            (_answer, "c1_queasy_y_pos", "walk to bolder guests", "walked to bolder guests", "walked to queasy guests"),
            (_answer, "c1_quirky_y_pos", "walk to bolder inns", "walked to bolder inns", "walked to quirky inns"),
            # Cluster 2: Guard 2 Oxford-comma -ed PPs + safeguard traps
            (_answer, "c2_ox_dark_steep_shaded_pos",
             "hike along the wider river",
             "hiked along the wider river",
             "hiked along the dark, steep, and shaded river"),
            (_answer, "c2_ox_calm_wide_shaded_pos",
             "hike along the deeper river",
             "hiked along the deeper river",
             "hiked along the calm, wide, and shaded river"),
            (_answer, "c2_ox_calm_shaded_flooded_pos",
             "hike along the wider river",
             "hiked along the wider river",
             "hiked along the calm, shaded, and flooded river"),
            (_answer, "c2_ox_very_dark_steep_shaded_pos",
             "hike along the wider river",
             "hiked along the wider river",
             "hiked along the very dark, steep, and shaded river"),
            (_answer, "c2_ox_dark_steep_quickly_shaded_pos",
             "hike along the wider river",
             "hiked along the wider river",
             "hiked along the dark, steep, and quickly shaded river"),
            (_answer, "c2_ox_quiet_winding_shaded_pos",
             "hike along the wider river",
             "hiked along the wider river",
             "hiked along the quiet, winding, and shaded river"),
            (_answer, "c2_ox_a_dark_steep_or_shaded_pos",
             "hike along a wider river", "hiked along a wider river", "hiked along a dark, steep, or shaded river"),
        ),
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_abstain, "c2_ox_gate_and_damaged_trap", "Did Nora stay near the firmer cover", "Clara",
                "Nora stayed near the firmer cover", "Clara stayed near the gate, and damaged cover"),
            (_abstain, "c2_ox_gate_and_quickly_damaged_trap", "Did Nora stay near the firmer cover", "Clara",
                "Nora stayed near the firmer cover", "Clara stayed near the gate, and quickly damaged cover"),
            (_abstain, "c2_ox_gate_and_hail_damaged_trap", "Did Nora stay near the firmer cover", "Clara",
                "Nora stayed near the firmer cover", "Clara stayed near the gate, and hail damaged cover"),
            (_abstain, "c2_ox_during_flooding_hail_trap", "Did Nora stay near the firmer cover", "the hail",
                "Nora stayed near the firmer cover", "During the flooding, hail damaged cover"),
            (_abstain, "c2_ox_storm_flooded_cracked_damaged_trap",
                "Did Nora stay near the firmer cover", "the storm",
                "Nora stayed near the firmer cover", "The storm flooded, cracked, and damaged cover"),
        ),
        # Cluster 3: df==0 -er/-est/predicative -ly traps + unseen positives + literal LHS less well
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "c3_steep_glacier_trap", "cross faster", "crossed a steep glacier", "crossed a bridge"),
            (_abstain, "c3_warm_sweater_trap", "dress warmer", "wore a warm sweater", "wore a coat"),
            (_abstain, "c3_deep_crater_trap", "climb higher", "climbed a deep crater", "climbed a hill"),
            (_abstain, "c3_glass_beaker_trap", "hold firmer", "held a glass beaker", "held a cup"),
            (_abstain, "c3_green_clover_trap", "walk faster", "walked past green clover", "walked past pine trees"),
            (_abstain, "c3_old_trailer_trap", "drive faster", "towed an old trailer", "drove a sedan"),
            (_abstain, "c3_kind_priest_trap", "speak quieter", "spoke to a kind priest", "spoke to a clerk"),
            (_abstain, "c3_cider_1d_trap", "drink faster", "drank cider", "drank tea"),
        ),
        _abstain("c3_cider_2d_trap",
            "Did Nora drink faster in March 2026 than in February 2026?",
            ("Nora drank cider yesterday.", _MAR_9_2026),
            ("Nora drank tea two weeks ago.", _FEB_20_2026)),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "c3_clover_1d_trap", "pick faster", "picked clover", "picked berries"),
            (_abstain, "c3_spider_web_trap", "see clearer", "saw a spider web", "saw a wooden fence"),
            (_abstain, "c3_laser_beam_trap", "work faster", "used a laser beam", "used a flashlight"),
            (_abstain, "c3_honest_1d_trap", "speak better", "gave an honest reply", "gave a short reply"),
        ),
        _abstain("c3_honest_2d_trap",
            "Did Nora seem calmer in March 2026 than in February 2026?",
            ("Nora seemed honest yesterday.", _MAR_9_2026),
            ("Nora seemed calm two weeks ago.", _FEB_20_2026)),
        *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
            (_abstain, "c3_modest_trap", "seem quieter", "seemed modest", "seemed bold"),
            (_abstain, "c3_seemed_friendly_trap", "speak warmer", "seemed friendly", "seemed quiet"),
            (_abstain, "c3_felt_lonely_trap", "feel worse", "felt lonely", "felt tired"),
            (_abstain, "c3_seemed_lively_trap", "move faster", "seemed lively", "seemed calm"),
            (_abstain, "c3_felt_chilly_trap", "feel colder", "felt chilly", "felt warm"),
            (_answer, "c3_brisker_unseen_pos", "run faster", "ran brisker", "ran"),
        ),
        _answer("c3_brightest_unseen_pos",
            "Did the lamp shine brighter in February 2026 than the lantern?",
            ("The lamp shone brightest in February 2026.", _FEB_2026),
            ("The lantern shone in February 2026.", _FEB_2026)),
        _answer("c3_carefully_vs_sloppily_pos",
            "Was the pine box better built in March 2026 than in February 2026?",
            ("The pine box was carefully built yesterday.", _MAR_9_2026),
            ("The pine box was sloppily built two weeks ago.", _FEB_20_2026)),
        *_same_month_comparisons("February 2026", _FEB_2026,
            (_answer, "c3_seemed_deeper_pos", "Did the lake seem deeper", "the pond",
                "The lake seemed deeper", "The pond seemed shallow"),
            (_answer, "c3_cleaner_desk_pos", "Did Nora keep a cleaner desk", "Maya",
                "Nora kept a cleaner desk", "Maya kept a messy desk"),
        ),
        *_relative_month_comparisons(
            (_answer, "c3_stone_well_lit_lhs_less_well_pos", "Did the stone well look less well built",
                "The stone well looked less well built", "The stone well looked well built"),
            (_answer, "c3_pine_box_lit_lhs_less_well_pos", "Did the pine box look less well built",
                "The pine box looked less well built", "The pine box looked well built"),
            (_answer, "c3_nora_spoke_lit_lhs_less_well_pos", "Did Nora speak less well",
                "Nora spoke less well", "Nora spoke well"),
        ),
        _answer("c3_nora_wrote_lit_lhs_less_well_pos",
            "Did Nora write less well in February 2026 than in January 2026?",
            ("Nora wrote less well in February 2026.", _FEB_2026),
            ("Nora wrote well in January 2026.", _JAN_10_2026)),
        *_march_vs_february("Nora",
            (_abstain, "c3_nora_spoke_lit_swapped_trap", "speak less well", "spoke well", "spoke less well"),
            (_abstain, "c3_nora_spoke_lit_plain_rhs_trap", "speak less well", "spoke less well", "spoke"),
        ),
    ]

    _check_calendar_cases(backend, tmp_path, "r31", cases)


@pytest.mark.parametrize("backend", _backends_with_optional_pg())
def test_r32_3backend_dual_tz_clusters_1_2_3(
    backend: str, tmp_path: Path
) -> None:
    """Iteration 32 3-backend x Dual-TZ regression matrix for Clusters 1, 2, and 3."""

    cases: list[_CalendarCase] = []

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
            _abstain(f'c1_gather_{trap_w}_trap',
                f'Did Nora walk to gather {np_w} in February 2026 than Maya?',
                (f'Nora walked to gather {np_w} in February 2026.', _FEB_2026),
                (f'Maya walked to {trap_w} {np_w} in February 2026.', _FEB_2026))
        )
        cases.append(
            _abstain(f'c1_deeper_{trap_w}_trap',
                f'Did Nora walk to deeper {np_w} in February 2026 than Maya?',
                (f'Nora walked to deeper {np_w} in February 2026.', _FEB_2026),
                (f'Maya walked to {trap_w} {np_w} in February 2026.', _FEB_2026))
        )
    cases.append(
        _abstain("c1_deeper_2d_theory_trap",
            "Did Nora walk to deeper ideas in March 2026 than in February 2026?",
            ("Nora walked to deeper ideas yesterday.", _MAR_9_2026),
            ("Nora walked to theory ideas two weeks ago.", _FEB_20_2026))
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
            _answer(f'c1_bolder_{adj_w}_pos',
                "Did Nora walk to bolder paths in February 2026 than Maya?",
                ("Nora walked to bolder paths in February 2026.", _FEB_2026),
                (f'Maya walked to {adj_w} paths in February 2026.', _FEB_2026))
        )

    # Cluster 2: multi-modifier Oxford-comma -ed PPs + 2-comma clause-boundary traps
    cases.extend(
        [
            *_same_month_comparisons("February 2026", _FEB_2026,
                (_answer, "c2_ox_4unlisted_pos", "Did Nora hike along the wider river", "Maya",
                    "Nora hiked along the wider river", "Maya hiked along the dark, deep, wide, and shaded river"),
                (_answer, "c2_ox_7mod_pos", "Did Nora hike along the wider river", "Maya",
                    "Nora hiked along the wider river",
                    "Maya hiked along the dark, deep, cold, wide, calm, steep, and shaded river"),
                (_answer, "c2_ox_7mod_very_pos", "Did Nora hike along the wider river", "Maya",
                    "Nora hiked along the wider river",
                    "Maya hiked along the very dark, deep, cold, wide, calm, and shaded river"),
                (_answer, "c2_ox_7mod_very_7adj_pos", "Did Nora hike along the wider river", "Maya",
                    "Nora hiked along the wider river",
                    "Maya hiked along the very dark, deep, cold, wide, calm, steep, and shaded river"),
                (_answer, "c2_ox_mid_very_pos", "Did Nora hike along the wider river", "Maya",
                    "Nora hiked along the wider river",
                    "Maya hiked along the dark, deep, very steep, and shaded river"),
                (_answer, "c2_ox_mid_extremely_pos", "Did Nora hike along the wider river", "Maya",
                    "Nora hiked along the wider river",
                    "Maya hiked along the dark, extremely steep, and shaded river"),
                (_abstain, "c2_ox_2comma_gate_adv_trap", "Did Nora stay near the firmer cover", "Clara",
                    "Nora stayed near the firmer cover",
                    "Clara stayed near the calm, quiet gate, and quickly damaged cover"),
                (_abstain, "c2_ox_2comma_gate_trap", "Did Nora stay near the firmer cover", "Clara",
                    "Nora stayed near the firmer cover",
                    "Clara stayed near the tall, narrow gate, and damaged cover"),
                (_abstain, "c2_ox_2comma_wall_trap", "Did Nora stay near the firmer cover", "Clara",
                    "Nora stayed near the firmer cover",
                    "Clara stayed near the old, stone wall, and painted cover"),
                (_abstain, "c2_ox_2comma_clearing_trap", "Did Nora stay near the firmer cover", "Clara",
                    "Nora stayed near the firmer cover",
                    "Clara stayed near the calm, quiet clearing, and damaged cover"),
                (_abstain, "c2_ox_2comma_building_trap", "Did Nora stay near the firmer cover", "Clara",
                    "Nora stayed near the firmer cover",
                    "Clara stayed near the calm, quiet building, and damaged cover"),
                (_abstain, "c2_ox_2comma_shed_trap", "Did Nora stay near the firmer cover", "Clara",
                    "Nora stayed near the firmer cover",
                    "Clara stayed near the cold, dark shed, and quickly damaged cover"),
                (_abstain, "c2_ox_2comma_pretty_gate_trap", "Did Nora stay near the firmer cover", "Clara",
                    "Nora stayed near the firmer cover",
                    "Clara stayed near the calm, pretty gate, and quickly damaged cover"),
                (_abstain, "c2_ox_2comma_lonely_clearing_trap", "Did Nora stay near the firmer cover", "Clara",
                    "Nora stayed near the firmer cover",
                    "Clara stayed near the quiet, lonely clearing, and damaged cover"),
                (_abstain, "c2_ox_long_np_storm_damaged_trap",
                    "Did Nora stay near the firmer shelter", "the storm",
                    "Nora stayed near the firmer shelter",
                    "The storm damaged the very dark, deep, cold, wide, calm, steep, and shaded shelter"),
            ),
        ]
    )

    # Cluster 3: -er NP-compounds/advs/dets, -est nouns vs superlatives, predicative -ly, less well symmetry
    cases.extend(
        [
            _abstain("c3_er_ginger_beer_1d_trap",
                "Did Nora drink faster in February 2026 than Maya?",
                ("Nora drank ginger beer in February 2026.", _FEB_2026),
                ("Maya drank water in February 2026.", _FEB_2026)),
            _abstain("c3_er_ginger_beer_2d_trap",
                "Did Nora drink faster in March 2026 than in February 2026?",
                ("Nora drank ginger beer yesterday.", _MAR_9_2026),
                ("Nora drank water two weeks ago.", _FEB_20_2026)),
            *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
                (_abstain, "c3_er_ginger_ale_1d_trap",
                 "run faster", "drank ginger ale and ran", "drank root beer and ran"),
                (_abstain, "c3_er_ginger_tea_1d_trap",
                 "run faster", "drank ginger tea and ran", "drank green tea and ran"),
                (_abstain, "c3_er_copper_wire_1d_trap",
                 "work faster", "used copper wire and worked", "used steel cable and worked"),
                (_abstain, "c3_er_leather_trim_1d_trap", "cut faster", "cut leather trim", "cut cloth"),
                (_abstain, "c3_er_butter_milk_1d_trap", "drink faster", "drank butter milk", "drank juice"),
                (_abstain, "c3_er_butter_toast_1d_trap",
                 "walk faster", "ate butter toast and walked", "ate dry toast and walked"),
                (_abstain, "c3_er_glacier_trail_1d_trap",
                 "hike faster", "hiked on a glacier trail", "hiked on a dirt trail"),
                (_abstain, "c3_er_clover_field_1d_trap",
                 "walk faster", "walked past a clover field", "walked past a green field"),
                (_abstain, "c3_er_trailer_park_1d_trap",
                 "drive faster", "drove past a trailer park", "drove past a new park"),
                (_abstain, "c3_er_beaker_rack_1d_trap", "clean faster", "cleaned a beaker rack", "cleaned a dark rack"),
                (_abstain, "c3_er_crater_rim_1d_trap",
                 "hike faster", "hiked along a crater rim", "hiked along a high rim"),
                (_abstain, "c3_er_copper_kettle_1d_trap",
                 "buy faster", "bought a copper kettle", "bought a new kettle"),
                (_abstain, "c3_er_timber_bridge_1d_trap",
                 "cross faster", "crossed a timber bridge", "crossed a stone bridge"),
                (_abstain, "c3_er_leather_strap_1d_trap",
                 "buy faster", "bought a leather strap", "bought a nylon strap"),
                (_abstain, "c3_er_platter_stand_1d_trap", "set faster", "set a platter stand", "set a wooden stand"),
                (_abstain, "c3_er_silver_cup_paper_bag_trap", "hold firmer", "held a silver cup", "held a paper bag"),
                (_abstain, "c3_er_winter_coat_trap", "dress warmer", "wore a winter coat", "wore a summer coat"),
                (_abstain, "c3_er_either_route_trap",
                 "bike faster", "picked either route and biked", "picked one route and biked"),
                (_abstain, "c3_er_rather_costly_trap",
                 "speak faster", "looked rather costly and spoke", "looked plain and spoke"),
                (_abstain, "c3_er_rather_quiet_trap",
                 "walk faster", "seemed rather quiet and walked", "seemed loud and walked"),
                (_answer, "c3_er_steeper_trail_direct_pos",
                 "climb a steeper trail", "climbed a steeper trail", "climbed a flat trail"),
                (_answer, "c3_er_wider_desk_pos", "use a wider desk", "used a wider desk", "used a narrow desk"),
                (_abstain, "c3_est_harvest_festival_trap",
                 "attend faster", "attended the harvest festival", "attended the spring fair"),
                (_abstain, "c3_est_finished_harvest_trap", "finish faster", "finished harvest", "finished chores"),
                (_abstain, "c3_est_tempest_warning_trap",
                 "hear faster", "heard the tempest warning", "heard the radio"),
                (_abstain, "c3_est_won_contest_trap", "compete faster", "won the contest", "played a game"),
                (_abstain, "c3_est_ran_forest_trap", "run faster", "ran through the forest", "ran on the track"),
                (_answer, "c3_est_ran_the_fastest_pos", "run faster", "ran the fastest", "ran slow"),
                (_answer, "c3_est_ran_the_swiftest_pos", "run faster", "ran the swiftest", "ran slow"),
                (_answer, "c3_est_ran_the_briskest_pos", "run faster", "ran the briskest", "ran slow"),
            ),
            *_same_month_comparisons("February 2026", _FEB_2026,
                (_answer, "c3_est_is_the_swiftest_pos", "Is Nora faster", "Maya",
                    "Nora is the swiftest", "Maya is slow"),
                (_answer, "c3_est_is_the_calmest_pos", "Is Nora calmer", "Maya",
                    "Nora is the calmest", "Maya is loud"),
            ),
            *_compare_people("Nora", "Maya", "February 2026", _FEB_2026,
                (_abstain, "c3_ly_extremely_friendly_trap",
                 "speak louder", "seemed extremely friendly and spoke", "seemed shy and spoke"),
                (_abstain, "c3_ly_unusually_lively_trap",
                 "run faster", "seemed unusually lively and ran", "seemed calm and ran"),
                (_abstain, "c3_ly_kind_and_very_friendly_trap",
                 "speak louder", "seemed kind and very friendly and spoke", "seemed shy and spoke"),
                (_abstain, "c3_ly_unusually_friendly_dog_trap",
                 "walk faster", "walked an unusually friendly dog", "walked a quiet dog"),
            ),
            _answer("c3_ly_remarkably_well_built_pos",
                "Did the oak door look better built in March 2026 than in February 2026?",
                ("The oak door looked remarkably well built yesterday.", _MAR_9_2026),
                ("The oak door looked poorly built two weeks ago.", _FEB_20_2026)),
            _answer("c3_ly_seemed_friendly_quickly_departed_pos",
                "Did Nora depart faster in February 2026 than Maya?",
                ("Nora seemed friendly and quickly departed in February 2026.", _FEB_2026),
                ("Maya seemed friendly and slowly departed in February 2026.", _FEB_2026)),
            *_relative_month_comparisons(
                (_abstain, "c3_well_both_less_well_2d_trap", "Did Nora speak less well",
                    "Nora spoke less well", "Nora spoke less well"),
                (_abstain, "c3_well_both_less_well_built_trap", "Did the stone well look less well built",
                    "The stone well looked less well built", "The stone well looked less well built"),
            ),
            _abstain("c3_well_both_less_well_1d_trap",
                "Did Nora write less well in February 2026 than Maya?",
                ("Nora wrote less well in February 2026.", _FEB_2026),
                ("Maya wrote less well in February 2026.", _FEB_2026)),
            *_march_vs_february("Nora",
                (_answer, "c3_well_hardly_well_2d_pos", "speak less well", "spoke hardly well", "spoke well"),
                (_answer, "c3_well_barely_well_2d_pos", "play less well", "played barely well", "played well"),
            ),
            _answer("c3_well_not_very_well_2d_pos",
                "Did Nora speak less well in March 2026 than in February 2026?",
                ("Nora spoke not very well in March 2026.", _MAR_9_2026),
                ("Nora spoke well in February 2026.", _FEB_20_2026)),
            _answer("c3_well_stone_well_hardly_well_built_pos",
                "Did the stone well look less well built in March 2026 than in February 2026?",
                ("The stone well looked hardly well built yesterday.", _MAR_9_2026),
                ("The stone well looked well built two weeks ago.", _FEB_20_2026)),
            _answer("c3_well_hardly_well_1d_pos",
                "Did Nora write less well in February 2026 than Maya?",
                ("Nora wrote hardly well in February 2026.", _FEB_2026),
                ("Maya wrote well in February 2026.", _FEB_2026)),
        ]
    )

    _check_calendar_cases(backend, tmp_path, "r32", cases)
