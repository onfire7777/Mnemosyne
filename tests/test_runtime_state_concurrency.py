"""Focused checks for independent runtime writers and erase/update races."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import stat

import pytest

from mnemosyne.runtime_state import RuntimeState


def test_independent_writers_preserve_distinct_new_keys_and_profile_rows(tmp_path):
    path = tmp_path / 'state.json'
    RuntimeState(path).save()
    first, second = RuntimeState(path), RuntimeState(path)
    first.data['metrics']['counters']['first'] = 1
    second.data['metrics']['counters']['second'] = 2
    first.data['user_model']['entries'].append({'id': 'one', 'statement': 'first'})
    second.data['user_model']['entries'].append({'id': 'two', 'statement': 'second'})
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda state: state.save(), [first, second]))
    saved = RuntimeState(path).data
    assert saved['metrics']['counters'] == {'first': 1, 'second': 2}
    assert {row['id'] for row in saved['user_model']['entries']} == {'one', 'two'}


def test_concurrent_profile_writes_keep_distinct_tenant_and_user_components(tmp_path):
    from mnemosyne.user_model import LatentUserProfile

    path = tmp_path / "runtime.json"
    first, second = RuntimeState(path), RuntimeState(path)
    for state, owner, label in [(first, ("a:b", "c"), "left"), (second, ("a", "b:c"), "right")]:
        profile = state.load_user_model()
        profile.set_latent_profile(LatentUserProfile(*owner, [0.25], label))
        state.save_user_model(profile)
    saved = RuntimeState(path).load_user_model()
    assert {key: row.summary for key, row in saved.latent_profiles.items()} == {
        ("a:b", "c"): "left", ("a", "b:c"): "right",
    }


def test_unsaved_job_payload_cannot_escape_through_an_unrelated_save(tmp_path):
    path = tmp_path / "runtime.json"
    state = RuntimeState(path)
    queue = state.load_queue()
    job = queue.enqueue("work", {"notes": ["first"]})
    state.save_queue(queue)
    queue.jobs[job.id].payload["notes"].append("unsaved")
    state.data["metrics"]["counters"]["starts"] = 1
    state.save()
    assert RuntimeState(path).load_queue().jobs[job.id].payload == {"notes": ["first"]}
    other = state.load_queue()
    other.jobs[job.id].payload["notes"].clear()
    assert state.load_queue().jobs[job.id].payload == {"notes": ["first"]}
    state.save_queue(queue)
    assert RuntimeState(path).load_queue().jobs[job.id].payload == {"notes": ["first", "unsaved"]}


def test_same_key_divergent_updates_fail_without_clobbering(tmp_path):
    path = tmp_path / 'state.json'
    state = RuntimeState(path)
    state.data['metrics']['counters']['shared'] = 1
    state.save()
    first, second = RuntimeState(path), RuntimeState(path)
    first.data['metrics']['counters']['shared'] = 2
    second.data['metrics']['counters']['shared'] = 3
    first.save()
    with pytest.raises(ValueError, match='conflict'):
        second.save()
    assert RuntimeState(path).data['metrics']['counters']['shared'] == 2


def test_same_key_identical_updates_are_idempotent(tmp_path):
    path = tmp_path / 'state.json'
    RuntimeState(path).save()
    first, second = RuntimeState(path), RuntimeState(path)
    first.data['metrics']['counters']['shared'] = 2
    second.data['metrics']['counters']['shared'] = 2
    first.save()
    second.save()
    assert RuntimeState(path).data['metrics']['counters']['shared'] == 2


def test_concurrent_profile_delete_rejects_stale_update_without_resurrection(tmp_path):
    path = tmp_path / 'state.json'
    initial = RuntimeState(path)
    initial.data['user_model']['entries'] = [{'id': 'private', 'statement': 'before'}]
    initial.save()
    eraser, stale = RuntimeState(path), RuntimeState(path)
    eraser.data['user_model']['entries'] = []
    stale.data['user_model']['entries'][0]['statement'] = 'after'
    eraser.save()
    with pytest.raises(ValueError, match='conflict'):
        stale.save()
    assert RuntimeState(path).data['user_model']['entries'] == []


def test_unrelated_stale_write_does_not_resurrect_deleted_profile(tmp_path):
    path = tmp_path / 'state.json'
    initial = RuntimeState(path)
    initial.data['user_model']['entries'] = [{'id': 'private', 'statement': 'before'}]
    initial.save()
    eraser, stale = RuntimeState(path), RuntimeState(path)
    eraser.data['user_model']['entries'] = []
    stale.data['metrics']['counters']['independent'] = 1
    eraser.save()
    stale.save()
    assert RuntimeState(path).data['user_model']['entries'] == []
    assert RuntimeState(path).data['metrics']['counters']['independent'] == 1


def test_persist_is_private_atomic_and_cleans_failed_temporary(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    state = RuntimeState(path)
    state.save()
    if os.name != 'nt':
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    original = path.read_bytes()
    state.data['metrics']['counters']['new'] = 1

    def failed_replace(*args):
        raise OSError('simulated interrupted publication')

    monkeypatch.setattr('mnemosyne.runtime_state.os.replace', failed_replace)
    with pytest.raises(OSError, match='interrupted'):
        state.save()
    assert path.read_bytes() == original
    json.loads(path.read_text())
    assert sorted(p.name for p in tmp_path.iterdir()) == ['state.json', 'state.json.lock']


def test_long_lived_process_keeps_jobs_and_profile_rows_written_by_others(tmp_path):
    from mnemosyne.user_model import UserMemoryKind, UserModelEntry

    path = tmp_path / 'state.json'
    path.write_text('{}')  # a file without the default sections still saves
    server = RuntimeState(path)
    queue, model = server.load_queue(), server.load_user_model()
    server.save_queue(queue)
    other = RuntimeState(path)
    other_queue, other_model = other.load_queue(), other.load_user_model()
    theirs = other_queue.enqueue('work', {})
    other.save_queue(other_queue)
    other_model.add_entry(UserModelEntry('t', 'u', UserMemoryKind.EXPLICIT_PREFERENCE, 'theirs'))
    other.save_user_model(other_model)
    queue.enqueue('work', {})  # both sides enqueued: this save used to raise a conflict
    for _ in range(2):  # the second save used to delete what the other process wrote
        server.save_queue(queue)
        server.save_user_model(model)
    assert queue.lease().id == theirs.id  # and the long-lived queue can run the other side's job
    queue.complete(theirs.id)
    server.save_queue(queue)
    saved = RuntimeState(path)
    assert [job.status for job in saved.load_queue().jobs.values()] == ['queued']  # finished jobs are not kept
    assert [entry.statement for entry in saved.load_user_model().entries.values()] == ['theirs']
    other.data['learning'] = {'engine_tenants': ['a']}
    other.save()
    server.data['learning'] = {'engine_tenants': ['b']}  # first learning save on both sides used to conflict
    server.save()
    assert RuntimeState(path).data['learning'] == {'engine_tenants': ['a', 'b']}


def test_profile_correction_from_another_process_is_served_and_survives_a_write(tmp_path):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools

    def process():
        return MemoryTools(LocalMemoryEngine(), runtime_state=RuntimeState(tmp_path / 'state.json'))

    def statements(tools):
        return sorted(row['statement'] for row in tools.profile_context('t', 'u')['authoritative'])

    old = process().profile_add('t', 'u', 'explicit_preference', 'Region is eu-west-1')['id']
    server = process()
    assert statements(server) == ['Region is eu-west-1']
    process().profile_correct('t', 'u', old, 'Region is us-east-2')
    assert statements(server) == ['Region is us-east-2']
    server.profile_add('t', 'u', 'explicit_preference', 'Prefers Celsius')
    assert statements(process()) == ['Prefers Celsius', 'Region is us-east-2']


def test_profile_refresh_skips_unchanged_json_and_sees_same_size_replacement(tmp_path, monkeypatch):
    from mnemosyne.user_model import UserMemoryKind, UserModelEntry

    path = tmp_path / "profile.json"
    writer = RuntimeState(path)
    profile = writer.load_user_model()
    entry = UserModelEntry("t", "owner", UserMemoryKind.EXPLICIT_PREFERENCE, "morning")
    profile.add_entry(entry)
    writer.save_user_model(profile)
    before = path.stat()
    reader = RuntimeState(path)
    live = reader.load_user_model()
    reader.refresh_user_model(live)
    reads = 0
    parse = json.loads

    def count(*args, **kwargs):
        nonlocal reads
        reads += 1
        return parse(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", count)
        for _ in range(8):
            reader.refresh_user_model(live)
    assert reads == 0
    entry.statement = "evening"
    writer.save_user_model(profile)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    reader.refresh_user_model(live)
    assert live.entries[entry.id].statement == "evening"


def test_unchanged_profile_save_keeps_the_file_and_persists_other_edits(tmp_path):
    from mnemosyne.user_model import UserMemoryKind, UserModelEntry

    path = tmp_path / "state.json"
    state = RuntimeState(path)
    model = state.load_user_model()
    model.add_entry(UserModelEntry("tenant", "owner", UserMemoryKind.IDENTITY, "My name is Abi"))
    state.save_user_model(model)
    initial = path.stat()
    state.save_user_model(model)
    assert os.path.samestat(initial, path.stat()), "unchanged profile caused a full rewrite"
    state.data["metrics"]["counters"]["pending"] = 1
    state.save_user_model(model)
    assert RuntimeState(path).data["metrics"]["counters"]["pending"] == 1


def test_profile_refresh_retries_after_invalid_replacement(tmp_path):
    path = tmp_path / "state.json"
    state = RuntimeState(path)
    live = state.load_user_model()
    path.write_text('{"user_model":{"entries":[{}]}}')
    for _ in range(2):
        with pytest.raises((TypeError, ValueError, KeyError)):
            state.refresh_user_model(live)
        assert not live.entries


def test_unchanged_queue_refreshes_other_writers_without_rewriting_or_copying_jobs(tmp_path, monkeypatch):
    from mnemosyne.queue import QueueJob

    path = tmp_path / "state.json"
    state = RuntimeState(path)
    queue = state.load_queue()
    own = queue.enqueue("work", {"notes": ["first"]})
    state.save_queue(queue)
    other = RuntimeState(path)
    updates = other.load_queue()
    added = updates.enqueue("work", {})
    other.save_queue(updates)
    saved = path.stat().st_ino
    with monkeypatch.context() as guard:
        guard.setattr(QueueJob, "to_dict", lambda *_: pytest.fail("unchanged payload was deep-copied"))
        state.save_queue(queue)
        state.save_queue(queue)
    assert set(queue.jobs) == {own.id, added.id}
    assert path.stat().st_ino == saved
    queue.jobs[own.id].payload["notes"].append("edited")
    state.save_queue(queue)
    assert RuntimeState(path).load_queue().jobs[own.id].payload["notes"] == ["first", "edited"]
