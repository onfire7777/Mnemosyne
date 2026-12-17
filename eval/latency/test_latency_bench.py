"""Smoke + contract tests for the Wave-3 long-lived latency bench.

These run fast on the deterministic fallback encoder (no torch path) so they are
CI/offline-safe, and assert the bench actually exercises the warm long-lived path:
the embedding service is started once and the wired `/embed` calls are counted,
the engine runs in-process per client with zero errors, and every component
reports P50/P95/P99 + bootstrap CIs against the §15/§16 budget.

Run:
    .venv-eval/bin/python -m pytest eval/latency/test_latency_bench.py -v
    .venv-eval/bin/python eval/latency/test_latency_bench.py        # no pytest
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

HERE = Path(__file__).resolve()
EVAL_DIR = HERE.parents[1]
REPO_ROOT = HERE.parents[2]
LATENCY_WARM_DIR = EVAL_DIR / "latency_warm"
for p in (str(HERE.parent), str(LATENCY_WARM_DIR), str(REPO_ROOT / "src"), str(EVAL_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import bench  # noqa: E402  the module under test

CAP006_SCHEMA = "mnemosyne.cap006.latency-receipt/v1"
WARM_REPORT = HERE.parent / "reports" / "phase15-s4-warm.json"
CONCURRENT_REPORT = HERE.parent / "reports" / "phase15-s4-concurrent.json"
LATEST_JSON = HERE.parent / "reports" / "latency_bench_latest.json"
WARM_LATEST_JSON = LATENCY_WARM_DIR / "reports" / "warm_latency_latest.json"


def _args(**over) -> argparse.Namespace:
    base = dict(
        clients=2,
        queries=4,
        embedding_model="BAAI/bge-small-en-v1.5",
        embedding_dims=1024,
        retrieval_timeout=30.0,
        model_load_timeout=120.0,
        force_fallback=True,  # fast, offline, deterministic
        reuse_service=None,
        json_only=True,
    )
    base.update(over)
    return argparse.Namespace(**base)


def test_warm_search_measures_every_call_and_reports_component_budgets():
    args = _args()
    report = bench.run_bench(args)
    assert report["n_errors"] == 0, report["errors"]
    calls = args.clients * args.queries
    assert report["config"]["total_calls"] == calls
    service = report["embedding_service"]
    assert service["proved_wired"] and service["measured_successes"] == calls
    assert service["request_counters"]["POST /embed"] >= calls
    assert all(report["warm_costs_paid_once_ms"][key] > 0 for key in (
        "engine_build_and_corpus_capture", "embedding_service_start_and_model_load",
    ))

    parts = report["components"]
    assert set(parts) == {"embed_call_only", "engine_only", "fast_path_total"}
    verdicts = {v["name"]: v for v in report["verdicts"]}
    # A sum of nonnegative times dominates either component at each percentile.
    for name, part in parts.items():
        assert 0 <= part["min_ms"] <= part["p50_ms"] <= part["p95_ms"] <= part["p99_ms"] <= part["max_ms"]
        assert part["p95_ci"]["ci_low"] <= part["p95_ci"]["ci_high"]
        assert part["p95_ms"] <= parts["fast_path_total"]["p95_ms"]
        verdict = verdicts[name + "_p95"]
        for level, limit in (("tight", bench.BUDGET_P95_MS_TIGHT), ("loose", bench.BUDGET_P95_MS_LOOSE)):
            assert verdict[f"target_ms_{level}"] == limit
            assert verdict[f"pass_{level}"] == (part["p95_ms"] <= limit)
    md = bench.render_markdown(report)
    assert f"fast_path_total P95 = {parts['fast_path_total']['p95_ms']} ms" in md


def _canonical_json(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_canonical(payload: object) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _assert_receipt_abi(receipt: dict, *, distribution: str, declared_concurrency: int) -> None:
    assert receipt["schema"] == CAP006_SCHEMA
    assert receipt["receipt_class"] == "synthetic-development"
    assert receipt["official_claim"] is False
    assert receipt["admitted_measurement"] is False
    assert receipt["claim_status"] == "synthetic-development-receipt-only"
    identity = receipt["identity"]
    assert isinstance(identity["repository_sha"], str) and len(identity["repository_sha"]) == 40
    assert isinstance(identity["clean_tree"], bool)
    assert isinstance(identity["command"], list) and identity["command"]
    assert isinstance(identity["arguments"], dict)
    assert identity["utc_start"]
    assert identity["utc_end"]
    assert identity["monotonic_end"] >= identity["monotonic_start"]
    host = identity["host"]
    for field in ("os", "os_release", "kernel", "architecture", "cpu_flags", "accelerator", "runtime_versions"):
        assert field in host, f"host missing {field}"
    assert isinstance(host["cpu_flags"], list)
    assert isinstance(host["runtime_versions"], dict)
    digests = identity["digests"]
    for field in (
        "dataset",
        "fixture",
        "config",
        "model",
        "tokenizer",
        "provider",
        "container_image",
        "schema",
        "result_contract",
    ):
        assert field in digests, f"digest missing {field}"
        assert isinstance(digests[field], str) and digests[field].startswith("sha256:")
    sut = receipt["sut_boundary"]
    for field in (
        "included_processes",
        "containers",
        "databases",
        "proxies",
        "caches",
        "indexes",
        "filesystems",
        "background_workers",
        "benchmark_process_count",
        "host_workload_count",
    ):
        assert field in sut, f"sut_boundary missing {field}"
    assert sut["benchmark_process_count"] == 1
    assert sut["host_workload_count"] == 1
    workload = receipt["workload"]
    assert workload["order"], "workload order must be bound"
    assert workload["order"] == sorted(workload["order"], key=workload["order"].index)
    assert workload["order_digest"].startswith("sha256:")
    assert _sha256_canonical(workload["order"]) == workload["order_digest"].removeprefix("sha256:")
    warmup = workload["warmup"]
    assert warmup["explicit"] is True
    assert warmup["count"] >= 1
    assert warmup["excluded_from_distribution"] is True
    assert len(warmup["operation_ids"]) == warmup["count"]
    concurrency = receipt["concurrency"]
    assert concurrency["declared_max_in_flight"] == declared_concurrency
    assert concurrency["observed_max_in_flight"] >= 1
    assert "declared_overlap" in concurrency
    assert "observed_overlap" in concurrency
    assert isinstance(concurrency["overlap_evidence"], list)
    assert "matches_declaration" in concurrency
    assert concurrency["worker_count"] >= 1
    assert concurrency["total_model_request_count"] >= 0
    resources = receipt["resources"]
    for sample in (resources["before"], resources["after"]):
        for field in (
            "total_memory_bytes",
            "free_memory_bytes",
            "available_memory_bytes",
            "swap_bytes",
            "process_rss_bytes",
            "process_pss_or_working_set_bytes",
            "vram_bytes",
            "disk_bytes",
            "network_bytes",
            "load_averages",
            "cpu_seconds",
        ):
            assert field in sample, f"resource sample missing {field}"
    assert resources["during"], "resource samples during the run are required"
    for sample in resources["during"]:
        assert "sampled_monotonic" in sample
        assert sample["sampled_monotonic"] >= identity["monotonic_start"]
        assert sample["sampled_monotonic"] <= identity["monotonic_end"]
    assert "memory_pressure" in resources
    assert "swap_pagefile_delta" in resources
    assert "disk_index_growth" in resources
    assert "first_abort" in resources
    assert concurrency["total_model_request_count"] == 0
    assert "cap006-synthetic" not in identity["command"]
    command_leaf = Path(str(identity["command"][-1])).name
    assert command_leaf in {"bench.py", "bench_concurrent.py", "bench_warm.py"}
    observations = receipt["observations"]
    assert observations, "per-request observations are required"
    previous_issue = None
    for obs in observations:
        for field in ("op_id", "issue_monotonic", "start_monotonic", "end_monotonic"):
            assert field in obs, f"observation missing {field}"
        assert obs["issue_monotonic"] <= obs["start_monotonic"] <= obs["end_monotonic"]
        if previous_issue is not None:
            assert obs["issue_monotonic"] >= previous_issue
        previous_issue = obs["issue_monotonic"]
        assert obs["outcome"] in {"success", "timeout", "error"}
        assert "excluded" in obs
        assert "excluded_reason" in obs
    denominators = receipt["denominators"]
    assert denominators["issued"] == len(observations)
    assert denominators["successes"] + denominators["timeouts"] + denominators["errors"] == denominators["issued"]
    assert denominators["failed_remain_in_denominator"] is True
    assert denominators["slow_samples_retained"] is True
    rows = receipt["distributions"]
    assert len(rows) == 1
    assert rows[0]["name"] == distribution
    assert rows[0]["sample_count"] >= 1
    assert rows[0]["official_claim"] is False
    assert rows[0]["asserted"] is False
    for stat in ("p50_ms", "p95_ms", "p99_ms", "throughput_qps", "confidence_interval"):
        assert stat in rows[0], f"distribution missing {stat}"
    raw = receipt["raw_artifacts"]
    for field in ("observations_sha256", "workload_sha256", "result_digest"):
        assert raw[field].startswith("sha256:")
    assert raw["observations_sha256"] == "sha256:" + _sha256_canonical(observations)
    assert raw["workload_sha256"] == "sha256:" + _sha256_canonical(workload)
    complete = json.loads(_canonical_json(receipt))
    complete["raw_artifacts"].pop("result_digest", None)
    assert raw["result_digest"] == "sha256:" + _sha256_canonical(complete)
    rewritten = json.loads(_canonical_json(receipt))
    rewritten["identity"]["repository_sha"] = "0" * 40
    rewritten["raw_artifacts"].pop("result_digest", None)
    assert raw["result_digest"] != "sha256:" + _sha256_canonical(rewritten)


def test_cap006_abi_helpers_exist():
    for name in (
        "RECEIPT_SCHEMA",
        "DISTRIBUTION_WARM_SERIAL",
        "DISTRIBUTION_CONCURRENT",
        "pinned_workload",
        "execute_pinned_workload",
        "write_phase15_s4_receipt",
    ):
        assert hasattr(bench, name), f"bench.py is missing CAP-006 helper {name}"
    assert bench.RECEIPT_SCHEMA == CAP006_SCHEMA
    assert bench.DISTRIBUTION_WARM_SERIAL == "warm-serial"
    assert bench.DISTRIBUTION_CONCURRENT == "concurrent"


def test_pinned_workload_order_is_deterministic():
    first = bench.pinned_workload()
    second = bench.pinned_workload()
    assert first["order"] == second["order"]
    assert first["order"]
    assert first["order"] == [op["op_id"] for op in first["operations"]]
    assert first["order_digest"] == "sha256:" + _sha256_canonical(first["order"])
    assert len(first["operations"]) >= 2


def test_warm_serial_receipt_binds_identity_warmup_and_hashes():
    receipt = bench.execute_pinned_workload(
        distribution=bench.DISTRIBUTION_WARM_SERIAL,
        declared_concurrency=1,
        warmup_count=2,
        timeout_seconds=1.0,
    )
    _assert_receipt_abi(receipt, distribution="warm-serial", declared_concurrency=1)
    assert receipt["concurrency"]["declared_overlap"] is False
    assert receipt["concurrency"]["observed_overlap"] is False
    assert receipt["concurrency"]["observed_max_in_flight"] == 1
    assert receipt["concurrency"]["matches_declaration"] is True
    warmup_ids = set(receipt["workload"]["warmup"]["operation_ids"])
    measured = [obs for obs in receipt["observations"] if not obs["excluded"]]
    excluded = [obs for obs in receipt["observations"] if obs["excluded"]]
    assert excluded
    assert all(obs["excluded_reason"] == "warmup" for obs in excluded)
    assert {obs["op_id"] for obs in excluded} == warmup_ids
    assert receipt["distributions"][0]["sample_count"] == len(measured)
    assert receipt["validity"]["valid"] is True


def test_failures_remain_in_denominator_and_slow_samples_are_kept():
    receipt = bench.execute_pinned_workload(
        distribution=bench.DISTRIBUTION_WARM_SERIAL,
        declared_concurrency=1,
        warmup_count=1,
        timeout_seconds=0.02,
        inject_outcomes={
            "q_capital_france": "timeout",
            "q_capital_germany": "error",
        },
    )
    outcomes = {obs["op_id"]: obs["outcome"] for obs in receipt["observations"] if not obs["excluded"]}
    assert "timeout" in outcomes.values()
    assert "error" in outcomes.values()
    assert receipt["denominators"]["timeouts"] >= 1
    assert receipt["denominators"]["errors"] >= 1
    assert receipt["denominators"]["issued"] == (
        receipt["denominators"]["successes"]
        + receipt["denominators"]["timeouts"]
        + receipt["denominators"]["errors"]
    )
    latencies = [obs["end_monotonic"] - obs["start_monotonic"] for obs in receipt["observations"]]
    assert max(latencies) >= min(latencies)
    assert receipt["denominators"]["slow_samples_retained"] is True


def test_late_callback_is_timeout_observation_not_runner_hang():
    hang = threading.Event()
    timeout_s = 0.03
    runner_budget_s = 1.0

    def _hang(_op: dict) -> None:
        hang.wait()

    started = time.perf_counter()
    serial = bench.execute_pinned_workload(
        distribution=bench.DISTRIBUTION_WARM_SERIAL,
        declared_concurrency=1,
        warmup_count=1,
        timeout_seconds=timeout_s,
        execute=_hang,
    )
    serial_elapsed = time.perf_counter() - started
    assert serial_elapsed < runner_budget_s, (
        f"serial runner hung on blocked callback ({serial_elapsed:.3f}s)"
    )
    measured = [obs for obs in serial["observations"] if not obs["excluded"]]
    assert measured
    assert all(obs["outcome"] == "timeout" for obs in measured)
    assert serial["denominators"]["timeouts"] >= len(measured)
    assert all((obs["end_monotonic"] - obs["start_monotonic"]) < runner_budget_s for obs in measured)

    started = time.perf_counter()
    concurrent = bench.execute_pinned_workload(
        distribution=bench.DISTRIBUTION_CONCURRENT,
        declared_concurrency=3,
        warmup_count=1,
        timeout_seconds=timeout_s,
        execute=_hang,
    )
    concurrent_elapsed = time.perf_counter() - started
    assert concurrent_elapsed < runner_budget_s, (
        f"concurrent runner hung on blocked callback ({concurrent_elapsed:.3f}s)"
    )
    concurrent_measured = [obs for obs in concurrent["observations"] if not obs["excluded"]]
    assert concurrent_measured
    assert all(obs["outcome"] == "timeout" for obs in concurrent_measured)
    assert concurrent["denominators"]["timeouts"] >= len(concurrent_measured)


def test_warm_driver_emits_the_same_serial_abi():
    import bench_warm

    assert hasattr(bench_warm, "run_warm_serial_receipt")
    receipt = bench_warm.run_warm_serial_receipt(warmup_count=2, timeout_seconds=1.0)
    _assert_receipt_abi(receipt, distribution="warm-serial", declared_concurrency=1)
    assert receipt["workload"]["order"] == bench.pinned_workload()["order"]


def test_concurrent_driver_records_declared_observed_overlap():
    concurrent_path = HERE.parent / "bench_concurrent.py"
    assert concurrent_path.is_file(), "eval/latency/bench_concurrent.py must exist"
    import bench_concurrent

    receipt = bench_concurrent.run_concurrent_receipt(
        declared_concurrency=3,
        warmup_count=1,
        timeout_seconds=1.0,
    )
    _assert_receipt_abi(receipt, distribution="concurrent", declared_concurrency=3)
    assert receipt["concurrency"]["declared_overlap"] is True
    assert receipt["concurrency"]["observed_overlap"] is True
    assert receipt["concurrency"]["observed_max_in_flight"] == 3
    assert receipt["concurrency"]["matches_declaration"] is True
    assert receipt["validity"]["valid"] is True
    assert receipt["concurrency"]["overlap_evidence"]
    for pair in receipt["concurrency"]["overlap_evidence"]:
        assert len(pair["op_ids"]) == 2
        assert pair["overlap_monotonic"] > 0
    assert receipt["workload"]["order"] == bench.pinned_workload()["order"]


def test_concurrent_latency_excludes_overlap_scaffolding():
    import bench_concurrent

    receipt = bench_concurrent.run_concurrent_receipt(
        declared_concurrency=3,
        warmup_count=1,
        timeout_seconds=1.0,
    )
    measured = [
        obs for obs in receipt["observations"] if not obs["excluded"] and obs["outcome"] == "success"
    ]
    assert measured
    assert max(obs["latency_ms"] for obs in measured) < 15.0
    assert receipt["concurrency"]["observed_overlap"] is True
    assert receipt["concurrency"]["observed_max_in_flight"] == 3
    assert receipt["validity"]["valid"] is True


def test_resource_samples_are_taken_while_requests_are_active():
    def _hold_op(_op: dict) -> None:
        time.sleep(0.03)

    receipt = bench.execute_pinned_workload(
        distribution=bench.DISTRIBUTION_WARM_SERIAL,
        declared_concurrency=1,
        warmup_count=1,
        timeout_seconds=1.0,
        execute=_hold_op,
    )
    measured = [obs for obs in receipt["observations"] if not obs["excluded"]]
    window_start = min(obs["start_monotonic"] for obs in measured)
    window_end = max(obs["end_monotonic"] for obs in measured)
    during = receipt["resources"]["during"]
    assert during
    assert any(window_start <= sample["sampled_monotonic"] <= window_end for sample in during)


def test_peak_rss_platform_units():
    from types import SimpleNamespace

    usage = SimpleNamespace(ru_maxrss=8192, ru_utime=1.0, ru_stime=0.5)
    with (patch.object(bench.resource_mod, "getrusage", return_value=usage),
          patch.object(bench, "_meminfo_bytes", return_value={}),
          patch.object(bench, "_pss_or_working_set_bytes", side_effect=lambda rss: rss)):
        for platform_name, expected in (("darwin", 8192), ("linux", 8192 * 1024)):
            with patch.object(bench.sys, "platform", platform_name):
                sample = bench.sample_resources()
            assert sample["process_rss_bytes"] == sample["process_pss_or_working_set_bytes"] == expected
            assert sample["cpu_seconds"] == 1.5


def test_swap_bytes_measure_consumption_not_capacity():
    receipt = bench.execute_pinned_workload(
        distribution=bench.DISTRIBUTION_WARM_SERIAL,
        declared_concurrency=1,
        warmup_count=1,
        timeout_seconds=1.0,
    )
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return
    parsed: dict[str, int] = {}
    for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
        name, _, rest = line.partition(":")
        token = rest.strip().split()
        if token:
            parsed[name] = int(token[0]) * 1024
    expected = parsed.get("SwapTotal", 0) - parsed.get("SwapFree", 0)
    assert receipt["resources"]["before"]["swap_bytes"] == expected
    assert receipt["resources"]["before"]["swap_bytes"] <= parsed.get("SwapTotal", 0)


def test_concurrent_receipt_invalid_when_overlap_or_inflight_mismatch():
    import bench_concurrent

    receipt = bench_concurrent.run_concurrent_receipt(
        declared_concurrency=3,
        warmup_count=1,
        timeout_seconds=1.0,
        executor_workers=1,
    )
    assert receipt["concurrency"]["declared_max_in_flight"] == 3
    assert receipt["concurrency"]["observed_max_in_flight"] == 1
    assert receipt["concurrency"]["declared_overlap"] is True
    assert receipt["concurrency"]["observed_overlap"] is False
    assert receipt["concurrency"]["matches_declaration"] is False
    assert receipt["validity"]["valid"] is False
    reasons = receipt["validity"]["invalid_reasons"]
    assert "observed_max_in_flight_mismatch" in reasons
    assert "observed_overlap_mismatch" in reasons


def test_phase15_reports_are_separate_synthetic_receipts():
    import bench_concurrent

    expected_sha, expected_clean = bench._git_identity()
    latest_before = {
        path: path.read_bytes() if path.exists() else None
        for path in (LATEST_JSON, WARM_LATEST_JSON)
    }
    with TemporaryDirectory() as directory:
        warm_path, concurrent_path = (Path(directory) / p.name for p in (WARM_REPORT, CONCURRENT_REPORT))
        with (patch.object(bench, "PHASE15_S4_WARM_REPORT", warm_path),
              patch.object(bench, "PHASE15_S4_CONCURRENT_REPORT", concurrent_path)):
            assert bench_concurrent.emit_phase15_s4_receipts() == (warm_path, concurrent_path)
        warm, concurrent = (json.loads(p.read_text(encoding="utf-8")) for p in (warm_path, concurrent_path))
    _assert_receipt_abi(warm, distribution="warm-serial", declared_concurrency=1)
    _assert_receipt_abi(
        concurrent,
        distribution="concurrent",
        declared_concurrency=concurrent["concurrency"]["declared_max_in_flight"],
    )
    assert concurrent["concurrency"]["declared_max_in_flight"] >= 2
    assert warm["distributions"][0]["name"] == "warm-serial"
    assert concurrent["distributions"][0]["name"] == "concurrent"
    assert warm["raw_artifacts"]["result_digest"] != concurrent["raw_artifacts"]["result_digest"]
    for receipt in (warm, concurrent):
        assert receipt["identity"]["repository_sha"] == expected_sha
        assert receipt["identity"]["clean_tree"] is expected_clean
    for path, before in latest_before.items():
        assert (path.read_bytes() if path.exists() else None) == before


def test_phase15_write_does_not_relabel_historical_latest():
    latest_before = LATEST_JSON.read_bytes() if LATEST_JSON.exists() else None
    warm_latest_before = WARM_LATEST_JSON.read_bytes() if WARM_LATEST_JSON.exists() else None
    receipt = bench.execute_pinned_workload(
        distribution=bench.DISTRIBUTION_WARM_SERIAL,
        declared_concurrency=1,
        warmup_count=1,
        timeout_seconds=1.0,
    )
    with TemporaryDirectory() as directory:
        target = Path(directory) / "phase15-s4-warm.write-test.json"
        bench.write_phase15_s4_receipt(receipt, target)
        assert target.is_file()
        assert json.loads(target.read_text(encoding="utf-8"))["schema"] == CAP006_SCHEMA
        if latest_before is not None:
            assert LATEST_JSON.read_bytes() == latest_before
        if warm_latest_before is not None:
            assert WARM_LATEST_JSON.read_bytes() == warm_latest_before


def _main() -> int:
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failures = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(fns) - failures}/{len(fns)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_main())
