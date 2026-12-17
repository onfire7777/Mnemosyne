"""Outcome-grounded selection over already eligible memories.

This uses the existing guarded three-factor credit ledger, not a second model.
Exposure alone and an assistant's confidence never create utility.
"""

from __future__ import annotations

import os
import shlex
from functools import cache

from mnemosyne._ranking_metrics import ndcg_at_k

from .receipts import digest, task_keys

_EXCLUDED_CITATION_SOURCES = frozenset({"assistant", "self_generated", "provider_self_grade"})
_MEMORY_READ_TOOL_SUFFIXES = frozenset({
    "skill_get",
    "knowledge_page_get",
    "observation_get",
    "memory_retrieve",
    "memory_retrieve_deep",
    "prepare_context",
})


def independent_event(event: dict) -> bool:
    """Recalled claims, rejected results and self-grades cannot verify a memory."""
    if event.get("evidence_rejected") or event.get("source") in _EXCLUDED_CITATION_SOURCES:
        return False
    name = str(event.get("name", "")).strip().lower().removeprefix("mcp__").replace("__", ".")
    return (not name.startswith(("mnemosyne.", "mnemosyne-personal."))
            and name.rsplit(".", 1)[-1] not in _MEMORY_READ_TOOL_SUFFIXES)


def _event_file_paths(event: dict, cwd: str | None) -> set[str]:
    """Extract normalized file paths demonstrably targeted by an executed tool event."""
    paths: set[str] = set()
    candidates: list[str] = []
    for key in ("path", "file_path"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    arguments = event.get("arguments")
    if isinstance(arguments, dict):
        for key in ("path", "file_path"):
            val = arguments.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
    argv = event.get("argv")
    if not isinstance(argv, list):
        cmd = event.get("command")
        if isinstance(cmd, list):
            argv = cmd
        elif isinstance(cmd, str) and cmd.strip():
            try:
                argv = shlex.split(cmd)
            except ValueError:
                argv = []
        else:
            argv = []
    for token in argv[1:] if isinstance(argv, list) and len(argv) > 1 else []:
        if not isinstance(token, str) or not token or token.startswith("-") or "\0" in token:
            continue
        if "/" in token or "." in token:
            candidates.append(token)
    for raw in candidates:
        if "\0" in raw or len(raw) > 1024:
            continue
        if os.path.isabs(raw):
            paths.add(os.path.normpath(raw))
        elif cwd:
            paths.add(os.path.normpath(os.path.join(cwd, raw)))
    return paths


def _event_matches_contract(event: dict, contract: dict) -> bool:
    """Return True only when an external tool execution matches a frozen contract."""
    status = event.get("status")
    if status not in {None, "ok", "completed", "complete", "success", "succeeded", "failed", "failure"}:
        return False
    from mnemosyne.hosts.memory_checks import _same_workspace, command_argv
    from mnemosyne.local_paths import normalize_workspace

    kind = contract.get("kind")
    if kind == "command_observation":
        expected_argv = contract.get("argv")
        if not expected_argv:
            return False
        actual_argv = command_argv(event.get("argv") if event.get("argv") is not None else event.get("command"))
        return bool(
            actual_argv == expected_argv
            and _same_workspace(event.get("cwd"), contract.get("cwd"))
        )
    if kind == "structured_observation":
        expected_file = contract.get("file")
        if not isinstance(expected_file, str) or not expected_file:
            return False
        workspace = contract.get("workspace")
        if workspace and event.get("cwd") and not _same_workspace(event.get("cwd"), workspace):
            return False
        cwd = normalize_workspace(event.get("cwd")) or normalize_workspace(workspace)
        target_paths = _event_file_paths(event, cwd)
        return os.path.normpath(expected_file) in target_paths
    return False


def cited_memory_ids(events, receipts, source_is_live):
    """Admit actual-use references only to this turn's live, served memory.

    Hosts may report application without grading it. External checks still
    determine target outcomes independently in ``verified_target_outcome``.
    Passive attribution admits served items only when executed tool calls
    demonstrably match frozen command/file verification contracts or carry
    structured item references (never assistant text or memory reads).
    A raw citation to another tenant, turn, or expired source proves nothing.
    """
    by_receipt = {receipt["id"]: {item["item_id"] for item in receipt.get("items", [])
                                 if item.get("kind") == "item"}
                  for receipt in receipts}
    served = set().union(*by_receipt.values()) if by_receipt else set()
    sources = {item: receipt.get("item_sources", {}).get(item, [item])
               for receipt in receipts for item in by_receipt[receipt["id"]]}
    contracts_by_receipt = {
        receipt["id"]: receipt.get("item_verification_contracts", {})
        for receipt in receipts
        if receipt.get("item_verification_contracts")
    }
    cited = set()
    for event in events:
        if not isinstance(event, dict) or not independent_event(event):
            continue
        allowed = by_receipt.get(event["receipt_id"], set()) if "receipt_id" in event else served
        if not allowed:
            continue
        claims = event.get("claims")
        if isinstance(claims, list):
            for claim in claims:
                cids = claim.get("evidence_cids") if isinstance(claim, dict) else None
                if not isinstance(cids, list):
                    continue
                cited.update(cid for cid in cids if isinstance(cid, str) and cid in allowed)
        if event.get("source") == "tool":
            for field in ("referenced_cids", "cited_cids"):
                refs = event.get(field)
                if isinstance(refs, list):
                    cited.update(cid for cid in refs if isinstance(cid, str) and cid in allowed)
            if contracts_by_receipt:
                candidate_receipts = (
                    [contracts_by_receipt[event["receipt_id"]]]
                    if "receipt_id" in event and event["receipt_id"] in contracts_by_receipt
                    else ([] if "receipt_id" in event else list(contracts_by_receipt.values()))
                )
                for contract_map in candidate_receipts:
                    for item_id, contracts in contract_map.items():
                        if item_id not in allowed or item_id in cited or not isinstance(contracts, list):
                            continue
                        if any(isinstance(contract, dict) and _event_matches_contract(event, contract)
                               for contract in contracts):
                            cited.add(item_id)
    return sorted(cid for cid in cited if sources[cid] and source_is_live(sources[cid]))


def applied_target(episode, kind, target):
    """Require both application evidence and that target's external outcome."""
    if target not in episode.get("target_outcomes", {}):
        return False
    if kind == "item":
        return target in episode.get("cited_cids", [])
    if kind == "lesson":
        return target in episode.get("used_lessons", [])
    if kind in {"procedure", "skill", "chunk"}:
        return target in episode.get("used_skills", []) or any(
            target in event.get("target_ids", [])
            for event in episode.get("tool_events", [])
            if event.get("source") == "tool"
        )
    return False


POOL_PREFIX = "pool:user:"


def pool_task_class(user_id) -> str:
    """Per-user scope where item credit also accrues across request wordings."""
    return POOL_PREFIX + str(user_id)


_COUNTS = ("served_n", "served_successes", "control_n", "control_successes")


def randomized_counts(row):
    return {field: row.get("randomized_" + field, 0) for field in _COUNTS}


def resolved_task_keys(state, exclude=None):
    """Include folded results once. Keep the established summation order for each use."""
    from .retention import resolved_classes

    classes = {ep["task_class"] for ep in dict.values(state["episodes"])
               if ep.get("status") == "resolved" and ep["task_class"] != exclude}
    folded = resolved_classes(state)
    return task_keys(sorted(classes | folded) if exclude is None else classes | (folded - {exclude}))


def randomized_pool(state):
    """Recount comparable trials once per target for one write or independent review."""
    keys = None

    @cache
    def counts(kind, target, revision, propensity):
        nonlocal keys
        if keys is None:
            keys = resolved_task_keys(state)
        totals = dict.fromkeys(_COUNTS, 0)
        stats = state["stats"]
        for key in keys(kind, target, revision):
            row = dict.get(stats, key)
            if row and row.get("randomized_propensity") == propensity:
                for field in totals:
                    totals[field] += row.get("randomized_" + field, 0)
        return totals

    return counts


def pooled_randomized_counts(state, kind, target, revision, propensity):
    return randomized_pool(state)(kind, target, revision, propensity)


def selection_scorer(state, task, user_id):
    """Score eligible targets against one read of this request's credit ledger."""
    pool = pool_task_class(user_id) if user_id is not None else None
    credit = state.get("credit", {})
    episodes = state.get("episodes", {})
    index = None

    def score(kind, target, revision):
        nonlocal index
        if not credit:
            return 1.0
        if index is None:
            index = {}
            # Credit is immutable. Skip copy-on-write wrappers and other tasks.
            for row in dict.values(credit):
                scope = row.get("task_class")
                if scope == task or (pool and scope == pool and row.get("target_kind") == "item"):
                    key = row.get("target_kind"), row.get("target_id"), row.get("revision"), scope
                    index.setdefault(key, []).append(row)
        for scope in (task, pool) if pool and kind == "item" else (task,):
            steps = []
            for row in index.get((kind, target, revision, scope), ()):
                episode = episodes.get(row.get("episode_id"), {})
                if user_id is not None and episode.get("user_id") != user_id:
                    continue
                if row.get("evidence_version", 0) >= 3 and applied_target(episode, kind, target):
                    steps.append(row.get("step", 0))
            if steps:
                # Exact credit, even if rolled back to neutral, takes precedence
                # over the user's cross-task pool. Never exceed the stored bound.
                key = digest([kind, target, revision, scope])
                stored = state.get("stats", {}).get(key, {}).get("utility", 1.0)
                supported = max(.8, min(1.2, 1.0 + sum(steps)))
                if (supported - 1) * (stored - 1) <= 0:
                    return 1.0
                return 1.0 + (1 if supported > 1 else -1) * min(abs(supported - 1), abs(stored - 1))
        return 1.0

    return score


def selection_utility(state, kind, target, revision, task, *, user_id=None):
    return selection_scorer(state, task, user_id)(kind, target, revision)


def exposure_record(eligible, served_ids, *, probabilities=None):
    """Freeze selection opportunities, with known randomized propensities.

    Missing propensity is explicit, and must not be interpreted as a randomized
    counterfactual. Deterministically retained protected items have p=1.
    """
    probabilities = probabilities or {}
    return [{"item_id": row["id"], "kind": "item", "revision": 1,
             "served": row["id"] in served_ids,
             "propensity": probabilities.get(row["id"]),
             "selection_score": float(row.get("score", 0)),
             "utility": row.get("learning_utility", 1.0)} for row in eligible]


def artifact_exposure_record(eligible, served_ids, *, probation_trial=None, revision_trial=None):
    """Known paired allocations only; Thompson selection has unknown propensity."""
    probation_trial, revision_trial = probation_trial or {}, revision_trial or {}
    candidate = next((row for row in eligible if row["id"] == revision_trial.get("candidate_id")), {})
    pair = {candidate.get("id"), candidate.get("parent_revision")}
    rows = []
    for artifact in eligible:
        identifier = artifact["id"]
        probability = None
        intended = identifier in served_ids
        if identifier == probation_trial.get("candidate_id") and artifact["revision"] == probation_trial.get("revision"):
            probability = 0.5
            intended = probation_trial.get("arm") == "served"
        elif identifier in pair and candidate:
            probability = 0.5
            intended = identifier == (candidate["id"] if revision_trial.get("arm") == "candidate" else candidate.get("parent_revision"))
        # A composition drop invalidates the allocated treatment, never turns
        # that treatment into a control sample.
        if intended and identifier not in served_ids:
            probability = None
        rows.append({"item_id": identifier, "kind": artifact["kind"], "revision": artifact["revision"],
                     "served": identifier in served_ids, "propensity": probability,
                     "selection_score": artifact.get("lower_bound", 0),
                     "utility": artifact.get("learning_utility", 1.0)})
    return rows


def randomized_exposures(receipts):
    """One frozen assignment per target. Disagreeing receipts cannot be pooled."""
    arms = {}
    for receipt in receipts:
        for row in receipt.get("selection_exposures", []):
            key = row.get("kind"), row.get("item_id"), row.get("revision")
            arm = row.get("served"), row.get("propensity")
            if arms.setdefault(key, arm) != arm:
                arms[key] = None
    result = {}
    for key, arm in arms.items():
        if arm is None:
            continue
        served, p = arm
        if type(p) in (float, int) and 0 < p < 1:
            result[key] = {"served": bool(served), "propensity": p,
                           "inverse_propensity": 1 / (p if served else 1 - p)}
    return result


def randomized_opportunity(episode, receipts, kind, target, revision):
    return randomized_exposures(receipts).get((kind, target, revision))


def shadow_replay(state):
    """Development replay over stored receipts; it changes no weights.

    Compares nDCG of the items an episode later cited under the frozen
    retrieval order and under the utility-weighted order recorded at serve
    time, and keeps a shadow per-class route ledger of cited-and-verified
    versus served-but-uncited items. Routes have no randomized control, so
    this ledger is correlational until replay shows it helps.
    """
    frozen, weighted, routes = [], [], {}
    for episode in state["episodes"].values():
        if episode.get("status") != "resolved":
            continue
        cited = set(episode.get("cited_cids", []))
        passed = {key for key, row in episode.get("target_outcomes", {}).items() if row.get("value", 0) > 0}
        verified = any(row.get("kind") in {"verifier", "tests"} for row in episode.get("signals", []))
        for receipt_id in dict.fromkeys(episode.get("receipt_ids", [])):
            receipt = state["receipts"].get(receipt_id, {})
            exposed = [row for row in receipt.get("selection_exposures", []) if row.get("kind") == "item"]
            if cited & {row["item_id"] for row in exposed}:
                for orders, weight in ((frozen, lambda row: 1.0), (weighted, lambda row: row.get("utility", 1.0))):
                    ranked = sorted(exposed, key=lambda row: -row.get("selection_score", 0) * weight(row))
                    orders.append(ndcg_at_k([row["item_id"] for row in ranked], cited, len(ranked)))
            counted = set()
            for item in receipt.get("items", []) if verified else []:
                if item.get("kind") != "item" or (item["item_id"] in cited) != (item["item_id"] in passed):
                    continue
                field = "cited_verified" if item["item_id"] in cited else "uncited"
                for route in item.get("routes", []):
                    key = item["item_id"], route
                    if key in counted:
                        continue
                    counted.add(key)
                    ledger = routes.setdefault(episode["task_class"], {}).setdefault(
                        route, {"cited_verified": 0, "uncited": 0})
                    ledger[field] += 1
    return {"receipts": len(frozen), "routes": routes,
            "frozen_ndcg": sum(frozen) / len(frozen) if frozen else None,
            "utility_ndcg": sum(weighted) / len(weighted) if weighted else None}
