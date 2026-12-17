"""Unit tests for MemoryContextCompiler and inline temporal resolution."""

from __future__ import annotations

from datetime import UTC, date, datetime

from mnemosyne.compiler_context import (
    MemoryContextCompiler,
    resolve_inline_temporal_expressions,
    sanitize_sessions,
)


def test_resolve_inline_temporal_expressions_relative_and_explicit():
    anchor = date(2025, 5, 14)  # Wednesday
    query_d = date(2025, 6, 1)

    text = (
        "Synthetic fixture: calibrated spectrometer last Thursday, rotated keys three weeks ago, "
        "scheduled maintenance on 5/2, and will run the benchmark in two weeks."
    )
    anchors = resolve_inline_temporal_expressions(
        text,
        session_index=1,
        turn_index=0,
        speaker="user",
        anchor_date=anchor,
        query_date=query_d,
    )
    by_date = {a.resolved_date: a for a in anchors}
    # Preceding Thursday before Wednesday 2025-05-14 is 2025-05-08
    assert date(2025, 5, 8) in by_date
    assert by_date[date(2025, 5, 8)].days_to_query_date == 24
    # Three weeks before 2025-05-14 is 2025-04-23
    assert date(2025, 4, 23) in by_date
    # Explicit "on 5/2" -> 2025-05-02
    assert date(2025, 5, 2) in by_date
    # "in two weeks" -> 2025-05-28
    assert date(2025, 5, 28) in by_date


def test_sanitize_sessions_strips_oracle_fields():
    raw_sessions = [
        [
            {"role": "user", "content": "Hello", "has_answer": True, "secret_label": "gold"},
            {"role": "assistant", "content": "Hi there", "has_answer": False},
        ]
    ]
    clean = sanitize_sessions(
        raw_sessions,
        ["2025/05/14 (Wed) 10:00"],
        [datetime(2025, 5, 14, 10, 0, tzinfo=UTC)],
    )
    assert len(clean) == 1
    assert clean[0].turns == (("user", "Hello"), ("assistant", "Hi there"))


def test_user_only_channel_rescues_diluted_side_remark_and_flags_premise():
    filler_assistant = " ".join(["Synthetic compiler pipeline documentation."] * 350)
    raw_sessions = [
        [
            {"role": "user", "content": "Inspect module alpha. Side note: registered telemetry beacon Quasar7 yesterday."},
            {"role": "assistant", "content": filler_assistant},
        ],
        [
            {"role": "user", "content": "Explain synthetic module beta configuration."},
            {"role": "assistant", "content": "Module beta uses static configuration."},
        ],
        [
            {"role": "user", "content": "Working as Principal Kernel Architect at SyntheticCorp."},
            {"role": "assistant", "content": "Noted Principal Kernel Architect assignment."},
        ],
    ]
    dates = [
        "2025/05/10 (Sat) 09:00",
        "2025/05/12 (Mon) 11:00",
        "2025/05/15 (Thu) 14:00",
    ]
    ts = [
        datetime(2025, 5, 10, 9, 0, tzinfo=UTC),
        datetime(2025, 5, 12, 11, 0, tzinfo=UTC),
        datetime(2025, 5, 15, 14, 0, tzinfo=UTC),
    ]
    sessions = sanitize_sessions(raw_sessions, dates, ts)
    compiler = MemoryContextCompiler(core_top_k=2, extended_max_extra=1)

    plan = compiler.compile_memory(
        "When did I register telemetry beacon Quasar7?",
        "2025/05/20 (Tue) 12:00",
        datetime(2025, 5, 20, 12, 0, tzinfo=UTC),
        sessions,
    )
    assert plan.ranked_session_indices[0] == 0
    assert "2025-05-09" in plan.compiled_history_text
    assert "11 days before Current Date" in plan.compiled_history_text

    plan_mismatch = compiler.compile_memory(
        "What systems do I oversee in my position as Chief Firmware Officer?",
        "2025/05/20 (Tue) 12:00",
        datetime(2025, 5, 20, 12, 0, tzinfo=UTC),
        sessions,
    )
    assert plan_mismatch.premise_alert is not None
    assert "Chief Firmware Officer" in plan_mismatch.premise_alert
    assert "Principal Kernel Architect" in plan_mismatch.premise_alert


def test_compiler_handles_multi_facet_comparison_queries():
    raw_sessions = [
        [
            {"role": "user", "content": "Completed benchmark 'ZetaKernel' in 48 seconds."},
            {"role": "assistant", "content": "Recorded ZetaKernel timing."},
        ],
        [
            {"role": "user", "content": "Completed benchmark 'OmegaKernel' in 54 seconds."},
            {"role": "assistant", "content": "Recorded OmegaKernel timing."},
        ],
    ]
    sessions = sanitize_sessions(
        raw_sessions,
        ["2025/05/01 (Thu) 08:00", "2025/05/08 (Thu) 08:00"],
        [datetime(2025, 5, 1, 8, 0, tzinfo=UTC), datetime(2025, 5, 8, 8, 0, tzinfo=UTC)],
    )
    compiler = MemoryContextCompiler(core_top_k=2, extended_max_extra=0)
    plan = compiler.compile_memory(
        "Was 'ZetaKernel' or 'OmegaKernel' faster?",
        "2025/05/10 (Sat) 09:00",
        datetime(2025, 5, 10, 9, 0, tzinfo=UTC),
        sessions,
    )
    assert set(plan.core_session_indices) == {0, 1}
    assert "48 seconds" in plan.compiled_history_text
    assert "54 seconds" in plan.compiled_history_text


