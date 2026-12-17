from __future__ import annotations

from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eval.latency import bench
from mnemosyne import retrieval


@pytest.fixture
def workload(monkeypatch):
    # A repeated query exposes cache hits and request counters left over from warm-up.
    data = {"tenant": "t", "user": "reader", "corpus": [], "queries": [{"query": "When?"}]}
    service = Mock(embed_url="http://example.invalid/embed", health={})
    service.backend_kind.return_value = "fallback"
    service.counters.return_value = {"POST /embed": 100}
    client = Mock()
    client.search.return_value = {"hits": [{"id": "source"}]}
    post = Mock(return_value={"embedding": [1.0]})
    monkeypatch.setattr(bench, "load_dataset", lambda: data)
    monkeypatch.setattr(bench, "build_warm_tools", Mock(return_value=client))
    monkeypatch.setattr(bench, "WarmEmbeddingService", Mock(return_value=service))
    monkeypatch.setattr(retrieval, "_post_json", post)
    args = SimpleNamespace(clients=1, queries=3, embedding_model="fake", embedding_dims=1,
                           retrieval_timeout=1, model_load_timeout=1, force_fallback=True, reuse_service=None)
    return args, service, client, post


def test_standalone_latency_measures_every_query_including_repeats(workload):
    args, service, client, post = workload
    report = bench.run_bench(args)
    assert post.call_count == client.search.call_count == args.queries + 1  # one warm-up
    assert all(call.args[1]["input"] == "query: When?" for call in post.call_args_list)
    assert all(call.kwargs["user_id"] == "reader" for call in client.search.call_args_list)
    assert report["embedding_service"]["measured_successes"] == args.queries
    assert report["n_errors"] == 0
    service.stop.assert_called_once()


def test_warmup_or_prior_service_counts_cannot_mask_failed_calls(workload):
    args, _, client, post = workload
    post.side_effect = [{"embedding": [1.0]}, *[TimeoutError()] * args.queries]
    client.search.return_value = {"hits": []}
    report = bench.run_bench(args)
    assert report["n_errors"] == args.queries
    assert not report["embedding_service"]["proved_wired"]
    assert all("TimeoutError" in error and "no evidence" in error for error in report["errors"])
    assert all(not v["pass_loose"] and not v["pass_tight"] for v in report["verdicts"])
    assert "INVALID" in bench.render_markdown(report)


def test_service_and_temporary_store_released_on_setup_failure(workload):
    args, service, _, _ = workload
    service.start.side_effect = TimeoutError("service startup")
    with pytest.raises(TimeoutError, match="service startup"):
        bench.run_bench(args)
    service.stop.assert_called_once()
    assert not bench.build_warm_tools.call_args.args[0].parent.exists()


def test_a_slow_client_cannot_be_reentered_by_a_faster_worker(workload):
    args, _, slow, _ = workload
    args.clients = 2
    fast = Mock()
    bench.build_warm_tools.side_effect = [slow, fast]
    finished = Event()

    def pause_first_request(**kwargs):
        if slow.search.call_count == 2:  # first call is warm-up
            assert finished.wait(5)
        elif slow.search.call_count > 2:
            assert finished.is_set(), "overlapping writes to the slow store"
        return {"hits": [{}]}

    def finish_fast_requests(**kwargs):
        if fast.search.call_count == args.queries + 1:
            finished.set()
        return {"hits": [{}]}

    slow.search.side_effect = pause_first_request
    fast.search.side_effect = finish_fast_requests
    report = bench.run_bench(args)
    assert slow.search.call_count == fast.search.call_count == args.queries + 1
    assert report["n_errors"] == 0, report["errors"]
