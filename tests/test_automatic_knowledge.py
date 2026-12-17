from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import pytest

from mnemosyne.answering import AnswerReadContext
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.knowledge_maintenance import KnowledgeMaintenanceWorker, read_knowledge_context
from mnemosyne.models import Assertion, Evidence, utc_now
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=['local', 'sqlite'])
def engine(request, tmp_path):
    return LocalMemoryEngine(store_path=tmp_path/'memory.json') if request.param == 'local' else SqliteEngine(tmp_path/'sqlite')


@pytest.fixture
def context():
    return AnswerReadContext('tenant', user_id='alice', role='agent', source_trust_tier=1)


def fact(engine, text, predicate, value, *, user='alice', entity='Atlas', cid=None, **kw):
    ev = Evidence('tenant', user, 'user', 'chat', text, trust_tier=1, cid=cid)
    cid = engine.append_evidence(ev)
    row = Assertion('tenant', entity, predicate, value, user_id=user, status='active',
        source_evidence_cids=[cid], trust_tier=1, calibration={
            'projection_kind': 'direct_user', 'epistemic_class': 'direct_user',
            'source_spans': [{'cid': cid, 'start': 0, 'end': len(text), 'quote': text}],
            **kw})
    engine.upsert_assertion(row)
    return cid, row


def seed(engine):
    a = fact(engine, 'Atlas runs Debian.', 'runs', 'Debian')
    b = fact(engine, 'Atlas hosts our deployment service.', 'hosts', 'deployment service')
    return a, b


def test_automatic_topic_is_compact_cited_current_and_quiet(engine, context):
    seed(engine)
    worker = KnowledgeMaintenanceWorker(engine, context)
    report = worker.run_once()
    assert report['created'] == 1
    pages = read_knowledge_context(engine, context, 'What do we know about Atlas?')
    assert len(pages) == 1
    assert 'Atlas runs Debian.' in pages[0]['text']
    assert len(pages[0]['claims']) == 2
    assert all(c['spans'] for c in pages[0]['claims'])
    assert worker.run_once()['unchanged'] == 1
    assert read_knowledge_context(engine, replace(context, user_id='bob'), 'Atlas') == []


def test_automatic_page_withdrawal_applies_to_warm_context(engine, context):
    seed(engine)
    KnowledgeMaintenanceWorker(engine, context).run_once()
    assert read_knowledge_context(engine, context, 'Atlas')
    page, = engine.knowledge_page_list('tenant', user_id='alice')
    engine.knowledge_page_update(replace(page, access_policy={'allow_principals': ['bob']}))
    assert not read_knowledge_context(engine, context, 'Atlas')
    fact(engine, 'Atlas moved to Seattle.', 'moved to', 'Seattle')
    KnowledgeMaintenanceWorker(engine, context).run_once()
    assert not read_knowledge_context(engine, context, 'Atlas')
    stored = engine.knowledge_page_get('tenant', page.page_id, validate_custody=False)
    assert stored.access_policy == {'allow_principals': ['bob']}


def test_corrected_source_never_injected_before_or_after_refresh(engine, context):
    seed(engine)
    worker = KnowledgeMaintenanceWorker(engine, context)
    worker.run_once()
    fact(engine, 'Atlas runs Fedora.', 'runs', 'Fedora')
    assert read_knowledge_context(engine, context, 'Atlas') == []
    report = worker.run_once()
    assert report['updated'] == 1
    page = read_knowledge_context(engine, context, 'Atlas')[0]
    assert 'Fedora' in page['text'] and 'Debian' not in page['text']


def test_erasure_blocks_read_and_regeneration(engine, context):
    first, second = seed(engine)
    worker = KnowledgeMaintenanceWorker(engine, context)
    worker.run_once()
    engine.forget('tenant', first[0])
    assert read_knowledge_context(engine, context, 'Atlas') == []
    worker.run_once()
    pages = read_knowledge_context(engine, context, 'Atlas')
    assert all('Debian' not in p['text'] for p in pages)
    engine.forget('tenant', second[0])
    worker.run_once()
    assert read_knowledge_context(engine, context, 'Atlas') == []