def test_omitted_context_label_leaves_room_for_a_cited_record_at_exact_utf8_limit():
    from mnemosyne.compiler_context import compile_retrieved_context

    main = {"id": "a", "text": "First trip."}
    held = {"id": "b", "text": "🌎" * 60}
    key = compile_retrieved_context("Trips", hits=[held], in_context=[])["items"][0]["context_key"]
    extra = {"rows": [{"snippet": "大阪 trip", "source_cids": ["c"]}]}
    target = compile_retrieved_context("Trips", hits=[main], enumeration=extra)
    budget = len(target["text"].encode())
    args = dict(hits=[main, held], in_context=[key], enumeration=extra)
    exact = compile_retrieved_context("Trips", max_bytes=budget, **args)
    short = compile_retrieved_context("Trips", max_bytes=budget - 1, **args)
    assert exact["text"] == target["text"] and "大阪" in exact["text"]
    assert "大阪" not in short["text"] and set(short["citations"].values()) == {"a"}


def test_compile_retrieved_context_short_handles_and_bracket_safe_budget():
    import re
    from mnemosyne.compiler_context import compile_retrieved_context

    cid1 = "a" * 64
    cid2 = "b" * 64
    cid3 = "c" * 64
    compiled = compile_retrieved_context(
        "Atlas storage status?",
        hits=[
            {
                "id": cid1,
                "kind": "evidence",
                "text": f"Old note referencing [source:{cid1}:0-8] and raw {cid2}.",
                "source_cids": [cid1],
                "metadata": {
                    "created_at": "2026-05-01T10:00:00+00:00",
                    "superseded_by": cid2,
                    "conflicting_assertion_ids": [cid3],
                },
            }
        ],
        lessons=[{"id": "les-1", "content": "Always verify checksums.", "source_cids": [cid1]}],
        procedures=[{"id": "proc-1", "content": "Run migrations", "steps": ["backup", "migrate"], "source_cids": [cid3]}],
        skills=[{"id": "skill-1", "content": "Deploy safely", "source_cids": [cid2]}],
        evaluated_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
    )
    rendered = compiled["text"]
    assert not re.search(r"\b[0-9a-f]{64}\b", rendered, re.I)
    assert "[ref:aaaaaaaa:0-8]" in rendered
    assert "superseded_by=bbbbbbbb" in rendered
    assert "conflicts_with=cccccccc" in rendered
    assert "[LESSON]" in rendered
    assert "[PROCEDURE]" in rendered
    assert "[SKILL]" in rendered
    assert compiled["citations"] == compiled["citation_map"]
    assert set(compiled["citation_map"].values()) == {cid1, cid2, cid3}
    hit_item = next(item for item in compiled["items"] if item["id"] == cid1)
    assert hit_item["superseded_by"] == [cid2]
    assert hit_item["conflicting_assertion_ids"] == [cid3]
    assert hit_item["source_cids"] == [cid1]

    # Tight max_bytes enforces whole-entry / bracket-safe truncation
    tight = compile_retrieved_context(
        "Atlas",
        hits=[
            {"id": cid1, "kind": "evidence", "text": f"Entry one [source:{cid1}:0-10] " + ("detail " * 40), "source_cids": [cid1]},
            {"id": cid2, "kind": "evidence", "text": "Entry two " + ("detail " * 40), "source_cids": [cid2]},
        ],
        evaluated_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
        max_bytes=260,
    )
    assert len(tight["text"].encode("utf-8")) <= 260
    assert tight["text"].count("[") == tight["text"].count("]")
    assert tight["item_count"] == 1
    assert set(tight["citation_map"].values()) == {cid1}

    # List/tuple supersedes metadata is shortened in header_tag while preserved raw on item
    list_sup = compile_retrieved_context(
        "Atlas",
        hits=[
            {
                "id": cid2,
                "kind": "evidence",
                "text": "Replacement note",
                "source_cids": [cid2],
                "metadata": {"supersedes": [cid1, cid3]},
            }
        ],
        evaluated_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
    )
    assert not re.search(r"\b[0-9a-f]{64}\b", list_sup["text"], re.I)
    assert "supersedes=aaaaaaaa,cccccccc" in list_sup["text"]
    assert list_sup["items"][0]["supersedes"] == [cid1, cid3]
