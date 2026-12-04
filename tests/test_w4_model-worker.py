"""Model-backed write worker: transient failures never lose source coverage."""

from collections import Counter

from mnemosyne.experience.integration import configure_learning
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.hosts import project_memory
from tests.e2e_mnemosyne.harness import create_sqlite_engine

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
        f'I adore the quiet mountain trail number {i} near our cabin.' for i in range(24)), 'ok')
    report = _drain(runtime, tmp_path / 'pm.json', monkeypatch)
    assert report['provider_pending'] == 0 and report['provider_dead'] == 0
    assert [offset for kind, offset, _ in log].count(0) == 2
    rows = [row for row in engine.export_tenant('t')['assertions'] if row['predicate'] == 'prefers']
    assert Counter(row['status'] for row in rows)['active'] == 24
