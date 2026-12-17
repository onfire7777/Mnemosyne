from copy import deepcopy
from types import SimpleNamespace

import pytest

from mnemosyne.gate import RegressionCase
from mnemosyne.hosts.codex_learning import advance
from tests.records import seed_assertion, seed_evidence, sql_reads, trace_sql


_OBSERVATION_PASSES = ("extractor", "resolver", "observation_synthesizer")


def _run_batch(worker, tenant, user, sources, *, passes=None):
    payload = {"tenant_id": tenant, "user_id": user, "branch": "main", "source_evidence_cids": sources}
    if passes is not None:
        payload["passes"] = list(passes)
    return worker.run_queue_payload(payload)


def _private_turn(engine, tenant, user, text, **fields):
    """A tier-one learning turn visible only to its author. Exceptions use explicit policies."""
    return seed_evidence(
        engine, tenant, user, text, source_type="learning_turn", trust_tier=1,
        access_policy={"tenant": tenant, "allow_principals": [user]}, **fields,
    )


def _quoted_observation(tenant, user, subject, topic, content, cid, *, quote=None, **fields):
    from mnemosyne.observations import Observation, ProofQuote

    return Observation(
        tenant_id=tenant, user_id=user, subject=subject, topic=topic, content=content,
        source_evidence_cids=[cid],
        proof_quotes=[ProofQuote(cid=cid, quote=content + "." if quote is None else quote)],
        **fields,
    )


class _QuoteReader:
    disclosure = {"query_decomposer": {"model": "stub"}, "grounded_reader": {"model": "stub"}}

    def __init__(self, tokens=("PostgreSQL",), *, limit=None, whole_line=False, prefix=""):
        self.tokens, self.limit = tokens, limit
        self.whole_line, self.prefix = whole_line, prefix

    def decompose(self, payload):
        from mnemosyne.providers.extractive_decomposer import ExtractiveQueryDecomposer

        return ExtractiveQueryDecomposer().decompose(payload)

    def read(self, payload):
        spans = [
            {"cid": row["cid"], "quote": row["content"].strip() if self.whole_line else word}
            for row in payload["evidence"] if row["content"].startswith(self.prefix)
            for word in self.tokens if word in row["content"]
        ][:self.limit]
        return {"claims": [{"spans": spans}] if spans else [], "unresolved": not spans}


def _apollo_reader():
    return _QuoteReader(("PostgreSQL", "SQLite", "Kubernetes", "Redis"), limit=3, prefix="Apollo uses ")


def _postgres_dsn():
    import os

    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("live PostgreSQL DSN not configured")
    return dsn


@pytest.fixture(params=["local", "sqlite", "postgres"])
def worker_store(request, tmp_path):
    """Use a durable store for each backend, including real close and reopen boundaries."""
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = None

    def reopen():
        nonlocal engine
        if engine is not None:
            engine.close()
        if request.param == "local":
            engine = LocalMemoryEngine(tmp_path / "memory.json")
        elif request.param == "sqlite":
            engine = SqliteEngine(tmp_path / "memory")
        else:
            from mnemosyne.postgres_engine import PostgresEngine

            engine = PostgresEngine(_postgres_dsn(), require_safe_role=True)
        return engine

    try:
        yield request.param, reopen(), reopen
    finally:
        if engine is not None:
            engine.close()


def host():
    state = {"episodes": {}, "artifacts": {}, "policy": {}}
    cases = []
    calls = []

    def consolidate(tenant):
        calls.append(tenant)
        return {"replayed": 0}

    runtime = SimpleNamespace(
        writer=SimpleNamespace(read=lambda tenant: deepcopy(state)),
        _controls=lambda snapshot: {"modes": {}, "enabled": True,
                                    "frozen": snapshot["policy"].get("frozen", False)},
        consolidate=consolidate,
        _enabled=lambda state, component: not state["policy"].get("dreamer_off"),
    )
    facade = SimpleNamespace(
        runtime_state=SimpleNamespace(load_gate_cases=lambda: list(cases)),
        tools=SimpleNamespace(
            _learning_runtime=lambda: runtime,
            learning=SimpleNamespace(load_native=lambda tenants: None, lessons={}, procedures={}),
            parametric=SimpleNamespace(_eligible_source=lambda *args: False),
        ),
    )
    return facade, runtime, state, cases, calls


def test_protected_cases_and_existing_outcome_changes_reconsider_learning(tmp_path):
    facade, _, state, cases, calls = host()
    path = tmp_path / "worker.json"
    advance(facade, "t", path)
    advance(facade, "t", path)
    assert calls == ["t"]
    cases.append(RegressionCase("one", "one", "query", "answer", protected=True))
    advance(facade, "t", path)
    state["episodes"]["episode"] = {"id": "episode", "status": "resolved", "reward": -1}
    advance(facade, "t", path)
    state["episodes"]["episode"]["reward"] = 1
    advance(facade, "t", path)
    assert calls == ["t"] * 4


def test_captured_failure_wakes_learning_before_task_resolution(tmp_path):
    facade, _, state, _, calls = host()
    path = tmp_path / "worker.json"
    advance(facade, "t", path)
    state["episodes"]["pending"] = {
        "id": "pending", "status": "open", "source_cids": ["source"],
        "tool_events": [{"source": "tool", "experiment_environment": {"kind": "python"}}],
    }
    advance(facade, "t", path)
    advance(facade, "t", path)
    assert calls == ["t", "t"]


def _counter_environment():
    return {"version": 1, "kind": "sqlite", "setup": ["CREATE TABLE x(v)"],
            "baseline": ["INSERT INTO x VALUES(0)"],
            "checks": [{"query": "SELECT v FROM x", "expected_rows": [[1]]}]}


def test_open_transcript_skips_decoding_until_an_experiment_appears(tmp_path):
    import json
    from mnemosyne.experience import store

    facade, runtime, state, _, calls = host()
    runtime.writer.read = lambda tenant: store._wrap_state_cow(state)
    state.update(store.empty_state())
    event = {"source": "tool", "output": "雪" * 10000, "verdict": False}

    def record():
        row = {"id": "e", "status": "open", "tool_events": [event]}
        raw = json.dumps(row).encode().replace(b"experiment_environment", b"experiment_\\u0065nvironment")
        episode = store._StoredEpisode(raw, raw.index(b"["), raw.rindex(b"]") + 1)
        state["episodes"]["e"] = episode
        return episode.fields["tool_events"]

    checkpoint = tmp_path / "worker.json"
    events = record()
    for _ in range(2):
        assert advance(facade, "t", checkpoint)["progress"]["captured_episodes"] == 1
    from mnemosyne.experience.environment_experiments import environment_proposals

    view = runtime.writer.read("t")["episodes"]["e"]
    assert environment_proposals(runtime, "t", [view]) == []
    assert isinstance(events.data, bytes)
    event["experiment_environment"] = _counter_environment()
    record()
    assert "retry_after" in advance(facade, "t", checkpoint)
    assert calls == ["t", "t"]


def test_outcome_corrected_after_consolidation_is_not_checkpointed_as_learned(tmp_path):
    facade, runtime, state, _, _ = host()
    episode = state["episodes"]["one"] = {"id": "one", "status": "resolved", "reward": -1}
    seen = []

    def consolidate(tenant):
        seen.append(episode["reward"])
        episode["reward"] = 1
        return {"replayed": 1}

    runtime.consolidate = consolidate
    for _ in range(3):
        advance(facade, "t", tmp_path / "worker.json")
    assert seen == [-1, 1]


def test_protected_case_added_during_evaluation_is_checked_next_tick(tmp_path):
    facade, _, _, cases, _ = host()
    facade.tools.learning.lessons["one"] = object()
    tier = facade.tools.parametric
    tier._eligible_source = lambda *args: True
    tier.propose_from_lessons = lambda *args: SimpleNamespace(status="shadow", id="trained", metrics={})
    checked = []

    def evaluate(artifact, selected):
        checked.append([case.id for case in selected])
        if not cases:
            cases.append(RegressionCase("new", "new", "question", "answer", protected=True))
        return SimpleNamespace(reason="pending", promoted=False)

    tier.evaluate_measured = evaluate
    for _ in range(3):
        advance(facade, "t", tmp_path / "worker.json")
    assert checked == [[], ["new"]]


def test_unproposed_real_failure_retries_without_a_new_task(tmp_path, monkeypatch):
    from mnemosyne.hosts import codex_learning

    facade, _, state, _, calls = host()
    clock = [1000.0]
    monkeypatch.setattr(codex_learning.time, "time", lambda: clock[0])
    environment = _counter_environment()
    state["episodes"]["pending"] = {
        "id": "pending", "status": "open", "source_cids": ["source"], "user_id": "u",
        "tool_events": [{"source": "tool", "verdict": False,
                         "experiment_environment": environment}],
    }
    path = tmp_path / "worker.json"
    assert advance(facade, "t", path)["retry_after"] == 1300
    advance(facade, "t", path)
    assert calls == ["t"]
    clock[0] = 1301
    advance(facade, "t", path)
    assert calls == ["t", "t"]
    state["policy"]["hypotheses"] = {"h": {
        "user_id": "u", "environment_cohort": "cohort", "status": "inconclusive",
        "review_complete": True, "source_cids": ["source"],
        "prediction_candidate_status": "probation",
        "review_contract": {"sandbox_check": {"environment": environment}},
        "environment_result": {"status": "improved"},
    }}
    report = advance(facade, "t", path)
    assert calls == ["t", "t", "t"]
    assert "retry_after" not in report


def test_failure_retry_follows_recorded_backoff_and_then_stops(tmp_path, monkeypatch):
    from mnemosyne.experience.environment_experiments import MAX_MISSES, _miss_key
    from mnemosyne.hosts import codex_learning

    facade, _, state, _, _ = host()
    monkeypatch.setattr(codex_learning.time, "time", lambda: 1000.0)
    environment = _counter_environment()
    episode = {"id": "pending", "status": "open", "source_cids": ["source"], "user_id": "u",
               "tool_events": [{"source": "tool", "verdict": False,
                                "experiment_environment": environment}]}
    state["episodes"]["pending"] = episode
    misses = state["policy"]["environment_proposal_misses"] = {
        _miss_key(episode, environment): {"n": 2, "next_attempt": 5000.0}}
    assert advance(facade, "t", tmp_path / "backoff.json")["retry_after"] == 5000.0
    state["policy"]["dreamer_off"] = True
    assert "retry_after" not in advance(facade, "t", tmp_path / "off.json")
    del state["policy"]["dreamer_off"]
    next(iter(misses.values()))["n"] = MAX_MISSES
    assert "retry_after" not in advance(facade, "t", tmp_path / "exhausted.json")


def test_retry_counts_distinct_reviews_for_this_owner_source_and_environment():
    from mnemosyne.experience.environment_experiments import MAX_ATTEMPTS, environment_retry_at
    from mnemosyne.experience.receipts import digest

    env = _counter_environment()
    event = {"source": "tool", "verdict": False, "experiment_environment": env}
    episode = {"id": "e", "user_id": "alice", "source_cids": ["a", "b"], "tool_events": [event]}
    prior = {"user_id": "alice", "source_cids": ["a", "b"], "environment_cohort": "c",
             "review_complete": True, "review_contract": {"sandbox_check": {"environment_sha256": digest(env)}}}
    reviews = {str(i): prior.copy() for i in range(MAX_ATTEMPTS - 1)}
    reviews["peer"] = dict(prior, user_id="bob")
    reviews["other"] = dict(prior, source_cids=["c"])
    reviews["different"] = dict(prior, review_contract={"sandbox_check": {"environment": {"version": 0}}})
    state = {"policy": {"hypotheses": reviews}, "episodes": {"e": episode}}
    assert environment_retry_at(state) == 0
    reviews["last"] = dict(prior, source_cids=["b"])
    assert environment_retry_at(state) is None


def test_legacy_outcomes_repaired_before_consolidation(tmp_path):
    from mnemosyne.experience.signals import OUTCOME_VERSION

    facade, runtime, state, _, calls = host()
    state["episodes"]["old"] = {
        "id": "old", "status": "resolved", "outcome_version": 2, "reward": 0.8,
    }

    def repair(tenant):
        calls.append("repair")
        state["episodes"]["old"].update(outcome_version=OUTCOME_VERSION, reward=-1)
        return {"reprocessed": 1, "episode_ids": ["old"]}

    runtime.reprocess_outcomes = repair
    report = advance(facade, "t", tmp_path / "worker.json")
    assert calls == ["repair", "t"]
    assert report["outcome_repair"] == {"reprocessed": 1}
    assert report["progress"]["stage"] == "awaiting_memory_use"
    advance(facade, "t", tmp_path / "worker.json")
    assert calls == ["repair", "t"]


def test_progress_distinguishes_captured_used_verified_and_learned():
    from mnemosyne.hosts.codex_learning import learning_progress

    state = {"episodes": {"forgotten": {"status": "erased"},
                          "task": {"status": "resolved"}}, "credit": {}}
    assert learning_progress(state)["captured_episodes"] == 1
    assert learning_progress(state)["stage"] == "awaiting_memory_use"
    state["episodes"]["task"]["cited_cids"] = ["actually-used"]
    assert learning_progress(state)["stage"] == "awaiting_target_verification"
    state["episodes"]["task"]["target_outcomes"] = {"actually-used": {"value": 1}}
    assert learning_progress(state)["stage"] == "collecting_controlled_evidence"
    state["credit"]["observed"] = {"target_id": "actually-used"}
    assert learning_progress(state)["stage"] == "learning_from_verified_use"


def test_progress_covers_all_five_stages_trials_and_utility_alignment():
    from mnemosyne.hosts.codex_learning import learning_progress

    # Stage 1: open/unknown episodes only -> awaiting_task_outcomes
    state = {
        "episodes": {
            "erased": {"status": "erased"},
            "pending": {"status": "open"},
        },
        "artifacts": {
            "item-1": {"id": "item-1", "kind": "item"},
            "lesson-1": {"id": "lesson-1", "kind": "lesson"},
            "proc-1": {"id": "proc-1", "kind": "procedure"},
            "skill-1": {"id": "skill-1", "kind": "skill"},
            "chunk-1": {"id": "chunk-1", "kind": "chunk"},
        },
        "stats": {
            "s1": {"randomized_served_n": 3, "randomized_control_n": 2},
            "s2": {"randomized_served_n": 5, "randomized_control_n": 6},
        },
        "credit": {},
    }
    p1 = learning_progress(state)
    assert p1["stage"] == "awaiting_task_outcomes"
    assert p1["captured_episodes"] == 1
    assert p1["resolved_episodes"] == 0
    assert p1["controlled_served_trials"] == 8
    assert p1["controlled_withheld_trials"] == 8

    # Stage 2: tool-targeted item/lesson without citation or used_lessons is NOT applied
    state["episodes"]["unapplied"] = {
        "status": "resolved",
        "tool_events": [
            {"source": "tool", "target_ids": ["item-1", "lesson-1"]},
            {"source": "assistant", "target_ids": ["proc-1"]},
        ],
        "target_outcomes": {"item-1": {"value": 1}, "lesson-1": {"value": 1}},
    }
    p2 = learning_progress(state)
    assert p2["stage"] == "awaiting_memory_use"
    assert p2["applied_memory_episodes"] == 0
    assert p2["verified_memory_episodes"] == 0

    # Stage 3: mismatched cited_cids vs target_outcomes stays at awaiting_target_verification
    state["episodes"]["mismatched"] = {
        "status": "resolved",
        "cited_cids": ["cid-applied"],
        "target_outcomes": {"cid-other": {"value": 1}},
    }
    p3 = learning_progress(state)
    assert p3["stage"] == "awaiting_target_verification"
    assert p3["applied_memory_episodes"] == 1
    assert p3["verified_memory_episodes"] == 0

    # Stage 4: used_lessons, used_skills, and tool-targeted procedure/skill/chunk count as applied & verified
    state["episodes"]["lesson_ep"] = {
        "status": "resolved",
        "used_lessons": ["lesson-1"],
        "target_outcomes": {"lesson-1": {"value": 1}},
    }
    state["episodes"]["skill_ep"] = {
        "status": "resolved",
        "used_skills": ["skill-1"],
        "target_outcomes": {"skill-1": {"value": 1}},
    }
    state["episodes"]["proc_tool_ep"] = {
        "status": "resolved",
        "tool_events": [{"source": "tool", "target_ids": ["proc-1", "chunk-1"]}],
        "target_outcomes": {"proc-1": {"value": 1}},
    }
    p4 = learning_progress(state)
    assert p4["stage"] == "collecting_controlled_evidence"
    assert p4["applied_memory_episodes"] == 4
    assert p4["verified_memory_episodes"] == 3

    # Stage 5: credit present -> learning_from_verified_use
    state["credit"]["c1"] = {"target_id": "proc-1"}
    p5 = learning_progress(state)
    assert p5["stage"] == "learning_from_verified_use"
    assert p5["credit_rows"] == 1


def test_advance_cached_fingerprint_fast_path_refreshes_progress(tmp_path):
    facade, _, state, _, calls = host()
    path = tmp_path / "worker.json"
    first = advance(facade, "t", path)
    assert calls == ["t"]
    assert first["progress"]["captured_episodes"] == 0
    assert first["progress"]["stage"] == "awaiting_task_outcomes"

    # Adding an open non-experiment episode preserves _fingerprint(), hitting fast path.
    state["episodes"]["open-ep"] = {
        "id": "open-ep",
        "status": "open",
        "tool_events": [],
    }
    second = advance(facade, "t", path)
    assert calls == ["t"]
    assert second["progress"]["captured_episodes"] == 1
    assert second["progress"]["stage"] == "awaiting_task_outcomes"


def test_checkpoint_reads_once_per_phase_and_observes_pause_before_training(tmp_path, monkeypatch):
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(tmp_path)
    try:
        runtime = LearningRuntime(engine)
        facade, _, _, _, calls = host()
        facade.tools._learning_runtime = lambda: runtime
        facade.tools.learning.lessons["one"] = object()
        tier = facade.tools.parametric
        tier._eligible_source = lambda *args: True
        tier.propose_from_lessons = lambda *args: pytest.fail("trained after a pause")
        path = tmp_path / "worker.json"
        reads = []
        read = runtime.writer.read
        monkeypatch.setattr(runtime.writer, "read", lambda tenant: reads.append(tenant) or read(tenant))

        def consolidate(tenant):
            calls.append(tenant)
            return LearningRuntime(engine).pause(tenant)

        runtime.consolidate = consolidate
        first = advance(facade, "t", path)
        assert first["training"]["status"] == "paused"
        assert reads == ["t", "t"]
        reads.clear()
        assert advance(facade, "t", path) == first
        assert calls == ["t"] and reads == ["t"]
    finally:
        engine.close()


def test_codex_reconcile_late_events_wires_used_items_and_observed_memory_checks(tmp_path):
    import json
    from contextlib import nullcontext
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.experience.integration import observe_completed_turn
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.hosts.codex import CodexAdapter
    from mnemosyne.hosts.codex_learning import learning_progress

    engine = LocalMemoryEngine(store_path=tmp_path / "late_memory.json")
    engine.policy.learning_exploration_rate = 0
    engine.policy.learning_exploration_floor = 0
    try:
        runtime = LearningRuntime(engine)
        cid = seed_evidence(
            engine, "t", "u", "python -m compileall src completed with exit 0",
            actor="tool", source_type="test_observation",
            access_policy={"tenant": "t", "allow_principals": ["u"]},
        )
        contract = {
            "kind": "command_observation",
            "argv": ["python", "-m", "compileall", "src"],
            "cwd": str(tmp_path),
            "expected_exit_code": 0,
            "source_cid": cid,
        }
        aid = seed_assertion(
            engine, "t", "Atlas", "build_command", "python -m compileall src",
            user_id="u", status="active", source_evidence_cids=[cid],
            calibration={"verification_contract": contract},
            access_policy={"tenant": "t", "allow_principals": ["u"]},
        )

        def invoke(facade, name, arguments, session_id):
            if name == "observe_turn":
                return observe_completed_turn(runtime, "t", "u", **arguments)
            if name == "end_session":
                return runtime.end_session("t", **arguments)
            return getattr(runtime, name)("t", "u", **arguments)

        adapter = CodexAdapter(
            state_dir=tmp_path / "codex_state",
            tenant_id="t",
            user_id="u",
            open_facade=lambda: nullcontext(SimpleNamespace(engine=engine)),
            locked=nullcontext,
            invoke=invoke,
            transcript_root=tmp_path / "transcripts",
        )
        resp = adapter.handle(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "turn_id": "turn-1",
                "prompt": "Atlas build command",
                "cwd": str(tmp_path),
            }
        )
        ctx = json.loads(resp["hookSpecificOutput"]["additionalContext"].split("\n", 1)[1])
        assert aid in {hit["id"] for hit in ctx["hits"]}
        adapter.handle(
            {
                "hook_event_name": "MemoryUse",
                "session_id": "s1",
                "turn_id": "turn-1",
                "receipt_id": ctx["receipt_id"],
                "used_items": [aid],
            }
        )
        adapter.handle(
            {
                "hook_event_name": "PostToolUse",
                "session_id": "s1",
                "turn_id": "turn-1",
                "tool_name": "task_checker",
                "tool_use_id": "task-check-1",
                "tool_response": {"verdict": True, "outcome_scope": "task", "final": True},
            }
        )
        adapter.handle(
            {
                "hook_event_name": "Stop",
                "session_id": "s1",
                "last_assistant_message": "Declared item use before late command.",
            }
        )
        ep1 = next(iter(runtime.writer.read("t")["episodes"].values()))
        assert ep1["status"] == "resolved"
        assert ep1["cited_cids"] == [aid]
        assert ep1.get("target_outcomes", {}) == {}
        assert learning_progress(runtime.writer.read("t"))["stage"] == "awaiting_target_verification"

        # Next turn starts, then late PostToolUse arrives for turn-1 and reconciles on Stop.
        adapter.handle(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "turn_id": "turn-2",
                "prompt": "Followup task",
                "cwd": str(tmp_path),
            }
        )
        adapter.handle(
            {
                "hook_event_name": "PostToolUse",
                "session_id": "s1",
                "turn_id": "turn-1",
                "tool_name": "shell",
                "tool_use_id": "compile-late",
                "tool_input": {"command": "python -m compileall src", "cwd": str(tmp_path)},
                "tool_response": {"exit_code": 0, "output": "ok"},
            }
        )
        adapter.handle(
            {
                "hook_event_name": "Stop",
                "session_id": "s1",
                "last_assistant_message": "Done.",
            }
        )
        state = runtime.writer.read("t")
        repaired = state["episodes"][ep1["id"]]
        assert repaired["target_outcomes"][aid]["value"] == 1
        assert repaired["reward"] == 1.0
        progress = learning_progress(state)
        assert progress["applied_memory_episodes"] == 1
        assert progress["verified_memory_episodes"] == 1
        assert progress["stage"] == "collecting_controlled_evidence"
    finally:
        engine.close()


