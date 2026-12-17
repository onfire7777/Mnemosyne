"""Opt-in learning-history retention drops old terminal history without changing what learning derives.

Every statistic the runtime computes from episodes and receipts is taken before
and after retention on the same store and must agree. Local and SQLite always
run; PostgreSQL runs the same path when MNEMOSYNE_POSTGRES_DSN is set.
"""

from __future__ import annotations

import copy
import math
import os
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience import monitors, retention
from mnemosyne.experience.guards import LearningGuardError, _folded_bounds, _outcome_bounds
from mnemosyne.experience.integration import consolidation_triggers, end_learning_session
from mnemosyne.experience.receipts import digest
from mnemosyne.experience.runtime import LearningRuntime, _calibration_bins
from mnemosyne.experience.store import _to_plain
from mnemosyne.experience.utility import pooled_randomized_counts
from mnemosyne.hosts.codex_learning import learning_progress
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
from mnemosyne.security import SessionIdentity
from mnemosyne.sqlite_engine import SqliteEngine

TENANT = "t"
LATER = datetime.now(UTC) + timedelta(days=400)


@pytest.fixture(params=["local", "sqlite", "postgres"])
def engine(request, tmp_path):
    if request.param == "local":
        value = LocalMemoryEngine(tmp_path / "memory.json")
    elif request.param == "sqlite":
        value = SqliteEngine(tmp_path / "sqlite")
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("live PostgreSQL DSN not configured")
        from mnemosyne.postgres_engine import PostgresEngine

        value = PostgresEngine(dsn)
    global TENANT
    TENANT = f"retention-{request.param}-{os.urandom(4).hex()}"
    yield value
    if hasattr(value, "close_connections"):
        value.close_connections()
    else:
        value.close()


def _turn(runtime, session, query, index, *, observation=False, grade=True):
    receipt = runtime.prepare_context(TENANT, "u", session, query)
    observed = runtime.observe_turn(
        TENANT, "u", session, query, f"tool {index % 5}", receipt_ids=[receipt["receipt_id"]],
        observation_id=f"turn-{index}" if observation else None)
    if grade:
        if index % 4 == 1:
            runtime.record_signal(TENANT, episode_id=observed["episode_id"], kind="acceptance", value=1)
        runtime.record_signal(TENANT, episode_id=observed["episode_id"], kind="verifier",
                              value=-1 if index % 3 == 0 else 1, final=True)
    return observed["episode_id"]


def _history(engine) -> LearningRuntime:
    """Sessions with repeated and one-off requests, failures, acceptance-only proxies,
    ungraded turns, receipt-less turns, orphan receipts and one erasure."""
    engine.policy.learning_withhold_enabled = True
    for i in range(24):
        engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id="u", actor="user", source_type="note",
            content=f"Project {i} builds with tool {i % 5} and ships on day {i % 4}.",
            access_policy={"tenant": TENANT}))
    runtime = LearningRuntime(engine)
    # Early sessions ask one-off questions; later ones repeat requests across sessions.
    episodes = [_turn(runtime, f"s{index // 3}", f"what does project {index} ship" if index < 12
                      else f"which tool builds project {index % 7}", index,
                      observation=bool(index % 2), grade=index % 5 != 4) for index in range(30)]
    for index in range(6):  # receipt-less turns, as hosts without prepare_context record them
        observed = runtime.observe_turn(TENANT, "u", f"bare{index // 2}", f"plain note {index}", "ok")
        runtime.record_signal(TENANT, episode_id=observed["episode_id"], kind="tests",
                              value=1 if index % 2 else -1, final=True)
    for index in range(3):  # decisions whose turn was never observed
        runtime.prepare_context(TENANT, "u", "orphan", f"which tool builds project {index}")
    for session in {f"s{index // 3}" for index in range(30)} | {f"bare{index}" for index in range(3)}:
        runtime.end_session(TENANT, session)  # ungraded turns become "unknown"
    from mnemosyne.experience.integration import _after_outcomes

    _after_outcomes(runtime, TENANT, "u")  # consolidates and completes the due cadence triggers
    for index in range(30, 36):  # failures no consolidation has claimed yet, then two newer sessions
        _turn(runtime, f"late{(index - 30) // 2}", f"which day ships project {index % 4}", index * 3)
    runtime.consolidate(TENANT)
    # Forget one turn: its tombstone and session must survive retention.
    forgotten = runtime.episode(TENANT, episodes[4])
    runtime.erase(TENANT, next(cid for cid in forgotten["source_cids"]
                               if runtime.engine.get_evidence(TENANT, cid).actor == "user"))
    return runtime


