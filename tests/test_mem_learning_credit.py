"""Item credit pools across request wordings without loosening its gates."""

from copy import deepcopy

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.guards import LearningGuardError, _validate_credit, _validate_stats
from mnemosyne.experience.monitors import diagnostics
from mnemosyne.experience.runtime import LearningRuntime, stat_key
from mnemosyne.experience.utility import pool_task_class, pooled_randomized_counts, selection_utility


def test_one_credit_scan_ranks_only_applied_feedback_for_this_owner_and_revision(monkeypatch):
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    runtime = LearningRuntime(engine)
    red, blue, green, purple, orange = ids = [engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="note",
        content=f"{color} badges are available at Nebula.", access_policy={"tenant": "t"},
    )) for color in ("red", "blue", "green", "purple", "orange")]

    def recall():
        return runtime.prepare_context("t", "u", "s", "Which badges are available at Nebula?", record=False)

    task, pool = recall()["task_class"], pool_task_class("u")
    state = runtime.writer.read("t")
    state["episodes"] = {owner: {"user_id": owner, "session_id": "s", "cited_cids": ids,
                                 "target_outcomes": {k: {"value": -1 if k == red else 1} for k in ids}} for owner in ("u", "peer")}
    reads = 0

    class Credit(dict):
        def get(self, key, default=None):
            nonlocal reads
            reads += key == "target_id"
            return super().get(key, default)

    state["credit"] = {}
    for i, (cid, scope, owner, revision, weight) in enumerate([
        (red, task, "u", 1, .9), (blue, pool, "u", 1, 1.12), (purple, task, "peer", 1, 1.15),
        (orange, task, "u", 2, 1.15), (green, task, "u", 1, 1.1), (green, pool, "u", 1, 1.15),
    ]):
        state["credit"][i] = Credit(target_kind="item", target_id=cid, revision=revision,
                                    task_class=scope, episode_id=owner, step=weight - 1, evidence_version=5)
        state["stats"][stat_key("item", cid, revision, scope)] = {"utility": weight}
    # A rollback overrides the pool, and a high score alone cannot carry credit to another revision.
    state["stats"][stat_key("item", green, 1, task)]["utility"] = 1
    state["stats"][stat_key("item", orange, 1, task)] = {"utility": 1.15}
    monkeypatch.setattr(runtime.writer, "read", lambda tenant: state)
    hits = recall()["hits"]
    assert hits[0]["id"] == blue and hits[-1]["id"] == red
    assert {h["id"]: h["learning_utility"] for h in hits} == dict(zip(ids, [.9, 1.12, 1, 1, 1], strict=True))
    assert reads <= len(state["credit"])
    state["credit"].clear()
    assert all(h["learning_utility"] == 1 for h in recall()["hits"])


def _trial(runtime, state, index, *, effect, propensity=0.5, served=None, user="u", task=None, session=None):
    """One verified turn whose request wording (task class) is never repeated."""
    served = index % 2 == 1 if served is None else served
    outcome = effect if served else -effect
    item = {"kind": "item", "item_id": "memory", "revision": 1, "routes": []}
    rid = f"r{index}"
    state["receipts"][rid] = {"id": rid, "created_at": "2026-11-10T00:00:00+00:00", "turn_index": index,
        "items": [item] if served else [], "eligible_targets": [item],
        "selection_exposures": [{**item, "served": served, "propensity": propensity}]}
    episode = {"id": str(index), "tenant_id": "t", "user_id": user, "session_id": session or f"s{index}",
        "task_class": task or f"wording-{index}", "status": "resolved", "reward": outcome, "rpe": outcome,
        "receipt_ids": [rid], "turn_index": index, "resolved_turn_index": index + 1,
        "resolved_at": "2026-11-10T00:00:01+00:00", "outcome_version": 2,
        "target_outcomes": {"memory": {"value": effect, "rpe": effect}} if served else {},
        "cited_cids": ["memory"] if served else [], "signals": [{"kind": "verifier", "value": outcome}]}
    state["episodes"][str(index)] = episode
    before = deepcopy(state)
    runtime._credit(state, episode)
    _validate_stats(before, state, "resolve", _validate_credit(before, state, "resolve"))


