"""External signal allowlist. Assistant text and zero exits carry no reward."""

from __future__ import annotations

import hashlib
import math
import re
from copy import deepcopy
from collections import Counter

from .receipts import digest
from .utility import independent_event

VERIFIED_KINDS = frozenset({"verifier", "tests", "critic", "rating"})
OUTCOME_VERSION = 4

WEIGHTS = {
    "verifier": 1.0,
    "tests": 0.9,
    "exit_code": 0.4,
    "critic": 0.8,
    "correction": 0.7,
    "reask": 0.5,
    "acceptance": 0.3,
    "rating": 0.9,
}
FEEDBACK_PREFIX = r"(?:(?:no|actually|wait|sorry)(?:[,!.]\s*|\s+))?"
CORRECTIONS = (
    r"(?:wrong|incorrect)[.!]*$",
    FEEDBACK_PREFIX
    + r"(?:(?:that|this|it|your (?:answer|response|solution|code|result)) (?:is|was)|that's|it's|you're|you are) "
    + r"(?:(?:still|actually) )?(?:wrong|incorrect|mistaken|not (?:right|correct|what i (?:asked|meant)))(?![-\w])(?!\s+(?:to|of)\b)",
    FEEDBACK_PREFIX
    + r"(?:this|that|it)(?: still)? (?:doesn't|does not|didn't|did not) work\b",
    FEEDBACK_PREFIX + r"(?:this|that|it)(?: still)? failed\b",
    r"no[,!.]\s*(?:please )?(?:use|return|respond|format|do not|don't)\b",
    FEEDBACK_PREFIX
    + r"(?:please )?(?:use|return|respond with|format)\b[^\n]*\binstead\b",
    FEEDBACK_PREFIX
    + r"(?:please )?(?:correct|fix|revise) (?:it|that|your (?:answer|response|solution|code)|the (?:previous|last) (?:answer|response|solution|code))\b(?!\s*,?\s*(?:if|unless)\b)",
    r"(?:no[,!.]\s*|correction:\s*)i meant\b(?!\s+to\b)",
)
MID_TURN_CORRECTIONS = (
    r"(?:(?:[,;.]\s*|\s+)but\s+|(?:[.!]\s+))(?:(?:that|this|it|your (?:answer|response|solution|code|result)) (?:is|was)|that's|it's) "
    r"(?:(?:still|actually) )?(?:wrong|incorrect|mistaken|not (?:right|correct|what i (?:asked|meant)))(?![-\w])(?!\s+(?:to|of)\b)",
    r"(?:(?:[,;.]\s*|\s+)but\s+|(?:[.!]\s+))(?:this|that|it)(?: still)? (?:doesn't|does not|didn't|did not) work\b",
    r"(?:(?:[,;.]\s*|\s+)but\s+|(?:[.!]\s+))(?:this|that|it)(?: still)? failed\b",
)
REASKS = (
    r"(?:please )?try again(?:[.!]|$|,\s*(?:(?:that|this|it) )?(?:failed|didn't work|did not work)\b)",
    r"you (?:didn't|did not|haven't|have not) answer (?:my|the|that|previous) question\b",
)
ACCEPTANCE = r"^(?:thanks|thank you|great|perfect|awesome|looks good|that works|that worked|it worked|correct)[.!\s]*$"
ACCEPTANCE_PREFIX = (
    r"^(?:thanks|thank you|great|perfect|awesome|looks good|that works|that worked)"
    r"(?:\s+(?:a lot|so much))?"
    r"(?:[,!;.]\s+|\s*[-—]+\s*|\n+)"
    r"(?!but\b|however\b|except\b|though\b|actually\b|wait\b|still\b|not\b|no\b)"
)
# Ratification is a closed grammar: the whole reply adopts the previous proposal and adds nothing.
RATIFY_FILLER = r"(?:thanks|thank you|great|perfect|awesome|cool|alright|all right|then|please)"
RATIFY_ADOPT = (
    r"(?:yes|yeah|yep|yup|sure|ok|okay|agreed|approved|absolutely|definitely|lgtm|ship it|i agree|i approve"
    r"|(?:that |this )?sounds (?:good|great|right)|(?:that )?works for me"
    r"|(?:please )?(?:do it|do that|go ahead|proceed)"
    r"|(?:let's |let us |we'll |i'll )?(?:go with|use|do|take|pick|choose) "
    r"(?:that|this|it|that one|this one|your (?:suggestion|recommendation|plan|proposal|approach)))"
)


