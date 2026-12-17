"""Memories already injected earlier in a host session are referenced, not re-sent, until the context resets."""
import importlib.util
import json
import re
from pathlib import Path

from mnemosyne.compiler_context import compile_retrieved_context, context_key, held_in_context
from mnemosyne.compiler_context import annotate_hit_temporal_epistemic
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
from mnemosyne.security import SessionIdentity

DEPLOY = "The billing service deploys blue-green behind the load balancer."
STACK = "The billing service runs Python 3.12 with Postgres 16."
PROMPTS = ["Let's work on the billing service deploy.", "Now update the billing service config.",
           "Run the billing service tests.", "Commit the billing service changes."]
REFERENCE = "Still current, already in your context from earlier this session:"


def _identity(session="session", agent="codex"):
    return SessionIdentity("t", "u", "agent", 1, agent_id=agent, session_id=session)


def _store(engine, text):
    return engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="chat", content=text, session_id="earlier",
        trust_tier=0, access_policy={"tenant": "t", "allow_principals": ["u"]}))


def _host(tmp_path):
    from tests.test_codex_lifecycle import LocalHost

    host = LocalHost(tmp_path)
    tools = MemoryTools(host.engine)
    calls = []

    def invoke(facade, name, args, session):
        calls.append(args)
        return getattr(tools, name)("t", "u", **args, session_identity=_identity(session))

    host.adapter.invoke = invoke
    host.adapter.report_command = ["python", "/local/report.py", "--report-use"]
    return host, tools, calls


def _prompt(host, turn, prompt):
    return host.event("UserPromptSubmit", turn_id=turn, prompt=prompt)["hookSpecificOutput"]["additionalContext"]


def _full(text, fact):
    return any(line.startswith("- ") and fact in line for line in text.splitlines())


def _referenced(text, fact):
    return any(line.startswith(REFERENCE) and fact[:40] in line for line in text.splitlines())


def test_codex_session_sends_each_memory_once_then_references_it_until_a_reset(tmp_path):
    host, tools, calls = _host(tmp_path)
    deploy, stack = _store(host.engine, DEPLOY), _store(host.engine, STACK)
    first = _prompt(host, "t0", PROMPTS[0])
    assert _full(first, DEPLOY) and _full(first, STACK) and REFERENCE not in first
    assert calls[-1]["in_context"] == []
    for index, prompt in enumerate(PROMPTS[1:], 1):
        text = _prompt(host, f"t{index}", prompt)
        assert not _full(text, DEPLOY) and _referenced(text, DEPLOY), text
        assert not _full(text, STACK) and _referenced(text, STACK), text
    # The referenced items stay served by the receipt, so usage reports and attribution still resolve.
    receipt_id = json.loads(text.splitlines()[1])["receipt_id"]
    items = host.runtime.writer.read("t")["receipts"][receipt_id]["items"]
    assert {row["item_id"]: row.get("delivery") for row in items} == {deploy: "reference", stack: "reference"}
    handle = re.search(r"\(used_items: (\[M\d+\])\)", text).group(1)
    assert host.event("MemoryUse", receipt_id=receipt_id, used_items=[handle])["used_items"][0] in {deploy, stack}

    # A history question gets everything in full.
    text = _prompt(host, "history", "What did we say earlier about the billing service deploy?")
    assert _full(text, DEPLOY)

    # Erased: neither delivered nor referenced. Corrected: a new version is delivered in full.
    host.engine.forget("t", stack)
    _store(host.engine, "The billing service now runs Python 3.13 with Postgres 16.")
    text = _prompt(host, "t5", "Check the billing service versions.")
    assert "3.12" not in text and _full(text, "Python 3.13")

    # A compacted or resumed context holds nothing: everything is re-sent in full.
    for reset in ({"hook_event_name": "PreCompact"}, {"hook_event_name": "SessionStart", "source": "resume"}):
        host.adapter.handle({"session_id": "session", **reset})
        text = _prompt(host, f"after-{reset['hook_event_name']}", "Deploy the billing service.")
        assert _full(text, DEPLOY) and REFERENCE not in text
        assert calls[-1]["in_context"] == []

    # Without a reset signal, an item is re-sent once it is older than the turns the host is assumed to keep.
    for index in range(8):
        text = _prompt(host, f"long{index}", f"Deploy the billing service, step {index}.")
    assert _full(text, DEPLOY)


def test_codex_reset_also_re_includes_the_sessions_own_recent_turns(tmp_path):
    host, tools, calls = _host(tmp_path)
    tools.observe_turn("t", "u", "session", "Now add a currency field to the invoice parser dataclasses.", "Added.",
                       observation_id="turn:0", session_identity=_identity())
    text = host.event("UserPromptSubmit", turn_id="a", prompt="Also make the invoice parser dataclasses frozen.")
    assert "currency field" not in str(text) and calls[-1]["exclude_recent_session_turns"] == 8
    host.adapter.handle({"session_id": "session", "hook_event_name": "PreCompact"})
    text = host.event("UserPromptSubmit", turn_id="b", prompt="Also make the invoice parser dataclasses slotted.")
    assert "currency field" in str(text) and calls[-1]["exclude_recent_session_turns"] == 0