def test_bounded_scan_resumes_without_invalidating_existing_views(engine, context):
    seed(engine)
    worker = KnowledgeMaintenanceWorker(engine, context, scan_batch=1)
    assert worker.run_once()['created'] == 0
    assert worker.run_once()['created'] == 0
    reports = [worker.run_once() for _ in range(4)]
    assert sum(r['created'] for r in reports) == 1
    assert len(read_knowledge_context(engine, context, 'Atlas')) == 1
    assert worker.run_once()['unchanged'] == 1


def test_expiry_and_forged_quote_are_not_republished(engine, context):
    seed(engine)
    worker = KnowledgeMaintenanceWorker(engine, context)
    worker.run_once()
    cids = read_knowledge_context(engine, context, 'Atlas')[0]['source_evidence_cids']
    for cid in cids:
        engine.update_evidence_metadata('tenant', cid, {'expires_at': (utc_now()-timedelta(seconds=1)).isoformat()})
    assert read_knowledge_context(engine, context, 'Atlas') == []
    worker.run_once()
    assert read_knowledge_context(engine, context, 'Atlas') == []


def test_two_workers_publish_only_one_current_topic(engine, context):
    seed(engine)
    workers = [KnowledgeMaintenanceWorker(engine, context) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda worker: worker.run_once(), workers))
    pages = engine.knowledge_page_list('tenant', tags=['automatic-knowledge'])
    assert len(pages) == 1
    assert len(read_knowledge_context(engine, context, 'Atlas')) == 1


def test_checkpoint_survives_one_shot_workers_without_caching_prose(engine, context, tmp_path):
    import json
    seed(engine)
    checkpoint = tmp_path/'maintenance.json'
    reports = [KnowledgeMaintenanceWorker(engine, context, scan_batch=1,
               checkpoint_path=checkpoint).run_once() for _ in range(7)]
    assert sum(report['created'] for report in reports) == 1
    stored = checkpoint.read_text()
    assert 'Atlas' not in stored and 'Debian' not in stored and 'alice' not in stored
    assert json.loads(stored)['schema']
    assert len(read_knowledge_context(engine, context, 'Atlas')) == 1


def test_erasure_scrubs_stored_title_body_claims_and_regeneration(engine, context):
    a, b = seed(engine)
    worker = KnowledgeMaintenanceWorker(engine, context)
    worker.run_once()
    engine.forget('tenant', a[0])
    pages = engine.knowledge_page_list('tenant', tags=['automatic-knowledge'], status='all')
    assert all('Debian' not in str(page.to_dict()) for page in pages)
    assert all('Atlas' not in str(page.to_dict()) for page in pages)
    worker.run_once()
    assert read_knowledge_context(engine, context, 'Atlas')[0]['claims'][0]['text'] == b[1].calibration['source_spans'][0]['quote']
    engine.forget('tenant', b[0])
    worker.run_once()
    assert all('Atlas' not in str(page.to_dict()) for page in engine.knowledge_page_list('tenant', status='all'))


def test_recurrent_questions_prioritize_real_facts_without_becoming_facts(engine, context):
    fact(engine, 'Atlas runs Debian.', 'runs', 'Debian')
    for question in ('What is running on Atlas?', 'Tell me more about Atlas?'):
        engine.append_evidence(Evidence('tenant', 'alice', 'user', 'chat', question, trust_tier=1))
    assert KnowledgeMaintenanceWorker(engine, context).run_once()['created'] == 1
    page = read_knowledge_context(engine, context, 'Atlas')[0]
    assert len(page['claims']) == 1 and '?' not in page['text']


def test_archived_topic_is_not_automatically_regenerated(engine, context):
    seed(engine)
    worker = KnowledgeMaintenanceWorker(engine, context)
    worker.run_once()
    page = read_knowledge_context(engine, context, 'Atlas')[0]
    engine.knowledge_page_archive('tenant', page['page_id'])
    fact(engine, 'Atlas has 32 GB RAM.', 'has_ram', '32 GB')
    assert worker.run_once()['created'] == 0
    assert not read_knowledge_context(engine, context, 'Atlas')


