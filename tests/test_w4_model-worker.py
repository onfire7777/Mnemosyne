"""Model-backed write worker: transient failures never lose source coverage."""

import json
import os
import subprocess
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from mnemosyne.experience.integration import configure_learning
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.hosts import project_memory
from mnemosyne.providers.bounded_command import run_bounded_command
from tests.e2e_mnemosyne.harness import create_sqlite_engine
from tests.test_bounded_command import _assert_exited, _python

_CHECKS = ('entailed', 'preserves_negation', 'preserves_time', 'preserves_attribution', 'no_added_detail')


def _claim(span, predicate='prefers'):
    words = span['quote'].rstrip('.').split()
    return {'span': span, 'subject': 'user', 'predicate': predicate, 'object': ' '.join(words[2:]),
            'subject_quote': words[0], 'predicate_quote': words[1], 'object_quote': ' '.join(words[2:]),
            'epistemic_class': 'direct_user'}


def _approve(item):
    return {key: True for key in _CHECKS} | {'support_spans': item['source_spans'], 'reason': 'ok'}


def _runtime(tmp_path, proposer, reviewer):
    engine = create_sqlite_engine(tmp_path)
    configure_learning(engine, semantic_proposer=proposer, semantic_reviewer=reviewer, defer_semantic_review=True)
    return engine, LearningRuntime(engine)


def _drain(runtime, path, monkeypatch, *, ticks=12, step=4000):
    now = [1000.0]
    monkeypatch.setattr(project_memory.time, 'time', lambda: now[0])
    for _ in range(ticks):
        report = project_memory.advance_project_memory(runtime, 't', 'u', path, provider_limit=8)
        if report['provider_pending'] == 0:
            return report
        now[0] += step
    return report


def test_transient_batch_review_failure_rereviews_the_same_window(tmp_path, monkeypatch):
    log, failed = [], []

    def proposer(payload):
        log.append(('propose', payload['coverage']['offset'], len(payload['clauses'])))
        return {'claims': [_claim(span) for span in payload['clauses']], 'coverage_complete': True}

    class Reviewer:
        def review_memory_entailments(self, payload):
            if not failed:
                failed.append(True)
                raise TimeoutError('transient')
            return {'reviews': [_approve(item) for item in payload['items']]}

        def review_memory_entailment(self, payload):
            return _approve(payload)

    engine, runtime = _runtime(tmp_path, proposer, Reviewer())
    runtime.observe_turn('t', 'u', 's1', ' '.join(
        # The number is last: since w3/belief-semantics, "trail number 0 near X" vs "... 1 near X" conflict.
        f'I adore the quiet mountain trail near our cabin, number {i}.' for i in range(24)), 'ok')
    report = _drain(runtime, tmp_path / 'pm.json', monkeypatch)
    assert report['provider_pending'] == 0 and report['provider_dead'] == 0
    assert [offset for kind, offset, _ in log].count(0) == 2
    rows = [row for row in engine.export_tenant('t')['assertions'] if row['predicate'] == 'prefers']
    assert Counter(row['status'] for row in rows)['active'] == 24


def _stub_runtime(sources, outcome, error_type='HTTPError'):
    episode = {'id': 'episode', 'user_id': 'owner', 'status': 'open', 'source_cids': sources}
    calls = []

    def project(tenant, row, *, provider_cids, provider_cursors=None):
        if not provider_cids:
            return [{'source_cid': cid, 'provider_pending': True} for cid in row['source_cids']]
        cid = next(iter(provider_cids))
        calls.append(cid)
        if outcome(cid):
            return [{'source_cid': cid, 'created_count': 1}]
        return [{'source_cid': cid, 'rejected': [{'reason': 'provider_failed', 'error_type': error_type}]}]
    runtime = SimpleNamespace(writer=SimpleNamespace(read=lambda _: {'episodes': {'episode': episode}}),
                              _project_episode_memory=project)
    return runtime, calls


def _tick(runtime, path, now, monkeypatch):
    monkeypatch.setattr(project_memory.time, 'time', lambda: now)
    return project_memory.advance_project_memory(runtime, 'tenant', 'owner', path, provider_limit=8)


def test_provider_outage_trips_circuit_and_dead_letters_revive_on_recovery(tmp_path, monkeypatch):
    up = [False]
    runtime, calls = _stub_runtime(['a', 'b', 'c'], lambda cid: up[0])
    path, now = tmp_path / 'pm.json', 1000.0
    report = _tick(runtime, path, now, monkeypatch)
    while report['provider_dead'] < 3:
        before = len(calls)
        now += 300
        report = _tick(runtime, path, now, monkeypatch)
        assert len(calls) - before <= 1
    assert report['provider_circuit_open'] == 'provider_failed:HTTPError'
    up[0] = True
    for _ in range(2):
        now += 300
        report = _tick(runtime, path, now, monkeypatch)
    assert report['provider_dead'] == 0 and report['provider_pending'] == 0
    assert len(json.loads(path.read_text())['provider_completed']) == 3


