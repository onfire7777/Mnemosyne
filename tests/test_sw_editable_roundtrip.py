"""Editable Markdown round trip: export current memory, edit it in git, sync the edits back."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Assertion, Evidence, parse_dt
from mnemosyne.source_truth import EXPORT_MANIFEST
from mnemosyne.sqlite_engine import SqliteEngine

TENANT, USER = "tenant-rt", "owner"


@pytest.fixture(params=["local", "sqlite", "postgres"])
def tools(request, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "TENANT", f"tenant-rt-{uuid.uuid4().hex[:12]}")
    if request.param == "postgres":
        if not os.environ.get("MNEMOSYNE_POSTGRES_DSN"):
            pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
        from mnemosyne.postgres_engine import PostgresEngine

        engine = PostgresEngine(os.environ["MNEMOSYNE_POSTGRES_DSN"])
    else:
        engine = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "store")
    yield MemoryTools(engine)
    if request.param != "local":
        engine.close()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True, capture_output=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "owner@example.test")
    _git(repo, "config", "user.name", "Owner")
    (repo / "README.md").write_text("notes\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _fact(tools: MemoryTools, predicate: str, obj: str, *, tier: int, sensitivity: int = 0, user: str = USER) -> str:
    engine = tools.engine
    cid = engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id=user, actor="user", source_type="chat", content=f"{predicate} {obj}",
        trust_tier=tier, sensitivity=sensitivity,
    ))
    return engine.upsert_assertion(Assertion(
        tenant_id=TENANT, user_id=user, subject="user", predicate=predicate, object=obj,
        source_evidence_cids=[cid], trust_tier=tier, sensitivity=sensitivity, access_policy={"tenant": TENANT},
    ))


def _rows(tools: MemoryTools) -> dict[str, dict]:
    return {row["id"]: row for row in tools.engine.export_tenant(TENANT)["assertions"]}


def _sync(tools: MemoryTools, root: Path, *, apply: bool = True) -> dict:
    return tools.source_sync(TENANT, USER, str(root), apply=apply, role="operator", source_trust_tier=0)


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")


def _drop_block(path: Path, assertion_id: str) -> None:
    text = path.read_text(encoding="utf-8")
    start = text.index(f'assertion_id = "{assertion_id}"')
    fence = text.rindex("```mnemosyne-assertion", 0, start)
    end = text.index("```", start) + 3
    path.write_text(text[:fence] + text[end:], encoding="utf-8", newline="\n")


def test_export_edit_delete_sync_round_trip(tools: MemoryTools, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = repo / "memory"
    coffee = _fact(tools, "likes", "coffee", tier=3)
    berlin = _fact(tools, "lives_in", "Berlin", tier=0)
    editor = _fact(tools, "prefers_editor", "vim", tier=5)
    secret = _fact(tools, "has_condition", "asthma", tier=0, sensitivity=3)

    exported = tools.source_export(TENANT, USER, str(root), max_sensitivity=1)
    assert exported["files"] == ["user.md"] and exported["assertions"] == 3
    assert "forget" in exported["erasure_note"]
    text = (root / "user.md").read_text(encoding="utf-8")
    assert "asthma" not in text and secret not in text
    _commit(repo, "export")

    # Untouched export: nothing written, tiers kept (no laundering into tier 0).
    evidence_before = len(tools.engine.export_tenant(TENANT)["evidence"])
    synced = _sync(tools, root)
    assert synced["unchanged"] == 3 and synced["applied"] == 0 and not synced["rejected"]
    assert len(tools.engine.export_tenant(TENANT)["evidence"]) == evidence_before
    assert {i: _rows(tools)[i]["trust_tier"] for i in (coffee, berlin, editor)} == {coffee: 3, berlin: 0, editor: 5}

    # Re-export of an unchanged store reproduces the committed tree.
    tools.source_export(TENANT, USER, str(root), max_sensitivity=1)
    assert _git(repo, "status", "--porcelain") == ""

    before_edit = parse_dt(_rows(tools)[coffee]["valid_from"]) + timedelta(microseconds=1)
    _edit(root / "user.md", 'object = "coffee"', 'object = "tea"')
    _drop_block(root / "user.md", berlin)
    _commit(repo, "edit tea, drop berlin")
    plan = _sync(tools, root, apply=False)
    assert [b["status"] for b in plan["blocks"] if b.get("target_assertion_id") == coffee] == ["would_supersede"]
    assert any(berlin in entry["assertion_ids"] for entry in plan["would_retire"])
    synced = _sync(tools, root)
    rows = _rows(tools)
    tea = next(r for r in rows.values() if r["object"] == "tea")
    assert rows[coffee]["status"] == "superseded" and rows[coffee]["valid_to"] is not None
    assert tea["status"] == "active" and tea["trust_tier"] == 0
    tea_sources = [e for e in tools.engine.export_tenant(TENANT)["evidence"] if e["cid"] in tea["source_evidence_cids"]]
    assert [e["source_type"] for e in tea_sources] == ["markdown_git"]
    assert rows[berlin]["status"] == "retracted" and rows[berlin]["object"] == "Berlin"  # retired, not erased
    assert berlin in synced["retired_assertion_ids"] and coffee in synced["superseded_assertion_ids"]
    assert rows[editor]["status"] == "active" and rows[editor]["trust_tier"] == 5
    assert any(e.get("target_id") == berlin and e.get("op") == "retire_assertion"
               for e in tools.engine.export_tenant(TENANT)["audit_log"])
    assert [a.object for a in tools.engine.as_of("user", "likes", before_edit, tenant_id=TENANT)] == ["coffee"]

    # Syncing again without a re-export changes nothing.
    count = len(rows)
    again = _sync(tools, root)
    assert again["applied"] == 0 and not again["rejected"] and not again["retired_assertion_ids"]
    assert len(_rows(tools)) == count

    # A second edit of the same (not re-exported) block edits the current value.
    _edit(root / "user.md", 'object = "tea"', 'object = "mate"')
    _edit(root / "user.md", 'object = "vim"', 'object = "emacs"')
    _commit(repo, "mate, emacs")
    _sync(tools, root)
    live = {r["object"] for r in _rows(tools).values() if r["predicate"] == "likes" and r["status"] == "active"}
    assert live == {"mate"}

    # A later chat correction is never undone by the stale (applied, not re-exported) block.
    mate = next(r["id"] for r in _rows(tools).values() if r["object"] == "mate" and r["status"] == "active")
    tools.supersede(TENANT, USER, mate, new={"object": "cocoa"})
    tools.correct(TENANT, USER, "user", "prefers_editor", "helix", "I use helix now")
    stale = _sync(tools, root)
    assert stale["applied"] == 0 and not stale["rejected"]
    live = {r["object"] for r in _rows(tools).values() if r["predicate"] == "likes" and r["status"] == "active"}
    assert live == {"cocoa"}
    editors = {r["object"] for r in _rows(tools).values() if r["predicate"] == "prefers_editor" and r["status"] == "active"}
    assert editors == {"helix"}

    # Re-export picks up the new ids and the tree round-trips again.
    tools.source_export(TENANT, USER, str(root), max_sensitivity=1)
    _commit(repo, "re-export")
    assert _sync(tools, root)["applied"] == 0


def test_sync_rejects_foreign_and_forgotten_ids(tools: MemoryTools, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = repo / "memory"
    mine = _fact(tools, "likes", "coffee", tier=0)
    theirs = _fact(tools, "likes", "tea", tier=0, user="someone-else")
    tools.source_export(TENANT, USER, str(root))
    _commit(repo, "export")
    for cid in _rows(tools)[mine]["source_evidence_cids"]:
        tools.forget(TENANT, cid, user_id=USER)
    with (root / "user.md").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f'\n```mnemosyne-assertion\nassertion_id = "{theirs}"\nsubject = "user"\n'
                     'predicate = "likes"\nobject = "rum"\n```\n')
    _commit(repo, "inject")
    synced = _sync(tools, root)
    assert {r["assertion_id"] for r in synced["rejected"]} == {mine, theirs}
    assert synced["applied"] == 0
    rows = _rows(tools)
    assert rows[theirs]["object"] == "tea" and rows[theirs]["status"] == "active"
    assert not [r for r in rows.values() if r["status"] == "active" and r["object"] in {"coffee", "rum"}]


def test_subject_edit_and_reexported_plain_block(tools: MemoryTools, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = repo / "memory"
    root.mkdir()
    (root / "notes.md").write_text(
        '```mnemosyne-assertion\nsubject = "Ana"\npredicate = "works_at"\nobject = "Acme"\n```\n',
        encoding="utf-8", newline="\n",
    )
    _commit(repo, "plain block")
    plain = _sync(tools, root)["assertion_ids"][0]
    # Exporting into the synced root replaces the plain block with its exported form.
    (root / "notes.md").unlink()
    _commit(repo, "move to export")
    with pytest.raises(ValueError, match="not empty"):
        (root / "keep.txt").write_text("x", encoding="utf-8")
        tools.source_export(TENANT, USER, str(root))
    (root / "keep.txt").unlink()
    root.rmdir()
    tools.source_export(TENANT, USER, str(root))
    _commit(repo, "export")
    assert not _sync(tools, root, apply=False)["would_retire"]  # the dry run agrees with apply
    synced = _sync(tools, root)
    assert _rows(tools)[plain]["status"] == "active" and not synced["retired_assertion_ids"]

    _edit(root / "ana.md", 'subject = "Ana"', 'subject = "Ana Lima"')
    _commit(repo, "rename")
    _sync(tools, root)
    rows = _rows(tools)
    assert rows[plain]["status"] == "retracted"
    assert [r["subject"] for r in rows.values() if r["status"] == "active"] == ["Ana Lima"]

    # Export refuses a dirty tree, and sync refuses a manifest of another owner.
    (root / "ana.md").write_text("draft\n", encoding="utf-8")
    with pytest.raises(ValueError, match="uncommitted"):
        tools.source_export(TENANT, USER, str(root))
    _git(repo, "checkout", "--", ".")
    manifest = json.loads((root / EXPORT_MANIFEST).read_text(encoding="utf-8"))
    (root / EXPORT_MANIFEST).write_text(json.dumps({**manifest, "user_id": "someone-else"}), encoding="utf-8")
    _commit(repo, "foreign manifest")
    with pytest.raises(ValueError, match="another tenant, user or branch"):
        _sync(tools, root)


def test_copied_block_and_merged_edit_keep_facts(tools: MemoryTools, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    root = repo / "memory"
    coffee = _fact(tools, "likes", "coffee", tier=0)
    tea = _fact(tools, "likes", "tea", tier=0)
    tools.source_export(TENANT, USER, str(root))
    _commit(repo, "export")
    path = root / "user.md"
    # A copied block keeps the assertion_id: it is rejected, not applied as an edit that flips each sync.
    text = path.read_text(encoding="utf-8")
    block = text[text.index(f'```mnemosyne-assertion\nassertion_id = "{coffee}"'):]
    block = block[: block.index("```", 3) + 3]
    path.write_text(text + "\n" + block.replace('"coffee"', '"cocoa"') + "\n", encoding="utf-8", newline="\n")
    _commit(repo, "copy")
    for _ in range(2):
        synced = _sync(tools, root)
        assert synced["applied"] == 0 and {r["assertion_id"] for r in synced["rejected"]} == {coffee}
        assert {r["object"] for r in _rows(tools).values() if r["status"] == "active"} == {"coffee", "tea"}
    _git(repo, "reset", "--hard", "HEAD~1")
    # Editing coffee into tea merges into tea's row; deleting the coffee block must not retire tea.
    _edit(path, 'object = "coffee"', 'object = "tea"')
    _commit(repo, "coffee to tea")
    _sync(tools, root)
    _drop_block(path, coffee)
    _commit(repo, "drop coffee block")
    _sync(tools, root)
    assert {r["object"] for r in _rows(tools).values() if r["status"] == "active"} == {"tea"}
    assert _rows(tools)[tea]["status"] == "active"


def test_profile_memory_export_and_sync(tmp_path: Path) -> None:
    from mnemosyne.profile_cli import _run
    from mnemosyne.shared_profile import SharedProfile, initialize_profile

    path = tmp_path / "profile.json"
    initialize_profile(path, user="lee", store=tmp_path / "store")
    profile = SharedProfile.load(path)
    engine = SqliteEngine(profile.store)
    try:
        cid = engine.append_evidence(Evidence(tenant_id=profile.tenant_id, user_id="lee", actor="user",
                                              source_type="chat", content="likes coffee", trust_tier=0))
        engine.upsert_assertion(Assertion(tenant_id=profile.tenant_id, user_id="lee", subject="user",
                                          predicate="likes", object="coffee", source_evidence_cids=[cid],
                                          trust_tier=0, access_policy={"tenant": profile.tenant_id}))
    finally:
        engine.close()
    repo = _repo(tmp_path)
    root = repo / "memory"

    def run(action: str, apply: bool = False) -> dict:
        return _run(argparse.Namespace(profile=path, profile_command="memory", action=action, root=root,
                                       max_sensitivity=None, apply=apply, allow_dirty=False))

    assert run("export")["assertions"] == 1
    _edit(root / "user.md", 'object = "coffee"', 'object = "tea"')
    _commit(repo, "tea")
    assert run("sync")["applied"] == 0  # dry run by default
    assert run("sync", apply=True)["applied"] == 1
