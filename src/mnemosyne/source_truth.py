"""Markdown/git source-of-truth compiler for human-authored memory."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from mnemosyne.ids import evidence_cid
from mnemosyne.assertion_semantics import assertion_predicate_key
from mnemosyne.models import Assertion, Evidence, dt_to_json, parse_dt
from mnemosyne.privacy import ErasureMode
from mnemosyne.security import TrustTier

SOURCE_TRUTH_FENCE = "mnemosyne-assertion"
SOURCE_TRUTH_SOURCE_TYPE = "markdown_git"
SOURCE_TRUTH_CAPABILITY_TAG = "human-source-truth"
EXPORT_MANIFEST = ".mnemosyne-export.json"
EXPORT_FORMAT = "mnemosyne-markdown-export/1"
EXPORT_ERASURE_NOTE = (
    "Git history keeps any memory text you commit from this export, even after `forget`; "
    "forget cannot reach it. Delete the repository history yourself if that text must go."
)
_LIVE_STATUSES = {"active", "contested"}


@dataclass(slots=True)
class SourceTruthBlock:
    """One assertion block parsed from a committed Markdown source file."""

    block_id: str
    path: Path
    relative_path: str
    start_line: int
    end_line: int
    body: str
    subject: str
    predicate: str
    object_value: str
    confidence: float = 0.95
    scope: dict[str, Any] = field(default_factory=dict)
    valid_from: datetime | None = None
    sensitivity: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    # Set only on blocks written by an export: the stored fact this block edits.
    assertion_id: str | None = None

    def source_identity(self, git_sha: str) -> str:
        return f"git:{self.relative_path}@{git_sha}#{self.block_id}"


@dataclass(slots=True)
class SourceSyncResult:
    """Structured source-sync result for CLI and MCP surfaces."""

    root: str
    git_sha: str
    git_branch: str
    branch: str
    apply: bool
    discovered: int
    applied: int
    unchanged: int = 0
    evidence_cids: list[str] = field(default_factory=list)
    assertion_ids: list[str] = field(default_factory=list)
    blocks: list[dict[str, Any]] = field(default_factory=list)
    retired_assertion_ids: list[str] = field(default_factory=list)
    superseded_assertion_ids: list[str] = field(default_factory=list)
    would_retire: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "git_sha": self.git_sha,
            "git_branch": self.git_branch,
            "branch": self.branch,
            "apply": self.apply,
            "discovered": self.discovered,
            "applied": self.applied,
            "unchanged": self.unchanged,
            "evidence_cids": self.evidence_cids,
            "assertion_ids": self.assertion_ids,
            "blocks": self.blocks,
            "retired_assertion_ids": self.retired_assertion_ids,
            "superseded_assertion_ids": self.superseded_assertion_ids,
            "would_retire": self.would_retire,
            "rejected": self.rejected,
        }


def parse_markdown_git_blocks(root: str | Path, rev: str = "HEAD") -> list[SourceTruthBlock]:
    """Parse the Markdown files committed at ``rev`` (never the working tree, ignored or untracked files)."""
    source_root = _resolved_root(root)
    git_root = Path(_git_output(source_root, "rev-parse", "--show-toplevel")).resolve()
    pathspec = _git_pathspec(git_root, source_root)
    files: list[tuple[str, str]] = []
    for entry in _git_output(git_root, "ls-tree", "-r", "-z", "--full-tree", rev, "--", pathspec).split("\0"):
        info, _, git_path = entry.partition("\t")
        mode, kind, sha = (info.split() + ["", "", ""])[:3]
        # Regular files only: symlinks (120000) and submodules (commit) are never followed.
        if kind != "blob" or mode not in {"100644", "100755"} or not git_path.endswith(".md"):
            continue
        files.append((git_path if pathspec == "." else git_path[len(pathspec) + 1 :], sha))
    if not files:
        return []
    batch = subprocess.run(
        ["git", "-C", str(git_root), "cat-file", "--batch"],
        input="\n".join(sha for _, sha in files).encode() + b"\n",
        check=True,
        capture_output=True,
    ).stdout
    texts: dict[str, bytes] = {}
    offset = 0
    for _, sha in files:
        header_end = batch.index(b"\n", offset)
        size = int(batch[offset:header_end].split()[2])
        texts[sha] = batch[header_end + 1 : header_end + 1 + size]
        offset = header_end + 1 + size + 1
    blocks: list[SourceTruthBlock] = []
    for relative_path, sha in sorted(files):
        try:
            text = texts[sha].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{relative_path}: not valid UTF-8: {exc}") from exc
        blocks.extend(_parse_text(source_root, relative_path, text))
    return blocks


def apply_markdown_git_source(
    engine: Any,
    *,
    tenant_id: str,
    user_id: str,
    root: str | Path,
    branch: str = "main",
    apply: bool = False,
    source_trust_tier: int = int(TrustTier.USER_AUTHORED),
    require_clean_git: bool = True,
) -> SourceSyncResult:
    source_root = _resolved_root(root)
    git_root = _git_output(source_root, "rev-parse", "--show-toplevel")
    git_root_path = Path(git_root).resolve()
    git_sha = _git_output(git_root_path, "rev-parse", "HEAD")
    git_branch = _git_output(git_root_path, "rev-parse", "--abbrev-ref", "HEAD")
    if require_clean_git:
        dirty = _git_output(git_root_path, "status", "--porcelain", "--", _git_pathspec(git_root_path, source_root))
        if dirty:
            raise ValueError("markdown/git source root must be clean; commit source changes or pass allow_dirty")

    # Committed content only, so git_sha is exactly what was compiled (allow_dirty ignores uncommitted edits).
    blocks = parse_markdown_git_blocks(source_root, git_sha)
    manifest = _committed_manifest(git_root_path, source_root, git_sha)
    if manifest is not None and (
        manifest.get("tenant_id"), manifest.get("user_id"), manifest.get("branch")
    ) != (tenant_id, user_id, branch):
        raise ValueError(f"{EXPORT_MANIFEST} was exported for another tenant, user or branch")
    result = SourceSyncResult(
        root=str(source_root),
        git_sha=git_sha,
        git_branch=git_branch,
        branch=branch,
        apply=apply,
        discovered=len(blocks),
        applied=0,
    )
    prior = _prior_source_blocks(engine, tenant_id=tenant_id, user_id=user_id, branch=branch, root=str(source_root))
    changed: set[tuple[str, str]] = set()
    current_cids: set[str] = set()
    for block in blocks:
        if block.assertion_id is not None:
            continue  # an exported block: applied by _apply_exported_blocks below
        key = (block.relative_path, block.block_id)
        source_identity = block.source_identity(git_sha)
        row = {
            "id": block.block_id,
            "path": block.relative_path,
            "start_line": block.start_line,
            "end_line": block.end_line,
            "source_identity": source_identity,
            "subject": block.subject,
            "predicate": block.predicate,
            "object": block.object_value,
        }
        if not apply:
            result.blocks.append(row)
            continue
        content = _evidence_content(block)
        ev = Evidence(
            tenant_id=tenant_id,
            user_id=user_id,
            actor="user",
            source_type=SOURCE_TRUTH_SOURCE_TYPE,
            source_identity=source_identity,
            content=content,
            metadata={
                **block.metadata,
                "source_truth": {
                    "block_id": block.block_id,
                    "path": block.relative_path,
                    "start_line": block.start_line,
                    "end_line": block.end_line,
                    "git_sha": git_sha,
                    "git_branch": git_branch,
                    "root": str(source_root),
                },
            },
            trust_tier=source_trust_tier,
            capability_tags=[SOURCE_TRUTH_CAPABILITY_TAG],
            sensitivity=block.sensitivity,
            access_policy={"tenant": tenant_id},
        )
        cid = evidence_cid(
            ev.content, tenant_id=ev.tenant_id, user_id=ev.user_id, source_type=ev.source_type,
            content_pointer=ev.content_pointer, modality=ev.modality, sensitivity=int(ev.sensitivity),
            document_segment_id=ev.document_segment_id,
        )
        entry = prior.get(key)
        if entry and cid in entry["cids"] and not (entry["live_cids"] - {cid}):
            # Already synced and not since replaced by another version of this block:
            # re-asserting it would undo a later correction of the same fact.
            result.unchanged += 1
            current_cids.add(cid)
            result.blocks.append({**row, "cid": cid, "status": "unchanged"})
            continue
        changed.add(key)
        cid = engine.append_evidence(ev, branch=branch)
        assertion = Assertion(
            tenant_id=tenant_id,
            user_id=user_id,
            subject=block.subject,
            predicate=block.predicate,
            object=block.object_value,
            confidence=block.confidence,
            scope=block.scope,
            source_evidence_cids=[cid],
            status="active",
            trust_tier=source_trust_tier,
            sensitivity=block.sensitivity,
            access_policy={"tenant": tenant_id},
        )
        if block.valid_from is not None:
            assertion.valid_from = block.valid_from
        previous = prior.get(key, {}).get("assertions", [])
        if (
            len(previous) == 1
            and (previous[0]["subject"], previous[0]["predicate"]) == (block.subject, block.predicate)
            and previous[0]["object"] != block.object_value
            and set(previous[0].get("source_evidence_cids") or []) <= prior[key]["cids"]
        ):
            # An in-place edit of a block supersedes its old value (bitemporal), even for
            # multi-valued predicates, the same way MCP supersede does.
            assertion.calibration = {"replaces_assertion_id": previous[0]["id"]}
            previous_at = parse_dt(previous[0].get("valid_from"))
            if previous_at is not None and assertion.valid_from <= previous_at:
                assertion.valid_from = previous_at + timedelta(microseconds=1)
            result.superseded_assertion_ids.append(previous[0]["id"])
        assertion_id = engine.upsert_assertion(assertion, branch=branch)
        current_cids.add(cid)
        result.applied += 1
        result.evidence_cids.append(cid)
        result.assertion_ids.append(assertion_id)
        result.blocks.append({**row, "cid": cid, "assertion_id": assertion_id, "status": "applied"})
    _apply_exported_blocks(
        engine, blocks, result, tenant_id=tenant_id, user_id=user_id, branch=branch, root=str(source_root),
        git_branch=git_branch, apply=apply, source_trust_tier=source_trust_tier,
        manifest=manifest,
    )
    seen = {(block.relative_path, block.block_id) for block in blocks}
    # An export rewrites a synced block as an assertion_id block; the fact it names keeps its sources.
    exported_ids = {block.assertion_id for block in blocks if block.assertion_id is not None}
    if not apply:
        # A kept block whose subject or predicate changed retires its old assertion too.
        slots = {(block.relative_path, block.block_id): (block.subject, block.predicate) for block in blocks}
        result.would_retire += [
            {"path": path, "id": block_id, "assertion_ids": ids}
            for (path, block_id), entry in sorted(prior.items())
            if (
                ids := [
                    item["id"] for item in entry["assertions"]
                    if slots.get((path, block_id)) != (item["subject"], item["predicate"])
                    and item["id"] not in exported_ids
                ]
            )
        ]
        return result
    # Upsert first, retire second: a fact also backed by other evidence (chat, or the same
    # block under a shifted auto id) keeps that support through tombstone recompute.
    candidates = {item["id"] for key, entry in prior.items() if key in changed or key not in seen for item in entry["assertions"]}
    live_cids = {
        cid for item in _branch_assertions(engine, tenant_id, candidates, branch)
        if item.get("status") in _LIVE_STATUSES and item["id"] not in exported_ids
        for cid in item.get("source_evidence_cids") or []
    }
    for key, entry in sorted(prior.items()):
        if key in seen and key not in changed:
            continue
        for cid in sorted((entry["cids"] & live_cids) - current_cids):
            engine.forget(tenant_id, cid, branch=branch, erasure_mode=ErasureMode.TOMBSTONE_RECOMPUTE)
    result.retired_assertion_ids = sorted({*result.retired_assertion_ids, *(
        item["id"] for item in _branch_assertions(engine, tenant_id, candidates, branch)
        if item.get("status") == "retracted"  # not slot-superseded rows: only what tombstone recompute retracted
    )})
    return result


def _apply_exported_blocks(
    engine: Any,
    blocks: list[SourceTruthBlock],
    result: SourceSyncResult,
    *,
    tenant_id: str,
    user_id: str,
    branch: str,
    root: str,
    git_branch: str,
    apply: bool,
    source_trust_tier: int,
    manifest: dict[str, Any] | None,
) -> None:
    """Apply edits and deletions of blocks written by ``export_markdown_memory``.

    A block names its stored fact by ``assertion_id``. Unchanged blocks write nothing (the
    fact keeps its tier); an edit supersedes the fact (or retires it and states the new one
    when its subject or predicate moved); a block the export wrote but the tree no longer
    has retires its fact. Ids of another tenant, user or branch, and retracted or forgotten
    facts, are rejected: a file never resurrects erased memory.
    """
    keyed = [block for block in blocks if block.assertion_id is not None]
    if not keyed and not manifest:
        return
    git_sha = result.git_sha
    exported = engine.export_tenant(tenant_id)
    rows = {
        row["id"]: row for row in exported.get("assertions", [])
        if row.get("branch", "main") == branch and row.get("user_id") == user_id
    }
    # Live facts a previous sync stated from an edited exported block, by that block's assertion_id,
    # so a tree that was not re-exported since keeps editing (or retiring) the current value.
    edited_from: dict[str, str] = {}
    for ev in exported.get("evidence", []):
        meta = (ev.get("metadata") or {}).get("source_truth")
        if (
            ev.get("source_type") == SOURCE_TRUTH_SOURCE_TYPE and not ev.get("erased")
            and ev.get("branch", "main") == branch and ev.get("user_id") == user_id
            and isinstance(meta, dict) and meta.get("root") == root and meta.get("assertion_id")
        ):
            edited_from[ev["cid"]] = str(meta["assertion_id"])
    lineage: dict[str, list[dict[str, Any]]] = {}
    for row in rows.values():
        if row.get("status") in _LIVE_STATUSES:
            for exported_id in {edited_from[c] for c in row.get("source_evidence_cids") or [] if c in edited_from}:
                lineage.setdefault(exported_id, []).append(row)

    def current(record: dict[str, Any]) -> list[dict[str, Any]]:
        live = [record] if record.get("status") in _LIVE_STATUSES else []
        return live + [row for row in lineage.get(record["id"], []) if row["id"] != record["id"]]

    def reject(block: SourceTruthBlock, row: dict[str, Any], reason: str) -> None:
        result.rejected.append({"path": block.relative_path, "assertion_id": block.assertion_id, "reason": reason})
        result.blocks.append({**row, "status": "rejected", "reason": reason})

    counts = Counter(block.assertion_id for block in keyed)
    for block in keyed:
        row = {
            "assertion_id": block.assertion_id,
            "path": block.relative_path,
            "start_line": block.start_line,
            "end_line": block.end_line,
            "source_identity": f"git:{block.relative_path}@{git_sha}#{block.assertion_id}",
            "subject": block.subject,
            "predicate": block.predicate,
            "object": block.object_value,
        }
        if counts[block.assertion_id] > 1:
            # A copied block would edit the same fact twice and flip it on every sync.
            reject(block, row, "this assertion_id is in several blocks; drop it from the copy to add a new fact")
            continue
        record = rows.get(str(block.assertion_id))
        if record is None:
            reject(block, row, "unknown assertion_id for this tenant, user and branch")
            continue
        if (record.get("calibration") or {}).get("dependency_erased") or record.get("predicate") == "erased":
            reject(block, row, "this fact was forgotten; its export block cannot restore it")
            continue
        targets = current(record)
        ev = _exported_block_evidence(
            block, targets[0] if len(targets) == 1 else record, tenant_id=tenant_id, user_id=user_id,
            git_sha=git_sha, git_branch=git_branch, root=root, source_trust_tier=source_trust_tier,
        )
        cid = evidence_cid(
            ev.content, tenant_id=ev.tenant_id, user_id=ev.user_id, source_type=ev.source_type,
            content_pointer=ev.content_pointer, modality=ev.modality, sensitivity=int(ev.sensitivity),
            document_segment_id=ev.document_segment_id,
        )
        if not targets:
            if (record.get("status") == "superseded" and _block_matches(block, record)) or cid in edited_from:
                # Untouched (or already applied) block whose fact changed since: never re-assert it.
                result.unchanged += 1
                result.blocks.append({**row, "status": "unchanged"})
            elif record.get("status") == "superseded":
                reject(block, row, "this fact changed after the export; export again before editing it")
            else:
                reject(block, row, "this fact was retired; add it as a new block without assertion_id to restate it")
            continue
        if len(targets) > 1:
            reject(block, row, "this block maps to several current facts; export again before editing it")
            continue
        target = targets[0]
        if _block_matches(block, target) or cid in (target.get("source_evidence_cids") or []):
            result.unchanged += 1
            result.blocks.append({**row, "status": "unchanged"})
            continue
        if source_trust_tier > int(target.get("trust_tier", 0)):
            reject(block, row, "a less trusted source cannot edit this fact")
            continue
        same_slot = (
            block.subject == target["subject"]
            and assertion_predicate_key(block.predicate)[0] == assertion_predicate_key(target["predicate"])[0]
            and block.object_value != target["object"]
        )
        if not apply:
            result.blocks.append({**row, "status": "would_supersede" if same_slot else "would_replace",
                                  "target_assertion_id": target["id"]})
            continue
        cid = engine.append_evidence(ev, branch=branch)
        assertion = Assertion(
            tenant_id=tenant_id,
            user_id=user_id,
            subject=block.subject,
            predicate=block.predicate,
            object=block.object_value,
            confidence=block.confidence,
            scope=dict(target.get("scope") or {}),
            source_evidence_cids=[cid],
            status="active",
            trust_tier=source_trust_tier,
            sensitivity=ev.sensitivity,
            access_policy=dict(ev.access_policy),
        )
        exported_from = parse_dt(record.get("valid_from"))
        if block.valid_from is not None and block.valid_from != exported_from:
            assertion.valid_from = block.valid_from
        previous_at = parse_dt(target.get("valid_from"))
        if same_slot:
            # The same transition MCP supersede uses: the old value closes, history stays.
            assertion.calibration = {"replaces_assertion_id": target["id"]}
            if previous_at is not None and assertion.valid_from <= previous_at:
                assertion.valid_from = previous_at + timedelta(microseconds=1)
            result.superseded_assertion_ids.append(target["id"])
        else:
            # Another slot, or only confidence/valid_from moved: retire first, so the new
            # statement is not folded back into the old row.
            _retire_assertion(engine, target, branch=branch, reason="edited in source export", git_sha=git_sha)
            result.retired_assertion_ids.append(target["id"])
        assertion_id = engine.upsert_assertion(assertion, branch=branch)
        result.applied += 1
        result.evidence_cids.append(cid)
        result.assertion_ids.append(assertion_id)
        result.blocks.append({**row, "cid": cid, "assertion_id": assertion_id, "status": "applied",
                              "target_assertion_id": target["id"]})
    present = {block.assertion_id for block in keyed}
    # An edit can land on the same value as another fact and merge into its row: a block still in
    # the tree (or written by this sync) keeps that row alive when the other block is deleted.
    kept = {*result.assertion_ids, *(
        item["id"] for exported_id in present if exported_id in rows for item in current(rows[exported_id])
    )}
    for exported_id in sorted(set((manifest or {}).get("assertion_ids") or []) - present):
        record = rows.get(str(exported_id))
        if record is None:
            continue
        retiring = [
            item for item in current(record)
            if source_trust_tier <= int(item.get("trust_tier", 0)) and item["id"] not in kept
        ]
        if not retiring:
            continue
        if not apply:
            result.would_retire.append({"path": EXPORT_MANIFEST, "id": exported_id,
                                        "assertion_ids": [item["id"] for item in retiring]})
            continue
        for item in retiring:
            _retire_assertion(engine, item, branch=branch, reason="block removed from source export", git_sha=git_sha)
            result.retired_assertion_ids.append(item["id"])


def _block_matches(block: SourceTruthBlock, row: dict[str, Any]) -> bool:
    return (
        (block.subject, block.predicate, block.object_value)
        == tuple(str(row[key]).strip() for key in ("subject", "predicate", "object"))
        and abs(block.confidence - float(row.get("confidence", 0.0))) < 1e-9
        and (block.valid_from is None or block.valid_from == parse_dt(row.get("valid_from")))
    )


def _exported_block_evidence(
    block: SourceTruthBlock, target: dict[str, Any], *, tenant_id: str, user_id: str, git_sha: str,
    git_branch: str, root: str, source_trust_tier: int,
) -> Evidence:
    return Evidence(
        tenant_id=tenant_id,
        user_id=user_id,
        actor="user",
        source_type=SOURCE_TRUTH_SOURCE_TYPE,
        source_identity=f"git:{block.relative_path}@{git_sha}#{block.assertion_id}",
        # Path- and line-free: moving the block within the export must not mint a new cid.
        content=f"assertion_id = {block.assertion_id!r}\n\n```{SOURCE_TRUTH_FENCE}\n{block.body}\n```",
        metadata={
            **block.metadata,
            "source_truth": {
                "assertion_id": block.assertion_id,
                "path": block.relative_path,
                "start_line": block.start_line,
                "end_line": block.end_line,
                "git_sha": git_sha,
                "git_branch": git_branch,
                "root": root,
            },
        },
        trust_tier=source_trust_tier,
        capability_tags=[SOURCE_TRUTH_CAPABILITY_TAG],
        # An edit never lowers how sensitive the fact was, or widens who may read it.
        sensitivity=max(block.sensitivity, int(target.get("sensitivity") or 0)),
        access_policy=dict(target.get("access_policy") or {"tenant": tenant_id}),
    )


def _retire_assertion(engine: Any, row: dict[str, Any], *, branch: str, reason: str, git_sha: str) -> None:
    """Retract a fact by status change (audited, text kept as history), never by erasing its sources."""
    item = Assertion.from_dict(row)
    item.status = "retracted"
    item.calibration = {**item.calibration, "source_truth_retired": {"reason": reason, "git_sha": git_sha}}
    engine.upsert_assertion(item, branch=branch)
    engine.record_audit_event(
        item.tenant_id, "source_sync", "retire_assertion", item.id,
        {"branch": branch, "reason": reason, "git_sha": git_sha, "status": "retracted"},
        source=SOURCE_TRUTH_SOURCE_TYPE, trust_tier=item.trust_tier,
    )


def _committed_manifest(git_root: Path, source_root: Path, git_sha: str) -> dict[str, Any] | None:
    pathspec = _git_pathspec(git_root, source_root)
    name = EXPORT_MANIFEST if pathspec == "." else f"{pathspec}/{EXPORT_MANIFEST}"
    shown = subprocess.run(["git", "-C", str(git_root), "show", f"{git_sha}:{name}"], capture_output=True)
    if shown.returncode != 0:
        return None
    try:
        manifest = json.loads(shown.stdout.decode("utf-8"))
    except ValueError as exc:
        raise ValueError(f"{EXPORT_MANIFEST}: not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != EXPORT_FORMAT:
        raise ValueError(f"{EXPORT_MANIFEST}: not a {EXPORT_FORMAT} manifest")
    return manifest


def export_markdown_memory(
    rows: list[dict[str, Any]], *, root: str | Path, tenant_id: str, user_id: str, branch: str = "main"
) -> dict[str, Any]:
    """Write current facts as editable Markdown, one file per subject, plus a manifest of what was written.

    ``rows`` are the caller's already-authorized assertion rows. The output is deterministic, so
    exporting an unchanged store again reproduces the committed tree byte for byte.
    """
    target = Path(root).expanduser().resolve()
    manifest_path = target / EXPORT_MANIFEST
    previous: dict[str, Any] = {}
    if target.exists():
        if not target.is_dir():
            raise ValueError(f"export root is not a directory: {target}")
        if manifest_path.is_file():
            previous = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (previous.get("format"), previous.get("tenant_id"), previous.get("user_id"), previous.get("branch")) != (
                EXPORT_FORMAT, tenant_id, user_id, branch
            ):
                raise ValueError(f"{target} holds an export for another tenant, user or branch")
        elif any(entry.name != ".git" for entry in target.iterdir()):
            raise ValueError(f"{target} is not empty and holds no {EXPORT_MANIFEST}; choose an empty directory")
        try:
            dirty = _git_output(target, "status", "--porcelain", "--untracked-files=all", "--", ".")
        except ValueError:
            dirty = ""  # not a git work tree: nothing uncommitted to lose
        if dirty:
            raise ValueError(f"{target} has uncommitted changes; commit or sync them before exporting again")
    else:
        target.mkdir(parents=True, mode=0o700)
    by_subject: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_subject.setdefault(str(row["subject"]), []).append(row)
    files: dict[str, str] = {}
    for subject in sorted(by_subject):
        stem = re.sub(r"[^a-z0-9]+", "-", subject.casefold()).strip("-")[:60] or "subject"
        name, n = f"{stem}.md", 1
        while name in files:
            n += 1
            name = f"{stem}-{n}.md"
        files[name] = _render_subject(subject, by_subject[subject])
    for name in files:  # refuse before touching any file
        if (target / name).exists() and name not in (previous.get("files") or {}):
            raise ValueError(f"{target / name} was not written by an export; move it before exporting")
    stale = sorted(set(previous.get("files") or {}) - set(files))
    for name in stale:
        if Path(name).name == name and name.endswith(".md"):
            (target / name).unlink(missing_ok=True)
    for name, text in files.items():
        (target / name).write_text(text, encoding="utf-8", newline="\n")
    manifest = {
        "format": EXPORT_FORMAT,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "branch": branch,
        "assertion_ids": sorted(str(row["id"]) for row in rows),
        "files": {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in files.items()},
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return {
        "root": str(target),
        "files": sorted(files),
        "removed": stale,
        "assertions": len(rows),
        "manifest": str(manifest_path),
        "next": "Review and edit the files, commit them, then run source sync with apply.",
        "erasure_note": EXPORT_ERASURE_NOTE,
    }


def _render_subject(subject: str, rows: list[dict[str, Any]]) -> str:
    def text(value: Any) -> str:
        return json.dumps(str(value), ensure_ascii=False)  # a JSON string is a valid TOML basic string

    parts = [
        "<!-- Mnemosyne memory export. Edit a block's subject, predicate, object, confidence or valid_from,",
        "commit, and sync: the old value is superseded. Delete a block to retire its fact. Add a new fact as a",
        f"block without assertion_id. trust_tier is shown, not editable. {EXPORT_ERASURE_NOTE} -->",
        "",
        f"# {' '.join(subject.split())}",
    ]
    for row in sorted(rows, key=lambda item: (str(item["predicate"]), str(item["object"]), str(item["id"]))):
        parts += [
            "",
            f"```{SOURCE_TRUTH_FENCE}",
            f"assertion_id = {text(row['id'])}",
            f"subject = {text(row['subject'])}",
            f"predicate = {text(row['predicate'])}",
            f"object = {text(row['object'])}",
            f"confidence = {float(row.get('confidence', 0.95))!r}",
            f"valid_from = {text(dt_to_json(parse_dt(row.get('valid_from'))))}",
            f"trust_tier = {int(row.get('trust_tier', 0))}",
            "```",
        ]
    return "\n".join(parts) + "\n"


def _branch_assertions(engine: Any, tenant_id: str, ids: set[str], branch: str) -> list[dict[str, Any]]:
    if not ids:
        return []
    rows = engine.export_tenant(tenant_id, ids).get("assertions", [])
    return [row for row in rows if row.get("branch", "main") == branch]


def _prior_source_blocks(
    engine: Any, *, tenant_id: str, user_id: str, branch: str, root: str
) -> dict[tuple[str, str], dict[str, Any]]:
    """Evidence cids and live assertions from blocks this root synced before, keyed by (path, block id)."""
    exported = engine.export_tenant(tenant_id)
    cids_by_key: dict[tuple[str, str], set[str]] = {}
    for row in exported.get("evidence", []):
        meta = (row.get("metadata") or {}).get("source_truth")
        if (
            row.get("source_type") != SOURCE_TRUTH_SOURCE_TYPE
            or row.get("erased")
            or row.get("branch", "main") != branch
            or row.get("user_id") != user_id
            or not isinstance(meta, dict)
            # Legacy rows without a root can't be told apart from another root's, so they are never retired.
            or meta.get("root") != root
            or meta.get("assertion_id")  # edits of exported blocks are keyed by assertion id, not path
        ):
            continue
        cids_by_key.setdefault((str(meta.get("path")), str(meta.get("block_id"))), set()).add(row["cid"])
    live = [
        row for row in exported.get("assertions", [])
        if row.get("branch", "main") == branch and row.get("status") in _LIVE_STATUSES
    ]
    by_cid: dict[str, list[dict[str, Any]]] = {}
    for row in live:
        for cid in set(row.get("source_evidence_cids") or []):
            by_cid.setdefault(cid, []).append(row)
    prior: dict[tuple[str, str], dict[str, Any]] = {}
    for key, cids in cids_by_key.items():
        assertions = list({id(row): row for cid in cids for row in by_cid.get(cid, [])}.values())
        live_cids = {cid for row in assertions for cid in row.get("source_evidence_cids") or [] if cid in cids}
        prior[key] = {"cids": cids, "assertions": assertions, "live_cids": live_cids}
    return prior


def _parse_text(root: Path, relative_path: str, text: str) -> list[SourceTruthBlock]:
    lines = text.splitlines()
    blocks: list[SourceTruthBlock] = []
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if not line.startswith("```") or SOURCE_TRUTH_FENCE not in line:
            index += 1
            continue
        start = index + 1
        body_lines: list[str] = []
        index += 1
        while index < len(lines) and lines[index].strip() != "```":
            body_lines.append(lines[index])
            index += 1
        if index >= len(lines):
            raise ValueError(f"unclosed {SOURCE_TRUTH_FENCE} block in {relative_path}:{start}")
        end = index + 1
        try:
            block = _parse_block(root, relative_path, start, end, "\n".join(body_lines).strip())
        except ValueError as exc:  # TOMLDecodeError included: name the file and line
            raise ValueError(f"{relative_path}:{start}: {exc}") from exc
        blocks.append(block)
        index += 1
    return blocks


def _parse_block(root: Path, relative_path: str, start_line: int, end_line: int, body: str) -> SourceTruthBlock:
    data = tomllib.loads(body)
    block_id = _string_field(data, "id", default=f"{PurePosixPath(relative_path).stem}-{start_line}")
    subject = _string_field(data, "subject")
    predicate = _string_field(data, "predicate")
    object_value = _string_field(data, "object", aliases=("object_value", "value"))
    confidence = float(data.get("confidence", 0.95))
    if not 0 <= confidence <= 1:
        raise ValueError("confidence must be between 0 and 1")
    scope = data.get("scope", {})
    metadata = data.get("metadata", {})
    if not isinstance(scope, dict):
        raise ValueError("scope must be a TOML table")
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be a TOML table")
    assertion_id = data.get("assertion_id")
    if assertion_id is not None and not (isinstance(assertion_id, str) and assertion_id.strip()):
        raise ValueError("assertion_id must be a non-empty string")
    return SourceTruthBlock(
        block_id=block_id,
        path=root / relative_path,
        relative_path=relative_path,
        start_line=start_line,
        end_line=end_line,
        body=body,
        subject=subject,
        predicate=predicate,
        object_value=object_value,
        confidence=confidence,
        scope=dict(scope),
        valid_from=parse_dt(data.get("valid_from")),
        sensitivity=int(data.get("sensitivity", 0)),
        metadata=dict(metadata),
        assertion_id=assertion_id.strip() if assertion_id is not None else None,
    )


def _string_field(data: dict[str, Any], key: str, *, aliases: tuple[str, ...] = (), default: str | None = None) -> str:
    for candidate in (key, *aliases):
        value = data.get(candidate)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if default is not None:
        return default
    raise ValueError(f"missing required string field {key!r}")


def _evidence_content(block: SourceTruthBlock) -> str:
    # Only what the block says: a commit sha or shifted line numbers must not mint a new cid.
    return f"path = {block.relative_path!r}\nid = {block.block_id!r}\n\n```{SOURCE_TRUTH_FENCE}\n{block.body}\n```"


def _resolved_root(root: str | Path) -> Path:
    path = Path(root).expanduser().resolve()
    if not path.exists() or not path.is_dir():
        raise ValueError(f"source root does not exist or is not a directory: {path}")
    return path


def _git_output(cwd: Path, *args: str) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        message = (exc.stderr or exc.stdout or "").strip()
        raise ValueError(f"git {' '.join(args)} failed for {cwd}: {message}") from exc
    return completed.stdout.strip()


def _git_pathspec(git_root: Path, source_root: Path) -> str:
    try:
        relative = source_root.relative_to(git_root)
    except ValueError as exc:
        raise ValueError(f"source root {source_root} is outside git root {git_root}") from exc
    return "." if str(relative) == "." else relative.as_posix()