def _targets(state):
    found = set()
    for receipt in state["receipts"].values():
        for item in [*receipt.get("items", []), *receipt.get("eligible_targets", [])]:
            found.add((item["kind"], item["item_id"], item["revision"]))
            for row in receipt.get("selection_exposures", []):
                found.add((row["kind"], row["item_id"], row["revision"], row.get("propensity")))
    return found


def _rebuild(runtime, state, classes=None):
    """The stats erase (all classes) and outcome reprocessing (some classes) rebuild."""
    stats = retention.rebuild_base(state, state["stats"], classes)
    scratch = {**state, "stats": stats, "credit": {}}
    for row in sorted(state["episodes"].values(), key=lambda e: (e["created_at"], e["id"])):
        if (row["status"] == "resolved" and row.get("learning_collected", True)
                and (classes is None or row["task_class"] in classes)):
            runtime._credit(scratch, row, rebuild=True)
    return {key: {name: value for name, value in row.items() if name != retention.TAG}
            for key, row in scratch["stats"].items()}


def _derived(runtime, monkeypatch, targets, sessions):
    state = runtime.writer.read(TENANT)
    episodes = state["episodes"]
    for name, value in {"CALIBRATION_MIN_EPISODES": 1, "CALIBRATION_MAX_ERROR": -1.0,
                        "PROXY_MIN_EPISODES": 1, "PROXY_MAX_GAP": -10.0,
                        "EXPLORATION_MIN_RECEIPTS": 1, "EXPLORATION_FLOOR": 1.1}.items():
        monkeypatch.setattr(monitors, name, value)  # every monitor reports, so its counts are compared
    outcome, verified = _outcome_bounds(episodes.values(), state["receipts"], _folded_bounds(state))
    completed = set(state["policy"].get("host_consolidation", {}).get("u", {}).get("completed", []))
    resolved = [row for row in episodes.values() if row["status"] == "resolved"]
    classes = {row["task_class"] for row in resolved} | retention.resolved_classes(state)
    tails = {}
    for session in sessions:
        rows = sorted((row for row in episodes.values() if row["session_id"] == session and row["status"] != "erased"),
                      key=lambda e: (e["created_at"], e["id"]))
        tails[session] = (retention.session_tail(state, "u", session)
                          + [cid for row in rows for cid in row.get("source_cids", [])])[-retention.SESSION_TAIL:]
    breaker = {}
    live = {key for key, row in state["artifacts"].items() if retention._installable(state, key)}
    for task in classes:
        # Every installed-behaviour case: the breaker reads the newest 40 participating outcomes.
        for installed, promoted in ((set(), False), (live, False), (set(), True), (live, True)):
            window = runtime._breaker_window(state, task, "u", installed, promoted)
            breaker[(task, bool(installed), promoted)] = (len(window) >= retention.BREAKER_WINDOW,
                                                          window[-retention.BREAKER_WINDOW:])
    examples = [{"confidence": row["prediction"],
                 "correct": sum(s["value"] * s["weight"] for s in row["signals"] if s["kind"] in {"verifier", "tests"}) > 0}
                for row in resolved if any(s["kind"] in {"verifier", "tests"} for s in row["signals"])]
    examples += retention.calibration_examples(state)
    posterior = {}
    pooled = {}
    for target in targets:
        if len(target) == 4:
            pooled[target] = pooled_randomized_counts(state, *target)
            continue
        for task in [*sorted(classes)[:6], "unseen-request"]:  # an unseen request borrows from every class
            value = runtime._target_posterior(state, *target, task)
            posterior[(*target, task)] = (value.alpha, value.beta, value.n)
    return {
        "bounds": {key: outcome.get(key) for key in state["stats"]},
        "verified": {key: verified.get(key) for key in state["stats"]},
        "diagnostics": monitors.diagnostics(state),
        "monitor_resolved": (sum(row["status"] == "resolved" for row in episodes.values())
                             + retention._part(state, retention.SUMMARY).get("resolved", 0)),
        "calibration": _calibration_bins(state),
        "cadence": consolidation_triggers(state, "u") - completed,
        "classes": classes,
        "replay_counts": Counter(row["task_class"] for row in episodes.values()) + Counter(retention.class_counts(state)),
        "seed_receipts": len(state["receipts"]) + retention.receipt_count(state),
        "turns": {session: sum(row["session_id"] == session and not row.get("feedback_for_episode_id")
                               for row in episodes.values()) + retention.session_turns(state, session)
                  for session in sessions},
        "owners": {session: sorted({str(row["user_id"]) for row in episodes.values() if row["session_id"] == session}
                                   | set(retention.session_users(state, session))) for session in sessions},
        "tails": tails,
        "breaker": breaker,
        "examples": sorted((row["confidence"], row["correct"]) for row in examples),
        "progress": learning_progress(_to_plain(state)),
        "posterior": posterior,
        "pooled": pooled,
        "rebuild": _rebuild(runtime, state),
        "reprocess": {task: _rebuild(runtime, state, {task}) for task in sorted(classes)[:4]},
    }


