"""Regression tests for the eval-tracks batch (state tracking, write path, surface slices, latency)."""
from __future__ import annotations

import pytest

from eval import state_tracking


def test_state_tracking_generator_is_deterministic_and_split_disjoint():
    a = state_tracking.generate_cases(seed=3)
    b = state_tracking.generate_cases(seed=3)
    assert [(c.case_id, [s.text for s in c.statements]) for c in a] == [
        (c.case_id, [s.text for s in c.statements]) for c in b
    ]
    dev = {c.case_id for c in a if c.split == "dev"}
    held = {c.case_id for c in a if c.split == "heldout"}
    assert dev and held and not dev & held
    assert {c.kind for c in a} >= {"state", "revert", "restate", "history", "coexist", "two_hop"}


def test_state_tracking_scores_closed_outcomes_from_ids():
    case = state_tracking.Case("x", "state", "q", [])
    cids = {"current": {"c1"}, "stale": {"s1"}}
    stale_first = [{"id": "s1", "score": 2.0}, {"id": "a1", "provenance": ["c1"], "score": 1.0}]
    assert state_tracking.score_case(case, stale_first, cids)["outcome"] == "stale_above_current"
    labelled = [{"id": "c1"}, {"id": "s1", "metadata": {"earlier_statement_of": ["c1"]}}]
    got = state_tracking.score_case(case, labelled, cids)
    assert got == {"outcome": "current_above_stale", "stale_labelled": True, "tagged": True}
    two_hop = state_tracking.Case("y", "two_hop", "q", [])
    tie = [{"id": "c1", "score": 1.0}, {"id": "s1", "score": 1.0}, {"id": "c2", "score": 3.0}]
    hop_cids = {**cids, "current2": {"c2"}, "stale2": {"s2"}}
    assert state_tracking.score_case(two_hop, tie, hop_cids)["outcome"] == "loss"



def test_write_path_frames_split_by_frame_and_score_engine_state():
    from eval.write_path import cases, run_write_path

    splits = {cases.frame_split(f) for frames in cases.FACT_FRAMES.values() for f in frames}
    assert splits == {"dev", "heldout"}
    report = run_write_path.run_suite("local", "all")
    s = report["summary"]
    # Transient and third-party statements must never become facts about the user.
    assert s["false_memory_by_class"]["transient"] == 0.0
    assert s["false_memory_by_class"]["third_party"] == 0.0
    assert s["attribution_accuracy"] == 1.0
    assert 0.0 < s["extraction_recall"] <= 1.0
    assert s["update_applied"] + s["update_omitted"] + s["update_wrong"] == pytest.approx(1.0, abs=1e-3)


def test_surface_slices_floor_and_broken_variants():
    from eval import surface_slices

    a = surface_slices.generate(11)
    assert [(c.slice, [w.text for w in c.writes]) for c in a] == [
        (c.slice, [w.text for w in c.writes]) for c in surface_slices.generate(11)
    ]
    assert surface_slices.run_suite("local", 11)["floor_failures"] == []
    answerable = {"code", "cross_client", "multilingual", "updates", "write_path"}
    for variant in ("no_captures", "budget_1"):
        assert set(surface_slices.run_suite("local", 11, variant)["floor_failures"]) >= answerable
    dropped = set(surface_slices.run_suite("local", 11, "drop_user_id")["floor_failures"])
    assert {"cross_client", "write_path"} <= dropped