@pytest.mark.parametrize("effect", [1, -1])
def test_singleton_wordings_pool_into_guarded_item_credit(effect):
    runtime = LearningRuntime(LocalMemoryEngine())
    state = runtime.writer.read("t")
    for index in range(36):
        _trial(runtime, state, index, effect=effect)
    assert all(state["stats"][stat_key("item", "memory", 1, f"wording-{index}")]["n"] <= 1 for index in range(36))
    scopes = {(row["task_class"].startswith("pool:"), row["contingency_scope"]) for row in state["credit"].values()}
    assert scopes == {(False, "pooled"), (True, "pooled")}
    assert all(min(row["served_n"], row["control_n"]) >= 8 for row in state["credit"].values())
    # A wording never seen before uses the user's pooled credit, still bounded.
    utility = selection_utility(state, "item", "memory", 1, "brand-new wording", user_id="u")
    assert (utility - 1) * effect > 0 and 0.8 <= utility <= 1.2
    assert selection_utility(state, "item", "memory", 1, "brand-new wording", user_id="other") == 1
    forged = deepcopy(state)
    pooled = next(key for key, row in forged["credit"].items() if row["task_class"] == pool_task_class("u"))
    forged["credit"][pooled]["served_n"] += 1
    with pytest.raises(LearningGuardError):
        _validate_credit({"credit": {}}, forged, "resolve")


@pytest.mark.parametrize("effect", [1, -1])
def test_item_movement_budget_preserves_all_observed_statistics(effect):
    runtime = LearningRuntime(LocalMemoryEngine())
    state = runtime.writer.read("t")
    for i in range(50):
        _trial(runtime, state, i, effect=effect, task="deploy", session="s", served=i >= 20)
    row = state["stats"][stat_key("item", "memory", 1, "deploy")]
    assert (row["served_n"], row["control_n"], row["verified_n"]) == (30, 20, 30)
    # Both the exact score and its pool draw from one budget per item.
    steps = list(state["credit"].values())
    assert {entry["task_class"] for entry in steps if entry["step"]} == {"deploy", pool_task_class("u")}
    assert sum(entry["step"] for entry in steps) == pytest.approx(0.1 * effect)
    assert [entry["step"] for entry in steps if entry["episode_id"] == "49"] == [0, 0]
    _trial(runtime, state, 50, effect=effect, task="deploy", session="next", served=True)
    assert any(entry["step"] * effect > 0 for entry in state["credit"].values() if entry["episode_id"] == "50")


def test_pooled_control_is_counted_once_per_write_and_independent_review():
    runtime = LearningRuntime(LocalMemoryEngine())
    state = runtime.writer.read("t")
    # One control's exact JSON spelling must count in both passes.
    task = 'form "A"\\\n[Русский] 🦉'
    for i in range(15):
        _trial(runtime, state, i, effect=1, task=task if i == 0 else None)
    assert not state["credit"]  # seven exposures cannot authorize a step
    reads = 0

    class Control(dict):
        def get(self, key, default=None):
            nonlocal reads
            reads += key == "randomized_propensity"
            return super().get(key, default)

    key = stat_key("item", "memory", 1, task)
    control = state["stats"][key] = Control(state["stats"][key])
    before = deepcopy(state)
    _trial(runtime, state, 15, effect=1)
    assert {row["task_class"] for row in state["credit"].values()} == {pool_task_class("u"), "wording-15"}
    assert reads <= 2
    broken = deepcopy(state)
    broken["stats"][stat_key("item", "memory", 1, "wording-15")]["utility"] = 1
    with pytest.raises(LearningGuardError, match="step"):
        _validate_stats(before, broken, "resolve", _validate_credit(before, broken, "resolve"))
    control["randomized_control_n"] -= 1
    with pytest.raises(LearningGuardError, match="do not match"):
        _validate_credit({"credit": {}}, state, "resolve")


