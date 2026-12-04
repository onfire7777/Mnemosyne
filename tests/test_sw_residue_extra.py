"""residue-cleanup categories for derived rows today's extraction rules would not write, and backfill paging."""

from __future__ import annotations

import json

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, Relation
from mnemosyne.residue import residue_cleanup
from mnemosyne.sqlite_engine import SqliteEngine

POLICY = {"tenant": "t", "allow_principals": ["alice"]}


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "memory")
    yield store
    store.close()


def _claim(engine, subject, predicate, obj, cid, **calibration):
    assertion = Assertion("t", subject, predicate, obj, user_id="alice", source_evidence_cids=[cid],
                          access_policy=POLICY, scope=calibration.pop("scope", {}), calibration=calibration)
    engine.upsert_assertion(assertion)
    return assertion.id


def _statuses(engine):
    return {row["id"]: row for row in engine.export_tenant("t")["assertions"]}


def test_untracked_config_leaves_are_superseded_and_tracked_ones_stay(engine):
    text = json.dumps({"name": "atlas", "files": [{"glob": "src"}], "deps": {f"d{i}": "1" for i in range(17)}})
    event = {"name": "exec_command", "source": "tool", "command": "cat package.json", "cwd": "/work/Atlas",
             "exit_code": 0, "status": "completed", "output": text}
    cid = engine.append_evidence(Evidence("t", "alice", "tool", "learning_tool_result", text, trust_tier=3,
                                          metadata={"tool_observation": event}, access_policy=POLICY))
    scope = {"workspace": "/work/Atlas", "file": "package.json", "epistemic_class": "observed_tool"}
    config = {"projection_kind": "project_observation", "observation_kind": "configuration", "scope": scope}
    tracked = _claim(engine, "Atlas", "configuration.name", "atlas", cid, **config)
    listed = _claim(engine, "Atlas", "configuration.files.0.glob", "src", cid, **config)
    wide = _claim(engine, "Atlas", "configuration.deps.d3", "1", cid, **config)

    dry = residue_cleanup(engine)
    assert dry["counts"]["untracked_config_leaves"] == 2
    assert set(dry["samples"]["untracked_config_leaves"]) == {listed, wide}
    assert _statuses(engine)[listed]["status"] == "active"  # the scan changes nothing

    report = residue_cleanup(engine, apply=True, skip_compaction=True)
    assert report["ok"] and report["after"]["untracked_config_leaves"] == 0
    rows = _statuses(engine)
    assert rows[tracked]["status"] == "active"
    for withdrawn in (listed, wide):  # superseded with its custody, never deleted
        assert rows[withdrawn]["status"] == "superseded" and rows[withdrawn]["valid_to"]
        assert rows[withdrawn]["source_evidence_cids"] == [cid]
    edges = {row["predicate"]: row for row in engine.export_tenant("t")["relations"]}
    assert edges["configuration.files.0.glob"]["valid_to"]


def _observation(engine, observation_id, subject, topic, content, cid):
    from mnemosyne.observations import Observation

    engine.observation_upsert("t", Observation(tenant_id="t", observation_id=observation_id, user_id="alice",
                                               subject=subject, topic=topic, content=content,
                                               source_evidence_cids=[cid], access_policy=POLICY), "main")


def _user_turn(engine, content):
    return engine.append_evidence(Evidence("t", "alice", "user", "chat", content, trust_tier=1, access_policy=POLICY))


def test_pronoun_observations_are_retracted_and_named_or_agent_written_ones_stay(engine):
    cid = _user_turn(engine, "That's what I meant. Redis is the cache.")
    _observation(engine, "obs-that", "that", "what", "That what I", cid)  # what the old synthesizer stored
    _observation(engine, "obs-redis", "redis", "is", "Redis is the cache", cid)
    _observation(engine, "obs-agent", "i", "editor", "Prefers Vim for quick edits.", cid)  # not synthesizer text

    dry = residue_cleanup(engine)
    assert dry["counts"]["pronoun_observations"] == 1 and dry["samples"]["pronoun_observations"] == ["obs-that"]
    assert engine.observation_get("t", "obs-that").status == "active"

    report = residue_cleanup(engine, apply=True, skip_compaction=True)
    assert report["ok"] and report["after"]["pronoun_observations"] == 0
    assert engine.observation_get("t", "obs-that").status == "retracted"
    assert engine.observation_get("t", "obs-that").source_evidence_cids == [cid]
    assert {engine.observation_get("t", key).status for key in ("obs-redis", "obs-agent")} == {"active"}