def signal(kind: str, value: float, evidence: str = "") -> dict:
    if kind not in WEIGHTS:
        raise ValueError("reward source is not allowlisted")
    if isinstance(value, bool):
        value = 1.0 if value else -1.0
    if (
        not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not -1 <= value <= 1
    ):
        raise ValueError("signal value must be finite and within [-1, 1]")
    return {
        "kind": kind,
        "value": float(value),
        "weight": WEIGHTS[kind],
        "evidence": str(evidence),
    }


def tool_signals(events: list[dict]) -> list[dict]:
    result = []
    for event in events:
        if not independent_event(event):
            continue
        before = len(result)
        counts = None
        if "passed" in event and "failed" in event:
            passed, failed = event["passed"], event["failed"]
            # Third-party payloads reuse these keys for flags or lists; only real counts grade.
            if type(passed) is int and type(failed) is int and min(passed, failed) >= 0:
                counts = (passed, failed)
        # A partially passing suite is a failed check. Keep progress as a
        # metric, never as a positive correctness label. Counts also prevent
        # an inconsistent positive envelope from masking an observed failure.
        if counts and sum(counts) and (counts[1] or "verdict" not in event):
            passed, failed = counts
            item = signal("tests", -1 if failed else 1, event.get("evidence", ""))
            item.update(passed=passed, failed=failed,
                        pass_fraction=passed / (passed + failed),
                        progress=(passed - failed) / (passed + failed))
            result.append(item)
        elif "verdict" in event or (
            event.get("name") == "benchmark_verifier"
            and isinstance(event.get("success"), bool)
        ):
            verdict = event.get("verdict", event.get("success"))
            if verdict is True or verdict in ("pass", "passed", "success"):
                result.append(signal("verifier", 1, event.get("evidence", "")))
            elif verdict is False or verdict in ("fail", "failed", "failure"):
                result.append(signal("verifier", -1, event.get("evidence", "")))
        elif (type(event.get("exit_code")) is int and event["exit_code"] != 0
              and event.get("outcome_scope") == "task" and event.get("final") is True):
            result.append(signal("exit_code", -1, event.get("evidence", "")))
        elif isinstance(event.get("claim"), dict):
            from mnemosyne.learning import LocalCritic

            claim = event["claim"]
            if claim.get("category", "fact") in {"fact", "math", "code"}:
                try:
                    verdict = LocalCritic().verify(claim)
                    result.append(
                        signal("critic", 1 if verdict.verified else -1, verdict.detail)
                    )
                except (TypeError, ValueError, OverflowError):
                    result.append(
                        signal("critic", -1, "invalid externally supplied claim")
                    )
        if len(result) == before:
            continue
        item = result[-1]
        check = event.get("check_id")
        if not check and event.get("command") is not None:
            check = "command-" + digest([event.get("command"), event.get("cwd")])
        if isinstance(check, str) and check:
            item["check_id"] = check
        targets = event.get("target_ids", [])
        if isinstance(targets, list) and all(isinstance(target, str) and target for target in targets):
            if targets:
                item["target_ids"] = sorted(set(targets))
        if event.get("outcome_scope") == "task" and event.get("final") is True:
            item.update(outcome_scope="task", final=True)
        elif event.get("outcome_scope") == "diagnostic":
            item["outcome_scope"] = "diagnostic"
        call_id = event.get("call_id", event.get("source_call_id"))
        if isinstance(call_id, str):
            item["call_id"] = call_id
        checked = event.get("checked_call_ids")
        if isinstance(checked, list) and checked and all(isinstance(value, str) and value for value in checked):
            item["checked_call_ids"] = list(checked)
        tested = event.get("tested_steps")
        if isinstance(tested, list) and tested and all(isinstance(value, str) and value for value in tested):
            item["tested_steps"] = list(tested)
    return _current_checks(result)


def _current_checks(signals: list[dict]) -> list[dict]:
    """A retry replaces its own check; independent failed checks remain evidence."""
    if not isinstance(signals, list):
        signals = list(signals)
    seen, current = set(), []
    for item in reversed(signals):
        if check := item.get("check_id"):
            key = check, tuple(item.get("target_ids", ()))
            if key in seen:
                continue
            seen.add(key)
        current.append(item)
    current.reverse()
    return current


