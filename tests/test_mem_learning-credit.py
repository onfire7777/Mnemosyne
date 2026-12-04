"""Item credit pools randomized trials across task classes under the unchanged gate."""

from copy import deepcopy

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.guards import LearningGuardError, _validate_credit, _validate_stats
from mnemosyne.experience.runtime import LearningRuntime, stat_key
from mnemosyne.experience.utility import pooled_randomized_counts


def _trial(runtime, state, index, *, effect, propensity=0.5, served=None, user="u"):
    """One verified turn whose request wording (task class) is never repeated."""
    served = index % 2 == 1 if served is None else served
    outcome = effect if served else -effect
    item = {"kind": "item", "item_id": "memory", "revision": 1, "routes": []}
    rid = f"r{index}"
    state["receipts"][rid] = {"id": rid, "created_at": "2026-11-10T00:00:00+00:00", "turn_index": index,
        "items": [item] if served else [], "eligible_targets": [item],
        "selection_exposures": [{**item, "served": served, "propensity": propensity}]}
    episode = {"id": str(index), "tenant_id": "t", "user_id": user, "session_id": f"s{index}",
        "task_class": f"wording-{index}", "status": "resolved", "reward": outcome, "rpe": outcome,
        "receipt_ids": [rid], "turn_index": index, "resolved_turn_index": index + 1,
        "resolved_at": "2026-11-10T00:00:01+00:00", "outcome_version": 2,
        "target_outcomes": {"memory": {"value": effect, "rpe": effect}} if served else {},
        "cited_cids": ["memory"] if served else [], "signals": [{"kind": "verifier", "value": outcome}]}
    state["episodes"][str(index)] = episode
    before = deepcopy(state)
    runtime._credit(state, episode)
    _validate_stats(before, state, "resolve", _validate_credit(before, state, "resolve"))


@pytest.mark.parametrize("effect", [1, -1])
def test_singleton_wordings_reach_the_unchanged_gate_through_pooled_counts(effect):
    runtime = LearningRuntime(LocalMemoryEngine())
    state = runtime.writer.read("t")
    for index in range(36):
        _trial(runtime, state, index, effect=effect)
    assert all(state["stats"][stat_key("item", "memory", 1, f"wording-{index}")]["n"] <= 1 for index in range(36))
    assert state["credit"] and {row["contingency_scope"] for row in state["credit"].values()} == {"pooled"}
    assert all(min(row["served_n"], row["control_n"]) >= 8 for row in state["credit"].values())
    forged = deepcopy(state)
    next(iter(forged["credit"].values()))["served_n"] += 1
    with pytest.raises(LearningGuardError):
        _validate_credit({"credit": {}}, forged, "resolve")


def test_rows_randomized_at_different_rates_are_not_pooled():
    runtime = LearningRuntime(LocalMemoryEngine())
    state = runtime.writer.read("t")
    _trial(runtime, state, 0, effect=1, propensity=0.5, served=True)
    state["episodes"]["1"] = {**state["episodes"]["0"], "id": "1", "receipt_ids": ["r1"]}
    state["receipts"]["r1"] = {**state["receipts"]["r0"], "id": "r1", "selection_exposures": [
        {**state["receipts"]["r0"]["selection_exposures"][0], "propensity": 0.9}]}
    runtime._credit(state, state["episodes"]["1"])
    assert state["stats"][stat_key("item", "memory", 1, "wording-0")]["randomized_propensity"] is None
    assert pooled_randomized_counts(state, "item", "memory", 1, 0.5)["served_n"] == 0


def _first_credit(rng, served_rate, control_rate, opportunities, *, classes=1, pooled=True):
    """Opportunity at which the unchanged Wilson gate first grants beneficial credit."""
    from mnemosyne.experience.stats import contingency_lower_bound

    state = {"episodes": {str(c): {"task_class": f"c{c}", "status": "resolved"} for c in range(classes)},
             "stats": {stat_key("item", "m", 1, f"c{c}"): {"randomized_propensity": 0.9} for c in range(classes)}}
    for step in range(1, opportunities + 1):
        row = state["stats"][stat_key("item", "m", 1, f"c{step % classes}")]
        served = rng.random() < 0.9  # default 10% withholding
        arm = "served" if served else "control"
        row["randomized_" + arm + "_n"] = row.get("randomized_" + arm + "_n", 0) + 1
        row["randomized_" + arm + "_successes"] = row.get("randomized_" + arm + "_successes", 0) + (
            rng.random() < (served_rate if served else control_rate))
        if not served:
            continue  # credit is only issued on a served opportunity
        counts = (pooled_randomized_counts(state, "item", "m", 1, 0.9) if pooled
                  else {field: row.get("randomized_" + field, 0)
                        for field in ("served_n", "served_successes", "control_n", "control_successes")})
        bound = contingency_lower_bound(counts["served_successes"], counts["served_n"],
                                        counts["control_successes"], counts["control_n"])
        if bound is not None and bound > 0:
            return step
    return float("inf")


def test_pooling_speeds_credit_without_raising_false_credit():
    import random
    import statistics

    rng = random.Random(7)
    false_credit = sum(_first_credit(rng, 0.7, 0.7, 500, classes=5) < float("inf") for _ in range(200))
    assert false_credit / 200 <= 0.10
    medians = {}
    for pooled in (False, True):
        rng = random.Random(11)
        medians[pooled] = statistics.median(
            _first_credit(rng, 0.7, 0.5, 1500, classes=5, pooled=pooled) for _ in range(40))
    # Regression numbers for a 20-point lift spread over five wordings.
    assert medians[True] <= 300 < medians[False]


def test_shadow_replay_measures_utility_order_and_changes_nothing():
    from mnemosyne.experience.utility import shadow_replay

    state = {"episodes": {"e": {"id": "e", "status": "resolved", "task_class": "x", "receipt_ids": ["r"],
                                "cited_cids": ["b"], "target_outcomes": {"b": {"value": 1}},
                                "signals": [{"kind": "verifier", "value": 1}]}},
             "receipts": {"r": {"items": [{"kind": "item", "item_id": "a", "routes": ["lexical"]},
                                          {"kind": "item", "item_id": "b", "routes": ["lexical", "graph"]}],
                                "selection_exposures": [
                                    {"kind": "item", "item_id": "a", "selection_score": 1.0, "utility": 0.9},
                                    {"kind": "item", "item_id": "b", "selection_score": 0.95, "utility": 1.1}]}}}
    frozen = deepcopy(state)
    result = shadow_replay(state)
    assert state == frozen
    assert result["receipts"] == 1 and result["utility_ndcg"] == 1.0 > result["frozen_ndcg"]
    assert result["routes"] == {"x": {"lexical": {"cited_verified": 1, "uncited": 1},
                                      "graph": {"cited_verified": 1, "uncited": 0}}}
