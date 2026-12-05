"""Import ChatGPT and Claude.ai data exports into a shared profile: one owner capture per visible message.

Each user or assistant message goes through the owner connection's capture (``owner_mcp``), so trust tiers,
owner binding, erased-replay blocking and the self-generation budget apply as for a live capture. Text is
redacted like the automatic turn hooks. Re-imports skip messages whose export id is already stored.
"""

from __future__ import annotations

import fnmatch
import json
import zipfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# shortcut: each conversations file is parsed whole in memory; stream them if real exports outgrow this cap.
MAX_EXPORT_BYTES = 2 << 30  # across every conversations file of one export
MAX_SCANNED_ENTRIES = 10_000  # folder entries looked at to find an unzipped export's conversations files
_CHATGPT_ROLES = {"user": "user", "assistant": "assistant"}
_CLAUDE_SENDERS = {"human": "user", "assistant": "assistant"}
_AGENTS = {"chatgpt": "chatgpt-export", "claude.ai": "claude-ai-export"}
_MESSAGE_KEY = "import_message_id"
# A message whose exact text was already stored (capture is idempotent) records its import key here.
_MESSAGE_KEYS = "import_message_ids"


def _is_conversations_file(name: str) -> bool:
    """conversations.json, or a shard of a split ChatGPT export such as conversations-000.json."""
    name = name.rsplit("/", 1)[-1]
    return name == "conversations.json" or fnmatch.fnmatchcase(name, "conversations-*.json")


def _conversation_id(conversation: Any) -> str | None:
    if not isinstance(conversation, dict):
        return None
    value = conversation.get("conversation_id") or conversation.get("id") or conversation.get("uuid")
    return value if isinstance(value, str) and value else None


def _merge(files: list[tuple[str, Any]]) -> list[Any]:
    """Every shard's conversations, each id once: a copy in several files keeps its latest update."""
    merged: dict[str, Any] = {}
    anonymous = []
    for name, data in files:
        if not isinstance(data, list):
            raise ValueError(f"{name} must hold a list of conversations")
        for conversation in data:
            key = _conversation_id(conversation)
            if key is None:
                anonymous.append(conversation)
            elif key not in merged or _updated(conversation) > _updated(merged[key]):
                merged[key] = conversation
    return [*merged.values(), *anonymous]


def _updated(conversation: dict) -> datetime:
    return (_when(conversation.get("update_time")) or _when(conversation.get("updated_at"))
            or datetime.min.replace(tzinfo=UTC))


def _folder_conversations(folder: Path) -> list[Path]:
    """conversations*.json in an unzipped export: the folder itself and its direct subfolders, nothing deeper."""
    resolved = folder.resolve()
    if resolved == Path(resolved.anchor) or resolved == Path.home().resolve():
        raise ValueError(f"Refusing to search {folder}: it is a home folder or filesystem root, not an export. "
                         "Pass the unzipped export folder, its conversations.json or the export zip")
    found: list[Path] = []
    scanned, level = 0, [folder]
    for depth in range(2):
        below = []
        for directory in level:
            try:
                for item in directory.iterdir():
                    scanned += 1
                    if scanned > MAX_SCANNED_ENTRIES:
                        raise ValueError(f"{folder} holds more than {MAX_SCANNED_ENTRIES} entries in its top two "
                                         "levels; pass the export folder, its conversations.json or the export zip")
                    if item.is_file() and _is_conversations_file(item.name):
                        found.append(item)
                    elif depth == 0 and item.is_dir() and not item.is_symlink():
                        below.append(item)
            except PermissionError:
                if depth == 0:
                    raise
                # an unreadable subfolder is skipped, as the unbounded search did
        level = below
    if not found:
        raise ValueError("The folder has no conversations.json (searched it and its direct subfolders)")
    return sorted(found)


def load_conversations(path: Path) -> list[Any]:
    """The conversations of an export: a conversations file, a zip holding conversations.json and/or
    conversations-*.json shards at any depth, or a folder holding them at its top or one level down."""
    path = path.expanduser()
    if path.is_dir():
        path_files = _folder_conversations(path)
    elif zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            infos = sorted((info for info in archive.infolist()
                            if not info.is_dir() and _is_conversations_file(info.filename)),
                           key=lambda item: item.filename)
            if not infos:
                raise ValueError("The archive has no conversations.json")
            if sum(info.file_size for info in infos) > MAX_EXPORT_BYTES:
                raise ValueError("The export's conversations are larger than the 2 GiB import limit")
            files = []
            for info in infos:
                with archive.open(info) as handle:  # read in place: nothing in the archive is extracted
                    files.append((info.filename, json.load(handle)))
        return _merge(files)
    else:
        path_files = [path]
    if sum(item.stat().st_size for item in path_files) > MAX_EXPORT_BYTES:
        raise ValueError("The export's conversations are larger than the 2 GiB import limit")
    return _merge([(item.name, json.loads(item.read_bytes())) for item in path_files])