def test_related_topics_update_after_archive_and_duplicate_merge(engine, context):
    import copy
    fact(engine, 'Atlas deploys Borealis.', 'deploys', 'Borealis', entity_mentions=['Atlas', 'Borealis'])
    fact(engine, 'Atlas runs Debian.', 'runs', 'Debian')
    fact(engine, 'Borealis hosts the dashboard.', 'hosts', 'dashboard', entity='Borealis')
    worker = KnowledgeMaintenanceWorker(engine, context)
    worker.run_once()
    worker.run_once()
    pages = engine.knowledge_page_list('tenant', tags=['automatic-knowledge'])
    assert len(pages) == 2
    atlas = next(p for p in pages if p.title == 'Atlas')
    borealis = next(p for p in pages if p.title == 'Borealis')
    assert borealis.path in atlas.content_markdown
    duplicate = copy.deepcopy(atlas)
    duplicate.page_id = 'kp-duplicate'
    duplicate.path = 'topics/duplicate'
    engine.knowledge_page_create(duplicate)
    assert worker.run_once()['merged'] == 1
    assert len(engine.knowledge_page_list('tenant', tags=['automatic-knowledge'])) == 2
    engine.knowledge_page_archive('tenant', borealis.page_id)
    worker.run_once()
    atlas = next(p for p in engine.knowledge_page_list('tenant', tags=['automatic-knowledge']) if p.title == 'Atlas')
    assert borealis.path not in atlas.content_markdown


def test_tampered_projection_cannot_become_grounded_memory(engine, context):
    seed(engine)
    worker = KnowledgeMaintenanceWorker(engine, context)
    worker.run_once()
    page = engine.knowledge_page_list('tenant', tags=['automatic-knowledge'])[0]
    page.maintenance['claims'][0]['text'] = 'Atlas has a made-up password.'
    engine.knowledge_page_update(page, expected_version=page.version)
    assert read_knowledge_context(engine, context, 'Atlas') == []
    assert engine.knowledge_page_get('tenant', page.page_id).status == 'stale'


def test_separate_sqlite_connections_publish_atomically(tmp_path, context):
    location = tmp_path/'parallel'
    first, second = SqliteEngine(location), SqliteEngine(location)
    seed(first)
    workers = [KnowledgeMaintenanceWorker(e, context) for e in (first, second)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda worker: worker.run_once(), workers))
    assert len(read_knowledge_context(first, context, 'Atlas')) == 1
    assert len(first.knowledge_page_list('tenant', tags=['automatic-knowledge'])) == 1


def test_raw_repo_paths_without_durable_decisions_or_failure_modes_do_not_create_pages(engine, context):
    for path in ('src/mnemosyne/context_composer.py', 'tests/foo.py', './bar/baz.py', 'schema.sql'):
        fact(engine, f'{path} handles requests in mnemosyne.', 'handles', 'requests in mnemosyne', entity=path)
        fact(engine, f'{path} requires pytest.', 'requires', 'pytest', entity=path)
        fact(engine, f'{path} configuration port.', 'configuration.port', '8080', entity=path,
             epistemic_class='observed_tool', projection_kind='project_observation', observation_kind='configuration')
    for q in ('What does src/mnemosyne/context_composer.py do?', 'How is src/mnemosyne/context_composer.py tested?'):
        engine.append_evidence(Evidence('tenant', 'alice', 'user', 'chat', q, trust_tier=1))
    report = KnowledgeMaintenanceWorker(engine, context).run_once()
    assert report['created'] == 0
    assert engine.knowledge_page_list('tenant', tags=['automatic-knowledge']) == []


