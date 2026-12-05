"""Outcome-backed learning diagnostics and writer-contained monitor failures."""

from __future__ import annotations

from collections import defaultdict
import math

from .guards import LearningGuardError, validate
from .receipts import digest
from .stats import wilson_interval
from .utility import pool_task_class

CALIBRATION_MIN_EPISODES = 100
CALIBRATION_MAX_ERROR = 0.10
EXPLORATION_MIN_RECEIPTS = 100
EXPLORATION_FLOOR = 0.02
PROXY_MIN_EPISODES = 40
PROXY_MAX_GAP = 0.20


def _active_component(receipt: dict, component: str) -> bool:
    policy = receipt.get("effective_policy", {})
    return (
        policy.get("learning_enabled", True)
        and not policy.get("learning_frozen", False)
        and policy.get("learning_modes", {}).get(component, "active") == "active"
    )


def diagnostics(state: dict, *, source_lookup=None) -> list[dict]:
    """Return privacy-preserving defects; statistical monitors require enough data."""
    defects = []
    try:
        validate(state, state, "monitor", source_lookup=source_lookup)
    except LearningGuardError as error:
        defects.append({"class": error.code, "reason": str(error)})
    by_class = defaultdict(list)
    for episode in state["episodes"].values():
        if episode.get("status") == "resolved":
            by_class[episode["task_class"]].append(episode)
            # Exact request classes rarely repeat; a per-user pass lets X5/X7 reach their minimums.
            # Verified episodes only: they alone feed calibration bins, so an
            # acceptance-only history cannot freeze learning on a bias nothing corrects.
            if episode.get("user_id") and any(
                row.get("kind") in {"verifier", "tests"} for row in episode.get("signals", [])
            ):
                by_class[pool_task_class(episode["user_id"])].append(episode)
    from . import retention

    folded_tasks = retention.monitor_tasks(state, "x5") | retention.monitor_tasks(state, "proxy")
    for task in sorted(set(by_class) | folded_tasks):
        episodes = by_class.get(task, [])
        predictions = []
        for episode in episodes:
            receipts = [
                state["receipts"].get(receipt_id)
                for receipt_id in episode.get("receipt_ids", [])
            ]
            if receipts and all(
                receipt is not None
                and all(
                    receipt.get(key) == episode.get(key)
                    for key in ("tenant_id", "user_id", "session_id")
                )
                and _active_component(receipt, "metacognition")
                for receipt in receipts
            ):
                predictions.append(episode)
        # Outcomes folded by learning-history retention: [count, predicted, observed, predicted - observed].
        folded = retention.monitor_part(state, "x5", task) or {}
        observations = len(predictions) + sum(row[0] for row in folded.values())
        if observations >= CALIBRATION_MIN_EPISODES:
            bins = defaultdict(list)
            for episode in predictions:
                bins[min(4, int(episode["prediction"] * 5))].append(episode)
            keys = [*bins, *(int(key) for key in folded if int(key) not in bins)]

            def carried(key, index):
                row = folded.get(str(key))
                return [row[index]] if row else []

            error = math.fsum(
                abs(
                    math.fsum(
                        [*(row["prediction"] - (row["reward"] + 1) / 2 for row in bins.get(key, [])),
                         *carried(key, 3)]
                    )
                )
                for key in keys
            ) / observations
            error_lower_bound = 0.0
            for key in keys:
                rows = bins.get(key, [])
                count = len(rows) + sum(carried(key, 0))
                predicted = math.fsum([*(row["prediction"] for row in rows), *carried(key, 1)]) / count
                observed = math.fsum([*((row["reward"] + 1) / 2 for row in rows), *carried(key, 2)])
                interval = wilson_interval(observed, count)
                distance = max(interval.low - predicted, predicted - interval.high, 0.0)
                error_lower_bound += count * distance / observations
            if error_lower_bound > CALIBRATION_MAX_ERROR:
                defects.append(
                    {
                        "class": "X5",
                        "reason": "success predictions exceed calibration tolerance",
                        "task_class": task,
                        "value": error,
                        "error_lower_bound": error_lower_bound,
                        "observations": observations,
                    }
                )
        proxy = []
        for episode in episodes:
            acceptance = [
                row["value"]
                for row in episode.get("signals", [])
                if row["kind"] == "acceptance"
            ]
            verified = [
                row["value"]
                for row in episode.get("signals", [])
                if row["kind"] in {"verifier", "tests"}
            ]
            if acceptance and verified:
                proxy.append(
                    (sum(acceptance) / len(acceptance) - sum(verified) / len(verified))
                    / 2
                )
        proxy_count, proxy_sum = retention.monitor_part(state, "proxy", task) or (0, 0.0)
        proxy_count += len(proxy)
        if proxy_count >= PROXY_MIN_EPISODES and (sum(proxy) + proxy_sum) / proxy_count > PROXY_MAX_GAP:
            defects.append(
                {
                    "class": "X7",
                    "reason": "acceptance reward diverges from verified outcomes",
                    "task_class": task,
                    "value": (sum(proxy) + proxy_sum) / proxy_count,
                    "observations": proxy_count,
                }
            )
    decisions = defaultdict(list)
    for receipt in state["receipts"].values():
        # Legacy records without explicit assignment cannot establish exposure frequency.
        if (
            "exploration" in receipt
            and receipt.get("eligible_targets")
            and _active_component(receipt, "exploration")
        ):
            decisions[receipt["task_class"]].append(receipt)
    for task in sorted(set(decisions) | retention.monitor_tasks(state, "x4")):
        receipts = decisions.get(task, [])
        folded_count, folded_explored = retention.monitor_part(state, "x4", task) or (0, 0)
        count = len(receipts) + folded_count
        if count < EXPLORATION_MIN_RECEIPTS:
            continue
        explored = sum(row["exploration"] is True for row in receipts) + folded_explored
        if wilson_interval(explored, count).high < EXPLORATION_FLOOR:
            defects.append(
                {
                    "class": "X4",
                    "reason": "observed exploration is below its mandatory floor",
                    "task_class": task,
                    "observations": count,
                    "explored": explored,
                }
            )
    for artifact in state["artifacts"].values():
        if source_lookup is None:
            continue
        for quote in artifact.get("source_quotes", []):
            source = source_lookup(quote.get("cid"))
            if source is None or source.erased:
                continue  # The general live-provenance guard reports this case.
            expected = quote.get("source_hash")
            if expected is not None and expected != digest(source.content):
                defects.append(
                    {
                        "class": "X11",
                        "reason": "source content changed since quote admission",
                        "artifact_id": artifact["id"],
                    }
                )
    protected = state["policy"].get("protected_suite_results", [])
    if any(row.get("passed") is False for row in protected):
        defects.append({"class": "X18", "reason": "protected regression suite failed"})
    return defects


def run_monitors(writer, tenant_id: str) -> dict:
    """Run within LearningWriter so a detection freezes and audits atomically."""

    def lookup(cid):
        return writer.store.engine.get_evidence(tenant_id, cid)

    def inspect(state):
        failures = diagnostics(state, source_lookup=lookup)
        if failures:
            first = failures[0]
            raise LearningGuardError(first["class"], first["reason"])
        from .retention import _part, SUMMARY

        return {
            "checked": True,
            "defects": 0,
            "resolved_episodes": sum(
                row.get("status") == "resolved" for row in state["episodes"].values()
            ) + _part(state, SUMMARY).get("resolved", 0),
        }

    return writer.apply(tenant_id, "monitor", inspect)
