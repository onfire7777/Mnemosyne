"""Opt-in retention of terminal learning history, folded into persistent aggregates.

Terminal episodes and their decision receipts otherwise grow without bound.
Retention drops those older than a cutoff only after folding everything the
runtime still derives from them into ledgers kept in learning policy records:
X16/X7 outcome ceilings, the stats a guarded rebuild would replay, the
calibration bins and monitor counts, consolidation cadence, task classes that
pool or borrow evidence, session turn numbering, observation idempotency and
the cids native episodes own. The ledgers hold counts, digests and identifiers,
never turn text. Erasure scrubs the identifiers it would have scrubbed from the
dropped episodes; folded numbers carry no content to scrub.

History that is only reachable by re-reading raw episodes (lesson, strategy and
split mining, paraphrase task matching, revalidation tests) sees retained
episodes only: that raw history is what retention removes. Episodes any live
record cites, that a guard or a pending pass still needs, or that the newest
sessions of a workspace hold, are kept.
"""

from __future__ import annotations

import copy
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from .receipts import digest

SUMMARY = "retention"
BOUNDS = "retention_bounds"
CHECKPOINT = "retention_checkpoint"
CLASSES = "retention_classes"
SESSIONS = "retention_sessions"
USERS = "retention_users"
MONITOR = "retention_monitor"
OWNED = "retention_owned"
BREAKER = "retention_breaker"
EXAMPLES = "retention_examples"
# Folded stats rows by the digest of each cid whose erasure removes them.
TARGETS = "retention_targets"
# Each folded episode's content-free share of the counters, by episode id, with the digests of the
# cids whose erasure retracts it; a retracted episode keeps only RETRACTED.
CONTRIBUTIONS = "retention_contributions"
RETRACTED = {"retracted": 1}
LEDGER_KEYS = (SUMMARY, BOUNDS, CHECKPOINT, CLASSES, SESSIONS, USERS, MONITOR, OWNED, BREAKER, EXAMPLES, TARGETS,
               CONTRIBUTIONS)
# Ledgers an erasure may change only by retracting recorded contributions.
RETRACTABLE = (CONTRIBUTIONS, SUMMARY, CLASSES, MONITOR, EXAMPLES, USERS)
# Stats rows whose only contributors were folded carry their task class here.
TAG = "retained_class"
DROPPABLE = frozenset({"resolved", "unknown"})
DEFAULT_DAYS = 90
SESSION_TAIL = 128  # consolidation reads 2 * _SESSION_DIGEST_MAX_SOURCES episode cids per session
BREAKER_WINDOW = 40
NEWEST_SESSIONS_KEPT = 2  # last_session_handoff skips the caller's own session
RUN_HISTORY = 10
# Policy records that index every episode by id without citing it as evidence.
_UNREFERENCING_POLICY = frozenset({
    "replayed", "turns", "audit_keys", "audit_key_slots", "policy_outcomes", "policy_replay_pairs",
    "host_feedback_done", "host_consolidation", "calibration_bins", *LEDGER_KEYS,
})
# Tool events that pending reviews, experiments, revalidation or policy replay still read.
_PENDING_EVENT_KEYS = ("hypothesis_id", "experiment_environment", "revalidation_request_id", "policy_replay")


def _part(state: dict, name: str) -> dict:
    # Pure helpers are also handed partial ledgers without a policy collection.
    return (state.get("policy") or {}).get(name) or {}


def _key(prefix: str, value) -> str:
    # Prefixed so an identifier can never collide with a guarded policy field name.
    return prefix + ":" + str(value)


# ---------------------------------------------------------------- readers


def receipt_count(state: dict) -> int:
    return _part(state, SUMMARY).get("receipts", 0)


def class_counts(state: dict) -> dict[str, int]:
    """Folded episodes per task class, every status."""
    return {key[2:]: row[0] for key, row in _part(state, CLASSES).items()}


def resolved_classes(state: dict) -> set[str]:
    return {key[2:] for key, row in _part(state, CLASSES).items() if row[1]}


def folded_bounds(state: dict) -> tuple[dict, dict]:
    outcome, verified = {}, {}
    for key, row in _part(state, BOUNDS).items():
        outcome[key] = (row[0], row[1], row[2])
        if row[3]:
            verified[key] = (row[3], row[4])
    return outcome, verified


def session_record(state: dict, session_id) -> dict:
    return _part(state, SESSIONS).get(_key("s", session_id)) or {}


def session_turns(state: dict, session_id) -> int:
    return session_record(state, session_id).get("turns", 0)