def _same(left, right, path="derived"):
    if isinstance(left, float) or isinstance(right, float):
        assert math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12), path
    elif isinstance(left, dict) and isinstance(right, dict):
        assert left.keys() == right.keys(), (path, left.keys() ^ right.keys())
        for key in left:
            _same(left[key], right[key], f"{path}[{key!r}]")
    elif isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        assert len(left) == len(right), path
        for index, (a, b) in enumerate(zip(left, right)):
            _same(a, b, f"{path}[{index}]")
    else:
        assert left == right, path


def test_retention_changes_no_derived_statistic(engine, monkeypatch):
    runtime = _history(engine)
    state = runtime.writer.read(TENANT)
    targets = _targets(state)
    sessions = sorted({row["session_id"] for row in state["episodes"].values()})
    before = _derived(runtime, monkeypatch, targets, sessions)
    keys_before = {"episodes": set(state["episodes"]), "receipts": set(state["receipts"])}
    erased = {key for key, row in state["episodes"].items() if row["status"] == "erased"}
    assert erased and before["diagnostics"] and before["rebuild"]

    report = retention.run(runtime, TENANT, days=90, now=LATER)
    assert report["dry_run"] and not report["applied"] and report["episodes"] > 0
    assert set(runtime.writer.read(TENANT)["episodes"]) == keys_before["episodes"]  # a report writes nothing

    applied = retention.run(runtime, TENANT, days=90, apply=True, now=LATER)
    assert applied["applied"] and applied["episodes"] == report["episodes"] > 0 and applied["receipts"] > 0
    after_state = runtime.writer.read(TENANT)
    assert len(after_state["episodes"]) < len(keys_before["episodes"])
    assert len(after_state["receipts"]) < len(keys_before["receipts"])
    assert erased <= set(after_state["episodes"])  # tombstones keep forgotten turns from returning
    assert retention.class_counts(after_state)  # at least one class folded
    _same(before, _derived(runtime, monkeypatch, targets, sessions))

    # A second pass finds nothing new and still changes nothing derived.
    again = retention.run(runtime, TENANT, days=90, apply=True, now=LATER)
    assert again["episodes"] == 0 and again["receipts"] == 0
    _same(before, _derived(runtime, monkeypatch, targets, sessions))
    monkeypatch.undo()
    assert monitors.run_monitors(runtime.writer, TENANT)["resolved_episodes"] == before["monitor_resolved"]


