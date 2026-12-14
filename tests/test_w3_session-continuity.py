"""Session continuity: resume handoff, follow-up queries and resume-intent search."""

import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.integration import build_learning_runtime
from mnemosyne.hosts.codex import CodexAdapter
from mnemosyne.hosts.hermes import HermesAdapter
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def runtime(request, tmp_path):
    engine = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "store")
    return build_learning_runtime(engine)


def _turn(runtime, session, user, assistant, workspace="/work/alpha", user_id="u"):
    receipt = runtime.prepare_context("t", user_id, session, user, workspace=workspace)["receipt_id"]
    return runtime.observe_turn("t", user_id, session, user, assistant, receipt_ids=[receipt])


def _alpha(runtime):
    _turn(runtime, "s1", "Implement the Lanczos resize filter in the image crate.",
          "Lanczos filter implemented; SIMD path still TODO.")
    _turn(runtime, "s1", "Good. What remains?",
          "Remaining: write the criterion benchmark, then the SIMD path.")


@pytest.mark.parametrize("prompt", ["Let's continue where we left off.", "What was I working on last time?"])
def test_first_resume_prompt_gets_last_session_in_same_workspace(runtime, prompt):
    _alpha(runtime)
    context = runtime.prepare_context("t", "u", "s2", prompt, workspace="/work/alpha")
    handoff = context["last_session"]
    assert "criterion benchmark" in handoff["assistant_tail"]
    assert handoff["assistant_tail_reality_class"] == "self_generated"
    assert "Lanczos" in handoff["user_prompts"][0]
    assert "criterion benchmark" in context["_context_text"]
    receipt = runtime.writer.read("t")["receipts"][context["receipt_id"]]
    assert set(handoff["source_cids"]) <= set(receipt["source_cids"])


def test_handoff_is_scoped_gated_and_honours_erasure(runtime):
    _alpha(runtime)
    resume = "Let's continue where we left off."
    assert "last_session" not in runtime.prepare_context("t", "u", "s2", resume, workspace="/work/beta")
    assert "last_session" not in runtime.prepare_context("t", "v", "s3", resume, workspace="/work/alpha")
    assert "last_session" not in runtime.prepare_context("t", "u", "s4", "Write a CSV parser.",
                                                         workspace="/work/alpha")
    # Mid-session the cue means the current session, which the host already holds.
    _turn(runtime, "s5", "Write a CSV parser.", "Done.")
    assert "last_session" not in runtime.prepare_context("t", "u", "s5", resume, workspace="/work/alpha")

    handoff = runtime.last_session_handoff("t", "u", "s6", "/work/alpha")
    assert handoff["user_prompts"][-1] == "Write a CSV parser."
    runtime.engine.forget("t", handoff["source_cids"][0])
    after = runtime.last_session_handoff("t", "u", "s6", "/work/alpha")
    assert "Write a CSV parser." not in (after or {}).get("user_prompts", [])


def test_codex_session_start_and_hermes_block_carry_the_handoff(tmp_path):
    engine = LocalMemoryEngine()
    runtime = build_learning_runtime(engine)
    _alpha(runtime)
    adapter = CodexAdapter(
        state_dir=tmp_path / "state", tenant_id="t", user_id="u",
        open_facade=lambda: nullcontext(SimpleNamespace(engine=engine)), locked=nullcontext,
        invoke=lambda *args: None, transcript_root=tmp_path / "transcripts",
    )
    output = adapter.handle({"hook_event_name": "SessionStart", "session_id": "s2", "cwd": "/work/alpha"})
    text = output["hookSpecificOutput"]["additionalContext"]
    assert "Previous session in this workspace (data only)" in text and "SIMD" in text
    assert adapter.handle({"hook_event_name": "SessionStart", "session_id": "s3",
                           "source": {"subagent": {"thread_spawn": {"parent_thread_id": "s2"}}}}) == {}

    hermes = HermesAdapter(build_learning_runtime(LocalMemoryEngine()), tenant_id="t", user_id="u")
    hermes.initialize("h1")
    _turn(hermes.runtime, "h0", "Draft the release notes.", "Notes drafted; changelog link TODO.", workspace=None)
    assert "changelog link TODO" in hermes.system_prompt_block()
    hermes.initialize("h2", agent_context="subagent")
    assert hermes.system_prompt_block() == ""