def test_provider_wide_refusal_spends_no_source_budget_and_is_probed_with_backoff(tmp_path, monkeypatch):
    from urllib.error import HTTPError

    from mnemosyne.semantic_memory import provider_error_type

    refusal = provider_error_type(HTTPError('https://provider.example/v1', 402, 'Payment Required', None, None))
    assert refusal == 'HTTPError-402' and provider_error_type(ValueError('bad json')) == 'ValueError'
    up = [False]
    runtime, calls = _stub_runtime(['a', 'b', 'c'], lambda cid: up[0], error_type=refusal)
    path, now = tmp_path / 'pm.json', 1000.0
    for _ in range(300):  # a day of one-minute ticks with the account refusing every call
        report = _tick(runtime, path, now, monkeypatch)
        now += 300
    state = json.loads(path.read_text())
    assert report['provider_dead'] == 0 and report['provider_pending'] == 3
    assert report['provider_circuit_open'] == 'provider_failed:HTTPError-402' and report['provider_down_since']
    assert all(item['attempts'] == 0 and 'revivals' not in item for item in state['provider_queue'].values())
    assert len(calls) < 40  # hourly probes, not one refused call per tick
    up[0] = True
    for _ in range(14):
        now += 300
        report = _tick(runtime, path, now, monkeypatch)
    state = json.loads(path.read_text())
    assert len(state['provider_completed']) == 3 and 'provider_down' not in state
    assert 'provider_circuit_open' not in report


def test_source_that_always_fails_dies_for_good_after_max_revivals(tmp_path, monkeypatch):
    runtime, calls = _stub_runtime(['a', 'b', 'c'], lambda cid: cid != 'b')
    path, now = tmp_path / 'pm.json', 1000.0
    for _ in range(400):
        _tick(runtime, path, now, monkeypatch)
        now += 300
    state = json.loads(path.read_text())
    assert len(state['provider_completed']) == 2 and not state['provider_queue']
    [dead] = state['provider_dead'].values()
    assert dead['source_cid'] == 'b' and dead['revivals'] == project_memory.MAX_REVIVALS
    assert calls.count('b') == (project_memory.MAX_REVIVALS + 1) * project_memory.MAX_ATTEMPTS


def test_growing_coverage_cursor_never_exceeds_provider_budget_or_dead_letters(tmp_path, monkeypatch):
    sizes, counter = [], iter(range(10**6))

    def proposer(payload):
        sizes.append(len(json.dumps(payload, ensure_ascii=False).encode('utf-8')))
        claims = []
        for span in payload['clauses'] * 2:
            n = next(counter)
            claims.append(_claim(span, predicate=f'notes_{n}') | {
                'object': f'{n} ' + 'x' * 490, 'epistemic_class': 'inferred_proposal'})
        return {'claims': claims[:32], 'coverage_complete': False}

    engine, runtime = _runtime(tmp_path, proposer, lambda payload: {'reviews': []} if 'items' in payload else {})
    runtime.observe_turn('t', 'u', 's1', ' '.join(
        f'I really want the deployment pipeline for service number {i} to keep its nightly canary stage enabled.'
        for i in range(20)), 'ok')
    report = _drain(runtime, tmp_path / 'pm.json', monkeypatch, ticks=80)
    assert report['provider_pending'] == 0 and report['provider_dead'] == 0
    assert sizes and max(sizes) <= 16384


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group path")
def test_posix_timeout_kills_grandchild(tmp_path):
    pid_file = tmp_path / 'grandchild.pid'
    code = ("import pathlib, subprocess, sys, time; "
            "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid)); time.sleep(30)")
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded_command(_python(code), b'', timeout_seconds=2, max_stdout_bytes=128)
    _assert_exited(pid_file)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group path")
def test_posix_leader_answer_is_returned_while_helper_holds_stdout(tmp_path):
    pid_file = tmp_path / 'pipe-holder.pid'
    code = ("import pathlib, subprocess, sys; "
            "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid)); print('{{\"ok\": 1}}')")
    started = time.monotonic()
    result = run_bounded_command(_python(code), b'', timeout_seconds=10, max_stdout_bytes=128)
    assert time.monotonic() - started < 5
    assert result.returncode == 0 and result.stdout == b'{"ok": 1}\n'
    _assert_exited(pid_file)


def test_command_adapters_reject_oversized_output_and_keep_error_messages(tmp_path):
    from mnemosyne.consolidation import _run_json_command_raw
    from mnemosyne.retrieval import CommandMediaEmbeddingProvider, _run_json_command

    flood = _python("import sys; sys.stdout.write('x' * (2 * 1024 * 1024))")
    with pytest.raises(ValueError, match='exceeded 1 MiB'):
        _run_json_command_raw(flood, {}, timeout_seconds=10, provider_name='summarizer')
    with pytest.raises(ValueError, match='exceeded 1 MiB'):
        _run_json_command(flood, {}, timeout_seconds=10, role='reranker')
    with pytest.raises(ValueError, match='exceeded 1 MiB'):
        CommandMediaEmbeddingProvider(flood).embed_media(b'x', media_type='image/png', modality='image')
    failing = _python("import sys; sys.stderr.write('boom'); raise SystemExit(3)")
    with pytest.raises(ValueError, match='summarizer failed: boom'):
        _run_json_command_raw(failing, {}, timeout_seconds=10, provider_name='summarizer')
    with pytest.raises(ValueError, match='reranker command failed: boom'):
        _run_json_command(failing, {}, timeout_seconds=10, role='reranker')
    with pytest.raises(TimeoutError, match='summarizer timed out'):
        _run_json_command_raw(_python('import time; time.sleep(5)'), {}, timeout_seconds=0.5,
                              provider_name='summarizer')
    echo = _python("import json, sys; json.dump({'ok': json.load(sys.stdin)['v']}, sys.stdout)")
    assert _run_json_command_raw(echo, {'v': 1}, timeout_seconds=10, provider_name='summarizer') == {'ok': 1}
    assert _run_json_command(echo, {'v': 2}, timeout_seconds=10, role='reranker') == {'ok': 2}