def test_codex_reconcile_late_events_preserves_lesson_verification_reports(tmp_path):
    import json
    from contextlib import nullcontext
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.experience.integration import observe_completed_turn
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.hosts.codex import CodexAdapter
    from mnemosyne.hosts.codex_learning import learning_progress

    engine = LocalMemoryEngine(store_path=tmp_path / "late_lesson.json")
    engine.policy.learning_exploration_rate = 1.0
    try:
        runtime = LearningRuntime(engine)
        seed = runtime.observe_turn(
            "t", "u", "seed-s", "Format the build summary", "Plain text"
        )
        runtime.record_signal(
            "t",
            episode_id=seed["episode_id"],
            kind="correction",
            value=-1,
            evidence="Use JSON for build summaries.",
            final=True,
        )
        runtime.consolidate("t")
        lesson_id = next(
            row["id"]
            for row in runtime.writer.read("t")["artifacts"].values()
            if row["kind"] == "lesson"
        )

        def invoke(facade, name, arguments, session_id):
            if name == "observe_turn":
                return observe_completed_turn(runtime, "t", "u", **arguments)
            if name == "end_session":
                return runtime.end_session("t", **arguments)
            return getattr(runtime, name)("t", "u", **arguments)

        adapter = CodexAdapter(
            state_dir=tmp_path / "codex_state",
            tenant_id="t",
            user_id="u",
            open_facade=lambda: nullcontext(SimpleNamespace(engine=engine)),
            locked=nullcontext,
            invoke=invoke,
            transcript_root=tmp_path / "transcripts",
        )
        resp = adapter.handle(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "turn_id": "turn-1",
                "prompt": "Format the build summary",
            }
        )
        ctx = json.loads(resp["hookSpecificOutput"]["additionalContext"].split("\n", 1)[1])
        assert lesson_id in {row["id"] for row in ctx.get("lessons", [])}
        adapter.handle(
            {
                "hook_event_name": "MemoryUse",
                "session_id": "s1",
                "turn_id": "turn-1",
                "receipt_id": ctx["receipt_id"],
                "used_lessons": [lesson_id],
                "verifications": [
                    {
                        "lesson_id": lesson_id,
                        "call_id": "late-json-check",
                        "check_id": "json-fmt",
                    }
                ],
            }
        )
        adapter.handle(
            {
                "hook_event_name": "Stop",
                "session_id": "s1",
                "last_assistant_message": '{"ok": true}',
            }
        )
        ep1 = max(
            runtime.writer.read("t")["episodes"].values(),
            key=lambda row: row["created_at"],
        )
        assert ep1["used_lessons"] == [lesson_id]
        assert ep1.get("target_outcomes", {}) == {}

        adapter.handle(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "turn_id": "turn-2",
                "prompt": "Next task",
            }
        )
        adapter.handle(
            {
                "hook_event_name": "PostToolUse",
                "session_id": "s1",
                "turn_id": "turn-1",
                "tool_name": "json_validator",
                "tool_use_id": "late-json-check",
                "tool_response": {
                    "structuredContent": {
                        "verdict": True,
                        "check_id": "json-fmt",
                        "receipt_id": ctx["receipt_id"],
                        "target_ids": [lesson_id],
                    }
                },
            }
        )
        adapter.handle(
            {
                "hook_event_name": "Stop",
                "session_id": "s1",
                "last_assistant_message": "Done.",
            }
        )
        state = runtime.writer.read("t")
        assert state["episodes"][ep1["id"]]["target_outcomes"][lesson_id]["value"] == 1
        assert learning_progress(state)["verified_memory_episodes"] == 1
    finally:
        engine.close()


def test_checkpoint_tracks_post_consolidation_state_and_retries_failure(tmp_path):
    facade, runtime, state, _, calls = host()
    path = tmp_path / "worker.json"

    def consolidate(tenant):
        calls.append(tenant)
        state["artifacts"]["candidate"] = {"state": "candidate"}
        return {"candidates": 1}

    runtime.consolidate = consolidate
    advance(facade, "t", path)
    original = path.read_bytes()
    advance(facade, "t", path)
    assert calls == ["t"]
    state["policy"]["frozen"] = True

    def fail(tenant):
        raise RuntimeError("temporary store failure")

    runtime.consolidate = fail
    with pytest.raises(RuntimeError, match="temporary store failure"):
        advance(facade, "t", path)
    assert path.read_bytes() == original
    runtime.consolidate = consolidate
    advance(facade, "t", path)
    assert calls == ["t", "t"]


def test_paused_host_does_not_train_an_eligible_artifact(tmp_path):
    facade, _, state, _, _ = host()
    state["policy"]["frozen"] = True
    facade.tools.learning.lessons["one"] = object()
    facade.tools.parametric._eligible_source = lambda *args: True
    facade.tools.parametric.propose_from_lessons = lambda *args: pytest.fail("paused training")
    report = advance(facade, "t", tmp_path / "worker.json")
    assert report["eligible_training_sources"] == 1
    assert report["training"]["status"] == "paused"


def test_trainer_validation_error_can_recover_without_new_outcomes(tmp_path):
    facade, _, _, _, _ = host()
    facade.tools.learning.lessons["one"] = object()
    facade.tools.parametric._eligible_source = lambda *args: True
    attempts = []

    def train(*args):
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError("temporary provider response failure")
        return SimpleNamespace(status="shadow", id="trained", metrics={})

    facade.tools.parametric.propose_from_lessons = train
    facade.tools.parametric.evaluate_measured = lambda *args: SimpleNamespace(reason="measured evaluator unavailable", promoted=False)
    path = tmp_path / "worker.json"
    assert advance(facade, "t", path)["training"]["status"] == "waiting_for_evidence"
    assert advance(facade, "t", path)["training"]["status"] == "shadow"
    advance(facade, "t", path)
    assert len(attempts) == 2


def test_shadow_evaluation_retries_when_memory_changes_without_new_episode(tmp_path, monkeypatch):
    from mnemosyne.hosts import codex_learning

    facade, _, _, _, _ = host()
    facade.tools.learning.lessons['one'] = object()
    facade.tools.parametric._eligible_source = lambda *args: True
    calls = []
    facade.tools.parametric.propose_from_lessons = lambda *args: (
        calls.append(1) or SimpleNamespace(status='shadow', id='trained', metrics={}))
    facade.tools.parametric.evaluate_measured = lambda *args: SimpleNamespace(reason='protected case missing', promoted=False)
    clock = [1000]
    monkeypatch.setattr(codex_learning.time, 'time', lambda: clock[0])
    path = tmp_path / 'worker.json'
    advance(facade, 't', path)
    advance(facade, 't', path)
    assert len(calls) == 1
    clock[0] += 301
    advance(facade, 't', path)
    assert len(calls) == 2


