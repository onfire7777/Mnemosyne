"""SQLite consolidation verifies the exact case snapshot before publishing a fact."""

import pytest

from mnemosyne.consolidation import ConsolidationJob, ConsolidationWorker
from mnemosyne.gate import RegressionCase
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_evidence


def _proposal(engine, person="Saffronleaf", expiry=None):
    text = f"{person} lives in Baywood Emerald Garden near Violet Lake."
    cid = seed_evidence(engine, "t", "u", text, trust_tier=1)
    other = seed_evidence(engine, "t", "u", f"A survey confirms {person} is a resident of Baywood.", trust_tier=1,
                          metadata={"expires_at": expiry} if expiry else {})
    return ConsolidationJob("t", person, f"Where does {person} live?",
                            person, "lives_in", "Baywood", [cid, other], user_id="u", trust_tier=1)


def _cases(expected="Baywood"):
    return [RegressionCase("home", "place", "Saffronleaf lives in Baywood",
                           expected, tier="core", protected=True)]


@pytest.mark.parametrize("accept", [True, False])
def test_fact_trial_is_private_and_leaves_evidence_untouched(tmp_path, monkeypatch, accept):
    seen = []
    retrieve = SqliteEngine.retrieve
    with SqliteEngine(tmp_path) as engine, SqliteEngine(tmp_path) as peer:
        job = _proposal(engine)
        worker = ConsolidationWorker(engine, _cases() if accept else _cases("unrelated"))

        def observe(trial, query, **kwargs):
            branch = kwargs["branch"]
            assert peer.list_branches("t") == ["main"]
            assert trial.get_evidence("t", job.source_evidence_cids[0], branch).branch == branch
            result = retrieve(trial, query, **kwargs)
            seen.append((kwargs["filt"]["principal"], kwargs["record_access"], len(result.hits)))
            return result

        monkeypatch.setattr(SqliteEngine, "retrieve", observe)
        result = worker.run_job(job)
        assert len(seen) == 1 and seen[0][:2] == ("u", False) and seen[0][2] > 0
        assert result.promoted is accept
        assert result.protected_regressions == ([] if accept else ["home"])
        assert engine.list_branches("t") == ["main"]
        c = engine._connect("t")
        assert c.execute("SELECT count(*) FROM assertions").fetchone()[0] == int(accept)
        assert c.execute("SELECT count(*) FROM relations").fetchone()[0] == int(accept)
        assert c.execute("SELECT count(*) FROM evidence").fetchone()[0] == 2
        ops = [r[0] for r in c.execute("SELECT json_extract(record, '$.op') FROM audit_log ORDER BY seq")]
        assert ops.count("branch") == ops.count("discard") == 1
        assert ops.count("merge") == int(accept)


