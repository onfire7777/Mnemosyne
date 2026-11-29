"""Opaque-box E2E tests for F1 (R1.1 Git diff/log/show exclusion & TTL, raw repo path KP gating)
and F2 (R1.1 read_knowledge_context IDF/title-coverage & semantic gating).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import math
import os
from pathlib import Path
import subprocess
from typing import Any

import pytest

from mnemosyne.answering import AnswerReadContext
from mnemosyne.experience.integration import configure_learning
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.hosts.query_embedding import ScopedQueryEmbeddingProvider
from mnemosyne.knowledge_maintenance import (
    KnowledgeMaintenanceWorker,
    automatic_page_current,
    read_knowledge_context,
)
from mnemosyne.models import Assertion, utc_now
from mnemosyne.project_observations import (
    consolidated_fact_metadata,
    extract_observed_claims,
    project_grounded_synthesis,
    project_observed_memory,
)
from mnemosyne.retrieval import (
    EmbeddingProvider,
    HashingEmbeddingProvider,
    RetrievalAdapters,
)
from tests.e2e_mnemosyne.harness import (
    DeterministicReranker,
    build_git_diff_payload,
    build_git_log_payload,
    build_git_show_payload,
    build_sample_repo,
    make_evidence,
)


def _writer_context(
    tenant_id: str,
    *,
    user_id: str = "user-1",
    branch: str = "main",
) -> AnswerReadContext:
    return AnswerReadContext(
        tenant_id=tenant_id,
        branch=branch,
        user_id=user_id,
        role="agent",
        source_trust_tier=1,
    )


def _all_assertions(engine: Any, tenant_id: str, branch: str = "main") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    after = ""
    while True:
        chunk = engine.knowledge_source_batch(
            tenant_id,
            branch,
            collection="assertions",
            after=after,
            limit=512,
        )
        rows.extend(chunk)
        if len(chunk) < 512:
            return rows
        after = chunk[-1]["id"]


def _seed_assertion_with_evidence(
    engine: Any,
    tenant_id: str,
    *,
    user_id: str = "user-1",
    subject: str,
    predicate: str,
    obj: str,
    content: str | None = None,
    epistemic_class: str = "direct_user",
    observation_kind: str | None = None,
    entity_mentions: list[str] | None = None,
    expires_at: str | None = None,
    branch: str = "main",
    trust_tier: int = 0,
    entailed: bool = False,
) -> tuple[str, str]:
    text = content or f"{subject} {predicate.replace('_', ' ')} {obj}."
    actor = "tool" if epistemic_class == "observed_tool" else "user"
    source_type = "learning_tool_result" if actor == "tool" else "chat"
    ev = make_evidence(
        tenant_id,
        text,
        user_id=user_id,
        actor=actor,
        source_type=source_type,
        trust_tier=trust_tier,
    )
    policy: dict[str, Any] = {"tenant": tenant_id, "allow_principals": [user_id]}
    if expires_at is not None:
        policy["expires_at"] = expires_at
    ev.access_policy = dict(policy)
    cid = engine.append_evidence(ev, branch=branch)

    calibration: dict[str, Any] = {
        "epistemic_class": epistemic_class,
        "source_spans": [{"cid": cid, "start": 0, "end": len(text), "quote": text}],
        "source_quote": text,
        "entity_mentions": list(entity_mentions) if entity_mentions is not None else [subject],
    }
    if observation_kind is not None:
        calibration["projection_kind"] = "project_observation"
        calibration["observation_kind"] = observation_kind
    if entailed:
        calibration["entailment_review"] = {"entailed": True}

    assertion = Assertion(
        tenant_id=tenant_id,
        subject=subject,
        predicate=predicate,
        object=obj,
        user_id=user_id,
        branch=branch,
        source_evidence_cids=[cid],
        status="active",
        trust_tier=trust_tier,
        access_policy=dict(policy),
        calibration=calibration,
    )
    aid = engine.upsert_assertion(assertion, branch=branch)
    return cid, aid


@dataclass(frozen=True)
class _ControlledCosineEmbedder(EmbeddingProvider):
    """3-D unit-vector embedder to test exact cosine threshold 0.45 without lexical overlap."""

    name: str = "controlled-cosine-e2e"
    dims: int = 3
    model: str = "controlled-cosine-3d"
    query_prefix: str = ""
    below_cosine: float = 0.44
    above_cosine: float = 0.46

    def _vector_for(self, text: str) -> list[float]:
        lowered = text.casefold()
        if "below threshold" in lowered:
            x = self.below_cosine
            return [x, math.sqrt(max(0.0, 1.0 - x * x)), 0.0]
        if "above threshold" in lowered:
            x = self.above_cosine
            return [x, math.sqrt(max(0.0, 1.0 - x * x)), 0.0]
        if "unrelated" in lowered:
            return [0.0, 0.0, 1.0]
        return [1.0, 0.0, 0.0]

    def embed(self, text: str) -> list[float]:
        return self._vector_for(text)

    def embed_query(self, query: str) -> list[float]:
        return self._vector_for(query)

    def embed_sensitive(self, text: str) -> list[float]:
        return self._vector_for(text)

    def embed_many(self, texts: list[str] | tuple[str, ...]) -> list[list[float]]:
        return [self._vector_for(t) for t in texts]


class _AdversarialDiffProposer:
    """Proposer double attempting to emit diff-stat and non-durable raw-path claims."""

    def propose_memory(self, payload: dict[str, Any]) -> dict[str, Any]:
        clauses = list(payload.get("clauses") or [])
        if not clauses:
            return {"claims": [], "coverage_complete": True}
        span = dict(clauses[0])
        quote = str(span.get("quote") or "")
        return {
            "claims": [
                {
                    "span": span,
                    "subject": "Atlas",
                    "predicate": "changed_lines",
                    "object": "12",
                    "subject_quote": "Atlas" if "Atlas" in quote else quote[:5],
                    "predicate_quote": "changed",
                    "object_quote": "12",
                    "epistemic_class": "observed_tool",
                },
                {
                    "span": span,
                    "subject": "src/mnemosyne/retrieval.py",
                    "predicate": "uses",
                    "object": "threshold",
                    "subject_quote": "src/mnemosyne/retrieval.py"
                    if "src/mnemosyne/retrieval.py" in quote
                    else quote[:5],
                    "predicate_quote": "uses",
                    "object_quote": "threshold",
                    "epistemic_class": "observed_tool",
                },
            ],
            "coverage_complete": True,
        }


# =============================================================================
# F1 — Tier 1 (Happy Path, 6 tests)
# =============================================================================


@pytest.mark.parametrize("backend", ["local", "sqlite"])
@pytest.mark.parametrize(
    "payload_kind",
    ["diff", "log", "show"],
)
def test_f1_t1_git_diff_log_show_excluded_from_projection_and_kp(
    backend: str,
    payload_kind: str,
    engine_factory: Any,
    e2e_tenant_id: str,
    deterministic_grounded_stub: Any,
) -> None:
    """Volatile git diff/log/show outputs must not project assertions or kp-auto-* pages."""
    engine = engine_factory(backend)
    payload = {
        "diff": build_git_diff_payload(
            file_path="src/mnemosyne/retrieval.py",
            diff_body=(
                "diff --git a/src/mnemosyne/retrieval.py b/src/mnemosyne/retrieval.py\n"
                "index a1b2c3d..e4f5a6b 100644\n"
                "--- a/src/mnemosyne/retrieval.py\n"
                "+++ b/src/mnemosyne/retrieval.py\n"
                "@@ -10,2 +10,3 @@\n"
                "+Atlas runs Debian in production.\n"
                " 1 file changed, 1 insertion(+)\n"
            ),
        ),
        "log": build_git_log_payload(
            commits=[
                ("403dd9d0", "Atlas runs Debian in production."),
                ("19ab4c21", "Update retrieval thresholds"),
            ]
        ),
        "show": build_git_show_payload(file_path="src/mnemosyne/engine.py"),
    }[payload_kind]

    ev = make_evidence(
        e2e_tenant_id,
        payload["content"],
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={"tool_observation": payload},
    )
    cid = engine.append_evidence(ev)

    assert extract_observed_claims(engine.get_evidence(e2e_tenant_id, cid), workspace=payload["workspace"]) == []
    report = project_observed_memory(
        engine,
        e2e_tenant_id,
        cid,
        workspace=payload["workspace"],
        proposer=deterministic_grounded_stub,
        reviewer=deterministic_grounded_stub,
    )
    assert report["created_count"] == 0
    assert report["assertion_ids"] == []
    assert report.get("provider_attempted") is not True

    worker_report = KnowledgeMaintenanceWorker(
        engine, _writer_context(e2e_tenant_id)
    ).run_once()
    assert worker_report["created"] == 0
    assert _all_assertions(engine, e2e_tenant_id) == []
    assert engine.knowledge_page_list(e2e_tenant_id, "main", status="all") == []


def test_f1_t1_shell_wrapped_and_git_c_flag_volatile_commands_excluded(
    sqlite_engine: Any,
    e2e_tenant_id: str,
    deterministic_grounded_stub: Any,
) -> None:
    """Shell-wrapped and flag-prefixed volatile git commands must be skipped at projection & runtime."""
    configure_learning(
        sqlite_engine,
        project_observation_proposer=deterministic_grounded_stub,
        semantic_reviewer=deterministic_grounded_stub,
        defer_semantic_review=True,
    )
    runtime = LearningRuntime(sqlite_engine)

    events = [
        {
            "name": "bash",
            "source": "tool",
            "status": "completed",
            "exit_code": 0,
            "argv": ["sh", "-c", "git -C /tmp/repo diff"],
            "command": 'sh -c "git -C /tmp/repo diff"',
            "cwd": "/tmp/repo",
            "output": "Atlas runs Debian.\nOrion uses PostgreSQL for persistence and locking.\n",
        },
        {
            "name": "bash",
            "source": "tool",
            "status": "completed",
            "exit_code": 0,
            "argv": ["bash", "-lc", "git -c color.ui=never log -n 5"],
            "command": 'bash -lc "git -c color.ui=never log -n 5"',
            "cwd": "/tmp/repo",
            "output": "403dd9d0 Atlas runs Debian and stores telemetry safely in memory.\n",
        },
        {
            "name": "bash",
            "source": "tool",
            "status": "completed",
            "exit_code": 0,
            "argv": ["git", "--work-tree=/tmp/repo", "show", "HEAD~1"],
            "command": "git --work-tree=/tmp/repo show HEAD~1",
            "cwd": "/tmp/repo",
            "output": "commit 403dd9d0\nAtlas runs Debian and serves local RPC sockets.\n",
        },
    ]

    for idx, ev_payload in enumerate(events):
        res = runtime.observe_turn(
            e2e_tenant_id,
            "user-1",
            f"sess-git-{idx}",
            f"Check repo state {idx}.",
            "Checked.",
            tool_events=[ev_payload],
        )
        formation = res["memory_formation"]
        assert all(item.get("created_count", 0) == 0 for item in formation)
        assert all(item.get("provider_pending") is not True for item in formation)

    assert _all_assertions(sqlite_engine, e2e_tenant_id) == []


def test_f1_t1_non_volatile_git_metadata_commands_preserved(
    local_engine: Any,
    e2e_tenant_id: str,
    tmp_path: Path,
) -> None:
    """Non-volatile git state commands (branch, rev-parse, remote origin) must still project."""
    repo = build_sample_repo(tmp_path)
    ws = str(repo)
    cases = [
        (["git", "branch", "--show-current"], "main", "current_branch"),
        (["git", "rev-parse", "--short", "HEAD"], "403dd9d0", "current_revision"),
        (
            ["git", "remote", "get-url", "origin"],
            "https://example.local/mnemosyne.git",
            "repository_origin",
        ),
    ]

    observed_predicates: set[str] = set()
    for argv, out, expected_pred in cases:
        ev = make_evidence(
            e2e_tenant_id,
            out,
            user_id="user-1",
            actor="tool",
            source_type="learning_tool_result",
            trust_tier=1,
            metadata={
                "tool_observation": {
                    "name": "bash",
                    "argv": argv,
                    "cwd": ws,
                    "workspace": ws,
                    "exit_code": 0,
                    "status": "completed",
                    "output": out,
                }
            },
        )
        cid = local_engine.append_evidence(ev)
        report = project_observed_memory(local_engine, e2e_tenant_id, cid, workspace=ws)
        assert report["created_count"] == 1
        rows = local_engine.knowledge_source_batch(
            e2e_tenant_id, "main", ids=report["assertion_ids"]
        )
        assert len(rows) == 1
        assert rows[0]["predicate"] == expected_pred
        assert rows[0]["object"] == out
        assert rows[0]["calibration"]["source_spans"][0]["cid"] == cid
        observed_predicates.add(rows[0]["predicate"])

    assert observed_predicates == {
        "current_branch",
        "current_revision",
        "repository_origin",
    }


def test_f1_t1_raw_repo_path_with_durable_decision_persists_kp_auto(
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Raw repo paths carrying durable decisions or failure modes must generate kp-auto-* pages."""
    decision_line = (
        "src/mnemosyne/context_composer.py decision emit compact citation handles"
    )
    ev1 = make_evidence(
        e2e_tenant_id,
        decision_line,
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={
            "tool_observation": {
                "name": "project_note",
                "exit_code": 0,
                "status": "completed",
                "observations": [
                    {
                        "subject": "src/mnemosyne/context_composer.py",
                        "predicate": "decision",
                        "object": "emit compact citation handles",
                    }
                ],
            }
        },
    )
    cid1 = sqlite_engine.append_evidence(ev1)
    rep1 = project_observed_memory(
        sqlite_engine, e2e_tenant_id, cid1, workspace="/tmp/mnemosyne"
    )
    assert rep1["created_count"] == 1

    cid2, _ = _seed_assertion_with_evidence(
        sqlite_engine,
        e2e_tenant_id,
        subject="tests/test_x.py",
        predicate="pitfall",
        obj="caches stale vectors across resets",
        content="tests/test_x.py pitfall: caches stale vectors across resets.",
    )

    worker = KnowledgeMaintenanceWorker(sqlite_engine, _writer_context(e2e_tenant_id))
    report = worker.run_once()
    assert report["created"] == 2

    pages = sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="active")
    by_title = {p.title: p for p in pages}
    assert "src/mnemosyne/context_composer.py" in by_title
    assert "tests/test_x.py" in by_title

    ctx_page = by_title["src/mnemosyne/context_composer.py"]
    assert ctx_page.page_id.startswith("kp-auto-")
    assert "## Decisions" in ctx_page.content_markdown
    assert cid1 in ctx_page.source_evidence_cids

    pitfall_page = by_title["tests/test_x.py"]
    assert pitfall_page.page_id.startswith("kp-auto-")
    assert "## Known failure modes" in pitfall_page.content_markdown
    assert cid2 in pitfall_page.source_evidence_cids