def test_pending_hypothesis_review_retries_without_new_outcomes(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from mnemosyne.hosts import codex_learning

    facade, _, state, _, calls = host()
    clock = [1000.0]
    monkeypatch.setattr(codex_learning.time, "time", lambda: clock[0])
    state["policy"]["hypotheses"] = {"pending": {
        "status": "inconclusive", "next_review_at": datetime.fromtimestamp(1120, UTC).isoformat()}}
    path = tmp_path / "worker.json"
    assert advance(facade, "t", path)["retry_after"] == 1120
    advance(facade, "t", path)
    assert len(calls) == 1
    clock[0] = 1121
    advance(facade, "t", path)
    assert len(calls) == 2


def test_enqueue_host_consolidation_filters_batches_watermarks_and_sleep(tmp_path, monkeypatch):
    import json
    from datetime import UTC, datetime, timedelta
    from mnemosyne.consolidation import (
        CONSOLIDATE_EVIDENCE_JOB,
        CONSOLIDATE_SLEEP_JOB,
        DEFAULT_CONSOLIDATION_PASSES,
        ConsolidationWorker,
        enqueue_host_consolidation,
    )
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.queue import InProcessQueue, SqliteQueue
    from mnemosyne.sqlite_engine import SqliteEngine

    for backend in ("local", "sqlite"):
        root = tmp_path / backend
        root.mkdir(parents=True, exist_ok=True)
        if backend == "local":
            engine = LocalMemoryEngine(root / "store.json")
            queue = InProcessQueue()
        else:
            engine = SqliteEngine(root / "db")
            queue = SqliteQueue(root / "db", tenant_id="t-host")
        try:
            rt = LearningRuntime(engine)
            t0 = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
            rt.observe_turn(
                "t-host",
                "jake",
                "s1",
                "What database does Apollo use?",
                "Checking Apollo docs.",
                tool_events=[{"tool": "bash", "command": "pytest -q", "exit_code": 0, "output": "10 passed"}],
            )
            for idx in range(5):
                rt.observe_turn(
                    "t-host",
                    "jake",
                    f"s-fact-{idx}",
                    f"Service{idx} uses Postgres{idx}.",
                    f"Noted Service{idx}.",
                )
            direct_cid = _private_turn(
                engine, "t-host", "jake", "DirectService uses Redis.",
                metadata={"reality_class": "grounded"},
            )
            ckpt = root / "consolidation-watermark.json"
            with trace_sql(engine, "t-host") as statements:
                res1 = enqueue_host_consolidation(
                    engine,
                    queue,
                    tenant_id="t-host",
                    user_id="jake",
                    checkpoint_path=ckpt,
                    runtime=rt,
                    max_batch_size=3,
                    max_batches_per_tick=1,
                    sleep_turn_threshold=6,
                    now=t0,
                )
            if backend == "sqlite":
                # A bounded read even when the episode includes tool results.
                assert 1 <= len(sql_reads(statements, "evidence")) < 6
            assert res1["enqueued_cids"] == 3
            assert res1["evidence_jobs"] == 1
            assert res1["sleep_enqueued"] is False
            assert (ckpt.stat().st_mode & 0o777) == 0o600
            raw_ckpt = ckpt.read_text(encoding="utf-8")
            assert "Postgres" not in raw_ckpt
            assert "DirectService" not in raw_ckpt
            parsed_ckpt = json.loads(raw_ckpt)
            assert {
                c for job in queue.jobs.values() for c in job.payload["source_evidence_cids"]
            } <= set(parsed_ckpt["enqueued_cids"])

            enqueued_batch1 = next(iter(queue.jobs.values()))
            assert enqueued_batch1.payload["user_id"] == "jake"
            assert enqueued_batch1.payload["trigger"] == "capture_batch"
            assert enqueued_batch1.payload["passes"] == [
                name for name in DEFAULT_CONSOLIDATION_PASSES if name != "summarizer"
            ]
            assert not enqueued_batch1.payload.get("refresh_mental_models", False)
            for cid in enqueued_batch1.payload["source_evidence_cids"]:
                ev = engine.get_evidence("t-host", cid)
                assert ev is not None
                assert ev.actor == "user"
                assert ev.metadata.get("memory_role") not in {"operational", "conversational_request"}

            res2 = enqueue_host_consolidation(
                engine,
                queue,
                tenant_id="t-host",
                user_id="jake",
                checkpoint_path=ckpt,
                runtime=rt,
                max_batch_size=3,
                max_batches_per_tick=2,
                sleep_turn_threshold=6,
                now=t0 + timedelta(seconds=10),
            )
            assert res2["enqueued_cids"] == 3
            assert res2["sleep_enqueued"] is True
            jobs = list(queue.jobs.values())
            ev_jobs = [j for j in jobs if j.kind == CONSOLIDATE_EVIDENCE_JOB]
            sleep_jobs = [j for j in jobs if j.kind == CONSOLIDATE_SLEEP_JOB]
            assert len(ev_jobs) == 2
            assert len(sleep_jobs) == 1
            all_batched = [c for j in ev_jobs for c in j.payload["source_evidence_cids"]]
            assert len(all_batched) == len(set(all_batched)) == 6
            assert direct_cid in all_batched

            res3 = enqueue_host_consolidation(
                engine,
                queue,
                tenant_id="t-host",
                user_id="jake",
                checkpoint_path=ckpt,
                runtime=rt,
                sleep_turn_threshold=1,
                now=t0 + timedelta(hours=2),
            )
            assert res3["enqueued_cids"] == 0
            assert res3["sleep_enqueued"] is False

            single_cid = _private_turn(engine, "t-host", "jake", "SoloService uses Memcached.")
            res4 = enqueue_host_consolidation(
                engine,
                queue,
                tenant_id="t-host",
                user_id="jake",
                checkpoint_path=ckpt,
                runtime=rt,
                now=t0 + timedelta(hours=2, seconds=5),
            )
            assert res4["enqueued_cids"] == 1
            solo_job = next(
                j
                for j in queue.jobs.values()
                if j.kind == CONSOLIDATE_EVIDENCE_JOB and single_cid in j.payload["source_evidence_cids"]
            )
            assert "summarizer" not in solo_job.payload["passes"]

            worker = ConsolidationWorker(
                engine,
                gate_cases=[],
                consolidation_min_steps=0,
                clock=lambda: t0 + timedelta(seconds=20),
            )
            sleep_res = worker.run_sleep_payload(sleep_jobs[0].payload)
            assert sleep_res.sleep_receipt is not None
        finally:
            engine.close()


def test_consolidation_worker_learning_turn_hardening_and_alias_contradictions(tmp_path):
    from datetime import UTC, datetime, timedelta
    from mnemosyne.consolidation import (
        ConsolidationWorker,
        _extract_simple_fact,
        get_engine_entity_resolver,
    )
    from mnemosyne.sqlite_engine import SqliteEngine

    assert _extract_simple_fact("What database does Apollo use?") == []
    assert _extract_simple_fact("What is Helios?") == []

    engine = SqliteEngine(tmp_path / "hardening")
    try:
        t0 = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
        cid_q = seed_evidence(
            engine, "t-hard", "jake", "Check Apollo status.",
            source_type="learning_turn", session_id="s-q", trust_tier=1,
            metadata={"memory_role": "conversational_request"}, created_at=t0,
        )
        cid_bob = seed_evidence(
            engine, "t-hard", "jake", "Bob uses PostgreSQL.",
            source_type="learning_turn", session_id="s-bob", trust_tier=1,
            created_at=t0 + timedelta(seconds=1),
        )
        cid_robert = seed_evidence(
            engine, "t-hard", "jake", "Robert uses PostgreSQL.",
            source_type="learning_turn", session_id="s-rob", trust_tier=1,
            created_at=t0 + timedelta(seconds=2),
        )
        cid_pg = seed_evidence(
            engine, "t-hard", "jake", "Apollo uses PostgreSQL.",
            source_type="learning_turn", session_id="s-c1", trust_tier=1,
            created_at=t0 + timedelta(seconds=3),
        )
        cid_sqlite = seed_evidence(
            engine, "t-hard", "jake", "Apollo uses SQLite.",
            source_type="learning_turn", session_id="s-c2", trust_tier=1,
            created_at=t0 + timedelta(seconds=4),
        )

        worker = ConsolidationWorker(engine, gate_cases=[], consolidation_min_steps=0)
        res = _run_batch(worker, "t-hard", "jake", [cid_q, cid_bob, cid_robert, cid_pg, cid_sqlite])
        obs_pass = next(p for p in res.pass_results if p["name"] == "observation_synthesizer")
        assert obs_pass["status"] == "complete"

        robert_obs = engine.observation_list("t-hard", user_id="jake", subject="robert", status="active")
        assert len(robert_obs) == 1
        assert {cid_bob, cid_robert} <= set(robert_obs[0].source_evidence_cids)
        assert robert_obs[0].independent_source_count >= 2
        assert robert_obs[0].standing >= 0.61

        resolver = get_engine_entity_resolver(engine, "t-hard")
        assert "robert" in resolver.merge_history

        apollo_all = engine.observation_list("t-hard", user_id="jake", subject="apollo", status="all")
        superseded = [o for o in apollo_all if o.status == "superseded"]
        active = [o for o in apollo_all if o.status == "active"]
        assert len(superseded) == 1
        assert "postgresql" in superseded[0].content.lower()
        assert len(active) == 1
        assert "sqlite" in active[0].content.lower()
        assert active[0].contradiction_history
        contradictions = engine.export_tenant("t-hard")["contradictions"]
        assert any(row.get("status") == "open" for row in contradictions)
    finally:
        engine.close()


def test_codex_worker_main_persists_inprocess_queue_and_consolidates(tmp_path, monkeypatch):
    import contextlib
    import importlib.util
    import json
    import sys
    from pathlib import Path
    from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB, CONSOLIDATE_SLEEP_JOB
    from mnemosyne.mcp_server import MnemosyneMcpServer
    from mnemosyne.queue import InProcessQueue

    repo = Path(__file__).resolve().parents[1]
    root = tmp_path / "host"
    state = tmp_path / "state"
    (root / "codex").mkdir(parents=True)
    state.mkdir(parents=True)

    @contextlib.contextmanager
    def _open_facade():
        srv = MnemosyneMcpServer(
            backend="local",
            store_path=str(root / "store.json"),
            object_store=str(root / "objects"),
            queue_tenant="t-worker",
            session_secret="test-secret",
            require_session=False,
        )
        with srv as facade:
            facade.tools._grounded_provider_factory = lambda: _QuoteReader(limit=1)
            yield facade

    runtime_mod = SimpleNamespace(ROOT=root, STATE=state, TENANT="t-worker", USER="jake", open_facade=_open_facade)
    hook_mod = SimpleNamespace(adapter=lambda: SimpleNamespace(recover_completed=lambda max_sessions=8: {"recovered": 0}))
    auto_mod = SimpleNamespace(advance=lambda *args, **kwargs: {"ok": True})
    monkeypatch.setitem(sys.modules, "runtime", runtime_mod)
    monkeypatch.setitem(sys.modules, "hook", hook_mod)
    monkeypatch.setitem(sys.modules, "automatic_learning", auto_mod)

    with _open_facade() as facade:
        rt = facade.tools._learning_runtime()
        for idx in range(16):
            rt.observe_turn(
                "t-worker", "jake", f"s-{idx % 2}", f"Alpha{idx} uses Redis{idx}.", f"Noted Alpha{idx}."
            )
        for idx in range(16, 20):
            rt.observe_turn(
                "t-worker", "jake", f"s-{idx % 2}", f"Node{idx} uses PostgreSQL.", f"Noted Node{idx}."
            )
        mm = facade.tools.mental_model_create(
            "t-worker",
            "jake",
            name="Node DB",
            question="What does Node16 use?",
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        facade.tools.mental_model_schedule(
            "t-worker",
            "jake",
            mm["model_id"],
            interval_seconds=60,
            enabled=True,
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        mm_id = mm["model_id"]

    spec = importlib.util.spec_from_file_location("_test_codex_worker", repo / "integrations" / "codex" / "worker.py")
    assert spec is not None and spec.loader is not None
    worker_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker_mod)

    # Stop the worker after discovery and before its first claim. Simulate a
    # fresh process and inspect the persisted queue without executing a handler.
    with monkeypatch.context() as patch:
        def interrupt_before_claim(self):
            raise RuntimeError("interrupted before processing")
        patch.setattr(worker_mod.QueueWorker, "run_once", interrupt_before_claim)
        with pytest.raises(RuntimeError, match="interrupted before processing"):
            worker_mod.main()
    with _open_facade() as restarted:
        queued = [job for job in restarted.queue.jobs.values() if job.kind == CONSOLIDATE_EVIDENCE_JOB]
        watermark = json.loads((state / "consolidation-watermark.json").read_text())
        assert {cid for job in queued for cid in job.payload["source_evidence_cids"]} == set(watermark["enqueued_cids"])
        assert queued and all(job.status == "queued" for job in queued)

    worker_mod.main()
    status = json.loads((state / "worker-status.json").read_text(encoding="utf-8"))
    assert any(p["kind"] == CONSOLIDATE_EVIDENCE_JOB and p["status"] == "complete" for p in status["processed"])

    with _open_facade() as facade:
        assert isinstance(facade.queue, InProcessQueue)
        pending = [j for j in facade.queue.jobs.values() if j.kind == CONSOLIDATE_EVIDENCE_JOB and j.status == "queued"]
        assert pending, "Second batch of 4 turns must persist in InProcessQueue across worker ticks"
        obs = facade.engine.observation_list("t-worker", user_id="jake", status="active")
        assert obs
        mm_view = facade.tools.mental_model_get(
            "t-worker",
            "jake",
            mm_id,
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        assert mm_view["status"] == "ready"
        assert "postgresql" in str(mm_view.get("answer") or "").lower()

    worker_mod.main()
    with _open_facade() as facade:
        assert not [
            j
            for j in facade.queue.jobs.values()
            if j.kind == CONSOLIDATE_EVIDENCE_JOB and j.status in {"queued", "retry"}
        ]
        assert any(j.kind == CONSOLIDATE_SLEEP_JOB and j.status == "queued" for j in facade.queue.jobs.values())
        mm_view2 = facade.tools.mental_model_get(
            "t-worker",
            "jake",
            mm_id,
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        assert mm_view2["status"] in {"ready", "stale"}
        if mm_view2["status"] == "ready":
            assert "postgresql" in str(mm_view2.get("answer") or "").lower()

    worker_mod.main()
    with _open_facade() as facade:
        assert not [j for j in facade.queue.jobs.values() if j.status in {"queued", "retry"}]


def test_enqueue_host_consolidation_postgres_if_available(tmp_path):
    from datetime import UTC, datetime
    from uuid import uuid4
    from mnemosyne.consolidation import (
        CONSOLIDATE_EVIDENCE_JOB,
        CONSOLIDATE_SLEEP_JOB,
        enqueue_host_consolidation,
    )
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.queue import PostgresQueue, QueueWorker

    dsn = _postgres_dsn()
    tenant = f"host-cons-pg-{uuid4().hex}"
    engine = PostgresEngine(dsn, require_safe_role=True)
    queue = PostgresQueue(dsn, tenant_id=tenant, require_safe_role=True)
    try:
        rt = LearningRuntime(engine)
        rt.observe_turn(tenant, "jake", "pg-s1", "Orion uses PostgreSQL.", "Noted Orion.")
        rt.observe_turn(tenant, "jake", "pg-s2", "Orion uses CockroachDB.", "Noted switch.")
        ckpt = tmp_path / "pg-watermark.json"
        res = enqueue_host_consolidation(
            engine,
            queue,
            tenant_id=tenant,
            user_id="jake",
            checkpoint_path=ckpt,
            runtime=rt,
            sleep_turn_threshold=2,
            now=datetime.now(UTC),
        )
        assert res["enqueued_cids"] == 2
        assert res["evidence_jobs"] == 1
        assert res["sleep_enqueued"] is True

        handlers = RuntimeJobHandlers(engine, queue, gate_cases=[])
        q_worker = QueueWorker(queue, handlers.handlers())
        processed = []
        while (job := q_worker.run_once()) is not None:
            processed.append((job.kind, job.status))
        assert (CONSOLIDATE_EVIDENCE_JOB, "complete") in processed
        assert (CONSOLIDATE_SLEEP_JOB, "complete") in processed

        obs = engine.observation_list(tenant, user_id="jake", subject="orion", status="all")
        assert any(o.status == "superseded" for o in obs)
        assert any(o.status == "active" and "cockroachdb" in o.content.lower() for o in obs)
        audit = engine.export_tenant(tenant)["audit_log"]
        assert any((row.get("op") or row.get("operation")) == "sleep_consolidation" for row in audit)
    finally:
        engine.close_connections()


def test_enqueue_host_consolidation_multipage_pending_cids_no_orphans(tmp_path):
    from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB, enqueue_host_consolidation
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.queue import InProcessQueue, SqliteQueue
    from mnemosyne.sqlite_engine import SqliteEngine

    local_dir = tmp_path / "local_mp"
    local_dir.mkdir(parents=True, exist_ok=True)
    local_eng = LocalMemoryEngine(local_dir / "store.json")
    try:
        local_q = InProcessQueue()
        local_cids = {
            _private_turn(local_eng, "t-mp", "jake", f"LocalService{i} uses Postgres{i}.")
            for i in range(10)
        }
        ckpt_local = local_dir / "wm.json"
        for _ in range(12):
            enqueue_host_consolidation(
                local_eng,
                local_q,
                tenant_id="t-mp",
                user_id="jake",
                checkpoint_path=ckpt_local,
                runtime=None,
                scan_limit=4,
                max_batch_size=2,
                max_batches_per_tick=1,
                sleep_turn_threshold=100,
            )
        enqueued_local = [
            cid
            for j in local_q.jobs.values()
            if j.kind == CONSOLIDATE_EVIDENCE_JOB
            for cid in j.payload["source_evidence_cids"]
        ]
        assert len(enqueued_local) == len(set(enqueued_local)) == 10
        assert set(enqueued_local) == local_cids
        idle_local = enqueue_host_consolidation(
            local_eng,
            local_q,
            tenant_id="t-mp",
            user_id="jake",
            checkpoint_path=ckpt_local,
            runtime=None,
            scan_limit=4,
            max_batch_size=2,
            max_batches_per_tick=1,
            sleep_turn_threshold=100,
        )
        assert idle_local["discovered"] == 0
        assert idle_local["enqueued_cids"] == 0
        assert idle_local["scanning"] is False
    finally:
        local_eng.close()

    sql_dir = tmp_path / "sql_mp"
    sql_dir.mkdir(parents=True, exist_ok=True)
    sql_eng = SqliteEngine(sql_dir / "db")
    try:
        sql_q = SqliteQueue(sql_dir / "db", tenant_id="t-mp-sql")
        sql_cids = {
            _private_turn(sql_eng, "t-mp-sql", "jake", f"SqliteService{i} uses Redis{i}.")
            for i in range(8)
        }
        ckpt_sql = sql_dir / "wm.json"
        for _ in range(10):
            enqueue_host_consolidation(
                sql_eng,
                sql_q,
                tenant_id="t-mp-sql",
                user_id="jake",
                checkpoint_path=ckpt_sql,
                runtime=None,
                scan_limit=5,
                max_batch_size=3,
                max_batches_per_tick=1,
                sleep_turn_threshold=100,
            )
        enqueued_sql = [
            cid
            for j in sql_q.jobs.values()
            if j.kind == CONSOLIDATE_EVIDENCE_JOB
            for cid in j.payload["source_evidence_cids"]
        ]
        assert len(enqueued_sql) == len(set(enqueued_sql)) == 8
        assert set(enqueued_sql) == sql_cids
    finally:
        sql_eng.close()


def test_enqueue_host_consolidation_local_reopen_revision_collision_and_multiuser_sleep(tmp_path):
    from datetime import UTC, datetime
    from mnemosyne.consolidation import CONSOLIDATE_SLEEP_JOB, enqueue_host_consolidation
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.queue import InProcessQueue

    store_path = tmp_path / "reopen.json"
    ckpt = tmp_path / "wm.json"
    q = InProcessQueue()

    eng1 = LocalMemoryEngine(store_path)
    try:
        cid1 = _private_turn(eng1, "t-reopen", "alice", "Alpha uses PostgreSQL.")
        res1 = enqueue_host_consolidation(
            eng1,
            q,
            tenant_id="t-reopen",
            user_id="alice",
            checkpoint_path=ckpt,
            runtime=None,
            sleep_turn_threshold=1,
            now=datetime(2026, 11, 21, 10, 0, tzinfo=UTC),
        )
        assert res1["discovered"] == 1
        assert res1["enqueued_cids"] == 1
        assert res1["last_revision"] == 1
    finally:
        eng1.close()

    eng2 = LocalMemoryEngine(store_path)
    try:
        cid2 = _private_turn(eng2, "t-reopen", "alice", "Beta uses SQLite.")
        assert eng2.mental_model_source_revision("t-reopen") == 1
        res2 = enqueue_host_consolidation(
            eng2,
            q,
            tenant_id="t-reopen",
            user_id="alice",
            checkpoint_path=ckpt,
            runtime=None,
            sleep_turn_threshold=10,
            now=datetime(2026, 11, 21, 10, 1, tzinfo=UTC),
        )
        assert res2["discovered"] == 1
        assert res2["enqueued_cids"] == 1
        all_enqueued = {c for j in q.jobs.values() for c in j.payload.get("source_evidence_cids", [])}
        assert {cid1, cid2} <= all_enqueued

        res2_idle = enqueue_host_consolidation(
            eng2,
            q,
            tenant_id="t-reopen",
            user_id="alice",
            checkpoint_path=ckpt,
            runtime=None,
            sleep_turn_threshold=10,
            now=datetime(2026, 11, 21, 10, 2, tzinfo=UTC),
        )
        assert res2_idle["discovered"] == 0
        assert res2_idle["enqueued_cids"] == 0

        ckpt_bob = tmp_path / "wm-bob.json"
        _private_turn(eng2, "t-reopen", "bob", "Gamma uses DuckDB.")
        res_bob = enqueue_host_consolidation(
            eng2,
            q,
            tenant_id="t-reopen",
            user_id="bob",
            checkpoint_path=ckpt_bob,
            runtime=None,
            sleep_turn_threshold=1,
            now=datetime(2026, 11, 21, 10, 3, tzinfo=UTC),
        )
        assert res_bob["sleep_enqueued"] is True
        sleep_users = {
            j.payload.get("user_id")
            for j in q.jobs.values()
            if j.kind == CONSOLIDATE_SLEEP_JOB and j.status == "queued"
        }
        assert sleep_users == {"alice", "bob"}
    finally:
        eng2.close()


@pytest.mark.parametrize("backend,n_turns", [("local", 2), ("sqlite", 4)])
def test_multiturn_consolidation_mental_model(tmp_path, monkeypatch, backend, n_turns):
    import contextlib
    import importlib.util
    import sys
    from pathlib import Path
    from mnemosyne.mcp_server import MnemosyneMcpServer

    repo = Path(__file__).resolve().parents[1]

    work = tmp_path / f"{backend}_{n_turns}"
    root = work / "host"
    state = work / "state"
    (root / "codex").mkdir(parents=True)
    state.mkdir(parents=True)
    tenant = f"t-mt-{backend}-{n_turns}"

    @contextlib.contextmanager
    def _open_facade(b=backend, r=root, t=tenant):
        kwargs = {
            "backend": b,
            "object_store": str(r / "objects"),
            "queue_tenant": t,
            "session_secret": "test-secret",
            "require_session": False,
        }
        if b == "local":
            kwargs["store_path"] = str(r / "store.json")
        else:
            kwargs["store_path"] = str(r / "db")
        srv = MnemosyneMcpServer(**kwargs)
        with srv as facade:
            facade.tools._grounded_provider_factory = _apollo_reader
            yield facade

    runtime_mod = SimpleNamespace(ROOT=root, STATE=state, TENANT=tenant, USER="jake", open_facade=_open_facade)
    hook_mod = SimpleNamespace(adapter=lambda: SimpleNamespace(recover_completed=lambda max_sessions=8: {"recovered": 0}))
    auto_mod = SimpleNamespace(advance=lambda *args, **kwargs: {"ok": True})
    monkeypatch.setitem(sys.modules, "runtime", runtime_mod)
    monkeypatch.setitem(sys.modules, "hook", hook_mod)
    monkeypatch.setitem(sys.modules, "automatic_learning", auto_mod)

    with _open_facade() as facade:
        rt = facade.tools._learning_runtime()
        rt.observe_turn(tenant, "jake", "s1", "Apollo uses PostgreSQL.", "Noted PostgreSQL.")
        rt.observe_turn(tenant, "jake", "s2", "Apollo runs on Kubernetes.", "Noted Kubernetes.")
        if n_turns >= 4:
            rt.observe_turn(tenant, "jake", "s3", "Beacon uses Redis.", "Noted Redis.")
            rt.observe_turn(tenant, "jake", "s4", "Apollo prefers PostgreSQL.", "Noted preference.")
        mm = facade.tools.mental_model_create(
            tenant,
            "jake",
            name="Apollo DB",
            question="What database does Apollo use?",
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        facade.tools.mental_model_schedule(
            tenant,
            "jake",
            mm["model_id"],
            interval_seconds=60,
            enabled=True,
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        mm_id = mm["model_id"]

    spec = importlib.util.spec_from_file_location(
        f"_test_codex_worker_{backend}_{n_turns}", repo / "integrations" / "codex" / "worker.py"
    )
    assert spec is not None and spec.loader is not None
    worker_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker_mod)
    worker_mod.main()

    with _open_facade() as facade:
        mm_view = facade.tools.mental_model_get(
            tenant,
            "jake",
            mm_id,
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        assert mm_view["status"] == "ready", f"{backend} {n_turns}-turn abstained: {mm_view}"
        assert mm_view["answer"] == "PostgreSQL"
        (cid,) = mm_view["claims"][0]["evidence_cids"]
        assert facade.engine.get_evidence(tenant, cid).actor == "user"


def test_postgres_mental_model_cites_both_user_statements_in_an_open_conflict(tmp_path):
    from uuid import uuid4
    from mnemosyne.consolidation import enqueue_host_consolidation
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.mental_model_refresh import MentalModelRefreshWorker
    from mnemosyne.mental_models import AnswerReadContext, MentalModelService
    from mnemosyne.queue import QueueWorker

    dsn = _postgres_dsn()
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.queue import PostgresQueue

    pg_tenant = f"mt-pg-{uuid4().hex}"
    pg = PostgresEngine(dsn, require_safe_role=True)
    try:
        pg_q = PostgresQueue(dsn, tenant_id=pg_tenant, require_safe_role=True)
        rt = LearningRuntime(pg)
        rt.observe_turn(pg_tenant, "jake", "pg-1", "Apollo uses PostgreSQL.", "Noted PostgreSQL.")
        rt.observe_turn(pg_tenant, "jake", "pg-2", "Apollo uses SQLite.", "Noted SQLite.")

        svc = MentalModelService(pg, provider_factory=_apollo_reader)
        ctx = AnswerReadContext(
            tenant_id=pg_tenant, user_id="jake", role="operator", max_trust_tier=pg.policy.max_trust_tier
        )
        mm = svc.create(ctx, name="Apollo PG", question="What database does Apollo use?")
        svc.schedule(ctx, mm["model_id"], interval_seconds=60, enabled=True)

        enqueue_host_consolidation(
            pg,
            pg_q,
            tenant_id=pg_tenant,
            user_id="jake",
            checkpoint_path=tmp_path / "pg-mt-wm.json",
            runtime=rt,
            sleep_turn_threshold=10,
        )
        handlers = RuntimeJobHandlers(pg, pg_q, gate_cases=[])
        q_worker = QueueWorker(pg_q, handlers.handlers())
        while (job := q_worker.run_once()) is not None:
            assert job.status == "complete"

        refresh_report = MentalModelRefreshWorker(svc, ctx, max_batch=1, check_changes=True).run_once()
        assert refresh_report["refreshed"] >= 1
        mm_after = svc.get(ctx, mm["model_id"])
        assert mm_after["status"] == "ready"
        assert set(mm_after["answer"].split()) == {"PostgreSQL", "SQLite"}
        claims = mm_after["claims"]
        cited = [pg.get_evidence(pg_tenant, cid) for claim in claims for cid in claim["evidence_cids"]]
        assert len(cited) == 2 and all(row.actor == "user" for row in cited)
        assert {row.content for row in cited} == {"Apollo uses PostgreSQL.", "Apollo uses SQLite."}

        exported = pg.export_tenant(pg_tenant)
        contradictions = exported.get("contradictions", [])
        assert any(c.get("status") == "open" for c in contradictions), (
            f"Expected open ATMS contradiction on PostgresEngine, got {contradictions}"
        )
        all_obs = pg.observation_list(pg_tenant, user_id="jake", subject="apollo", status="all")
        assert any(o.status == "superseded" for o in all_obs)
        assert any(o.status == "active" and "sqlite" in o.content.lower() for o in all_obs)
    finally:
        pg.close_connections()


def test_observation_assertion_contradiction_fallback_unit_unbounded_and_custody():
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Assertion, Contradiction

    engine = LocalMemoryEngine()
    try:
        tenant = "t-fallback-unit"
        for idx in range(4150):
            engine.upsert_assertion(
                Assertion(
                    id=f"00000000-0000-4000-8000-{idx:012x}",
                    tenant_id=tenant,
                    user_id="alice",
                    subject=f"Filler{idx}",
                    predicate="uses",
                    object="Nothing",
                    status="active",
                    access_policy={"tenant": tenant, "allow_principals": ["alice"]},
                )
            )
        cid1 = _private_turn(engine, tenant, "alice", "Apollo uses PostgreSQL.")
        cid2 = _private_turn(engine, tenant, "alice", "Apollo uses SQLite.")
        a1 = seed_assertion(
            engine, tenant, "Apollo", "uses", "PostgreSQL",
            id="ffffffff-ffff-4000-8000-000000000001", user_id="alice", source_evidence_cids=[cid1],
            status="superseded", access_policy={"tenant": tenant, "allow_principals": ["alice"]},
        )
        a2 = seed_assertion(
            engine, tenant, "Apollo", "uses", "SQLite",
            id="ffffffff-ffff-4000-8000-000000000002", user_id="alice", source_evidence_cids=[cid2],
            status="active", access_policy={"tenant": tenant, "allow_principals": ["alice"]},
        )

        orig_add = engine.add_contradiction
        orig_citing = engine.assertions_citing

        def _fk_add(contra: Contradiction) -> str:
            known = {a.id for a in engine.assertions.values()}
            if contra.a not in known or contra.b not in known:
                raise RuntimeError("FK violation: assertions(id)")
            return orig_add(contra)

        engine.add_contradiction = _fk_add  # type: ignore[method-assign]
        engine.assertions_citing = None  # type: ignore[assignment]
        try:
            worker = ConsolidationWorker(engine, gate_cases=[], consolidation_min_steps=0)
            obs1 = _quoted_observation(tenant, "alice", "apollo", "uses", "Apollo uses PostgreSQL", cid1)
            obs2 = _quoted_observation(tenant, "alice", "apollo", "uses", "Apollo uses SQLite", cid2)
            worker._record_observation_assertion_contradiction(
                add_contra=_fk_add,
                tenant_id=tenant,
                branch="main",
                owner_id="alice",
                subject_key="apollo",
                topic_key="uses",
                existing_obs=obs1,
                reconciled=obs2,
            )
            contras = engine.export_tenant(tenant)["contradictions"]
            assert any(c["a"] == a1 and c["b"] == a2 and c["status"] == "open" for c in contras)

            cid3 = _private_turn(engine, tenant, "alice", "Orion runs on AWS.")
            cid4 = _private_turn(engine, tenant, "alice", "Orion runs on GCP.")
            obs3 = _quoted_observation(tenant, "alice", "orion", "runs_on", "Orion runs on AWS", cid3)
            obs4 = _quoted_observation(tenant, "alice", "orion", "runs_on", "Orion runs on GCP", cid4)
            worker._record_observation_assertion_contradiction(
                add_contra=_fk_add,
                tenant_id=tenant,
                branch="main",
                owner_id="alice",
                subject_key="orion",
                topic_key="runs_on",
                existing_obs=obs3,
                reconciled=obs4,
            )
            orion_assertions = [
                a for a in engine.assertions.values() if a.tenant_id == tenant and a.subject.lower() == "orion"
            ]
            assert len(orion_assertions) == 2
            statuses = {a.status for a in orion_assertions}
            assert statuses == {"superseded", "contested"}
            assert "active" not in statuses
            contras = engine.export_tenant(tenant)["contradictions"]
            orion_ids = {a.id for a in orion_assertions}
            assert any(c["a"] in orion_ids and c["b"] in orion_ids and c["status"] == "open" for c in contras)

            cid5 = _private_turn(engine, tenant, "alice", "Nova is built with FastAPI.")
            cid6 = _private_turn(engine, tenant, "alice", "Nova is built with Django.")
            assert engine.forget(tenant, cid5, requested_by="operator")["erased"] is True
            before_count = len(engine.export_tenant(tenant)["contradictions"])
            worker._record_observation_assertion_contradiction(
                add_contra=_fk_add,
                tenant_id=tenant,
                branch="main",
                owner_id="alice",
                subject_key="nova",
                topic_key="is_built_with",
                existing_obs=_quoted_observation(
                    tenant, "alice", "nova", "is_built_with", "Nova is built with FastAPI", cid5,
                ),
                reconciled=_quoted_observation(
                    tenant, "alice", "nova", "is_built_with", "Nova is built with Django", cid6,
                ),
            )
            assert len(engine.export_tenant(tenant)["contradictions"]) == before_count
            assert not [
                a for a in engine.assertions.values() if a.tenant_id == tenant and a.subject.lower() == "nova"
            ]
        finally:
            engine.add_contradiction = orig_add  # type: ignore[method-assign]
            engine.assertions_citing = orig_citing  # type: ignore[method-assign]
    finally:
        engine.close()


def test_postgres_atms_contradictions_non_uses_raw_append_and_beyond_4096(tmp_path):
    from uuid import uuid4
    from mnemosyne.consolidation import enqueue_host_consolidation
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.mental_model_refresh import MentalModelRefreshWorker
    from mnemosyne.mental_models import AnswerReadContext, MentalModelService
    from mnemosyne.postgres_engine import PostgresEngine, _stable_uuid
    from mnemosyne.queue import PostgresQueue, QueueWorker

    dsn = _postgres_dsn()

    tenant = f"pg-atms-nonuses-{uuid4().hex}"
    pg = PostgresEngine(dsn, require_safe_role=True)
    pg_q = PostgresQueue(dsn, tenant_id=tenant, require_safe_role=True)
    try:
        rt = LearningRuntime(pg)
        rt.observe_turn(tenant, "alice", "s1", "Apollo prefers PostgreSQL.", "Noted.")
        rt.observe_turn(tenant, "alice", "s2", "Apollo prefers SQLite.", "Noted.")
        rt.observe_turn(tenant, "alice", "s3", "Atlas is a monolith.", "Noted.")
        rt.observe_turn(tenant, "alice", "s4", "Atlas is a microservice.", "Noted.")
        rt.observe_turn(tenant, "alice", "s5", "Orion runs on AWS.", "Noted.")
        rt.observe_turn(tenant, "alice", "s6", "Orion runs on GCP.", "Noted.")
        c_helios_1 = _private_turn(pg, tenant, "alice", "Helios uses Kafka.")
        c_helios_2 = _private_turn(pg, tenant, "alice", "Helios uses RabbitMQ.")

        svc = MentalModelService(pg, provider_factory=lambda: _QuoteReader((
            "GCP", "AWS", "SQLite", "PostgreSQL", "microservice", "monolith", "RabbitMQ", "Kafka",
        )))
        ctx = AnswerReadContext(
            tenant_id=tenant, user_id="alice", role="operator", max_trust_tier=pg.policy.max_trust_tier
        )
        mm = svc.create(ctx, name="Orion Infra", question="What cloud does Orion run on?")
        svc.schedule(ctx, mm["model_id"], interval_seconds=60, enabled=True)

        enqueue_host_consolidation(
            pg,
            pg_q,
            tenant_id=tenant,
            user_id="alice",
            checkpoint_path=tmp_path / "pg-nonuses-wm.json",
            runtime=rt,
            sleep_turn_threshold=100,
        )
        handlers = RuntimeJobHandlers(pg, pg_q, gate_cases=[])
        q_worker = QueueWorker(pg_q, handlers.handlers())
        while (job := q_worker.run_once()) is not None:
            assert job.status == "complete"

        exported = pg.export_tenant(tenant)
        contras = [c for c in exported.get("contradictions", []) if c.get("status") == "open"]
        assert len(contras) == 4, (
            f"Expected 4 open contradictions (prefers, is_a, runs_on, raw uses), got {contras}"
        )
        assertions_by_id = {row["id"]: row for row in exported.get("assertions", [])}
        for c in contras:
            a_row = assertions_by_id[c["a"]]
            b_row = assertions_by_id[c["b"]]
            assert a_row["status"] == "superseded"
            assert b_row["status"] == "contested"
            assert a_row["source_evidence_cids"]
            assert b_row["source_evidence_cids"]
            assert a_row["status"] != "active" and b_row["status"] != "active"
        helios_rows = [
            row
            for row in assertions_by_id.values()
            if str(row.get("subject") or "").lower() == "helios"
        ]
        assert {row["status"] for row in helios_rows} == {"superseded", "contested"}
        assert {cid for row in helios_rows for cid in row["source_evidence_cids"]} == {c_helios_1, c_helios_2}

        refresh_report = MentalModelRefreshWorker(svc, ctx, max_batch=1, check_changes=True).run_once()
        assert refresh_report["refreshed"] >= 1
        mm_after = svc.get(ctx, mm["model_id"])
        assert mm_after["status"] == "ready"
        assert "gcp" in str(mm_after.get("answer") or "").lower()
    finally:
        pg.close_connections()

    big_tenant = f"pg-atms-4200-{uuid4().hex}"
    pg_big = PostgresEngine(dsn, require_safe_role=True)
    pg_big_q = PostgresQueue(dsn, tenant_id=big_tenant, require_safe_role=True)
    try:
        tag = uuid4().hex[:8]
        pg_big.ensure_tenant_and_branch(big_tenant, "main")
        db_tenant = _stable_uuid("tenant", big_tenant)
        db_alice = _stable_uuid("user", "alice")
        with pg_big.connect() as conn:
            with conn.cursor() as cur:
                pg_big._set_tenant(cur, db_tenant)
                cur.execute(
                    """
                    INSERT INTO assertions (
                      id, tenant_id, user_id, branch, subject, predicate, object,
                      confidence, status, access_policy
                    )
                    SELECT
                      ('00000000-' || %s || '-' || %s || '-8000-' || lpad(to_hex(gs), 12, '0'))::uuid,
                      %s,
                      %s,
                      'main',
                      'Filler' || gs::text,
                      'uses',
                      'Nothing',
                      0.7,
                      'active',
                      %s
                    FROM generate_series(0, 4199) AS gs
                    """,
                    (
                        tag[:4],
                        tag[4:8],
                        db_tenant,
                        db_alice,
                        pg_big._jsonb({"tenant": big_tenant, "allow_principals": ["alice"]}),
                    ),
                )
        rt_big = LearningRuntime(pg_big)
        rt_big.observe_turn(big_tenant, "alice", "b1", "Apollo uses PostgreSQL.", "Noted.")
        rt_big.observe_turn(big_tenant, "alice", "b2", "Apollo uses SQLite.", "Noted.")
        enqueue_host_consolidation(
            pg_big,
            pg_big_q,
            tenant_id=big_tenant,
            user_id="alice",
            checkpoint_path=tmp_path / "pg-4200-wm.json",
            runtime=rt_big,
            sleep_turn_threshold=100,
        )
        handlers_big = RuntimeJobHandlers(pg_big, pg_big_q, gate_cases=[])
        q_big_worker = QueueWorker(pg_big_q, handlers_big.handlers())
        while (job := q_big_worker.run_once()) is not None:
            assert job.status == "complete"

        exported_big = pg_big.export_tenant(big_tenant)
        assert len(exported_big.get("assertions", [])) >= 4202
        big_contras = [c for c in exported_big.get("contradictions", []) if c.get("status") == "open"]
        assert len(big_contras) >= 1, (
            f"Expected open ATMS contradiction with >4,096 assertions, got {big_contras}"
        )
    finally:
        pg_big.close_connections()


def test_observation_custody_and_citing_scan_skip_unit():
    from datetime import timedelta
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Contradiction, utc_now

    engine = LocalMemoryEngine()
    try:
        tenant = "t-custody-unit"
        past_iso = (utc_now() - timedelta(days=2)).isoformat()
        c_ok = _private_turn(engine, tenant, "alice", "Rigel runs on AWS.")
        c_alice_bob_pol = seed_evidence(
            engine, tenant, "alice", "Rigel runs on GCP.",
            source_type="learning_turn", trust_tier=1,
            access_policy={"tenant": tenant, "allow_principals": ["bob"]},
        )
        c_unowned_bob_pol = seed_evidence(
            engine, tenant, None, "Rigel runs on Azure.",
            source_type="learning_turn", trust_tier=1,
            access_policy={"tenant": tenant, "allow_principals": ["bob"]},
        )
        c_restricted = seed_evidence(
            engine, tenant, "alice", "Rigel runs on Fly.",
            source_type="learning_turn", trust_tier=1,
            access_policy={"tenant": tenant, "allow_principals": ["alice"], "restricted": True},
        )
        c_s4 = _private_turn(engine, tenant, "alice", "Rigel runs on Heroku.", sensitivity=4)
        c_expired = seed_evidence(
            engine, tenant, "alice", "Rigel runs on Render.",
            source_type="learning_turn", trust_tier=1,
            access_policy={"tenant": tenant, "allow_principals": ["alice"], "expires_at": past_iso},
        )
        worker = ConsolidationWorker(engine, gate_cases=[], consolidation_min_steps=0)
        _run_batch(worker, tenant, "alice", [c_ok], passes=_OBSERVATION_PASSES)
        _run_batch(
            worker, tenant, "alice", [c_alice_bob_pol, c_unowned_bob_pol, c_restricted, c_s4, c_expired],
            passes=_OBSERVATION_PASSES,
        )
        obs_all = engine.observation_list(tenant, user_id="alice", subject="rigel", status="all")
        assert len(obs_all) == 1
        assert obs_all[0].status == "active"
        assert "aws" in obs_all[0].content.lower()
        assert obs_all[0].access_policy.get("allow_principals") == ["alice"]
        assert not engine.export_tenant(tenant)["assertions"]
        assert not engine.export_tenant(tenant)["contradictions"]

        orig_add = engine.add_contradiction

        def _fk_add(contra: Contradiction) -> str:
            known = {a.id for a in engine.assertions.values()}
            if contra.a not in known or contra.b not in known:
                raise RuntimeError("FK violation: assertions(id)")
            return orig_add(contra)

        engine.add_contradiction = _fk_add  # type: ignore[method-assign]
        try:
            obs_ok = obs_all[0]
            for bad_cid, bad_user, bad_policy, bad_text in (
                (c_alice_bob_pol, "alice", {"tenant": tenant, "allow_principals": ["bob"]}, "Rigel runs on GCP"),
                (c_unowned_bob_pol, None, {"tenant": tenant, "allow_principals": ["bob"]}, "Rigel runs on Azure"),
                (
                    c_restricted,
                    "alice",
                    {"tenant": tenant, "allow_principals": ["alice"], "restricted": True},
                    "Rigel runs on Fly",
                ),
                (c_s4, "alice", {"tenant": tenant, "allow_principals": ["alice"]}, "Rigel runs on Heroku"),
                (
                    c_expired,
                    "alice",
                    {"tenant": tenant, "allow_principals": ["alice"], "expires_at": past_iso},
                    "Rigel runs on Render",
                ),
            ):
                worker._record_observation_assertion_contradiction(
                    add_contra=_fk_add,
                    tenant_id=tenant,
                    branch="main",
                    owner_id="alice",
                    subject_key="rigel",
                    topic_key="runs_on",
                    existing_obs=obs_ok,
                    reconciled=_quoted_observation(
                        tenant, bad_user, "rigel", "runs_on", bad_text, bad_cid,
                        quote=bad_text + ".", access_policy=bad_policy,
                    ),
                )
            assert not engine.export_tenant(tenant)["assertions"]
            assert not engine.export_tenant(tenant)["contradictions"]

            c_bob_ok = _private_turn(engine, tenant, "bob", "Rigel runs on Nomad.")
            worker._record_observation_assertion_contradiction(
                add_contra=_fk_add,
                tenant_id=tenant,
                branch="main",
                owner_id="",
                subject_key="rigel",
                topic_key="runs_on",
                existing_obs=obs_ok,
                reconciled=_quoted_observation(
                    tenant, "bob", "rigel", "runs_on", "Rigel runs on Nomad", c_bob_ok,
                    access_policy={"tenant": tenant, "allow_principals": ["bob"]},
                ),
            )
            assert not engine.export_tenant(tenant)["assertions"]
            assert not engine.export_tenant(tenant)["contradictions"]

            c_ok2 = _private_turn(engine, tenant, "alice", "Rigel runs on DigitalOcean.")
            unowned_a = seed_assertion(
                engine, tenant, "Rigel", "runs on", "DigitalOcean",
                id="11111111-1111-4000-8000-000000000001", user_id=None, source_evidence_cids=[c_ok2],
                status="active", access_policy={"tenant": tenant},
            )
            restr_a = seed_assertion(
                engine, tenant, "Rigel", "runs on", "DigitalOcean",
                id="11111111-1111-4000-8000-000000000002", user_id="alice", source_evidence_cids=[c_ok2],
                status="active",
                access_policy={"tenant": tenant, "allow_principals": ["alice"], "restricted": True},
            )
            s4_a = seed_assertion(
                engine, tenant, "Rigel", "runs on", "DigitalOcean",
                id="11111111-1111-4000-8000-000000000003", user_id="alice", source_evidence_cids=[c_ok2],
                status="active", sensitivity=4,
                access_policy={"tenant": tenant, "allow_principals": ["alice"]},
            )

            batch_calls = 0
            orig_batch = engine.knowledge_source_batch

            def _counting_batch(*args, **kwargs):
                nonlocal batch_calls
                batch_calls += 1
                return orig_batch(*args, **kwargs)

            engine.knowledge_source_batch = _counting_batch  # type: ignore[method-assign]
            try:
                worker._record_observation_assertion_contradiction(
                    add_contra=_fk_add,
                    tenant_id=tenant,
                    branch="main",
                    owner_id="alice",
                    subject_key="rigel",
                    topic_key="runs_on",
                    existing_obs=obs_ok,
                    reconciled=_quoted_observation(
                        tenant, "alice", "rigel", "runs_on", "Rigel runs on DigitalOcean", c_ok2,
                        access_policy={"tenant": tenant, "allow_principals": ["alice"]},
                    ),
                )
            finally:
                engine.knowledge_source_batch = orig_batch  # type: ignore[method-assign]

            assert batch_calls == 0, "knowledge_source_batch must be skipped when assertions_citing is callable"
            contras = engine.export_tenant(tenant)["contradictions"]
            assert len(contras) == 1
            assert contras[0]["a"] not in {unowned_a, restr_a, s4_a}
            assert contras[0]["b"] not in {unowned_a, restr_a, s4_a}
            for row in engine.export_tenant(tenant)["assertions"]:
                if row["id"] in {contras[0]["a"], contras[0]["b"]}:
                    assert row["access_policy"].get("allow_principals") == ["alice"]
        finally:
            engine.add_contradiction = orig_add  # type: ignore[method-assign]
    finally:
        engine.close()


def test_postgres_atms_three_turn_chains_abc_and_aba_and_custody(tmp_path):
    """Live PG regression: A->B->C intermediate supersession + retrieve(), A->B->A 2 contradictions, and custody rejection."""
    from uuid import uuid4
    from mnemosyne.consolidation import ConsolidationWorker, enqueue_host_consolidation
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.queue import PostgresQueue, QueueWorker

    dsn = _postgres_dsn()

    tenant_abc = f"pg-atms-abc-{uuid4().hex}"
    pg = PostgresEngine(dsn, require_safe_role=True)
    pg_q = PostgresQueue(dsn, tenant_id=tenant_abc, require_safe_role=True)
    try:
        rt = LearningRuntime(pg)
        handlers = RuntimeJobHandlers(pg, pg_q, gate_cases=[])
        q_worker = QueueWorker(pg_q, handlers.handlers())
        wm_path = tmp_path / "pg-abc-wm.json"

        for idx, stmt in enumerate(("Orion runs on AWS.", "Orion runs on GCP.", "Orion runs on Azure."), start=1):
            rt.observe_turn(tenant_abc, "alice", f"s-orion-{idx}", stmt, "Noted.")
            enqueue_host_consolidation(
                pg, pg_q, tenant_id=tenant_abc, user_id="alice",
                checkpoint_path=wm_path, runtime=rt, sleep_turn_threshold=100,
            )
            while (job := q_worker.run_once()) is not None:
                assert job.status == "complete"

        rt.observe_turn(tenant_abc, "alice", "s-nova-1", "Nova is built with Flask.", "Noted.")
        rt.observe_turn(tenant_abc, "alice", "s-nova-2", "Nova is built with FastAPI.", "Noted.")
        rt.observe_turn(tenant_abc, "alice", "s-nova-3", "Nova is built with Django.", "Noted.")
        enqueue_host_consolidation(
            pg, pg_q, tenant_id=tenant_abc, user_id="alice",
            checkpoint_path=wm_path, runtime=rt, sleep_turn_threshold=100,
        )
        while (job := q_worker.run_once()) is not None:
            assert job.status == "complete"

        exported = pg.export_tenant(tenant_abc)
        assertions = exported.get("assertions", [])
        contras = [c for c in exported.get("contradictions", []) if c.get("status") == "open"]
        assert len(contras) == 4, f"Expected 4 open contradictions (2 for Orion, 2 for Nova), got {contras}"

        for subj_name, expected_chain in (
            ("orion", ("AWS", "GCP", "Azure")),
            ("nova", ("Flask", "FastAPI", "Django")),
        ):
            subj_rows = [a for a in assertions if str(a.get("subject") or "").lower() == subj_name]
            by_obj = {}
            for row in subj_rows:
                for token in expected_chain:
                    if token.lower() in str(row.get("object") or "").lower():
                        by_obj[token] = row
            assert set(by_obj) == set(expected_chain), f"Missing assertions for {subj_name}: {subj_rows}"
            a_row, b_row, c_row = by_obj[expected_chain[0]], by_obj[expected_chain[1]], by_obj[expected_chain[2]]
            assert a_row["status"] == "superseded"
            assert a_row["superseded_by"] == b_row["id"]
            assert a_row["valid_to"] is not None and a_row["valid_to"] > a_row["valid_from"]
            assert b_row["status"] == "superseded"
            assert b_row["superseded_by"] == c_row["id"]
            assert b_row["valid_to"] is not None and b_row["valid_to"] > b_row["valid_from"]
            assert c_row["status"] == "contested"
            assert c_row["superseded_by"] is None
            assert c_row["valid_to"] is None

        res = pg.retrieve(
            "What cloud does Orion run on?",
            tenant_abc,
            branch="main",
            filt={"tenant_id": tenant_abc, "user_id": "alice", "principal": "alice", "role": "reader"},
        )
        assertion_hits = [h for h in res.hits if h.kind == "assertion"]
        assert not any("gcp" in h.text.lower() for h in assertion_hits), (
            f"Superseded intermediate assertion leaked into retrieve(): {assertion_hits}"
        )
        assert not any("aws" in h.text.lower() for h in assertion_hits)
    finally:
        pg.close_connections()

    tenant_aba = f"pg-atms-aba-{uuid4().hex}"
    pg2 = PostgresEngine(dsn, require_safe_role=True)
    pg2_q = PostgresQueue(dsn, tenant_id=tenant_aba, require_safe_role=True)
    try:
        rt2 = LearningRuntime(pg2)
        handlers2 = RuntimeJobHandlers(pg2, pg2_q, gate_cases=[])
        q2_worker = QueueWorker(pg2_q, handlers2.handlers())
        wm2_path = tmp_path / "pg-aba-wm.json"

        for idx, stmt in enumerate(("Orion runs on AWS.", "Orion runs on GCP.", "Orion runs on AWS!"), start=1):
            rt2.observe_turn(tenant_aba, "alice", f"s-aba-{idx}", stmt, "Noted.")
            enqueue_host_consolidation(
                pg2, pg2_q, tenant_id=tenant_aba, user_id="alice",
                checkpoint_path=wm2_path, runtime=rt2, sleep_turn_threshold=100,
            )
            while (job := q2_worker.run_once()) is not None:
                assert job.status == "complete"

        exp_aba = pg2.export_tenant(tenant_aba)
        contras_aba = [c for c in exp_aba.get("contradictions", []) if c.get("status") == "open"]
        assert len(contras_aba) == 2, f"Expected 2 open contradictions on A->B->A, got {contras_aba}"
        asserts_aba = exp_aba.get("assertions", [])
        assert len(asserts_aba) == 3
        assert sum(1 for a in asserts_aba if a["status"] == "superseded") == 2
        assert sum(1 for a in asserts_aba if a["status"] == "contested") == 1
        assert all(a["status"] != "active" for a in asserts_aba)
    finally:
        pg2.close_connections()

    tenant_cust = f"pg-atms-cust-{uuid4().hex}"
    pg3 = PostgresEngine(dsn, require_safe_role=True)
    try:
        c_ok = _private_turn(pg3, tenant_cust, "alice", "Rigel runs on AWS.")
        c_restr = seed_evidence(
            pg3, tenant_cust, "alice", "Rigel runs on GCP.",
            source_type="learning_turn", trust_tier=1,
            access_policy={"tenant": tenant_cust, "allow_principals": ["alice"], "restricted": True},
        )
        c_bob_pol = seed_evidence(
            pg3, tenant_cust, "alice", "Rigel runs on Azure.",
            source_type="learning_turn", trust_tier=1,
            access_policy={"tenant": tenant_cust, "allow_principals": ["bob"]},
        )
        cw = ConsolidationWorker(pg3, gate_cases=[], consolidation_min_steps=0)
        _run_batch(cw, tenant_cust, "alice", [c_ok], passes=_OBSERVATION_PASSES)
        _run_batch(cw, tenant_cust, "alice", [c_restr, c_bob_pol], passes=_OBSERVATION_PASSES)
        exp_cust = pg3.export_tenant(tenant_cust)
        obs_cust = pg3.observation_list(tenant_cust, user_id="alice", subject="rigel", status="all")
        assert len(obs_cust) == 1
        assert obs_cust[0].status == "active"
        assert "aws" in obs_cust[0].content.lower()
        assert obs_cust[0].access_policy.get("allow_principals") == ["alice"]
        assert not exp_cust.get("assertions")
        assert not exp_cust.get("contradictions")
    finally:
        pg3.close_connections()


def test_observation_best_pair_and_preexisting_restricted_custody_unit():
    """Unit regression: best_pair custody bypass, pre-existing restricted obs protection, and same-batch A->B->A non-absorption."""
    from datetime import UTC, datetime, timedelta
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.engine import LocalMemoryEngine

    engine = LocalMemoryEngine()
    try:
        tenant = "t-bestpair-restr-unit"
        c1 = _private_turn(engine, tenant, "alice", "Deneb runs on AWS.")
        c2 = _private_turn(engine, tenant, "alice", "Deneb runs on GCP.")
        a1 = seed_assertion(
            engine, tenant, "Deneb", "runs on", "AWS",
            id="22222222-2222-4000-8000-000000000001", user_id="alice", source_evidence_cids=[c1],
            status="contested", access_policy={"tenant": tenant, "allow_principals": ["alice"]},
        )
        seed_assertion(
            engine, tenant, "Deneb", "runs on", "GCP",
            id="22222222-2222-4000-8000-000000000002", user_id="alice", source_evidence_cids=[c2],
            status="active", access_policy={"tenant": tenant, "allow_principals": ["alice"]},
        )
        obs1 = _quoted_observation(
            tenant, "alice", "deneb", "runs_on", "Deneb runs on AWS", c1,
            access_policy={"tenant": tenant, "allow_principals": ["alice"]},
        )
        before_a1 = next(row for row in engine.export_tenant(tenant)["assertions"] if row["id"] == a1)
        worker = ConsolidationWorker(engine, gate_cases=[], consolidation_min_steps=0)
        worker._record_observation_assertion_contradiction(
            add_contra=engine.add_contradiction,
            tenant_id=tenant,
            branch="main",
            owner_id="alice",
            subject_key="deneb",
            topic_key="runs_on",
            existing_obs=obs1,
            reconciled=_quoted_observation(
                tenant, "bob", "deneb", "runs_on", "Deneb runs on GCP", c2,
                access_policy={"tenant": tenant, "restricted": True},
            ),
        )
        assert not engine.export_tenant(tenant)["contradictions"]
        deneb_a1 = next(row for row in engine.export_tenant(tenant)["assertions"] if row["id"] == a1)
        assert deneb_a1["status"] == before_a1["status"]
        assert deneb_a1["superseded_by"] == before_a1["superseded_by"]

        c_restr_seed = _private_turn(engine, tenant, "alice", "Altair runs on AWS.")
        c_unrestr_turn = _private_turn(engine, tenant, "alice", "Altair runs on GCP.")
        restr_obs = _quoted_observation(
            tenant, "alice", "altair", "runs_on", "Altair runs on AWS", c_restr_seed,
            access_policy={"tenant": tenant, "allow_principals": ["alice"], "restricted": True},
        )
        engine.observation_upsert(restr_obs, branch="main")
        _run_batch(worker, tenant, "alice", [c_unrestr_turn], passes=_OBSERVATION_PASSES)
        altair_obs = engine.observation_list(tenant, user_id="alice", subject="altair", status="all")
        assert len(altair_obs) == 1
        assert altair_obs[0].observation_id == restr_obs.observation_id
        assert altair_obs[0].status == "active"
        assert altair_obs[0].access_policy.get("restricted") is True

        t0 = datetime(2026, 11, 21, 15, 0, tzinfo=UTC)
        c_a1 = _private_turn(engine, tenant, "alice", "Vega runs on AWS.", created_at=t0)
        c_b1 = _private_turn(engine, tenant, "alice", "Vega runs on GCP.", created_at=t0 + timedelta(seconds=1))
        c_a2 = _private_turn(engine, tenant, "alice", "Vega runs on AWS!", created_at=t0 + timedelta(seconds=2))
        _run_batch(worker, tenant, "alice", [c_a1, c_b1, c_a2], passes=_OBSERVATION_PASSES)
        vega_obs = engine.observation_list(tenant, user_id="alice", subject="vega", status="all")
        assert len(vega_obs) == 3
        for obs in vega_obs:
            assert len(obs.source_evidence_cids) == 1
        active_vega = [o for o in vega_obs if o.status == "active"]
        assert len(active_vega) == 1
        assert active_vega[0].source_evidence_cids == [c_a2]
    finally:
        engine.close()


def test_postgres_atms_buffered_and_same_batch_oscillating_chains_and_custody(tmp_path):
    """Live PG regression: buffered/split-batch A->B->A, same-batch A->B->A / A->B->A->C / A->B->C->A, and best_pair/restricted custody."""
    from uuid import uuid4
    from mnemosyne.consolidation import ConsolidationWorker, enqueue_host_consolidation
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.queue import PostgresQueue, QueueWorker

    dsn = _postgres_dsn()

    def _assert_acyclic_chain(
        exported: dict,
        *,
        subject_prefix: str,
        expected_objects: tuple[str, ...],
        expected_open_contras: int,
    ) -> str:
        assertions = [
            row
            for row in exported.get("assertions", [])
            if str(row.get("subject") or "").lower() == subject_prefix.lower()
        ]
        assert len(assertions) == len(expected_objects), (
            f"Expected {len(expected_objects)} assertions for {subject_prefix}, got {assertions}"
        )
        contras = [c for c in exported.get("contradictions", []) if c.get("status") == "open"]
        subj_ids = {row["id"] for row in assertions}
        subj_contras = [c for c in contras if c["a"] in subj_ids or c["b"] in subj_ids]
        assert len(subj_contras) == expected_open_contras, (
            f"Expected {expected_open_contras} open contradictions for {subject_prefix}, got {subj_contras}"
        )
        sup_rows = [row for row in assertions if row["status"] == "superseded"]
        con_rows = [row for row in assertions if row["status"] == "contested"]
        act_rows = [row for row in assertions if row["status"] == "active"]
        assert len(sup_rows) == len(expected_objects) - 1
        assert len(con_rows) == 1
        assert len(act_rows) == 0
        latest = con_rows[0]
        assert latest["valid_to"] is None
        assert latest["superseded_by"] is None
        assert expected_objects[-1].lower() in str(latest.get("object") or "").lower()

        by_id = {row["id"]: row for row in assertions}
        for row in sup_rows:
            assert row["valid_to"] is not None and row["valid_to"] > row["valid_from"]
            assert row["superseded_by"] in by_id and row["superseded_by"] != row["id"]

        referenced = {row["superseded_by"] for row in sup_rows if row.get("superseded_by")}
        roots = [row for row in assertions if row["id"] not in referenced]
        assert len(roots) == 1, f"Expected single root in acyclic chain, got {roots} ({assertions})"
        curr = roots[0]
        visited: list[str] = []
        for idx, expected_tok in enumerate(expected_objects):
            assert curr["id"] not in visited, f"Cycle detected in superseded_by: {assertions}"
            visited.append(curr["id"])
            assert expected_tok.lower() in str(curr.get("object") or "").lower(), (
                f"Step {idx} expected {expected_tok!r}, got {curr}"
            )
            nxt = curr.get("superseded_by")
            if idx < len(expected_objects) - 1:
                assert curr["status"] == "superseded"
                assert nxt is not None
                curr = by_id[nxt]
            else:
                assert curr["status"] == "contested"
                assert nxt is None
        return latest["id"]

    for mode_name, max_bs, max_ticks in (("single_batch", 16, 1), ("split_batch", 2, 1)):
        tenant = f"pg-vega-{mode_name}-{uuid4().hex}"
        pg = PostgresEngine(dsn, require_safe_role=True)
        pg_q = PostgresQueue(dsn, tenant_id=tenant, require_safe_role=True)
        try:
            rt = LearningRuntime(pg)
            rt.observe_turn(tenant, "alice", f"s-{mode_name}-1", "Vega runs on AWS.", "Noted.")
            rt.observe_turn(tenant, "alice", f"s-{mode_name}-2", "Vega runs on GCP.", "Noted.")
            rt.observe_turn(tenant, "alice", f"s-{mode_name}-3", "Vega runs on AWS!", "Noted.")

            handlers = RuntimeJobHandlers(pg, pg_q, gate_cases=[])
            q_worker = QueueWorker(pg_q, handlers.handlers())
            ckpt = tmp_path / f"pg-vega-{mode_name}-wm.json"
            for _ in range(4):
                enqueue_host_consolidation(
                    pg,
                    pg_q,
                    tenant_id=tenant,
                    user_id="alice",
                    checkpoint_path=ckpt,
                    runtime=rt,
                    max_batch_size=max_bs,
                    max_batches_per_tick=max_ticks,
                    sleep_turn_threshold=100,
                )
                while (job := q_worker.run_once()) is not None:
                    assert job.status == "complete"

            exported = pg.export_tenant(tenant)
            latest_id = _assert_acyclic_chain(
                exported,
                subject_prefix="vega",
                expected_objects=("AWS", "GCP", "AWS"),
                expected_open_contras=2,
            )
            res = pg.retrieve(
                "What cloud does Vega run on?",
                tenant,
                branch="main",
                filt={"tenant_id": tenant, "user_id": "alice", "principal": "alice", "role": "reader"},
            )
            assertion_hits = [h for h in res.hits if h.kind == "assertion"]
            assert any(h.id == latest_id and "aws" in h.text.lower() for h in assertion_hits), (
                f"Expected latest contested AWS assertion {latest_id} in retrieve(): {assertion_hits}"
            )
            assert not any("gcp" in h.text.lower() for h in assertion_hits)
            active_vega_pg = pg.observation_list(tenant, user_id="alice", subject="vega", status="active")
            assert len(active_vega_pg) == 1
            assert "aws" in active_vega_pg[0].content.lower()
            assert len(active_vega_pg[0].source_evidence_cids) == 1
        finally:
            pg.close_connections()

    tenant_batch = f"pg-batch-osc-{uuid4().hex}"
    pg_b = PostgresEngine(dsn, require_safe_role=True)
    try:
        cw = ConsolidationWorker(pg_b, gate_cases=[], consolidation_min_steps=0)
        for subj, stmts, expected_objs, expected_contras in (
            ("Orion", ("Orion runs on AWS.", "Orion runs on GCP.", "Orion runs on AWS!"), ("AWS", "GCP", "AWS"), 2),
            (
                "Rigel",
                ("Rigel runs on AWS.", "Rigel runs on GCP.", "Rigel runs on AWS!", "Rigel runs on Azure."),
                ("AWS", "GCP", "AWS", "Azure"),
                3,
            ),
            (
                "Lyra",
                ("Lyra runs on AWS.", "Lyra runs on GCP.", "Lyra runs on Azure.", "Lyra runs on AWS!"),
                ("AWS", "GCP", "Azure", "AWS"),
                3,
            ),
        ):
            cids = [
                _private_turn(pg_b, tenant_batch, "alice", stmt)
                for stmt in stmts
            ]
            _run_batch(cw, tenant_batch, "alice", cids, passes=_OBSERVATION_PASSES)
            exported_b = pg_b.export_tenant(tenant_batch)
            latest_subj_id = _assert_acyclic_chain(
                exported_b,
                subject_prefix=subj,
                expected_objects=expected_objs,
                expected_open_contras=expected_contras,
            )
            res_subj = pg_b.retrieve(
                f"What cloud does {subj} run on?",
                tenant_batch,
                branch="main",
                filt={"tenant_id": tenant_batch, "user_id": "alice", "principal": "alice", "role": "reader"},
            )
            a_hits = [h for h in res_subj.hits if h.kind == "assertion" and subj.lower() in h.text.lower()]
            assert [h.id for h in a_hits] == [latest_subj_id]
    finally:
        pg_b.close_connections()

    tenant_c = f"pg-bestpair-restr-{uuid4().hex}"
    pg_c = PostgresEngine(dsn, require_safe_role=True)
    try:
        c1 = _private_turn(pg_c, tenant_c, "alice", "Deneb runs on AWS.")
        c2 = _private_turn(pg_c, tenant_c, "alice", "Deneb runs on GCP.")
        seed_assertion(
            pg_c, tenant_c, "Deneb", "runs on", "AWS",
            id=str(uuid4()), user_id="alice", source_evidence_cids=[c1], status="contested",
            access_policy={"tenant": tenant_c, "allow_principals": ["alice"]},
        )
        seed_assertion(
            pg_c, tenant_c, "Deneb", "runs on", "GCP",
            id=str(uuid4()), user_id="alice", source_evidence_cids=[c2], status="active",
            access_policy={"tenant": tenant_c, "allow_principals": ["alice"]},
        )
        cw_c = ConsolidationWorker(pg_c, gate_cases=[], consolidation_min_steps=0)
        cw_c._record_observation_assertion_contradiction(
            add_contra=pg_c.add_contradiction,
            tenant_id=tenant_c,
            branch="main",
            owner_id="alice",
            subject_key="deneb",
            topic_key="runs_on",
            existing_obs=_quoted_observation(
                tenant_c, "alice", "deneb", "runs_on", "Deneb runs on AWS", c1,
                access_policy={"tenant": tenant_c, "allow_principals": ["alice"]},
            ),
            reconciled=_quoted_observation(
                tenant_c, "bob", "deneb", "runs_on", "Deneb runs on GCP", c2,
                access_policy={"tenant": tenant_c, "restricted": True},
            ),
        )
        assert not pg_c.export_tenant(tenant_c).get("contradictions")

        c_alt_seed = _private_turn(pg_c, tenant_c, "alice", "Altair runs on AWS.")
        c_alt_turn = _private_turn(pg_c, tenant_c, "alice", "Altair runs on GCP.")
        restr_obs_pg = _quoted_observation(
            tenant_c, "alice", "altair", "runs_on", "Altair runs on AWS", c_alt_seed,
            access_policy={"tenant": tenant_c, "allow_principals": ["alice"], "restricted": True},
        )
        pg_c.observation_upsert(restr_obs_pg, branch="main")
        _run_batch(cw_c, tenant_c, "alice", [c_alt_turn], passes=_OBSERVATION_PASSES)
        alt_obs = pg_c.observation_list(tenant_c, user_id="alice", subject="altair", status="all")
        assert len(alt_obs) == 1
        assert alt_obs[0].observation_id == restr_obs_pg.observation_id
        assert alt_obs[0].status == "active"
        assert alt_obs[0].access_policy.get("restricted") is True
    finally:
        pg_c.close_connections()


def test_consolidation_worker_grounded_provider_factory_refresh_mental_models(tmp_path):
    from mnemosyne.answering import AnswerReadContext
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mental_models import MentalModelService
    from mnemosyne.sqlite_engine import SqliteEngine

    for backend in ("local", "sqlite"):
        eng = (
            LocalMemoryEngine(tmp_path / f"{backend}_mm.json")
            if backend == "local"
            else SqliteEngine(tmp_path / f"{backend}_mm_db")
        )
        try:
            tenant = f"t-mm-gpf-{backend}"
            svc = MentalModelService(eng, provider_factory=lambda: _QuoteReader(whole_line=True))
            assert not hasattr(eng, "provider_factory")
            ctx = AnswerReadContext(
                tenant_id=tenant, user_id="jake", role="operator", max_trust_tier=eng.policy.max_trust_tier
            )
            mm = svc.create(ctx, name="Storage Engine", question="What database does Orion use?")
            cid = _private_turn(eng, tenant, "jake", "Orion uses PostgreSQL.")
            worker = ConsolidationWorker(
                eng,
                gate_cases=[],
                consolidation_min_steps=0,
                grounded_provider_factory=lambda: _QuoteReader(whole_line=True),
            )
            run_res = worker.run_queue_payload(
                {
                    "tenant_id": tenant,
                    "user_id": "jake",
                    "branch": "main",
                    "trigger": "ingest",
                    "source_evidence_cids": [cid],
                    "refresh_mental_models": True,
                }
            )
            mm_passes = [p for p in run_res.pass_results if p.get("name") == "mental_model_refresh"]
            assert mm_passes and mm_passes[0]["status"] == "complete"
            details = mm_passes[0]["details"]
            assert details["refreshed_count"] >= 1
            assert mm["model_id"] in details["affected_model_ids"]
            refreshed = svc.get(ctx, mm["model_id"])
            assert refreshed["status"] == "ready"
            assert "postgresql" in str(refreshed.get("answer") or "").lower()
        finally:
            eng.close()


def test_classify_reconciliation_mode_mixed_naive_aware_and_evolved_atms_unit():
    from datetime import UTC, datetime, timedelta
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Contradiction, Evidence
    from mnemosyne.observations import Observation

    engine = LocalMemoryEngine()
    try:
        tenant = "t-naive-aware-unit"
        aware_old = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        naive_new = datetime(2026, 11, 21, 13, 0)
        aware_newer = datetime(2026, 11, 21, 14, 0, tzinfo=UTC)

        existing_obs = Observation(
            tenant_id=tenant,
            user_id="alice",
            subject="orion",
            topic="runs_on",
            content="Orion runs on GCP",
            updated_at=aware_old,
        )
        incoming_obs = Observation(
            tenant_id=tenant,
            user_id="alice",
            subject="orion",
            topic="runs_on",
            content="Orion runs on Azure",
        )
        ev_naive = Evidence(
            tenant_id=tenant,
            user_id="alice",
            actor="user",
            source_type="learning_turn",
            content="Orion runs on Azure now.",
            created_at=naive_new,
        )
        ev_aware = Evidence(
            tenant_id=tenant,
            user_id="alice",
            actor="user",
            source_type="learning_turn",
            content="Confirmed Orion runs on Azure.",
            created_at=aware_newer,
        )
        mode_mixed = ConsolidationWorker._classify_observation_reconciliation_mode(
            existing_obs, incoming_obs, [ev_naive, ev_aware]
        )
        assert mode_mixed == "supersede_evolved"
        mode_naive_only = ConsolidationWorker._classify_observation_reconciliation_mode(
            existing_obs, incoming_obs, [ev_naive]
        )
        assert mode_naive_only == "supersede_evolved"

        worker = ConsolidationWorker(engine, gate_cases=[], consolidation_min_steps=0)
        base_utc = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
        c1 = _private_turn(
            engine, tenant, "alice", "Vega runs on AWS.",
            created_at=base_utc.astimezone().replace(tzinfo=None),
        )
        c2 = _private_turn(engine, tenant, "alice", "Vega runs on GCP.", created_at=base_utc + timedelta(hours=1))
        c3 = _private_turn(
            engine, tenant, "alice", "Vega runs on AWS!",
            created_at=(base_utc + timedelta(hours=2)).astimezone().replace(tzinfo=None),
        )
        for cid in (c1, c2, c3):
            _run_batch(worker, tenant, "alice", [cid], passes=_OBSERVATION_PASSES)
        vega_obs = engine.observation_list(tenant, user_id="alice", subject="vega", status="all")
        assert len(vega_obs) == 3
        active_vega = [o for o in vega_obs if o.status == "active"]
        assert len(active_vega) == 1
        assert active_vega[0].source_evidence_cids == [c3]

        c_ev1 = _private_turn(
            engine, tenant, "alice", "Rigel runs on AWS.",
            created_at=datetime(2026, 11, 21, 10, 0),
        )
        _run_batch(worker, tenant, "alice", [c_ev1], passes=_OBSERVATION_PASSES)
        future_naive = datetime.now() + timedelta(minutes=5)
        c_ev2 = _private_turn(engine, tenant, "alice", "Rigel runs on Azure now.", created_at=future_naive)
        _run_batch(worker, tenant, "alice", [c_ev2], passes=_OBSERVATION_PASSES)
        rigel_obs = engine.observation_list(tenant, user_id="alice", subject="rigel", status="all")
        assert len(rigel_obs) == 2
        assert [o.status for o in rigel_obs if o.source_evidence_cids == [c_ev1]] == ["superseded"]
        assert [o.status for o in rigel_obs if o.source_evidence_cids == [c_ev2]] == ["active"]

        class _NoCitingProxy:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                if name == "assertions_citing":
                    raise AttributeError(name)
                return getattr(self._inner, name)

        tenant_fb = "t-evolved-atms-fallback"
        c_fb1 = _private_turn(engine, tenant_fb, "alice", "Altair runs on AWS.")
        c_fb2 = _private_turn(engine, tenant_fb, "alice", "Altair runs on GCP.")
        c_fb3 = _private_turn(engine, tenant_fb, "alice", "Altair runs on Azure now.")
        obs_fb1 = _quoted_observation(
            tenant_fb, "alice", "altair", "runs_on", "Altair runs on AWS", c_fb1,
            status="superseded", access_policy={"tenant": tenant_fb, "allow_principals": ["alice"]},
        )
        obs_fb2 = _quoted_observation(
            tenant_fb, "alice", "altair", "runs_on", "Altair runs on GCP", c_fb2,
            status="superseded", access_policy={"tenant": tenant_fb, "allow_principals": ["alice"]},
        )
        obs_fb3 = _quoted_observation(
            tenant_fb, "alice", "altair", "runs_on", "Altair runs on Azure", c_fb3,
            quote="Altair runs on Azure now.", status="active",
            access_policy={"tenant": tenant_fb, "allow_principals": ["alice"]},
        )
        b_fb1 = seed_assertion(
            engine, tenant_fb, "Altair", "runs on", "AWS",
            id="33333333-3333-4000-8000-000000000001", user_id="alice",
            scope={"observation_id": obs_fb1.observation_id},
            calibration={"atms_observation_contradiction": True, "observation_id": obs_fb1.observation_id},
            source_evidence_cids=[c_fb1], status="superseded", valid_to=datetime.now(UTC),
            access_policy={"tenant": tenant_fb, "allow_principals": ["alice"]},
        )
        b_fb2 = seed_assertion(
            engine, tenant_fb, "Altair", "runs on", "GCP",
            id="33333333-3333-4000-8000-000000000002", user_id="alice",
            scope={"observation_id": obs_fb2.observation_id},
            calibration={"atms_observation_contradiction": True, "observation_id": obs_fb2.observation_id},
            source_evidence_cids=[c_fb2], status="contested",
            access_policy={"tenant": tenant_fb, "allow_principals": ["alice"]},
        )
        engine.add_contradiction(Contradiction(tenant_id=tenant_fb, a=b_fb1, b=b_fb2, status="open"))
        proxy_worker = ConsolidationWorker(_NoCitingProxy(engine), gate_cases=[], consolidation_min_steps=0)
        restricted_fb3 = _quoted_observation(
            tenant_fb, "alice", "altair", "runs_on", "Altair runs on Azure", c_fb3,
            quote="Altair runs on Azure now.", status="active",
            access_policy={"tenant": tenant_fb, "allow_principals": ["alice"], "restricted": True},
        )
        proxy_worker._reconcile_observation_atms_assertions(
            add_contra=None,
            tenant_id=tenant_fb,
            branch="main",
            owner_id="alice",
            subject_key="altair",
            topic_key="runs_on",
            existing_obs=obs_fb2,
            reconciled=restricted_fb3,
            evolved_only=True,
        )
        assert len(engine.export_tenant(tenant_fb)["assertions"]) == 2

        proxy_worker._reconcile_observation_atms_assertions(
            add_contra=None,
            tenant_id=tenant_fb,
            branch="main",
            owner_id="alice",
            subject_key="altair",
            topic_key="runs_on",
            existing_obs=obs_fb2,
            reconciled=obs_fb3,
            evolved_only=True,
        )
        exp_fb = engine.export_tenant(tenant_fb)
        assert len(exp_fb["contradictions"]) == 1
        assert len(exp_fb["assertions"]) == 3
        by_id = {row["id"]: row for row in exp_fb["assertions"]}
        b_fb3_rows = [row for row in exp_fb["assertions"] if row["scope"] == {"observation_id": obs_fb3.observation_id}]
        assert len(b_fb3_rows) == 1
        b_fb3_row = b_fb3_rows[0]
        assert b_fb3_row["status"] == "contested"
        assert b_fb3_row["calibration"].get("atms_observation_contradiction") is True
        assert by_id[b_fb2]["status"] == "superseded"
        assert by_id[b_fb2]["superseded_by"] == b_fb3_row["id"]
        assert by_id[b_fb2]["valid_to"] > by_id[b_fb2]["valid_from"]
    finally:
        engine.close()


def test_postgres_supersede_evolved_atms_lifecycle(tmp_path):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4
    from mnemosyne.consolidation import enqueue_host_consolidation
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.queue import PostgresQueue, QueueWorker

    dsn = _postgres_dsn()

    tenant = f"pg-evolved-atms-{uuid4().hex}"
    pg = PostgresEngine(dsn, require_safe_role=True)
    pg_q = PostgresQueue(dsn, tenant_id=tenant, require_safe_role=True)
    try:
        rt = LearningRuntime(pg)
        handlers = RuntimeJobHandlers(pg, pg_q, gate_cases=[])
        q_worker = QueueWorker(pg_q, handlers.handlers())
        ckpt = tmp_path / "pg-evolved-wm.json"
        t0 = datetime.now(UTC)

        def _turn_and_drain(content: str, created_at: datetime) -> None:
            _private_turn(pg, tenant, "alice", content, created_at=created_at)
            enqueue_host_consolidation(
                pg,
                pg_q,
                tenant_id=tenant,
                user_id="alice",
                checkpoint_path=ckpt,
                runtime=rt,
                sleep_turn_threshold=100,
            )
            while (job := q_worker.run_once()) is not None:
                assert job.status == "complete"

        _turn_and_drain("Orion runs on AWS.", t0)
        _turn_and_drain("Orion runs on GCP.", t0 + timedelta(seconds=5))
        obs2_rows = pg.observation_list(tenant, user_id="alice", subject="orion", status="active")
        assert len(obs2_rows) == 1
        _turn_and_drain("Orion runs on Azure now.", obs2_rows[0].updated_at + timedelta(seconds=5))

        exp3 = pg.export_tenant(tenant)
        open_contras_3 = [c for c in exp3.get("contradictions", []) if c.get("status") == "open"]
        assert len(open_contras_3) == 1
        obs3_list = pg.observation_list(tenant, user_id="alice", subject="orion", status="all")
        assert len(obs3_list) == 3
        assert [o.content for o in obs3_list if o.status == "active"] == ["Orion runs on Azure"]

        orion_asserts_3 = [
            row for row in exp3.get("assertions", []) if str(row.get("subject") or "").lower() == "orion"
        ]
        assert len(orion_asserts_3) == 3
        assert not [row for row in orion_asserts_3 if row["status"] == "active"]
        contested_3 = [row for row in orion_asserts_3 if row["status"] == "contested"]
        superseded_3 = [row for row in orion_asserts_3 if row["status"] == "superseded"]
        assert len(contested_3) == 1
        assert len(superseded_3) == 2
        b_azure = contested_3[0]
        assert "azure" in str(b_azure.get("object") or "").lower()
        assert b_azure["valid_to"] is None
        assert b_azure["superseded_by"] is None
        assert b_azure["calibration"].get("atms_observation_contradiction") is True
        b_gcp = next(row for row in superseded_3 if "gcp" in str(row.get("object") or "").lower())
        assert b_gcp["superseded_by"] == b_azure["id"]
        assert b_gcp["valid_to"] is not None and b_gcp["valid_to"] > b_gcp["valid_from"]

        res3 = pg.retrieve(
            "What cloud does Orion run on?",
            tenant,
            branch="main",
            filt={"tenant_id": tenant, "user_id": "alice", "principal": "alice", "role": "reader"},
        )
        a_hits_3 = [h for h in res3.hits if h.kind == "assertion"]
        assert any("azure" in h.text.lower() for h in a_hits_3), f"Expected Azure assertion in {a_hits_3}"
        assert not any("gcp" in h.text.lower() for h in a_hits_3), f"Stale GCP assertion leaked: {a_hits_3}"

        obs3_active = pg.observation_list(tenant, user_id="alice", subject="orion", status="active")
        assert len(obs3_active) == 1
        _turn_and_drain("Orion runs on AWS!", obs3_active[0].updated_at + timedelta(seconds=5))

        exp4 = pg.export_tenant(tenant)
        open_contras_4 = [c for c in exp4.get("contradictions", []) if c.get("status") == "open"]
        assert len(open_contras_4) == 2
        orion_asserts_4 = [
            row for row in exp4.get("assertions", []) if str(row.get("subject") or "").lower() == "orion"
        ]
        assert len(orion_asserts_4) == 4
        assert not [row for row in orion_asserts_4 if row["status"] == "active"]
        contested_4 = [row for row in orion_asserts_4 if row["status"] == "contested"]
        superseded_4 = [row for row in orion_asserts_4 if row["status"] == "superseded"]
        assert len(contested_4) == 1
        assert len(superseded_4) == 3
        b_aws2 = contested_4[0]
        assert "aws" in str(b_aws2.get("object") or "").lower()
        assert b_aws2["valid_to"] is None
        assert b_aws2["superseded_by"] is None
        by_id_4 = {row["id"]: row for row in orion_asserts_4}
        assert by_id_4[b_azure["id"]]["status"] == "superseded"
        assert by_id_4[b_azure["id"]]["superseded_by"] == b_aws2["id"]
        assert by_id_4[b_azure["id"]]["valid_to"] > by_id_4[b_azure["id"]]["valid_from"]

        res4 = pg.retrieve(
            "What cloud does Orion run on?",
            tenant,
            branch="main",
            filt={"tenant_id": tenant, "user_id": "alice", "principal": "alice", "role": "reader"},
        )
        a_hits_4 = [h for h in res4.hits if h.kind == "assertion"]
        assert any(h.id == b_aws2["id"] and "aws" in h.text.lower() for h in a_hits_4)
        assert not any("gcp" in h.text.lower() or "azure" in h.text.lower() for h in a_hits_4)
    finally:
        pg.close_connections()


def _mp_concurrent_enqueue_worker(db_dir: str, ckpt_path: str, tenant: str, user_id: str, barrier, out_q) -> None:
    from mnemosyne.consolidation import enqueue_host_consolidation
    from mnemosyne.queue import SqliteQueue
    from mnemosyne.sqlite_engine import SqliteEngine

    eng = SqliteEngine(db_dir)
    q = SqliteQueue(db_dir, tenant_id=tenant)
    try:
        barrier.wait(timeout=15)
        res = enqueue_host_consolidation(
            eng,
            q,
            tenant_id=tenant,
            user_id=user_id,
            checkpoint_path=ckpt_path,
            runtime=None,
            sleep_turn_threshold=100,
        )
        out_q.put(res)
    finally:
        eng.close()


def _mp_pg_race_worker(dsn, tenant, stagger_s, enqueue, barrier, out_q):
    import time
    from mnemosyne.consolidation import enqueue_host_consolidation
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.queue import PostgresQueue, QueueWorker

    if stagger_s > 0:
        time.sleep(stagger_s)
    pg = PostgresEngine(dsn, require_safe_role=True)
    pg_q = PostgresQueue(dsn, tenant_id=tenant, require_safe_role=True)
    try:
        handlers = RuntimeJobHandlers(pg, pg_q, gate_cases=[])
        qw = QueueWorker(pg_q, handlers.handlers())
        barrier.wait(timeout=20)
        enq_res = None
        if enqueue is not None:
            enq_res = enqueue_host_consolidation(
                pg, pg_q, tenant_id=tenant, user_id="alice", runtime=None,
                max_batches_per_tick=10, sleep_turn_threshold=100, **enqueue,
            )
        processed = []
        while (job := qw.run_once()) is not None:
            processed.append((job.id, job.kind, job.status, job.last_error))
        out_q.put({"enq": enq_res, "processed": processed})
    finally:
        pg.close_connections()


def test_enqueue_host_consolidation_50k_rollover_no_reenqueue_storm(tmp_path):
    """M2.4 regression: >50,000 watermark rollover never re-enqueues evicted old CIDs and never misses new CIDs."""
    import json
    from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB, enqueue_host_consolidation
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence
    from mnemosyne.queue import InProcessQueue, SqliteQueue
    from mnemosyne.sqlite_engine import SqliteEngine

    eng = LocalMemoryEngine()
    q = InProcessQueue()
    try:
        tenant = "t-50k-local"
        for i in range(50_020):
            ev = Evidence(
                tenant_id=tenant,
                user_id="alice",
                actor="user",
                source_type="learning_turn",
                content=f"Node{i} uses Postgres.",
                trust_tier=1,
                access_policy={"tenant": tenant, "allow_principals": ["alice"]},
                cid=f"cid-{i:06d}",
            )
            eng.evidence[(tenant, ev.cid, "main")] = ev
        eng._source_change_revision = 50_020

        ckpt = tmp_path / "wm-50k.json"
        for _ in range(7):
            enqueue_host_consolidation(
                eng,
                q,
                tenant_id=tenant,
                user_id="alice",
                checkpoint_path=ckpt,
                runtime=None,
                max_batch_size=1000,
                max_batches_per_tick=10,
                scan_limit=10_000,
                sleep_turn_threshold=100_000,
            )
        for job in q.jobs.values():
            job.status = "complete"

        wm_after_drain = json.loads(ckpt.read_text(encoding="utf-8"))
        assert len(wm_after_drain["enqueued_cids"]) == 50_000
        assert wm_after_drain["last_revision"] == eng.mental_model_source_revision(tenant)

        new_cid = "000000-new"
        eng.evidence[(tenant, new_cid, "main")] = Evidence(
            tenant_id=tenant,
            user_id="alice",
            actor="user",
            source_type="learning_turn",
            content="NodeNew uses DuckDB.",
            trust_tier=1,
            access_policy={"tenant": tenant, "allow_principals": ["alice"]},
            cid=new_cid,
        )
        eng._source_change_revision = 50_021
        res_after = enqueue_host_consolidation(
            eng,
            q,
            tenant_id=tenant,
            user_id="alice",
            checkpoint_path=ckpt,
            runtime=None,
            max_batch_size=1000,
            max_batches_per_tick=10,
            scan_limit=60_000,
            sleep_turn_threshold=100_000,
        )
        assert res_after["discovered"] == 1
        assert res_after["enqueued_cids"] == 1
        assert res_after["pending_cids"] == 0
        new_jobs = [j for j in q.jobs.values() if j.kind == CONSOLIDATE_EVIDENCE_JOB and j.status == "queued"]
        assert len(new_jobs) == 1
        assert new_jobs[0].payload["source_evidence_cids"] == [new_cid]
        wm_final = json.loads(ckpt.read_text(encoding="utf-8"))
        assert len(wm_final["enqueued_cids"]) == 50_000
    finally:
        eng.close()

    sql_dir = tmp_path / "sql-50k"
    sql_eng = SqliteEngine(sql_dir)
    sql_q = SqliteQueue(sql_dir, tenant_id="t-50k-sql")
    try:
        ev1 = _private_turn(sql_eng, "t-50k-sql", "alice", "SqlOld uses Redis.")
        synthetic_enq = [ev1] + [f"synthetic-cid-{i:06d}" for i in range(50_019)]
        ckpt_sql = sql_dir / "wm-sql-50k.json"
        ckpt_sql.write_text(
            json.dumps(
                {
                    "version": 1,
                    "scope": {"tenant_id": "t-50k-sql", "user_id": "alice", "branch": "main"},
                    "last_revision": sql_eng.mental_model_source_revision("t-50k-sql"),
                    "scan_revision": None,
                    "scanning": False,
                    "scan_cursor": "",
                    "pending_cids": [],
                    "enqueued_cids": synthetic_enq,
                    "recent_user_cids": [],
                    "sleep": {
                        "last_enqueued_at": None,
                        "anchor_at": None,
                        "last_fingerprint": None,
                        "turns_since_sleep": 0,
                        "tier_index": 0,
                    },
                }
            ),
            encoding="utf-8",
        )
        ev2 = _private_turn(sql_eng, "t-50k-sql", "alice", "SqlNew1 uses Postgres.")
        ev3 = _private_turn(sql_eng, "t-50k-sql", "alice", "SqlNew2 uses SQLite.")
        fake_rt = SimpleNamespace(
            writer=SimpleNamespace(
                read=lambda *_a, **_k: {
                    "episodes": {
                        "ep1": {
                            "id": "ep1",
                            "user_id": "alice",
                            "status": "open",
                            "created_at": "2026-11-21T10:00:00Z",
                            "source_cids": [ev1],
                        },
                        "ep2": {
                            "id": "ep2",
                            "user_id": "alice",
                            "status": "open",
                            "created_at": "2026-11-21T10:01:00Z",
                            "source_cids": [ev2],
                        },
                        "ep3": {
                            "id": "ep3",
                            "user_id": "alice",
                            "status": "open",
                            "created_at": "2026-11-21T10:02:00Z",
                            "source_cids": [ev3],
                        },
                    }
                }
            )
        )
        r1 = enqueue_host_consolidation(
            sql_eng,
            sql_q,
            tenant_id="t-50k-sql",
            user_id="alice",
            checkpoint_path=ckpt_sql,
            runtime=fake_rt,
            max_batch_size=1,
            max_batches_per_tick=1,
            sleep_turn_threshold=100_000,
        )
        assert r1["discovered"] == 2
        assert r1["enqueued_cids"] == 1
        assert r1["pending_cids"] == 1
        r2 = enqueue_host_consolidation(
            sql_eng,
            sql_q,
            tenant_id="t-50k-sql",
            user_id="alice",
            checkpoint_path=ckpt_sql,
            runtime=fake_rt,
            max_batch_size=1,
            max_batches_per_tick=1,
            sleep_turn_threshold=100_000,
        )
        assert r2["discovered"] == 0
        assert r2["enqueued_cids"] == 1
        assert r2["pending_cids"] == 0
        enqueued_sql = [c for j in sql_q.jobs.values() for c in j.payload["source_evidence_cids"]]
        assert set(enqueued_sql) == {ev2, ev3}
        assert ev1 not in enqueued_sql
        assert len(json.loads(ckpt_sql.read_text(encoding="utf-8"))["enqueued_cids"]) == 50_000
    finally:
        sql_eng.close()


def test_same_batch_historical_supersede_evolved(worker_store):
    """M2.4 regression: same-batch historical AWS->GCP->Azure now triggers supersede_evolved with standing >= 0.51."""
    from datetime import UTC, datetime
    from uuid import uuid4
    from mnemosyne.consolidation import ConsolidationWorker

    t1 = datetime(2026, 11, 21, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 21, 10, 0, 10, tzinfo=UTC)
    t3 = datetime(2026, 11, 21, 10, 0, 20, tzinfo=UTC)

    label, eng, reopen = worker_store
    tenant = f"t-hist-evolved-{label}-{uuid4().hex}"
    c1 = _private_turn(eng, tenant, "alice", "Orion runs on AWS.", created_at=t1)
    c2 = _private_turn(eng, tenant, "alice", "Orion runs on GCP.", created_at=t2)
    c3 = _private_turn(eng, tenant, "alice", "Orion runs on Azure now.", created_at=t3)
    worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)
    res = _run_batch(worker, tenant, "alice", [c1, c2, c3])
    obs_pass = next(p for p in res.pass_results if p["name"] == "observation_synthesizer")
    assert obs_pass["details"]["evolved"] >= 1, f"{label}: {obs_pass}"
    exp = eng.export_tenant(tenant)
    open_contras = [c for c in exp.get("contradictions", []) if c.get("status") == "open"]
    assert len(open_contras) == 1, f"{label}: {open_contras}"
    active_orion = eng.observation_list(tenant, user_id="alice", subject="orion", status="active")
    assert [o.content for o in active_orion] == ["Orion runs on Azure"]
    assert active_orion[0].standing >= 0.51, f"{label}: {active_orion[0]}"
    assert active_orion[0].authority is True, f"{label}: {active_orion[0]}"
    if label == "postgres":
        orion_asserts = [
            r for r in exp.get("assertions", []) if str(r.get("subject") or "").lower() == "orion"
        ]
        contested = [r for r in orion_asserts if r["status"] == "contested"]
        superseded = [r for r in orion_asserts if r["status"] == "superseded"]
        assert len(contested) == 1
        assert len(superseded) == 2
        b_azure = contested[0]
        b_gcp = next(r for r in superseded if "gcp" in str(r.get("object") or "").lower())
        assert b_gcp["superseded_by"] == b_azure["id"]

    c_eq1 = _private_turn(eng, tenant, "alice", "Deneb runs on AWS.", created_at=t1)
    c_eq2 = _private_turn(eng, tenant, "alice", "Deneb runs on Azure now.", created_at=t1)
    res_eq = _run_batch(worker, tenant, "alice", [c_eq1, c_eq2])
    obs_eq = next(p for p in res_eq.pass_results if p["name"] == "observation_synthesizer")
    assert obs_eq["details"]["evolved"] == 0
    assert obs_eq["details"]["contradictions"] == 1

    multi_tenant = f"t-multi-evolved-{label}-{uuid4().hex}"
    mc1 = _private_turn(eng, multi_tenant, "alice", "Orion runs on AWS.", created_at=t1)
    mc2 = _private_turn(eng, multi_tenant, "alice", "Orion runs on GCP.", created_at=t2)
    mc3 = _private_turn(eng, multi_tenant, "alice", "Orion runs on Azure now.", created_at=t3)
    for mcid in (mc1, mc2, mc3):
        _run_batch(worker, multi_tenant, "alice", [mcid])
    multi_active = eng.observation_list(multi_tenant, user_id="alice", subject="orion", status="active")
    assert [o.content for o in multi_active] == ["Orion runs on Azure"], f"{label}: {multi_active}"
    assert multi_active[0].standing >= 0.51, f"{label}: {multi_active[0]}"
    assert multi_active[0].authority is True, f"{label}: {multi_active[0]}"

    reloaded = reopen()
    active = reloaded.observation_list(multi_tenant, user_id="alice", subject="orion", status="active")
    assert len(active) == 1
    assert active[0].standing >= 0.51
    assert active[0].authority is True


def test_as_utc_dt_parity_and_malformed_inputs():
    """M2.4 regression: _as_utc_dt handles date, naive, aware and malformed inputs."""
    from datetime import UTC, date, datetime
    from mnemosyne.consolidation import ConsolidationWorker, _as_utc_dt
    from mnemosyne.models import Evidence
    from mnemosyne.observations import Observation

    assert _as_utc_dt(None) is None
    assert _as_utc_dt("") is None
    assert _as_utc_dt("not-a-date") is None
    assert _as_utc_dt(12345) is None
    assert _as_utc_dt(True) is None
    assert _as_utc_dt("2026-11-21T12:00:00Z") == datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
    assert _as_utc_dt("2026-11-21T12:00:00") == datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
    assert _as_utc_dt(date(2026, 11, 21)) == datetime(2026, 11, 21, 0, 0, tzinfo=UTC)
    naive_sample = datetime(2026, 11, 21, 10, 0, 0)
    assert _as_utc_dt(naive_sample) == naive_sample.astimezone(UTC)

    bad_ev = Evidence(
        tenant_id="t-bad",
        user_id="alice",
        actor="user",
        source_type="learning_turn",
        content="Orion runs on Azure now.",
    )
    object.__setattr__(bad_ev, "created_at", "not-a-date")
    assert (
        ConsolidationWorker._classify_observation_reconciliation_mode(
            Observation(tenant_id="t-bad", user_id="alice", subject="orion", topic="runs_on", content="Orion runs on GCP"),
            Observation(tenant_id="t-bad", user_id="alice", subject="orion", topic="runs_on", content="Orion runs on Azure"),
            [bad_ev],
        )
        == "auto"
    )



def test_observation_reconciliation_with_mixed_utc_and_local_times(worker_store):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4
    from mnemosyne.consolidation import ConsolidationWorker

    base_aware = datetime(2026, 11, 21, 18, 0, 0, tzinfo=UTC)
    t_local_1 = (base_aware + timedelta(minutes=1)).astimezone().replace(tzinfo=None)
    t_aware_2 = base_aware + timedelta(minutes=2)
    t_local_3 = (base_aware + timedelta(minutes=3)).astimezone().replace(tzinfo=None)

    label, eng, _ = worker_store
    tenant = f"t-naive-parity-{label}-{uuid4().hex}"
    c1 = _private_turn(eng, tenant, "alice", "Vega runs on AWS.", created_at=t_local_1)
    c2 = _private_turn(eng, tenant, "alice", "Vega runs on GCP.", created_at=t_aware_2)
    c3 = _private_turn(eng, tenant, "alice", "Vega runs on AWS!", created_at=t_local_3)
    worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)
    _run_batch(worker, tenant, "alice", [c1, c2, c3])
    vega_all = eng.observation_list(tenant, user_id="alice", subject="vega", status="all")
    assert len(vega_all) == 3, f"{label}: {vega_all}"
    active_vega = [o for o in vega_all if o.status == "active"]
    assert len(active_vega) == 1
    assert active_vega[0].source_evidence_cids == [c3]


def test_cross_batch_bob_robert_alias_reconciliation(worker_store):
    from uuid import uuid4
    from mnemosyne.consolidation import ConsolidationWorker, engine_unmerge_entity

    label, eng, _ = worker_store
    tenant = f"t-cross-alias-{label}-{uuid4().hex}"
    worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)
    c1 = _private_turn(eng, tenant, "alice", "Bob uses Python.", session_id="s1")
    c2 = _private_turn(eng, tenant, "alice", "Robert uses Python.", session_id="s2")
    _run_batch(worker, tenant, "alice", [c1, c2])
    c3 = _private_turn(eng, tenant, "alice", "Bob uses Go.", session_id="s3")
    _run_batch(worker, tenant, "alice", [c3])
    active_all = [
        o
        for o in eng.observation_list(tenant, user_id="alice", status="active")
        if o.topic == "uses"
    ]
    assert len(active_all) == 1, f"{label}: {active_all}"
    assert "go" in active_all[0].content.lower()

    c_bill = _private_turn(eng, tenant, "alice", "Bill likes Rust.", session_id="s4")
    _run_batch(worker, tenant, "alice", [c_bill])
    c_will = _private_turn(eng, tenant, "alice", "William likes Rust.", session_id="s5")
    _run_batch(worker, tenant, "alice", [c_will])
    bill_obs = [
        o
        for o in eng.observation_list(tenant, user_id="alice", status="active")
        if o.topic == "likes"
    ]
    assert len(bill_obs) == 1, f"{label}: {bill_obs}"
    assert bill_obs[0].independent_source_count >= 2

    eng.register_entity(tenant, "robert", alias="Bob", source_evidence_cids=[c1, c2])
    eng.register_entity(tenant, "robert", alias="Robert", source_evidence_cids=[c1, c2])
    engine_unmerge_entity(eng, tenant, "robert", split_canonical_key="bob")
    c_bob_pref = _private_turn(eng, tenant, "alice", "Bob prefers Zig.", session_id="s6")
    _run_batch(worker, tenant, "alice", [c_bob_pref])
    c_rob_pref = _private_turn(eng, tenant, "alice", "Robert prefers C.", session_id="s7")
    _run_batch(worker, tenant, "alice", [c_rob_pref])
    prefers_obs = [
        o
        for o in eng.observation_list(tenant, user_id="alice", status="active")
        if o.topic == "prefers"
    ]
    assert len(prefers_obs) == 2, f"{label}: {prefers_obs}"


def _race_workers(target, work):
    """Start independent processes together and fail on any lost result or crashed worker."""
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    barrier, output = ctx.Barrier(len(work)), ctx.Queue()
    processes = [ctx.Process(target=target, args=(*args, barrier, output)) for args in work]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=60)
            assert process.exitcode == 0
        return [output.get(timeout=5) for _ in work]
    finally:
        for process in processes:
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
        output.close()


def _pg_race(dsn, tenant, checkpoints, batch_size):
    results = _race_workers(_mp_pg_race_worker, [
        (dsn, tenant, 0.35 * idx, {"checkpoint_path": str(path), "max_batch_size": batch_size})
        for idx, path in enumerate(checkpoints)
    ])
    jobs = [job for row in results for job in row["processed"]]
    assert jobs and all(status == "complete" and error is None for _, _, status, error in jobs), jobs
    assert len({job[0] for job in jobs}) == len(jobs)
    return sorted(row["enq"]["enqueued_cids"] for row in results), len(jobs)


def test_shared_sqlite_checkpoint_enqueues_once(tmp_path):
    from mnemosyne.queue import SqliteQueue
    from mnemosyne.sqlite_engine import SqliteEngine

    db, checkpoint, tenant = tmp_path / "flock_db", tmp_path / "shared-wm.json", "t-flock-race"
    eng = SqliteEngine(db)
    try:
        for text in ("Vega runs on AWS.", "Vega runs on GCP."):
            _private_turn(eng, tenant, "alice", text)
    finally:
        eng.close()
    results = _race_workers(_mp_concurrent_enqueue_worker, [(str(db), str(checkpoint), tenant, "alice")] * 2)
    assert sorted(r["enqueued_cids"] for r in results) == [0, 2]
    assert len(SqliteQueue(db, tenant_id=tenant).list_jobs()) == 1


@pytest.mark.parametrize("path_name", ["project-memory.json", "worker-status.json"])
def test_concurrent_checkpoints_publish_whole_private_reports(tmp_path, monkeypatch, path_name):
    import json
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from mnemosyne._file_lock import write_private_json
    from mnemosyne.hosts.project_memory import _save_checkpoint

    save = _save_checkpoint if path_name == "project-memory.json" else write_private_json
    path = tmp_path / path_name
    save(path, {"old": True})
    reports = [{"index": i, "payload": str(i) * 4096} for i in range(4)]
    barrier = Barrier(len(reports))
    fsync = os.fsync
    flushed = []

    def sync(fd):
        fsync(fd)
        assert json.loads(path.read_text()) == {"old": True}
        flushed.append(os.fstat(fd).st_ino)
        barrier.wait(timeout=10)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=len(reports)) as pool:
        patch.setattr(os, "fsync", sync)
        list(pool.map(lambda report: save(path, report), reports))
    assert len(flushed) == len(reports)
    assert json.loads(path.read_text()) in reports
    if os.name == "posix":
        assert len(set(flushed)) == len(reports)
        assert path.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.iterdir()) == [path]