def test_explicit_task_named_like_the_user_pool_earns_one_step():
    runtime = LearningRuntime(LocalMemoryEngine())
    state = runtime.writer.read("t")
    for i in range(16):
        _trial(runtime, state, i, effect=1, task=pool_task_class("u"))
    (credit,) = state["credit"].values()
    assert credit["contingency_scope"] == "class" and 0 < credit["step"] <= 0.1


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


def test_calibration_monitor_reaches_its_minimum_across_singleton_wordings():
    runtime = LearningRuntime(LocalMemoryEngine())
    contexts = [runtime.prepare_context(
        "calibration", "alice", f"forecast-{index}", f"Calculate {index} plus 2",
        available_tools=["calculator"],
    ) for index in range(100)]
    assert len({context["task_class"] for context in contexts}) == 100
    for index, context in enumerate(contexts):
        observed = runtime.observe_turn(
            "calibration", "alice", f"forecast-{index}", f"Calculate {index} plus 2", "",
            tool_events=[{"name": "calculator", "source": "tool", "status": "ok",
                          "verdict": True, "output": str(index + 2)}],
            receipt_ids=[context["receipt_id"]],
        )
        runtime.resolve("calibration", observed["episode_id"])
    failures = diagnostics(runtime.writer.read("calibration"),
                           source_lookup=lambda cid: runtime.engine.get_evidence("calibration", cid))
    assert {row.get("task_class") for row in failures if row["class"] == "X5"} == {pool_task_class("alice")}


def test_acceptance_only_history_does_not_freeze_learning_through_the_user_pool(monkeypatch):
    from datetime import UTC, datetime, timedelta

    # Model replies one second apart, inside the 15-minute feedback window.
    start = datetime(2026, 5, 1, tzinfo=UTC)
    monkeypatch.setattr("mnemosyne.experience.runtime.now", lambda: start + timedelta(seconds=index))
    runtime = LearningRuntime(LocalMemoryEngine())
    for index in range(101):
        query = f"how do I rename file number {index} in my repo"
        context = runtime.prepare_context("t", "alice", "s", query)
        # Each "thanks" resolves the previous turn with acceptance only, never a verifier.
        runtime.observe_turn("t", "alice", "s", "thanks, that worked. " + query, "use git mv",
                             receipt_ids=[context["receipt_id"]])
    state = runtime.writer.read("t")
    turns = sorted(state["episodes"].values(), key=lambda row: row["turn_index"])
    assert [turn["status"] for turn in turns] == ["resolved"] * 100 + ["open"]
    assert not any(row["class"] == "X5" for row in diagnostics(state))
    runtime.consolidate("t")
    assert not runtime.writer.read("t")["policy"].get("frozen")


