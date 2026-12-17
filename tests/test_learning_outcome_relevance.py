"""Learning distinguishes task evidence from debugging and unrelated memories."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.experience.signals import reward, tool_signals, user_signals
from mnemosyne.policy import OperatingPolicy


def test_diagnostic_exits_do_not_outvote_verified_results():
    events = [{"name": "shell", "exit_code": 1, "command": "rg missing"}] * 15
    events += [{"name": "shell", "command": "pytest", "passed": 20, "failed": 0}]
    assert reward(tool_signals(events)) == 1


def test_unclassified_command_exit_is_not_a_task_judgment():
    assert reward(tool_signals([{"name": "shell", "exit_code": 1}])) is None
    assert reward(tool_signals([{
        "name": "shell", "exit_code": 1, "outcome_scope": "task", "final": True,
    }])) == -1


def test_verified_retry_replaces_only_the_same_check():
    events = [
        {"check_id": "unit", "passed": 0, "failed": 10},
        {"check_id": "unit", "passed": 10, "failed": 0},
    ]
    assert reward(tool_signals(events)) == 1
    events.append({"check_id": "integration", "passed": 0, "failed": 10})
    assert reward(tool_signals(events)) == -1


def test_retried_check_keeps_other_targets_and_takes_its_latest_position():
    a = {"check_id": "unit", "target_ids": ["first"], "verdict": False}
    b = dict(a, target_ids=["second"])
    signals = tool_signals([a, b, {"verdict": True}, dict(a, verdict=True)])
    assert [s.get("target_ids") for s in signals] == [["second"], None, ["first"]]
    assert reward(signals) == -1


def test_a_shared_tool_name_does_not_establish_the_same_check():
    assert reward(tool_signals([
        {"name": "verifier", "verdict": False},
        {"name": "verifier", "verdict": True},
    ])) == -1


def test_final_task_verifier_supersedes_attempts_but_not_user_correction():
    events = [
        {"check_id": "attempt", "verdict": False},
        {"check_id": "task", "verdict": True, "outcome_scope": "task", "final": True},
    ]
    passing = tool_signals(events)
    assert reward(passing) == 1
    assert reward(passing + user_signals("Wrong.")) == pytest.approx((1 - .7) / 1.7)


def _lesson():
    runtime = LearningRuntime(LocalMemoryEngine(policy=OperatingPolicy(learning_exploration_rate=1)))
    observed = runtime.observe_turn("t", "u", "s", "Format the build summary", "Draft")
    runtime.record_signal("t", episode_id=observed["episode_id"], kind="correction",
                          value=-1, evidence="Use JSON for build summaries.", final=True)
    runtime.consolidate("t")
    lesson = next(row for row in runtime.writer.read("t")["artifacts"].values()
                  if row["kind"] == "lesson")
    return runtime, lesson


@pytest.mark.parametrize("targeted", [False, True])
def test_task_pass_does_not_verify_an_unchecked_lesson(targeted):
    from mnemosyne.experience.runtime import stat_key
    runtime, lesson = _lesson()
    context = runtime.prepare_context("t", "u", "next", "Format the build summary")
    assert [row["id"] for row in context["lessons"]] == [lesson["id"]]
    event = {"name": "json_validator", "verdict": True, "output": "JSON object validated"}
    if targeted:
        event["target_ids"] = [lesson["id"]]
    observed = runtime.observe_turn("t", "u", "next", "Format the build summary", '{"ok":true}',
        receipt_ids=[context["receipt_id"]], used_lessons=[lesson["id"]], tool_events=[event])
    runtime.resolve("t", observed["episode_id"])
    row = runtime.writer.read("t")["stats"][stat_key("lesson", lesson["id"], 1, lesson["task_class"])]
    assert row["served_n"] == 1
    assert row.get("verified_n", 0) == int(targeted)


def test_self_authored_target_verdict_is_never_learning_evidence():
    assert tool_signals([{"source": "assistant", "verdict": True, "target_ids": ["lesson"]}]) == []


def test_target_failure_is_not_hidden_by_unrelated_success():
    from mnemosyne.experience.runtime import stat_key
    runtime, lesson = _lesson()
    context = runtime.prepare_context("t", "u", "next", "Format the build summary")
    observed = runtime.observe_turn("t", "u", "next", "Format the build summary", "Not JSON",
        receipt_ids=[context["receipt_id"]], tool_events=[
            {"check_id": "build", "verdict": True},
            {"check_id": "format", "verdict": False, "target_ids": [lesson["id"]]},
        ])
    runtime.resolve("t", observed["episode_id"])
    row = runtime.writer.read("t")["stats"][stat_key("lesson", lesson["id"], 1, lesson["task_class"])]
    assert row["verified_n"] == 1
    assert row["verified_successes"] == 0
    assert row["served_successes"] == 0
    assert row["beta"] == 2


def test_targeted_retrieved_fact_failure_has_its_own_outcome():
    from mnemosyne.models import Evidence
    from mnemosyne.experience.runtime import stat_key
    engine = LocalMemoryEngine()
    cid = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user",
        source_type="chat", content="The release checklist is in docs/release.md.",
        trust_tier=1, access_policy={"tenant": "t"}))
    runtime = LearningRuntime(engine)
    runtime.mode("t", "exploration", "off")
    context = runtime.prepare_context("t", "u", "s", "Where is the release checklist?")
    state = runtime.writer.read("t")
    receipt = state["receipts"][context["receipt_id"]]
    item = next(item for item in receipt["items"] if item["item_id"] == cid)
    assert cid not in state["artifacts"]
    observed = runtime.observe_turn("t", "u", "s", receipt["query"], "Found it",
        receipt_ids=[context["receipt_id"]], tool_events=[
            {"check_id": "build", "verdict": True},
            {"check_id": "file_exists", "verdict": False, "target_ids": [cid]},
        ])
    episode = runtime.resolve("t", observed["episode_id"])
    assert episode["target_outcomes"][cid]["value"] == -1
    row = runtime.writer.read("t")["stats"][stat_key("item", cid, item["revision"], receipt["task_class"])]
    assert row["verified_n"] == 1
    assert row["verified_successes"] == row["served_successes"] == 0
    assert row["last_outcome"] == -1


def test_legacy_reward_repair_is_audited_idempotent_and_preserves_observations():
    from copy import deepcopy
    from mnemosyne.experience.signals import signal
    runtime = LearningRuntime(LocalMemoryEngine())
    context = runtime.prepare_context("t", "u", "legacy", "Check project tests")
    events = [{"name": "shell", "exit_code": 1, "command": "rg missing"}] * 15
    events.append({"name": "shell", "command": "pytest", "passed": 20, "failed": 0})
    key = runtime.observe_turn("t", "u", "legacy", "Check project tests", "Finished",
        tool_events=events, receipt_ids=[context["receipt_id"]])["episode_id"]
    # Model the persisted pre-v2 row before its original resolution.
    def legacy(state):
        row = state["episodes"][key]
        row.pop("outcome_version")
        row["signals"] = [signal("exit_code", -1)] * 15 + [signal("tests", 1)]
    runtime.writer.apply("t", "capture", legacy)
    before = deepcopy(runtime.resolve("t", key))
    receipts = deepcopy(runtime.writer.read("t")["receipts"])
    assert before["reward"] < 0
    assert runtime.reprocess_outcomes("t")["reprocessed"] == 1
    after = runtime.episode("t", key)
    assert after["reward"] == 1
    assert after["tool_events"] == before["tool_events"]
    assert after["source_cids"] == before["source_cids"]
    assert after["prediction"] == before["prediction"]
    assert runtime.writer.read("t")["receipts"] == receipts
    assert runtime.reprocess_outcomes("t")["reprocessed"] == 0
    assert any(event["op"] == "learning.outcome_reprocess" for event in runtime.writer.store.history("t"))


def _retained_episode():
    runtime = LearningRuntime(LocalMemoryEngine())
    raw = ("checking project\n" * 45) + "72 passed in 1.30s"
    event = dict(name="shell", source="tool", call_id="verify", command="pytest",
                 stdout=raw, stderr="separate warning", exit_code=0)
    key = runtime.observe_turn("t", "u", "session", "Verify tests", "Done", tool_events=[event])["episode_id"]
    episode = runtime.episode("t", key)
    episode.update(status="unknown", outcome_version=1, signals=[])
    retained, = episode["tool_events"]
    source = runtime.engine.get_evidence("t", retained["source_cid"])
    return episode, source, raw, event


def test_recover_exact_tool_result_once_and_preserve_independent_diagnostic():
    from mnemosyne.experience.signals import reprocessed_episode, same_tool_event

    episode, source, raw, event = _retained_episode()
    retained, = episode["tool_events"]
    assert raw in source.content and raw not in str(retained)
    assert retained["stderr"] == source.metadata["tool_observation"]["stderr"] == "separate warning"
    assert same_tool_event(retained, event)
    assert not same_tool_event(retained, {**event, "stderr": "another result"})
    calls = []

    def lookup(cid):
        calls.append(cid)
        return source

    updated = reprocessed_episode(episode, {}, {}, source_lookup=lookup)
    assert calls == [source.cid]
    assert updated["reward"] == 1 and updated["tool_events"] == episode["tool_events"]
    assert reprocessed_episode(updated, {}, {}, source_lookup=lookup) == updated
    assert calls == [source.cid]
    updated["tool_events"][0].clear()
    assert episode["tool_events"][0]["call_id"] == "verify"


def test_outcome_repair_reads_only_sources_that_can_grade_a_completed_check():
    from mnemosyne.experience.signals import reprocessed_episode

    episode, source, _, _ = _retained_episode()
    check, = episode["tool_events"]
    for index, change in enumerate((
        {"command": "cat pytest.log"}, {"command": "git status"}, {"source": "assistant"},
        {"status": "running"}, {"exit_code": None}, {"exit_code": False},
    )):
        cid = f"ignored-{index}"
        episode["source_cids"].append(cid)
        episode["tool_events"].append({**check, "call_id": cid, "source_cid": cid, **change})
    reads = []
    repaired = reprocessed_episode(episode, {}, {}, source_lookup=lambda cid: reads.append(cid) or source)
    assert reads == [source.cid]
    assert repaired["tool_events"] == episode["tool_events"]
    assert repaired["reward"] == 1 and [s["passed"] for s in repaired["signals"]] == [72]


@pytest.mark.parametrize("conflict", ["sha", "added_stream", "source"])
def test_repeat_host_call_cannot_replace_output_with_matching_receipt(conflict):
    runtime = LearningRuntime(LocalMemoryEngine())
    event = dict(source="tool", name="shell", call_id="verify", command="pytest", stdout="ok\n" * 300)
    key = runtime.observe_turn("t", "u", "s", "Run tests", "Done", tool_events=[event])["episode_id"]
    episode = runtime.episode("t", key)
    retained, = episode["tool_events"]
    changes = {
        "sha": {"stdout": "failed", "output_sha256": retained["output_sha256"]},
        "added_stream": {"stderr": "unexpected failure"},
        "source": {"source_cid": "different"},
    }
    reconcile = runtime.reconcile_host_tool_events
    assert reconcile("t", "u", "s", key, [event])["amended"] == 0
    with pytest.raises(ValueError, match="cannot replace"):
        reconcile("t", "u", "s", key, [{**event, **changes[conflict]}])
    assert runtime.episode("t", key) == episode


@pytest.mark.parametrize("change", ["checksum", "owner", "session", "retired", "unlinked"])
def test_reprocessing_cannot_learn_success_from_unrelated_output(change):
    from mnemosyne.experience.signals import reprocessed_episode

    episode, source, raw, _ = _retained_episode()
    source.content = raw
    source.metadata = {"tool_observation": {"output_span": [0, len(raw)]}}
    if change == "checksum":
        source.content = raw.replace("72", "73")
    elif change == "owner":
        source.user_id = "someone else"
    elif change == "session":
        source.session_id = "another"
    elif change == "retired":
        source.retired_at = source.created_at
    else:
        episode["source_cids"] = []
    result = reprocessed_episode(episode, {}, {}, source_lookup=lambda cid: source)
    assert result["reward"] is None and result["status"] == "unknown"