def test_only_the_current_version_of_an_unrequired_row_is_held_and_hosts_without_keys_are_unchanged():
    row = {"id": "a" * 64, "kind": "evidence", "text": DEPLOY, "provenance": ["a" * 64]}
    key = context_key(annotate_hit_temporal_epistemic(row))
    assert held_in_context({"hits": [row]}, {key}) == {key: row["id"]}
    assert held_in_context({"hits": [{**row, "related_only": True}]}, {key}) == {}
    assert held_in_context({"hits": [{**row, "text": DEPLOY + " Rollback takes 2 minutes."}]}, {key}) == {}
    assert held_in_context({"hits": [{**row, "required": True}]}, {key}) == {}
    # Newly contested or superseded: the annotation changes, so the row is sent again in full.
    assert held_in_context({"hits": [{**row, "metadata": {"conflicting_assertion_ids": ["b" * 64]}}]}, {key}) == {}
    assert held_in_context({"hits": [{**row, "metadata": {"superseded_by": "b" * 64}}]}, {key}) == {}
    plain = compile_retrieved_context("billing deploy", hits=[row])
    assert "context_key" not in plain["items"][0] and REFERENCE not in plain["text"]
    held = compile_retrieved_context("billing deploy", hits=[row], in_context=[key])
    assert held["items"] == [] and REFERENCE in held["text"] and DEPLOY[:40] in held["text"]
    for forced in (dict(row, required=True), dict(row, metadata={"required": True})):
        sent = compile_retrieved_context("billing deploy", hits=[forced], in_context=[key])
        assert sent["items"] and DEPLOY in sent["text"] and REFERENCE not in sent["text"]
    # An entry cut to fit is never recorded as held: a later query may need the part left out.
    long_row = {**row, "text": " ".join([DEPLOY] * 20)}
    assert "context_key" not in compile_retrieved_context("billing deploy", hits=[long_row], in_context=[])["items"][0]


def test_replaced_citations_and_revised_dates_force_redelivery_of_identical_text():
    row = {"id": "note", "text": DEPLOY, "source_cids": ["a" * 64]}
    first = compile_retrieved_context("billing deploy", hits=[row], in_context=[])
    key = first["items"][0]["context_key"]
    for update in ({"source_cids": ["b" * 64]}, {"metadata": {"mentioned_at": "2026-03-03T00:00:00Z"}},
                   {"metadata": {"status": "superseded"}}):
        revised = {**row, **update}
        assert not held_in_context({"hits": [revised]}, {key})
        current = compile_retrieved_context("billing deploy", hits=[revised], in_context=[key])
        assert current["items"][0]["context_key"] != key
        assert set(current["citations"].values()) == set(revised["source_cids"])


def test_high_risk_prompt_gets_everything_in_full():
    from mnemosyne.engine import LocalMemoryEngine

    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    _store(engine, DEPLOY)
    first = tools.prepare_context("t", "u", "s", PROMPTS[0], session_identity=_identity("s"), in_context=[])
    keys = [item["context_key"] for item in first["compiled_context"]["items"]]
    assert keys and first["in_context"] == []
    again = tools.prepare_context("t", "u", "s", PROMPTS[1], session_identity=_identity("s"), in_context=keys)
    assert again["in_context"] == keys and REFERENCE in again["compiled_context"]["text"]
    risky = tools.prepare_context("t", "u", "s", PROMPTS[1], risk_level="high",
                                  session_identity=_identity("s"), in_context=keys)
    assert risky["in_context"] == [] and _full(risky["compiled_context"]["text"], DEPLOY)
    assert "in_context" not in tools.prepare_context("t", "u", "s", PROMPTS[1], session_identity=_identity("s"))
    engine.close()


def test_claude_hook_passes_held_keys_and_forgets_them_on_compaction(tmp_path, monkeypatch):
    from mnemosyne.engine import LocalMemoryEngine

    spec = importlib.util.spec_from_file_location(
        "claude_hook_injection_dedup", Path(__file__).resolve().parents[1] / "integrations/claude_code/hook.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setattr(hook, "STATE", tmp_path / "claude")
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    _store(engine, DEPLOY)
    sent = []

    def warm_read(tool, arguments, timeout):
        sent.append(arguments["in_context"])
        return tools.prepare_context("t", "u", **arguments, session_identity=_identity("claude-s", "claude"))

    monkeypatch.setattr(hook, "warm_read", warm_read)
    def context(prompt):
        return hook.on_prompt({"prompt": prompt}, "claude-s")["hookSpecificOutput"]["additionalContext"]

    assert _full(context(PROMPTS[0]), DEPLOY)
    assert _referenced(context(PROMPTS[1]), DEPLOY) and sent[1]
    monkeypatch.setattr(hook.json, "load", lambda _: {"hook_event_name": "PreCompact", "session_id": "s"})
    hook.main()
    assert _full(context(PROMPTS[2]), DEPLOY) and sent[2] == []
    engine.close()

    from integrations.codex.install import claude_hook_entries
    assert {"SessionStart", "PreCompact"} <= set(claude_hook_entries(Path("/hook.py")))