def test_raw_repo_paths_with_durable_decisions_or_failure_modes_create_and_invalidate_pages(engine, context):
    fact(engine, 'src/mnemosyne/context_composer.py decided to use compact handles.', 'decided',
         'to use compact handles', entity='src/mnemosyne/context_composer.py')
    pitfall_cid, _ = fact(engine, 'tests/foo.py pitfalls include shared cache.', 'pitfalls',
                          'shared cache', entity='tests/foo.py')
    fact(engine, 'tests/foo.py runs in CI.', 'runs', 'in CI', entity='tests/foo.py')
    # Noise path topics should not starve real entity pages even with max_batch=3
    fact(engine, 'src/mnemosyne/noisy.py uses helper.', 'uses', 'helper', entity='src/mnemosyne/noisy.py')
    fact(engine, 'src/mnemosyne/noisy.py calls util.', 'calls', 'util', entity='src/mnemosyne/noisy.py')
    seed(engine)

    worker = KnowledgeMaintenanceWorker(engine, context, max_batch=3)
    report = worker.run_once()
    assert report['created'] == 3
    pages = {p.title: p for p in engine.knowledge_page_list('tenant', tags=['automatic-knowledge'], status='active')}
    assert set(pages) == {'src/mnemosyne/context_composer.py', 'tests/foo.py', 'Atlas'}
    assert '## Decisions' in pages['src/mnemosyne/context_composer.py'].content_markdown
    assert '## Known failure modes' in pages['tests/foo.py'].content_markdown

    # Retracting the durable failure mode invalidates the raw-path page even if a non-durable fact remains.
    engine.forget('tenant', pitfall_cid)
    worker.run_once()
    foo_page = engine.knowledge_page_get('tenant', pages['tests/foo.py'].page_id)
    assert foo_page.status == 'stale'
    assert read_knowledge_context(engine, context, 'tests foo') == []


def test_read_knowledge_context_idf_and_title_coverage_rejects_mnemosyne_path_pollution(engine, context):
    seed(engine)
    for path in (
        'src/mnemosyne/context_composer.py',
        'src/mnemosyne/retrieval.py',
        'src/mnemosyne/pipeline.py',
        'mnemosyne/foo',
    ):
        fact(engine, f'{path} decided on streaming in mnemosyne.', 'decided',
             'on streaming in mnemosyne', entity=path)
    # Also seed another user's mnemosyne pages to ensure IDF is user-scoped.
    for idx in range(5):
        fact(engine, f'src/mnemosyne/bob_{idx}.py decided on bob.', 'decided', 'on bob',
             user='bob', entity=f'src/mnemosyne/bob_{idx}.py')

    assert KnowledgeMaintenanceWorker(engine, context).run_once()['created'] == 5
    bob_ctx = replace(context, user_id='bob')
    assert KnowledgeMaintenanceWorker(engine, bob_ctx).run_once()['created'] == 5

    assert read_knowledge_context(engine, context, 'Fix recall bug in mnemosyne') == []
    assert read_knowledge_context(engine, context, 'mnemosyne recall') == []
    assert read_knowledge_context(engine, context, 'mnemosyne') == []

    assert [p['title'] for p in read_knowledge_context(engine, context, 'Atlas')] == ['Atlas']
    assert [p['title'] for p in read_knowledge_context(engine, context, 'What do we know about Atlas?')] == ['Atlas']
    assert [p['title'] for p in read_knowledge_context(engine, context, 'context composer')] == ['src/mnemosyne/context_composer.py']
    assert [p['title'] for p in read_knowledge_context(engine, context, 'mnemosyne foo')] == ['mnemosyne/foo']


def test_read_knowledge_context_single_path_page_and_hashing_vs_real_semantic_gating(engine, context):
    from mnemosyne.hosts.query_embedding import ScopedQueryEmbeddingProvider
    from mnemosyne.retrieval import HashingEmbeddingProvider

    fact(engine, 'mnemosyne/foo decided on compact format.', 'decided', 'on compact format', entity='mnemosyne/foo')
    assert KnowledgeMaintenanceWorker(engine, context).run_once()['created'] == 1

    # Single-page corpus still rejects partial generic token match on raw repo path.
    assert read_knowledge_context(engine, context, 'mnemosyne') == []
    assert read_knowledge_context(engine, context, 'Fix recall bug in mnemosyne') == []
    assert [p['title'] for p in read_knowledge_context(engine, context, 'mnemosyne foo')] == ['mnemosyne/foo']

    # Wrapped HashingEmbeddingProvider must not enable semantic-only rescue.
    engine.adapters = replace(engine.adapters, embedding=ScopedQueryEmbeddingProvider(HashingEmbeddingProvider(dims=256)))
    fact(engine, 'Atlas uses NATS.', 'uses', 'NATS')
    fact(engine, 'Atlas runs Debian.', 'runs', 'Debian')
    assert KnowledgeMaintenanceWorker(engine, context).run_once()['created'] == 1
    assert read_knowledge_context(engine, context, 'Fix recall bug in mnemosyne') == []

    # Non-hashing semantic provider rescues >= 0.45 cosine and rejects < 0.45.
    class SemanticProvider:
        name, dims = 'test-semantic', 3

        def embed_sensitive(self, text):
            if 'NATS' in text or 'messaging' in text:
                return [1.0, 0.0, 0.0]
            if 'low' in text:
                return [0.2, 0.2, 0.96]
            return [0.0, 1.0, 0.0]

    engine.adapters = replace(engine.adapters, embedding=SemanticProvider())
    KnowledgeMaintenanceWorker(engine, context).run_once()
    assert [p['title'] for p in read_knowledge_context(engine, context, 'What powers messaging?')] == ['Atlas']
    assert read_knowledge_context(engine, context, 'unrelated low similarity query') == []