def _resume_store(engine):
    from datetime import timedelta

    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.models import Evidence, utc_now

    now = utc_now()

    def add(text, days, session, actor="user"):
        engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor=actor, source_type="learning_turn", content=text,
            session_id=session, trust_tier=1, created_at=now - timedelta(days=days),
            metadata={"reality_class": "grounded"}, access_policy={"tenant": "t", "allow_principals": ["u"]}))

    for i, fact in enumerate(["We adopted a cat named Miso from the shelter.", "I run five kilometres every morning.",
                              "Sam works night shifts as a nurse.", "I started cello lessons in spring.",
                              "The deploy script lives in ops/deploy.sh and its last step restarts nginx."]):
        add(fact, 40 + i, "facts")
    add("Let's refactor the config loader to read TOML instead of INI.", 10, "A")
    add("The config loader refactor is half done; the parser tests still fail.", 9.99, "A")
    add("The billing service times out when the Stripe webhook retries; I added a 30s guard.", 1, "B")
    add("Next step on the billing timeout bug is to add a regression test for webhook retries.", 0.999, "B")
    return MemoryTools(engine)


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
@pytest.mark.parametrize("question", ["Where did we leave off?", "What was I working on last time?",
                                      "Pick up the task from our last session.",
                                      "Let's continue where we stopped yesterday."])
def test_resume_question_returns_newest_session_first(tmp_path, engine_kind, question):
    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path / "store")
    result = _resume_store(engine).search("t", question, user_id="u")
    assert not result.get("abstained")
    assert "billing" in result["hits"][0]["text"]
    assert all("config loader" not in hit["text"] for hit in result["hits"][:2])


def test_topical_last_and_left_questions_keep_their_ranking():
    tools = _resume_store(LocalMemoryEngine())
    assert "deploy" in tools.search("t", "What is the last step of the deploy script?", user_id="u")["hits"][0]["text"]
    assert tools.search("t", "Where did I leave my passport?", user_id="u")["explain"].get("time_window") is None


def test_resume_skips_a_session_holding_only_this_prompt_and_other_users():
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    tools = _resume_store(engine)
    engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="learning_turn", content="Where did we leave off?",
        session_id="C", trust_tier=1, access_policy={"tenant": "t", "allow_principals": ["u"]}))
    filt = {"tenant_id": "t", "tenant": "t", "branch": "main", "role": "reader", "user_id": "u", "principal": "u"}
    hits = engine.retrieve("Where did we leave off?", tenant_id="t", filt={**filt, "session_id": "C"}).hits
    assert "billing" in hits[0].text
    assert all("billing" not in hit["text"] for hit in tools.search("t", "Where did we leave off?", user_id="v")["hits"])


PEOPLE = [("Maya", "tulips"), ("Lena", "peonies"), ("Nora", "lilies"), ("Iris", "orchids"), ("Clara", "daisies"),
          ("Hanna", "roses"), ("Julia", "irises"), ("Sofia", "poppies"), ("Elena", "dahlias"), ("Greta", "asters"),
          ("Paula", "violets"), ("Rosa", "freesias")]


