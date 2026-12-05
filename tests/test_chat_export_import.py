"""`mneme profile import`: ChatGPT and Claude.ai exports become owner captures, once, with provenance."""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

import pytest

from mnemosyne.chat_export_import import plan_import
from mnemosyne.mcp_server import MnemosyneMcpServer
from mnemosyne.profile_cli import _run, add_arguments
from mnemosyne.shared_profile import initialize_profile
from mnemosyne.sqlite_engine import SqliteEngine

SECRET = "sk-" + "a1B2c3D4e5F6g7H8i9J0"


def _node(node_id, parent, children, role=None, text=None, at=None, **extra):
    message = None
    if role:
        message = {"id": node_id, "author": {"role": role}, "create_time": at,
                   "content": {"content_type": "text", "parts": [text]}, "recipient": "all", "metadata": {}}
        message.update(extra)
    return {"id": node_id, "parent": parent, "children": children, "message": message}


def chatgpt_conversation():
    mapping = {
        "root": _node("root", None, ["sys"]),
        "sys": _node("sys", "root", ["u1"], "system", "You are ChatGPT."),
        "u1": _node("u1", "sys", ["a1"], "user", "I live in Lisbon.", 1_700_000_000.0),
        "a1": _node("a1", "u1", ["u-old", "u2"], "assistant", "Lisbon is lovely.", 1_700_000_060.0),
        # An edited prompt left this branch behind; only the current_node chain is visible.
        "u-old": _node("u-old", "a1", [], "user", "I own a red bicycle.", 1_700_000_100.0),
        "u2": _node("u2", "a1", ["code"], "user", "", 1_700_000_120.0,
                    content={"content_type": "multimodal_text",
                             "parts": [{"content_type": "image_asset_pointer", "asset_pointer": "file-service://x"},
                                       f"My cat is called Miso. key={SECRET}"]}),
        "code": _node("code", "u2", ["tool"], "assistant", "print(1)", 1_700_000_130.0, recipient="python",
                      content={"content_type": "code", "text": "print(1)"}),
        "tool": _node("tool", "code", ["hidden"], "tool", "1", 1_700_000_131.0),
        "hidden": _node("hidden", "tool", ["a2"], "user", "custom instructions", 1_700_000_132.0,
                        metadata={"is_visually_hidden_from_conversation": True}),
        "a2": _node("a2", "hidden", [], "assistant", "Miso is a great name.", 1_700_000_140.0),
    }
    return {"title": "Moving to Lisbon", "create_time": 1_700_000_000.0, "conversation_id": "conv-gpt",
            "current_node": "a2", "mapping": mapping}


def claude_conversation():
    return {
        "uuid": "conv-claude", "name": "Trip planning", "created_at": "2024-03-01T09:00:00Z",
        "chat_messages": [
            {"uuid": "m1", "sender": "human", "created_at": "2024-03-01T09:00:00.000000Z", "text": "ignored",
             "content": [{"type": "text", "text": "I prefer window seats."}],
             "attachments": [{"file_name": "notes.pdf", "extracted_content": "ATTACHMENT BODY"}],
             "files": [{"file_name": "photo.png"}]},
            {"uuid": "m2", "sender": "assistant", "created_at": "2024-03-01T09:00:05Z",
             "content": [{"type": "thinking", "thinking": "private reasoning"},
                         {"type": "tool_use", "name": "search", "input": {}},
                         {"type": "text", "text": "Noted: window seats."}]},
            {"uuid": "m3", "sender": "human", "created_at": "2024-03-02T09:00:00Z", "text": "   "},
            {"uuid": "m4", "sender": "human", "created_at": "2024-03-03T09:00:00Z", "text": "Book for May."},
        ],
    }


def run_import(profile, path, *options):
    parser = argparse.ArgumentParser()
    add_arguments(parser)
    return _run(parser.parse_args(["import", str(path), "--profile", str(profile), *options]))


def stored(profile_record):
    engine = SqliteEngine(profile_record.store)
    try:
        return [row for row in engine.main_evidence(profile_record.tenant_id) if "import_message_id" in row.metadata]
    finally:
        engine.close()


@pytest.fixture
def profile(tmp_path):
    path = tmp_path / "profile.json"
    return path, initialize_profile(path, user="lee")


