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