def test_failed_checkpoint_keeps_previous_report_and_removes_staging(tmp_path, monkeypatch):
    import os
    from mnemosyne._file_lock import write_private_json

    path = tmp_path / "worker-status.json"
    write_private_json(path, {"ok": True})
    previous = path.read_bytes()

    def fail(_):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="disk full"):
        write_private_json(path, {"ok": False})
    assert path.read_bytes() == previous and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("project, shared", [("Orion", False), ("Vega", True)])
def test_postgres_queue_race_has_one_active_observation(tmp_path, project, shared):
    from uuid import uuid4
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.queue import PostgresQueue

    dsn = _postgres_dsn()
    tenant = f"pg-race-{project.lower()}-{uuid4().hex}"
    services = ("AWS", "GCP") if shared else ("AWS", "GCP", "Azure")
    pg = PostgresEngine(dsn, require_safe_role=True)
    try:
        PostgresQueue(dsn, tenant_id=tenant, require_safe_role=True)
        for service in services:
            _private_turn(pg, tenant, "alice", f"{project} runs on {service}.")
    finally:
        pg.close_connections()

    paths = [tmp_path / "shared.json"] * 2 if shared else [tmp_path / f"worker-{i}.json" for i in range(2)]
    counts, jobs = _pg_race(dsn, tenant, paths, 16 if shared else 1)
    assert counts == ([0, 2] if shared else [3, 3])
    assert jobs == (1 if shared else 6)

    verify = PostgresEngine(dsn, require_safe_role=True)
    try:
        active = verify.observation_list(tenant, user_id="alice", subject=project.lower(), topic="runs_on", status="active")
        assert len(active) == 1, active
    finally:
        verify.close_connections()