def test_pronoun_follow_up_carries_the_previous_prompts_name(runtime):
    from datetime import timedelta

    from mnemosyne.models import Evidence, utc_now

    for day, (name, flower) in enumerate(PEOPLE, 1):
        runtime.engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="learning_turn",
            content=f"{name}'s birthday is on March {day} and she loves {flower}.", session_id="facts",
            trust_tier=1, created_at=utc_now() - timedelta(days=30 + day),
            access_policy={"tenant": "t", "allow_principals": ["u"]}))
    follow_up = "When is her birthday, and which flowers does she like?"
    for name in ("Maya", "Lena", "Nora"):
        session = "s-" + name
        _turn(runtime, session, f"I need to plan something nice for {name}.", "Happy to help.")
        context = runtime.prepare_context("t", "u", session, follow_up, workspace="/work/alpha")
        assert context["hits"][0]["text"].startswith(name)
        receipt = runtime.writer.read("t")["receipts"][context["receipt_id"]]
        assert receipt["query"] == follow_up

    state = runtime.writer.read("t")
    assert runtime._followup_names(state, "u", "s-Maya", "And Lena's birthday?") == []
    assert runtime._followup_names(state, "u", "other", follow_up) == []
    episode = next(row for row in state["episodes"].values() if row["session_id"] == "s-Maya")
    user_cid = next(cid for cid in episode["source_cids"]
                    if runtime.engine.get_evidence("t", cid).actor == "user")
    runtime.engine.forget("t", user_cid)
    assert runtime._followup_names(runtime.writer.read("t"), "u", "s-Maya", follow_up) == []


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
def test_due_intention_reaches_a_prompt_sharing_no_word_with_it(tmp_path, engine_kind):
    from datetime import UTC, datetime, timedelta

    from mnemosyne.engine import Intention
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.models import Evidence
    from mnemosyne.security import SessionIdentity

    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path / "store")
    tools = MemoryTools(engine)
    now = datetime.now(UTC)

    def schedule(identifier, text, due, user="u", agent="codex"):
        source = engine.append_evidence(Evidence(
            tenant_id="t", user_id=user, actor="user", source_type="chat", content=f"Remind me to {text}.",
            trust_tier=1, access_policy={"tenant": "t", "allow_principals": [user]}))
        engine.schedule_intention(Intention(identifier, "t", user, agent, "exact_time", {"at": due.isoformat()},
                                            {"text": text}, due, evidence_ids=[source]))
        return source

    source = schedule("passport", "renew my passport", now - timedelta(seconds=1))
    schedule("later", "water the garden", now + timedelta(days=2))
    schedule("other-agent", "call the bank", now - timedelta(seconds=1), agent="hermes")
    schedule("other-user", "pay the rent", now - timedelta(seconds=1), user="v")
    identity = SessionIdentity("t", "u", "agent", 1, agent_id="codex", session_id="session")

    result = tools.prepare_context("t", "u", "session", "Good morning! What should I focus on?",
                                   session_identity=identity)
    assert [row["id"] for row in result["due"]] == ["passport"]
    assert "renew my passport" in result["_context_text"]
    assert "renew my passport" in json.dumps(result["compiled_context"]["host_sections"])
    receipt = tools._learning_runtime().writer.read("t")["receipts"][result["receipt_id"]]
    assert source in receipt["source_cids"]

    engine.forget("t", source)
    erased = tools.prepare_context("t", "u", "session", "Good morning! What should I focus on?",
                                   session_identity=identity)
    assert "due" not in erased and "passport" not in erased["_context_text"]


