"""Durable scheduled refresh: retries, leases, isolation, and cancellation."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

import mnemosyne.mental_model_refresh as scheduling
from mnemosyne.answering import AnswerReadContext
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mental_model_refresh import MentalModelRefreshWorker
from mnemosyne.mental_models import MentalModelService
from mnemosyne.models import Evidence
from mnemosyne.providers.extractive_decomposer import ExtractiveQueryDecomposer
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_evidence

CTX = AnswerReadContext(tenant_id="t", user_id="u", role="agent", max_sensitivity=0)


class Provider:
    disclosure = {"query_decomposer": {"model": "fixture"}, "grounded_reader": {"model": "fixture"}}

    def __init__(self, callback=None, fail=False, unresolved=False):
        self.callback, self.fail, self.unresolved, self.calls = callback, fail, unresolved, 0

    def decompose(self, payload):
        return ExtractiveQueryDecomposer().decompose(payload)

    def read(self, payload):
        self.calls += 1
        if self.callback:
            self.callback()
        if self.fail:
            raise RuntimeError("secret provider failure")
        if not self.unresolved:
            for day in ("Tuesday", "Friday"):
                for row in payload["evidence"]:
                    if day in row["content"]:
                        return {"claims": [{"spans": [{"cid": row["cid"], "quote": day}]}], "unresolved": False}
        return {"claims": [], "unresolved": True}


@pytest.fixture(params=["local", "sqlite"])
def setup(request, tmp_path, monkeypatch):
    engine = LocalMemoryEngine(tmp_path / "store.json") if request.param == "local" else SqliteEngine(tmp_path / "store")
    now = [datetime.now(UTC)]
    monkeypatch.setattr(scheduling, "utc_now", lambda: now[0])
    provider = Provider()
    service = MentalModelService(engine, lambda: provider)
    cid = add_source(engine)
    mid = service.create(CTX, "Zephyr", "When does Project Zephyr launch?")["model_id"]
    yield engine, service, provider, mid, cid, now
    engine.close()


def add_source(engine, text="Project Zephyr launches Friday."):
    return engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
                                           content=text, access_policy={"tenant": "t", "allow_principals": ["u"]}))


def schedule(service, mid):
    return service.schedule(CTX, mid, interval_seconds=60)


def test_disabled_models_never_run_then_refresh_and_skip_clean_model(setup):
    engine, service, provider, mid, _, now = setup
    worker = MentalModelRefreshWorker(service, CTX)
    assert worker.run_once()["processed"] == 0
    schedule(service, mid)
    assert worker.run_once()["refreshed"] == 1
    assert service.get(CTX, mid)["answer"] == "Friday"
    assert provider.calls == 1
    assert worker.run_once()["processed"] == 0
    now[0] += timedelta(seconds=61)
    service.provider_factory = lambda: pytest.fail("clean model loaded a provider")
    assert worker.run_once()["unchanged"] == 1
    add_source(engine, "Correction: Project Zephyr launches Tuesday.")
    now[0] += timedelta(seconds=61)
    service.provider_factory = lambda: provider
    assert worker.run_once()["refreshed"] == 1
    assert service.get(CTX, mid)["answer"] == "Tuesday"


def test_transient_failure_retries_after_restart_and_recovers(setup):
    engine, service, provider, mid, _, now = setup
    provider.fail = True
    schedule(service, mid)
    worker = MentalModelRefreshWorker(service, CTX)
    report = worker.run_once()
    assert report["retry"] == 1 and "secret" not in str(report)
    view = service.get(CTX, mid)
    assert view["status"] == "error"
    assert view["refresh_schedule"]["consecutive_failures"] == 1
    assert not view["refresh_schedule"]["running"]
    worker = MentalModelRefreshWorker(MentalModelService(engine, lambda: provider), CTX)
    assert worker.run_once()["processed"] == 0
    provider.fail = False
    now[0] += timedelta(seconds=61)
    assert worker.run_once()["refreshed"] == 1
    assert service.get(CTX, mid)["refresh_schedule"]["consecutive_failures"] == 0


def test_retry_backoff_is_capped_and_persisted(setup):
    _, service, provider, mid, _, now = setup
    provider.fail = True
    schedule(service, mid)
    for attempt in range(1, 10):
        worker = MentalModelRefreshWorker(service, CTX)
        assert worker.run_once()["retry"] == 1
        view = service.get(CTX, mid)["refresh_schedule"]
        assert view["consecutive_failures"] == attempt
        due = datetime.fromisoformat(view["next_run_at"])
        assert (due - now[0]).total_seconds() == min(3600, 60 * 2 ** min(attempt - 1, 6))
        now[0] = due


def test_legitimate_abstention_is_not_a_retry(setup):
    _, service, provider, mid, _, now = setup
    provider.unresolved = True
    schedule(service, mid)
    worker = MentalModelRefreshWorker(service, CTX)
    assert worker.run_once()["abstained"] == 1
    now[0] += timedelta(seconds=61)
    assert worker.run_once()["unchanged"] == 1
    assert provider.calls == 1


@pytest.mark.parametrize("context", [replace(CTX, user_id="other"), replace(CTX, tenant_id="other"),
                                      replace(CTX, role="operator"), replace(CTX, max_sensitivity=1),
                                      replace(CTX, branch="other")])
def test_worker_never_reconstructs_authority_from_stored_scope(setup, context):
    _, service, provider, mid, _, _ = setup
    schedule(service, mid)
    assert MentalModelRefreshWorker(service, context).run_once()["processed"] == 0
    assert provider.calls == 0


@pytest.mark.parametrize("context", [replace(CTX, role="reader"), replace(CTX, source_trust_tier=5)])
def test_worker_rejects_untrusted_write_context(setup, context):
    _, service, _, mid, _, _ = setup
    schedule(service, mid)
    with pytest.raises(PermissionError):
        MentalModelRefreshWorker(service, context).run_once()


def test_lease_expiry_without_takeover_prevents_publication_and_is_recovered(setup):
    _, service, provider, mid, _, now = setup
    schedule(service, mid)
    provider.callback = lambda: now.__setitem__(0, now[0] + timedelta(seconds=31))
    worker = MentalModelRefreshWorker(service, CTX, lease_seconds=30)
    assert worker.run_once()["lost"] == 1
    assert service.get(CTX, mid)["answer"] == ""
    provider.callback = None
    assert worker.run_once()["refreshed"] == 1


def test_expired_worker_cannot_overwrite_or_clear_successors_lease(setup):
    _, service, provider, mid, _, now = setup
    schedule(service, mid)
    worker = MentalModelRefreshWorker(service, CTX, lease_seconds=30)

    def takeover():
        provider.callback = None
        now[0] += timedelta(seconds=31)
        assert worker.run_once()["refreshed"] == 1

    provider.callback = takeover
    assert worker.run_once()["lost"] == 1
    view = service.get(CTX, mid)
    assert view["answer"] == "Friday"
    assert view["refresh_schedule"]["last_outcome"] == "refreshed"


@pytest.mark.parametrize("change", ["disable", "edit", "rename", "delete", "manual"])
def test_user_changes_cancel_inflight_scheduled_refresh(setup, change):
    _, service, provider, mid, _, _ = setup
    schedule(service, mid)

    def mutate():
        provider.callback = None
        if change == "disable":
            service.schedule(CTX, mid, enabled=False)
        elif change == "edit":
            service.update(CTX, mid, question="Who owns Zephyr?")
        elif change == "rename":
            service.update(CTX, mid, name="New label")
        elif change == "delete":
            service.delete(CTX, mid)
        else:
            assert service.refresh(CTX, mid)["answer"] == "Friday"

    provider.callback = mutate
    assert MentalModelRefreshWorker(service, CTX).run_once()["lost"] == 1
    if change != "delete":
        assert service.get(CTX, mid)["answer"] == ("Friday" if change == "manual" else "")


def test_authority_is_revalidated_after_provider_work(setup):
    _, service, provider, mid, _, _ = setup
    schedule(service, mid)
    allowed = [True]

    def authorize():
        if not allowed[0]:
            raise PermissionError("expired session")

    provider.callback = lambda: allowed.__setitem__(0, False)
    with pytest.raises(PermissionError):
        MentalModelRefreshWorker(service, CTX, authorize=authorize, validate_authority=authorize).run_once()
    assert service.get(CTX, mid)["answer"] == ""


@pytest.mark.parametrize("expiry", ["authority", "lease"])
def test_slow_source_preparation_cannot_outlive_authority_or_lease(setup, monkeypatch, expiry):
    _, service, provider, mid, _, now = setup
    schedule(service, mid)
    allowed = [True]

    def authorize():
        if not allowed[0]:
            raise PermissionError("expired session")

    original = service._snapshot

    def snapshot(context):
        result = original(context)
        if expiry == "authority":
            allowed[0] = False
        else:
            now[0] += timedelta(seconds=31)
        return result

    monkeypatch.setattr(service, "_snapshot", snapshot)
    worker = MentalModelRefreshWorker(service, CTX, lease_seconds=30, authorize=authorize, validate_authority=authorize)
    if expiry == "authority":
        with pytest.raises(PermissionError):
            worker.run_once()
    else:
        assert worker.run_once()["lost"] == 1
    assert provider.calls == 0


def test_authority_expiry_during_final_snapshot_blocks_publication(setup, monkeypatch):
    engine, service, provider, mid, _, _ = setup
    schedule(service, mid)
    allowed, snapshots = [True], [0]

    def validate():
        if not allowed[0]:
            raise PermissionError("expired session")

    original = service._snapshot

    def snapshot(context):
        result = original(context)
        snapshots[0] += 1
        if snapshots[0] == 2:
            allowed[0] = False
        return result

    monkeypatch.setattr(service, "_snapshot", snapshot)
    worker = MentalModelRefreshWorker(service, CTX, authorize=validate, validate_authority=validate)
    with pytest.raises(PermissionError):
        worker.run_once()
    assert provider.calls == 1
    assert engine.get_mental_model_record("t", mid)["answer"] is None


def test_private_source_change_during_background_work_is_withheld(setup):
    engine, service, provider, mid, cid, _ = setup
    schedule(service, mid)
    provider.callback = lambda: engine.backfill_evidence_privacy("t", cid, ["secret"])
    assert MentalModelRefreshWorker(service, CTX).run_once()["retry"] == 1
    assert service.get(CTX, mid)["answer"] == ""


def test_invalid_schedules_do_not_starve_valid_due_models(setup):
    engine, service, _, mid, _, _ = setup
    bad = service.create(CTX, "Malformed", "When does Project Zephyr launch?")["model_id"]
    row = engine.get_mental_model_record("t", bad)
    row["refresh_schedule"] = {"enabled": True, "next_run_at": []}
    engine.save_mental_model_record("t", bad, row, expected_version=row["version"])
    schedule(service, mid)
    report = MentalModelRefreshWorker(service, CTX, max_batch=1).run_once()
    assert report["invalid"] == 1 and report["refreshed"] == 1
    assert service.get(CTX, bad)["refresh_schedule"] == {"enabled": False, "invalid": True}


@pytest.mark.parametrize("value", [True, 0, 59, 604801, 60.0, "60"])
def test_interval_validation(setup, value):
    _, service, _, mid, _, _ = setup
    with pytest.raises(ValueError):
        service.schedule(CTX, mid, interval_seconds=value)


def test_two_sqlite_workers_do_not_generate_the_same_due_model(tmp_path):
    first, second = SqliteEngine(tmp_path), SqliteEngine(tmp_path)
    entered, release = Event(), Event()
    provider = Provider(callback=lambda: (entered.set(), release.wait(5)))
    service = MentalModelService(first, lambda: provider)
    other = MentalModelService(second, lambda: pytest.fail("duplicate provider call"))
    add_source(first)
    mid = service.create(CTX, "Zephyr", "When does Project Zephyr launch?")["model_id"]
    schedule(service, mid)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(MentalModelRefreshWorker(service, CTX).run_once)
            assert entered.wait(5)
            assert MentalModelRefreshWorker(other, CTX).run_once()["processed"] == 0
            release.set()
            assert pending.result(timeout=5)["refreshed"] == 1
        assert provider.calls == 1
    finally:
        release.set()
        first.close()
        second.close()


@pytest.mark.parametrize("factory", [LocalMemoryEngine, SqliteEngine])
def test_crashed_lease_survives_engine_restart_and_recovers(factory, tmp_path, monkeypatch):
    path = tmp_path / "store"
    now = [datetime.now(UTC)]
    monkeypatch.setattr(scheduling, "utc_now", lambda: now[0])
    engine = factory(path)
    service = MentalModelService(engine, Provider)
    add_source(engine)
    mid = service.create(CTX, "Zephyr", "When does Project Zephyr launch?")["model_id"]
    schedule(service, mid)
    assert MentalModelRefreshWorker(service, CTX, lease_seconds=30)._claim(mid)
    engine.close()
    reopened = factory(path)
    try:
        service = MentalModelService(reopened, Provider)
        worker = MentalModelRefreshWorker(service, CTX, lease_seconds=30)
        assert worker.run_once()["processed"] == 0
        now[0] += timedelta(seconds=31)
        assert worker.run_once()["refreshed"] == 1
        assert service.get(CTX, mid)["answer"] == "Friday"
    finally:
        reopened.close()


def test_due_batch_limit_does_not_starve_remaining_models(setup):
    _, service, _, mid, _, _ = setup
    other = service.create(CTX, "Another", "When does Project Zephyr launch?")["model_id"]
    schedule(service, mid)
    schedule(service, other)
    worker = MentalModelRefreshWorker(service, CTX, max_batch=1)
    first, second = worker.run_once(), worker.run_once()
    assert first["refreshed"] == second["refreshed"] == 1
    assert first["models"][0]["model_id"] != second["models"][0]["model_id"]


def test_mental_model_refresh_grounds_assertion_and_preference_provenance_and_fails_closed(tmp_path):
    import os
    from types import SimpleNamespace
    from uuid import uuid4
    from mnemosyne.answering import AnswerRequest, GroundedAnswerOrchestrator
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.models import Assertion, Hit

    class _FactProvider:
        disclosure = {"query_decomposer": {"model": "fixture"}, "grounded_reader": {"model": "fixture"}}

        def decompose(self, payload):
            return ExtractiveQueryDecomposer().decompose(payload)

        def read(self, payload):
            for row in payload["evidence"]:
                if "PostgreSQL" in row["content"]:
                    return {"claims": [{"spans": [{"cid": row["cid"], "quote": "PostgreSQL"}]}], "unresolved": False}
            return {"claims": [], "unresolved": True}

    backends: list[tuple[str, object, str]] = [
        ("local", LocalMemoryEngine(tmp_path / "mm_assert_local.json"), "t-mm-assert"),
        ("sqlite", SqliteEngine(tmp_path / "mm_assert_sqlite"), "t-mm-assert"),
    ]
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if dsn:
        from mnemosyne.postgres_engine import PostgresEngine

        backends.append(("postgres", PostgresEngine(dsn, require_safe_role=True), f"mm-assert-pg-{uuid4().hex}"))

    for kind, engine, tid in backends:
        try:
            ctx = AnswerReadContext(tenant_id=tid, user_id="u", role="operator", max_sensitivity=0)
            rt = LearningRuntime(engine)
            rt.observe_turn(tid, "u", "s-1", "Apollo uses PostgreSQL.", "Noted Apollo.")
            service = MentalModelService(engine, lambda: _FactProvider())
            mid = service.create(ctx, "Apollo DB", "What database does Apollo use?")["model_id"]
            service.schedule(ctx, mid, interval_seconds=60)
            report = MentalModelRefreshWorker(service, ctx, max_batch=1, check_changes=True).run_once()
            assert report["refreshed"] == 1, kind
            view = service.get(ctx, mid)
            assert view["status"] == "ready"
            assert view["answer"] == "PostgreSQL"
        finally:
            if kind == "postgres":
                engine.close_connections()
            else:
                engine.close()

    # Direct GroundedAnswerOrchestrator negative & positive checks for assertion/preference provenance.
    local = LocalMemoryEngine()
    cid = seed_evidence(
        local, "t", "u", "Apollo uses PostgreSQL.",
        source_type="learning_turn", access_policy={"tenant": "t", "allow_principals": ["u"]},
    )
    local.upsert_assertion(
        Assertion(
            tenant_id="t",
            user_id="u",
            subject="apollo",
            predicate="uses",
            object="PostgreSQL",
            source_evidence_cids=[cid],
            access_policy={"tenant": "t", "allow_principals": ["u"]},
        )
    )
    orch = GroundedAnswerOrchestrator(local, _FactProvider())
    ok = orch.answer(AnswerRequest(question="What database does Apollo use?", context=CTX), _FactProvider())
    assert ok.failure_kind is None and not ok.abstained and ok.answer == "PostgreSQL"

    # Negative fail-closed cases: empty provenance, explicit empty source_evidence_cids, mismatched metadata.
    orig_retrieve = local.retrieve
    for hit_case in (
        Hit(id="a1", tenant_id="t", branch="main", kind="assertion", text="Apollo uses PostgreSQL.", score=1.0, channel="lexical", provenance=[], metadata={}),
        Hit(id="a2", tenant_id="t", branch="main", kind="assertion", text="Apollo uses PostgreSQL.", score=1.0, channel="lexical", provenance=[cid], metadata={"source_evidence_cids": []}),
        Hit(id="a3", tenant_id="t", branch="main", kind="preference", text="Apollo uses PostgreSQL.", score=1.0, channel="lexical", provenance=[cid], metadata={"source_evidence_cids": ["0" * 64]}),
    ):
        local.retrieve = lambda *_args, _h=hit_case, **_kwargs: SimpleNamespace(  # type: ignore[method-assign]
            hits=[_h],
            abstained=False,
            explain={"confidence": {"query_support": True}},
        )
        bad = orch.answer(AnswerRequest(question="What database does Apollo use?", context=CTX), _FactProvider())
        assert bad.abstained is True
        assert bad.failure_kind == "assembly_error"
    local.retrieve = orig_retrieve  # type: ignore[method-assign]


def test_delta_hint_cannot_hide_an_unreported_correction(setup):
    engine, service, provider, mid, _, _ = setup
    first = service.refresh(CTX, mid)
    assert first["answer"] == "Friday"
    add_source(engine, "Correction: Project Zephyr launches Tuesday.")
    other = add_source(engine, "Zebras roam the savannah.")
    assert service.get(CTX, mid)["stale"]
    preview = service.delta_refresh(CTX, mid, [other], refresh_now=False)
    assert preview["affected"] and preview["stale"] and not preview["answer"]
    assert "friday" not in str(preview).lower()
    current = service.get(CTX, mid)
    assert current["stale"] and current["version"] == first["version"] and provider.calls == 1
    refreshed = service.delta_refresh(CTX, mid, [other])
    assert refreshed["refreshed"] and refreshed["answer"] == "Tuesday"


def test_failed_delta_preserves_only_current_answers(setup):
    engine, service, provider, mid, cid, _ = setup
    service.refresh(CTX, mid)
    provider.fail = True
    valid = service.delta_refresh(CTX, mid, [cid])
    assert valid["preserved_previous_answer"] and valid["answer"] == "Friday"
    correction = add_source(engine, "Correction: Project Zephyr launches Tuesday.")
    failed = service.delta_refresh(CTX, mid, [correction])
    assert not failed["preserved_previous_answer"] and not failed["refreshed"]
    assert failed["status"] == "error" and not failed["answer"]
    assert "friday" not in str(failed).lower() and not service.get(CTX, mid)["answer"]


def test_delta_uses_only_authorized_evidence_and_does_not_write_previews(setup):
    engine, service, provider, mid, _, _ = setup
    first = service.refresh(CTX, mid)
    hidden = engine.append_evidence(Evidence(
        tenant_id="t", user_id="v", actor="user", source_type="chat",
        content="Project Zephyr launches Wednesday.", access_policy={"tenant": "t", "allow_principals": ["v"]},
    ))
    unrelated = add_source(engine, "Zebras roam the savannah.")
    for hint in ([unrelated], [hidden, hidden]):
        result = service.delta_refresh(CTX, mid, hint, refresh_now=False)
        assert result["skipped"] and not result["affected_cids"] and result["answer"] == "Friday"
        assert result["version"] == first["version"]
    assert service.delta_refresh(CTX, mid, [hidden])["skipped"] and provider.calls == 1


def test_worker_consolidation_rechecks_authority_before_publication(setup):
    _, service, provider, mid, cid, _ = setup

    def validate():
        if provider.calls:
            raise PermissionError("authority revoked")

    worker = MentalModelRefreshWorker(service, CTX, validate_authority=validate)
    with pytest.raises(PermissionError, match="authority revoked"):
        worker.trigger_on_consolidation([cid])
    assert provider.calls == 1 and service.get(CTX, mid)["status"] == "pending"


def test_named_delta_honors_tenant_branch_owner_and_batch_scope(setup):
    _, service, provider, mid, cid, _ = setup
    for overrides in ({"tenant_id": "other"}, {"branch": "other"}, {"user_id": "other"}):
        with pytest.raises(LookupError):
            service.delta_refresh(mid, [cid], **{"tenant_id": "t", **overrides})
    assert provider.calls == 0
    report = service.delta_refresh(tenant_id="t", user_id="u", new_evidence=[cid])
    assert report["affected_model_ids"] == [mid] and report["refreshed"] == 1
    assert service.get(CTX, mid)["answer"] == "Friday"


@pytest.mark.parametrize("flag", ["refresh_now", "force"])
def test_delta_rejects_string_flags_even_for_an_empty_batch(setup, flag):
    _, service, provider, mid, cid, _ = setup
    with pytest.raises(ValueError, match=flag):
        service.delta_refresh(CTX, mid, [cid], **{flag: "false"})
    with pytest.raises(ValueError, match=flag):
        service.delta_refresh(replace(CTX, user_id="absent"), **{flag: "false"})
    assert not provider.calls


def test_replacing_question_drops_the_previous_answer_dependencies(setup):
    engine, service, _, mid, cid, _ = setup
    assert service.refresh(CTX, mid)["answer"] == "Friday"
    service.update(CTX, mid, question="What is the shipment destination?")
    saved = engine.get_mental_model_record("t", mid)
    assert saved["status"] == "pending" and not saved["answer"]
    assert "friday" not in str(saved).lower() and cid not in str(saved)


def test_warm_list_checks_each_claim_once_against_one_source_snapshot(setup, monkeypatch):
    engine, service, provider, mid, _, _ = setup
    assert service.refresh(CTX, mid)["answer"] == "Friday"
    second = service.create(CTX, "Other", "When does Project Zephyr launch?")["model_id"]
    assert service.refresh(CTX, second)["answer"] == "Friday"
    verified, watermarks = [], []
    check, watermark = service._answer_valid, service._source_watermark

    def verify(record, evidence):
        verified.append(record["model_id"])
        return check(record, evidence)

    def inspect(context):
        watermarks.append(context)
        return watermark(context)

    monkeypatch.setattr(service, "_answer_valid", verify)
    monkeypatch.setattr(service, "_source_watermark", inspect)
    assert [r["answer"] for r in service.list(CTX)] == ["Friday", "Friday"]
    assert sorted(verified) == sorted([mid, second]) and watermarks == [CTX] and provider.calls == 2


def test_batch_deduplicates_hints_and_reads_sources_once_in_scope(setup, monkeypatch):
    engine, service, provider, mid, cid, _ = setup
    other = service.create(CTX, "Launch date", "When does Project Zephyr launch?")["model_id"]
    for target in (mid, other):
        assert service.refresh(CTX, target)["answer"] == "Friday"
    repeated = [cid] * 20
    preview = service.delta_refresh(CTX, mid, repeated, refresh_now=False)
    assert preview["affected_cids"] == [cid]
    # Once warm, matching the same event across models should use the same
    # authorized corpus as a normal list. No unscoped point reads are needed.
    monkeypatch.setattr(engine, "get_evidence", lambda *args: pytest.fail("read raw evidence"))
    batch = service.delta_refresh(CTX, repeated, refresh_now=False)
    assert set(batch["affected_model_ids"]) == {mid, other} and batch["affected_count"] == 2
    assert batch["failed"] == batch["refreshed"] == 0 and provider.calls == 2


def test_consolidation_lists_models_once_and_requires_explicit_refresh(setup, monkeypatch):
    from mnemosyne.consolidation import ConsolidationWorker

    engine, service, provider, mid, cid, _ = setup
    worker = ConsolidationWorker(engine, [], grounded_provider_factory=lambda: provider)
    scans, original = [], engine.list_mental_model_records

    def trace(*args):
        scans.append(args)
        return original(*args)

    monkeypatch.setattr(engine, "list_mental_model_records", trace)
    for option in ("false", False, True):
        scans.clear()
        report = worker._trigger_mental_models_on_consolidation(
            "t", "main", [cid], {"user_id": "u", "refresh_mental_models": option})
        assert provider.calls == int(option is True)
        assert scans == [("t", "main")]
        assert report["affected_model_ids"] == [mid] and report["refreshed"] == provider.calls
    assert service.get(CTX, mid)["answer"] == "Friday"


def test_local_restart_cannot_treat_new_events_as_complete_history(tmp_path):
    store = tmp_path / "restart.json"
    with LocalMemoryEngine(store) as engine:
        service = MentalModelService(engine, Provider)
        add_source(engine)
        mid = service.create(CTX, "Launch", "When does Project Zephyr launch?")["model_id"]
        assert service.refresh(CTX, mid)["answer"] == "Friday"
        add_source(engine, "Correction: Project Zephyr launches Tuesday.")
        assert service.get(CTX, mid)["stale"]
    with LocalMemoryEngine(store) as reopened:
        service = MentalModelService(reopened, Provider)
        for n in range(5):
            add_source(reopened, f"Zebras roam the savannah in herd {n}.")
        assert service.get(CTX, mid)["stale"]
        assert service.refresh(CTX, mid)["answer"] == "Tuesday"


def test_batch_replays_each_source_interval_once_but_checks_each_question(setup, monkeypatch):
    engine, service, provider, mid, _, _ = setup
    mids = [mid] + [service.create(CTX, f"model {n}", "When does Project Zephyr launch?")["model_id"]
                    for n in range(8)]
    for key in mids:
        assert service.refresh(CTX, key)["answer"] == "Friday"
    unrelated = add_source(engine, "Zebras roam the savannah.")
    assert not service.get(CTX, mid)["stale"]  # warm the updated source snapshot
    replay, intervals = engine.mental_model_source_changes, []

    def changes(tenant, branch, after):
        intervals.append((tenant, branch, after))
        return replay(tenant, branch, after)

    monkeypatch.setattr(engine, "mental_model_source_changes", changes)
    preview = service.delta_refresh(CTX, [unrelated], refresh_now=False)
    assert set(preview["skipped_model_ids"]) == set(mids)
    assert len(intervals) == 1
    add_source(engine, "Correction: Project Zephyr launches Tuesday.")
    views = service.list(CTX)
    assert len(views) == len(mids) and all(v["stale"] and not v["answer"] for v in views)
    assert provider.calls == len(mids)


def test_local_restart_keeps_clean_answer_after_unrelated_changes(tmp_path):
    store = tmp_path / "clean.json"
    with LocalMemoryEngine(store) as engine:
        service = MentalModelService(engine, Provider)
        add_source(engine)
        mid = service.create(CTX, "Launch", "When does Project Zephyr launch?")["model_id"]
        assert service.refresh(CTX, mid)["answer"] == "Friday"
    with LocalMemoryEngine(store) as reopened:
        add_source(reopened, "Zebras roam the savannah.")
        assert MentalModelService(reopened).get(CTX, mid)["answer"] == "Friday"