def _pooled_runtime(path=None):
    """Real runtime where 48 differently worded verified turns earn pooled item credit."""
    from mnemosyne.hosts.codex import _bound_verifications, _tool_event
    from mnemosyne.models import Evidence

    from mnemosyne.sqlite_engine import SqliteEngine

    engine = LocalMemoryEngine() if path is None else SqliteEngine(path)
    engine.policy.token_budget = 16000
    engine.policy.learning_exploration_rate = 0.5
    runtime = LearningRuntime(engine)
    cid = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="note",
        content="The Zephyr launch code is cobalt.", access_policy={"tenant": "t"}))
    episodes = []
    for index in range(48):
        session, query = f"trial-{index}", f"Zephyr launch code, ask {index}"
        context = runtime.prepare_context("t", "u", session, query)
        served = cid in {item["id"] for item in context["hits"]}
        answer = "cobalt" if served else "silver"
        event = _tool_event("reference_checker", {"verdict": answer == "cobalt", "check_id": "code",
            "target_ids": [cid] if served else [], "receipt_id": context["receipt_id"],
            "claims": [{"evidence_cids": [cid]}] if served else []}, tool_id=f"check-{index}")
        events = _bound_verifications([event], [], context["receipt_id"], [], [], [cid] if served else [])
        # No stored user text: captured questions would crowd the note out of later recalls.
        observed = runtime.observe_turn("t", "u", session, "", answer,
            receipt_ids=[context["receipt_id"]], tool_events=events)
        episodes.append(runtime.resolve("t", observed["episode_id"]))
    if path is not None:
        engine.close()
        engine = SqliteEngine(path)
        runtime = LearningRuntime(engine)
    state = runtime.writer.read("t")
    assert len({row["task_class"] for row in episodes}) == 48
    pool = [row for row in state["credit"].values() if row["task_class"] == pool_task_class("u")]
    assert pool and selection_utility(state, "item", cid, 1, "a wording never used", user_id="u") > 1
    # Each wording was new. Its exact score must include the very first step,
    # even when pooling read the same row after its creation.
    for row in pool:
        task = state["episodes"][row["episode_id"]]["task_class"]
        assert selection_utility(state, "item", cid, 1, task, user_id="u") > 1
    return engine, runtime, cid, state, pool


def test_erasing_a_contributing_turn_rebuilds_pooled_credit(tmp_path):
    engine, runtime, cid, state, pool = _pooled_runtime(tmp_path)
    erased = pool[-1]["episode_id"]
    runtime.erase("t", state["episodes"][erased]["source_cids"][0])
    state = runtime.writer.read("t")
    assert not state["policy"].get("frozen") and not state["defects"]
    assert all(row["episode_id"] != erased for row in state["credit"].values())
    assert any(row["task_class"] == pool_task_class("u") for row in state["credit"].values())
    engine.close()



def test_reprocessing_a_contributing_class_retracts_pooled_credit_elsewhere(monkeypatch):
    from mnemosyne.experience import guards, signals

    engine, runtime, cid, state, _ = _pooled_runtime()
    credited = {row["episode_id"] for row in state["credit"].values()}
    # A withheld (control) turn with no credit of its own still fed every pooled contingency.
    control = next(key for key, row in state["episodes"].items() if key not in credited
                   and not row.get("cited_cids") and row["status"] == "resolved")
    original = signals.reprocessed_episode
    repaired = lambda episode, *args, **kwargs: (  # noqa: E731
        {**episode, "reprocess_note": 1} if episode["id"] == control else original(episode, *args, **kwargs))
    monkeypatch.setattr(signals, "reprocessed_episode", repaired)
    monkeypatch.setattr(guards, "reprocessed_episode", repaired)
    assert runtime.reprocess_outcomes("t")["episode_ids"] == [control]
    state = runtime.writer.read("t")
    assert not state["policy"].get("frozen") and not state["defects"]
    assert not any(row.get("contingency_scope") == "pooled" and row["target_id"] == cid
                   for row in state["credit"].values())
    assert selection_utility(state, "item", cid, 1, "a wording never used", user_id="u") == 1
    engine.close()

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
    import math

    for copies in (1, 2):
        # A replayed receipt or repeated exposure must not manufacture more credit.
        state["episodes"]["e"]["receipt_ids"] = ["r"] * copies
        for field in ("items", "selection_exposures"):
            state["receipts"]["r"][field] *= copies
        frozen = deepcopy(state)
        result = shadow_replay(state)
        assert state == frozen
        assert result["receipts"] == 1 and result["utility_ndcg"] == 1.0
        assert result["frozen_ndcg"] == 1 / math.log2(copies + 2)
        assert result["routes"] == {"x": {"lexical": {"cited_verified": 1, "uncited": 1},
                                          "graph": {"cited_verified": 1, "uncited": 0}}}
