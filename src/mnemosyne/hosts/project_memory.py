"""Bounded recovery of semantic projections from retained real episodes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time

from mnemosyne.experience.receipts import digest

PROJECTION_VERSION = 3
MAX_ATTEMPTS = 8
DEFAULT_WORKER_PROVIDER_LIMIT = 8
_RETRYABLE_REASONS = (
    'provider_failed', 'provider_unavailable', 'reviewer_unavailable',
    'review_failed',
)
# Failures of the shared provider, not of one source: an outage trips the
# circuit for the tick and its dead letters are revived once it recovers.
_OUTAGE_PREFIXES = ('provider_failed', 'provider_unavailable', 'review_failed')
MAX_REVIVALS = 3
# The provider itself is refusing or unreachable: billing, credentials, rate
# limit, server error or network. No source is at fault, so no source spends
# an attempt or a revival on it, and the provider is probed with backoff.
_PROVIDER_DOWN = re.compile(
    r':(?:HTTPError-(?:401|402|403|429|5\d\d)|URLError|gaierror|Connection\w*Error|RemoteDisconnected)$')


def _outage(token):
    return isinstance(token, str) and token.split(':', 1)[0] in _OUTAGE_PREFIXES


def _provider_down(token):
    return _outage(token) and bool(_PROVIDER_DOWN.search(token))


def maintenance_context(engine, tenant_id, user_id):
    """Use normal readable-source policy independently of operator authority.

    source_trust_tier=0 would restrict reads to tier-zero evidence, silently
    hiding ordinary captured user/tool sources from automatic maintenance.
    """
    from mnemosyne.answering import AnswerReadContext
    return AnswerReadContext(tenant_id=tenant_id, user_id=user_id, role='operator',
                             max_trust_tier=engine.policy.max_trust_tier)


def _safe_error_token(value):
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    if not all(ch.isalnum() or ch in {'_', '-', ':'} for ch in value):
        return None
    return value


def _retryable_reason(value):
    """Return a bounded, privacy-safe retryable reason token, or None."""
    if isinstance(value, dict):
        reason = value.get('reason')
        if reason in _RETRYABLE_REASONS:
            err = _safe_error_token(value.get('error_type'))
            return f'{reason}:{err}' if err else reason
        if value.get('provider_unavailable'):
            return 'provider_unavailable'
        if value.get('coverage_stalled'):
            return 'coverage_stalled'
        for item in value.values():
            found = _retryable_reason(item)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _retryable_reason(item)
            if found is not None:
                return found
    return None


def _retryable(value):
    return _retryable_reason(value) is not None


def _save_checkpoint(path, state):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        temporary.chmod(0o600)
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _next_attempt(previous, timestamp):
    attempts = previous.get('attempts', 0) + 1
    return {'attempts': attempts, 'last_attempt': timestamp,
            'next_attempt': timestamp + min(3600, 15 * 2 ** min(attempts, 8))}


def _dead_record(item, timestamp, error_type=None):
    record = {
        name: item[name]
        for name in ('episode_id', 'source_cid', 'fingerprint', 'attempts', 'last_attempt', 'revivals')
        if name in item
    }
    record['last_error_type'] = (
        _safe_error_token(error_type)
        or _safe_error_token(item.get('last_error_type'))
        or 'max_attempts_exceeded'
    )
    record['dead_at'] = timestamp
    return record


def _error_histogram(provider_queue, provider_dead):
    counts = {}
    for collection in (provider_queue, provider_dead):
        for item in collection.values():
            token = _safe_error_token(item.get('last_error_type'))
            if token:
                counts[token] = counts.get(token, 0) + 1
    return counts


def advance_project_memory(runtime, tenant_id, user_id, checkpoint_path, *, limit=4, provider_limit=2):
    """Publish deterministic knowledge first; resume model work by source.

    The queue is durable before the first provider call. Each source attempt
    is checkpointed independently, so interruption never replays an entire
    large episode's model work or prevents its ordinary facts being retained.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('projection limit must be between 1 and 100')
    if type(provider_limit) is not int or not 0 <= provider_limit <= 32:
        raise ValueError('provider limit must be between 0 and 32')
    path = Path(checkpoint_path)
    try:
        checkpoint = json.loads(path.read_text())
    except (OSError, ValueError):
        checkpoint = {}
    scope = {'tenant_id': tenant_id, 'user_id': user_id}
    compatible = (checkpoint.get('version') in {1, 2, PROJECTION_VERSION}
                  and checkpoint.get('scope', scope) == scope)
    completed = checkpoint.get('completed', {}) if compatible else {}
    retries = checkpoint.get('retries', {}) if compatible else {}
    provider_queue = checkpoint.get('provider_queue', {}) if compatible else {}
    provider_completed = checkpoint.get('provider_completed', {}) if compatible else {}
    provider_dead = checkpoint.get('provider_dead', {}) if compatible else {}
    provider_down = checkpoint.get('provider_down') if compatible else None
    if compatible and checkpoint.get('version') != PROJECTION_VERSION:
        # Earlier checkpoints declared whole sources done after a single
        # bounded proposal. Revisit deterministic snapshots and source coverage
        # once while retaining genuine failures' retry backoff.
        completed = {}
        provider_completed = {}
        provider_dead = {}
    timestamp = time.time()
    state = runtime.writer.read(tenant_id)
    rows = sorted((row for row in state['episodes'].values()
                   if row.get('user_id') == user_id and row.get('status') != 'erased'),
                  key=lambda row: (row.get('created_at', ''), row['id']))
    fingerprints = {row['id']: digest([row.get('source_cids', []), row.get('tool_events', [])]) for row in rows}
    by_id = {row['id']: row for row in rows}
    completed = {key: value for key, value in completed.items() if key in by_id}
    retries = {key: value for key, value in retries.items() if key in by_id}
    def current_source(item):
        episode = by_id.get(item.get('episode_id'))
        return (episode is not None and item.get('source_cid') in episode.get('source_cids', [])
                and item.get('fingerprint') == fingerprints[episode['id']])
    provider_queue = {key: item for key, item in provider_queue.items() if current_source(item)}
    provider_completed = {key: item for key, item in provider_completed.items() if current_source(item)}
    provider_dead = {key: item for key, item in provider_dead.items() if current_source(item)}
    # Retire any already-exhausted legacy queue items before processing new work.
    for key in [k for k, item in provider_queue.items() if item.get('attempts', 0) >= MAX_ATTEMPTS]:
        provider_dead[key] = _dead_record(provider_queue.pop(key), timestamp)
    state = {'version': PROJECTION_VERSION, 'scope': scope, 'completed': completed, 'retries': retries,
             'provider_queue': provider_queue, 'provider_completed': provider_completed,
             'provider_dead': provider_dead}
    if isinstance(provider_down, dict):
        state['provider_down'] = provider_down
    pending = [(row, fingerprints[row['id']]) for row in rows]
    pending = [(row, fingerprint) for row, fingerprint in pending
               if completed.get(row['id']) != fingerprint]
    report = {'processed': 0, 'created': 0, 'pending': len(pending), 'errors': [],
              'provider_processed': 0, 'provider_pending': 0, 'provider_deferred': 0,
              'provider_dead': len(provider_dead), 'provider_error_histogram': {}, 'provider_revived': 0}
    eligible = [(row, fingerprint) for row, fingerprint in pending
                if retries.get(row['id'], {}).get('next_attempt', 0) <= timestamp]
    # Retry failures later without allowing a few old failures to starve all
    # newer sources. The next attempt and count survive worker restarts.
    eligible.sort(key=lambda pair: (retries.get(pair[0]['id'], {}).get('last_attempt', 0),
                                    pair[0].get('created_at', ''), pair[0]['id']))
    report['deferred'] = len(pending) - len(eligible)
    for row, fingerprint in eligible[:limit]:
        success = False
        try:
            results = runtime._project_episode_memory(tenant_id, row, provider_cids=set())
            report['created'] += sum(item.get('created_count', 0) for item in results)
            for result in results:
                cid = result.get('source_cid')
                if result.get('provider_pending') is not True or cid not in row.get('source_cids', []):
                    continue
                if any(done.get('source_cid') == cid for done in provider_completed.values()):
                    continue
                if any(dead.get('source_cid') == cid for dead in provider_dead.values()):
                    continue
                key = digest([row['id'], cid])
                if key not in provider_completed and key not in provider_dead and not any(
                    queued.get('source_cid') == cid for queued in provider_queue.values()
                ):
                    provider_queue.setdefault(key, {'episode_id': row['id'], 'source_cid': cid,
                        'fingerprint': fingerprint, 'enqueued_at': timestamp})
            if not _retryable(results):
                completed[row['id']] = fingerprint
                success = True
            report['processed'] += 1
        except Exception as error:
            # Persist no source text or provider exception bodies.
            report['errors'].append({'episode_id': row['id'], 'type': type(error).__name__})
        if success:
            retries.pop(row['id'], None)
        else:
            retries[row['id']] = _next_attempt(retries.get(row['id'], {}), timestamp)
        _save_checkpoint(path, state)
    # This also persists pruning when there were no new deterministic episodes.
    _save_checkpoint(path, state)
    eligible_sources = [(key, item) for key, item in provider_queue.items()
                        if item.get('next_attempt', 0) <= timestamp]
    eligible_sources.sort(key=lambda pair: (pair[1].get('last_attempt', 0),
        pair[1].get('enqueued_at', 0), pair[1]['episode_id'], pair[1]['source_cid']))
    report['provider_deferred'] = len(provider_queue) - len(eligible_sources)
    revivable = [key for key, item in sorted(provider_dead.items(), key=lambda pair: pair[1].get('dead_at', 0))
                 if _outage(item.get('last_error_type')) and item.get('revivals', 0) < MAX_REVIVALS]

    def revive(key):
        dead = provider_dead.pop(key)
        provider_queue[key] = {'episode_id': dead['episode_id'], 'source_cid': dead['source_cid'],
                               'fingerprint': dead['fingerprint'], 'enqueued_at': dead.get('dead_at', timestamp),
                               'attempts': 0, 'next_attempt': 0, 'revivals': dead.get('revivals', 0) + 1}
        report['provider_revived'] += 1
        return provider_queue[key]
    blocked = state.get('provider_down', {}).get('next_probe', 0) > timestamp
    if not provider_queue and provider_limit and revivable and not blocked:
        # Half-open probe: notice recovery even when every source already died.
        key = revivable.pop(0)
        eligible_sources = [(key, revive(key))]
    provider_ok = False
    if blocked:
        # Still inside the backoff of a provider-wide failure: ask nothing.
        report['provider_circuit_open'] = state['provider_down'].get('error')
        report['provider_down_since'] = state['provider_down'].get('since')
        eligible_sources = []
    for key, item in eligible_sources[:provider_limit]:
        # A killed process leaves this source retryable with backoff. Sources
        # never attempted remain first in line on the next worker run.
        attempt_ts = time.time()
        item.update(_next_attempt(item, attempt_ts))
        _save_checkpoint(path, state)
        failure_type = None
        try:
            options = {'provider_cids': {item['source_cid']}}
            if 'cursor' in item:
                options['provider_cursors'] = {item['source_cid']: item['cursor']}
            results = runtime._project_episode_memory(tenant_id, by_id[item['episode_id']], **options)
            report['created'] += sum(result.get('created_count', 0) for result in results)
            report['provider_processed'] += 1
            continuation = next((result for result in results
                if result.get('source_cid') == item['source_cid'] and result.get('provider_pending')), None)
            if continuation is not None and isinstance(continuation.get('provider_cursor'), dict):
                # Keep the position and stall count even while backing off,
                # so a window that adds nothing is eventually passed.
                item['cursor'] = continuation['provider_cursor']
            failure_type = _retryable_reason(results)
            if failure_type is None:
                provider_ok = True
                if continuation is not None:
                    item['attempts'] = 0
                    item['next_attempt'] = 0
                    item.pop('last_error_type', None)
                else:
                    provider_completed[key] = {name: item[name] for name in ('episode_id', 'source_cid', 'fingerprint')}
                    provider_queue.pop(key, None)
        except Exception as error:
            failure_type = type(error).__name__
            report['errors'].append({'episode_id': item['episode_id'], 'source_cid': item['source_cid'],
                                     'phase': 'provider', 'type': failure_type})
        if failure_type is not None and key in provider_queue:
            item['last_error_type'] = failure_type
            if _provider_down(failure_type):
                item['attempts'] -= 1
                item['next_attempt'] = 0
                down = state.setdefault('provider_down', {'since': attempt_ts, 'failures': 0})
                down['failures'] += 1
                down.update(error=failure_type,
                            next_probe=attempt_ts + min(3600, 60 * 2 ** min(down['failures'], 6)))
                report['provider_down_since'] = down['since']
            elif item.get('attempts', 0) >= MAX_ATTEMPTS:
                provider_dead[key] = _dead_record(provider_queue.pop(key), time.time(), failure_type)
        _save_checkpoint(path, state)
        if _outage(failure_type):
            report['provider_circuit_open'] = failure_type
            break
    if provider_ok and state.pop('provider_down', None) is not None:
        _save_checkpoint(path, state)
    if provider_ok and revivable:
        for key in revivable:
            if key in provider_dead:
                revive(key)
        _save_checkpoint(path, state)
    report['pending'] -= sum(completed.get(row['id']) == fingerprint for row, fingerprint in pending)
    report['provider_pending'] = len(provider_queue)
    report['provider_dead'] = len(provider_dead)
    report['provider_error_histogram'] = _error_histogram(provider_queue, provider_dead)
    return report