@pytest.mark.parametrize("change", ["append", "erase", "opt_out", "reject"])
def test_private_fact_trials_share_only_current_index_work(tmp_path, monkeypatch, change):
    from mnemosyne import text
    from mnemosyne.passages import passage_sidecar_files

    # Keep enough rows to cross the minimum size for the native hash index.
    hashed = []
    original = text.hashing_index_rows

    def track(rows, dims):
        hashed.append(len(rows))
        return original(rows, dims)

    monkeypatch.setattr(text, "hashing_index_rows", track)

    retrieve = SqliteEngine.retrieve
    checked = []
    promote = change != "reject"
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")

    def observe(trial, query, **kwargs):
        scope = dict(kwargs["filt"], branch=kwargs["branch"], tenant_id="t", query_mode="passages")
        hits = trial.lexical_search("Emerald Garden", 3, scope)
        assert any("Saffronleaf" in h.text and h.branch == kwargs["branch"] for h in hits)
        ordinary = {k: v for k, v in scope.items() if k != "query_mode"}
        assert trial.lexical_search("Emerald Garden", 3, ordinary)
        for filt in (scope, ordinary):
            found = trial.lexical_search("Cinnabar", 10, filt)
            assert any(h.id == marker for h in found) == (change != "erase" or not checked)
        hits = trial.vector_search("Cinnabar travels north", 8, ordinary)
        assert any(h.id == marker for h in hits) == (change in {"append", "reject"} or not checked)
        assert all(h.branch == kwargs["branch"] for h in hits)
        oracle = trial._scan_oracle(ordinary)
        if hasattr(text.NATIVE, "NativeHashingIndex"):
            templates = oracle._candidate_templates(ordinary)
            query_vec = trial.adapters.embedding.embed("Baywood Emerald Saffronleaf Poppyseed")
            fresh = text.NATIVE.NativeHashingIndex(original(templates, len(query_vec)), len(query_vec))
            for limit in (1, 20):
                expected = fresh.top_k(query_vec, limit)
                actual = trial.vector_search("Baywood Emerald Saffronleaf Poppyseed", limit, ordinary)
                assert [(h.id, h.score.hex()) for h in actual] == [
                    (templates[i].id, score.hex()) for i, score in expected
                ]
        lexical = oracle._bm25_stats_cache
        checked.append((trial._passage_bm25_index, lexical, kwargs["branch"]))
        return retrieve(trial, query, **kwargs)

    monkeypatch.setattr(SqliteEngine, "retrieve", observe)
    with SqliteEngine(tmp_path) as engine, SqliteEngine(tmp_path) as peer:
        if hasattr(text.NATIVE, "NativeHashingIndex"):
            for i in range(128):
                seed_evidence(engine, "t", "u", f"Beijing 北京 train platform {i}", trust_tier=1)
        marker = seed_evidence(engine, "t", "u", "Cinnabar travels north.", trust_tier=1)
        worker = ConsolidationWorker(engine, _cases() if promote else _cases("unrelated"))
        jobs = [_proposal(engine, name) for name in ("Saffronleaf", "Poppyseed", "Peppercorn")]
        run_job = worker.run_job

        def run(*args, **kwargs):
            result = run_job(*args, **kwargs)
            if len(checked) == 1:
                if change == "erase":
                    assert peer.forget("t", marker)["erased"]
                elif change == "opt_out":
                    with peer._connect("t") as conn:
                        conn.execute("UPDATE evidence SET access_policy=? WHERE cid=?", ('{"embed_ok":false}', marker))
            return result

        monkeypatch.setattr(worker, "run_job", run)
        results, _ = worker.run_jobs(jobs[:2])
        assert len(results) == 2 and all(r.promoted == promote for r in results)
        assert worker.run_job(jobs[2]).promoted == promote
        first, second, separate = checked
        assert first[2] != second[2] and engine.list_branches("t") == ["main"]
        for i in (0, 1):
            assert (first[i] is second[i]) == (change != "erase")
            assert second[i] is not separate[i]
        if hasattr(text.NATIVE, "NativeHashingIndex"):
            assert sum(n >= 128 for n in hashed) == (2 if change in {"append", "reject"} else 3), hashed
        assert not passage_sidecar_files(engine)


def test_concurrent_write_rechecks_before_promotion(tmp_path, monkeypatch):
    retrieve = SqliteEngine.retrieve
    observed = []
    with SqliteEngine(tmp_path) as engine, SqliteEngine(tmp_path) as peer:
        job = _proposal(engine)
        peer._connect("t").execute("PRAGMA busy_timeout=0")

        def concurrent(trial, query, **kwargs):
            result = retrieve(trial, query, **kwargs)
            observed.append(len(result.hits))
            if len(observed) == 1:
                seed_evidence(peer, "t", "u", "Another client wrote during the protected test.")
            return result

        monkeypatch.setattr(SqliteEngine, "retrieve", concurrent)
        result = ConsolidationWorker(engine, _cases()).run_job(job)
        assert result.promoted and len(observed) == 2
        c = engine._connect("t")
        assert c.execute("SELECT count(*) FROM evidence").fetchone()[0] == 3
        assert c.execute("SELECT count(*) FROM assertions").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM audit_log WHERE json_extract(record, '$.op')='branch'").fetchone()[0] == 1


