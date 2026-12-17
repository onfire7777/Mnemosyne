"""Propose and test behavioral hypotheses from real successful/failed traces.

The planner never executes observed commands. It predicts independently checked
outcomes from their action sequences in the bounded expression interpreter.
Training and held-out outcomes remain distinct; neither earns live task credit.
"""

from __future__ import annotations

from collections import defaultdict
import json

from .candidates import EXCLUDED_SOURCES, observed_action
from .receipts import digest
from .signals import _OUTPUT_FIELDS, _tool_source_content, retained_output, reward, same_tool_event, tool_signals

_MIN_PER_LABEL = 2


def _verified_event(event, source):
    """Compare compact events to the original observation, including its verdict."""
    if source is None:
        return None
    stored = source.metadata.get("tool_observation")
    if isinstance(stored, dict) and source.source_type == "learning_tool_result":
        if "output_span" in stored:
            raw = retained_output(source.content, source.metadata)
            stored = stored.copy()
            del stored["output_span"]
            # Short streams can keep their original names. Long streams are
            # identified by the full digest, independent of the stored excerpt.
            stored.update({k: raw for k in _OUTPUT_FIELDS if event.get(k) == raw} or {"output": raw})
        if source.content != _tool_source_content(stored):
            return None
        # Repair reconstructs counts without altering the recorded tool event.
        # Recompute those counts from the same verified streams for training.
        parsed = stored
        if stored.get("command") and type(stored.get("exit_code")) is int:
            from mnemosyne.hosts.codex import reparse_retained_events
            parsed = reparse_retained_events([stored])[0]
        if same_tool_event(event, stored) or (parsed != stored and same_tool_event(event, parsed)):
            return parsed
        return None

    # Legacy unbound tool text and exact JSON observations, including amendments.
    if source.content and source.content == _tool_source_content(event):
        return event
    try:
        data = json.loads(source.content)
    except (ValueError, TypeError, RecursionError):
        return None
    events = data.get("tool_events") if isinstance(data, dict) else data
    return event if event == data or isinstance(events, list) and event in events else None


def observed_case(runtime, tenant, episode):
    from .hypotheses import review_sources

    if episode.get("status") != "resolved":
        return None
    events = [e for e in episode.get("tool_events", []) if e.get("source") not in EXCLUDED_SOURCES]
    if not any(e.get("command") is not None or e.get("arguments") is not None for e in events):
        return None
    sources = {
        cid: source for cid, source in review_sources(runtime, tenant, episode).items()
        if source.actor == "tool" and source.user_id == episode.get("user_id")
        and source.session_id == episode.get("session_id")
    }
    actions, checks = [], []
    for event in events:
        cid = event.get("source_cid")
        if cid is None:
            event = next((verified for s in sources.values() if (verified := _verified_event(event, s))), None)
        else:
            event = _verified_event(event, sources.get(cid)) if isinstance(cid, str) else None
        if event is None:
            continue
        if event.get("command") is not None or event.get("arguments") is not None:
            if action := observed_action(event):
                actions.append(action)
        checks.extend(s for s in tool_signals([event]) if s["kind"] in {"tests", "verifier"})
    value = reward(checks)
    if not actions or value is None or value == 0:
        return None
    return {"episode_id": episode["id"], "input": {"actions": actions}, "expected": value > 0}


def split_cases(cases):
    """Keep at least one independent example of each label out of planning."""
    groups = defaultdict(list)
    for case in cases:
        groups[case["expected"]].append(case)
    if any(len(groups[label]) < _MIN_PER_LABEL for label in (True, False)):
        return None
    result = []
    for label in (False, True):
        rows = sorted(groups[label], key=lambda row: digest(row["episode_id"]))
        # Bound execution and retain balanced train/heldout partitions.
        for index, row in enumerate(rows[:16]):
            result.append({**row, "partition": "heldout" if index % 2 else "training"})
    return result


def validate_observed_check(runtime, tenant, hypothesis, state):
    check = hypothesis.get("review_contract", {}).get("sandbox_check", {})
    rows = [state["episodes"].get(key) for key in hypothesis.get("source_episode_ids", [])]
    if not rows or any(row is None or row.get("user_id") != hypothesis.get("user_id")
                       or row.get("tenant_id") != tenant for row in rows):
        return False
    cases = [observed_case(runtime, tenant, row) for row in rows]
    if any(case is None for case in cases):
        return False
    expected = split_cases(cases)
    return bool(expected and check.get("cases") == expected
                and check.get("episode_fingerprints") == {row["id"]: digest(row) for row in rows})