def test_enqueue_host_consolidation_watermark_unlink_rediscovers_live_local_engine(tmp_path):
    """M2.4 regression: unlinking consolidation-watermark.json on a live LocalMemoryEngine invalidates cached scan revision."""
    from mnemosyne.consolidation import (
        _EPHEMERAL_ENGINE_SCAN_REVISIONS,
        enqueue_host_consolidation,
    )
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.queue import InProcessQueue

    eng = LocalMemoryEngine(tmp_path / "live_unlink.json")
    try:
        tenant = "t-live-unlink"
        cids = [
            _private_turn(eng, tenant, "alice", f"Service{i} runs on Postgres.")
            for i in range(3)
        ]
        ckpt = tmp_path / "consolidation-watermark.json"
        q1 = InProcessQueue()
        res1 = enqueue_host_consolidation(
            eng,
            q1,
            tenant_id=tenant,
            user_id="alice",
            checkpoint_path=ckpt,
            runtime=None,
            sleep_turn_threshold=100,
        )
        assert res1["discovered"] == 3
        assert res1["enqueued_cids"] == 3

        idle = enqueue_host_consolidation(
            eng,
            q1,
            tenant_id=tenant,
            user_id="alice",
            checkpoint_path=ckpt,
            runtime=None,
            sleep_turn_threshold=100,
        )
        assert idle["discovered"] == 0
        assert idle["enqueued_cids"] == 0

        ckpt.unlink()
        q2 = InProcessQueue()
        res2 = enqueue_host_consolidation(
            eng,
            q2,
            tenant_id=tenant,
            user_id="alice",
            checkpoint_path=ckpt,
            runtime=None,
            sleep_turn_threshold=100,
        )
        assert res2["discovered"] == 3
        assert res2["enqueued_cids"] == 3
        rediscovered = {
            c for job in q2.jobs.values() for c in job.payload.get("source_evidence_cids", [])
        }
        assert rediscovered == set(cids)

        ephemeral_keys = [k for k in _EPHEMERAL_ENGINE_SCAN_REVISIONS.get(eng, {}) if k[0] == tenant and k[1] == "main"]
        assert len(ephemeral_keys) == 1
        idle_after = enqueue_host_consolidation(
            eng,
            q2,
            tenant_id=tenant,
            user_id="alice",
            checkpoint_path=ckpt,
            runtime=None,
            sleep_turn_threshold=100,
        )
        assert idle_after["discovered"] == 0
        assert idle_after["enqueued_cids"] == 0
    finally:
        eng.close()