def test_short_segment_raw_paths_and_body_overlap_gating_and_slash_entities(engine, context):
    # Legitimate slash/brand entities still create Knowledge Pages when non-raw.
    for entity in ('CI/CD', 'TCP/IP', 'macOS/Linux', 'React/Next.js', 'TypeScript/Node.js', 'Angular.js'):
        fact(engine, f'{entity} runs reliably.', 'runs', 'reliably', entity=entity)
        fact(engine, f'{entity} uses standard tooling.', 'uses', 'standard tooling', entity=entity)
    assert KnowledgeMaintenanceWorker(engine, context).run_once()['created'] == 6
    for entity in ('CI/CD', 'TCP/IP', 'macOS/Linux', 'React/Next.js', 'TypeScript/Node.js', 'Angular.js'):
        assert [p['title'] for p in read_knowledge_context(engine, context, entity)] == [entity]

    # Short-segment raw paths (mnemosyne/a, ./c/d.py) with durable decisions still require multi-term match.
    fact(engine, 'mnemosyne/a decided on compact output.', 'decided', 'on compact output', entity='mnemosyne/a')
    fact(engine, './c/d.py decided on strict parsing.', 'decided', 'on strict parsing', entity='./c/d.py')
    fact(engine, 'src/mnemosyne/a.py decided to fix timeouts in mnemosyne.', 'decided',
         'to fix timeouts in mnemosyne', entity='src/mnemosyne/a.py')
    fact(engine, 'src/mnemosyne/context_composer.py decided on streaming in mnemosyne.', 'decided',
         'on streaming in mnemosyne', entity='src/mnemosyne/context_composer.py')
    fact(engine, 'src/mnemosyne/retrieval.py decided on dense scores in mnemosyne.', 'decided',
         'on dense scores in mnemosyne', entity='src/mnemosyne/retrieval.py')

    assert KnowledgeMaintenanceWorker(engine, context, max_batch=12).run_once()['created'] == 5
    titles = {p.title for p in engine.knowledge_page_list('tenant', tags=['automatic-knowledge'], status='active')}
    assert './c/d.py' in titles

    # Single-token / generic-verb overlap must NOT admit short-segment or body-overlap raw paths.
    assert read_knowledge_context(engine, context, 'mnemosyne') == []
    assert read_knowledge_context(engine, context, 'py') == []
    assert read_knowledge_context(engine, context, 'Fix recall bug in mnemosyne') == []

    # Specific queries targeting context_composer.py still succeed.
    assert [p['title'] for p in read_knowledge_context(engine, context, 'context composer')] == ['src/mnemosyne/context_composer.py']
    assert [p['title'] for p in read_knowledge_context(engine, context, 'context composer mnemosyne')] == ['src/mnemosyne/context_composer.py']


def test_related_topic_link_resolves_the_owners_page_not_another_owners_at_the_same_path(engine, context):
    from mnemosyne.knowledge_pages import KnowledgePage

    def topics(target):
        fact(target, 'Atlas deploys Borealis.', 'deploys', 'Borealis', entity_mentions=['Atlas', 'Borealis'])
        fact(target, 'Atlas runs Debian.', 'runs', 'Debian')
        fact(target, 'Borealis hosts the dashboard.', 'hosts', 'dashboard', entity='Borealis')
        worker = KnowledgeMaintenanceWorker(target, context)
        worker.run_once()
        worker.run_once()  # the second pass links the topics

    probe = LocalMemoryEngine()
    topics(probe)
    borealis = next(p for p in probe.knowledge_page_list('tenant', tags=['automatic-knowledge']) if p.title == 'Borealis')
    # Paths are unique per owner, so Bob may hold a page at the path Alice's view links to, written first.
    engine.knowledge_page_create(KnowledgePage(tenant_id='tenant', user_id='bob', path=borealis.path,
                                               title='Borealis', content_markdown='Bob page'))
    topics(engine)
    atlas = next(p for p in engine.knowledge_page_list('tenant', user_id='alice') if p.title == 'Atlas')
    assert borealis.path in atlas.content_markdown
    assert [p['title'] for p in read_knowledge_context(engine, context, 'Atlas runs Debian')] == ['Atlas']


