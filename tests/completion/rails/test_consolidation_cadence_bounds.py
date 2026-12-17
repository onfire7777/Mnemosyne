"""§31 rail 7. Exercise policy-ops cadence separately from the five-step and 24h worker bounds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from mnemosyne.consolidation import ConsolidationWorker
from mnemosyne.self_optimization import validate_policy_ops_bundle

from tests.records import seed_evidence

from .conftest import TENANT, USER, fresh_engine


def _bundle_with_cadence(window_hours: float, updates_per_day: int) -> dict:
    weights = {"base_level": 0.35, "semantic": 0.35, "importance": 0.20, "recency": 0.10}
    variant = {
        "id": "v1",
        "activation_weights": dict(weights),
        "abstention_threshold": 0.4,
        "top_k": 8,
        "shadow_mode": True,
    }
    return {
        "tenant_id": TENANT,
        "metric": "retrieval_quality",
        "variants": [variant, {**variant, "id": "v2"}],
        "outcomes": [
            {"variant_id": "v1", "reward": 0.9, "reward_source": "external_eval"},
            {"variant_id": "v2", "reward": 0.5, "reward_source": "external_eval"},
            {"variant_id": "v1", "reward": 0.8, "reward_source": "external_eval"},
        ],
        "tripwires": [{"id": "t1", "diversity": 0.5, "proxy_score": 0.6, "true_score": 0.6}],
        "cadence": {"window_hours": window_hours, "max_updates_per_day": updates_per_day},
        "promotion": {"mode": "shadow", "production_mutation": False},
    }


# --- Surface A: policy-ops cadence guard (ENFORCED proxy) ----------------------

def test_policy_ops_rejects_cadence_window_too_short():
    report = validate_policy_ops_bundle(_bundle_with_cadence(window_hours=0.25, updates_per_day=2))
    codes = {f["code"] for f in report["findings"]}
    assert "cadence_window_too_short" in codes
    assert report["ok"] is False


def test_policy_ops_rejects_too_many_updates_per_day():
    report = validate_policy_ops_bundle(_bundle_with_cadence(window_hours=2.0, updates_per_day=999))
    codes = {f["code"] for f in report["findings"]}
    assert "cadence_updates_too_frequent" in codes


def test_policy_ops_accepts_cadence_within_bounds():
    report = validate_policy_ops_bundle(_bundle_with_cadence(window_hours=6.0, updates_per_day=2))
    codes = {f["code"] for f in report["findings"]}
    assert "cadence_window_too_short" not in codes
    assert "cadence_updates_too_frequent" not in codes


def _worker_pass():
    engine = fresh_engine()
    cid = seed_evidence(
        engine, TENANT, USER, "A recurring workflow should consolidate on a bounded cadence.",
        source_type="episode", trust_tier=0, access_policy={"tenant": TENANT},
    )
    worker = ConsolidationWorker(engine, gate_cases=[])
    start = datetime(2026, 6, 23, 12, tzinfo=UTC)

    def run(step=None, elapsed=timedelta()):
        payload = {
            "tenant_id": TENANT, "branch": "main", "source_evidence_cids": [cid],
            "passes": ["summarizer"], "now": (start + elapsed).isoformat(),
        }
        if step is not None:
            payload["consolidation_step"] = step
        result = worker.run_queue_payload(payload)
        assert next(item for item in result.pass_results if item["name"] == "summarizer")["status"] == "complete"

    run(0)
    return run


def test_back_to_back_consolidation_passes_are_rate_limited_to_five_steps():
    run = _worker_pass()
    for step in (0, None, 4):
        with pytest.raises(RuntimeError, match="5-step .*cadence lower bound"):
            run(step)
    run(5)


def test_stale_consolidation_pass_is_allowed_after_twenty_four_hours():
    run = _worker_pass()
    with pytest.raises(RuntimeError, match="cadence lower bound"):
        run(1, timedelta(days=1, seconds=-1))
    run(1, timedelta(days=1))