def test_erased_corroborator_cannot_promote_a_stale_trial(tmp_path, monkeypatch):
    retrieve = SqliteEngine.retrieve
    erased = []
    with SqliteEngine(tmp_path) as engine, SqliteEngine(tmp_path) as peer:
        job = _proposal(engine)

        def concurrent(trial, query, **kwargs):
            result = retrieve(trial, query, **kwargs)
            if not erased:
                erased.append(peer.forget("t", job.source_evidence_cids[1])["erased"])
            return result

        monkeypatch.setattr(SqliteEngine, "retrieve", concurrent)
        result = ConsolidationWorker(engine, _cases()).run_job(job)
        assert erased == [True] and not result.promoted
        assert not engine._connect("t").execute("SELECT 1 FROM assertions").fetchone()
        assert peer.list_branches("t") == ["main"]


def test_confirmation_expiring_during_case_blocks_promotion(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    now = datetime(2035, 1, 1, tzinfo=UTC)
    until = now + timedelta(minutes=1)
    retrieve = SqliteEngine.retrieve

    def cross_deadline(trial, query, **kwargs):
        nonlocal now
        result = retrieve(trial, query, **kwargs)
        now = until
        return result

    with SqliteEngine(tmp_path) as engine:
        job = _proposal(engine, expiry=until.isoformat())
        worker = ConsolidationWorker(engine, _cases(), clock=lambda: now)
        monkeypatch.setattr(SqliteEngine, "retrieve", cross_deadline)
        result = worker.run_job(job)
        assert now == until and not result.promoted
        assert any("corroboration" in case for case in result.failed_cases)
        assert engine.list_branches("t") == ["main"]
        assert not engine._connect("t").execute("SELECT 1 FROM assertions").fetchone()


def test_invalid_hidden_embedding_cannot_bypass_branch_validation(tmp_path):
    with SqliteEngine(tmp_path) as engine:
        job = _proposal(engine)
        extra = seed_evidence(engine, "t", "other", "Hidden", source_type="learning_tool_result")
        conn = engine._connect("t")
        with conn:
            conn.execute("UPDATE evidence SET embedding=? WHERE cid=?", (b"truncated", extra))
        with pytest.raises(ValueError):
            ConsolidationWorker(engine, _cases()).run_job(job)
        assert engine.list_branches("t") == ["main"]
        assert not conn.execute("SELECT 1 FROM assertions").fetchone()


@pytest.mark.parametrize("failure", ["writer", "interrupt", "collision"])
def test_interrupted_fact_trial_leaves_no_partial_promotions(tmp_path, monkeypatch, failure):
    retrieve = SqliteEngine.retrieve
    seen = []
    with SqliteEngine(tmp_path) as engine, SqliteEngine(tmp_path) as peer:
        job = _proposal(engine)
        worker = ConsolidationWorker(engine, _cases())
        budget = worker._new_mutation_rail_budget("t", "main")
        before = budget.to_dict()

        def conflict(trial, query, **kwargs):
            result = retrieve(trial, query, **kwargs)
            seen.append(kwargs["branch"])
            if failure == "interrupt":
                raise KeyboardInterrupt
            if failure == "writer":
                seed_evidence(peer, "t", "u", f"Concurrent note {len(seen)}")
            else:
                peer.branch(seen[0], tenant_id="t", kind="scratch")
            return result

        monkeypatch.setattr(SqliteEngine, "retrieve", conflict)
        error = {"writer": RuntimeError, "interrupt": KeyboardInterrupt, "collision": ValueError}[failure]
        with pytest.raises(error):
            worker.run_job(job, mutation_budget=budget)
        assert len(seen) == (2 if failure == "writer" else 1)
        assert budget.to_dict() == before
        conn = engine._connect("t")
        assert not conn.execute("SELECT 1 FROM assertions UNION ALL SELECT 1 FROM relations").fetchone()
        if failure == "collision":
            assert peer._gate_branches("t", seen[0])[seen[0]]["kind"] == "scratch"
        else:
            assert peer.list_branches("t") == ["main"]
        assert not conn.in_transaction