def session_users(state: dict, session_id) -> list[str]:
    return sorted(session_record(state, session_id).get("users", {}))


def folded_episode(state: dict, session_id, episode_id) -> bool:
    return episode_id in session_record(state, session_id).get("ids", [])


def retracted_episode(state: dict, episode_id) -> bool | None:
    """Whether an erasure retracted this folded episode, as an erased episode would have been;
    None when it was folded before per-episode shares were recorded."""
    share = _part(state, CONTRIBUTIONS).get(_key("e", episode_id))
    return None if share is None else share == RETRACTED


def session_tail(state: dict, user_id, session_id) -> list[str]:
    groups = session_record(state, session_id).get("users", {}).get(str(user_id), [])
    return [cid for group in groups for cid in group]


def user_record(state: dict, user_id) -> dict:
    return _part(state, USERS).get(_key("u", user_id)) or {}


def owns_cid(state: dict, cid) -> bool:
    owned = _part(state, OWNED)
    return bool(owned) and _cid_digest(cid) in owned


def calibration_bins(state: dict) -> dict:
    return _part(state, SUMMARY).get("calibration", {})


def monitor_part(state: dict, kind: str, task: str):
    return _part(state, MONITOR).get(kind + ":" + task)


def monitor_tasks(state: dict, kind: str) -> set[str]:
    prefix = kind + ":"
    return {key[len(prefix):] for key in _part(state, MONITOR) if key.startswith(prefix)}


def breaker_outcomes(state: dict, task: str, user_id, installed=(), verified_policy=None) -> list[bool]:
    """Folded outcomes the regression breaker would still count, oldest first.

    An entry is ``[success]`` when the outcome always participates (no receipt, or
    applied route weights), else ``[success, applied_variant, served_artifact_ids]``,
    which participates while one of those artifacts is installed or the variant verified.
    """
    return [bool(entry[0]) for entry in _part(state, BREAKER).get(digest([task, user_id]), [])
            if len(entry) == 1 or (entry[1] and verified_policy) or any(key in installed for key in entry[2])]


def _breaker_entry(state: dict, episode: dict) -> list | None:
    owned = [state["receipts"][key] for key in episode.get("receipt_ids", []) if key in state["receipts"]]
    success = episode["reward"] > 0
    if not owned or any((receipt.get("effective_policy") or {}).get("applied_route_weights") for receipt in owned):
        return [success]
    variant = any(bool((receipt.get("effective_policy") or {}).get("applied_policy_variant")) for receipt in owned)
    served = sorted({item["item_id"] for receipt in owned for item in receipt.get("items", [])
                     if _installable(state, item["item_id"])})
    return [success, variant, served] if variant or served else None


_TERMINAL_ARTIFACT_STATES = frozenset({"retired", "archived", "rejected"})


def _installable(state: dict, key) -> bool:
    # Terminal revisions stay terminal, so only live artifacts can ever be installed again.
    artifact = state["artifacts"].get(key)
    return (artifact is not None and not artifact.get("erased")
            and artifact.get("state") not in _TERMINAL_ARTIFACT_STATES)


def _prune_breaker(state: dict, entries: list) -> list:
    """Keep the entries that can still reach the breaker's window: drop one once
    BREAKER_WINDOW later entries participate whenever it would."""
    kept: list = []
    for entry in reversed(entries):
        if len(entry) > 1:
            entry = [entry[0], entry[1], [key for key in entry[2] if _installable(state, key)]]
            if not entry[1] and not entry[2]:
                continue
        covering = sum(len(later) == 1 or (len(entry) > 1 and (later[1] or not entry[1])
                                           and set(entry[2]) <= set(later[2]))
                       for later in kept)
        if covering < BREAKER_WINDOW:
            kept.append(entry)
    return kept[::-1]


def calibration_examples(state: dict) -> list[dict]:
    rows = []
    for key, count in sorted(_part(state, EXAMPLES).items()):
        _, confidence, correct = key.split(":")
        rows.extend({"confidence": float(confidence), "correct": correct == "1"} for _ in range(count))
    return rows


def application_evidence(episode, artifacts):
    """Count the same applications and verified targets before and after folding."""
    applied = set()
    for key in ("cited_cids", "used_lessons", "used_skills"):
        applied.update(episode.get(key) or ())
    for event in episode.get("tool_events") or ():
        if not isinstance(event, dict) or event.get("source") != "tool":
            continue
        for target in event.get("target_ids") or ():
            if artifacts.get(target, {}).get("kind") in {"procedure", "skill", "chunk"}:
                applied.add(target)
    return bool(applied), not applied.isdisjoint(episode.get("target_outcomes") or {})


