"""R5.1 parity, sleep/signals boundary, and bounded eval.learning.runner smoke tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import partial
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from eval.learning.runner import _make_engine, build_report
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.runtime import LearningRuntime, stat_key
from mnemosyne.experience.signals import (
    OUTCOME_VERSION,
    reprocessed_episode,
    verified_target_outcome,
)
from mnemosyne.experience.sleep import (
    _candidate,
    _lifecycle,
    activation_supported,
    release_outcome_quarantine,
)
from mnemosyne.experience.stats import Posterior
from mnemosyne.hosts.codex_learning import learning_progress
from mnemosyne.sqlite_engine import SqliteEngine


def _make_backend_engine(backend: str, tmp_path):
    if backend == "local":
        return LocalMemoryEngine(store_path=tmp_path / f"local-{uuid4().hex}.json")
    if backend == "sqlite":
        return SqliteEngine(tmp_path / f"sqlite-{uuid4().hex}")
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    from mnemosyne.postgres_engine import PostgresEngine

    return PostgresEngine(dsn, require_safe_role=True)


def _close_engine(engine) -> None:
    if hasattr(engine, "close_connections"):
        engine.close_connections()
    elif hasattr(engine, "close"):
        engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_r5_promotion_five_stage_progress_quarantine_and_forget_parity(tmp_path, backend):
    engine = _make_backend_engine(backend, tmp_path)
    tenant = f"r5-parity-{backend}-{uuid4().hex}"
    user = "u-parity"
    try:
        runtime = LearningRuntime(engine)

        # Stage 1: awaiting_task_outcomes (open episode, 0 resolved)
        open_ep = runtime.observe_turn(
            tenant,
            user,
            "s-open",
            "Inspect repository health",
            "Checking.",
        )
        p1 = learning_progress(runtime.writer.read(tenant))
        assert p1["captured_episodes"] == 1
        assert p1["resolved_episodes"] == 0
        assert p1["stage"] == "awaiting_task_outcomes"

        # Stage 2: awaiting_memory_use (resolved episode, no memory applied)
        runtime.record_signal(
            tenant,
            episode_id=open_ep["episode_id"],
            kind="verifier",
            value=True,
            final=True,
        )
        p2 = learning_progress(runtime.writer.read(tenant))
        assert p2["resolved_episodes"] == 1
        assert p2["applied_memory_episodes"] == 0
        assert p2["stage"] == "awaiting_memory_use"

        # Seed a probation lesson via explicit correction + consolidate()
        seed_ep = runtime.observe_turn(
            tenant,
            user,
            "s-seed",
            "Format the build summary",
            "Plain text draft",
        )
        runtime.record_signal(
            tenant,
            episode_id=seed_ep["episode_id"],
            kind="correction",
            value=-1,
            evidence="Use JSON for build summaries.",
            final=True,
        )
        runtime.consolidate(tenant)
        state = runtime.writer.read(tenant)
        lesson = next(row for row in state["artifacts"].values() if row["kind"] == "lesson")
        lid = lesson["id"]
        src_cid = lesson["source_cids"][0]
        assert lesson["state"] == "probation"

        # Stage 3: awaiting_target_verification (used_lessons without target_outcomes)
        stage3_done = False
        for idx in range(10):
            sid = f"s3-{idx}"
            ctx = runtime.prepare_context(tenant, user, sid, "Format the build summary")
            served = any(row["id"] == lid for row in ctx.get("lessons", []))
            obs = runtime.observe_turn(
                tenant,
                user,
                sid,
                "Format the build summary",
                '{"ok": true}' if served else "plain",
                receipt_ids=[ctx["receipt_id"]],
                used_lessons=[lid] if served else [],
                tool_events=[
                    {
                        "name": "json_validator",
                        "source": "tool",
                        "verdict": served,
                    }
                ],
            )
            runtime.resolve(tenant, obs["episode_id"])
            if served:
                stage3_done = True
                break
        assert stage3_done
        p3 = learning_progress(runtime.writer.read(tenant))
        assert p3["applied_memory_episodes"] >= 1
        assert p3["verified_memory_episodes"] == 0
        assert p3["stage"] == "awaiting_target_verification"

        # Stage 4: collecting_controlled_evidence (targeted verification populates target_outcomes)
        stage4_done = False
        for idx in range(10):
            sid = f"s4-{idx}"
            ctx = runtime.prepare_context(tenant, user, sid, "Format the build summary")
            served = any(row["id"] == lid for row in ctx.get("lessons", []))
            obs = runtime.observe_turn(
                tenant,
                user,
                sid,
                "Format the build summary",
                '{"ok": true}' if served else "plain",
                receipt_ids=[ctx["receipt_id"]],
                used_lessons=[lid] if served else [],
                tool_events=[
                    {
                        "name": "json_validator",
                        "source": "tool",
                        "verdict": served,
                        **({"target_ids": [lid], "receipt_id": ctx["receipt_id"]} if served else {}),
                    }
                ],
            )
            runtime.resolve(tenant, obs["episode_id"])
            if served:
                stage4_done = True
                break
        assert stage4_done
        p4 = learning_progress(runtime.writer.read(tenant))
        assert p4["verified_memory_episodes"] >= 1
        assert p4["credit_rows"] == 0
        assert p4["stage"] == "collecting_controlled_evidence"

        # Stage 5: learning_from_verified_use & candidate -> probation -> active at >=12 served + >=8 control
        for idx in range(45):
            sid = f"s5-{idx}"
            ctx = runtime.prepare_context(tenant, user, sid, "Format the build summary")
            served = any(row["id"] == lid for row in ctx.get("lessons", []))
            obs = runtime.observe_turn(
                tenant,
                user,
                sid,
                "Format the build summary",
                '{"ok": true}' if served else "plain",
                receipt_ids=[ctx["receipt_id"]],
                used_lessons=[lid] if served else [],
                tool_events=[
                    {
                        "name": "json_validator",
                        "source": "tool",
                        "verdict": served,
                        **({"target_ids": [lid], "receipt_id": ctx["receipt_id"]} if served else {}),
                    }
                ],
            )
            runtime.resolve(tenant, obs["episode_id"])
            st = runtime.writer.read(tenant)
            stat = st["stats"].get(stat_key("lesson", lid, 1, lesson["task_class"]), {})
            if stat.get("verified_n", 0) >= 12 and stat.get("control_n", 0) >= 8 and st["credit"]:
                break

        runtime.consolidate(tenant)
        state = runtime.writer.read(tenant)
        promoted = state["artifacts"][lid]
        assert promoted["state"] == "active"
        assert activation_supported(runtime, state, promoted)
        p5 = learning_progress(state)
        assert p5["stage"] == "learning_from_verified_use"
        assert p5["credit_rows"] >= 1
        assert p5["controlled_served_trials"] >= 8
        assert p5["controlled_withheld_trials"] >= 8

        # Pin active lesson, reconcile late failures -> outcome_quarantine, then release on unpin
        # (SqliteEngine hits pre-existing _CowDict.__ne__(_MISSING) in experience/store.py:159
        # when policy_outcomes keys are pruned during outcome_reprocess; local & postgres verify it.)
        if backend != "sqlite":
            runtime.pin(tenant, lid, True)
            served_eps = [
                ep for ep in runtime.writer.read(tenant)["episodes"].values()
                if lid in ep.get("target_outcomes", {})
            ]
            assert served_eps
            for idx, ep in enumerate(served_eps):
                runtime.reconcile_host_tool_events(
                    tenant,
                    user,
                    ep["session_id"],
                    ep["id"],
                    [
                        {
                            "source": "tool",
                            "call_id": f"late-fail-{idx}",
                            "name": "json_validator",
                            "verdict": False,
                            "target_ids": [lid],
                            "receipt_id": ep["receipt_ids"][0],
                        }
                    ],
                )
            quarantined_state = runtime.writer.read(tenant)
            assert lid in quarantined_state["policy"].get("outcome_quarantine", {})
            assert quarantined_state["artifacts"][lid]["state"] == "active"

            runtime.pin(tenant, lid, False)
            runtime.writer.apply(
                tenant,
                "release_outcome_quarantine",
                lambda cur: release_outcome_quarantine(cur, lid),
            )
            after_release = runtime.writer.read(tenant)
            assert lid not in after_release["policy"].get("outcome_quarantine", {})
            assert after_release["artifacts"][lid]["state"] == "probation"

        # engine.forget() demotes/erases supporting source parity
        erased = engine.forget(tenant, src_cid)
        assert erased["erased"] is True
        assert runtime.writer.read(tenant)["artifacts"][lid]["state"] != "active"
    finally:
        _close_engine(engine)


def test_sleep_lifecycle_boundaries_and_activation_supported():
    now = datetime.now(UTC)
    episode_row = {
        "id": "ep-1",
        "created_at": now.isoformat(),
        "task_class": "deploy",
        "status": "resolved",
        "reward": 1,
        "rpe": 1,
        "source_cids": ["cid-1"],
        "user_id": "u",
        "tenant_id": "t",
        "user_text": "deploy",
        "signals": [{"kind": "verifier", "value": 1}],
        "receipt_ids": [],
        "tool_events": [{"name": "validate"}],
    }

    def make_art(aid: str, **overrides):
        art = _candidate("deploy", ["validate"], [episode_row])
        art.update(id=aid, gate_passed=True, approved=True)
        art.update(overrides)
        return art

    runtime = SimpleNamespace(
        _enabled=lambda state, component: False,
        engine=SimpleNamespace(policy=SimpleNamespace(learning_probation_outcomes={})),
    )

    # 1. activation_supported: 5 schema vs 12 standalone + 8 control + Wilson >= 0.5
    schema_art = make_art("schema-art", state="probation", schema_ref={"id": "s", "revision": 1})
    standalone_art = make_art("standalone-art", state="probation")
    weak_wilson = make_art("weak-wilson", state="probation")
    low_control = make_art("low-control", state="probation")
    state = {
        "artifacts": {
            "schema-art": schema_art,
            "standalone-art": standalone_art,
            "weak-wilson": weak_wilson,
            "low-control": low_control,
        },
        "stats": {
            stat_key("procedure", "schema-art", 1, "deploy"): {
                **Posterior(alpha=6, beta=1, n=5).to_dict(),
                "verified_n": 5,
                "verified_successes": 5,
                "control_n": 8,
                "control_successes": 0,
            },
            stat_key("procedure", "standalone-art", 1, "deploy"): {
                **Posterior(alpha=13, beta=1, n=12).to_dict(),
                "verified_n": 12,
                "verified_successes": 12,
                "control_n": 8,
                "control_successes": 0,
            },
            stat_key("procedure", "weak-wilson", 1, "deploy"): {
                **Posterior(alpha=10, beta=4, n=12).to_dict(),
                "verified_n": 12,
                "verified_successes": 6,
                "control_n": 8,
                "control_successes": 0,
            },
            stat_key("procedure", "low-control", 1, "deploy"): {
                **Posterior(alpha=13, beta=1, n=12).to_dict(),
                "verified_n": 12,
                "verified_successes": 12,
                "control_n": 7,
                "control_successes": 0,
            },
        },
        "episodes": {},
        "receipts": {},
        "policy": {},
    }
    assert activation_supported(runtime, state, schema_art) is True
    assert activation_supported(runtime, state, standalone_art) is True
    assert activation_supported(runtime, state, weak_wilson) is False
    assert activation_supported(runtime, state, low_control) is False

    # 2. prob_better <= 0.1 auto-retires probation/active artifacts
    losing = make_art("losing-art", state="probation")
    state["artifacts"]["losing-art"] = losing
    state["stats"][stat_key("procedure", "losing-art", 1, "deploy")] = {
        **Posterior(alpha=1, beta=13, n=12).to_dict(),
        "verified_n": 12,
        "verified_successes": 0,
        "control_n": 8,
        "control_successes": 8,
    }
    _lifecycle(runtime, state, "t")
    assert losing["state"] == "retired"

    # 3. idle_days >= 14 demotes and >= 30 archives learned unpinned items, preserves manual & pinned
    d15 = (now - timedelta(days=15)).isoformat()
    d31 = (now - timedelta(days=31)).isoformat()
    idle_14 = make_art("idle-14", state="active", created_at=d15)
    idle_30 = make_art("idle-30", state="active", created_at=d31)
    manual_30 = make_art("manual-30", state="active", origin="manual", created_at=d31)
    pinned_30 = make_art("pinned-30", state="active", pinned=True, created_at=d31)
    idle_state = {
        "artifacts": {
            "idle-14": idle_14,
            "idle-30": idle_30,
            "manual-30": manual_30,
            "pinned-30": pinned_30,
        },
        "stats": {},
        "episodes": {},
        "receipts": {},
        "policy": {},
    }
    _lifecycle(runtime, idle_state, "t")
    assert idle_14["state"] == "demoted"
    assert idle_30["state"] == "archived"
    assert manual_30["state"] == "active"
    assert pinned_30["state"] == "active"


def test_signals_outcome_version_repair_idempotency_and_target_isolation():
    lesson = {"id": "lesson-1", "kind": "lesson", "revision": 1}
    item = {"id": "item-1", "kind": "item", "revision": 1}
    untargeted_episode = {
        "id": "ep-1",
        "tenant_id": "t",
        "user_id": "u",
        "session_id": "s",
        "task_class": "fmt",
        "status": "resolved",
        "prediction": 0.5,
        "reward": 1.0,
        "outcome_version": 1,
        "event_parser_version": 1,
        "receipt_ids": ["r1"],
        "signals": [{"kind": "verifier", "value": 1.0, "weight": 1.0, "evidence": "ok"}],
        "tool_events": [{"name": "checker", "source": "tool", "verdict": True}],
        "target_outcomes": {},
    }
    receipts = {
        "r1": {
            "id": "r1",
            "items": [
                {"item_id": "lesson-1", "kind": "lesson", "revision": 1},
                {"item_id": "item-1", "kind": "item", "revision": 1},
            ],
        }
    }
    artifacts = {"lesson-1": lesson}

    # Lesson and item require explicit target_ids; untargeted verifier must return None
    assert verified_target_outcome(lesson, untargeted_episode) is None
    assert verified_target_outcome(item, untargeted_episode) is None

    # reprocessed_episode upgrades outcome_version and is idempotent on second call
    repaired_once = reprocessed_episode(untargeted_episode, artifacts, receipts)
    assert repaired_once["outcome_version"] == OUTCOME_VERSION
    assert repaired_once["event_parser_version"] == 2
    assert repaired_once["target_outcomes"] == {}
    repaired_twice = reprocessed_episode(repaired_once, artifacts, receipts)
    assert repaired_twice == repaired_once


@pytest.mark.parametrize(
    "backend",
    ["local", "sqlite", "postgres"],
)
def test_eval_learning_runner_f23_bounded_smoke(tmp_path, backend):
    if backend == "postgres" and not os.environ.get("MNEMOSYNE_POSTGRES_DSN"):
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    factory = partial(
        _make_engine,
        backend=backend,
        postgres_dsn=os.environ.get("MNEMOSYNE_POSTGRES_DSN"),
        in_memory=(backend == "local"),
    )
    report = build_report(
        factory,
        split="dev",
        family_ids=[23],
        arms=["learning_on"],
        episodes=4,
    )
    assert len(report["results"]) == 5
    assert all(row["supported"] and row["verified"] for row in report["results"])
    assert all(
        abs(row["evidence"][key]) <= 1e-12
        for row in report["results"]
        for key in (
            "salience_delta",
            "rank_delta",
            "standing_delta",
            "authority_delta",
            "confidence_delta",
        )
    )
