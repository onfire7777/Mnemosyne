"""Cited wiki claims must survive composition and actual-use attribution."""

import re

import pytest

from mnemosyne.answering import AnswerReadContext
from mnemosyne.context_composer import compose_context, token_bound
from mnemosyne.experience.runtime import stat_key
from mnemosyne.knowledge_maintenance import KnowledgeMaintenanceWorker, read_knowledge_context
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Assertion, Evidence
from tests.test_codex_lifecycle import LocalHost


def seed(engine, count=12):
    for n in range(count):
        text = f"Atlas component {n} uses the configured durable storage system for its application records."
        cid = engine.append_evidence(Evidence("t", "u", "user", "chat", text, trust_tier=1))
        engine.upsert_assertion(Assertion("t", "Atlas", f"component_{n}", "durable storage",
            user_id="u", status="active", source_evidence_cids=[cid], trust_tier=1,
            calibration={"projection_kind": "direct_user", "epistemic_class": "direct_user",
                "source_spans": [{"cid": cid, "start": 0, "end": len(text), "quote": text}]}))
    context = AnswerReadContext("t", user_id="u", role="agent", source_trust_tier=1)
    assert KnowledgeMaintenanceWorker(engine, context).run_once()["created"] == 1
    return context


def test_large_wiki_fits_final_envelope_by_complete_claims(tmp_path):
    host = LocalHost(tmp_path)
    context = seed(host.engine, count=24)
    [original] = read_knowledge_context(host.engine, context, "What storage does Atlas use?")
    envelope = {"memory_use_reporting": {"command": ["python", "hook.py", "--report-use"],
        "session_id": "session", "turn_id": "turn"}}
    result = compose_context("What storage does Atlas use?", {"knowledge_pages": [original],
        "receipt_id": "r", "task_class": "task", "prediction": .5, "mode": "deliberate"}, 4096, envelope=envelope)
    [delivered] = result["packet"]["knowledge_pages"]
    assert token_bound(result["text"]) <= 4096
    assert delivered["omitted_claims"] > 0
    assert delivered["version"] == original["version"]
    for claim in original["claims"]:
        admitted = bool(set(claim["source_evidence_cids"]) & set(delivered["source_evidence_cids"]))
        for span in claim["spans"]:
            assert (span["quote"] in delivered["text"]) == admitted
            if admitted:
                assert f"[source:{span['cid']}:{span['start']}-{span['end']}]" in delivered["text"]


def _host(tmp_path):
    host = LocalHost(tmp_path)
    seed(host.engine, count=2)
    host.engine.policy.learning_modes["exploration"] = "off"
    tools = MemoryTools(host.engine)
    invoke = host.adapter.invoke
    prepared = []
    def dispatch(facade, name, arguments, session_id):
        if name == "prepare_context":
            result = tools.prepare_context("t", "u", **arguments)
            prepared.append(result)
            return result
        return invoke(facade, name, arguments, session_id)
    host.adapter.invoke = dispatch
    output = host.event("UserPromptSubmit", turn_id="turn", prompt="What storage does Atlas use?")
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert not re.search(r"\b[0-9a-f]{64}\b", additional, re.I)
    assert "[S1]" in additional or "[ref:" in additional
    packet = prepared[-1]
    assert output["_mnemosyne_delivery"]["receipt_id"] == packet["receipt_id"]
    return host, packet