def test_cross_batch_alias_reconciliation_with_historical_superseded_row(worker_store):
    """M2.4 regression: historical status='superseded' row under subject_key does not block alias lookup."""
    from uuid import uuid4
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.observations import Observation

    label, eng, _ = worker_store
    tenant = f"t-alias-sup-{label}-{uuid4().hex}"
    c_old_bob = _private_turn(eng, tenant, "alice", "Bob uses Scala.", session_id="s1")
    c_act_rob = _private_turn(eng, tenant, "alice", "Robert uses Python.", session_id="s2")
    obs_rob_id = f"obs-rob-{uuid4().hex}"
    eng.observation_upsert(
        Observation(
            tenant_id=tenant,
            user_id="alice",
            subject="bob",
            topic="uses",
            content="Bob uses Scala",
            observation_id=f"obs-bob-sup-{uuid4().hex}",
            source_evidence_cids=[c_old_bob],
            status="superseded",
            superseded_by=obs_rob_id,
            trust_tier=1,
            access_policy={"tenant": tenant, "allow_principals": ["alice"]},
        )
    )
    eng.observation_upsert(
        Observation(
            tenant_id=tenant,
            user_id="alice",
            subject="robert",
            topic="uses",
            content="Robert uses Python",
            observation_id=obs_rob_id,
            source_evidence_cids=[c_act_rob],
            status="active",
            trust_tier=1,
            access_policy={"tenant": tenant, "allow_principals": ["alice"]},
        )
    )

    c_new_bob = _private_turn(eng, tenant, "alice", "Bob uses Rust.", session_id="s3")
    worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)
    _run_batch(worker, tenant, "alice", [c_new_bob])
    active_uses = [
        o
        for o in eng.observation_list(tenant, user_id="alice", status="active")
        if o.topic == "uses"
    ]
    assert len(active_uses) == 1, f"{label}: {active_uses}"
    assert "rust" in active_uses[0].content.lower(), f"{label}: {active_uses}"