def progress(state: dict) -> dict:
    return _part(state, SUMMARY).get("progress", {})


def summary(state: dict) -> dict | None:
    """Lean description of folded history; None when retention never ran."""
    row = _part(state, SUMMARY)
    if not row:
        return None
    return {
        "folded_episodes": row.get("episodes", 0),
        "folded_receipts": row.get("receipts", 0),
        "folded_resolved": row.get("resolved", 0),
        "folded_sessions": len(_part(state, SESSIONS)),
        "folded_classes": len(_part(state, CLASSES)),
        "last_run_at": row.get("last_run_at"),
        "runs": copy.deepcopy(row.get("runs", [])),
    }


def _cid_digest(cid) -> str:
    return digest(["owned_cid", str(cid)])[:32]


# ------------------------------------------------- stats rebuild support


def normalized(row: dict) -> dict:
    """A stats row as a from-scratch rebuild would leave it, before credit is re-applied."""
    value = copy.deepcopy(dict(row))
    if "utility" in value:
        value["utility"] = 1.0
    if "importance" in value:
        value["importance"] = 0.0
    return value


def _untagged(row: dict | None) -> dict | None:
    return None if row is None else {key: value for key, value in row.items() if key != TAG}


def rebuild_base(state: dict, stats: dict, classes=None) -> dict:
    """Rows that folded history contributes to a rebuild, keyed like ``stats``.

    Each class's folded episodes precede its retained ones, so a rebuild that
    starts from these rows and replays retained episodes in order is exact.
    """
    checkpoint = _part(state, CHECKPOINT)
    base = {}
    if not checkpoint and not _part(state, CLASSES):
        return base
    for key, row in stats.items():
        task = row.get(TAG)
        if task is not None and key not in checkpoint and (classes is None or task in classes):
            base[key] = normalized(row)
    for key, row in checkpoint.items():
        if classes is None or row.get(TAG) in classes:
            base[key] = copy.deepcopy(dict(row))
    return base


def preserve_folded(state: dict, episode: dict) -> None:
    """Record a folded row's rebuild base before a retained outcome first changes it."""
    task = episode["task_class"]
    if _key("c", task) not in _part(state, CLASSES):
        return
    for key in episode_stat_keys(state, episode):
        if key in _part(state, CHECKPOINT):
            continue
        row = state["stats"].get(key)
        if row is not None and row.get(TAG) == task:
            state["policy"].setdefault(CHECKPOINT, {})[key] = normalized(row)


def episode_stat_keys(state: dict, episode: dict) -> list[str]:
    from .runtime import stat_key

    task = episode["task_class"]
    keys = [stat_key("class", task, 1, task)]
    for receipt_id in episode.get("receipt_ids", []):
        receipt = state["receipts"].get(receipt_id, {})
        for item in [*receipt.get("items", []), *receipt.get("eligible_targets", receipt.get("items", []))]:
            keys.append(stat_key(item["kind"], item["item_id"], item["revision"], task))
    return list(dict.fromkeys(keys))


# ------------------------------------------------------- erasure scrub


def _retracting_cids(episode: dict, receipts: dict) -> list[str]:
    """Digests of the cids whose erasure retracts ``episode``, mirroring the runtime's erase."""
    cids = set(map(str, episode.get("source_cids") or []))
    for receipt_id in episode.get("receipt_ids", []):
        receipt = receipts.get(receipt_id) or {}
        cids.update(map(str, receipt.get("source_cids") or []))
        sources = receipt.get("item_sources", {})
        eligible = {str(item["item_id"]) for item in receipt.get("eligible_targets", receipt.get("items", []))}
        used = {str(value) for item in receipt.get("items", [])
                for value in [item["item_id"], *sources.get(item["item_id"], [])]}
        cids.update(eligible & used)  # erase retracts a turn only through an eligible item it served
    return sorted({_cid_digest(cid) for cid in cids})


def _minus(table: dict, key: str, values, *, drop: bool = True) -> None:
    row = table.get(key)
    if row is None:
        return
    row = [left - right for left, right in zip(row, values)]
    if drop and row[0] <= 0:
        table.pop(key)
    else:
        table[key] = row