def test_retained_store_keeps_serving_and_learning(engine, monkeypatch):
    runtime = _history(engine)
    before = runtime.writer.read(TENANT)
    dropping = set(retention.plan(runtime, TENANT, before, days=90, now=LATER)["episodes"])
    index = next(i for i in range(13, 30, 2)
                 if digest(["host_observation", TENANT, "u", f"s{i // 3}", f"turn-{i}"]) in dropping)
    dropped_session = f"s{index // 3}"
    replay_id = digest(["host_observation", TENANT, "u", dropped_session, f"turn-{index}"])
    turns = sum(row["session_id"] == dropped_session and not row.get("feedback_for_episode_id")
                for row in before["episodes"].values())
    retention.run(runtime, TENANT, days=90, apply=True, now=LATER)
    state = runtime.writer.read(TENANT)
    assert replay_id not in state["episodes"]

    # A host replaying a folded turn gets idempotency, not a duplicate episode.
    replay = runtime.observe_turn(TENANT, "u", dropped_session, f"which tool builds project {index % 7}",
                                  f"tool {index % 5}", observation_id=f"turn-{index}")
    assert replay == {"episode_id": replay_id, "already_observed": True, "erased": False,
                      "memory_formation": [], "retained": True}
    identity = SessionIdentity(TENANT, "u", "agent", 1, session_id=dropped_session, agent_id="host")
    delivered = MemoryTools(engine).observe_turn(
        TENANT, "u", dropped_session, f"which tool builds project {index % 7}", f"tool {index % 5}",
        observation_id=f"turn-{index}", session_identity=identity,
    )
    assert delivered == {**replay, "working_item_ids": []}
    assert replay_id not in runtime.writer.read(TENANT)["episodes"]
    # A resumed folded session continues its turn numbering.
    receipt = runtime.prepare_context(TENANT, "u", dropped_session, "which tool builds project 0")
    observed = runtime.observe_turn(TENANT, "u", dropped_session, "which tool builds project 0", "tool 0",
                                    receipt_ids=[receipt["receipt_id"]])
    assert runtime.episode(TENANT, observed["episode_id"])["turn_index"] == turns
    resolved = runtime.record_signal(TENANT, episode_id=observed["episode_id"], kind="verifier",
                                     value=1, final=True)
    assert resolved["status"] == "resolved"
    # A folded session keeps its owner.
    with pytest.raises(PermissionError):
        end_learning_session(runtime, TENANT, "intruder", dropped_session, consolidate=False)
    runtime.consolidate(TENANT)

    # Erasure after retention rebuilds from the folded prefix: rows of classes it does not reach
    # keep their counters, including rows a retained outcome changed after folding.
    current = runtime.writer.read(TENANT)
    checkpoint = retention._part(current, retention.CHECKPOINT)
    cid = next(cid for row in current["episodes"].values()
               if row["status"] == "resolved" for cid in row["source_cids"])
    reached = {row["task_class"] for row in current["episodes"].values() if cid in row["source_cids"]}
    # Rows of the erased item itself are forgotten in every class (covered by the test below).
    forgotten = set(retention._part(current, retention.TARGETS).get(retention._cid_digest(cid), []))
    folded_rows = {key: copy.deepcopy(_to_plain(row)) for key, row in current["stats"].items()
                   if key not in forgotten
                   and (row.get(retention.TAG) or (checkpoint.get(key) or {}).get(retention.TAG))
                   not in reached | {None}}
    assert folded_rows
    runtime.erase(TENANT, cid)
    after = runtime.writer.read(TENANT)
    assert not after["policy"].get("frozen")
    for key, row in folded_rows.items():
        for name in ("alpha", "beta", "n", "served_n", "control_n", "opportunity_n", "served_successes"):
            if name in row:
                assert after["stats"][key][name] == row[name], name
    monitors.run_monitors(runtime.writer, TENANT)

    status = runtime.status(TENANT)
    assert status["retention"]["folded_episodes"] > 0
    explained = runtime.explain(TENANT, replay_id)
    assert explained["retention"]["target_folded"] is True


def test_retention_shreds_audit_copies_and_records_no_payload(engine):
    runtime = _history(engine)
    state = runtime.writer.read(TENANT)
    plan = retention.plan(runtime, TENANT, state, days=90, now=LATER)
    dropped = plan["episodes"][0]
    slot = digest(["episodes", dropped])
    assert slot in state["policy"]["audit_key_slots"]
    retention.run(runtime, TENANT, days=90, apply=True, now=LATER)
    after = runtime.writer.read(TENANT)
    assert slot not in after["policy"]["audit_key_slots"]
    history = runtime.writer.store.history(TENANT)
    event = next(row for row in history if row["op"] == "learning.retention" and row.get("retention"))
    assert event["changes"] == [] and event["retention"]["episodes"] == len(plan["episodes"])
    for row in history:
        for change in row.get("changes", []):
            if change["collection"] == "episodes" and change["key"] == dropped:
                assert change.get("redacted") and change["before"] is None and change["after"] is None
    with pytest.raises(ValueError):
        runtime.rollback(TENANT, event["id"])