def test_evolved_observation_standing_preserved_across_replay_corroborate_refine_all_engines(worker_store):
    """M2.4 regression: supersede_evolved standing >= 0.51 & authority=True survive replay, corroborate, and refine."""
    import os
    from datetime import UTC, datetime, timedelta
    from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
    from mnemosyne.consolidation import ConsolidationWorker

    t0 = datetime(2026, 11, 21, 16, 0, tzinfo=UTC)

    label, eng, reopen = worker_store
    tenant = f"t-evolved-preserve-{label}-{uuid4().hex}"

    def _add_turn(content: str, offset_s: int, session_id: str) -> str:
        return _private_turn(
            eng, tenant, "alice", content,
            session_id=session_id, created_at=t0 + timedelta(seconds=offset_s),
        )

    c1 = _add_turn("Orion runs on AWS.", 0, "s1")
    c2 = _add_turn("Orion runs on GCP.", 1, "s2")
    c3 = _add_turn("Orion runs on Azure now.", 2, "s3")

    worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)
    for cid in (c1, c2, c3):
        _run_batch(worker, tenant, "alice", [cid], passes=_OBSERVATION_PASSES)

    def _active_orion(target_eng):
        rows = target_eng.observation_list(
            tenant, user_id="alice", subject="orion", topic="runs_on", status="active"
        )
        assert len(rows) == 1, f"{label}: {rows}"
        return rows[0]

    obs = _active_orion(eng)
    assert obs.content == "Orion runs on Azure", f"{label}: {obs}"
    assert obs.standing >= 0.51, f"{label}: {obs}"
    assert obs.authority is True, f"{label}: {obs}"
    assert obs.version == 1, f"{label}: {obs}"

    # 1. Duplicate CID replay [c3]: standing, authority, and version must remain untouched.
    _run_batch(worker, tenant, "alice", [c3], passes=_OBSERVATION_PASSES)
    obs_replay = _active_orion(eng)
    assert obs_replay.standing >= 0.51, f"{label} replay: {obs_replay}"
    assert obs_replay.authority is True, f"{label} replay: {obs_replay}"
    assert obs_replay.version == 1, f"{label} replay: {obs_replay}"
    eng = reopen()
    worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)
    obs_reloaded = _active_orion(eng)
    assert obs_reloaded.standing >= 0.51
    assert obs_reloaded.authority is True
    assert obs_reloaded.version == 1

    # 2. Corroborating user turn [c4] from new session -> standing > 0.51 (>= 0.61), authority=True.
    c4 = _add_turn("Orion runs on Azure.", 3, "s4")
    _run_batch(worker, tenant, "alice", [c4], passes=_OBSERVATION_PASSES)
    obs_corrob = _active_orion(eng)
    assert obs_corrob.content == "Orion runs on Azure", f"{label} corrob: {obs_corrob}"
    assert obs_corrob.independent_source_count == 2, f"{label} corrob: {obs_corrob}"
    assert obs_corrob.standing >= 0.61, f"{label} corrob: {obs_corrob}"
    assert obs_corrob.authority is True, f"{label} corrob: {obs_corrob}"
    eng = reopen()
    worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)
    obs_reloaded = _active_orion(eng)
    assert obs_reloaded.standing >= 0.61
    assert obs_reloaded.authority is True

    # 3. Refining turn [c5] from new session -> standing >= 0.61, authority=True.
    c5 = _add_turn("Orion runs on Azure Cloud.", 4, "s5")
    _run_batch(worker, tenant, "alice", [c5], passes=_OBSERVATION_PASSES)
    obs_refine = _active_orion(eng)
    assert obs_refine.content == "Orion runs on Azure Cloud", f"{label} refine: {obs_refine}"
    assert obs_refine.standing >= 0.61, f"{label} refine: {obs_refine}"
    assert obs_refine.authority is True, f"{label} refine: {obs_refine}"

    # 4. Same-session refinement [c6] (delta_sources == 0) must also preserve standing >= 0.61, authority=True.
    c6 = _add_turn("Orion runs on Azure Cloud Platform.", 5, "s5")
    _run_batch(worker, tenant, "alice", [c6], passes=_OBSERVATION_PASSES)
    obs_refine2 = _active_orion(eng)
    assert obs_refine2.content == "Orion runs on Azure Cloud Platform", f"{label} refine2: {obs_refine2}"
    assert obs_refine2.standing >= 0.61, f"{label} refine2: {obs_refine2}"
    assert obs_refine2.authority is True, f"{label} refine2: {obs_refine2}"

    eng = reopen()
    worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)
    obs_reloaded = _active_orion(eng)
    assert obs_reloaded.content == "Orion runs on Azure Cloud Platform"
    assert obs_reloaded.standing >= 0.61
    assert obs_reloaded.authority is True
    if label == "postgres":
        from psycopg import sql as psycopg_sql

        rls_role = os.environ.get("MNEMOSYNE_POSTGRES_RLS_TEST_ROLE", "mnemosyne_consolidator")
        db_tid = str(uuid5(NAMESPACE_URL, f"mnemosyne:tenant:{tenant}"))
        with eng.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(psycopg_sql.SQL("SET LOCAL ROLE {}").format(psycopg_sql.Identifier(rls_role)))
                eng._set_tenant(cur, db_tid)
                cur.execute(
                    "SELECT content, standing, status FROM observations "
                    "WHERE tenant_id = %s::uuid AND branch = 'main' AND subject = 'orion' AND status = 'active'",
                    (db_tid,),
                )
                rls_rows = cur.fetchall()
                assert len(rls_rows) == 1, rls_rows
                assert rls_rows[0][0] == "Orion runs on Azure Cloud Platform"
                assert float(rls_rows[0][1]) >= 0.61
                other_tid = str(UUID(int=123456))
                cur.execute(
                    "SELECT count(*) FROM observations WHERE tenant_id = %s::uuid",
                    (other_tid,),
                )
                assert cur.fetchone()[0] == 0

    # 5. Post-evolution un-evolved contradiction followed by corroboration must penalize ONLY post-evolution contradictions.
    post_tenant = f"t-post-evolve-contra-{label}-{uuid4().hex}"

    def _add_post(content: str, offset_s: int, session_id: str) -> str:
        return _private_turn(
            eng, post_tenant, "alice", content,
            session_id=session_id, created_at=t0 + timedelta(seconds=offset_s),
        )

    p1 = _add_post("Vega runs on AWS.", 0, "ps1")
    p2 = _add_post("Vega runs on GCP.", 1, "ps2")
    p3 = _add_post("Vega runs on Azure now.", 2, "ps3")
    p4 = _add_post("Vega runs on DigitalOcean.", 2, "ps4")  # same timestamp as p3, no evolve cue -> mode=="auto"
    p5 = _add_post("Vega runs on DigitalOcean!", 3, "ps5")  # distinct CID corroboration after 1 post-evolution contradiction
    for cid in (p1, p2, p3, p4, p5):
        _run_batch(worker, post_tenant, "alice", [cid], passes=_OBSERVATION_PASSES)
    post_obs = eng.observation_list(post_tenant, user_id="alice", subject="vega", topic="runs_on", status="active")
    assert len(post_obs) == 1
    assert post_obs[0].content == "Vega runs on DigitalOcean"
    assert post_obs[0].independent_source_count == 2
    # Expected: 0.61 + velocity_bonus - 0.15 * 1 (NOT - 0.15 * 3 = 0.21)
    assert post_obs[0].standing >= 0.46, f"{label} post_contra: {post_obs[0]}"