def test_stale_extractions_withdraw_what_the_regex_extractor_no_longer_reads(engine):
    code = engine.append_evidence(Evidence("t", "alice", "tool", "learning_tool_result", "assert response is not None",
                                           trust_tier=3, access_policy=POLICY))
    prose = _user_turn(engine, "Redis is the cache. Alice has been employed by Acme since 2020. "
                               "Redis requires port 6379.")
    request = _user_turn(engine, "make sure the tests are green")
    consolidated = {"projection_kind": "consolidated_fact"}
    stale = _claim(engine, "assert response", "is", "not None", code, **consolidated)
    engine.add_relation(Relation("t", "assert response", "is", "not None", source_evidence_cids=[code],
                                 access_policy=POLICY))
    kept = {_claim(engine, "Redis", "is", "the cache", prose, **consolidated),
            # a model extractor's paraphrase, and a literal span the regex patterns never read: not re-judged
            _claim(engine, "Alice", "works_at", "Acme", prose, **consolidated),
            _claim(engine, "Redis", "requires", "port 6379", prose, **consolidated),
            # a model extractor's spelling of a sentence the regex still reads: case and punctuation are not staleness
            _claim(engine, "postgres", "is", "the primary store.",
                   _user_turn(engine, "Postgres is the primary store."), **consolidated)}
    _observation(engine, "obs-request", "make-sure-the-tests", "are", "make sure the tests are green", request)
    _observation(engine, "obs-redis", "redis", "is", "Redis is the cache", prose)

    dry = residue_cleanup(engine)
    assert dry["counts"]["stale_extractions"] == 2
    assert set(dry["samples"]["stale_extractions"]) == {stale, "obs-request"}

    report = residue_cleanup(engine, apply=True, skip_compaction=True)
    assert report["ok"] and report["after"]["stale_extractions"] == 0
    rows = _statuses(engine)
    assert rows[stale]["status"] == "superseded" and rows[stale]["valid_to"] and rows[stale]["source_evidence_cids"] == [code]
    assert {rows[key]["status"] for key in kept} == {"active"}
    assert engine.observation_get("t", "obs-request").status == "retracted"
    assert engine.observation_get("t", "obs-redis").status == "active"
    edges = engine.export_tenant("t")["relations"]  # the fact's own edge closed with it, no second edge
    assert [row["valid_to"] is not None for row in edges if row["source"] == "assert response"] == [True]


def test_backfill_pages_evidence_in_time_order_without_a_tenant_export(engine, monkeypatch):
    import importlib.util
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from types import SimpleNamespace

    path = Path(__file__).parents[1] / "integrations" / "codex" / "backfill.py"
    spec = importlib.util.spec_from_file_location("residue_extra_backfill", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    cids = [engine.append_evidence(Evidence("t", user, "user", "chat", text, trust_tier=1, access_policy=POLICY,
                                            created_at=start + timedelta(hours=hour)))
            for user, text, hour in [("alice", "I live in Paris.", 2), ("bob", "I live in Rome.", 0),
                                     ("alice", "I work at Acme.", 1), ("alice", "My dog is Rex.", 3)]]
    monkeypatch.setattr(engine, "export_tenant", lambda *a, **k: pytest.fail("backfill read the whole tenant"))
    # Selection only: the per-source preview is memory_formation's and reads its own context.
    empty = {"reason": "previewed", "assertions": [], "relations": [], "intentions": [], "unresolved": [],
             "obsolete_assertion_ids": [], "obsolete_relation_ids": []}
    monkeypatch.setattr(module, "preview_direct_user_memory", lambda *a, **k: empty)
    seen, cursor = [], None
    for expect_more in (True, True, False):
        report = module.run_backfill(SimpleNamespace(engine=engine), "t", "alice", cursor=cursor, limit=1)
        assert report["has_more"] is expect_more and report["processed"] == 1
        seen.append(report["sources"][0]["source_cid"])
        cursor = report["next_cursor"]
    assert seen == [cids[2], cids[0], cids[3]]  # created_at order, bob's row never offered
    assert module.run_backfill(SimpleNamespace(engine=engine), "t", "alice", cursor=cursor)["processed"] == 0
