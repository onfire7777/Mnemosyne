"""Opaque-box E2E tests for R5.1 (F14): outcome learning, promotion lifecycle, and learning_progress() telemetry."""

from __future__ import annotations

from contextlib import nullcontext
from functools import partial
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from eval.learning.probes import run_specialized_probe
from eval.learning.runner import _make_engine, build_report
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.guards import LearningGuardError
from mnemosyne.experience.integration import observe_completed_turn
from mnemosyne.experience.runtime import LearningRuntime, stat_key
from mnemosyne.experience.signals import reward, tool_signals
from mnemosyne.experience.sleep import activation_supported
from mnemosyne.hosts.codex import CodexAdapter
from mnemosyne.hosts.codex_learning import advance, learning_progress
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Assertion, Evidence
from mnemosyne.policy import OperatingPolicy
from mnemosyne.retrieval import RetrievalAdapters
from mnemosyne.sqlite_engine import SqliteEngine
from tests.e2e_mnemosyne.harness import (
    DeterministicEmbeddingProvider,
    DeterministicReranker,
    close_engine_safely,
    unique_tenant_id,
)


class _HostHarness:
    """In-process real CodexAdapter + LearningRuntime host driver (no mocked learning state)."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        tenant_id: str = "t-e2e",
        user_id: str = "u-e2e",
        policy: OperatingPolicy | None = None,
        exploration_off: bool = False,
    ) -> None:
        self.tenant_id = tenant_id
        self.user_id = user_id
        adapters = RetrievalAdapters(
            embedding=DeterministicEmbeddingProvider(),
            reranker=DeterministicReranker(),
        )
        eff_policy = policy or OperatingPolicy()
        if exploration_off:
            eff_policy.learning_modes["exploration"] = "off"
        self.engine = LocalMemoryEngine(
            store_path=tmp_path / "memory.json",
            policy=eff_policy,
            adapters=adapters,
        )
        self.runtime = LearningRuntime(self.engine)
        self.adapter = CodexAdapter(
            state_dir=tmp_path / "codex_state",
            tenant_id=tenant_id,
            user_id=user_id,
            open_facade=lambda: nullcontext(SimpleNamespace(engine=self.engine)),
            locked=nullcontext,
            invoke=self._invoke,
            transcript_root=tmp_path / "transcripts",
        )

    def _invoke(
        self,
        facade: Any,
        name: str,
        arguments: dict[str, Any],
        session_id: str | None = None,
    ) -> Any:
        if name == "observe_turn":
            return observe_completed_turn(self.runtime, self.tenant_id, self.user_id, **arguments)
        if name == "end_session":
            return self.runtime.end_session(self.tenant_id, **arguments)
        return getattr(self.runtime, name)(self.tenant_id, self.user_id, **arguments)

    def event(self, kind: str, session_id: str = "sess-1", **values: Any) -> dict[str, Any]:
        return self.adapter.handle({"hook_event_name": kind, "session_id": session_id, **values})

    def state(self) -> dict[str, Any]:
        return self.runtime.writer.read(self.tenant_id)

    def progress(self) -> dict[str, Any]:
        return learning_progress(self.state())

    def close(self) -> None:
        close_engine_safely(self.engine)


def _extract_context(response: dict[str, Any]) -> dict[str, Any]:
    raw = response["hookSpecificOutput"]["additionalContext"]
    return json.loads(raw.split("\n", 1)[1])


def _seed_probation_lesson(runtime: LearningRuntime, tenant_id: str, user_id: str = "u-e2e") -> dict[str, Any]:
    obs = runtime.observe_turn(
        tenant_id,
        user_id,
        "seed-sess",
        "Format the build summary",
        "Plain text draft",
    )
    runtime.record_signal(
        tenant_id,
        episode_id=obs["episode_id"],
        kind="correction",
        value=-1,
        evidence="Use JSON for build summaries.",
        final=True,
    )
    runtime.consolidate(tenant_id)
    state = runtime.writer.read(tenant_id)
    return next(row for row in state["artifacts"].values() if row["kind"] == "lesson")


# =============================================================================
# Tier 1 (F14): Happy Path — 5-Stage learning_progress(), Promotion & Smoke
# =============================================================================


def test_tier1_f14_codex_adapter_five_stage_learning_progress_lifecycle(
    tmp_path: Path,
) -> None:
    """Tier 1 (F14): Real CodexAdapter episodes drive learning_progress() across all 5 stages."""
    host = _HostHarness(tmp_path)
    try:
        # Stage 1: awaiting_task_outcomes (captured open episode, 0 resolved)
        host.event("UserPromptSubmit", session_id="s1", turn_id="t1", prompt="Inspect repo status")
        host.event(
            "PostToolUse",
            session_id="s1",
            tool_name="shell",
            tool_use_id="c1",
            tool_input={"command": "git status"},
            tool_response={"exit_code": 0, "output": "clean"},
        )
        host.event("Stop", session_id="s1", last_assistant_message="Checked status.")
        p1 = host.progress()
        assert p1["captured_episodes"] == 1
        assert p1["resolved_episodes"] == 0
        assert p1["stage"] == "awaiting_task_outcomes"

        # Stage 2: awaiting_memory_use (resolved episode, no memory applied)
        host.event("UserPromptSubmit", session_id="s2", turn_id="t2", prompt="Run baseline check")
        host.event(
            "PostToolUse",
            session_id="s2",
            tool_name="checker",
            tool_use_id="c2",
            tool_response={"verdict": True, "check_id": "base"},
        )
        host.event("Stop", session_id="s2", last_assistant_message="Baseline ok.")
        p2 = host.progress()
        assert p2["resolved_episodes"] == 1
        assert p2["applied_memory_episodes"] == 0
        assert p2["stage"] == "awaiting_memory_use"

        # Seed a lesson in probation so it participates in real MemoryUse & randomized probation trials.
        lesson = _seed_probation_lesson(host.runtime, host.tenant_id, host.user_id)
        lesson_id = lesson["id"]
        assert lesson["state"] == "probation"

        # Stage 3: awaiting_target_verification (served + applied via MemoryUse, untargeted task verifier)
        served_ctx: dict[str, Any] | None = None
        for idx in range(6):
            sid = f"s3-{idx}"
            resp = host.event("UserPromptSubmit", session_id=sid, turn_id="t", prompt="Format the build summary")
            ctx = _extract_context(resp)
            if any(row["id"] == lesson_id for row in ctx.get("lessons", [])):
                served_ctx = ctx
                host.event("MemoryUse", session_id=sid, receipt_id=ctx["receipt_id"], used_lessons=[lesson_id])
                host.event(
                    "PostToolUse",
                    session_id=sid,
                    tool_name="json_validator",
                    tool_use_id="c3",
                    tool_response={"verdict": True, "check_id": "fmt"},
                )
                host.event("Stop", session_id=sid, last_assistant_message='{"ok": true}')
                break
            host.event(
                "PostToolUse",
                session_id=sid,
                tool_name="json_validator",
                tool_use_id="c3-ctrl",
                tool_response={"verdict": False, "check_id": "fmt"},
            )
            host.event("Stop", session_id=sid, last_assistant_message="plain")
        assert served_ctx is not None
        p3 = host.progress()
        assert p3["applied_memory_episodes"] >= 1
        assert p3["verified_memory_episodes"] == 0
        assert p3["stage"] == "awaiting_target_verification"

        # Stage 4: collecting_controlled_evidence (targeted verification populates target_outcomes, credit still empty)
        verified_once = False
        for idx in range(10):
            sid = f"s4-{idx}"
            resp = host.event("UserPromptSubmit", session_id=sid, turn_id="t", prompt="Format the build summary")
            ctx = _extract_context(resp)
            if any(row["id"] == lesson_id for row in ctx.get("lessons", [])):
                host.event(
                    "MemoryUse",
                    session_id=sid,
                    receipt_id=ctx["receipt_id"],
                    used_lessons=[lesson_id],
                    verifications=[{"lesson_id": lesson_id, "call_id": f"c4-{idx}", "check_id": "fmt"}],
                )
                host.event(
                    "PostToolUse",
                    session_id=sid,
                    tool_name="json_validator",
                    tool_use_id=f"c4-{idx}",
                    tool_response={
                        "structuredContent": {
                            "verdict": True,
                            "check_id": "fmt",
                            "receipt_id": ctx["receipt_id"],
                            "target_ids": [lesson_id],
                        }
                    },
                )
                host.event("Stop", session_id=sid, last_assistant_message='{"ok": true}')
                verified_once = True
                break
            host.event(
                "PostToolUse",
                session_id=sid,
                tool_name="json_validator",
                tool_use_id=f"c4-ctrl-{idx}",
                tool_response={"verdict": False, "check_id": "fmt"},
            )
            host.event("Stop", session_id=sid, last_assistant_message="plain")
        assert verified_once
        p4 = host.progress()
        assert p4["verified_memory_episodes"] >= 1
        assert p4["credit_rows"] == 0
        assert p4["stage"] == "collecting_controlled_evidence"

        # Stage 5: learning_from_verified_use (accumulate randomized served wins & control losses -> credit row)
        for idx in range(45):
            sid = f"s5-{idx}"
            resp = host.event("UserPromptSubmit", session_id=sid, turn_id="t", prompt="Format the build summary")
            ctx = _extract_context(resp)
            served = any(row["id"] == lesson_id for row in ctx.get("lessons", []))
            if served:
                host.event(
                    "MemoryUse",
                    session_id=sid,
                    receipt_id=ctx["receipt_id"],
                    used_lessons=[lesson_id],
                    verifications=[{"lesson_id": lesson_id, "call_id": f"c5-{idx}", "check_id": "fmt"}],
                )
                host.event(
                    "PostToolUse",
                    session_id=sid,
                    tool_name="json_validator",
                    tool_use_id=f"c5-{idx}",
                    tool_response={
                        "structuredContent": {
                            "verdict": True,
                            "check_id": "fmt",
                            "receipt_id": ctx["receipt_id"],
                            "target_ids": [lesson_id],
                        }
                    },
                )
                host.event("Stop", session_id=sid, last_assistant_message='{"ok": true}')
            else:
                host.event(
                    "PostToolUse",
                    session_id=sid,
                    tool_name="json_validator",
                    tool_use_id=f"c5-{idx}",
                    tool_response={"verdict": False, "check_id": "fmt"},
                )
                host.event("Stop", session_id=sid, last_assistant_message="plain")
            if host.progress()["stage"] == "learning_from_verified_use":
                break

        p5 = host.progress()
        assert p5["stage"] == "learning_from_verified_use"
        assert p5["credit_rows"] >= 1
        assert p5["controlled_served_trials"] >= 8
        assert p5["controlled_withheld_trials"] >= 8
    finally:
        host.close()


def test_tier1_f14_memory_tools_end_to_end_and_codex_learning_advance(
    tmp_path: Path,
) -> None:
    """Tier 1 (F14): MemoryTools prepare_context -> observe_turn -> record_signal -> end_session -> advance() telemetry."""
    policy = OperatingPolicy()
    policy.learning_modes["exploration"] = "off"
    engine = LocalMemoryEngine(
        store_path=tmp_path / "tools.json",
        policy=policy,
        adapters=RetrievalAdapters(
            embedding=DeterministicEmbeddingProvider(),
            reranker=DeterministicReranker(),
        ),
    )
    try:
        tools = MemoryTools(engine)
        tenant = "t-tools"
        cid = engine.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="The service health endpoint is /healthz on port 8080.",
                access_policy={"tenant": tenant, "allow_principals": ["u1"]},
            )
        )
        ctx = tools.prepare_context(tenant, "u1", "sess-tools", "Where is the service health endpoint?")
        receipt_id = ctx["receipt_id"]
        assert cid in {h["id"] for h in ctx["hits"]}

        obs = tools.observe_turn(
            tenant,
            "u1",
            "sess-tools",
            "Where is the service health endpoint?",
            "It is /healthz on port 8080.",
            receipt_ids=[receipt_id],
            tool_events=[
                {
                    "name": "http_probe",
                    "source": "tool",
                    "receipt_id": receipt_id,
                    "claims": [{"evidence_cids": [cid]}],
                }
            ],
        )
        sig = tools.record_signal(
            tenant,
            "u1",
            "sess-tools",
            kind="verifier",
            value=1.0,
            episode_id=obs["episode_id"],
            receipt_id=receipt_id,
            target_ids=[cid],
            final=True,
        )
        assert sig["status"] == "resolved"
        tools.end_session(tenant, "u1", "sess-tools")

        status = tools.learning_status(tenant, role="operator", source_trust_tier=0)
        assert status["enabled"] is True
        reflect = tools.learning_reflect(tenant, role="operator", source_trust_tier=0)
        assert isinstance(reflect, dict)

        facade = SimpleNamespace(
            runtime_state=SimpleNamespace(load_gate_cases=lambda: []),
            tools=tools,
        )
        checkpoint = tmp_path / "automatic-learning.json"
        report = advance(facade, tenant, checkpoint)
        assert checkpoint.is_file()
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        assert report["progress"]["applied_memory_episodes"] >= 1
        assert report["progress"]["verified_memory_episodes"] >= 1
        assert report["progress"]["stage"] == "collecting_controlled_evidence"
        assert saved["progress"] == report["progress"]
    finally:
        close_engine_safely(engine)


def test_tier1_f14_outcome_learning_promotion_candidate_probation_to_active(
    tmp_path: Path,
) -> None:
    """Tier 1 (F14): Standalone artifact promotes candidate -> probation (consolidate) -> active at 12 served + 8 control."""
    engine = LocalMemoryEngine(
        store_path=tmp_path / "promo.json",
        adapters=RetrievalAdapters(
            embedding=DeterministicEmbeddingProvider(),
            reranker=DeterministicReranker(),
        ),
    )
    try:
        runtime = LearningRuntime(engine)
        tenant = "t-promo"
        lesson = _seed_probation_lesson(runtime, tenant, "u1")
        lesson_id = lesson["id"]
        assert lesson["state"] == "probation"
        assert lesson["gate_passed"] is True

        served_count = 0
        control_count = 0
        for idx in range(50):
            ctx = runtime.prepare_context(tenant, "u1", f"s-{idx}", "Format the build summary")
            served = any(row["id"] == lesson_id for row in ctx.get("lessons", []))
            if served:
                served_count += 1
                obs = runtime.observe_turn(
                    tenant,
                    "u1",
                    f"s-{idx}",
                    "Format the build summary",
                    '{"ok": true}',
                    receipt_ids=[ctx["receipt_id"]],
                    used_lessons=[lesson_id],
                    tool_events=[
                        {
                            "name": "json_validator",
                            "source": "tool",
                            "verdict": True,
                            "target_ids": [lesson_id],
                            "receipt_id": ctx["receipt_id"],
                        }
                    ],
                )
            else:
                control_count += 1
                obs = runtime.observe_turn(
                    tenant,
                    "u1",
                    f"s-{idx}",
                    "Format the build summary",
                    "Plain text",
                    receipt_ids=[ctx["receipt_id"]],
                    tool_events=[
                        {
                            "name": "json_validator",
                            "source": "tool",
                            "verdict": False,
                        }
                    ],
                )
            runtime.resolve(tenant, obs["episode_id"])
            if served_count >= 12 and control_count >= 8:
                break

        assert served_count >= 12 and control_count >= 8
        runtime.consolidate(tenant)
        state = runtime.writer.read(tenant)
        updated = state["artifacts"][lesson_id]
        assert updated["state"] == "active"
        assert activation_supported(runtime, state, updated) is True
        row = state["stats"][stat_key("lesson", lesson_id, updated["revision"], updated["task_class"])]
        assert row["verified_n"] >= 12
        assert row["control_n"] >= 8
        assert state["credit"]
    finally:
        close_engine_safely(engine)


def test_tier1_f14_schema_artifact_threshold_and_observed_memory_checks(
    tmp_path: Path,
) -> None:
    """Tier 1 (F14): Schema artifacts require 5 served + 8 control, and command_observation attributes target_outcomes on resolution."""
    # Part A: Schema artifact threshold (5 served + 8 control)
    engine = LocalMemoryEngine(store_path=tmp_path / "schema.json")
    try:
        runtime = LearningRuntime(engine)
        state = runtime.writer.read("t-schema")
        schema_art = {
            "id": "schema-skill-1",
            "kind": "skill",
            "task_class": "build",
            "revision": 1,
            "state": "probation",
            "gate_passed": True,
            "source_cids": ["cid-1"],
            "source_episode_ids": ["ep-1"],
            "schema_ref": {"id": "base-schema", "revision": 1},
        }
        key = stat_key("skill", "schema-skill-1", 1, "build")
        state["stats"][key] = {
            "n": 5,
            "alpha": 6,
            "beta": 1,
            "served_n": 5,
            "served_successes": 5,
            "control_n": 8,
            "control_successes": 0,
            "verified_n": 5,
            "verified_successes": 5,
        }
        assert activation_supported(runtime, state, schema_art) is True
        # Same stats without schema_ref (standalone) must NOT pass (needs 12 served).
        standalone_art = {k: v for k, v in schema_art.items() if k != "schema_ref"}
        assert activation_supported(runtime, state, standalone_art) is False
    finally:
        close_engine_safely(engine)

    # Part B: observed_memory_checks + task resolution in real CodexAdapter
    host = _HostHarness(
        tmp_path / "obs_checks",
        exploration_off=True,
    )
    try:
        cid = host.engine.append_evidence(
            Evidence(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                actor="tool",
                source_type="test_observation",
                content="python -m compileall src completed with exit 0",
                access_policy={"tenant": host.tenant_id, "allow_principals": [host.user_id]},
            )
        )
        contract = {
            "kind": "command_observation",
            "argv": ["python", "-m", "compileall", "src"],
            "cwd": str(tmp_path),
            "expected_exit_code": 0,
            "source_cid": cid,
        }
        aid = host.engine.upsert_assertion(
            Assertion(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                subject="Atlas",
                predicate="build_command",
                object="python -m compileall src",
                status="active",
                source_evidence_cids=[cid],
                calibration={"verification_contract": contract},
                access_policy={"tenant": host.tenant_id, "allow_principals": [host.user_id]},
            )
        )
        resp = host.event("UserPromptSubmit", session_id="s-cmd", turn_id="t-cmd", prompt="Atlas build command", cwd=str(tmp_path))
        ctx = _extract_context(resp)
        assert aid in {h["id"] for h in ctx["hits"]}
        host.event("MemoryUse", session_id="s-cmd", receipt_id=ctx["receipt_id"], used_items=[aid])
        host.event(
            "PostToolUse",
            session_id="s-cmd",
            tool_name="shell",
            tool_use_id="compile",
            tool_input={"command": "python -m compileall src", "cwd": str(tmp_path)},
            tool_response={"exit_code": 0, "output": "ok"},
        )
        host.event(
            "PostToolUse",
            session_id="s-cmd",
            tool_name="task_verifier",
            tool_use_id="task-check",
            tool_response={"verdict": True, "check_id": "final-build"},
        )
        host.event("Stop", session_id="s-cmd", last_assistant_message="Build compiled and verified.")
        ep = next(iter(host.state()["episodes"].values()))
        assert ep["status"] == "resolved"
        assert ep["target_outcomes"][aid]["value"] == 1
        assert host.progress()["verified_memory_episodes"] == 1
    finally:
        host.close()


def test_tier1_f14_eval_learning_runner_zero_egress_smoke() -> None:
    """Tier 1 (F14): Bounded zero-egress run_specialized_probe & build_report on dev split verify F23 cleanly."""
    runtime = LearningRuntime(LocalMemoryEngine())
    probe = run_specialized_probe(runtime, family=23, seed=11, budget=4)
    assert probe["supported"] is True
    assert probe["verified"] is True
    assert probe["operations"]

    report = build_report(
        partial(_make_engine, backend="local", in_memory=True),
        split="dev",
        family_ids=[23],
        arms=["learning_on"],
        episodes=4,
    )
    assert report["classification"] == "diagnostic"
    assert report["configuration"]["source_changed_during_run"] is False
    assert len(report["results"]) == 5  # 5 dev seeds
    assert all(row["supported"] and row["verified"] for row in report["results"])


# =============================================================================
# Tier 2 (F14): Boundary Conditions, Guard Rejection & Error Paths
# =============================================================================


def test_tier2_f14_unserved_wrong_receipt_graded_memory_use_and_duplicate_receipt_rejected(
    tmp_path: Path,
) -> None:
    """Tier 2 (F14): Unserved, wrong-receipt, or graded MemoryUse raises ValueError; duplicate receipt_id rejected in observe_turn."""
    host = _HostHarness(
        tmp_path,
        exploration_off=True,
    )
    try:
        cid = host.engine.append_evidence(
            Evidence(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                actor="user",
                source_type="chat",
                content="Zephyr deployment port is 9090.",
                access_policy={"tenant": host.tenant_id, "allow_principals": [host.user_id]},
            )
        )
        ctx = _extract_context(
            host.event("UserPromptSubmit", session_id="s1", turn_id="t1", prompt="Zephyr deployment port")
        )
        receipt_id = ctx["receipt_id"]
        assert cid in {h["id"] for h in ctx["hits"]}

        for bad_use in (
            {"receipt_id": receipt_id, "used_items": ["unserved-cid"]},
            {"receipt_id": "wrong-receipt-id", "used_items": [cid]},
            {"receipt_id": receipt_id, "used_items": [cid], "verifications": [{"item_id": cid, "verdict": True}]},
        ):
            with pytest.raises(ValueError):
                host.event("MemoryUse", session_id="s1", **bad_use)

        # Duplicate receipt_id in observe_turn must fail closed.
        rt_ctx = host.runtime.prepare_context(host.tenant_id, host.user_id, "s2", "Zephyr deployment port")
        host.runtime.observe_turn(
            host.tenant_id,
            host.user_id,
            "s2",
            "Zephyr deployment port",
            "9090",
            receipt_ids=[rt_ctx["receipt_id"]],
        )
        with pytest.raises(ValueError):
            host.runtime.observe_turn(
                host.tenant_id,
                host.user_id,
                "s2",
                "Replay attempt",
                "9090",
                receipt_ids=[rt_ctx["receipt_id"]],
            )
    finally:
        host.close()


def test_tier2_f14_self_authored_signals_ignored_and_untargeted_verifier_never_verifies(
    tmp_path: Path,
) -> None:
    """Tier 2 (F14): Assistant/provider_self_grade signals are ignored and untargeted verifier never verifies item or lesson."""
    for self_src in ("assistant", "self_generated", "provider_self_grade"):
        assert tool_signals([{"source": self_src, "verdict": True, "target_ids": ["target-1"]}]) == []
        assert reward(tool_signals([{"source": self_src, "verdict": True}])) is None

    policy = OperatingPolicy()
    policy.learning_modes["exploration"] = "off"
    engine = LocalMemoryEngine(
        store_path=tmp_path / "untargeted.json",
        policy=policy,
    )
    try:
        runtime = LearningRuntime(engine)
        tenant = "t-untargeted"
        cid = engine.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Use port 7443 for staging ingress.",
                access_policy={"tenant": tenant, "allow_principals": ["u1"]},
            )
        )
        lesson = _seed_probation_lesson(runtime, tenant, "u1")
        ctx = runtime.prepare_context(tenant, "u1", "s1", "Format the build summary staging ingress")
        # Untargeted verifier pass + self-authored targeted signal must NOT verify item or lesson.
        obs = runtime.observe_turn(
            tenant,
            "u1",
            "s1",
            "Format the build summary staging ingress",
            "Done",
            receipt_ids=[ctx["receipt_id"]],
            used_lessons=[lesson["id"]] if ctx.get("lessons") else [],
            tool_events=[
                {"name": "verifier", "source": "tool", "verdict": True},
                {"name": "self", "source": "provider_self_grade", "verdict": True, "target_ids": [cid, lesson["id"]]},
            ],
        )
        resolved = runtime.resolve(tenant, obs["episode_id"])
        assert resolved["status"] == "resolved"
        assert cid not in resolved.get("target_outcomes", {})
        assert lesson["id"] not in resolved.get("target_outcomes", {})
    finally:
        close_engine_safely(engine)


def test_tier2_f14_diagnostic_checks_and_acceptance_only_feedback_boundaries(
    tmp_path: Path,
) -> None:
    """Tier 2 (F14): Diagnostic checks keep episode open (awaiting_task_outcomes); acceptance-only resolves without target_outcomes."""
    host = _HostHarness(
        tmp_path,
        exploration_off=True,
    )
    try:
        cid = host.engine.append_evidence(
            Evidence(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                actor="tool",
                source_type="test_observation",
                content="pytest -q passes",
                access_policy={"tenant": host.tenant_id, "allow_principals": [host.user_id]},
            )
        )
        contract = {
            "kind": "command_observation",
            "argv": ["pytest", "-q"],
            "cwd": str(tmp_path),
            "expected_exit_code": 0,
            "source_cid": cid,
        }
        aid = host.engine.upsert_assertion(
            Assertion(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                subject="Atlas",
                predicate="test_command",
                object="pytest -q",
                status="active",
                source_evidence_cids=[cid],
                calibration={"verification_contract": contract},
                access_policy={"tenant": host.tenant_id, "allow_principals": [host.user_id]},
            )
        )

        # 1. Diagnostic check only -> episode remains open, progress stays awaiting_task_outcomes.
        ctx1 = _extract_context(
            host.event("UserPromptSubmit", session_id="s-diag", turn_id="t1", prompt="Atlas test command", cwd=str(tmp_path))
        )
        host.event("MemoryUse", session_id="s-diag", receipt_id=ctx1["receipt_id"], used_items=[aid])
        host.event(
            "PostToolUse",
            session_id="s-diag",
            tool_name="shell",
            tool_use_id="c1",
            tool_input={"command": "pytest -q", "cwd": str(tmp_path)},
            tool_response={"exit_code": 0, "output": "ok"},
        )
        host.event("Stop", session_id="s-diag", last_assistant_message="Ran pytest.")
        ep1 = next(iter(host.state()["episodes"].values()))
        assert ep1["status"] == "open"
        assert ep1["target_outcomes"][aid]["value"] == 1
        assert host.progress()["stage"] == "awaiting_task_outcomes"

        # 2. Acceptance-only feedback ("Thanks") resolves an episode without verifying target_outcomes.
        ctx2 = _extract_context(
            host.event("UserPromptSubmit", session_id="s-acc", turn_id="t1", prompt="Atlas test command", cwd=str(tmp_path))
        )
        host.event("MemoryUse", session_id="s-acc", receipt_id=ctx2["receipt_id"], used_items=[aid])
        host.event("Stop", session_id="s-acc", last_assistant_message="Use pytest -q.")
        host.event("UserPromptSubmit", session_id="s-acc", turn_id="t2", prompt="Thanks!", cwd=str(tmp_path))
        host.event("Stop", session_id="s-acc", last_assistant_message="You're welcome.")
        state = host.state()
        acc_eps = [ep for ep in state["episodes"].values() if ep["session_id"] == "s-acc" and ep["status"] == "resolved"]
        assert acc_eps
        assert aid not in acc_eps[0].get("target_outcomes", {})
        assert host.progress()["stage"] == "awaiting_target_verification"
    finally:
        host.close()


def test_tier2_f14_below_threshold_probation_and_unbound_verification_rejected(
    tmp_path: Path,
) -> None:
    """Tier 2 (F14): Below-threshold stats fail activation_supported & LearningWriter guard; mismatched verification_reports stripped."""
    engine = LocalMemoryEngine(store_path=tmp_path / "thresh.json")
    try:
        runtime = LearningRuntime(engine)
        tenant = "t-thresh"
        lesson = _seed_probation_lesson(runtime, tenant, "u1")
        lid = lesson["id"]
        s_key = stat_key("lesson", lid, lesson["revision"], lesson["task_class"])

        base_row = {
            "n": 12,
            "alpha": 13,
            "beta": 1,
            "served_n": 12,
            "served_successes": 12,
            "control_n": 8,
            "control_successes": 0,
            "verified_n": 12,
            "verified_successes": 12,
        }
        cases = [
            {**base_row, "n": 11, "alpha": 12, "served_n": 11, "served_successes": 11, "verified_n": 11, "verified_successes": 11},
            {**base_row, "control_n": 7},
            {**base_row, "verified_n": 12, "verified_successes": 4},  # wilson_interval.low < 0.5
        ]
        for bad_stats in cases:
            state = runtime.writer.read(tenant)
            state["stats"][s_key] = bad_stats
            assert activation_supported(runtime, state, lesson) is False

        # gate_passed=False also fails activation_supported.
        state = runtime.writer.read(tenant)
        state["stats"][s_key] = base_row
        no_gate = {**lesson, "gate_passed": False}
        assert activation_supported(runtime, state, no_gate) is False

        # LearningWriter guard rejects forced transition to active when below threshold.
        def _force_active(st: dict[str, Any]) -> None:
            st["stats"][s_key] = cases[0]
            st["artifacts"][lid]["state"] = "active"

        with pytest.raises(LearningGuardError):
            runtime.writer.apply(tenant, "sleep", _force_active)
    finally:
        close_engine_safely(engine)

    # Mismatched (call_id, check_id) in CodexAdapter verification_reports is stripped as unbound.
    host = _HostHarness(
        tmp_path / "unbound",
        exploration_off=True,
    )
    try:
        cid = host.engine.append_evidence(
            Evidence(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                actor="user",
                source_type="chat",
                content="Service uses port 6379.",
                access_policy={"tenant": host.tenant_id, "allow_principals": [host.user_id]},
            )
        )
        ctx = _extract_context(
            host.event("UserPromptSubmit", session_id="s-ub", turn_id="t1", prompt="Service port")
        )
        host.event(
            "MemoryUse",
            session_id="s-ub",
            receipt_id=ctx["receipt_id"],
            used_items=[cid],
            verifications=[{"item_id": cid, "call_id": "expected-call", "check_id": "port-check"}],
        )
        host.event(
            "PostToolUse",
            session_id="s-ub",
            tool_name="checker",
            tool_use_id="different-call",
            tool_response={"verdict": True, "check_id": "port-check", "receipt_id": ctx["receipt_id"], "target_ids": [cid]},
        )
        host.event("Stop", session_id="s-ub", last_assistant_message="Checked.")
        ep = next(iter(host.state()["episodes"].values()))
        assert cid not in ep.get("target_outcomes", {})
        assert any(ev.get("evidence_rejected") == "unbound_memory_verification" for ev in ep["tool_events"])
    finally:
        host.close()


def test_tier2_f14_superseded_erased_quarantine_and_eval_fail_closed(
    tmp_path: Path,
) -> None:
    """Tier 2 (F14): Superseded memory blocks feedback, erase() demotes unsupported active, reprocess_outcomes quarantines pinned, eval fails closed."""
    host = _HostHarness(
        tmp_path,
        exploration_off=True,
    )
    try:
        cid = host.engine.append_evidence(
            Evidence(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                actor="tool",
                source_type="test_observation",
                content="python -m compileall src ok",
                access_policy={"tenant": host.tenant_id, "allow_principals": [host.user_id]},
            )
        )
        contract = {
            "kind": "command_observation",
            "argv": ["python", "-m", "compileall", "src"],
            "cwd": str(tmp_path),
            "expected_exit_code": 0,
            "source_cid": cid,
        }
        aid = host.engine.upsert_assertion(
            Assertion(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                subject="Atlas",
                predicate="build_command",
                object="python -m compileall src",
                status="active",
                source_evidence_cids=[cid],
                calibration={"verification_contract": contract},
                access_policy={"tenant": host.tenant_id, "allow_principals": [host.user_id]},
            )
        )
        ctx = _extract_context(
            host.event("UserPromptSubmit", session_id="s-sup", turn_id="t1", prompt="Atlas build command", cwd=str(tmp_path))
        )
        host.event("MemoryUse", session_id="s-sup", receipt_id=ctx["receipt_id"], used_items=[aid])
        retracted = host.engine._get_projection_for_adapter(host.tenant_id, "main", "assertion", aid)
        retracted.status = "retracted"
        host.engine.upsert_assertion(retracted)
        host.event(
            "PostToolUse",
            session_id="s-sup",
            tool_name="shell",
            tool_use_id="c1",
            tool_input={"command": "python -m compileall src", "cwd": str(tmp_path)},
            tool_response={"exit_code": 0, "output": "ok"},
        )
        host.event("Stop", session_id="s-sup", last_assistant_message="Done.")
        assert aid not in next(iter(host.state()["episodes"].values())).get("target_outcomes", {})
    finally:
        host.close()

    # erase() demotes active artifact that loses support; reprocess_outcomes quarantines pinned active artifact.
    engine = LocalMemoryEngine(store_path=tmp_path / "erase_quarantine.json")
    try:
        runtime = LearningRuntime(engine)
        tenant = "t-eq"
        lesson = _seed_probation_lesson(runtime, tenant, "u1")
        lid = lesson["id"]
        src_cid = lesson["source_cids"][0]
        for idx in range(40):
            ctx = runtime.prepare_context(tenant, "u1", f"se-{idx}", "Format the build summary")
            served = any(row["id"] == lid for row in ctx.get("lessons", []))
            obs = runtime.observe_turn(
                tenant,
                "u1",
                f"se-{idx}",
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
        runtime.consolidate(tenant)
        assert runtime.writer.read(tenant)["artifacts"][lid]["state"] == "active"

        # Case 1: Pin active lesson and reconcile late failing host observations -> reprocess_outcomes quarantines.
        runtime.pin(tenant, lid, True)
        served_eps = [
            ep for ep in runtime.writer.read(tenant)["episodes"].values()
            if lid in ep.get("target_outcomes", {})
        ]
        assert served_eps
        for idx, ep in enumerate(served_eps):
            runtime.reconcile_host_tool_events(
                tenant,
                "u1",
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
        assert lid in runtime.writer.read(tenant)["policy"].get("outcome_quarantine", {})

        # Unpin and test erase() demotion on supporting source erasure.
        runtime.pin(tenant, lid, False)
        er_res = runtime.erase(tenant, src_cid)
        assert er_res["erased"] is True
        assert runtime.writer.read(tenant)["artifacts"][lid]["state"] != "active"
    finally:
        close_engine_safely(engine)

    # eval.learning.runner fail-closed boundary validation.
    for bad_kwargs in (
        {"family_ids": [23], "arms": ["learning_on"], "episodes": 3},
        {"family_ids": [], "arms": ["learning_on"], "episodes": 4},
        {"family_ids": [23, 23], "arms": ["learning_on"], "episodes": 4},
        {"family_ids": [23], "arms": [], "episodes": 4},
    ):
        with pytest.raises(ValueError):
            build_report(lambda _: LocalMemoryEngine(), **bad_kwargs)


# =============================================================================
# Intra-Area Tier 3 Pairwise Tests (R5: F14 + F16 / Multi-Turn Breaker)
# =============================================================================


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_tier3_r5_f14_f16_cross_engine_outcome_learning_and_progress_parity(
    backend: str,
    tmp_path: Path,
) -> None:
    """Tier 3 (F14 + F16): Outcome learning MemoryTools + codex_learning.advance() + learning_progress() parity across local & sqlite."""
    adapters = RetrievalAdapters(
        embedding=DeterministicEmbeddingProvider(),
        reranker=DeterministicReranker(),
    )
    policy = OperatingPolicy()
    policy.learning_modes["exploration"] = "off"
    engine = (
        LocalMemoryEngine(store_path=tmp_path / "local.json", policy=policy, adapters=adapters)
        if backend == "local"
        else SqliteEngine(tmp_path / "sqlite", policy=policy, adapters=adapters)
    )
    tenant = unique_tenant_id(f"e2e_f14_{backend}")
    try:
        tools = MemoryTools(engine)
        cid = engine.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Cross-engine outcome learning verifies advisory locks cleanly.",
                access_policy={"tenant": tenant, "allow_principals": ["u1"]},
            )
        )
        ctx = tools.prepare_context(tenant, "u1", "s-parity", "advisory locks outcome learning")
        rid = ctx["receipt_id"]
        obs = tools.observe_turn(
            tenant,
            "u1",
            "s-parity",
            "advisory locks outcome learning",
            "Verified",
            receipt_ids=[rid],
            tool_events=[{"name": "checker", "source": "tool", "receipt_id": rid, "claims": [{"evidence_cids": [cid]}]}],
        )
        tools.record_signal(
            tenant,
            "u1",
            "s-parity",
            kind="verifier",
            value=1.0,
            episode_id=obs["episode_id"],
            receipt_id=rid,
            target_ids=[cid],
            final=True,
        )
        tools.end_session(tenant, "u1", "s-parity")

        facade = SimpleNamespace(
            runtime_state=SimpleNamespace(load_gate_cases=lambda: []),
            tools=tools,
        )
        report = advance(facade, tenant, tmp_path / f"ckpt-{backend}.json")
        assert report["progress"]["captured_episodes"] == 1
        assert report["progress"]["resolved_episodes"] == 1
        assert report["progress"]["applied_memory_episodes"] == 1
        assert report["progress"]["verified_memory_episodes"] == 1
        assert report["progress"]["stage"] == "collecting_controlled_evidence"
    finally:
        close_engine_safely(engine)


def test_tier3_r5_f14_multi_turn_codex_adapter_and_regression_circuit_breaker(
    tmp_path: Path,
) -> None:
    """Tier 3 (F14): Active lesson participating in 40 resolved episodes triggers regression circuit breaker on >=0.15 drop."""
    engine = LocalMemoryEngine(
        store_path=tmp_path / "breaker.json",
    )
    try:
        runtime = LearningRuntime(engine)
        tenant = "t-breaker"
        lesson = _seed_probation_lesson(runtime, tenant, "u1")
        lid = lesson["id"]

        # Promote lesson to active cleanly via real randomized probation trials + consolidate().
        served_count = 0
        control_count = 0
        for idx in range(50):
            ctx = runtime.prepare_context(tenant, "u1", f"sb-promo-{idx}", "Format the build summary")
            served = any(row["id"] == lid for row in ctx.get("lessons", []))
            if served:
                served_count += 1
            else:
                control_count += 1
            obs = runtime.observe_turn(
                tenant,
                "u1",
                f"sb-promo-{idx}",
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
            if served_count >= 12 and control_count >= 8:
                break
        runtime.consolidate(tenant)
        assert runtime.writer.read(tenant)["artifacts"][lid]["state"] == "active"

        runtime.mode(tenant, "exploration", "off")
        # Run positive participating episodes, then failing participating episodes until breaker trips.
        for idx in range(40):
            ctx = runtime.prepare_context(tenant, "u1", f"sb-{idx}", "Format the build summary")
            assert any(row["id"] == lid for row in ctx.get("lessons", []))
            verdict = idx < 20
            obs = runtime.observe_turn(
                tenant,
                "u1",
                f"sb-{idx}",
                "Format the build summary",
                '{"ok": true}' if verdict else "broken",
                receipt_ids=[ctx["receipt_id"]],
                used_lessons=[lid],
                tool_events=[
                    {
                        "name": "json_validator",
                        "source": "tool",
                        "verdict": verdict,
                        "target_ids": [lid],
                        "receipt_id": ctx["receipt_id"],
                    }
                ],
            )
            runtime.resolve(tenant, obs["episode_id"])
            if runtime.writer.read(tenant)["policy"].get("frozen"):
                break

        state = runtime.writer.read(tenant)
        assert state["policy"]["frozen"] is True
        assert state["policy"]["breaker"]["before"] - state["policy"]["breaker"]["after"] >= 0.15
        assert state["policy"]["breaker"]["restored_last_good"] is True
        assert state["artifacts"][lid]["state"] in {"active", "probation", "demoted"}
    finally:
        close_engine_safely(engine)