def _feedback_text(normalized: str) -> str:
    # Fenced blocks, blockquotes and quoted strings are data, not feedback about
    # the prior response. Boundaries preserve apostrophes in contractions.
    unquoted = re.sub(r"```.*?```", "", normalized, flags=re.S)
    unquoted = "\n".join(
        line for line in unquoted.splitlines() if not line.lstrip().startswith(">")
    )
    return re.sub(
        r""""[^"\n]*"|“[^”\n]*”|(?<!\w)'[^'\n]*'(?!\w)""", "", unquoted
    ).strip()


def ratification(text: str) -> bool:
    """A short reply that only adopts the previous proposal ("Yes, let's go with that.").

    Gratitude alone, questions, contrast and corrections never ratify; neither does
    a reply that adds its own content, since that content is the user's, not the proposal's.
    """
    normalized = text.strip().lower().replace("’", "'")
    feedback = _feedback_text(normalized)
    # Quoted or fenced text is content the user added ('Yes: "use MySQL"', '> option B\nyes').
    if feedback.split() != normalized.split():
        return False
    if not feedback or "?" in feedback or len(feedback.split()) > 12:
        return False
    if any(re.match(pattern, feedback) for pattern in CORRECTIONS) or any(
        re.search(pattern, feedback) for pattern in MID_TURN_CORRECTIONS
    ):
        return False
    phrase = rf"(?:{RATIFY_FILLER}|{RATIFY_ADOPT})"
    return bool(
        re.fullmatch(rf"(?:{phrase}(?:\s*[,.!;:]+\s*|\s*[-—]+\s*|\s+|$))+", feedback)
        and re.search(rf"(?:^|[\s,.!;:—-]){RATIFY_ADOPT}(?![\w'])", feedback)
    )


def user_signals(text: str, previous_text: str = "") -> list[dict]:
    normalized = text.strip().lower().replace("’", "'")
    feedback = _feedback_text(normalized)
    if any(re.match(pattern, feedback) for pattern in CORRECTIONS) or any(
        re.search(pattern, feedback) for pattern in MID_TURN_CORRECTIONS
    ):
        return [signal("correction", -1, text)]
    if re.fullmatch(ACCEPTANCE, normalized) or re.match(ACCEPTANCE_PREFIX, feedback):
        return [signal("acceptance", 0.6, text)]
    if previous_text and any(re.match(pattern, feedback) for pattern in REASKS):
        return [signal("reask", -0.6, text)]
    return []


def reward(signals: list[dict], *, include_diagnostics: bool = False) -> float | None:
    if not signals:
        return None
    signals = _current_checks(signals)
    if not include_diagnostics:
        signals = [item for item in signals if item.get("outcome_scope") != "diagnostic"]
    final = [item for item in signals if item.get("outcome_scope") == "task" and item.get("final")]
    if final:
        # Only an explicit external final verdict can supersede attempted checks.
        # Later human feedback still contributes independently.
        signals = [final[-1], *[item for item in signals if item is not final[-1]
                              and item["kind"] in {"correction", "acceptance", "reask", "rating"}]]
    failures = [item["value"] for item in signals
                if item["kind"] in {"tests", "verifier", "critic"} and item["value"] < 0]
    if failures:
        # Independent unresolved failures cannot be outvoted by unrelated
        # passing checks. A retry of the same check was already reconciled.
        return min(failures)
    total = math.fsum(item["weight"] for item in signals)
    return (
        math.fsum(item["value"] * item["weight"] for item in signals) / total
        if total >= 0.3
        else None
    )


def receipt_target(item: dict, artifacts: dict) -> dict | None:
    """Resolve the frozen receipt identity, including non-artifact recall items."""
    if item["kind"] == "item":
        return {"id": item["item_id"], "kind": "item", "revision": item["revision"]}
    artifact = artifacts.get(item["item_id"])
    return artifact if artifact and artifact.get("revision") == item["revision"] else None


