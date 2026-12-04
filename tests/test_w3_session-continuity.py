"""Session continuity: resume handoff, follow-up queries and resume-intent search."""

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
