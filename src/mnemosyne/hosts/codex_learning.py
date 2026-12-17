"""Advance a local host's learning when its verified inputs change."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from mnemosyne._file_lock import write_private_json


def learning_progress(state):
    """Describe observed learning evidence without equating enablement with learning."""
    from mnemosyne.experience.retention import application_evidence, progress

    artifacts = state.get("artifacts", {})

    # Folded episodes still count. Visit live records read-only without building
    # copy-on-write views for every row and nested tool event.
    folded = progress(state) if "policy" in state else {}
    captured_n, resolved_n = folded.get("captured", 0), folded.get("resolved", 0)
    applied_n, verified_n = folded.get("applied", 0), folded.get("verified", 0)
    for row in dict.values(state.get("episodes", {})):
        status = row.get("status")
        if status == "erased":
            continue
        captured_n += 1
        if status != "resolved":
            continue
        resolved_n += 1
        applied, verified = application_evidence(row, artifacts)
        applied_n += applied
        verified_n += verified
    trials = dict.values(state.get("stats", {}))
    if not resolved_n:
        stage = "awaiting_task_outcomes"
    elif not applied_n:
        stage = "awaiting_memory_use"
    elif not verified_n:
        stage = "awaiting_target_verification"
    elif not state.get("credit"):
        stage = "collecting_controlled_evidence"
    else:
        stage = "learning_from_verified_use"
    return {
        "stage": stage,
        "captured_episodes": captured_n,
        "resolved_episodes": resolved_n,
        "applied_memory_episodes": applied_n,
        "verified_memory_episodes": verified_n,
        "credit_rows": len(state.get("credit", {})),
        "controlled_served_trials": sum(row.get("randomized_served_n") or 0 for row in trials),
        "controlled_withheld_trials": sum(row.get("randomized_control_n") or 0 for row in trials),
    }


def _gate_rows(cases):
    return [case.to_dict() for case in sorted(cases, key=lambda case: case.id)]


def _fingerprint(facade, state, controls, proposer_available, gate_rows=None):
    from mnemosyne.experience.store import experiment_events

    trainer = getattr(facade.tools.parametric, "trainer", None)
    resolved, experiments = {}, []
    # A failed experiment can teach us before its enclosing task resolves.
    for key, row in dict.items(state["episodes"]):
        status = row["status"]
        if status == "erased":
            continue
        if status == "resolved":
            # Large SQLite transcripts are lazy mappings until first use.
            resolved[key] = row if isinstance(row, dict) else dict(row)
        events = experiment_events(row)
        if events:
            experiments.append([key, status, row.get("source_cids", []), events])
    hypotheses = sorted(dict.items(state["policy"].get("hypotheses", {})))
    payload = {
        "pipeline_version": 5,
        "trainer": type(trainer).__qualname__,
        "trainer_configuration": getattr(trainer, "configuration_fingerprint", lambda: None)(),
        "episodes": [resolved[key] for key in sorted(resolved)],
        "captured_experiments": sorted(experiments),
        # A shallow table for the encoder avoids wrapping every nested artifact
        # for edits. These borrowed rows never leave this read-only calculation.
        "artifacts": dict(dict.items(state["artifacts"])),
        **controls,
        "pending_reviews": [
            [key, row.get("status"), row.get("next_review_at"), row.get("lease_until")]
            for key, row in hypotheses
            if row.get("status") not in {"verified", "rejected"}
        ],
        "environment_reviews": [
            [key, row.get("environment_cohort"), row.get("review_complete"),
             row.get("status"), row.get("environment_result")]
            for key, row in hypotheses
            if row.get("environment_cohort")
        ],
        "protected_cases": gate_rows if gate_rows is not None else _gate_rows(facade.runtime_state.load_gate_cases()),
    }
    if experiments and proposer_available:
        payload["environment_proposer"] = True
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def advance(facade, tenant, state_path):
    """Consolidate and propose eligible training without creating outcome labels.

    The caller owns the host lock. A failed pass leaves the previous checkpoint
    intact so the next worker can retry it.
    """
    from mnemosyne.experience.environment_experiments import environment_proposer, environment_retry_at
    from mnemosyne.experience.retention import progress
    from mnemosyne.experience.signals import OUTCOME_VERSION

    state_path = Path(state_path)
    runtime = facade.tools._learning_runtime()
    previous = json.loads(state_path.read_text()) if state_path.exists() else {}
    state = runtime.writer.read(tenant)
    proposer_available = callable(environment_proposer(runtime))
    migration = None
    if callable(getattr(runtime, "reprocess_outcomes", None)) and any(
        row.get("status") in {"resolved", "unknown"}
        and row.get("outcome_version", 1) < OUTCOME_VERSION
        for row in dict.values(state["episodes"])
    ):
        migration = runtime.reprocess_outcomes(tenant)
        state = runtime.writer.read(tenant)
    if (previous.get("fingerprint")
            and (not previous.get("retry_after") or time.time() < previous["retry_after"])
            and previous["fingerprint"] == _fingerprint(facade, state, runtime._controls(state), proposer_available)):
        return {**previous, "progress": learning_progress(state)}

    observed = state["episodes"]
    report = {
        "resolved_episodes": sum(
            row["status"] == "resolved" for row in dict.values(state["episodes"])
        ) + progress(state).get("resolved", 0),
        "consolidation": runtime.consolidate(tenant),
    }
    if migration is not None:
        report["outcome_repair"] = {"reprocessed": migration.get("reprocessed", 0)}
    facade.tools.learning.load_native([tenant])
    lessons = list(facade.tools.learning.lessons.values())
    procedures = list(facade.tools.learning.procedures.values())
    tier = facade.tools.parametric
    report["eligible_training_sources"] = sum(
        1 for items, allowed in ((lessons, {"active"}), (procedures, {"active", "validated"}))
        for item in items if tier._eligible_source(item, tenant, allowed)
    )
    retryable = False
    gate_rows = None
    # Consolidation or a peer may have paused training. Refresh before proposing.
    state = runtime.writer.read(tenant)
    controls = runtime._controls(state)
    if not controls["enabled"] or controls["frozen"]:
        report["training"] = {"status": "paused"}
    elif report["eligible_training_sources"]:
        try:
            artifact = tier.propose_from_lessons(tenant, lessons, procedures)
            cases = list(facade.runtime_state.load_gate_cases())
            gate_rows = _gate_rows(cases)
            protected = [case for case in cases if case.protected and case.mode == "active"]
            decision = tier.evaluate_measured(artifact, protected)
            report["training"] = {
                "status": artifact.status,
                "artifact_id": artifact.id,
                "metrics": artifact.metrics,
                "activation": decision.reason,
                "promoted": decision.promoted,
            }
            if not decision.promoted:
                # Protected memory or evaluator availability can change without
                # a new episode. Retry conservatively without a training loop.
                report["retry_after"] = time.time() + 300
        except ValueError as error:
            report["training"] = {"status": "waiting_for_evidence", "reason": str(error)}
            retryable = True
        state = runtime.writer.read(tenant)
        controls = runtime._controls(state)
    else:
        report["training"] = {"status": "waiting_for_validated_sources"}
    from datetime import datetime
    # The worker must wake queued/leased reviews even if no new task finishes.
    # Previously a matching episode fingerprint could strand them indefinitely.
    pending = dict.values(state["policy"].get("hypotheses", {}))
    review_times = []
    for row in pending:
        if row.get("status") in {"verified", "rejected"}:
            continue
        if row.get("review_complete") and row.get("prediction_candidate_status"):
            continue
        if row.get("review_complete"):
            review_times.append(time.time() + 60)
            continue
        due = row.get("lease_until") if row.get("status") == "running" else row.get("next_review_at")
        try:
            review_times.append(datetime.fromisoformat(due).timestamp() if due else time.time() + 60)
        except (TypeError, ValueError):
            review_times.append(time.time() + 60)
    if review_times:
        report["retry_after"] = min(report.get("retry_after", float("inf")), max(time.time() + 60, min(review_times)))
    if runtime._enabled(state, "dreamer") and (
        retry_at := environment_retry_at(state, proposer_available=proposer_available)
    ) is not None:
        # A provider timeout or empty proposal is not proof that a captured
        # failure is unlearnable. Retry with the recorded bounded backoff,
        # without fabricating another task outcome.
        report["retry_after"] = min(report.get("retry_after", float("inf")),
                                    max(time.time() + 300, retry_at))
    # Never acknowledge a correction that arrived after consolidation or a
    # protected case added after evaluation. Retry transient provider errors too.
    report["fingerprint"] = (None if retryable or observed != state["episodes"]
                             else _fingerprint(facade, state, controls, proposer_available, gate_rows))
    report["progress"] = learning_progress(state)
    write_private_json(state_path, report, sort_keys=True)
    return report