def verified_target_outcome(artifact: dict, episode: dict) -> float | None:
    """Separate observed task benefit from verification of a particular memory."""
    verified = [item for item in episode.get("signals", []) if item["kind"] in VERIFIED_KINDS]
    targeted = [item for item in verified if artifact["id"] in item.get("target_ids", [])]
    if targeted:
        return reward(targeted, include_diagnostics=True)
    if artifact.get("strategy_contract", {}).get("kind") == "observed_conditional_roles":
        from .strategy_roles import abstract_score
        score = abstract_score(artifact, episode)
        return None if score is None else 2 * score - 1
    if artifact.get("content_kind", artifact.get("kind")) in {"lesson", "item"}:
        return None
    general = [item for item in verified if not item.get("target_ids")]
    if not general:
        return None
    from .candidates import (
        EXCLUDED_SOURCES, action_occurrence, expected_steps, compatible_observed_steps,
        observed_action, sequence_occurrence,
    )
    steps = artifact.get("steps", [])
    occurrence = action_occurrence(artifact, episode)
    if occurrence is None:
        return None
    observed = compatible_observed_steps(steps, episode)
    if len(steps) == len(observed):
        # Corrective steps describe what should have run, not what did run.
        # They can grade a whole executed procedure, but cannot assign either
        # credit or blame to an ignored memory or an unchecked embedded routine.
        expected = expected_steps(episode)
        if expected and not any(
            len(steps) == len(sequence)
            and sequence_occurrence(steps, sequence) is not None
            for sequence in expected
        ):
            return -1.0
        return reward(general)

    # An embedded routine needs a checker associated with its actual calls.
    # Proximity to an unrelated successful test run is not verification.
    observed_events = episode.get("tool_events", [])
    if episode.get("event_parser_version", 0) >= 2:
        from mnemosyne.hosts.codex import reparse_retained_events
        observed_events = reparse_retained_events(observed_events)
    events = [event for event in observed_events
              if event.get("source") not in EXCLUDED_SOURCES]
    outcomes = []
    prior = []
    for event in events:
        checks = [item for item in tool_signals([event])
                  if item in general and item["kind"] in {"tests", "verifier"}]
        if checks:
            checked = checks[0].get("checked_call_ids", [])
            ids = [row.get("call_id", row.get("source_call_id")) for row in prior]
            if (checked and len(checked) == len(set(checked))
                    and all(ids.count(key) == 1 for key in checked)):
                selected = [row for row, key in zip(prior, ids, strict=True) if key in checked]
                if action_occurrence(artifact, {"tool_events": selected}) is not None:
                    outcomes.extend(checks)
            elif checks[0].get("tested_steps"):
                tested = checks[0]["tested_steps"]
                actual = compatible_observed_steps(steps, {"tool_events": prior})
                if (sequence_occurrence(tested, actual) is not None
                        and sequence_occurrence(steps, tested,
                                                contiguous=artifact.get("kind") == "chunk") is not None):
                    outcomes.extend(checks)
        if event.get("name") != "benchmark_verifier" and observed_action(event) is not None:
            prior.append(event)
    # A checker may be part of the operation itself (for example a test runner).
    operation_checks = [
        [item for item in tool_signals([prior[index]]) if item in general
         and item["kind"] in {"tests", "verifier"}]
        for index in occurrence
    ]
    if all(operation_checks):
        outcomes.extend(item for checked in operation_checks for item in checked)
    return reward(outcomes)


def _repaired_signals(episode: dict, events: list[dict]) -> list[dict]:
    """Recompute automatic signals from retained events; keep manual feedback."""
    automatic = Counter()
    def core(item):
        return item["kind"], item["value"], item["weight"], item.get("evidence", "")
    for event in episode.get("tool_events", []):
        legacy = event
        if episode.get("outcome_version", 1) < 2 and type(legacy.get("exit_code")) is int and legacy["exit_code"] != 0:
            legacy = dict(event, outcome_scope="task", final=True)
        for item in tool_signals([legacy]):
            automatic[core(item)] += 1
            if (episode.get("outcome_version", 1) < 3 and item["kind"] == "tests"
                    and "passed" in legacy and "failed" in legacy
                    and legacy["passed"] + legacy["failed"]):
                verdict = legacy.get("verdict", legacy.get("success") if legacy.get("name") == "benchmark_verifier" else None)
                if verdict in (True, "pass", "passed", "success", False, "fail", "failed", "failure"):
                    old = signal("verifier", 1 if verdict in (True, "pass", "passed", "success") else -1,
                                 legacy.get("evidence", ""))
                else:
                    old = {**item, "value": (legacy["passed"] - legacy["failed"]) /
                           (legacy["passed"] + legacy["failed"])}
                if core(old) != core(item):
                    automatic[core(old)] += 1
    manual = []
    for item in episode.get("signals", []):
        key = core(item)
        if automatic[key]:
            automatic[key] -= 1
        else:
            manual.append(deepcopy(item))
    return [*tool_signals(events), *manual]


