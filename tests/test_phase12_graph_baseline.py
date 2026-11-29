from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from eval.datasets.v2 import run_graph_ppr_baseline as baseline


def _jsonl_rows(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _query_result(question_id: str) -> dict[str, object]:
    return {
        "question_id": question_id,
        "search": {"hits": []},
        "explanation": {
            "adapters": {"graph_backend": "postgres-recursive-ppr"},
            "channels": {"graph_ppr": 0},
        },
    }


class _FakeCLI:
    def __init__(self, *, store: str, **_: object) -> None:
        self.store = Path(store)

    def capture_batch(self, input_jsonl: Path) -> dict[str, object]:
        rows = _jsonl_rows(input_jsonl)
        self.store.write_text('{"relations": []}\n', encoding="utf-8", newline="\n")
        return {"results": [{"cid": f"cid-{index}"} for index, _ in enumerate(rows)]}

    def eval_query_batch(self, input_jsonl: Path) -> dict[str, object]:
        rows = _jsonl_rows(input_jsonl)
        return {"results": [_query_result(str(row["question_id"])) for row in rows]}


def test_local_capture_path_has_deterministic_dead_graph_baseline(tmp_path: Path) -> None:
    summary = baseline.run_baseline(tmp_path / "baseline")

    assert summary["dataset_id"] == "qa_scale_dev_v1"
    assert summary["decomposition_matrix"] == {"case_count": 16, "passed": 16}
    assert summary["traces_byte_identical"] is True
    for run in summary["runs"]:
        assert run["actual_engine"] == "local"
        assert run["disclosed_graph_backends"] == ["postgres-recursive-ppr"]
        assert run["query_count"] == 24
        assert run["relations"] == 0
        assert run["graph_ppr_channel_sum"] == 0
        assert run["direct_retrieval_recall_at_5"] == 1.0
        assert run["per_query"]["q01"] == {
            "direct_retrieval_recall_at_5": 1.0,
            "graph_ppr": 0,
        }

    # Pre-fix baseline: round 7 must create relations, produce a graph_ppr hit,
    # and lift q01's direct-retrieval Recall@5 proxy from 0.5 to 1.0. The full
    # answer-harness Recall@5 remains unmeasured until role commands are available.


def test_capture_results_reject_duplicate_cids(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class DuplicateCaptureCLI(_FakeCLI):
        def capture_batch(self, input_jsonl: Path) -> dict[str, object]:
            super().capture_batch(input_jsonl)
            rows = _jsonl_rows(input_jsonl)
            return {"results": [{"cid": "duplicate"} for _ in rows]}

    monkeypatch.setattr(baseline, "MnemoCLI", DuplicateCaptureCLI)

    with pytest.raises(ValueError, match="capture CID custody"):
        baseline._run_retrieval(baseline.load_dataset(baseline._DATASET), tmp_path / "run")


def test_query_results_reject_question_order_drift(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class ReorderedQueryCLI(_FakeCLI):
        def eval_query_batch(self, input_jsonl: Path) -> dict[str, object]:
            rows = list(reversed(_jsonl_rows(input_jsonl)))
            return {"results": [_query_result(str(row["question_id"])) for row in rows]}

    monkeypatch.setattr(baseline, "MnemoCLI", ReorderedQueryCLI)

    with pytest.raises(ValueError, match="query order drift"):
        baseline._run_retrieval(baseline.load_dataset(baseline._DATASET), tmp_path / "run")


def test_output_path_boundary_requires_new_external_non_symlink_path(tmp_path: Path) -> None:
    external = tmp_path / "external"
    assert baseline._validate_output_path(external) == external.resolve()

    with pytest.raises(ValueError, match="outside the repository"):
        baseline._validate_output_path(Path.cwd() / ".phase12-baseline-test-output")

    link = tmp_path / "link"
    link.symlink_to(tmp_path / "target", target_is_directory=True)
    with pytest.raises(ValueError, match="non-symlink"):
        baseline._validate_output_path(link)


def test_graph_baseline_cli_retains_artifacts_and_refuses_overwrite(tmp_path: Path) -> None:
    output = tmp_path / "cli-baseline"
    command = [
        sys.executable,
        "-m",
        "eval.datasets.v2.run_graph_ppr_baseline",
        "--output",
        str(output),
    ]

    first = subprocess.run(command, check=False, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    expected = {
        "summary.json",
        *{
            f"run-{run}/{name}"
            for run in (1, 2)
            for name in (
                "capture.jsonl",
                "metrics.json",
                "queries.jsonl",
                "store.json",
                "store.json.lock",
                "traces.jsonl",
            )
        },
    }
    artifacts = {
        path.relative_to(output).as_posix(): path.read_bytes()
        for path in output.rglob("*")
        if path.is_file()
    }
    # Native passage indexing adds a content-keyed cache next to each store.
    caches = {
        path.relative_to(output).as_posix()
        for path in output.glob("run-[12]/.passage_bm25_*.mnpb")
    }
    assert set(artifacts) == expected | caches

    second = subprocess.run(command, check=False, capture_output=True, text=True)
    assert second.returncode != 0
    assert "baseline output must not already exist" in second.stderr
    assert {
        path.relative_to(output).as_posix(): path.read_bytes()
        for path in output.rglob("*")
        if path.is_file()
    } == artifacts


def test_graph_baseline_report_matches_generated_metrics(tmp_path: Path) -> None:
    summary = baseline.run_baseline(tmp_path / "report-baseline")
    first, second = summary["runs"]
    report = Path("eval/reports/phase-12-graph-baseline-2026-07-15.md").read_text(
        encoding="utf-8"
    )

    expected_rows = [
        f'| Captured corpus rows | {first["captured_count"]} | {second["captured_count"]} |',
        f'| Queries | {first["query_count"]} | {second["query_count"]} |',
        f'| Persisted relations | {first["relations"]} | {second["relations"]} |',
        "| `graph_ppr` channel contribution | "
        f'{first["graph_ppr_channel_sum"]} | {second["graph_ppr_channel_sum"]} |',
        "| Direct-query Recall@5 proxy | "
        f'{first["direct_retrieval_recall_at_5"]} | '
        f'{second["direct_retrieval_recall_at_5"]} |',
        "| Direct-query nDCG@5 proxy | "
        f'{first["direct_retrieval_ndcg_at_5"]} | '
        f'{second["direct_retrieval_ndcg_at_5"]} |',
    ]
    assert all(row in report for row in expected_rows)
    # The report identifies the trace generated by its pinned historical engine.
    # The current engine must still reproduce semantic metrics and its own trace.
    historical_hash = "415e8b252e7c5fd21b798d38aa2f37e05c2bc75641263dd2d3da905a76a9b1f4"
    assert f"| `traces.jsonl` SHA-256 | `{historical_hash}` | `{historical_hash}` |" in report
    assert summary["traces_byte_identical"]
    assert first["trace_sha256"] == second["trace_sha256"]
    assert (
        "- Engine-under-test base commit: "
        "`d0c0ad6681640c715a15bf83f6f458d1ca21815c`"
    ) in report
    assert (
        "- Baseline runner/evidence commit: "
        "`628b626ce1f8b3d8f69ea6232be847be4d89fa39`"
    ) in report
    assert Path("eval/datasets/v2/run_graph_ppr_baseline.py").is_file()
    assert "Full answer-harness Recall@5 was not measured" in report
    assert (
        "Every measured explanation disclosed `graph_backend` as\n"
        "`postgres-recursive-ppr`, while the evaluator actually ran the local engine."
    ) in report