def _when(value: Any) -> datetime | None:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str) and value.strip():
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _chatgpt_messages(conversation: dict, stats: Counter):
    """The visible branch: current_node back to the root through each node's parent."""
    mapping = conversation.get("mapping") if isinstance(conversation.get("mapping"), dict) else {}
    chain, seen, node_id = [], set(), conversation.get("current_node")
    while isinstance(node_id, str) and isinstance(mapping.get(node_id), dict) and node_id not in seen:
        seen.add(node_id)
        chain.append(mapping[node_id])
        node_id = mapping[node_id].get("parent")
    for node in reversed(chain):
        message = node.get("message")
        if not isinstance(message, dict):
            continue
        role = (message.get("author") or {}).get("role")
        content = message.get("content") if isinstance(message.get("content"), dict) else {}
        hidden = (message.get("metadata") or {}).get("is_visually_hidden_from_conversation")
        # Tool calls address a recipient other than "all"; code, reasoning and custom instructions are other types.
        if (role not in _CHATGPT_ROLES or hidden or message.get("recipient", "all") != "all"
                or content.get("content_type") not in ("text", "multimodal_text")):
            stats["non_conversational"] += 1
            continue
        parts = []
        for part in content.get("parts") or []:
            if isinstance(part, str):
                parts.append(part)
            elif (isinstance(part, dict) and part.get("content_type") == "audio_transcription"
                  and isinstance(part.get("text"), str)):
                parts.append(part["text"])
            else:
                stats["attachments_skipped"] += 1
        yield (message.get("id") or node.get("id"), _CHATGPT_ROLES[role], "\n".join(parts),
               _when(message.get("create_time")) or _when(conversation.get("create_time")))


def _claude_messages(conversation: dict, stats: Counter):
    """Claude.ai messages in order; with parent links, only the branch ending at the current (else newest) leaf."""
    messages = [item for item in conversation.get("chat_messages") or [] if isinstance(item, dict)]
    if messages and any("parent_message_uuid" in item for item in messages):
        by_id = {item.get("uuid"): item for item in messages}
        chain, seen = [], set()
        node_id = conversation.get("current_leaf_message_uuid")
        node_id = node_id if node_id in by_id else messages[-1].get("uuid")
        while node_id in by_id and node_id not in seen:
            seen.add(node_id)
            chain.append(by_id[node_id])
            node_id = by_id[node_id].get("parent_message_uuid")
        messages = chain[::-1]
    for message in messages:
        stats["attachments_skipped"] += len(message.get("attachments") or []) + len(message.get("files") or [])
        actor = _CLAUDE_SENDERS.get(message.get("sender"))
        if actor is None:
            stats["non_conversational"] += 1
            continue
        blocks = message.get("content")
        if isinstance(blocks, list) and blocks:
            # Thinking, tool_use and tool_result blocks are not the conversation's words.
            text = "\n".join(block["text"] for block in blocks if isinstance(block, dict)
                             and block.get("type") == "text" and isinstance(block.get("text"), str))
        else:
            text = message.get("text") if isinstance(message.get("text"), str) else ""
        yield (message.get("uuid"), actor, text,
               _when(message.get("created_at")) or _when(conversation.get("created_at")))


def plan_import(conversations: list[Any], since: datetime | None = None) -> tuple[list[dict], Counter]:
    """Every importable message, oldest conversation first so later statements supersede earlier ones."""
    from mnemosyne.hosts.codex import redact

    stats: Counter = Counter()
    planned = []
    for conversation in conversations:
        if isinstance(conversation, dict) and isinstance(conversation.get("mapping"), dict):
            source, messages = "chatgpt", _chatgpt_messages(conversation, stats)
            conversation_id = conversation.get("conversation_id") or conversation.get("id")
            title, started = conversation.get("title"), _when(conversation.get("create_time"))
        elif isinstance(conversation, dict) and isinstance(conversation.get("chat_messages"), list):
            source, messages = "claude.ai", _claude_messages(conversation, stats)
            conversation_id = conversation.get("uuid")
            title, started = conversation.get("name"), _when(conversation.get("created_at"))
        else:
            stats["conversations_unrecognized"] += 1
            continue
        if not isinstance(conversation_id, str) or not conversation_id:
            stats["conversations_unrecognized"] += 1
            continue
        stats[f"conversations_{source}"] += 1
        said = set()
        rows = []
        for message_id, actor, text, at in messages:
            text = redact(text.strip())
            if not text:
                stats["empty"] += 1
                continue
            if not isinstance(message_id, str) or not message_id:
                stats["no_message_id"] += 1
                continue
            # Content addressing folds a repeat in one conversation anyway; deciding it before --since keeps
            # the same message the representative whatever the window, so a re-import never re-adds the repeat.
            if (actor, text) in said:
                stats["duplicate"] += 1
                continue
            said.add((actor, text))
            if since is not None and (at is None or at < since):
                stats["before_since"] += 1
                continue
            rows.append({"key": f"{source}:{message_id}", "source": source, "actor": actor, "content": text,
                         "mentioned_at": at.isoformat() if at else None, "conversation_id": conversation_id,
                         "title": redact(title.strip()) if isinstance(title, str) and title.strip() else None})
        planned.append((started or datetime.max.replace(tzinfo=UTC), conversation_id, rows))
    planned.sort(key=lambda item: (item[0], item[1]))
    return [row for _started, _conversation, rows in planned for row in rows], stats