def test_chatgpt_visible_branch_imports_once_with_provenance(tmp_path, profile):
    path, record = profile
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([chatgpt_conversation()]), encoding="utf-8")

    dry = run_import(path, export)
    assert dry["status"] == "dry_run"
    assert (dry["would_import_user"], dry["would_import_assistant"]) == (2, 2)
    assert dry["skipped"] == {"non_conversational": 4}  # system, code call, tool output, hidden instructions
    assert dry["attachments_skipped"] == 1
    assert stored(record) == []  # dry run writes nothing

    applied = run_import(path, export, "--apply")
    assert applied["imported"] == 4 and applied["rejected"] == 0
    rows = {row.metadata["import_message_id"]: row for row in stored(record)}
    assert set(rows) == {"chatgpt:u1", "chatgpt:a1", "chatgpt:u2", "chatgpt:a2"}  # never the abandoned branch
    user, assistant = rows["chatgpt:u1"], rows["chatgpt:a1"]
    assert (user.actor, user.trust_tier, assistant.actor, assistant.trust_tier) == ("user", 1, "assistant", 2)
    assert user.user_id == assistant.user_id == "lee" and user.source_type == "chat"
    assert user.session_id == assistant.session_id == "chatgpt-export:conv-gpt"
    assert user.metadata["mentioned_at"] == "2023-11-14T22:13:20+00:00"
    assert user.metadata["conversation_title"] == "Moving to Lisbon"
    assert user.metadata["agent_id"] == "chatgpt-export"
    assert SECRET not in rows["chatgpt:u2"].content and "Miso" in rows["chatgpt:u2"].content

    again = run_import(path, export, "--apply")
    assert (again["already_imported"], again["imported"]) == (4, 0)
    assert len(stored(record)) == 4


def test_claude_export_in_a_zip_skips_attachments_thinking_and_tools(tmp_path, profile):
    path, record = profile
    archive = tmp_path / "export.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("data-2024/conversations.json", json.dumps([claude_conversation()]))
        handle.writestr("data-2024/users.json", "[]")

    applied = run_import(path, archive, "--apply", "--since", "2024-03-01")
    assert applied["imported"] == 3
    assert applied["skipped"] == {"empty": 1} and applied["attachments_skipped"] == 2
    rows = {row.metadata["import_message_id"]: row for row in stored(record)}
    assert rows["claude.ai:m2"].content == "Noted: window seats."
    assert rows["claude.ai:m2"].trust_tier == 2 and rows["claude.ai:m1"].trust_tier == 1
    assert rows["claude.ai:m1"].session_id == "claude-ai-export:conv-claude"
    assert all("ATTACHMENT BODY" not in row.content and "private reasoning" not in row.content
               for row in rows.values())

    later = run_import(path, archive, "--since", "2024-03-03T00:00:00+00:00")
    assert later["skipped"]["before_since"] == 2 and later["already_imported"] == 1


def test_erased_import_is_not_restored_by_reimport(tmp_path, profile):
    path, record = profile
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([claude_conversation()]), encoding="utf-8")
    run_import(path, export, "--apply")
    target = next(row for row in stored(record) if row.metadata["import_message_id"] == "claude.ai:m4")
    engine = SqliteEngine(record.store)
    try:
        engine.forget(record.tenant_id, target.cid)
    finally:
        engine.close()

    again = run_import(path, export, "--apply")
    assert again["imported"] == 0 and again["not_stored"] == 1
    assert "claude.ai:m4" not in {row.metadata["import_message_id"] for row in stored(record)}


def test_revised_import_is_not_restored_by_reimport(tmp_path, profile):
    path, record = profile
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([claude_conversation()]), encoding="utf-8")
    run_import(path, export, "--apply")
    target = next(row for row in stored(record) if row.metadata["import_message_id"] == "claude.ai:m1")
    facade = MnemosyneMcpServer(backend="sqlite", store_path=record.store)
    try:  # the owner revises the imported memory, which retires the original row
        facade.call_tool("supersede", facade._bind_session_identity(
            "supersede", {"id": target.cid, "content": "I prefer aisle seats."}, record.session("cli")))
    finally:
        facade.close()

    again = run_import(path, export, "--apply")
    assert again["already_imported"] == 3 and again["imported"] == 0
    assert "I prefer window seats." not in {row.content for row in stored(record)}


def test_claude_branches_follow_the_current_leaf():
    conversation = claude_conversation()
    for message, parent in zip(conversation["chat_messages"], ["root", "m1", "m2", "m2"]):
        message["parent_message_uuid"] = parent
    conversation["current_leaf_message_uuid"] = "m3"
    rows, stats = plan_import([conversation, {"unexpected": True}])
    assert [row["key"] for row in rows] == ["claude.ai:m1", "claude.ai:m2"]  # m4 is on the other branch
    assert stats["empty"] == 1 and stats["conversations_unrecognized"] == 1


def _renamed(conversation, suffix):
    """The same conversation under new conversation and message ids, as another chat would have."""
    copy = json.loads(json.dumps(conversation))
    copy["conversation_id"] += suffix
    copy["current_node"] += suffix
    copy["mapping"] = {key + suffix: {**node, "id": node["id"] + suffix,
                                      "parent": node["parent"] and node["parent"] + suffix,
                                      "message": node["message"] and {**node["message"],
                                                                      "id": node["message"]["id"] + suffix}}
                       for key, node in copy["mapping"].items()}
    return copy