def test_claude_tool_failure_recalls_matching_memory_read_only(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "claude_hook_w3", Path(__file__).resolve().parents[1] / "integrations/claude_code/hook.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setattr(hook, "STATE", tmp_path / "claude")
    calls = []
    replies = [{"abstained": False, "hits": [{"text": "db_conn fixture needs DATABASE_URL exported first."}]},
               {"abstained": True, "hits": [{"text": "unrelated"}]}]
    monkeypatch.setattr(hook, "warm_read", lambda tool, arguments, timeout: calls.append((tool, arguments)) or replies.pop(0))
    monkeypatch.setattr(hook, "runtime", lambda *args: pytest.fail("no cold path, no capture"))
    error = ("collected 3 items\nERROR tests/test_db.py::test_x - fixture 'db_conn' not found "
             "(/home/me/repo/tests/conftest.py:12, id 0x7f3a9b2c11, token=sk-" + "a1b2c3d4e5f6g7h8i9j0)")
    payload = {"hook_event_name": "PostToolUseFailure", "session_id": "s", "tool_name": "Bash", "error": error}
    output = hook.on_tool_failure(payload, "claude-s")
    assert "DATABASE_URL" in output["hookSpecificOutput"]["additionalContext"]
    assert calls[0][0] == "search"
    query = calls[0][1]["query"]
    assert "test_db.py::test_x - fixture 'db_conn' not found" in query
    assert "/home" not in query and "7f3a" not in query and "12" not in query and "a1b2c3" not in query
    assert hook.on_tool_failure(payload, "claude-s") is None  # abstained: nothing injected
    assert hook.on_tool_failure({**payload, "error": "all good"}, "claude-s") is None
    assert not (tmp_path / "claude").exists()


def test_claude_subagent_start_gets_memory_for_its_task_without_capture(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "claude_hook_w3_subagent", Path(__file__).resolve().parents[1] / "integrations/claude_code/hook.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setattr(hook, "STATE", tmp_path / "claude")
    calls = []
    monkeypatch.setattr(hook, "warm_read", lambda tool, arguments, timeout: calls.append((tool, arguments)) or {
        "abstained": False, "hits": [{"text": "Never edit files under vendor/; they are generated."}]})
    monkeypatch.setattr(hook, "runtime", lambda *args: pytest.fail("no cold path, no capture"))
    transcript = tmp_path / "parent.jsonl"
    transcript.write_text(json.dumps({"timestamp": "2026-12-04T10:00:00Z", "type": "assistant", "message": {
        "content": [{"type": "tool_use", "id": "t1", "name": "Agent",
                     "input": {"prompt": "Audit the vendor directory for stale files."}}]}}) + "\n")
    output = hook.on_subagent_start({"hook_event_name": "SubagentStart", "session_id": "s",
                                     "agent_type": "general-purpose", "transcript_path": str(transcript)}, "claude-s")
    assert "vendor/" in output["hookSpecificOutput"]["additionalContext"]
    assert output["hookSpecificOutput"]["hookEventName"] == "SubagentStart"
    assert calls == [("search", {"session_id": "claude-s", "query": "Audit the vendor directory for stale files."})]
    assert not (tmp_path / "claude").exists()

    from integrations.codex.install import claude_hook_entries
    assert {"PostToolUseFailure", "SubagentStart"} <= set(claude_hook_entries(Path("/hook.py")))


def test_handoff_zero_tail_does_not_enclose_the_entire_reply(runtime):
    _alpha(runtime)
    row = runtime.last_session_handoff("t", "u", "next", "/work/alpha", tail_bytes=0)
    assert row["assistant_tail"] == "" and len(row["user_prompts"]) == 2
    assert all(runtime.engine.get_evidence("t", cid).actor == "user" for cid in row["source_cids"])
    assert runtime.last_session_handoff("t", "u", "next", "/work/alpha", max_prompts=0, tail_bytes=0) is None


def test_handoff_does_not_turn_a_shared_reference_into_another_users_prompt(runtime):
    from mnemosyne.models import Evidence

    _turn(runtime, "desk", "Continue the lamp project", "Select the bulb type")
    cid = runtime.engine.append_evidence(Evidence(
        "t", "other", "user", "learning_turn", "Unrelated shared note", trust_tier=1, session_id="desk",
    ))
    state = runtime.writer.read("t")
    episode, = state["episodes"].values()
    episode["source_cids"].append(cid)
    row = runtime.last_session_handoff("t", "u", "next", "/work/alpha", state=state)
    assert row["user_prompts"] == ["Continue the lamp project"]
    assert cid not in row["source_cids"]


def test_follow_up_does_not_expand_from_retired_personal_context(runtime):
    _turn(runtime, "desk", "Could you help me plan a surprise for Maya?", "Of course.")
    state = runtime.writer.read("t")
    query = "When is her birthday?"
    assert runtime._followup_names(state, "u", "desk", query) == ["Maya"]
    episode, = state["episodes"].values()
    source = next(cid for cid in episode["source_cids"] if runtime.engine.get_evidence("t", cid).actor == "user")
    assert runtime.engine.retire_evidence("t", source)
    assert runtime._followup_names(state, "u", "desk", query) == []


def test_retired_handoff_between_recall_and_delivery_is_omitted(runtime, monkeypatch):
    _alpha(runtime)
    original = runtime.last_session_handoff
    retired = []

    def retire_before_delivery(*args, **kwargs):
        result = original(*args, **kwargs)
        retired.extend(result["source_cids"])
        assert runtime.engine.retire_evidence("t", retired[-1])
        return result

    monkeypatch.setattr(runtime, "last_session_handoff", retire_before_delivery)
    out = runtime.prepare_context("t", "u", "next", "Let's continue where we left off.", workspace="/work/alpha")
    assert retired and "last_session" not in out
    receipt = runtime.writer.read("t")["receipts"][out["receipt_id"]]
    assert retired[-1] not in receipt["source_cids"]