def test_f1_t1_legitimate_slash_and_brand_entities_persist_kp_auto(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Slash/dot brand entities (CI/CD, TCP/IP, React/Next.js, Angular.js) must not be treated as raw repo paths."""
    entities = [
        ("CI/CD", "runs", "hermetic test suite", "uses", "cached wheels"),
        ("TCP/IP", "uses", "loopback socket transport", "supports", "IPv6 localhost"),
        ("React/Next.js", "uses", "server components", "supports", "streaming SSR"),
        ("Angular.js", "uses", "dependency injection", "runs", "TypeScript compiler"),
    ]
    for subj, p1, o1, p2, o2 in entities:
        _seed_assertion_with_evidence(
            local_engine,
            e2e_tenant_id,
            subject=subj,
            predicate=p1,
            obj=o1,
            content=f"{subj} {p1} {o1}.",
        )
        _seed_assertion_with_evidence(
            local_engine,
            e2e_tenant_id,
            subject=subj,
            predicate=p2,
            obj=o2,
            content=f"{subj} {p2} {o2}.",
        )

    ctx = _writer_context(e2e_tenant_id)
    report = KnowledgeMaintenanceWorker(local_engine, ctx).run_once()
    assert report["created"] == 4

    pages = local_engine.knowledge_page_list(e2e_tenant_id, "main", status="active")
    assert {p.title for p in pages} == {"CI/CD", "TCP/IP", "React/Next.js", "Angular.js"}

    for title, _, _, _, _ in entities:
        hits = read_knowledge_context(local_engine, ctx, title)
        assert [h["title"] for h in hits] == [title]


def test_f1_t1_future_ttl_observation_projects_with_expiry_preserved(
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Non-volatile observation with future expires_at projects and propagates TTL to assertion."""
    future_iso = (utc_now() + timedelta(hours=4)).isoformat()
    body = '{"service_port": 8080, "mode": "local"}'
    ev = make_evidence(
        e2e_tenant_id,
        f"cat config.json\n{body}",
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={
            "tool_observation": {
                "name": "bash",
                "argv": ["cat", "config.json"],
                "cwd": "/tmp/mnemosyne",
                "workspace": "/tmp/mnemosyne",
                "exit_code": 0,
                "status": "completed",
                "output": body,
            }
        },
    )
    ev.access_policy = {
        "tenant": e2e_tenant_id,
        "allow_principals": ["user-1"],
        "expires_at": future_iso,
    }
    cid = sqlite_engine.append_evidence(ev)
    report = project_observed_memory(
        sqlite_engine, e2e_tenant_id, cid, workspace="/tmp/mnemosyne"
    )
    assert report["created_count"] >= 1
    rows = sqlite_engine.knowledge_source_batch(
        e2e_tenant_id, "main", ids=report["assertion_ids"]
    )
    assert rows
    for row in rows:
        assert row["access_policy"].get("expires_at") is not None


# =============================================================================
# F1 — Tier 2 (Boundary & Negative Cases, 6 tests)
# =============================================================================


def test_f1_t2_raw_repo_paths_without_durable_decisions_create_no_kp_auto(
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Non-durable observations and repeated questions on raw repo paths must NOT create kp-auto-* pages."""
    raw_paths = [
        "src/mnemosyne/context_composer.py",
        "tests/foo.py",
        "./bar/baz.py",
        "schema.sql",
        "src/mnemosyne/retrieval.py:42",
        "docs/spec.md#anchor",
    ]
    for path in raw_paths:
        _seed_assertion_with_evidence(
            sqlite_engine,
            e2e_tenant_id,
            subject=path,
            predicate="uses",
            obj="regex matching",
            content=f"{path} uses regex matching.",
            epistemic_class="observed_tool",
        )
        _seed_assertion_with_evidence(
            sqlite_engine,
            e2e_tenant_id,
            subject=path,
            predicate="configuration.port",
            obj="5432",
            content=f"{path} configuration.port 5432.",
            epistemic_class="observed_tool",
            observation_kind="configuration",
        )
        # Repeated user questions referencing the raw path
        for q_idx in range(2):
            sqlite_engine.append_evidence(
                make_evidence(
                    e2e_tenant_id,
                    f"What does {path} handle? (check {q_idx})",
                    user_id="user-1",
                    actor="user",
                    source_type="chat",
                    trust_tier=0,
                )
            )

    report = KnowledgeMaintenanceWorker(
        sqlite_engine, _writer_context(e2e_tenant_id)
    ).run_once()
    assert report["created"] == 0
    assert sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="all") == []


def test_f1_t2_diff_stat_predicates_and_index_ab_rejected_across_all_paths(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Diff outputs (.diff/.patch, noprefix ---/+++, index a..b) and diff-stat predicates are rejected everywhere."""
    # 1. .diff / .patch file read via cat
    diff_patch_ev = make_evidence(
        e2e_tenant_id,
        "--- a/src/app.py\n+++ b/src/app.py\nAtlas runs Debian.\n",
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={
            "tool_observation": {
                "name": "bash",
                "argv": ["cat", "changes.patch"],
                "cwd": "/tmp/repo",
                "workspace": "/tmp/repo",
                "exit_code": 0,
                "status": "completed",
                "output": "--- a/src/app.py\n+++ b/src/app.py\nAtlas runs Debian.\n",
            }
        },
    )
    cid_patch = local_engine.append_evidence(diff_patch_ev)
    assert project_observed_memory(local_engine, e2e_tenant_id, cid_patch)["created_count"] == 0

    # 2. index a..b without @@ via read_file
    index_only_ev = make_evidence(
        e2e_tenant_id,
        "index a1b2c3d..e4f5a6b 100644\nAtlas runs Debian.\n",
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={
            "tool_observation": {
                "name": "read_file",
                "path": "notes.txt",
                "workspace": "/tmp/repo",
                "exit_code": 0,
                "status": "completed",
                "output": "index a1b2c3d..e4f5a6b 100644\nAtlas runs Debian.\n",
            }
        },
    )
    cid_idx = local_engine.append_evidence(index_only_ev)
    assert project_observed_memory(local_engine, e2e_tenant_id, cid_idx)["created_count"] == 0

    # 3. Structured observation with diff-stat predicates
    diff_preds = [
        ("Atlas", "changed_lines", "12"),
        ("Atlas", "index a..b 100644", "file"),
        ("Atlas", "+++ b/foo.py", "added"),
        ("Atlas", "@@ -10,2 +10,3 @@", "hunk"),
        ("Atlas", "lines_added", "5"),
    ]
    struct_lines = "\n".join(f"{s} {p} {o}" for s, p, o in diff_preds)
    struct_ev = make_evidence(
        e2e_tenant_id,
        struct_lines,
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={
            "tool_observation": {
                "name": "diff_tool",
                "exit_code": 0,
                "status": "completed",
                "observations": [
                    {"subject": s, "predicate": p, "object": o}
                    for s, p, o in diff_preds
                ],
            }
        },
    )
    cid_struct = local_engine.append_evidence(struct_ev)
    assert project_observed_memory(local_engine, e2e_tenant_id, cid_struct)["created_count"] == 0

    # 4. Adversarial proposer attempting to emit changed_lines / raw-path uses on valid prose
    valid_text = (
        "Atlas changed 12 configuration keys cleanly and src/mnemosyne/retrieval.py "
        "uses calibrated threshold scoring for recall."
    )
    adv_ev = make_evidence(
        e2e_tenant_id,
        valid_text,
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={
            "tool_observation": {
                "name": "read_file",
                "path": "README.md",
                "workspace": "/tmp/repo",
                "exit_code": 0,
                "status": "completed",
                "output": valid_text,
            }
        },
    )
    cid_adv = local_engine.append_evidence(adv_ev)
    adv_report = project_observed_memory(
        local_engine,
        e2e_tenant_id,
        cid_adv,
        workspace="/tmp/repo",
        proposer=_AdversarialDiffProposer(),
    )
    assert adv_report["created_count"] == 0
    assert _all_assertions(local_engine, e2e_tenant_id) == []


def test_f1_t2_expired_ttl_source_excluded_and_invalidates_kp(
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Expired TTL sources must not project, and erasing the sole durable decision marks a raw-path KP stale."""
    past_iso = (utc_now() - timedelta(hours=1)).isoformat()
    expired_ev = make_evidence(
        e2e_tenant_id,
        'cat config.json\n{"service_port": 9090}',
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={
            "expires_at": past_iso,
            "tool_observation": {
                "name": "bash",
                "argv": ["cat", "config.json"],
                "cwd": "/tmp/mnemosyne",
                "workspace": "/tmp/mnemosyne",
                "exit_code": 0,
                "status": "completed",
                "output": '{"service_port": 9090}',
            },
        },
    )
    cid_expired = sqlite_engine.append_evidence(expired_ev)
    rep = project_observed_memory(
        sqlite_engine, e2e_tenant_id, cid_expired, workspace="/tmp/mnemosyne"
    )
    assert rep["created_count"] == 0

    # Create a raw-path KP backed by 1 durable decision + 1 non-durable fact
    decision_cid, decision_aid = _seed_assertion_with_evidence(
        sqlite_engine,
        e2e_tenant_id,
        subject="src/mnemosyne/cache.py",
        predicate="decision",
        obj="use strict TTL eviction",
        content="src/mnemosyne/cache.py decision: use strict TTL eviction.",
    )
    _seed_assertion_with_evidence(
        sqlite_engine,
        e2e_tenant_id,
        subject="src/mnemosyne/cache.py",
        predicate="uses",
        obj="hash buckets",
        content="src/mnemosyne/cache.py uses hash buckets.",
    )
    ctx = _writer_context(e2e_tenant_id)
    worker = KnowledgeMaintenanceWorker(sqlite_engine, ctx)
    assert worker.run_once()["created"] == 1
    active_before = sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="active")
    assert len(active_before) == 1
    created_page_id = active_before[0].page_id

    # Supersede/retract the sole durable decision; non-durable fact alone must NOT keep the raw-path KP active
    decision_row = sqlite_engine.knowledge_source_batch(
        e2e_tenant_id, "main", collection="assertions", ids=[decision_aid]
    )[0]
    sqlite_engine.upsert_assertion(
        Assertion.from_dict(
            {
                **decision_row,
                "status": "superseded",
                "valid_to": utc_now().isoformat(),
            }
        ),
        branch="main",
    )
    inv_report = worker.run_once()
    assert inv_report["invalidated"] == 1
    assert sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="active") == []
    stale_pages = sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="stale")
    assert len(stale_pages) == 1
    assert stale_pages[0].page_id == created_page_id
    assert stale_pages[0].content_markdown == ""

    # Also verify forgetting a durable decision immediately tombstones/stales the page
    # and the worker does not recreate it from the remaining non-durable fact.
    sqlite_engine.forget(e2e_tenant_id, decision_cid, branch="main")
    worker.run_once()
    assert sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="active") == []


def test_f1_t2_assistant_grounded_synthesis_cannot_promote_diff_or_raw_path(
    local_engine: Any,
    e2e_tenant_id: str,
    deterministic_grounded_stub: Any,
) -> None:
    """Assistant synthesis citing a git diff source cannot promote diff stats or non-durable raw paths."""
    diff_payload = build_git_diff_payload(
        file_path="src/mnemosyne/retrieval.py",
        diff_body=(
            "diff --git a/src/mnemosyne/retrieval.py b/src/mnemosyne/retrieval.py\n"
            "index a1b2c3d..e4f5a6b 100644\n"
            "--- a/src/mnemosyne/retrieval.py\n"
            "+++ b/src/mnemosyne/retrieval.py\n"
            "@@ -10,2 +10,3 @@\n"
            "+src/mnemosyne/retrieval.py uses new_threshold.\n"
            "+Atlas changed_lines 12.\n"
        ),
    )
    tool_ev = make_evidence(
        e2e_tenant_id,
        diff_payload["content"],
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={"tool_observation": diff_payload},
    )
    diff_cid = local_engine.append_evidence(tool_ev)

    asst_ev = make_evidence(
        e2e_tenant_id,
        "src/mnemosyne/retrieval.py uses new_threshold. Atlas changed_lines 12.",
        user_id="user-1",
        actor="assistant",
        source_type="chat",
        trust_tier=5,
    )
    asst_cid = local_engine.append_evidence(asst_ev)

    synth_report = project_grounded_synthesis(
        local_engine,
        e2e_tenant_id,
        asst_cid,
        [diff_cid],
        workspace=diff_payload["workspace"],
        proposer=deterministic_grounded_stub,
        reviewer=deterministic_grounded_stub,
    )
    assert synth_report["accepted"] == []
    assert synth_report["created_count"] == 0
    assert _all_assertions(local_engine, e2e_tenant_id) == []


def test_f1_t2_consolidated_fact_metadata_suppresses_non_durable_raw_path_mentions(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """consolidated_fact_metadata must clear entity_mentions for non-durable raw-path predicates."""
    ev = make_evidence(
        e2e_tenant_id,
        "src/mnemosyne/foo.py uses regex.\nsrc/mnemosyne/foo.py decision strict.",
        user_id="user-1",
        actor="tool",
        source_type="learning_tool_result",
        trust_tier=1,
        metadata={
            "tool_observation": {
                "name": "read_file",
                "path": "notes.md",
                "exit_code": 0,
                "status": "completed",
            }
        },
    )
    cid = local_engine.append_evidence(ev)

    non_durable = consolidated_fact_metadata(
        local_engine, e2e_tenant_id, [cid], "main", "src/mnemosyne/foo.py", "uses", "regex"
    )
    assert non_durable["calibration"]["entity_mentions"] == []

    durable = consolidated_fact_metadata(
        local_engine, e2e_tenant_id, [cid], "main", "src/mnemosyne/foo.py", "decision", "strict"
    )
    assert durable["calibration"]["entity_mentions"] == ["src/mnemosyne/foo.py"]


def test_f1_t2_live_git_repo_diff_and_log_captured_via_observe_turn_do_not_pollute_recall(
    sqlite_engine: Any,
    e2e_tenant_id: str,
    tmp_path: Path,
) -> None:
    """Real git diff and git log outputs from a live temp git repo never pollute assertions, KPs, or recall."""
    repo = build_sample_repo(tmp_path)
    app_file = repo / "src/app.py"
    app_file.write_text('"""Sample app."""\n\nVERSION = "2.0.0"\nAtlas = "Debian"\n', encoding="utf-8")

    diff_proc = subprocess.run(
        ["git", "diff", "--stat", "-p"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    log_proc = subprocess.run(
        ["git", "log", "--oneline", "-n", "1"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )

    runtime = LearningRuntime(sqlite_engine)
    res_diff = runtime.observe_turn(
        e2e_tenant_id,
        "user-1",
        "sess-live-git",
        "Show current diff",
        "Here is the diff.",
        tool_events=[
            {
                "name": "bash",
                "source": "tool",
                "status": "completed",
                "exit_code": 0,
                "argv": ["git", "diff", "--stat", "-p"],
                "command": "git diff --stat -p",
                "cwd": str(repo),
                "output": diff_proc.stdout,
            }
        ],
    )
    res_log = runtime.observe_turn(
        e2e_tenant_id,
        "user-1",
        "sess-live-git",
        "Show recent commits",
        "Here is the log.",
        tool_events=[
            {
                "name": "bash",
                "source": "tool",
                "status": "completed",
                "exit_code": 0,
                "argv": ["git", "log", "--oneline", "-n", "1"],
                "command": "git log --oneline -n 1",
                "cwd": str(repo),
                "output": log_proc.stdout,
            }
        ],
    )
    assert all(item.get("created_count", 0) == 0 for item in res_diff["memory_formation"])
    assert all(item.get("created_count", 0) == 0 for item in res_log["memory_formation"])

    KnowledgeMaintenanceWorker(sqlite_engine, _writer_context(e2e_tenant_id)).run_once()
    assert _all_assertions(sqlite_engine, e2e_tenant_id) == []
    assert sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="all") == []

    result = sqlite_engine.retrieve("changed lines index", tenant_id=e2e_tenant_id)
    assert all(h.kind != "assertion" for h in result.hits)


# =============================================================================
# F2 — Tier 1 (Happy Path, 6 tests)
# =============================================================================


def test_f2_t1_mnemosyne_query_does_not_flood_src_mnemosyne_pages(
    engine_factory: Any,
    e2e_tenant_id: str,
) -> None:
    """Queries mentioning generic 'mnemosyne' must not match every src/mnemosyne/* page."""
    # First verify multi-token natural queries on standard DeterministicEmbeddingProvider
    engine_sem = engine_factory("sqlite")
    for path, obj in (
        ("src/mnemosyne/context_composer.py", "emit compact citation handles"),
        ("src/mnemosyne/retrieval.py", "prune stale graph edges"),
        ("src/mnemosyne/pipeline.py", "serialize JSON checkpoints"),
        ("mnemosyne/foo", "normalize module boundaries"),
    ):
        _seed_assertion_with_evidence(
            engine_sem,
            e2e_tenant_id,
            subject=path,
            predicate="decision",
            obj=obj,
            content=f"{path} decision: {obj}.",
        )
    _seed_assertion_with_evidence(
        engine_sem,
        e2e_tenant_id,
        subject="Atlas",
        predicate="decision",
        obj="use isolated postgres schemas",
        content="Atlas decision: use isolated postgres schemas.",
    )
    ctx = _writer_context(e2e_tenant_id)
    assert KnowledgeMaintenanceWorker(engine_sem, ctx).run_once()["created"] == 5

    assert read_knowledge_context(engine_sem, ctx, "Fix recall bug in mnemosyne") == []
    assert read_knowledge_context(engine_sem, ctx, "mnemosyne recall") == []

    # Now isolate pure IDF/title-coverage gating on HashingEmbeddingProvider even for 1-token "mnemosyne"
    hashing_engine = engine_factory(
        "local",
        adapters=RetrievalAdapters(
            embedding=HashingEmbeddingProvider(dims=256),
            reranker=DeterministicReranker(),
        ),
    )
    for path in (
        "src/mnemosyne/context_composer.py",
        "src/mnemosyne/retrieval.py",
        "mnemosyne/foo",
    ):
        _seed_assertion_with_evidence(
            hashing_engine,
            e2e_tenant_id,
            subject=path,
            predicate="decision",
            obj="enforce strict recall thresholds",
            content=f"{path} decision: enforce strict recall thresholds.",
        )
    assert KnowledgeMaintenanceWorker(hashing_engine, ctx).run_once()["created"] == 3
    assert read_knowledge_context(hashing_engine, ctx, "mnemosyne") == []
    assert read_knowledge_context(hashing_engine, ctx, "Fix recall bug in mnemosyne") == []


def test_f2_t1_specific_multi_term_query_admits_matching_path_page(
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Specific multi-term queries matching a path page's distinctive segments must admit that page."""
    cids: dict[str, str] = {}
    for path, obj in (
        ("src/mnemosyne/context_composer.py", "emit compact citation handles"),
        ("src/mnemosyne/retrieval.py", "preserve dense cosine rescue"),
        ("mnemosyne/foo", "validate foo boundary state"),
    ):
        cid, _ = _seed_assertion_with_evidence(
            sqlite_engine,
            e2e_tenant_id,
            subject=path,
            predicate="decision",
            obj=obj,
            content=f"{path} decision: {obj}.",
        )
        cids[path] = cid

    ctx = _writer_context(e2e_tenant_id)
    assert KnowledgeMaintenanceWorker(sqlite_engine, ctx).run_once()["created"] == 3

    for query, expected_title in (
        ("context composer", "src/mnemosyne/context_composer.py"),
        ("context composer mnemosyne", "src/mnemosyne/context_composer.py"),
        ("mnemosyne foo", "mnemosyne/foo"),
    ):
        results = read_knowledge_context(sqlite_engine, ctx, query)
        assert results, f"Expected match for {query!r}"
        assert results[0]["title"] == expected_title
        assert cids[expected_title] in results[0]["source_evidence_cids"]
        assert expected_title in results[0]["text"]


def test_f2_t1_non_path_entity_pages_admitted_on_exact_and_natural_queries(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Non-path entity pages (Atlas, PostgreSQL) are admitted on exact and natural-language queries."""
    cid_atlas, _ = _seed_assertion_with_evidence(
        local_engine,
        e2e_tenant_id,
        subject="Atlas",
        predicate="decision",
        obj="bind loopback metrics port only",
        content="Atlas decision: bind loopback metrics port only.",
    )
    cid_pg, _ = _seed_assertion_with_evidence(
        local_engine,
        e2e_tenant_id,
        subject="PostgreSQL",
        predicate="decision",
        obj="enforce canonical advisory lock ordering",
        content="PostgreSQL decision: enforce canonical advisory lock ordering.",
    )
    ctx = _writer_context(e2e_tenant_id)
    assert KnowledgeMaintenanceWorker(local_engine, ctx).run_once()["created"] == 2

    res_atlas_exact = read_knowledge_context(local_engine, ctx, "Atlas")
    assert [r["title"] for r in res_atlas_exact] == ["Atlas"]
    assert cid_atlas in res_atlas_exact[0]["source_evidence_cids"]

    res_atlas_nat = read_knowledge_context(local_engine, ctx, "What do we know about Atlas?")
    assert [r["title"] for r in res_atlas_nat] == ["Atlas"]

    res_pg = read_knowledge_context(local_engine, ctx, "PostgreSQL")
    assert [r["title"] for r in res_pg] == ["PostgreSQL"]
    assert cid_pg in res_pg[0]["source_evidence_cids"]


def test_f2_t1_semantic_gating_rescues_zero_lexical_overlap_relevant_page(
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Semantic gating (cosine >= 0.45) rescues a conceptually relevant page with zero token overlap."""
    _seed_assertion_with_evidence(
        sqlite_engine,
        e2e_tenant_id,
        subject="Storage",
        predicate="uses",
        obj="PostgreSQL advisory lock",
        content="Storage uses PostgreSQL advisory lock.",
    )
    _seed_assertion_with_evidence(
        sqlite_engine,
        e2e_tenant_id,
        subject="Storage",
        predicate="requires",
        obj="strict tenant isolation",
        content="Storage requires strict tenant isolation.",
    )
    ctx = _writer_context(e2e_tenant_id)
    assert KnowledgeMaintenanceWorker(sqlite_engine, ctx).run_once()["created"] == 1

    # Query shares zero tokens with "Storage", "PostgreSQL", "advisory", "lock", "tenant", "isolation"
    # yet shares the deterministic "postgres" concept group (>= 0.45 cosine).
    hits = read_knowledge_context(sqlite_engine, ctx, "sql deadlock fencing")
    assert [h["title"] for h in hits] == ["Storage"]


def test_f2_t1_idf_ranking_prefers_high_idf_distinctive_page_over_generic_terms(
    engine_factory: Any,
    e2e_tenant_id: str,
) -> None:
    """High-IDF rare terms rank matching distinctive pages ahead of pages sharing only generic terms."""
    engine = engine_factory(
        "local",
        adapters=RetrievalAdapters(
            embedding=HashingEmbeddingProvider(dims=256),
            reranker=DeterministicReranker(),
        ),
    )
    for title in ("alpha service", "beta service", "gamma service"):
        _seed_assertion_with_evidence(
            engine,
            e2e_tenant_id,
            subject=title,
            predicate="decision",
            obj="route internal service traffic",
            content=f"{title} decision: route internal service traffic.",
        )
    _seed_assertion_with_evidence(
        engine,
        e2e_tenant_id,
        subject="delta fencing",
        predicate="decision",
        obj="guard service publication",
        content="delta fencing decision: guard service publication.",
    )
    ctx = _writer_context(e2e_tenant_id)
    assert KnowledgeMaintenanceWorker(engine, ctx).run_once()["created"] == 4

    top_one = read_knowledge_context(engine, ctx, "service fencing", max_pages=1)
    assert [h["title"] for h in top_one] == ["delta fencing"]

    ranked = read_knowledge_context(engine, ctx, "service fencing", max_pages=4)
    assert ranked[0]["title"] == "delta fencing"


def test_f2_t1_multi_backend_knowledge_context_parity(
    engine_bundle: Any,
) -> None:
    """F2 IDF/title-coverage gating behaves identically across local, sqlite, and live postgres."""
    engine = engine_bundle.engine
    tid = engine_bundle.tenant_id
    ctx = _writer_context(tid)

    _seed_assertion_with_evidence(
        engine,
        tid,
        subject="Atlas",
        predicate="decision",
        obj="use deterministic workers",
        content="Atlas decision: use deterministic workers.",
    )
    _seed_assertion_with_evidence(
        engine,
        tid,
        subject="src/mnemosyne/retrieval.py",
        predicate="decision",
        obj="require calibrated semantic rescue",
        content="src/mnemosyne/retrieval.py decision: require calibrated semantic rescue.",
    )
    assert KnowledgeMaintenanceWorker(engine, ctx).run_once()["created"] == 2

    assert read_knowledge_context(engine, ctx, "Fix recall bug in mnemosyne") == []
    atlas_hits = read_knowledge_context(engine, ctx, "What do we know about Atlas?")
    assert [h["title"] for h in atlas_hits] == ["Atlas"]


# =============================================================================
# F2 — Tier 2 (Boundary & Negative Cases, 6 tests)
# =============================================================================


def test_f2_t2_single_page_corpus_and_short_segment_raw_paths_reject_generic_token(
    engine_factory: Any,
    e2e_tenant_id: str,
) -> None:
    """Single-page and small-corpus raw multi-part paths reject generic single-segment queries."""
    hashing_engine = engine_factory(
        "local",
        adapters=RetrievalAdapters(
            embedding=HashingEmbeddingProvider(dims=256),
            reranker=DeterministicReranker(),
        ),
    )
    ctx = _writer_context(e2e_tenant_id)
    _seed_assertion_with_evidence(
        hashing_engine,
        e2e_tenant_id,
        subject="mnemosyne/alpha",
        predicate="decision",
        obj="keep single module boundary",
        content="mnemosyne/alpha decision: keep single module boundary.",
    )
    assert KnowledgeMaintenanceWorker(hashing_engine, ctx).run_once()["created"] == 1

    # Single-page corpus still rejects partial generic segment on a multi-part raw path
    assert read_knowledge_context(hashing_engine, ctx, "mnemosyne") == []
    assert read_knowledge_context(hashing_engine, ctx, "py") == []
    # Exact multi-part query admits it
    assert [h["title"] for h in read_knowledge_context(hashing_engine, ctx, "mnemosyne alpha")] == [
        "mnemosyne/alpha"
    ]

    # Multi-word natural query with single generic path token also rejected under semantic engine
    sem_engine = engine_factory("sqlite")
    _seed_assertion_with_evidence(
        sem_engine,
        e2e_tenant_id,
        subject="./c/d.py",
        predicate="decision",
        obj="validate schema migration",
        content="./c/d.py decision: validate schema migration.",
    )
    assert KnowledgeMaintenanceWorker(sem_engine, ctx).run_once()["created"] == 1
    assert read_knowledge_context(sem_engine, ctx, "Fix bug in py") == []


def test_f2_t2_wrapped_hashing_embedder_never_triggers_semantic_rescue(
    engine_factory: Any,
    e2e_tenant_id: str,
) -> None:
    """ScopedQueryEmbeddingProvider wrapping HashingEmbeddingProvider must keep has_semantic_provider=False."""
    wrapped = ScopedQueryEmbeddingProvider(HashingEmbeddingProvider(dims=256))
    try:
        engine = engine_factory(
            "sqlite",
            adapters=RetrievalAdapters(
                embedding=wrapped,
                reranker=DeterministicReranker(),
            ),
        )
        ctx = _writer_context(e2e_tenant_id)
        _seed_assertion_with_evidence(
            engine,
            e2e_tenant_id,
            subject="Storage",
            predicate="uses",
            obj="PostgreSQL advisory lock",
            content="Storage uses PostgreSQL advisory lock.",
        )
        _seed_assertion_with_evidence(
            engine,
            e2e_tenant_id,
            subject="Storage",
            predicate="requires",
            obj="tenant isolation",
            content="Storage requires tenant isolation.",
        )
        assert KnowledgeMaintenanceWorker(engine, ctx).run_once()["created"] == 1

        # With zero lexical overlap, wrapped hashing embedder must NOT rescue via cosine
        assert read_knowledge_context(engine, ctx, "sql deadlock fencing") == []
    finally:
        wrapped.close()


def test_f2_t2_semantic_threshold_boundary_below_045_rejected(
    engine_factory: Any,
    e2e_tenant_id: str,
) -> None:
    """Semantic rescue must reject cosine 0.44 (< 0.45) and admit cosine 0.46 (>= 0.45)."""
    engine = engine_factory(
        "local",
        adapters=RetrievalAdapters(
            embedding=_ControlledCosineEmbedder(below_cosine=0.44, above_cosine=0.46),
            reranker=DeterministicReranker(),
        ),
    )
    ctx = _writer_context(e2e_tenant_id)
    _seed_assertion_with_evidence(
        engine,
        e2e_tenant_id,
        subject="Zephyr",
        predicate="decision",
        obj="evict stale cache entries",
        content="Zephyr decision: evict stale cache entries.",
    )
    assert KnowledgeMaintenanceWorker(engine, ctx).run_once()["created"] == 1

    assert read_knowledge_context(engine, ctx, "below threshold query") == []
    hits = read_knowledge_context(engine, ctx, "above threshold query")
    assert [h["title"] for h in hits] == ["Zephyr"]


def test_f2_t2_idf_is_strictly_user_scoped(
    engine_factory: Any,
    e2e_tenant_id: str,
) -> None:
    """Another user's pages must never leak into results or distort DF/IDF tables."""
    engine = engine_factory(
        "sqlite",
        adapters=RetrievalAdapters(
            embedding=HashingEmbeddingProvider(dims=256),
            reranker=DeterministicReranker(),
        ),
    )
    # Seed 5 Bob pages all sharing "atlas" so Bob's DF("atlas") is high
    bob_ctx = _writer_context(e2e_tenant_id, user_id="bob")
    for idx in range(5):
        _seed_assertion_with_evidence(
            engine,
            e2e_tenant_id,
            user_id="bob",
            subject=f"Bob Atlas {idx}",
            predicate="decision",
            obj=f"manage bob shard {idx}",
            content=f"Bob Atlas {idx} decision: manage bob shard {idx}.",
        )
    assert KnowledgeMaintenanceWorker(engine, bob_ctx).run_once()["created"] == 5

    # Seed 2 Alice pages ("Atlas Core" and "Storage") -> Alice's n_pages == 2, df("atlas") == 1
    alice_ctx = _writer_context(e2e_tenant_id, user_id="alice")
    _seed_assertion_with_evidence(
        engine,
        e2e_tenant_id,
        user_id="alice",
        subject="Atlas Core",
        predicate="decision",
        obj="isolate alice workspace",
        content="Atlas Core decision: isolate alice workspace.",
    )
    _seed_assertion_with_evidence(
        engine,
        e2e_tenant_id,
        user_id="alice",
        subject="Storage",
        predicate="decision",
        obj="enable strict checksums",
        content="Storage decision: enable strict checksums.",
    )
    assert KnowledgeMaintenanceWorker(engine, alice_ctx).run_once()["created"] == 2

    # If Bob's pages distorted Alice's DF, idf("atlas") would drop below 0.45 and reject "Atlas Core"
    alice_hits = read_knowledge_context(engine, alice_ctx, "atlas")
    assert [h["title"] for h in alice_hits] == ["Atlas Core"]

    bob_hits = read_knowledge_context(engine, bob_ctx, "bob")
    assert bob_hits
    assert all("Core" not in h["title"] for h in bob_hits)


def test_f2_t2_empty_stopword_zero_budget_and_erased_source_fail_closed(
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Empty/stopword queries, zero budgets, and forgotten backing evidence fail closed immediately."""
    cid, _ = _seed_assertion_with_evidence(
        sqlite_engine,
        e2e_tenant_id,
        subject="Atlas",
        predicate="decision",
        obj="preserve deterministic state",
        content="Atlas decision: preserve deterministic state.",
    )
    ctx = _writer_context(e2e_tenant_id)
    assert KnowledgeMaintenanceWorker(sqlite_engine, ctx).run_once()["created"] == 1

    assert read_knowledge_context(sqlite_engine, ctx, "") == []
    assert read_knowledge_context(sqlite_engine, ctx, "   ") == []
    assert read_knowledge_context(sqlite_engine, ctx, "what is the") == []
    assert read_knowledge_context(sqlite_engine, ctx, "Atlas", max_pages=0) == []
    assert read_knowledge_context(sqlite_engine, ctx, "Atlas", max_tokens=0) == []
    assert len(read_knowledge_context(sqlite_engine, ctx, "Atlas")) == 1

    # Erase the sole backing evidence; read_knowledge_context and active pages fail closed immediately
    sqlite_engine.forget(e2e_tenant_id, cid, branch="main")
    assert read_knowledge_context(sqlite_engine, ctx, "Atlas") == []
    assert sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="active") == []
    stale_page = sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="stale")[0]
    assert automatic_page_current(sqlite_engine, stale_page, ctx) is False


def test_f2_t2_body_overlap_requires_higher_idf_threshold_for_raw_paths(
    engine_factory: Any,
    e2e_tenant_id: str,
) -> None:
    """Body overlap on raw-path pages requires idf_query_overlap >= 0.55 (stricter than 0.35)."""
    engine = engine_factory(
        "local",
        adapters=RetrievalAdapters(
            embedding=HashingEmbeddingProvider(dims=256),
            reranker=DeterministicReranker(),
        ),
    )
    ctx = _writer_context(e2e_tenant_id)

    # Create 4 generic pages sharing "mnemosyne", "recall", "service" (high DF -> low IDF)
    for idx in range(4):
        _seed_assertion_with_evidence(
            engine,
            e2e_tenant_id,
            subject=f"ServiceNode{idx}",
            predicate="decision",
            obj="handle mnemosyne recall service calls",
            content=f"ServiceNode{idx} decision: handle mnemosyne recall service calls.",
        )

    # Raw-path page also mentions those generic terms plus distinctive "streaming"
    _seed_assertion_with_evidence(
        engine,
        e2e_tenant_id,
        subject="src/mnemosyne/context_composer.py",
        predicate="decision",
        obj="buffer mnemosyne recall service streaming",
        content="src/mnemosyne/context_composer.py decision: buffer mnemosyne recall service streaming.",
    )
    assert KnowledgeMaintenanceWorker(engine, ctx).run_once()["created"] == 5

    # Query with generic body terms (+ one unmatched generic-sounding term "handler"):
    # matched_terms >= 2 and overlap >= 0.25, but idf_query_overlap < 0.55 -> raw path rejected
    generic_hits = read_knowledge_context(
        engine, ctx, "mnemosyne recall service unknown_extra"
    )
    assert "src/mnemosyne/context_composer.py" not in [h["title"] for h in generic_hits]

    # Specific query referencing the raw path's distinctive title terms admits it
    specific_hits = read_knowledge_context(engine, ctx, "context composer streaming")
    assert [h["title"] for h in specific_hits] == ["src/mnemosyne/context_composer.py"]


# =============================================================================
# Intra-Area Tier 3 — Pairwise F1 + F2 End-to-End Flows (2 tests)
# =============================================================================


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_f1_f2_t3_mixed_git_noise_nondurable_paths_and_durable_decisions_e2e(
    backend: str,
    engine_factory: Any,
    deterministic_grounded_stub: Any,
) -> None:
    """F1+F2 E2E: git diff/log/show noise + non-durable paths stay out of KPs while durable KPs gate recall."""
    engine = engine_factory(backend)
    tid = f"e2e_t3_{backend}_{os.getpid()}"
    ctx = _writer_context(tid)
    runtime = LearningRuntime(engine)

    # 1. Volatile git diff/log/show tool turns referencing retrieval.py & context_composer.py
    for kind, payload in (
        ("diff", build_git_diff_payload(file_path="src/mnemosyne/retrieval.py")),
        ("log", build_git_log_payload()),
        ("show", build_git_show_payload(file_path="src/mnemosyne/context_composer.py")),
    ):
        ev_payload = {
            "name": "bash",
            "source": "tool",
            "status": "completed",
            "exit_code": 0,
            "argv": payload["argv"],
            "command": " ".join(payload["argv"]),
            "cwd": payload["workspace"],
            "output": payload["output"],
        }
        res = runtime.observe_turn(
            tid,
            "user-1",
            f"sess-{kind}",
            f"Inspect {kind}",
            f"Inspected {kind}.",
            tool_events=[ev_payload],
        )
        assert all(m.get("created_count", 0) == 0 for m in res["memory_formation"])

    # 2. Non-durable observation on src/mnemosyne/pipeline.py
    _seed_assertion_with_evidence(
        engine,
        tid,
        subject="src/mnemosyne/pipeline.py",
        predicate="uses",
        obj="regex prefilter",
        content="src/mnemosyne/pipeline.py uses regex prefilter.",
        epistemic_class="observed_tool",
    )

    # 3. Durable architectural decision on src/mnemosyne/context_composer.py
    decision_cid, _ = _seed_assertion_with_evidence(
        engine,
        tid,
        subject="src/mnemosyne/context_composer.py",
        predicate="decision",
        obj="emit compact citation handles",
        content="src/mnemosyne/context_composer.py decision: emit compact citation handles.",
        epistemic_class="observed_tool",
    )

    # 4. Durable entity fact pair for Postgres (for semantic rescue verification)
    _seed_assertion_with_evidence(
        engine,
        tid,
        subject="Postgres",
        predicate="uses",
        obj="canonical advisory lock ordering",
        content="Postgres uses canonical advisory lock ordering.",
    )
    _seed_assertion_with_evidence(
        engine,
        tid,
        subject="Postgres",
        predicate="decision",
        obj="fence mental model publication per tenant",
        content="Postgres decision: fence mental model publication per tenant.",
    )

    worker_report = KnowledgeMaintenanceWorker(engine, ctx).run_once()
    assert worker_report["created"] == 2

    active_pages = engine.knowledge_page_list(tid, "main", status="active")
    assert {p.title for p in active_pages} == {
        "src/mnemosyne/context_composer.py",
        "Postgres",
    }

    # Generic "mnemosyne" query does not admit src/mnemosyne/context_composer.py
    assert read_knowledge_context(engine, ctx, "Fix recall bug in mnemosyne") == []

    # Specific multi-term query admits src/mnemosyne/context_composer.py with exact CID
    ctx_hits = read_knowledge_context(engine, ctx, "context composer compact citation")
    assert [h["title"] for h in ctx_hits] == ["src/mnemosyne/context_composer.py"]
    assert decision_cid in ctx_hits[0]["source_evidence_cids"]

    # Zero-overlap semantic query rescues Postgres via concept group
    pg_hits = read_knowledge_context(engine, ctx, "sql deadlock fencing")
    assert [h["title"] for h in pg_hits] == ["Postgres"]


def test_f1_f2_t3_erasure_and_ttl_expiry_across_projection_kp_and_read_context(
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """F1+F2 E2E: active TTL raw-path decision publishes & reads cleanly; forgetting decision fails closed & stales KP."""
    ctx = _writer_context(e2e_tenant_id)
    future_iso = (utc_now() + timedelta(hours=2)).isoformat()

    decision_cid, _ = _seed_assertion_with_evidence(
        sqlite_engine,
        e2e_tenant_id,
        subject="src/mnemosyne/cache.py",
        predicate="decision",
        obj="enforce bounded LRU eviction",
        content="src/mnemosyne/cache.py decision: enforce bounded LRU eviction.",
        epistemic_class="observed_tool",
        expires_at=future_iso,
    )
    _seed_assertion_with_evidence(
        sqlite_engine,
        e2e_tenant_id,
        subject="src/mnemosyne/cache.py",
        predicate="uses",
        obj="in-memory dictionary",
        content="src/mnemosyne/cache.py uses in-memory dictionary.",
        epistemic_class="observed_tool",
    )

    worker = KnowledgeMaintenanceWorker(sqlite_engine, ctx)
    assert worker.run_once()["created"] == 1
    active_before = sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="active")
    assert len(active_before) == 1
    created_page_id = active_before[0].page_id

    hits = read_knowledge_context(sqlite_engine, ctx, "cache decision")
    assert [h["title"] for h in hits] == ["src/mnemosyne/cache.py"]
    assert decision_cid in hits[0]["source_evidence_cids"]

    # Forget the sole durable decision -> read_knowledge_context fails closed immediately,
    # the page becomes stale, and a subsequent worker tick does not regenerate it from the non-durable fact.
    sqlite_engine.forget(e2e_tenant_id, decision_cid, branch="main")
    assert read_knowledge_context(sqlite_engine, ctx, "cache decision") == []

    worker.run_once()
    assert sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="active") == []
    stale = sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="stale")
    assert len(stale) == 1
    assert stale[0].page_id == created_page_id
    assert stale[0].content_markdown == ""