def test_folded_ledgers_only_change_through_retention(engine):
    runtime = _history(engine)
    retention.run(runtime, TENANT, days=90, apply=True, now=LATER)
    bounds = runtime.writer.read(TENANT)["policy"][retention.BOUNDS]
    key = next(iter(bounds))

    def inflate(state):
        state["policy"][retention.BOUNDS][key][0] += 100

    with pytest.raises(LearningGuardError) as raised:
        runtime.writer.apply(TENANT, "tamper", inflate)
    assert raised.value.code == "X1"

    # Even a retention write may not raise a ceiling beyond the outcomes it actually dropped.
    with pytest.raises(LearningGuardError) as raised:
        runtime.writer.apply(TENANT, "retention", inflate)
    assert raised.value.code == "X16"


def test_cited_pending_and_newest_history_is_kept(engine):
    runtime = _history(engine)
    state = copy.deepcopy(_to_plain(runtime.writer.read(TENANT)))
    old = sorted((row for row in state["episodes"].values() if row["status"] == "resolved"
                  and row["session_id"].startswith("s")), key=lambda e: e["created_at"])[0]
    state["artifacts"]["cites"] = {"id": "cites", "source_episode_ids": [old["id"]]}
    plan = retention.plan(runtime, TENANT, state, days=90, now=LATER)
    assert old["id"] not in plan["episodes"] and plan["kept"]["referenced"] >= 1
    # Its whole session and the later episodes of its class stay with it.
    assert not {row["id"] for row in state["episodes"].values()
                if row["session_id"] == old["session_id"]} & set(plan["episodes"])
    newest = max(state["episodes"].values(), key=lambda e: e["created_at"])
    assert newest["id"] not in plan["episodes"] and plan["kept"]["newest_session"] >= 1
    assert all(state["episodes"][key]["status"] in retention.DROPPABLE for key in plan["episodes"])
    # Nothing is old enough at today's date.
    assert retention.plan(runtime, TENANT, state, days=90, now=datetime.now(UTC))["episodes"] == []


def test_retention_is_off_by_default_and_opt_in_by_policy(engine):
    runtime = _history(engine)
    assert engine.policy.learning_retention_days == 0
    assert retention.due(runtime, TENANT) is False
    assert "retention" not in runtime.consolidate(TENANT)
    count = len(runtime.writer.read(TENANT)["episodes"])
    engine.policy.learning_retention_days = 1
    assert retention.due(runtime, TENANT) is True
    runtime.writer.apply(TENANT, "freeze", lambda state: state["policy"].__setitem__("frozen", True))
    assert retention.due(runtime, TENANT) is False  # a frozen store keeps its history for the defect
    runtime.writer.apply(TENANT, "unfreeze", lambda state: state["policy"].pop("frozen"))
    assert retention.due(runtime, TENANT) is True
    result = runtime.consolidate(TENANT)
    assert result["retention"]["applied"] is True
    assert len(runtime.writer.read(TENANT)["episodes"]) == count  # nothing is a day old yet
    assert retention.due(runtime, TENANT) is False  # checked today
    with pytest.raises(ValueError):
        retention.run(runtime, TENANT, days=0)


def test_policy_and_cli_expose_retention(tmp_path):
    from mnemosyne.cli import build_parser
    from mnemosyne.policy import OperatingPolicy

    with pytest.raises(ValueError):
        OperatingPolicy(learning_retention_days=-1)
    args = build_parser(learning_commands=False).parse_args(["learning-retention", "--tenant-id", "t"])
    assert args.days is None and args.apply is False and args.role == "reader"