def test_native_prepare_and_memory_use_attribute_served_wiki_version(tmp_path):
    host, packet = _host(tmp_path)
    [page] = packet["knowledge_pages"]
    identifier = page["page_id"]
    receipt = host.runtime.writer.read("t")["receipts"][packet["receipt_id"]]
    served = next(row for row in receipt["items"] if row["item_id"] == identifier)
    assert served["kind"] == "item" and served["revision"] == page["version"]
    assert receipt["item_sources"][identifier] == page["source_evidence_cids"]
    host.event("MemoryUse", receipt_id=packet["receipt_id"], used_items=[identifier])
    host.event("PostToolUse", tool_name="storage_checker", tool_use_id="check",
        tool_response={"verdict": True, "check_id": "storage", "target_ids": [identifier],
                       "receipt_id": packet["receipt_id"]})
    host.event("Stop", last_assistant_message="Atlas uses durable storage.")
    episode = host.episodes()[-1]
    assert identifier in episode["cited_cids"]
    assert episode["target_outcomes"][identifier]["value"] == 1
    state = host.runtime.writer.read("t")
    assert state["stats"][stat_key("item", identifier, page["version"], episode["task_class"])]["applied_n"] == 1
    assert not state["credit"]  # One use is not a randomized effectiveness result.


def test_report_use_tool_is_kept_until_the_turn_is_recorded(tmp_path):
    host, packet = _host(tmp_path)
    tools, receipt = MemoryTools(host.engine), packet["receipt_id"]
    page = packet["knowledge_pages"][0]["page_id"]
    for user, used in (("u", ["not-served"]), ("u", []), ("someone-else", [page])):
        with pytest.raises(ValueError):
            tools.report_use("t", user, receipt, used)
    # A second call adds to the first; the bracketed handle and its bare form name the same memory.
    assert tools.report_use("t", "u", receipt, [page])["used_items"] == [page]
    report = tools.report_use("t", "u", receipt, ["[M1]", "M1", page])
    assert len(report["used_items"]) == 2 and report["verified"] is False
    host.event("Stop", last_assistant_message="Atlas uses durable storage.")
    episode = host.episodes()[-1]
    assert sorted(episode["cited_cids"]) == sorted(report["used_items"])
    assert not episode.get("target_outcomes")  # a report is application, never a grade
    assert not host.runtime.writer.read("t")["policy"]["reported_use"]
    with pytest.raises(ValueError, match="already recorded"):
        tools.report_use("t", "u", receipt, [page])


def test_erased_wiki_source_invalidates_prepared_item_and_its_attribution(tmp_path):
    host, packet = _host(tmp_path)
    [page] = packet["knowledge_pages"]
    identifier = page["page_id"]
    host.engine.forget("t", page["source_evidence_cids"][0])
    receipt = host.runtime.writer.read("t")["receipts"][packet["receipt_id"]]
    assert identifier not in receipt["item_sources"]
    assert not any(row["item_id"] == identifier for row in receipt["items"])
    assert not any(row["item_id"] == identifier for row in receipt["eligible_targets"])


@pytest.mark.parametrize("report_before_forget", [True, False])
def test_forgetting_a_served_source_never_reassigns_its_handle(tmp_path, report_before_forget):
    host, packet = _host(tmp_path)
    tools, receipt_id = MemoryTools(host.engine), packet["receipt_id"]
    receipt = host.runtime.writer.read("t")["receipts"][receipt_id]
    first, second = [item["item_id"] for item in receipt["items"] if re.fullmatch("[0-9a-f]{64}", item["item_id"])]
    page = packet["knowledge_pages"][0]["page_id"]
    if report_before_forget:
        tools.report_use("t", "u", receipt_id, ["[M1]", "M2", page])

    host.engine.forget("t", first)
    if report_before_forget:
        pending = host.runtime.writer.read("t")["policy"]["reported_use"][receipt_id]
        assert pending == {"used_items": [second]}
    for handle in ("M1", "[M1]", first, page):
        with pytest.raises(ValueError, match="served"):
            tools.report_use("t", "u", receipt_id, [handle])
    assert tools.report_use("t", "u", receipt_id, ["M2", "[M2]"])["used_items"] == [second]
    # Use the client API directly. The Codex hook drops a receipt whose prompt was scrubbed.
    result = host.runtime.observe_turn("t", "u", "session", "What storage does Atlas use?",
                                       "Atlas uses durable storage.", receipt_ids=[receipt_id])
    assert host.runtime.episode("t", result["episode_id"])["cited_cids"] == [second]
    assert receipt_id not in host.runtime.writer.read("t")["policy"]["reported_use"]