def retract(policy: dict, entries) -> None:
    """Take folded episodes' recorded shares back out of the counters, in the given order.

    Erasing an episode before folding drops it from resolved classes, calibration,
    monitors, cadence and progress; this does the same for one already folded.
    Class episode counts keep it, as they keep erased episodes.
    """
    summary = policy.get(SUMMARY)
    for key, part in entries:
        if summary is not None and part.get("captured"):
            summary["progress"] = {name: value - part.get(name, 0)
                                   for name, value in summary.get("progress", {}).items()}
            summary["resolved"] = summary.get("resolved", 0) - part.get("resolved", 0)
            bins = summary.get("calibration", {})
            if "calibration" in part and (row := bins.get(part["calibration"][0])) is not None:
                if row["n"] <= 1:
                    bins.pop(part["calibration"][0])
                else:
                    bins[part["calibration"][0]] = {"n": row["n"] - 1,
                                                    "successes": row["successes"] - part["calibration"][1]}
        if not part.get("resolved"):
            continue
        if CLASSES in policy:
            _minus(policy[CLASSES], part["task"], (0, 1), drop=False)
        monitor = policy.get(MONITOR)
        for task, name, prediction, probability, gap in part.get("x5", []) if monitor is not None else []:
            if (bins := monitor.get("x5:" + task)) is not None:
                _minus(bins, name, (1, prediction, probability, gap))
                if not bins:
                    monitor.pop("x5:" + task)
        for task, gap in part.get("proxy", []) if monitor is not None else []:
            _minus(monitor, "proxy:" + task, (1, gap))
        if monitor is not None and not monitor:
            policy.pop(MONITOR)
        examples = policy.get(EXAMPLES)
        if examples is not None and part.get("example") in examples:
            label = part["example"]
            if examples[label] <= 1:
                examples.pop(label)
            else:
                examples[label] = examples[label] - 1
            if not examples:
                policy.pop(EXAMPLES)
        users = policy.get(USERS)
        if users is not None and (user := users.get(part["user"])) is not None:
            users[part["user"]] = {**user, "resolved": user.get("resolved", 0) - 1,
                                   "failures": [value for value in user.get("failures", []) if value != key[2:]]}


def scrub(state: dict, cid: str) -> list[str]:
    """Drop the folded identifiers and item rows an erasure of ``cid`` reaches.

    Erasure rebuilds stats without the erased item, so its folded rows go too:
    cids are content addresses, and a kept row would return with a re-capture.
    Folded episodes the erasure reaches are retracted from the class, calibration,
    monitor, cadence and progress counters. Returns the retracted episode ids.
    """
    contributions = state["policy"].get(CONTRIBUTIONS)
    reached = sorted(key for key, part in (contributions or {}).items()
                     if _cid_digest(cid) in part.get("cids", ()))
    retract(state["policy"], [(key, contributions[key]) for key in reached])
    for key in reached:
        contributions[key] = dict(RETRACTED)
    targets = state["policy"].get(TARGETS)
    for key in (targets.pop(_cid_digest(cid), None) or []) if targets else []:
        state["stats"].pop(key, None)
        for name in (CHECKPOINT, BOUNDS):
            if key in (state["policy"].get(name) or {}):
                state["policy"][name].pop(key)
    owned = state["policy"].get(OWNED)
    if owned and _cid_digest(cid) in owned:
        owned.pop(_cid_digest(cid))
    sessions = state["policy"].get(SESSIONS)
    for record in (sessions or {}).values():
        for user, groups in list(record.get("users", {}).items()):
            kept = [group for group in groups if cid not in group]
            if len(kept) != len(groups):
                record["users"][user] = kept
    return [key[2:] for key in reached]


# ------------------------------------------------------------- planning