def test_erasure_after_retention_forgets_folded_rows_of_the_erased_item(engine):
    """Cids are content addresses: a folded row left for a forgotten item would return with its re-capture."""
    from mnemosyne.experience.runtime import stat_key

    runtime = _history(engine)
    state = runtime.writer.read(TENANT)
    chosen = retention.plan(runtime, TENANT, state, days=90, now=LATER)
    folded = {}
    for episode_id in chosen["episodes"]:
        episode = state["episodes"][episode_id]
        for receipt_id in episode["receipt_ids"]:
            for item in state["receipts"][receipt_id]["items"]:
                key = stat_key(item["kind"], item["item_id"], item["revision"], episode["task_class"])
                if key in state["stats"]:
                    folded.setdefault(item["item_id"], set()).add(key)
    assert folded
    retention.run(runtime, TENANT, days=90, apply=True, now=LATER)
    cid, keys = sorted(folded.items())[0]
    runtime.erase(TENANT, cid)
    after = runtime.writer.read(TENANT)
    assert not after["policy"].get("frozen")
    for name in ("stats",):
        assert not keys & set(after[name])
    for name in (retention.CHECKPOINT, retention.BOUNDS):
        assert not keys & set(retention._part(after, name))
    assert retention._cid_digest(cid) not in retention._part(after, retention.TARGETS)


def test_folded_breaker_window_matches_raw_history_for_every_installed_behaviour():
    """The regression breaker reads the newest 40 participating outcomes; participation of an
    outcome with receipts depends on what is installed when the breaker runs, so folding keeps
    each outcome's participation condition, pruning only entries that can no longer reach the window."""
    import random

    rng = random.Random(7)
    artifacts = {"live": {"state": "active"}, "cand": {"state": "candidate"}, "gone": {"state": "retired"}}
    episodes, receipts = {}, {}
    for index in range(260):
        kind = rng.choice(["bare", "route", "variant", "live", "cand", "gone", "chunk", "live+variant"])
        receipt_ids = []
        if kind != "bare":
            items = [{"item_id": name, "kind": "procedure", "revision": 1}
                     for name in kind.split("+") if name in artifacts]
            if kind == "chunk":
                items = [{"item_id": "cid-%d" % index, "kind": "item", "revision": 1}]
            receipts[f"r{index}"] = {"items": items, "effective_policy": {
                "applied_route_weights": kind == "route", "applied_policy_variant": "variant" in kind}}
            receipt_ids = [f"r{index}"]
        episodes[f"e{index:03d}"] = {"id": f"e{index:03d}", "status": "resolved", "task_class": "c", "user_id": "u",
                                     "created_at": f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}",
                                     "reward": rng.choice([1, -1]), "receipt_ids": receipt_ids}
    state = {"episodes": episodes, "receipts": receipts, "artifacts": artifacts, "policy": {}}
    cases = [(installed, verified) for installed in (frozenset(), frozenset({"live"}), frozenset({"cand"}), frozenset({"live", "cand", "gone"}))
             for verified in (False, True)]
    before = {case: LearningRuntime._breaker_window(None, state, "c", "u", *case) for case in cases}

    folded = sorted(episodes)[:200]
    entries = [entry for key in folded if (entry := retention._breaker_entry(state, episodes[key])) is not None]
    pruned = retention._prune_breaker(state, entries)
    assert len(pruned) < len(entries)  # bounded, not a copy of every folded outcome
    after_state = {"episodes": {key: row for key, row in episodes.items() if key not in folded},
                   "receipts": receipts, "artifacts": artifacts,
                   "policy": {retention.BREAKER: {digest(["c", "u"]): pruned}}}
    for case in cases:
        after = LearningRuntime._breaker_window(None, after_state, "c", "u", *case)
        assert (len(after) >= 40) == (len(before[case]) >= 40), case
        assert after[-40:] == before[case][-40:], case


def test_session_handoff_survives_when_the_newest_sessions_cannot_hand_off(engine):
    """The next session's handoff skips sessions without a live turn, so retention keeps every
    session up to the second one that can still hand off, not just the newest two."""
    runtime = _history(engine)
    state = runtime.writer.read(TENANT)
    for row in list(state["episodes"].values()):
        if row["session_id"] in {"late1", "late2"}:
            for cid in row.get("source_cids", []):
                runtime.erase(TENANT, cid)
    before = runtime.last_session_handoff(TENANT, "u", "next", None)
    assert before is not None
    keep = {row["session_id"] for row in runtime.writer.read(TENANT)["episodes"].values()}
    retention.run(runtime, TENANT, days=90, apply=True, now=LATER)
    after_state = runtime.writer.read(TENANT)
    assert len(after_state["episodes"]) < sum(1 for _ in state["episodes"])  # something was folded
    assert runtime.last_session_handoff(TENANT, "u", "next", None) == before
    # The caller resuming the session that hands off sees the next older one, unchanged too.
    resumed = before.get("session_id")
    if resumed in keep:
        assert runtime.last_session_handoff(TENANT, "u", resumed, None) is not None