def test_postgres_three_process_separate_ckpt_batch1_evolved_standing_race(tmp_path):
    """Live PG 3-process staggered-init separate_ckpt_batch1 race preserves evolved standing >= 0.51 and authority=True."""
    import os
    from datetime import UTC, datetime, timedelta
    from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.queue import PostgresQueue

    dsn = _postgres_dsn()

    tenant = f"pg-race3-evolved-{uuid4().hex}"
    t0 = datetime(2026, 11, 21, 16, 10, tzinfo=UTC)
    pg = PostgresEngine(dsn, require_safe_role=True)
    PostgresQueue(dsn, tenant_id=tenant, require_safe_role=True)
    try:
        for idx, stmt in enumerate(("Orion runs on AWS.", "Orion runs on GCP.", "Orion runs on Azure now.")):
            _private_turn(
                pg, tenant, "alice", stmt,
                session_id=f"s-race-{idx}", created_at=t0 + timedelta(seconds=idx),
            )
    finally:
        pg.close_connections()

    counts, jobs = _pg_race(dsn, tenant, [tmp_path / f"pg-3proc-sep-ckpt-{i}.json" for i in range(3)], 1)
    assert counts == [3, 3, 3] and jobs == 9

    pg_verify = PostgresEngine(dsn, require_safe_role=True)
    try:
        active_orion = pg_verify.observation_list(
            tenant, user_id="alice", subject="orion", topic="runs_on", status="active"
        )
        assert len(active_orion) == 1, active_orion
        assert active_orion[0].content == "Orion runs on Azure", active_orion[0]
        assert active_orion[0].standing >= 0.51, active_orion[0]
        assert active_orion[0].authority is True, active_orion[0]

        from psycopg import sql as psycopg_sql

        rls_role = os.environ.get("MNEMOSYNE_POSTGRES_RLS_TEST_ROLE", "mnemosyne_consolidator")
        db_tid = str(uuid5(NAMESPACE_URL, f"mnemosyne:tenant:{tenant}"))
        with pg_verify.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(psycopg_sql.SQL("SET LOCAL ROLE {}").format(psycopg_sql.Identifier(rls_role)))
                pg_verify._set_tenant(cur, db_tid)
                cur.execute(
                    "SELECT content, standing, version FROM observations "
                    "WHERE tenant_id = %s::uuid AND branch = 'main' AND subject = 'orion' AND status = 'active'",
                    (db_tid,),
                )
                rls_rows = cur.fetchall()
                assert len(rls_rows) == 1, rls_rows
                assert rls_rows[0][0] == "Orion runs on Azure"
                assert float(rls_rows[0][1]) >= 0.51
                assert int(rls_rows[0][2]) == 1
                other_tid = str(UUID(int=654321))
                cur.execute(
                    "SELECT count(*) FROM observations WHERE tenant_id = %s::uuid",
                    (other_tid,),
                )
                assert cur.fetchone()[0] == 0
    finally:
        pg_verify.close_connections()


def test_out_of_order_older_evidence_does_not_supersede_newer_observation(worker_store):
    """M2.4 regression: out-of-order older evidence (deterministic & live-PG Scenario 1C) never supersedes newer active observation."""
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4
    from mnemosyne.consolidation import ConsolidationWorker

    t0 = datetime(2026, 11, 21, 17, 0, tzinfo=UTC)

    label, eng, _ = worker_store
    for perm_name, order in (
        ("c3_c2_c1", (2, 1, 0)),
        ("c3_c1_c2", (2, 0, 1)),
        ("c2_c1_c3", (1, 0, 2)),
    ):
        tenant = f"t-ooo-{label}-{perm_name}-{uuid4().hex}"
        cids = [
            _private_turn(
                eng, tenant, "alice", txt,
                session_id=f"s-{idx}", created_at=t0 + timedelta(seconds=idx),
            )
            for idx, txt in enumerate(
                ("Orion runs on AWS.", "Orion runs on GCP.", "Orion runs on Azure now.")
            )
        ]
        worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)
        for idx in order:
            _run_batch(worker, tenant, "alice", [cids[idx]], passes=_OBSERVATION_PASSES)
        active = eng.observation_list(
            tenant, user_id="alice", subject="orion", topic="runs_on", status="active"
        )
        assert len(active) == 1, f"{label}/{perm_name}: {active}"
        assert active[0].content == "Orion runs on Azure", f"{label}/{perm_name}: {active[0]}"
        assert active[0].standing >= 0.51, f"{label}/{perm_name}: {active[0]}"
        assert active[0].authority is True, f"{label}/{perm_name}: {active[0]}"
        assert active[0].version == 1, f"{label}/{perm_name}: {active[0]}"


def test_postgres_out_of_order_concurrent_updates_keep_the_latest_observation():
    import os
    from datetime import UTC, datetime, timedelta
    from uuid import NAMESPACE_URL, uuid4, uuid5
    from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.queue import PostgresQueue

    dsn = _postgres_dsn()
    from psycopg import sql as psycopg_sql

    t0 = datetime(2026, 11, 21, 17, 0, tzinfo=UTC)
    rls_role = os.environ.get("MNEMOSYNE_POSTGRES_RLS_TEST_ROLE", "mnemosyne_consolidator")
    for trial in range(3):
        tenant = f"pg-sc1c-{trial}-{uuid4().hex}"
        pg = PostgresEngine(dsn, require_safe_role=True)
        pg_q = PostgresQueue(dsn, tenant_id=tenant, require_safe_role=True)
        try:
            for idx, txt in enumerate(
                ("Orion runs on AWS.", "Orion runs on GCP.", "Orion runs on Azure now.")
            ):
                cid = _private_turn(
                    pg, tenant, "alice", txt,
                    session_id=f"s1c-{idx}", created_at=t0 + timedelta(seconds=idx),
                )
                pg_q.enqueue(
                    CONSOLIDATE_EVIDENCE_JOB,
                    {
                        "tenant_id": tenant,
                        "user_id": "alice",
                        "branch": "main",
                        "source_evidence_cids": [cid],
                        "passes": list(_OBSERVATION_PASSES),
                    },
                )
        finally:
            pg.close_connections()

        results = _race_workers(_mp_pg_race_worker, [(dsn, tenant, 0.35 * i, None) for i in range(3)])
        jobs = [job for batch in results for job in batch["processed"]]
        assert len(jobs) == len({job[0] for job in jobs}) == 3, jobs
        assert all(kind == CONSOLIDATE_EVIDENCE_JOB and status == "complete" and error is None
                   for _, kind, status, error in jobs), jobs

        pg_verify = PostgresEngine(dsn, require_safe_role=True)
        try:
            db_tid = str(uuid5(NAMESPACE_URL, f"mnemosyne:tenant:{tenant}"))
            with pg_verify.connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(psycopg_sql.SQL("SET LOCAL ROLE {}").format(psycopg_sql.Identifier(rls_role)))
                    pg_verify._set_tenant(cur, db_tid)
                    cur.execute(
                        "SELECT content, standing, version FROM observations "
                        "WHERE tenant_id = %s::uuid AND branch = 'main' AND subject = 'orion' AND status = 'active'",
                        (db_tid,),
                    )
                    rls_rows = cur.fetchall()
                    assert len(rls_rows) == 1, f"trial {trial}: {rls_rows}"
                    assert rls_rows[0][0] == "Orion runs on Azure", f"trial {trial}: {rls_rows}"
                    assert float(rls_rows[0][1]) >= 0.51, f"trial {trial}: {rls_rows}"
                    assert int(rls_rows[0][2]) == 1, f"trial {trial}: {rls_rows}"
        finally:
            pg_verify.close_connections()


def test_post_evolution_auto_contradiction_alias_refine_and_same_session_standing(worker_store):
    """M2.4 regression: post-evolution auto contradiction, Bob/Robert alias refine, and same-session refine standing."""
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4
    from mnemosyne.consolidation import ConsolidationWorker

    t0 = datetime(2026, 11, 21, 18, 0, tzinfo=UTC)

    label, eng, reopen = worker_store
    worker = ConsolidationWorker(eng, gate_cases=[], consolidation_min_steps=0)

    def _add(tnt: str, content: str, offset_s: int, session_id: str) -> str:
        return _private_turn(
            eng, tnt, "alice", content,
            session_id=session_id, created_at=t0 + timedelta(seconds=offset_s),
        )

    # (b1) Post-evolution mode=='auto' 1-source contradiction: standing == 0.36 (NOT 0.06).
    t_auto1 = f"t-auto1-{label}-{uuid4().hex}"
    for cid in (
        _add(t_auto1, "Orion runs on AWS.", 0, "s1"),
        _add(t_auto1, "Orion runs on GCP.", 1, "s2"),
        _add(t_auto1, "Orion runs on Azure now.", 2, "s3"),
        _add(t_auto1, "Orion runs on Heroku.", 2, "s4"),
    ):
        _run_batch(worker, t_auto1, "alice", [cid], passes=_OBSERVATION_PASSES)
    obs_auto1 = eng.observation_list(
        t_auto1, user_id="alice", subject="orion", topic="runs_on", status="active"
    )
    assert len(obs_auto1) == 1
    assert obs_auto1[0].content == "Orion runs on Heroku"
    assert obs_auto1[0].standing == pytest.approx(0.36, abs=1e-4), f"{label}: {obs_auto1[0]}"
    assert obs_auto1[0].authority is False

    # (b2) Post-evolution mode=='auto' 2-source batch contradiction: standing == 0.46 (NOT 0.16).
    t_auto2 = f"t-auto2-{label}-{uuid4().hex}"
    for cid in (
        _add(t_auto2, "Orion runs on AWS.", 0, "s1"),
        _add(t_auto2, "Orion runs on GCP.", 1, "s2"),
        _add(t_auto2, "Orion runs on Azure now.", 2, "s3"),
    ):
        _run_batch(worker, t_auto2, "alice", [cid], passes=_OBSERVATION_PASSES)
    c_h1 = _add(t_auto2, "Orion runs on Heroku.", 2, "s4")
    c_h2 = _add(t_auto2, "Orion runs on Heroku!", 2, "s5")
    _run_batch(worker, t_auto2, "alice", [c_h1, c_h2], passes=_OBSERVATION_PASSES)
    obs_auto2 = eng.observation_list(
        t_auto2, user_id="alice", subject="orion", topic="runs_on", status="active"
    )
    assert len(obs_auto2) == 1
    assert obs_auto2[0].content == "Orion runs on Heroku"
    assert obs_auto2[0].independent_source_count == 2
    assert obs_auto2[0].standing == pytest.approx(0.46, abs=1e-4), f"{label}: {obs_auto2[0]}"
    assert obs_auto2[0].authority is False

    # (c1) Bob/Robert alias refinement after evolution.
    t_alias = f"t-alias-ref-{label}-{uuid4().hex}"
    for cid in (
        _add(t_alias, "Bob works at Acme.", 0, "s1"),
        _add(t_alias, "Bob works at Beta.", 1, "s2"),
        _add(t_alias, "Bob works at Gamma now.", 2, "s3"),
        _add(t_alias, "Robert works at Gamma.", 3, "s4"),
    ):
        _run_batch(worker, t_alias, "alice", [cid], passes=_OBSERVATION_PASSES)
    c_ref = _add(t_alias, "Robert works at Gamma Corp.", 4, "s5")
    res_ref = _run_batch(worker, t_alias, "alice", [c_ref], passes=_OBSERVATION_PASSES)
    def _obs_stats(res):
        for pr in res.pass_results:
            name = pr.get("name") if isinstance(pr, dict) else getattr(pr, "name", None)
            if name == "observation_synthesizer":
                return pr.get("details", {}) if isinstance(pr, dict) else pr.details
        return {}

    obs_stats = _obs_stats(res_ref)
    assert obs_stats["refined"] == 1, f"{label}: {obs_stats}"
    assert obs_stats["contradictions"] == 0, f"{label}: {obs_stats}"
    obs_alias = eng.observation_list(
        t_alias, user_id="alice", topic="works_at", status="active"
    )
    assert len(obs_alias) == 1
    assert obs_alias[0].content == "Robert works at Gamma Corp"
    assert obs_alias[0].independent_source_count == 3
    assert obs_alias[0].standing >= 0.71, f"{label}: {obs_alias[0]}"
    assert obs_alias[0].authority is True

    # (c2) Direct alias refinement without prior corroboration.
    t_alias_dir = f"t-alias-dir-{label}-{uuid4().hex}"
    c_dir1 = _add(t_alias_dir, "Bob works at Gamma now.", 0, "s1")
    c_dir2 = _add(t_alias_dir, "Robert works at Gamma Corp.", 1, "s2")
    _run_batch(worker, t_alias_dir, "alice", [c_dir1], passes=_OBSERVATION_PASSES)
    res_dir2 = _run_batch(worker, t_alias_dir, "alice", [c_dir2], passes=_OBSERVATION_PASSES)
    assert _obs_stats(res_dir2)["refined"] == 1
    assert _obs_stats(res_dir2)["contradictions"] == 0
    obs_dir = eng.observation_list(
        t_alias_dir, user_id="alice", topic="works_at", status="active"
    )
    assert len(obs_dir) == 1
    assert obs_dir[0].content == "Robert works at Gamma Corp"
    assert obs_dir[0].independent_source_count == 2
    assert obs_dir[0].standing >= 0.61
    assert obs_dir[0].authority is True

    # (c3) Genuine alias conflict is NOT misclassified as refine.
    c_conflict = _add(t_alias, "Robert works at Delta.", 4, "s6")
    res_conf = _run_batch(worker, t_alias, "alice", [c_conflict], passes=_OBSERVATION_PASSES)
    assert _obs_stats(res_conf)["refined"] == 0
    assert _obs_stats(res_conf)["contradictions"] == 1

    # (d) Same-session delta_sources == 0 refine preserves modified standing == 0.88.
    t_mod = f"t-mod-refine-{label}-{uuid4().hex}"
    c_rigel1 = _add(t_mod, "Rigel runs on Azure.", 0, "s1")
    _run_batch(worker, t_mod, "alice", [c_rigel1], passes=_OBSERVATION_PASSES)
    rigel_obs = eng.observation_list(
        t_mod, user_id="alice", subject="rigel", topic="runs_on", status="active"
    )[0]
    rigel_obs.standing = 0.88
    worker._preserve_evolved_observation_standing(t_mod, "main", rigel_obs)

    c_rigel2 = _add(t_mod, "Rigel runs on Azure Cloud.", 1, "s1")
    res_rigel2 = _run_batch(worker, t_mod, "alice", [c_rigel2], passes=_OBSERVATION_PASSES)
    assert _obs_stats(res_rigel2)["refined"] == 1
    rigel_after = eng.observation_list(
        t_mod, user_id="alice", subject="rigel", topic="runs_on", status="active"
    )
    assert len(rigel_after) == 1
    assert rigel_after[0].content == "Rigel runs on Azure Cloud"
    assert rigel_after[0].independent_source_count == 1
    assert rigel_after[0].standing == pytest.approx(0.88, abs=1e-4), f"{label}: {rigel_after[0]}"
    assert rigel_after[0].authority is True

    # (d2) Evolved same-session delta_sources == 0 refine also preserves modified standing == 0.88.
    t_mod_ev = f"t-mod-ev-{label}-{uuid4().hex}"
    for cid in (
        _add(t_mod_ev, "Rigel runs on AWS.", 0, "s1"),
        _add(t_mod_ev, "Rigel runs on GCP.", 1, "s2"),
        _add(t_mod_ev, "Rigel runs on Azure now.", 2, "s3"),
    ):
        _run_batch(worker, t_mod_ev, "alice", [cid], passes=_OBSERVATION_PASSES)
    rigel_ev = eng.observation_list(
        t_mod_ev, user_id="alice", subject="rigel", topic="runs_on", status="active"
    )[0]
    rigel_ev.standing = 0.88
    worker._preserve_evolved_observation_standing(t_mod_ev, "main", rigel_ev)
    c_rigel_ev2 = _add(t_mod_ev, "Rigel runs on Azure Cloud.", 3, "s3")
    _run_batch(worker, t_mod_ev, "alice", [c_rigel_ev2], passes=_OBSERVATION_PASSES)
    rigel_ev_after = eng.observation_list(
        t_mod_ev, user_id="alice", subject="rigel", topic="runs_on", status="active"
    )
    assert len(rigel_ev_after) == 1
    assert rigel_ev_after[0].content == "Rigel runs on Azure Cloud"
    assert rigel_ev_after[0].standing == pytest.approx(0.88, abs=1e-4)

    reloaded = reopen().observation_list(
        t_mod, user_id="alice", subject="rigel", topic="runs_on", status="active"
    )
    assert len(reloaded) == 1
    assert reloaded[0].standing == pytest.approx(0.88, abs=1e-4)


@pytest.mark.parametrize("interrupted_write", ["queue", "watermark"])
def test_consolidation_restart_recovers_each_durability_boundary(tmp_path, monkeypatch, interrupted_write):
    import json
    from mnemosyne import consolidation
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence
    from mnemosyne.queue import InProcessQueue

    engine = LocalMemoryEngine()
    cid = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user",
        source_type="learning_turn", content="The local service uses Postgres."))
    checkpoint = tmp_path / "watermark.json"
    persisted = {}
    def persist(queue):
        persisted.update(queue.to_dict())
    def interrupt(*args):
        raise OSError("interrupted write")
    options = dict(tenant_id="t", user_id="u", checkpoint_path=checkpoint, sleep_turn_threshold=1)
    with monkeypatch.context() as patch:
        if interrupted_write == "watermark":
            patch.setattr(consolidation, "_save_consolidation_watermark", interrupt)
        with pytest.raises(OSError, match="interrupted write"):
            consolidation.enqueue_host_consolidation(engine, InProcessQueue(), **options,
                persist_queue=interrupt if interrupted_write == "queue" else persist)
    assert not checkpoint.exists()
    restarted = InProcessQueue.from_dict(persisted)
    consolidation.enqueue_host_consolidation(engine, restarted, **options, persist_queue=persist)
    saved = json.loads(checkpoint.read_text())
    assert saved["enqueued_cids"] == [cid]
    jobs = list(restarted.jobs.values())
    assert sorted(job.kind for job in jobs) == ["consolidate_evidence", "consolidate_sleep"]
    sleep = next(job for job in jobs if job.kind == "consolidate_sleep")
    assert saved["sleep"]["last_fingerprint"] == sleep.payload["idempotency_fingerprint"]
    assert saved["sleep"]["turns_since_sleep"] == 0
    assert saved["sleep"]["tier_index"] == 1
    for job in jobs:
        restarted.complete(job.id)
    idle = consolidation.enqueue_host_consolidation(engine, InProcessQueue.from_dict(restarted.to_dict()),
        **options, persist_queue=persist)
    assert idle["evidence_jobs"] == 0 and not idle["sleep_enqueued"]
    engine.close()
