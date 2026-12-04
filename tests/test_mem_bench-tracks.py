"""Offline checks for the LongMemEval product-path, pipeline, oracle and pooled tracks (synthetic data only)."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def runner(monkeypatch, tmp_path):
    path = ROOT / "eval/longmemeval_s/run_bench_LongMemEval.py"
    monkeypatch.syspath_prepend(str(path.parent))
    spec = importlib.util.spec_from_file_location("bench_tracks_test_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "HERE", tmp_path / "results")

    def unexpected_call(*args, **kwargs):
        pytest.fail("a dry run must not call a model or open an embedding cache")

    for name in ("open_cache", "openrouter", "read_with_codex"):
        monkeypatch.setattr(module, name, unexpected_call)
    monkeypatch.setattr(module.urllib.request, "urlopen", unexpected_call)
    return module


def synthetic_row():
    return {
        "question_id": "synthetic-q1",
        "question_type": "single-session-user",
        "question": "Which city is my destination?",
        "question_date": "2024/08/20 (Tue) 12:00",
        "answer": "Vienna",
        "answer_session_ids": ["session-gold"],
        "haystack_session_ids": ["session-filler", "session-gold", "session-later"],
        "haystack_dates": ["2024/08/01 (Thu) 09:00", "2024/08/12 (Mon) 12:00", "2024/09/01 (Sun) 12:00"],
        "haystack_sessions": [
            [
                {"role": "user", "content": "Can you suggest a pasta recipe?"},
                {"role": "assistant", "content": "Try a simple carbonara."},
            ],
            [
                {"role": "user", "content": "My destination city is Vienna.", "has_answer": True},
                {"role": "assistant", "content": "Vienna is a lovely destination."},
            ],
            [{"role": "user", "content": "My destination city is now Oslo."}],
        ],
        "_evidence_turns": {("session-gold", 0)},
    }


def test_tools_track_captures_dated_turns_and_reads_within_budget(runner, monkeypatch):
    stored = []
    original = runner.MemoryTools._capture_evidence

    def spy(self, evidence, branch, session_id, session_identity):
        stored.append(evidence)
        return original(self, evidence, branch, session_id, session_identity)

    monkeypatch.setattr(runner.MemoryTools, "_capture_evidence", spy)
    row = synthetic_row()
    found = runner.retrieve_tools(row, [4096], "default")[4096]

    assert [(e.actor, e.created_at.date().isoformat()) for e in stored] == [
        ("user", "2024-08-01"), ("assistant", "2024-08-01"),
        ("user", "2024-08-12"), ("assistant", "2024-08-12"),
    ]  # the session dated after the question is never stored
    assert [e.trust_tier for e in stored] == [0, 2, 0, 2]  # assistant turns never get direct-user trust
    assert {e.session_id for e in stored} == {runner._opaque("session-filler"), runner._opaque("session-gold")}
    assert all("session" not in (e.source_identity or "") for e in stored)
    assert found["policy"] == "default"
    assert 0 < found["used_tokens"] <= 4096
    cover = runner.turn_coverage(row, found["verbatim"], found["derived"], row["_evidence_turns"])
    assert cover["evidence_turns_verbatim"] == 1
    assert cover["all_evidence_turns"] is True


def test_tools_track_dry_run_reports_each_budget_and_refuses_scored_runs(runner, monkeypatch, tmp_path):
    row = synthetic_row()
    row.pop("_evidence_turns")
    path = tmp_path / "longmemeval_s_cleaned.json"
    path.write_text(json.dumps([row]), encoding="utf-8")
    (tmp_path / "longmemeval_oracle.json").write_text(json.dumps([row]), encoding="utf-8")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    argv = ["longmemeval", "--data", str(path), "--context", "tools", "--run", "tools-test"]
    monkeypatch.setattr(sys, "argv", argv + ["--dry-run", "--budget", "2000,8000"])
    runner.main()
    report = json.loads((runner.HERE / "LongMemEval-results/tools-test.dryrun.json").read_text())
    assert report["context_effective"] == "tools"
    assert report["coverage"]["2000"]["policy"] == "default"
    assert report["coverage"]["8000"]["policy"] == "non-default token_budget"
    assert report["coverage"]["8000"]["evidence_turn_coverage"] == 1.0

    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit, match="--context tools"):
        runner.main()


def test_capture_tool_keeps_no_timestamp_argument():
    import inspect

    from mnemosyne.mcp_tools import TOOL_SPEC, MemoryTools

    spec = next(tool for tool in TOOL_SPEC if tool["name"] == "capture")
    assert "created_at" not in spec["arguments"]
    assert "created_at" not in inspect.signature(MemoryTools.capture).parameters


def test_pipeline_track_keeps_dates_compiles_at_question_date_and_packs_by_budget(runner, monkeypatch):
    stored = []
    original = runner.LocalMemoryEngine.append_evidence

    def spy(self, evidence, *args, **kwargs):
        stored.append(evidence.created_at.date().isoformat())
        return original(self, evidence, *args, **kwargs)

    monkeypatch.setattr(runner.LocalMemoryEngine, "append_evidence", spy)
    row = synthetic_row()
    found = runner.retrieve_pipeline(row, "default", [4000, 10])

    assert stored[:2] == ["2024-08-01", "2024-08-12"] and "2024-09-01" not in stored
    compiled, reached = found["packed"][4000]
    assert compiled["evaluated_at"].startswith("2024-08-20")
    assert runner.turn_coverage(row, *found["before"], row["_evidence_turns"])["all_evidence_turns"] is True
    after = runner.turn_coverage(row, *reached, row["_evidence_turns"])
    assert after["evidence_turns_verbatim"] + after["evidence_turns_derived_only"] == 1
    tight = runner.turn_coverage(row, *found["packed"][10][1], row["_evidence_turns"])
    assert tight["evidence_turns_verbatim"] + tight["evidence_turns_derived_only"] == 0
    assert found["store"]["evidence"] >= 2 and found["retrieve_ms"] >= 0


def test_oracle_context_hands_over_exactly_the_answer_sessions(runner):
    row = synthetic_row()
    args = runner.argparse.Namespace(
        context="oracle", mode="default", dry_run=True, no_cot=False, budgets=[4000], top_k=10
    )
    record = runner.run_one(row, "dev", args, "")
    assert record["retrieved_sessions"] == ["session-gold"]
    assert record["all_evidence_turns"] is True


def test_distractors_are_seeded_earlier_non_answer_sessions(runner):
    row = synthetic_row()
    other = synthetic_row() | {
        "question_id": "synthetic-q2",
        "answer_session_ids": ["other-gold"],
        "haystack_session_ids": ["other-gold", "other-early", "other-late", "other-early-2"],
        "haystack_dates": ["2024/07/01 (Mon) 12:00", "2024/07/02 (Tue) 12:00",
                           "2024/12/01 (Sun) 12:00", "2024/07/03 (Wed) 12:00"],
        "haystack_sessions": [[{"role": "user", "content": f"filler {n}"}] for n in range(4)],
    }
    first, second = [dict(row) for _ in range(2)]
    runner.add_distractors([first], [row, other], 5)
    runner.add_distractors([second], [row, other], 5)
    added = first["haystack_session_ids"][3:]
    assert sorted(added) == ["other-early", "other-early-2"]
    assert second["haystack_session_ids"] == first["haystack_session_ids"]
    assert len(first["haystack_dates"]) == len(first["haystack_sessions"]) == 5


def test_pipeline_dry_run_with_distractors_reports_both_packing_stages(runner, monkeypatch, tmp_path):
    rows = [synthetic_row(), synthetic_row() | {"question_id": "synthetic-q2", "answer_session_ids": ["x"]}]
    rows[1]["haystack_session_ids"] = ["other-a", "other-b", "other-c"]
    for row in rows:
        row.pop("_evidence_turns")
    path = tmp_path / "longmemeval_s_cleaned.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    (tmp_path / "longmemeval_oracle.json").write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", [
        "longmemeval", "--data", str(path), "--context", "pipeline", "--split", "dev", "--distractors", "2",
        "--budget", "4000,10", "--dry-run", "--run", "pipeline-test", "--workers", "1",
    ])
    runner.main()
    report = json.loads((runner.HERE / "LongMemEval-results/pipeline-test.dryrun.json").read_text())
    assert report["distractors"] == 2
    assert set(report["coverage"]["4000"]) >= {"before_packing", "after_packing", "avg_context_tokens_est"}
    assert report["coverage"]["retrieve_ms_p95"] is not None


def test_receipt_states_context_top_k_and_prompt_tokens(tmp_path, monkeypatch):
    import hashlib

    spec = importlib.util.spec_from_file_location(
        "bench_tracks_audit_results", ROOT / "tools/benchmark_integrity/audit_results.py"
    )
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    data = tmp_path / "data.jsonl"
    data.write_text(json.dumps({"id": "q1", "type": "t", "question": "q"}) + "\n", encoding="utf-8")
    results = tmp_path / "run.jsonl"
    results.write_text(json.dumps({"question_id": "q1", "autoeval_label": {"label": True},
                                   "prompt_tokens_est": 3000}) + "\n", encoding="utf-8")
    (tmp_path / "run.summary.json").write_text(json.dumps({"context": "sessions", "top_k": 10}), encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "scope": "all", "dataset_sha256": hashlib.sha256(data.read_bytes()).hexdigest(),
        "frozen_at": "2000-01-01T00:00:00+00:00", "reader": "r", "judge": "j", "dataset": "synthetic",
        "run_id": "x", "attempt_number_on_this_scope": 1, "repo_commit": "c", "params": {},
        "hashed_files": {}, "leak_check": "ok", "command": "c",
    }), encoding="utf-8")
    out = tmp_path / "RECEIPT.md"
    monkeypatch.setattr(sys, "argv", ["audit", "--manifest", str(manifest), "--results", str(results),
                                      "--data", str(data), "--format", "jsonl", "--out", str(out)])
    with pytest.raises(SystemExit) as exit_code:
        audit.main()
    assert exit_code.value.code == 0
    assert "| Context / top_k / prompt tokens per item (est.) | sessions / 10 / 3000 |" in out.read_text()


def _pooled_questions():
    def turn(text, gold=False):
        return [{"role": "user", "content": text} | ({"has_answer": True} if gold else {})]

    shared = turn("I adopted a grey cat named Pixel.", gold=True)
    return [
        {
            "question_id": "qa", "question_type": "single-session-user", "question": "What is my cat called?",
            "question_date": "2024/03/10 (Sun) 12:00", "answer": "Pixel", "answer_session_ids": ["answer_cat"],
            "haystack_session_ids": ["answer_cat", "filler_a"],
            "haystack_dates": ["2024/03/01 (Fri) 12:00", "2024/03/02 (Sat) 12:00"],
            "haystack_sessions": [shared, turn("Remind me to buy bread.")],
        },
        {
            "question_id": "qb", "question_type": "single-session-user", "question": "Which pet did I adopt?",
            "question_date": "2024/05/10 (Fri) 12:00", "answer": "a cat", "answer_session_ids": ["answer_pet"],
            "haystack_session_ids": ["answer_pet", "filler_b"],
            "haystack_dates": ["2024/03/05 (Tue) 12:00", "2024/05/01 (Wed) 12:00"],
            "haystack_sessions": [shared, turn("My bicycle has a flat tyre.")],
        },
        {
            "question_id": "qc_abs", "question_type": "single-session-user", "question": "Unanswerable?",
            "question_date": "2024/06/10 (Mon) 12:00", "answer": "", "answer_session_ids": [],
            "haystack_session_ids": [], "haystack_dates": [], "haystack_sessions": [],
        },
    ]


def _run_recall(tmp_path, monkeypatch, questions, *arguments):
    from eval import longmemeval_recall

    for name in ("longmemeval_s_cleaned.json", "longmemeval_oracle.json"):
        (tmp_path / name).write_text(json.dumps(questions), encoding="utf-8")
    out = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["longmemeval_recall", "--data", str(tmp_path), "--out", str(out), *arguments])
    longmemeval_recall.main()
    return json.loads(out.read_text(encoding="utf-8"))


def test_pooled_replay_is_chronological_opaque_deduplicated_and_reproducible(tmp_path, monkeypatch):
    from eval import longmemeval_recall

    stored = []
    for engine in (longmemeval_recall.SqliteEngine, longmemeval_recall.LocalMemoryEngine):
        original = engine.append_evidence

        def spy(self, evidence, *args, _original=original, **kwargs):
            stored.append(evidence)
            return _original(self, evidence, *args, **kwargs)

        monkeypatch.setattr(engine, "append_evidence", spy)
    arguments = ("--split", "dev", "--modes", "passages", "--pooled")
    first = _run_recall(tmp_path, monkeypatch, _pooled_questions(), *arguments)
    second = _run_recall(tmp_path, monkeypatch, _pooled_questions(), *arguments)

    pooled = {row["question_id"]: row for row in first["pooled"]["rows"]}
    # qa is asked before filler_b (2024-05-01) exists; answer_pet repeats answer_cat, so it is stored once
    assert pooled["qa"]["store_size"] == 2 and pooled["qb"]["store_size"] == 3
    assert pooled["qa"]["passages_recall_at_5"] == pooled["qb"]["passages_recall_at_5"] == 1.0
    assert first["pooled"]["summary"]["final_store_size"] == 3
    for evidence in stored:
        for value in (evidence.tenant_id, evidence.source_type, evidence.source_identity):
            assert not any(label in value for label in ("answer_", "_abs", "filler", "qa", "qb"))

    def without_timing(report):
        report = json.loads(json.dumps(report))
        report.pop("seconds")
        for row in report["pooled"]["rows"]:
            row.pop("passages_latency_ms")
        for part in report["pooled"]["summary"]["by_store_size"].values():
            part.pop("passages_latency_ms_p50")
            part.pop("passages_latency_ms_p95")
        return report

    assert without_timing(first) == without_timing(second)


@pytest.mark.parametrize("split", ["heldout", "all"])
def test_pooled_replay_refuses_anything_but_the_development_split(tmp_path, monkeypatch, split):
    with pytest.raises(SystemExit):
        _run_recall(tmp_path, monkeypatch, _pooled_questions(), "--split", split, "--pooled")


def test_fresh_store_keeps_identical_sessions_as_separate_records(tmp_path, monkeypatch):
    questions = _pooled_questions()
    questions[0]["haystack_sessions"][1] = questions[0]["haystack_sessions"][0]  # filler_a repeats answer_cat
    report = _run_recall(tmp_path, monkeypatch, questions, "--split", "dev", "--modes", "passages", "--pooled")
    fresh = {row["question_id"]: row for row in report["rows"]}
    assert fresh["qa"]["sessions"] == 2  # the fresh-store baseline is unchanged by id hashing
    pooled = {row["question_id"]: row for row in report["pooled"]["rows"]}
    assert pooled["qa"]["store_size"] == 1  # only the pooled replay merges identical content