def _parse(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _strings(value, found: set) -> None:
    if isinstance(value, str):
        found.add(value)
    elif isinstance(value, dict):
        for key, child in value.items():
            found.add(str(key))
            _strings(child, found)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _strings(child, found)


def _workspace(state: dict, episode: dict):
    receipt_ids = episode.get("receipt_ids") or []
    return state["receipts"].get(receipt_ids[-1], {}).get("workspace") if receipt_ids else None


def _order(episode: dict):
    return (episode.get("created_at", ""), episode["id"])


def plan(runtime, tenant_id: str, state: dict, *, days: int, now: datetime) -> dict:
    """Choose what may be dropped. Pure over ``state`` and live evidence lookups."""
    from .signals import reprocessed_episode

    cutoff = now - timedelta(days=days)
    episodes, receipts = state["episodes"], state["receipts"]
    reasons: dict[str, int] = defaultdict(int)

    referenced: set[str] = set()
    for row in state["artifacts"].values():
        _strings(row, referenced)
    for row in state["credit"].values():
        referenced.add(row.get("episode_id"))
    for name, value in state["policy"].items():
        if name not in _UNREFERENCING_POLICY:
            _strings(value, referenced)

    def trial(receipt):
        return bool(receipt.get("probation_trial") or receipt.get("revision_trial"))

    lessons = runtime._enabled(state, "lessons")
    replayed = state["policy"].get("replayed", {})
    lookup = lambda cid: runtime.engine.get_evidence(tenant_id, cid)  # noqa: E731
    candidates = set()
    for episode_id, episode in episodes.items():
        status = episode.get("status")
        created, resolved = _parse(episode.get("created_at")), _parse(episode.get("resolved_at"))
        if status not in DROPPABLE:
            reasons["status_" + str(status)] += 1
            continue
        if created is None or created >= cutoff or (resolved is not None and resolved >= cutoff):
            reasons["recent"] += 1
            continue
        if episode_id in referenced:
            reasons["referenced"] += 1
            continue
        owned = [receipts.get(key) for key in episode.get("receipt_ids", [])]
        if any(receipt is None or trial(receipt) for receipt in owned):
            reasons["controlled_trial"] += 1
            continue
        if any(event.get(name) is not None for event in episode.get("tool_events", [])
               if isinstance(event, dict) for name in _PENDING_EVENT_KEYS):
            reasons["pending_review"] += 1
            continue
        if status == "resolved" and lessons and replayed.get(episode_id) != digest(episode.get("signals", [])):
            reasons["pending_replay"] += 1
            continue
        try:
            current = reprocessed_episode(episode, state["artifacts"], receipts, source_lookup=lookup)
        except (ValueError, TypeError, KeyError, AttributeError):
            current = None
        if current != episode:
            reasons["pending_outcome_repair"] += 1
            continue
        candidates.add(episode_id)

    # The newest sessions of each workspace feed the next session's handoff, which skips the
    # caller's own session and any session without a live turn: keep every session newer than
    # the second one that can still hand off (and at least the newest two).
    newest, session_rows = defaultdict(dict), defaultdict(list)
    for episode in episodes.values():
        if episode.get("feedback_for_episode_id"):
            continue
        group = newest[(episode.get("user_id"), _workspace(state, episode))]
        group[episode["session_id"]] = max(group.get(episode["session_id"], ""), episode.get("created_at", ""))
        session_rows[(episode.get("user_id"), _workspace(state, episode), episode["session_id"])].append(episode)

    def hands_off(user, workspace, session) -> bool:
        for episode in session_rows[(user, workspace, session)]:
            for cid in episode.get("source_cids") or []:
                source = lookup(cid)
                if (source is not None and source.source_type == "learning_turn"
                        and source.session_id == session and source.actor in {"user", "assistant"}
                        and (source.metadata or {}).get("memory_role") not in {"host_generated", "phatic"}
                        and runtime._sources_live(tenant_id, [cid], user)):
                    return True
        return False

    protected_sessions = set()
    for (user, workspace), group in newest.items():
        ordered = sorted(group, key=lambda name: group[name], reverse=True)
        found, last = 0, NEWEST_SESSIONS_KEPT
        for index, session in enumerate(ordered):
            if hands_off(user, workspace, session):
                found, last = found + 1, max(last, index + 1)
                if found >= NEWEST_SESSIONS_KEPT:
                    break
        protected_sessions.update(ordered[:last])
    by_session, by_class = defaultdict(list), defaultdict(list)
    for episode in episodes.values():
        by_session[episode["session_id"]].append(episode["id"])
        by_class[episode["task_class"]].append(episode)
    for rows in by_class.values():
        rows.sort(key=_order)

    def keep(identifiers, reason):
        blocked = candidates.intersection(identifiers)
        if blocked:
            candidates.difference_update(blocked)
            reasons[reason] += len(blocked)
        return bool(blocked)

    keep([key for session in protected_sessions for key in by_session[session]], "newest_session")
    changed = True
    while changed:
        changed = False
        # Whole sessions only: turn numbering, follow-ups and session digests read a session together.
        for session, identifiers in by_session.items():
            if not candidates.issuperset(identifiers):
                changed |= keep(identifiers, "session_retained")
        # A class's folded episodes must precede its retained ones, so rebuilds replay in order.
        for rows in by_class.values():
            index = next((i for i, row in enumerate(rows) if row["id"] not in candidates), len(rows))
            changed |= keep([row["id"] for row in rows[index:]], "class_order")
        # A retained receipt's task match still names its prior episode.
        kept_receipts = {key for episode_id, episode in episodes.items() if episode_id not in candidates
                         for key in episode.get("receipt_ids", [])}
        matched = {(receipts[key].get("task_match") or {}).get("matched_episode_id")
                   for key in kept_receipts if key in receipts}
        changed |= keep(matched, "task_match")

    owned_receipts = {key for episode in episodes.values() for key in episode.get("receipt_ids", [])}
    dropped_receipts = {key for episode_id in candidates for key in episodes[episode_id].get("receipt_ids", [])}
    for key, receipt in receipts.items():
        if key in owned_receipts:
            continue
        created = _parse(receipt.get("created_at"))
        if created is not None and created < cutoff and not trial(receipt) and key not in referenced:
            dropped_receipts.add(key)
    return {
        "cutoff": cutoff,
        "episodes": sorted(candidates, key=lambda key: _order(episodes[key])),
        "receipts": sorted(dropped_receipts),
        "kept": dict(sorted(reasons.items())),
    }


# --------------------------------------------------------------- folding


def _add(target: dict, key: str, values) -> None:
    row = target.get(key)
    target[key] = list(values) if row is None else [left + right for left, right in zip(row, values)]


def _fold(runtime, state: dict, chosen: dict, *, days: int, now: datetime) -> dict:
    from .guards import _outcome_bounds
    from .monitors import _active_component
    from .runtime import _calibration_row
    from .utility import pool_task_class

    episodes = [state["episodes"][key] for key in chosen["episodes"]]
    receipts = state["receipts"]
    resolved = [row for row in episodes if row["status"] == "resolved"]
    policy = state["policy"]
    dropping = set(chosen["episodes"])
    remaining_classes = {row["task_class"] for key, row in state["episodes"].items() if key not in dropping}

    # Stats a rebuild replays: start from what earlier folds left, then the dropped prefix in order.
    classes = {row["task_class"] for row in episodes}
    scratch = {**state, "stats": rebuild_base(state, state["stats"], classes), "credit": {}}
    key_class = {key: row.get(TAG) for key, row in scratch["stats"].items()}
    for episode in resolved:
        if episode.get("learning_collected", True):
            for key in episode_stat_keys(state, episode):
                key_class.setdefault(key, episode["task_class"])
            runtime._credit(scratch, episode, rebuild=True)
    checkpoint = policy.setdefault(CHECKPOINT, {})
    for key, row in scratch["stats"].items():
        task = key_class.get(key)
        current = state["stats"].get(key)
        rebuilt = _untagged(row)
        if (task in remaining_classes or key in checkpoint or current is None
                or _untagged(normalized(current)) != rebuilt):
            checkpoint[key] = {**rebuilt, TAG: task}
        elif current.get(TAG) != task:
            current[TAG] = task
    if not checkpoint:
        policy.pop(CHECKPOINT)

    # An erasure no longer finds these receipts, so index the folded item rows by their cids.
    from .runtime import stat_key

    targets = policy.setdefault(TARGETS, {})
    for episode in episodes:
        for receipt_id in episode.get("receipt_ids", []):
            receipt = receipts.get(receipt_id, {})
            sources = receipt.get("item_sources", {})
            for item in [*receipt.get("items", []), *receipt.get("eligible_targets", [])]:
                key = stat_key(item["kind"], item["item_id"], item["revision"], episode["task_class"])
                if key not in scratch["stats"] and key not in state["stats"]:
                    continue
                for cid in sorted({str(item["item_id"]), *map(str, sources.get(item["item_id"], []))}):
                    rows = targets.setdefault(_cid_digest(cid), [])
                    if key not in rows:
                        rows.append(key)
    if not targets:
        policy.pop(TARGETS)

    bounds = policy.setdefault(BOUNDS, {})
    outcome, verified = _outcome_bounds(resolved, receipts)
    for key, (count, successes, failures) in outcome.items():
        if key in state["stats"]:
            _add(bounds, key, (count, successes, failures, *verified.get(key, (0, 0.0))))
    if not bounds:
        policy.pop(BOUNDS)

    folded_classes = policy.setdefault(CLASSES, {})
    for episode in episodes:
        _add(folded_classes, _key("c", episode["task_class"]), (1, int(episode["status"] == "resolved")))

    row = policy.setdefault(SUMMARY, {})
    calibration = row.setdefault("calibration", {})
    monitor = policy.setdefault(MONITOR, {})
    examples = policy.setdefault(EXAMPLES, {})
    users = policy.setdefault(USERS, {})
    breaker = policy.setdefault(BREAKER, {})
    counts = row.setdefault("progress", {"captured": 0, "resolved": 0, "applied": 0, "verified": 0})
    contributions = policy.setdefault(CONTRIBUTIONS, {})
    completed = {user: set(tracking.get("completed", []))
                 for user, tracking in policy.get("host_consolidation", {}).items()}
    for episode in episodes:
        counts["captured"] += 1
        part = {"cids": _retracting_cids(episode, receipts), "captured": 1}
        contributions[_key("e", episode["id"])] = part
        if episode["status"] != "resolved":
            continue
        counts["resolved"] += 1
        part.update(resolved=1, task=_key("c", episode["task_class"]), user=_key("u", episode["user_id"]))
        applied, verified = application_evidence(episode, state["artifacts"])
        if applied:
            counts["applied"] += 1
            part["applied"] = 1
            if verified:
                counts["verified"] += 1
                part["verified"] = 1
        if (observed := _calibration_row(state, episode)) is not None:
            _bin = calibration.setdefault(observed[0], {"n": 0, "successes": 0.0})
            _bin["n"] += 1
            _bin["successes"] += observed[1]
            part["calibration"] = list(observed)
        signals = episode.get("signals", [])
        checked = any(signal.get("kind") in {"verifier", "tests"} for signal in signals)
        owned = [receipts.get(key) for key in episode.get("receipt_ids", [])]
        if owned and all(receipt is not None and all(receipt.get(key) == episode.get(key)
                                                     for key in ("tenant_id", "user_id", "session_id"))
                         and _active_component(receipt, "metacognition") for receipt in owned):
            probability = (episode["reward"] + 1) / 2
            tasks = [episode["task_class"]] + ([pool_task_class(episode["user_id"])]
                                               if episode.get("user_id") and checked else [])
            for task in tasks:
                bins = monitor.setdefault("x5:" + task, {})
                share = [str(min(4, int(episode["prediction"] * 5))), episode["prediction"], probability,
                         episode["prediction"] - probability]
                _add(bins, share[0], (1, *share[1:]))
                part.setdefault("x5", []).append([task, *share])
        acceptance = [signal["value"] for signal in signals if signal["kind"] == "acceptance"]
        verified_values = [signal["value"] for signal in signals if signal["kind"] in {"verifier", "tests"}]
        if acceptance and verified_values:
            gap = (sum(acceptance) / len(acceptance) - sum(verified_values) / len(verified_values)) / 2
            tasks = [episode["task_class"]] + ([pool_task_class(episode["user_id"])]
                                               if episode.get("user_id") and checked else [])
            for task in tasks:
                _add(monitor, "proxy:" + task, (1, gap))
                part.setdefault("proxy", []).append([task, gap])
        if checked:
            correct = int(sum(signal["value"] * signal["weight"] for signal in signals
                              if signal["kind"] in {"verifier", "tests"}) > 0)
            label = "p:" + repr(float(episode["prediction"])) + ":" + str(correct)
            examples[label] = examples.get(label, 0) + 1
            part["example"] = label
        user = users.setdefault(_key("u", episode["user_id"]), {"resolved": 0, "failures": []})
        user["resolved"] += 1
        trigger = "failure:" + episode["id"]
        if episode["reward"] < 0 and trigger not in completed.get(episode["user_id"], set()):
            user["failures"] = sorted({*user["failures"], episode["id"]})
        if (entry := _breaker_entry(state, episode)) is not None:
            breaker.setdefault(digest([episode["task_class"], episode.get("user_id")]), []).append(entry)
    for key, entries in list(breaker.items()):
        breaker[key] = _prune_breaker(state, entries)
        if not breaker[key]:
            breaker.pop(key)
    for key in chosen["receipts"]:
        receipt = receipts[key]
        if "exploration" in receipt and receipt.get("eligible_targets") and _active_component(receipt, "exploration"):
            _add(monitor, "x4:" + receipt["task_class"], (1, int(receipt["exploration"] is True)))
    for name in (MONITOR, EXAMPLES, USERS, BREAKER, CONTRIBUTIONS):
        if not policy[name]:
            policy.pop(name)

    sessions = policy.setdefault(SESSIONS, {})
    by_session = defaultdict(list)
    for episode in episodes:
        by_session[episode["session_id"]].append(episode)
    for session, rows in by_session.items():
        record = sessions.setdefault(_key("s", session), {"turns": 0, "users": {}, "ids": []})
        record["turns"] += sum(not row.get("feedback_for_episode_id") for row in rows)
        for user in sorted({str(row.get("user_id")) for row in rows}):
            groups = record["users"].setdefault(user, [])
            groups.extend(list(row.get("source_cids") or []) for row in rows if str(row.get("user_id")) == user)
            size = 0
            for index in range(len(groups) - 1, -1, -1):
                size += len(groups[index])
                if size >= SESSION_TAIL:
                    del groups[:index]
                    break
        record["ids"] = sorted({*record["ids"], *(row["id"] for row in rows if _digest_form(row["id"]))})
    owned_cids = policy.setdefault(OWNED, {})
    for episode in episodes:
        for cid in episode.get("source_cids") or []:
            owned_cids[_cid_digest(cid)] = 1

    dropped = dropping
    for tracking in policy.get("host_consolidation", {}).values():
        tracking["completed"] = [trigger for trigger in tracking.get("completed", [])
                                 if not (trigger.startswith("failure:") and trigger[8:] in dropped)]
    for key in dropped & set(policy.get("replayed", {})):
        policy["replayed"].pop(key)

    row["episodes"] = row.get("episodes", 0) + len(episodes)
    row["receipts"] = row.get("receipts", 0) + len(chosen["receipts"])
    row["resolved"] = row.get("resolved", 0) + len(resolved)
    row["last_run_at"] = now.isoformat()
    row["runs"] = [*row.get("runs", []), {
        "at": now.isoformat(), "days": days, "cutoff": chosen["cutoff"].isoformat(),
        "episodes": len(episodes), "receipts": len(chosen["receipts"]),
    }][-RUN_HISTORY:]
    for key in chosen["episodes"]:
        del state["episodes"][key]
    for key in chosen["receipts"]:
        del state["receipts"][key]
    return {"episodes": len(episodes), "receipts": len(chosen["receipts"]),
            "sessions": len(by_session), "classes": len(classes)}


def _digest_form(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _estimate(state: dict, chosen: dict) -> int:
    import json

    from .store import _to_plain

    return sum(len(json.dumps(_to_plain(state[name][key]), sort_keys=True, default=str))
               for name in ("episodes", "receipts") for key in chosen[name])


def configured_days(engine) -> int:
    return int(getattr(getattr(engine, "policy", None), "learning_retention_days", 0) or 0)


def run(runtime, tenant_id: str, *, days: int | None = None, apply: bool = False,
        now: datetime | None = None) -> dict:
    """Report (default) or apply retention of terminal learning history older than ``days``."""
    if days is None:
        days = configured_days(runtime.engine) or DEFAULT_DAYS
    if type(days) is not int or not 1 <= days <= 36500:
        raise ValueError("retention days must be an integer from 1 to 36500")
    now = now or datetime.now(UTC)
    state = runtime.writer.read(tenant_id)
    chosen = plan(runtime, tenant_id, state, days=days, now=now)
    report = {
        "tenant_id": tenant_id, "days": days, "cutoff": chosen["cutoff"].isoformat(),
        "dry_run": not apply, "episodes": len(chosen["episodes"]), "receipts": len(chosen["receipts"]),
        "estimated_bytes": _estimate(state, chosen), "kept": chosen["kept"],
    }
    if not apply:
        report["applied"] = False
        return report
    retired: list[tuple[str, str]] = []

    def mutation(current):
        # Plan again inside the write lock: another writer may have moved on since the report.
        fresh = plan(runtime, tenant_id, current, days=days, now=now)
        retired.extend([("episodes", key) for key in fresh["episodes"]]
                       + [("receipts", key) for key in fresh["receipts"]])
        result = {"episodes": 0, "receipts": 0, "sessions": 0, "classes": 0}
        if retired:
            result = _fold(runtime, current, fresh, days=days, now=now)
        current["policy"].setdefault(SUMMARY, {})["checked_at"] = now.isoformat()
        return result

    report.update(runtime.writer.apply(tenant_id, "retention", mutation, audit_retired=retired))
    report["applied"] = True
    return report


def due(runtime, tenant_id: str, now: datetime | None = None) -> bool:
    """Automatic retention runs at most daily, and only when the operating policy opts in."""
    if configured_days(runtime.engine) <= 0:
        return False
    state = runtime.writer.read(tenant_id)
    if state["policy"].get("frozen"):
        return False  # never drop history automatically while a guard defect holds learning frozen
    last = _parse(_part(state, SUMMARY).get("checked_at"))
    return last is None or (now or datetime.now(UTC)) - last >= timedelta(days=1)
