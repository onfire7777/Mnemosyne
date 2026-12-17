"""Measured, source-bound local memory prediction adapters.

The adapter estimates task success. It cannot change factual memory, select a
procedure, or bypass any promotion gate. Training and held-out outcome evidence
are disjoint; activation remains revocable when either set loses custody.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from itertools import batched, groupby
from pathlib import Path

from mnemosyne._file_lock import exclusive_file_lock, publish_locked_text
from mnemosyne.experience.integration import build_learning_runtime
from mnemosyne.gate import GATING_CASE_ORIGINS, GateResult, answer_present
from mnemosyne.parametric_adapter import ADAPTER_KIND, score, train_logistic_adapter
from mnemosyne.experience.signals import reward
from mnemosyne.experience.candidates import EXCLUDED_SOURCES
from mnemosyne.retrieval import _citation_page, _dialogue_row, projection_sources_readable
from mnemosyne.security import is_write_tainted


_encode = json.JSONEncoder(sort_keys=True).encode


def _digest(value):
    return hashlib.sha256(_encode(value).encode()).hexdigest()


def _unverified(metadata):
    return (metadata.get('synthetic') or metadata.get('historical')
            or metadata.get('imported') or metadata.get('imported_from'))


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive_file_lock(path.parent / '.publish.lock'):
        publish_locked_text(path, payload)


class LocalMemoryTrainer:
    adapter_kind = ADAPTER_KIND

    def __init__(self, engine, artifact_root, protected_cases, *, backend='numpy'):
        self.engine = engine
        self.root = Path(artifact_root).resolve()
        self.protected_cases = protected_cases
        self.backend = backend

    def _cases(self):
        cases = self.protected_cases() if callable(self.protected_cases) else self.protected_cases
        return sorted((case for case in cases if case.protected and case.mode == 'active'
                       and case.origin in GATING_CASE_ORIGINS), key=lambda case: case.id)

    def _checked_episodes(self, tenant, rows):
        """Batch the source reads only. Every episode still proves its own permissions."""
        # A batch of long prompts would retain multiple copies of the input text.
        for large, batch in groupby(rows, key=lambda row: len(row.get('user_text') or '') > 8192):
            for group in batched(batch, 1 if large else 3):
                page = _citation_page(self.engine, tenant, 'main', (r.get('source_cids') for r in group), dialogue='user')
                for row in group:
                    yield row if self._eligible_episode(tenant, row, page) else None
                del page

    def _eligible_episode(self, tenant, row, page=None):
        if row.get('status') != 'resolved' or self._label(row) is None:
            return False
        page = self.engine if page is None else page
        owner = row.get('user_id')
        if owner is None:
            return False
        inputs, matched = [], False
        for cid in row.get('source_cids', ()):
            source = _dialogue_row(page, tenant, cid, 'main')
            if source is None or source.user_id != owner or source.retired_at is not None:
                return False
            meta = source.metadata
            provenance = meta.get('provenance', {})
            if (is_write_tainted(source.capability_tags) or meta.get('quarantine_reason')
                    or _unverified(meta) or not isinstance(provenance, dict) or _unverified(provenance)
                    or meta.get('origin') in {'imported', 'external', 'synthetic'}):
                return False
            # The assistant stays linked for erasure but supplies no training input.
            if source.actor != 'assistant':
                if source.trust_tier not in {0, 1}:
                    return False
                inputs.append(source.cid)
                if source.actor == 'user' and source.content == row.get('user_text'):
                    matched = True
        return matched and projection_sources_readable(
            page, inputs, tenant_id=tenant, branch='main',
            filt={'tenant_id': tenant, 'user_id': owner, 'principal': owner}, policy=self.engine.policy,
        )

    @staticmethod
    def _label(row):
        value = reward([s for s in row.get('signals', []) if s['kind'] in {'tests', 'verifier'}
                        and s.get('source') not in EXCLUDED_SOURCES])
        return None if value in (None, 0) else int(value > 0)

    def configuration_fingerprint(self):
        return _digest({'backend': self.backend, 'feature_space': self._feature_fingerprint()})

    def _feature_fingerprint(self):
        embedding = self.engine.adapters.embedding
        return _digest({'embedding_type': type(embedding).__module__ + '.' + type(embedding).__qualname__,
                        **{key: getattr(embedding, key, None) for key in ('name', 'model', 'model_name', 'dims', 'dimensions')}})

    def propose(self, tenant_id, lessons, procedures, source_ids, immutable_rails):
        allowed = set(source_ids)
        items = [item for item in [*lessons, *procedures] if item.id in allowed]
        ids = {eid for item in items for eid in item.source_episode_ids}
        state = build_learning_runtime(self.engine).writer.read(tenant_id)
        episodes = state['episodes']
        selected = (episodes[eid] for eid in sorted(ids & episodes.keys()))
        training = [row for row in self._checked_episodes(tenant_id, selected) if row]
        owners = {row['user_id'] for row in training}
        if len(owners) != 1:
            raise ValueError('Local training requires one source owner per adapter.')
        owner = next(iter(owners))
        self._require_labels(training, 'training')
        source_cids = {cid for row in training for cid in row['source_cids']}
        queries = {' '.join(row['user_text'].lower().split()) for row in training}
        independent = (
            row for eid, row in sorted(episodes.items()) if eid not in ids and row.get('user_id') == owner
            and row.get('status') == 'resolved' and not source_cids.intersection(row.get('source_cids', ()))
            and ' '.join(row.get('user_text', '').lower().split()) not in queries
        )
        heldout = [row for row in self._checked_episodes(tenant_id, independent) if row]
        self._require_labels(heldout, 'independent held-out evaluation')
        cases = self._cases()
        # A case's own query cannot double as an outcome training example.
        if queries.intersection(' '.join(case.query.lower().split()) for case in cases):
            raise ValueError('Training source overlaps protected evaluation query.')
        for case in cases:
            result = self.engine.retrieve(case.query, tenant_id=tenant_id, record_access=False,
                                          deep=case.tier != 'smoke', filt={'user_id': owner, 'principal': owner})
            for hit in result.hits:
                if case.expected_substring.strip() and case.expected_substring.lower() in hit.text.lower():
                    refs = {hit.id, *hit.provenance, *hit.metadata.get('source_evidence_cids', [])}
                    if refs.intersection(source_cids):
                        raise ValueError('Training source overlaps protected evaluation evidence.')
        features = self.engine.adapters.embedding.embed_many([e['user_text'] for e in training])
        model = train_logistic_adapter(features, [self._label(e) for e in training], backend=self.backend)
        model['provenance'] = {
            'tenant_id': tenant_id, 'user_id': owner, 'source_ids': sorted(allowed),
            'training_ids': [e['id'] for e in training], 'heldout_ids': [e['id'] for e in heldout],
            'episode_hashes': {e['id']: _digest(e) for e in training + heldout},
            'native_sources': {sid: _digest(state['artifacts'][sid]) for sid in allowed
                               if sid in state['artifacts']},
            'protected_hash': _digest([case.to_dict() for case in cases]),
            'feature_space': self._feature_fingerprint(),
            'reward_signal': 'external_only',
        }
        payload = _encode(model)
        key = hashlib.sha256(payload.encode()).hexdigest()
        _write(self.root / (key + '.json'), payload)
        return {'adapter_kind': self.adapter_kind, 'artifact_ref': key,
                'metrics': {'training_examples': len(training), 'heldout_examples': len(heldout),
                            'source_mutation_rate': 0.0},
                'metadata': {'reward_signal': 'external_only', 'monotonic_trust': True,
                             'eval_source_overlap': False, 'target_sink': 'parametric_adapter'}}

    @staticmethod
    def _require_labels(rows, name):
        if len(rows) < 4 or len({LocalMemoryTrainer._label(row) for row in rows}) < 2:
            raise ValueError(f'Local adapter requires at least four verified {name} outcomes with positive and negative labels.')

    def _load(self, ref, tenant):
        if not isinstance(ref, str) or not re.fullmatch('[0-9a-f]{64}', ref):
            raise ValueError('Invalid local adapter reference.')
        path = (self.root / (ref + '.json')).resolve()
        if path.parent != self.root:
            raise ValueError('Local adapter escaped artifact root.')
        raw = path.read_bytes()
        model = json.loads(raw)
        # New files already contain canonical JSON. Accept older formatting
        # only when re-encoding produces the same content address.
        matches = hashlib.sha256(raw).hexdigest() == ref or _digest(model) == ref
        if not matches or model['provenance']['tenant_id'] != tenant:
            raise ValueError('Local adapter identity or digest mismatch.')
        return model

    def _validate(self, model, state):
        p = model['provenance']
        if p['feature_space'] != self._feature_fingerprint():
            raise ValueError('Embedding feature space changed; retraining required.')
        cases = self._cases()
        if _digest([case.to_dict() for case in cases]) != p['protected_hash']:
            raise ValueError('Protected evaluation suite changed; reevaluation required.')
        # A changed or missing episode is a failed check, never a shorter evaluation.
        rows = (row if (row := state['episodes'].get(eid)) and _digest(row) == expected else {}
                for eid, expected in p['episode_hashes'].items())
        if not all(self._checked_episodes(p['tenant_id'], rows)):
            raise ValueError('Adapter outcome evidence changed or lost source custody.')
        # Native sources must still be active and admitted. Curated sources are
        # validated by the tier at proposal and do not exist in native storage.
        for sid in p['source_ids']:
            row = state['artifacts'].get(sid)
            if row and (row.get('erased') or row.get('state') != 'active' or not row.get('gate_passed')):
                raise ValueError('Adapter source artifact is no longer admitted.')
        for sid, expected in p['native_sources'].items():
            if _digest(state['artifacts'].get(sid)) != expected:
                raise ValueError('Adapter source artifact changed or was removed.')
        return cases

    def _protected_results(self, tenant, user, cases):
        passed, failed = [], []
        filt = {'user_id': user, 'agent_id': 'parametric-evaluator'}
        for case in cases:
            result = self.engine.retrieve(case.query, tenant_id=tenant,
                                          deep=case.tier != 'smoke', record_access=False, filt=filt)
            ok = answer_present(case.expected_substring, result.hits, abstained=result.abstained)
            (passed if ok else failed).append(case.id)
        return passed, failed

    def evaluate(self, artifact, provider, protected_cases):
        from mnemosyne.parametric import protected_suite_is_gating

        if not protected_suite_is_gating(protected_cases):
            raise ValueError('Active non-synthetic protected regression suite required.')
        model = self._load(provider['artifact_ref'], artifact.tenant_id)
        state = build_learning_runtime(self.engine).writer.read(artifact.tenant_id)
        self._validate(model, state)
        p = model['provenance']
        if _digest([case.to_dict() for case in sorted(protected_cases, key=lambda case: case.id)]) != p['protected_hash']:
            raise ValueError('Evaluation must run the complete protected suite.')
        heldout = [state['episodes'][eid] for eid in p['heldout_ids']]
        features = self.engine.adapters.embedding.embed_many([row['user_text'] for row in heldout])
        baseline_loss, candidate_loss = 0.0, 0.0
        for row, feature in zip(heldout, features, strict=True):
            label = self._label(row)
            receipts = row.get('receipt_ids', [])
            receipt = state['receipts'].get(receipts[-1], {}) if receipts else {}
            baseline = receipt.get('baseline_prediction')
            if baseline is None and not receipt.get('parametric_prediction'):
                baseline = receipt.get('raw_prediction')
            if baseline is None:
                raise ValueError('Held-out evaluation requires a retained pre-adapter prediction.')
            from mnemosyne.experience.runtime import calibrate_prediction
            predicted = calibrate_prediction(0.5 * baseline + 0.5 * score(model, feature), state)
            baseline = float(row['prediction'])
            baseline_loss += (baseline - label) ** 2
            candidate_loss += (predicted - label) ** 2
        improvement = (baseline_loss - candidate_loss) / len(heldout)
        passed, failed = self._protected_results(artifact.tenant_id, p['user_id'], protected_cases)
        gate = GateResult(artifact.id, not failed and improvement > 0.01,
                          list(failed), list(failed), passed, improvement, None)
        artifact.metrics.update(heldout_brier_improvement=improvement,
                                baseline_brier=baseline_loss / len(heldout),
                                candidate_brier=candidate_loss / len(heldout))
        return gate

    def _active_path(self, tenant, user):
        return self.root / 'active' / (_digest([tenant, user]) + '.json')

    def activate(self, artifact, provider):
        model = self._load(provider['artifact_ref'], artifact.tenant_id)
        state = build_learning_runtime(self.engine).writer.read(artifact.tenant_id)
        self._validate(model, state)
        if artifact.status != 'promoted':
            raise ValueError('Only a measured promoted adapter can activate.')
        _write(self._active_path(artifact.tenant_id, model['provenance']['user_id']),
               _encode({'artifact_id': artifact.id, 'artifact_ref': provider['artifact_ref'],
                        'tenant_id': artifact.tenant_id}))

    def _active(self, path, tenant, user, expected=None):
        active = json.loads(path.read_bytes())
        if expected is not None and (active['artifact_id'] != expected['artifact_id']
                                     or active['artifact_ref'] != expected['artifact_ref']):
            raise ValueError('Active adapter changed during prediction.')
        model = self._load(active['artifact_ref'], tenant)
        if active.get('tenant_id', tenant) != tenant or model['provenance']['user_id'] != user:
            raise ValueError('Local adapter owner mismatch.')
        return active, model

    def predict(self, tenant, user, query, baseline, *, state=None):
        path = self._active_path(tenant, user)
        if not path.exists():
            return None
        try:
            active, model = self._active(path, tenant, user)
            state = state or build_learning_runtime(self.engine).writer.read(tenant)
            cases = self._validate(model, state)
            if self._protected_results(tenant, user, cases)[1]:
                return None
            feature = self.engine.adapters.embedding.embed_many([query])[0]
            prediction = 0.5 * baseline + 0.5 * score(model, feature)
            if not math.isfinite(prediction):
                return None
            return {'artifact_id': active['artifact_id'], 'artifact_ref': active['artifact_ref'],
                    'prediction': prediction}
        except (ValueError, KeyError, OSError, TypeError):
            return None

    def rollback(self, artifact, reason, protected_cases=None):
        directory = self.root / 'active'
        if directory.is_dir():
            with exclusive_file_lock(directory / '.publish.lock'):
                for path in directory.glob('*.json'):
                    try:
                        active = json.loads(path.read_bytes())
                        if active['artifact_id'] != artifact.id:
                            continue
                        if 'tenant_id' not in active:  # legacy activation
                            model = self._load(active['artifact_ref'], artifact.tenant_id)
                            if path != self._active_path(artifact.tenant_id, model['provenance']['user_id']):
                                continue
                        elif active['tenant_id'] != artifact.tenant_id:
                            continue
                    except (ValueError, KeyError, TypeError, FileNotFoundError):
                        continue
                    path.unlink()
        return {'rollback_ref': 'local-memory-adapter:' + artifact.id,
                'metrics': {'rolled_back': 1.0, 'source_mutation_rate': 0.0},
                'metadata': {'rollback_provider_authorized': True}}

    def prediction_is_current(self, tenant, user, prediction, state):
        """Recheck source and activation identity without calling providers."""
        try:
            _, model = self._active(self._active_path(tenant, user), tenant, user, prediction)
            self._validate(model, state)
            return True
        except (ValueError, KeyError, OSError, TypeError):
            return False