@pytest.mark.parametrize("change", ["metadata", "retire", "privacy", "trust", "embedding", "segments"])
def test_failed_local_source_write_preserves_page_and_both_vector_indexes(change, monkeypatch, tmp_path, context):
    path = tmp_path / "store.json"
    with LocalMemoryEngine(path) as store:
        (cid, _), _ = seed(store)
        assert store.set_evidence_embedding("tenant", cid, [0, 1], space="m")
        assert store.set_evidence_segment_vectors("tenant", cid, [(0, 10, [0, 1])], space="m")
        assert KnowledgeMaintenanceWorker(store, context).run_once()["created"] == 1
        page = store.knowledge_page_list("tenant")[0]
        assert store.set_knowledge_page_embedding("tenant", page.page_id, [1, 0], space="m")
        page = store.knowledge_page_list("tenant")[0]
        before = store.export_all(), path.read_bytes()
        segments = store._segment_vectors.copy()
        vectors = store._item_embeddings.copy(), store._item_embedding_spaces.copy()
        write = {
            "metadata": lambda: store.update_evidence_metadata("tenant", cid, {"revoked": True}),
            "retire": lambda: store.retire_evidence("tenant", cid),
            "privacy": lambda: store.backfill_evidence_privacy("tenant", cid, ["email"]),
            "trust": lambda: store.retier_evidence_trust(
                "tenant", cid, 2, expected_trust_tier=1, actor="owner", source="review", reason="reassessed"),
            "embedding": lambda: store.set_evidence_embedding("tenant", cid, [1, 0], space="other"),
            "segments": lambda: store.set_evidence_segment_vectors("tenant", cid, [(3, 9, [1, 0])], space="m"),
        }[change]

        def fail(*args):
            raise OSError("replace failed")

        with monkeypatch.context() as patch:
            patch.setattr(type(path), "replace", fail)
            with pytest.raises(OSError, match="replace failed"):
                write()
        assert (store.export_all(), path.read_bytes()) == before
        assert store.knowledge_page_list("tenant") == [page]
        assert store._segment_vectors == segments
        assert (store._item_embeddings, store._item_embedding_spaces) == vectors
        assert write()


def test_source_embedding_model_change_preserves_verified_topic_until_revocation(engine, context):
    (cid, _), _ = seed(engine)
    worker = KnowledgeMaintenanceWorker(engine, context)
    assert worker.run_once()["created"] == 1
    page = engine.knowledge_page_list("tenant")[0]
    for space in ("first-model", "second-model"):
        assert engine.set_evidence_embedding("tenant", cid, [0, 1], space=space)
        assert engine.knowledge_page_list("tenant") == [page]
        assert worker.run_once()["unchanged"] == 1
    assert engine.retire_evidence("tenant", cid)
    assert read_knowledge_context(engine, context, "Atlas") == []


def test_claim_only_quotes_the_source_version_it_authorized(engine, context, monkeypatch):
    from mnemosyne.knowledge_maintenance import _claim

    cid, row = fact(engine, 'Atlas runs Fedora.', 'runs', 'Fedora')
    source = engine.get_evidence('tenant', cid)
    assert _claim(engine, context, row.to_dict())['spans'][0]['quote'] == source.content
    public = replace(source, content='Atlas runs Debian.')
    private = replace(source, access_policy={'allow_principals': ['bob']})
    versions = iter([public])
    monkeypatch.setattr(engine, 'get_evidence', lambda *a, **kw: next(versions, private))
    assert _claim(engine, context, row.to_dict()) is None