def propose_observed_experiments(runtime, tenant, episodes, *, limit=4):
    from .hypotheses import typed_hypothesis
    from .hypothesis_sandbox import run_experiment
    from .sleep import common_sequence
    # A task needs both positive and negative observations in both partitions.
    # Leave its source records untouched until that is possible.
    grouped = defaultdict(list)
    for episode in episodes:
        if episode.get("status") == "resolved" and episode.get("source_cids"):
            grouped[(episode.get("user_id"), episode.get("task_class"))].append(episode)
    groups = {}
    for key, rows in grouped.items():
        if len(rows) >= 2 * _MIN_PER_LABEL:
            valid = [(row, case) for row in rows if (case := observed_case(runtime, tenant, row))]
            if len(valid) >= 2 * _MIN_PER_LABEL:
                groups[key] = valid
    if not groups:
        return []
    proposals = []
    config = getattr(runtime.engine, "_learning_configuration", {})
    provider = config.get("experiment_proposer")
    reviewed_cohorts = {row.get("cohort_fingerprint") for row in
                        runtime.writer.read(tenant)["policy"].get("hypotheses", {}).values()}
    ordered_groups = sorted(groups.items(), key=lambda pair: max(
        (row.get("created_at", ""), row["id"]) for row, _ in pair[1]), reverse=True)
    for (user, task), observations in ordered_groups:
        # Deduplicate episode IDs; repeated consolidation is not new evidence.
        observations = list({row["id"]: (row, case) for row, case in observations}.values())
        cases = split_cases([case for _, case in observations])
        if not cases:
            continue
        chosen = {case["episode_id"] for case in cases}
        rows = [row for row, _ in observations if row["id"] in chosen]
        cohort = digest([tenant, user, task, {row["id"]: digest(row) for row in rows}])
        if cohort in reviewed_cohorts:
            continue
        training = [case for case in cases if case["partition"] == "training"]
        positives = [case["input"]["actions"] for case in training if case["expected"]]
        common = common_sequence(positives)
        training_ids = {case["episode_id"] for case in training}
        failed_actions = {observed_action(event) for row in rows if row["id"] in training_ids
                          for event in row.get("tool_events", [])
                          if any(signal["value"] < 0 for signal in tool_signals([event]))}
        common = [step for step in common if step not in failed_actions]
        expressions = []
        # Test an observed sequence, then individual operations. No invented
        # command, output label, environment permission or live execution.
        sequences = [common] + [[step] for step in common]
        for steps in sequences[:9]:
            if steps:
                expressions.append((f'contains_sequence(value["actions"], {steps!r})',
                                    "An observed action sequence predicts the independently checked task outcome.", steps))
        if callable(provider):
            try:
                proposed = provider(task_class=task, training_cases=training,
                                    constraints={"kind": "observed_trace_replay", "no_effects": True,
                                                 "allowed_calls": ["contains_sequence", "len", "all", "any"]})
            except Exception:
                proposed = None
            if isinstance(proposed, dict) and isinstance(proposed.get("expression"), str):
                expressions.append((proposed["expression"], str(proposed.get("rationale", ""))[:2000], common))
        for expression, rationale, steps in expressions:
            check = {"version": 1, "kind": "observed_trace_replay", "expression": expression,
                     "cases": cases, "episode_fingerprints": {row["id"]: digest(row) for row in rows}}
            result = run_experiment({**check, "cases": training})
            if result.get("status") != "passed":
                continue
            hypothesis = {"id": "experiment:" + digest([tenant, user, task, expression, check]),
                          "content": rationale, "steps": steps, "sandbox_check": check,
                          "source_cids": sorted({cid for row in rows for cid in row["source_cids"]}),
                          "source_episode_ids": sorted(row["id"] for row in rows), "task_class": task,
                          "user_id": user, "conditions": [], "instruction_authority": "none",
                          "cohort_fingerprint": cohort,
                          "capability_tags": ["data-only", "no-write-authority"],
                          "experiment_scope": "outcome_prediction_not_causal_proof"}
            proposals.append(typed_hypothesis(runtime, tenant, hypothesis, kind="procedural"))
            # One training-selected rule per cohort; don't optimize on heldout.
            break
        if len(proposals) >= limit:
            break
    return proposals