def current_signals(episode: dict) -> list[dict]:
    """Signals for an unresolved episode whose stored values predate a scoring fix."""
    from mnemosyne.hosts.codex import reparse_retained_events
    return _repaired_signals(episode, reparse_retained_events(episode.get("tool_events", [])))


_OUTPUT_FIELDS = ("output", "stdout", "stderr", "aggregated_output")


def _raw_tool_output(event: dict) -> str | None:
    for key in _OUTPUT_FIELDS:
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _tool_source_content(event: dict) -> str:
    """One canonical representation for capture and source-bound recovery."""
    from .candidates import observed_action
    content = str(event.get("output") or event.get("evidence") or _raw_tool_output(event) or "")
    action = observed_action(event)
    if action and action != event.get("name"):
        content = action + ("\n" + content if content else "")
    for field in ("expected_steps", "corrective_steps", "tested_steps"):
        steps = event.get(field)
        if isinstance(steps, list) and all(isinstance(step, str) for step in steps):
            content += "\n" + "\n".join(steps)
    return content


def _compact_tool_observation(event: dict, source_content: str) -> dict:
    """Reference only exact duplicates. An independent stderr is still evidence."""
    raw = _raw_tool_output(event)
    start = source_content.find(raw) if raw else -1
    if start < 0:
        return deepcopy(event)
    compact = {k: deepcopy(v) for k, v in event.items() if k not in _OUTPUT_FIELDS or v != raw}
    compact["output_span"] = [start, start + len(raw)]
    return compact


def _compact_episode_tool_event(event: dict, source_cid: str | None) -> dict:
    """Keep short traces directly usable and larger ones recoverable by digest."""
    raw = _raw_tool_output(event)
    compact = deepcopy(event)
    if source_cid:
        compact["source_cid"] = source_cid
    if raw:
        compact["output_sha256"] = hashlib.sha256(raw.encode()).hexdigest()
        compact["excerpt_512"] = raw[:512]
        for key in _OUTPUT_FIELDS:
            if event.get(key) == raw and (len(raw) > 512 or key != "output" and event.get("output") == raw):
                compact.pop(key)
    return compact


def same_tool_event(retained: dict, incoming: dict) -> bool:
    """Compare a retained (possibly compacted) tool event against an incoming call."""
    if retained == incoming:
        return True
    if not isinstance(retained, dict) or not isinstance(incoming, dict):
        return False
    if any(k in incoming and incoming[k] != retained.get(k) for k in ("source_cid", "output_sha256", "excerpt_512")):
        return False
    # Recreate the stored form from the actual streams, including independent
    # diagnostics. A late writer's supplied checksum is not proof of equality.
    return retained == _compact_episode_tool_event(incoming, retained.get("source_cid"))


def retained_output(text: str, metadata: dict | None) -> str:
    """Resolve both pre-compaction duplicates and exact character spans."""
    obs = metadata.get("tool_observation") if isinstance(metadata, dict) else None
    if isinstance(obs, dict):
        span = obs.get("output_span")
        if (isinstance(span, (list, tuple)) and len(span) == 2 and all(type(x) is int for x in span)
                and 0 <= span[0] < span[1] <= len(text)):
            return text[slice(*span)]
        if (raw := _raw_tool_output(obs)) and raw in text:
            return raw
    return text


def _retained_reader(episode, source_lookup):
    """Load original output only through a live, owned and digest-matched source."""
    if source_lookup is None:
        return None
    cids = set(episode.get("source_cids", ()))

    def read(event):
        cid = event.get("source_cid")
        if isinstance(cid, str) and cid in cids:
            source = source_lookup(cid)
            if (source is not None and not source.erased and source.retired_at is None
                    and source.actor == "tool" and source.source_type == "learning_tool_result"
                    and source.cid == cid and isinstance(source.content, str)
                    and all(getattr(source, key) == episode.get(key) for key in ("tenant_id", "user_id", "session_id"))):
                text = retained_output(source.content, source.metadata)
                if hashlib.sha256(text.encode()).hexdigest() == event["output_sha256"]:
                    return text
        return None

    return read