def test_a_message_already_stored_verbatim_is_recorded_so_reimports_are_no_ops(tmp_path, profile):
    """A later export shows a resubmitted prompt under a new message id with the same words: capture
    matches the stored row (idempotent), and the new key is recorded so the next run skips it."""
    path, record = profile
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps([chatgpt_conversation()]), encoding="utf-8")
    run_import(path, export, "--apply")

    resubmitted = chatgpt_conversation()
    resubmitted["mapping"]["u1"]["message"]["id"] = "u1-resubmitted"
    export.write_text(json.dumps([resubmitted]), encoding="utf-8")
    applied = run_import(path, export, "--apply")
    assert (applied["already_imported"], applied["imported"], applied["unchanged"]) == (3, 0, 1)
    again = run_import(path, export, "--apply")
    assert (again["already_imported"], again["imported"], again["unchanged"]) == (4, 0, 0)
    row = next(row for row in stored(record) if row.metadata["import_message_id"] == "chatgpt:u1")
    assert row.metadata["import_message_ids"] == ["chatgpt:u1-resubmitted"]
    assert len(stored(record)) == 4


def test_split_chatgpt_export_reads_every_shard_once(tmp_path, profile):
    path, record = profile
    newer = chatgpt_conversation()
    newer["update_time"] = 1_800_000_000.0
    newer["mapping"]["a2"]["message"]["content"]["parts"] = ["Miso is a lovely name."]
    other = _renamed(chatgpt_conversation(), "-other")
    archive = tmp_path / "export.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("conversations.json", json.dumps([chatgpt_conversation()]))
        handle.writestr("export/conversations-000.json", json.dumps([newer]))
        handle.writestr("export/deep/conversations-001.json", json.dumps([other]))
        handle.writestr("export/conversations-notes.txt", "not json")

    dry = run_import(path, archive)
    assert dry["conversations"]["chatgpt"] == 2  # conv-gpt appears twice but counts once
    applied = run_import(path, archive, "--apply")
    assert applied["imported"] == 8
    rows = {row.metadata["import_message_id"]: row.content for row in stored(record)}
    assert rows["chatgpt:a2"] == "Miso is a lovely name."  # the shard's newer copy of conv-gpt wins
    assert rows["chatgpt:a2-other"] == "Miso is a great name."

    folder = tmp_path / "unzipped"
    (folder / "nested").mkdir(parents=True)
    (folder / "conversations-000.json").write_text(json.dumps([newer]), encoding="utf-8")
    (folder / "nested" / "conversations-001.json").write_text(json.dumps([other]), encoding="utf-8")
    again = run_import(path, folder, "--apply")
    assert (again["imported"], again["already_imported"]) == (0, 8)


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_engines_read_import_keys_alike(tmp_path, backend):
    import os

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence

    if backend == "local":
        engine = LocalMemoryEngine(tmp_path / "memory.json")
    elif backend == "sqlite":
        engine = SqliteEngine(tmp_path / "sqlite")
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("live PostgreSQL DSN not configured")
        from mnemosyne.postgres_engine import PostgresEngine

        engine = PostgresEngine(dsn)
    tenant = f"import-keys-{os.urandom(4).hex()}"
    try:
        def add(user, content, **metadata):
            return engine.append_evidence(Evidence(tenant_id=tenant, user_id=user, actor="user", source_type="chat",
                                                   content=content, metadata=metadata,
                                                   access_policy={"tenant": tenant}))

        add("lee", "one", import_message_id="chatgpt:1")
        retired = add("lee", "two", import_message_id="chatgpt:2", import_message_ids=["chatgpt:3"])
        erased = add("lee", "three", import_message_id="chatgpt:4")
        add("lee", "four")
        add("someone-else", "five", import_message_id="chatgpt:5")
        engine.retire_evidence(tenant, retired)
        engine.forget(tenant, erased)
        assert engine.update_evidence_metadata(tenant, retired, {"import_message_ids": ["chatgpt:3", "chatgpt:6"]})
        fields = ("import_message_id", "import_message_ids")
        assert engine.evidence_metadata_values(tenant, "lee", fields) == {"chatgpt:1", "chatgpt:2", "chatgpt:3",
                                                                           "chatgpt:6"}
    finally:
        engine.close()


def test_folder_search_is_bounded(tmp_path, monkeypatch):
    from mnemosyne import chat_export_import as importer

    folder = tmp_path / "export"
    (folder / "one" / "two").mkdir(parents=True)
    (folder / "one" / "two" / "conversations.json").write_text("[]", encoding="utf-8")  # too deep: not searched
    with pytest.raises(ValueError, match="no conversations.json"):
        importer.load_conversations(folder)
    (folder / "one" / "conversations-000.json").write_text(json.dumps([claude_conversation()]), encoding="utf-8")
    assert [c["uuid"] for c in importer.load_conversations(folder)] == ["conv-claude"]

    locked = folder / "locked"
    locked.mkdir(mode=0o000)  # an unreadable subfolder is skipped, not fatal
    try:
        assert [c["uuid"] for c in importer.load_conversations(folder)] == ["conv-claude"]
    finally:
        locked.chmod(0o700)
        locked.rmdir()

    monkeypatch.setattr(importer, "MAX_SCANNED_ENTRIES", 2)
    (folder / "noise.txt").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="more than 2 entries"):
        importer.load_conversations(folder)

    monkeypatch.setenv("HOME", str(folder))
    with pytest.raises(ValueError, match="home folder or filesystem root"):
        importer.load_conversations(folder)
    with pytest.raises(ValueError, match="home folder or filesystem root"):
        importer.load_conversations(Path(tmp_path.anchor))