def _imported_keys(engine: Any, tenant_id: str, user_id: str) -> set[str]:
    """The owner's stored import keys, retired rows included: a message revised after import stays revised.

    main_evidence leaves retired rows out, so a re-import would capture the original text again. Erased rows
    stay out here too; the engine's erased-replay guard keeps them from coming back."""
    return engine.evidence_metadata_values(tenant_id, user_id, (_MESSAGE_KEY, _MESSAGE_KEYS))


def _record_key(engine: Any, tenant_id: str, user_id: str, cid: str, key: str) -> None:
    """Note an import key on the row an idempotent capture matched, so a re-run skips the message."""
    row = engine.get_evidence(tenant_id, cid)
    if row is None or row.erased or row.user_id != user_id:
        return
    keys = row.metadata.get(_MESSAGE_KEYS)
    keys = [value for value in keys if isinstance(value, str)] if isinstance(keys, list) else []
    if key != row.metadata.get(_MESSAGE_KEY) and key not in keys:
        engine.update_evidence_metadata(tenant_id, cid, {_MESSAGE_KEYS: sorted({*keys, key})},
                                        actor="import", source="chat_export_import")


def import_export(profile: Any, path: Path, *, apply: bool = False, since: datetime | None = None) -> dict:
    """Dry run by default: report what would be captured; with apply, capture each new message."""
    from dataclasses import replace

    from mnemosyne.commitment_memory import default_source_timezone
    from mnemosyne.mcp_server import MnemosyneMcpServer
    from mnemosyne.owner_mcp import actor_identity, capture_provenance
    from mnemosyne.shared_profile import bind_sqlite_owner

    rows, stats = plan_import(load_conversations(path), since)
    bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
    facade = MnemosyneMcpServer(backend="sqlite", store_path=profile.store, fresh_local_embeddings=True,
                                source_timezone=profile.timezone or default_source_timezone())
    outcome: Counter = Counter()
    rejected: list[dict] = []
    try:
        known = _imported_keys(facade.engine, profile.tenant_id, profile.user_id)
        identities = {source: profile.session(agent) for source, agent in _AGENTS.items()}
        for row in rows:
            if row["key"] in known:
                outcome["already_imported"] += 1
                continue
            if not apply:
                outcome[f"would_import_{row['actor']}"] += 1
                continue
            session = replace(identities[row["source"]],
                              session_id=f"{_AGENTS[row['source']]}:{row['conversation_id']}")
            identity = actor_identity(session, row["actor"])
            metadata = {_MESSAGE_KEY: row["key"], "import_source": row["source"],
                        "conversation_id": row["conversation_id"],
                        **({"conversation_title": row["title"]} if row["title"] else {})}
            arguments = {"content": row["content"], "actor": row["actor"],
                         **({"mentioned_at": row["mentioned_at"]} if row["mentioned_at"] else {}),
                         **capture_provenance(facade, identity, metadata)}
            try:
                result = facade.call_tool("capture", facade._bind_session_identity("capture", arguments, identity))
            except (ValueError, PermissionError) as exc:
                outcome["rejected"] += 1
                if len(rejected) < 20:  # the reason only: an error can quote the message
                    rejected.append({"message": row["key"], "error": type(exc).__name__})
                continue
            known.add(row["key"])
            if result["idempotent"] and not result["created"]:
                _record_key(facade.engine, profile.tenant_id, profile.user_id, result["cid"], row["key"])
            outcome["imported" if result["created"] else "unchanged" if result["idempotent"] else "not_stored"] += 1
    finally:
        facade.close()
    report = {
        "status": "applied" if apply else "dry_run",
        "conversations": {source: stats[f"conversations_{source}"] for source in _AGENTS},
        "messages": len(rows),
        **{key: outcome[key] for key in (("already_imported", "imported", "unchanged", "not_stored", "rejected")
                                         if apply else ("already_imported", "would_import_user",
                                                        "would_import_assistant"))},
        "skipped": {key: stats[key] for key in ("non_conversational", "empty", "duplicate", "before_since",
                                                "no_message_id", "conversations_unrecognized") if stats[key]},
        "attachments_skipped": stats["attachments_skipped"],
    }
    if rejected:
        report["rejected_messages"] = rejected
    if apply and outcome["not_stored"]:
        report["hint"] = ("not_stored messages were erased earlier or deferred by the self-generation budget; "
                          "rerun the import later to retry deferred ones")
    elif not apply:
        report["hint"] = "Dry run: nothing was written. Rerun with --apply to import."
    return report