def _append_host_evidence(episode: dict, amendment_cids: list[str], source_lookup, receipts: dict) -> dict:
    """Accept only retained, append-only observations owned by this exact episode."""
    import json

    from mnemosyne.project_observations import tool_source_trust_tier

    def _tool_tier(event):
        return tool_source_trust_tier(event, event.get("cwd") if isinstance(event, dict) else None)

    if source_lookup is None or episode.get("status") not in {"open", "resolved", "unknown"}:
        raise ValueError("late evidence requires a live owned episode and source lookup")
    updated = episode.copy()
    updated["tool_events"] = list(episode.get("tool_events", []))
    retained = list(episode.get("late_event_source_cids", []))
    seen = set(retained)
    known = {event.get("call_id"): event for event in episode.get("tool_events", [])
             if event.get("call_id")}
    timestamps = []
    for cid in amendment_cids:
        if cid in seen:
            continue
        source = source_lookup(cid)
        if (source is None or source.erased or source.retired_at is not None
                or source.actor != "tool" or source.source_type != "learning_host_amendment"
                or source.trust_tier != _tool_tier(source.metadata.get("tool_observation"))
                or source.tenant_id != episode["tenant_id"]
                or source.user_id != episode["user_id"] or source.session_id != episode["session_id"]
                or source.metadata.get("source_episode_id") != episode["id"]):
            raise ValueError("late tool evidence does not belong to this live episode")
        event = source.metadata.get("tool_observation")
        if (not isinstance(event, dict) or event.get("source") != "tool"
                or not isinstance(event.get("call_id"), str) or not event["call_id"]
                or event.get("tool_use_id", event["call_id"]) != event["call_id"]
                or source.content != json.dumps(event, ensure_ascii=False, sort_keys=True)):
            raise ValueError("late evidence must retain the exact external call observation")
        previous = known.get(event["call_id"])
        if previous is not None:
            if not same_tool_event(previous, event):
                raise ValueError("late evidence cannot replace a retained call")
            continue
        updated["tool_events"].append(deepcopy(event))
        known[event["call_id"]] = event
        seen.add(cid)
        retained.append(cid)
        timestamps.append(source.created_at.isoformat())
    updated["source_cids"] = sorted(set(episode.get("source_cids", [])) | set(retained))
    if retained:
        updated["late_event_source_cids"] = retained
    if timestamps and not updated.get("resolved_at"):
        updated["resolved_at"] = max(timestamps)
        updated["resolved_turn_index"] = max([episode["turn_index"], *[
            row.get("turn_index", 0) for row in receipts.values()
            if row.get("user_id") == episode["user_id"] and row.get("session_id") == episode["session_id"]
        ]]) + 1
    return updated


def reprocessed_episode(episode: dict, artifacts: dict, receipts: dict, *,
                        amendment_cids: list[str] | None = None, source_lookup=None, share_history=False) -> dict:
    """Recompute derived outcome fields from retained observations, never from prose.

    This explicit maintenance path preserves manual feedback and all original
    source/receipt identities. LearningWriter retains the original row in its
    encrypted audit. Erased and imported histories are never reconstructed.
    """
    # The writer and guard own immutable snapshots. Everyone else receives
    # an independent copy, even when no scoring or parsing change is due.
    if not share_history:
        episode = deepcopy(episode)
    amended = bool(amendment_cids)
    current = episode.get("outcome_version", 1) >= OUTCOME_VERSION
    if not amended and (episode.get("status") not in {"resolved", "unknown"}
                        or current and episode.get("event_parser_version", 0) >= 2):
        return episode
    from mnemosyne.hosts.codex import reparse_retained_events
    updated = _append_host_evidence(episode, amendment_cids, source_lookup, receipts) if amended else episode.copy()
    retained = updated.get("tool_events", [])
    events = reparse_retained_events(retained, load_output=_retained_reader(updated, source_lookup))
    if not amended and current and events == retained:
        return updated
    updated["signals"] = _repaired_signals(episode, events)
    updated["outcome_version"] = OUTCOME_VERSION
    updated["event_parser_version"] = 2
    value = reward(updated["signals"])
    updated.update(reward=value, rpe=None if value is None else value - (2 * episode["prediction"] - 1),
                   status=("open" if episode.get("status") == "open" else "unknown") if value is None else "resolved",
                   target_outcomes={})
    # Exact-target diagnostics remain evidence even when the task is ungraded.
    # Rebuild them independently, without manufacturing a task reward or credit.
    for rid in episode.get("receipt_ids", []):
        for item in receipts[rid]["items"]:
            artifact = receipt_target(item, artifacts)
            if not artifact:
                continue
            target = verified_target_outcome(artifact, updated)
            if target is not None:
                updated["target_outcomes"][artifact["id"]] = {
                    "value": target, "rpe": target - (2 * episode["prediction"] - 1),
                }
    return updated