def test_copy_on_write_rows_compare_unequal_to_a_missing_sentinel():
    """Erasure diffs policy rows against a missing-value sentinel; that must not raise."""
    from mnemosyne.experience.store import _CowDict, _CowList

    for sentinel in (None, object()):
        assert _CowDict({"a": 1}) != sentinel and _CowList([1]) != sentinel
    assert not _CowDict({"a": 1}) != {"a": 1} and not _CowList([1]) != [1]


def test_new_learning_rows_keep_live_references_across_reads_and_leave_history_intact():
    from mnemosyne.experience.store import _CowDict, _to_plain

    original = {"events": [{"id": "old"}]}
    view = _CowDict(original)
    stats = view.setdefault("stats", {"count": 1})
    events = view["events"]
    event = {"id": "new"}
    events.append(event)
    events.reverse()
    assert view.get("stats") == {"count": 1} and events[0]["id"] == "new"
    stats["count"] += 1
    event["verified"] = True
    events[-1]["id"] = "updated"
    assert original == {"events": [{"id": "old"}]}
    saved = _to_plain(view, original)
    stats.clear()
    event.clear()
    assert saved == {"stats": {"count": 2}, "events": [{"id": "new", "verified": True}, {"id": "updated"}]}


def _twin_stores(backend, tmp_path, request):
    """``open_engine(name)`` and ``twin(source, target)``, a byte-for-byte copy of a closed store.

    PostgreSQL copies a fresh database with CREATE DATABASE ... TEMPLATE (needs MNEMOSYNE_POSTGRES_ADMIN_DSN)."""
    import shutil

    if backend != "postgres":
        def open_local(name):
            path = tmp_path / name
            return LocalMemoryEngine(path / "memory.json") if backend == "local" else SqliteEngine(path / "sqlite")

        return open_local, lambda source, target: shutil.copytree(tmp_path / source, tmp_path / target)
    admin_dsn = os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN")
    if not admin_dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_ADMIN_DSN is not set (twin databases need CREATEDB)")
    psycopg = pytest.importorskip("psycopg")
    from pathlib import Path

    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from mnemosyne.postgres_engine import PostgresEngine

    prefix, made = f"mnemo_retention_{os.urandom(4).hex()}_", []

    def admin(sql, *params):
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(sql, params)

    def dsn(name):
        return make_conninfo(**{**conninfo_to_dict(admin_dsn), "dbname": prefix + name})

    request.addfinalizer(lambda: [admin(f'DROP DATABASE IF EXISTS "{prefix + name}" WITH (FORCE)') for name in made])

    def open_postgres(name):
        if name not in made:
            admin(f'CREATE DATABASE "{prefix + name}"')
            made.append(name)
            with psycopg.connect(dsn(name), autocommit=True) as conn:
                conn.execute((Path(__file__).resolve().parents[1] / "sql" / "schema.sql").read_text(encoding="utf-8"))
        return PostgresEngine(dsn(name))

    def twin(source, target):
        # A template must have no other sessions; the closed engine's pool may still hold one.
        admin("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
              prefix + source)
        admin(f'CREATE DATABASE "{prefix + target}" TEMPLATE "{prefix + source}"')
        made.append(target)

    return open_postgres, twin


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_erasing_a_folded_turn_retracts_its_share_as_erasing_it_before_folding_would(backend, tmp_path, monkeypatch,
                                                                                     request):
    """Twin stores from one history: forgetting a turn after retention folded it leaves the class,
    calibration, monitor, cadence and progress counters exactly where forgetting it first would."""
    open_engine, twin = _twin_stores(backend, tmp_path, request)
    global TENANT
    TENANT = f"retention-retract-{backend}-{os.urandom(4).hex()}"
    source = open_engine("a")
    runtime = _history(source)
    state = runtime.writer.read(TENANT)
    chosen = retention.plan(runtime, TENANT, state, days=90, now=LATER)
    # A graded, host-identified turn: it feeds every folded counter and a host can replay it.
    episode, observation = next(
        (row, f"turn-{index}") for key in chosen["episodes"] for index in range(30)
        if (row := state["episodes"][key])["status"] == "resolved" and row["receipt_ids"]
        and any(s["kind"] in {"verifier", "tests"} for s in row["signals"])
        and digest(["host_observation", TENANT, "u", row["session_id"], f"turn-{index}"]) == key)
    cid = next(cid for cid in episode["source_cids"] if runtime.engine.get_evidence(TENANT, cid).actor == "user")
    targets = _targets(state)
    sessions = sorted({row["session_id"] for row in state["episodes"].values()})
    source.close()
    twin("a", "b")

    first = LearningRuntime(open_engine("a"))
    first.erase(TENANT, cid)  # forgotten while the turn is still a raw episode
    expected = _derived(first, monkeypatch, targets, sessions)

    folded = LearningRuntime(open_engine("b"))
    retention.run(folded, TENANT, days=90, apply=True, now=LATER)
    assert episode["id"] not in folded.writer.read(TENANT)["episodes"]
    replay = folded.observe_turn(TENANT, "u", episode["session_id"], "x", "y", observation_id=observation)
    assert replay["erased"] is False and replay["retained"] is True  # not yet forgotten
    unerased = _derived(folded, monkeypatch, targets, sessions)
    folded.erase(TENANT, cid)
    after = folded.writer.read(TENANT)
    assert not after["policy"].get("frozen")
    assert retention.retracted_episode(after, episode["id"])
    actual = _derived(folded, monkeypatch, targets, sessions)
    for name in ("calibration", "cadence", "classes", "replay_counts", "examples",
                 "monitor_resolved", "turns", "owners", "tails", "seed_receipts"):
        _same(expected[name], actual[name], name)
    counted = ("captured_episodes", "resolved_episodes", "applied_memory_episodes", "verified_memory_episodes")
    _same({key: expected["progress"][key] for key in counted}, {key: actual["progress"][key] for key in counted})
    assert actual["progress"]["resolved_episodes"] == unerased["progress"]["resolved_episodes"] - 1
    assert actual["calibration"] != unerased["calibration"] and actual["examples"] != unerased["examples"]
    monitored = {"X5", "X7", "X4"}
    _same([row for row in expected["diagnostics"] if row.get("class") in monitored],
          [row for row in actual["diagnostics"] if row.get("class") in monitored], "diagnostics")

    # The host replays the forgotten turn: reported erased, as before folding, and nothing re-created.
    count = len(after["episodes"])
    replay = folded.observe_turn(TENANT, "u", episode["session_id"], "x", "y", observation_id=observation)
    assert replay == {"episode_id": episode["id"], "already_observed": True, "erased": True,
                      "memory_formation": [], "retained": True}
    assert len(folded.writer.read(TENANT)["episodes"]) == count
    # History folded before shares were recorded: the sources the host names decide; a recorded share decides alone.
    # (runtime.erase scrubs learning state only; engine.forget is what tombstones the source row.)
    with monkeypatch.context() as patch:
        patch.setattr(folded.engine, "evidence_is_erased", lambda tenant_id, value, *rest: value == cid)
        assert folded._folded_observation(TENANT, {"policy": {}}, episode["id"], [cid])["erased"] is True
        assert folded._folded_observation(TENANT, {"policy": {}}, episode["id"], ["unknown"])["erased"] is False
        live = {"policy": {retention.CONTRIBUTIONS: {"e:" + episode["id"]: {"cids": [], "captured": 1}}}}
        assert folded._folded_observation(TENANT, live, episode["id"], [cid])["erased"] is False
    # A second erasure of the same turn retracts nothing twice.
    folded.erase(TENANT, cid)
    again = _derived(folded, monkeypatch, targets, sessions)
    _same({key: actual["progress"][key] for key in counted}, {key: again["progress"][key] for key in counted})

    # Erasure may not touch a folded counter beyond the shares it retracts.
    def inflate(current):
        current["policy"][retention.SUMMARY]["progress"]["captured"] += 1

    with pytest.raises(LearningGuardError) as raised:
        folded.writer.apply(TENANT, "erasure", inflate)
    assert raised.value.code == "X1"
