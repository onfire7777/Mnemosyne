"""Focused host delivery, budget and authenticated scope acceptance."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from mnemosyne.context_composer import compose_context, token_bound
from mnemosyne.engine import Intention, LocalMemoryEngine
from mnemosyne.hosts.codex import CodexAdapter
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
from mnemosyne.security import SessionIdentity


def test_hundred_large_profile_claims_share_total_budget_with_host_envelope():
    packet = {"receipt_id": "receipt", "user_model": {"authoritative": [
        {"id": str(i), "kind": "hard_instruction", "statement": "Preserve the full claim: " + "scope " * 1000,
         "source_evidence_cids": ["source-" + str(i)]} for i in range(100)]}}
    envelope = {"memory_use_reporting": {"command": ["python", "/local/host/report.py"],
                "session_id": "session", "turn_id": "turn"}, "correlation_id": "correlation"}
    result = compose_context("scope", packet, 2048, envelope=envelope)
    assert token_bound(result["text"]) <= 2048
    assert result["used_tokens_upper_bound"] == len(result["text"].encode())
    assert result["packet"]["memory_use_reporting"] == envelope["memory_use_reporting"]
    assert result["required_overflow"] == 100
    assert result["omitted"] == 100


def test_a_partial_property_link_cannot_deliver_a_detached_answer():
    detail = {"id": "fact", "kind": "evidence", "text": "The Kepler brand is Clove."}
    label = {"id": "name", "kind": "evidence", "text": "My telescope is called Kepler."}
    def render(budget, hits):
        result = compose_context("What brand is my telescope?", {"hits": hits}, budget,
                                 property_sources=["fact", "name"])
        assert token_bound(result["text"]) <= budget
        return result
    full = render(4096, [detail, label])
    assert len(full["packet"]["hits"]) == 2
    for result in (render(full["used_tokens_upper_bound"] - 5, [detail, label]), render(4096, [detail])):
        assert detail["text"] not in result["text"]
        assert result["omitted"] >= 1


def test_irrelevant_profile_is_omitted_but_hard_instruction_is_retained():
    result = compose_context("debug PostgreSQL connection", {"user_model": {"authoritative": [
        {"id": "food", "kind": "preference", "statement": "I prefer strawberry ice cream."},
        {"id": "hard", "kind": "hard_instruction", "statement": "Preserve original source provenance."},
    ]}}, 2048)
    assert [row["id"] for row in result["packet"]["user_model"]] == ["hard"]


@pytest.mark.parametrize("budget", [100, 350, 2048])
def test_negation_and_qualifiers_are_never_cut_to_fit(budget):
    claim = "The Paris deployment " + "requires review " * 20 + "and must not run in Berlin until Friday."
    result = compose_context("Paris deployment", {"hits": [
        {"id": "claim", "kind": "assertion", "text": claim, "provenance": ["source"]},
    ]}, budget)
    assert token_bound(result["text"]) <= budget
    delivered = result["packet"].get("hits", [])
    assert not delivered or delivered[0]["text"] == claim
    assert claim in result["text"] or "The Paris deployment" not in result["text"]


def test_last_claim_fits_at_exact_utf8_boundary_with_aliases_and_escaped_text():
    packet = {"observations": [
        {"id": "o", "observation_id": "o", "text": "café 東京", "content": "café 東京"},
    ], "hits": [{"kind": "evidence", "id": k, "text": f'café "{k}"\n🫖'} for k in "ab"]}
    full = compose_context("café", packet, 4096)
    assert len(full["packet"]["hits"]) == 2
    assert full["packet"]["observations"][0]["content"] == "café 東京"
    assert full["text"].count("東京") == 1
    size = len(full["text"].encode())
    assert compose_context("café", packet, size) == full
    short = compose_context("café", packet, size - 1)
    assert short["omitted"] == 1 and len(short["text"].encode()) < size
    assert short["packet"]["hits"] == packet["hits"][:1]


def _identity(session="session"):
    return SessionIdentity("t", "u", "agent", 1, agent_id="codex", session_id=session)


def test_authenticated_facade_delivers_working_and_prospective_sources_and_honors_erasure():
    engine = LocalMemoryEngine()
    engine.policy.token_budget = 16000
    tools = MemoryTools(engine)
    now = datetime.now(UTC)
    source = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
        content="The deployment needs a smoke check.", session_id="session", trust_tier=1,
        access_policy={"tenant": "t", "allow_principals": ["u"]}))
    tools.working_seed("t", "session", "u", "codex", "deployment", "main", "active_goal",
        "Deployment smoke check must preserve the database.", [source], 300, now,
        item_id="working-deployment", session_identity=_identity())
    due = now - timedelta(seconds=1)
    engine.schedule_intention(Intention("intention-deployment", "t", "u", "codex", "exact_time",
        {"at": due.isoformat()}, {"text": "Perform the deployment smoke check."}, due, evidence_ids=[source]))
    result = tools.prepare_context("t", "u", "session", "deployment smoke check", session_identity=_identity())
    assert {"working", "intention"} <= {row["kind"] for row in result["hits"]}
    assert {"working-deployment", "intention-deployment"} <= {row["id"] for row in result["hits"]}
    assert source in result["_context_text"]
    other = tools.prepare_context("t", "u", "other", "deployment smoke check", session_identity=_identity("other"))
    assert "working-deployment" not in {row["id"] for row in other["hits"]}
    engine.forget("t", source)
    erased = tools.prepare_context("t", "u", "session", "deployment smoke check", session_identity=_identity())
    assert not {"working-deployment", "intention-deployment"} & {row["id"] for row in erased["hits"]}
    assert source not in erased["_context_text"]
    engine.close()


def test_host_uses_current_manifest_and_resets_to_unknown_when_absent(tmp_path):
    calls = []
    def invoke(facade, name, arguments, session_id):
        assert name == "prepare_context"
        calls.append(arguments)
        return {"receipt_id": "receipt-" + str(len(calls)), "_context_text": "bounded context"}
    adapter = CodexAdapter(state_dir=tmp_path / "state", tenant_id="t", user_id="u",
        open_facade=lambda: nullcontext(SimpleNamespace()), locked=nullcontext, invoke=invoke,
        transcript_root=tmp_path / "transcripts", report_command=["python", "report.py"])
    first = adapter.handle({"hook_event_name": "UserPromptSubmit", "session_id": "session",
        "turn_id": "one", "prompt": "inspect deployment", "available_tools": ["read", "exec", "read"]})
    assert first["hookSpecificOutput"]["additionalContext"] == "bounded context"
    assert calls[0]["available_tools"] == ["exec", "read"]
    assert calls[0]["delivery_envelope"]["capabilities_status"] == "current_host_manifest"
    adapter.handle({"hook_event_name": "UserPromptSubmit", "session_id": "session",
                    "turn_id": "two", "prompt": "inspect another deployment"})
    assert calls[1]["available_tools"] == []
    assert calls[1]["delivery_envelope"]["capabilities_status"] == "unknown"
    retained = [json.loads(path.read_text()) for path in (tmp_path / "state").glob("session-*.json")]
    assert retained
    assert all(state.get("available_tools", []) == [] for state in retained)


def test_expired_source_cannot_deliver_a_due_intention():
    engine = LocalMemoryEngine()
    engine.policy.token_budget = 16000
    tools = MemoryTools(engine)
    due = datetime.now(UTC) - timedelta(seconds=1)
    source = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
        content="Remember the expired deployment instruction.", trust_tier=1,
        metadata={"expires_at": "2000-01-01T00:00:00Z"},
        access_policy={"tenant": "t", "allow_principals": ["u"]}))
    engine.schedule_intention(Intention("expired-intention", "t", "u", "codex", "exact_time",
        {"at": due.isoformat()}, {"text": "Expired deployment instruction."}, due, evidence_ids=[source]))
    result = tools.prepare_context("t", "u", "session", "deployment instruction", session_identity=_identity())
    assert "expired-intention" not in {row["id"] for row in result["hits"]}
    assert "Expired deployment instruction." not in result["_context_text"]
    engine.close()


def test_unreturned_context_never_enters_completed_episode(tmp_path):
    from tests.test_codex_lifecycle import LocalHost
    host = LocalHost(tmp_path)
    host.adapter.require_delivery_confirmation = True
    host.event("UserPromptSubmit", turn_id="undelivered", prompt="Summarize the build report")
    host.event("Stop", last_assistant_message="The build report is ready.")
    assert host.episodes()[-1]["receipt_ids"] == []


def test_confirmed_return_can_enter_completed_episode(tmp_path):
    from tests.test_codex_lifecycle import LocalHost
    from mnemosyne.experience.receipts import digest
    host = LocalHost(tmp_path)
    host.adapter.require_delivery_confirmation = True
    prepared = host.event("UserPromptSubmit", turn_id="returned", prompt="Summarize the build report")
    row = prepared["_mnemosyne_delivery"]
    directory = host.adapter.state_dir / "deliveries"
    directory.mkdir()
    (directory / (digest(row["receipt_id"]) + ".json")).write_text(json.dumps({**row, "status": "returned"}))
    host.event("Stop", last_assistant_message="The build report is ready.")
    assert host.episodes()[-1]["receipt_ids"] == [row["receipt_id"]]


def test_signed_turn_without_agent_records_an_episode_but_never_claims_a_working_agent():
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    identity = SessionIdentity("t", "u", "operator", 1, session_id="s")
    result = tools.observe_turn("t", "u", "s", "Please finish the Atlas plan.", "OK.", session_identity=identity)
    assert result["episode_id"]
    assert engine.list_working("t", "s", as_of=datetime.now(UTC)) == []
    assert result["working_item_ids"] == []


def test_completed_authenticated_turn_feeds_working_memory_once(monkeypatch):
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    identity = SessionIdentity('t', 'u', 'operator', 1, agent_id='other-host', session_id='s')
    args = dict(tenant_id='t', user_id='u', session_id='s', user_text='Please finish the Atlas deployment plan.',
                assistant_text='The first step is prepared.', observation_id='working:one', session_identity=identity)
    def reject_scan(*args, **kwargs):
        raise AssertionError("Recording one turn should not load every working item in its session")

    with monkeypatch.context() as scope:
        scope.setattr(engine, "list_working", reject_scan)
        result = tools.observe_turn(**args)
        assert result['working_item_ids']
        repeated = tools.observe_turn(**args)
        assert repeated['working_item_ids'] == result['working_item_ids']
    rows = engine.list_working('t', 's', as_of=datetime.now(UTC))
    assert len(rows) == 1
    assert rows[0].agent_id == identity.agent_id
    assert rows[0].content == args['user_text']
    engine.forget('t', rows[0].evidence_ids[0])
    assert tools.observe_turn(**args)['working_item_ids'] == []


def test_codex_adapter_prefers_compiled_context_with_budget_and_fallback(tmp_path):
    responses = iter(
        [
            {
                "receipt_id": "r-compiled",
                "compiled_context": {
                    "text": "### Compiled Memory Context (Reference Date: 2026-05-10 (Sun))\n- [USER] Line one (sources: [S1])\n- [USER] Line two " + ("x" * 200) + " (sources: [S2])",
                },
                "context_delivery": {"delivery_byte_budget": 120},
                "_context_text": "fallback raw json",
            },
            {
                "receipt_id": "r-cap",
                "compiled_context": {"text": "### Compiled Memory Context\n- [USER] Refreshed compact [S1]"},
                "_context_text": "fallback cap json",
            },
        ]
    )

    def invoke(facade, name, arguments, session_id):
        return next(responses)

    adapter = CodexAdapter(
        state_dir=tmp_path / "state",
        tenant_id="t",
        user_id="u",
        open_facade=lambda: nullcontext(SimpleNamespace()),
        locked=nullcontext,
        invoke=invoke,
        transcript_root=tmp_path / "transcripts",
        report_command=["python", "report.py"],
    )
    first = adapter.handle(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "turn_id": "t1",
            "prompt": "Check Atlas",
            "available_tools": ["read"],
        }
    )
    additional = first["hookSpecificOutput"]["additionalContext"]
    assert "Line one (sources: [S1])" in additional
    assert "Line two" not in additional
    assert token_bound(additional) <= 120
    assert additional.count("[") == additional.count("]")

    caps_context = next(responses)
    assert (
        CodexAdapter._context_text(caps_context)
        == "### Compiled Memory Context\n- [USER] Refreshed compact [S1]"
    )
    assert (
        CodexAdapter._context_text(
            {
                "compiled_context": {"text": "### Compiled Memory Context\n- [USER] Entry [S1]"},
                "context_delivery": {"delivery_byte_budget": 0},
                "_context_text": "fallback",
            }
        )
        == ""
    )
    assert (
        CodexAdapter._context_text(
            {
                "compiled_context": {"text": "### Compiled Memory Context\n- [USER] Entry [S1]"},
                "context_delivery": {"delivery_byte_budget": False},
            }
        )
        == "### Compiled Memory Context\n- [USER] Entry [S1]"
    )


def test_compiled_host_context_preserves_admitted_profile_and_verification_at_both_budgets():
    from mnemosyne.compiler_context import compile_host_sections

    first, second = "a" * 64, "b" * 64
    profile = {"authoritative": [{"id": "u1", "source_evidence_cids": [first], "kind": "hard_instruction", "statement": "Keep the café source."}],
               "inferred": [], "support_strategies": []}
    request = {"id": "v1", "kind": "goal_comparison", "content": "Verify the receipt.", "receipt_id": "r1", "source_cids": [first, second]}
    packet = {"user_model": profile, "verification_requests": [request], "receipt_id": "r1",
              "hits": [{"id": "h", "kind": "evidence", "text": "The café source lists beans.", "metadata": {}}]}
    composed = compose_context("café beans", packet, 2000)
    assert composed["packet"]["user_model"] and composed["packet"]["verification_requests"]
    digest = "### Compiled Memory Context\n- [USER] The café source lists beans. [S1]"
    context = {**packet, "verification_requests": [request, {"kind": "policy_variant", "id": "hidden"}],
               "compiled_context": {"text": digest}, "_context_text": composed["text"],
               "context_delivery": {"delivery_byte_budget": 2000}}
    sections, handles = compile_host_sections(context, {"[S1]": first})
    assert handles == {"[S1]": first, "[S2]": second}
    assert sections["verification_requests"][0]["source_cids"] == ["[S1]", "[S2]"]
    delivered = CodexAdapter._context_text(context)
    assert first not in delivered and second not in delivered
    assert context["verification_requests"][0]["source_cids"] == [first, second]
    assert all(s in delivered for s in (digest, "Keep the café source.", "Verify the receipt.", "r1"))
    assert "hidden" not in delivered
    context["compiled_context"]["text"] = digest + " detail" * 300
    context["context_delivery"]["delivery_byte_budget"] = token_bound(composed["text"])
    fallback = CodexAdapter._context_text(context)
    assert token_bound(fallback) <= token_bound(composed["text"])
    assert first not in fallback and second not in fallback
    assert all(s in fallback for s in ("[S1]", "[S2]", "Keep the café source.", "Verify the receipt.", "r1"))
    assert context["verification_requests"][0]["source_cids"] == [first, second]


@pytest.mark.parametrize(("kind", "query"), [
    ("lesson", "Format the build summary"),
    ("item", "What is the deployment date for the build summary?"),
])
def test_compiled_host_reports_the_memory_identified_in_delivered_text(tmp_path, kind, query):
    import re
    from tests.test_codex_lifecycle import LocalHost

    host = LocalHost(tmp_path)
    host.adapter.report_command = ["python", "/local/report.py", "--report-use"]
    tools = MemoryTools(host.engine)
    host.adapter.invoke = lambda facade, name, args, session: getattr(tools, name)(
        "t", "u", **args, session_identity=_identity(session))
    host.engine.policy.learning_exploration_rate = 1
    old = host.runtime.observe_turn("t", "u", "earlier", "Format the build summary", "Draft")
    host.runtime.record_signal("t", episode_id=old["episode_id"], kind="correction", value=-1,
                               evidence="Use JSON for build summaries.", final=True)
    host.runtime.consolidate("t")
    output = host.event("UserPromptSubmit", turn_id="turn", prompt=query)
    text = output["hookSpecificOutput"]["additionalContext"]
    assert "### Compiled Memory Context" in text
    controls = json.loads(text.splitlines()[1])
    receipt = controls["receipt_id"]
    reporting = controls["memory_use_reporting"]
    assert reporting["command"] == host.adapter.report_command
    assert (reporting["session_id"], reporting["turn_id"]) == ("session", "turn")
    field = "used_lessons" if kind == "lesson" else "used_items"
    line = next(line for line in text.splitlines()
                if f"({field}:" in line and "Use JSON for build summaries." in line)
    handle = re.search(r"\[M\d+\]", line).group()
    rows = host.runtime.writer.read("t")["receipts"][receipt]["items"]
    expected, = [row["item_id"] for row in rows if row["kind"] == kind]
    assert expected not in line
    report = host.event("MemoryUse", receipt_id=receipt, **{field: [handle]},
                        verifications=[{f"{kind}_id": handle, "call_id": "check", "check_id": "date"}])
    assert report[field] == [expected]
    assert not report["verified"]
    with pytest.raises(ValueError, match="served by this receipt"):
        host.event("MemoryUse", receipt_id=receipt, used_items=["[M99999]"])
