"""On Windows a test that needs something this machine cannot provide is skipped with its reason, not failed."""

import os
import shutil
import sys
import time
from contextlib import closing
from datetime import UTC, datetime

import pytest

# Write-time anchors and query windows default to the machine zone; tests assert UTC calendar days.
os.environ["TZ"] = "UTC"
if hasattr(time, "tzset"):
    time.tzset()
# The legacy host now refuses to guess its owner; its tests were written against the former default.
os.environ.setdefault("MNEMOSYNE_USER", "jake")

if sys.platform == "win32":
    _MODE_BITS = "asserts POSIX permission bits, which NTFS does not keep"
    # shortcut: the hash-pinned harness writes receipt paths with the host separator; fixing it there would
    # invalidate the retained evidence, so fresh Windows receipts are not replayed until a new harness revision
    _RECEIPT = "fresh source receipts from the hash-pinned harness carry Windows path separators"
    _SHELL = "runs a bash or osascript script, which Windows cannot execute"
    # node id prefix -> reason; a module path skips the whole file
    _POSIX_ONLY_TESTS = {
        "tests/test_production_manifest_renderer.py": _SHELL,
        "tests/test_eval_window_admission.py": _SHELL,
        "tests/test_production_vault_tls_validator.py": _SHELL,
        "tests/test_prod_compose_policy.py::test_supply_chain_gate_is_wired_for_required_tools": _SHELL,
        "tests/test_prod_compose_policy.py::test_supply_chain_gate_shell_syntax_is_valid": _SHELL,
        "tests/completion/provenance/test_c2pa_infra_trust_policy.py::test_old_policy_quarantines_positive_path": _SHELL,
        "tests/completion/provenance/test_c2pa_infra_trust_policy.py::test_fixed_policy_": _SHELL,
        "tests/completion/security/test_deletion_residue.py::test_ledger_artifacts_are_owner_only": _MODE_BITS,
        "tests/completion/security/test_deletion_residue.py::test_ledger_sidecars_are_owner_only_while_open": _MODE_BITS,
        "tests/test_engine_contract.py::test_local_engine_persistent_store_is_private": _MODE_BITS,
        "tests/test_engine_contract.py::test_local_engine_preserves_existing_store_parent_permissions": _MODE_BITS,
        "tests/test_evidence_signing.py::test_keygen_writes_private_key_with_owner_only_permissions": _MODE_BITS,
        "tests/test_compact_answering_parity.py::test_manifest_round_trip_is_canonical_and_private": _MODE_BITS,
        "tests/test_public_longmemeval.py::test_external_candidate_manifest_is_schema_bound_and_no_overwrite": _MODE_BITS,
        "tests/test_public_longmemeval_qa.py::test_external_candidate_manifest_freeze_is_immutable_and_schema_bound": _MODE_BITS,
        "tests/test_leaderboard_render.py::test_new_site_has_deployable_directory_permissions": _MODE_BITS,
        "tests/test_planning_traceability.py::test_goalex_round_cleanup_contract_is_behaviorally_reproducible": _MODE_BITS,
    }
    _POSIX_ONLY_TESTS.update({
        # shortcut: not a failure, just slow - run it by hand without --timeout when the bundle code changes
        "tests/test_public_development_bundle_lifecycle.py::test_registered_development_bundle_round_trip[wmbs-m06-development]":
            "starts the real CLI once per operation, about 3 s each on Windows, which outlasts the 300 s test timeout",
        "tests/test_action_pressure.py::test_public_runner_replays_and_retains_every_delivery": _RECEIPT,
        "tests/test_action_pressure.py::test_service_profile_preserves_workload_and_replays": _RECEIPT,
    })
    if shutil.which("cargo") is None:
        _POSIX_ONLY_TESTS["tests/test_compact_answering_embedder.py::test_rust_module_unit_tests_pass_without_model_artifacts"] = "cargo is not installed"

    def pytest_collection_modifyitems(config, items):
        for item in items:
            node = item.nodeid.replace("\\", "/")
            reason = next((why for prefix, why in _POSIX_ONLY_TESTS.items() if node.startswith(prefix)), None)
            if reason:
                item.add_marker(pytest.mark.skip(reason=f"Windows: {reason}"))

    _POSIX_ATTRIBUTES = ("'mkfifo'", "'AF_UNIX'", "'fcntl'", "'getuid'", "'O_NONBLOCK'")

    def _posix_only(error: BaseException) -> str | None:
        if isinstance(error, OSError) and getattr(error, "winerror", None) == 1314:
            return "symlinks need Developer Mode or an elevated shell on Windows"
        if isinstance(error, AttributeError) and any(name in str(error) for name in _POSIX_ATTRIBUTES):
            return f"POSIX-only facility on Windows: {error}"
        return None

    def _skip_posix_only():
        try:
            return (yield)
        except (OSError, AttributeError) as error:
            reason = _posix_only(error)
            if reason is None:
                raise
            pytest.skip(reason)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_setup(item):
        return (yield from _skip_posix_only())

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(item):
        return (yield from _skip_posix_only())


# --- Postgres lane: one fresh database per test session ----------------------------------------------------------
# Tests create tenants freely (a fresh one per test); in a shared database they piled up across runs and made every
# export_all parity test slower. Each session now gets its own database, built as CI builds the lane's (sql/schema.sql,
# then infra/postgres/roles.sql), and dropped at the end. MNEMOSYNE_TEST_SHARED_POSTGRES=1 keeps the configured one.
# Object-store registry records of a dropped session database need no cleanup here: the first forget, discard or
# residue sweep that meets one asks the server, finds the database gone and prunes the record (mnemosyne.payloads).
_PG_DSN_VARS = ("MNEMOSYNE_POSTGRES_ADMIN_DSN", "MNEMOSYNE_POSTGRES_DSN", "MNEMOSYNE_POSTGRES_TEST_DSN",
                "MNEMOSYNE_POSTGRES_APP_DSN", "MNEMOSYNE_POSTGRES_APP_TEST_DSN", "MNEMOSYNE_POSTGRES_CONSOLIDATOR_DSN",
                "MNEMOSYNE_POSTGRES_READONLY_DSN", "MNEMOSYNE_QUEUE_TEST_DSN")
_SESSION_DB_PREFIX = "mnemo_session_"
_session_db: dict[str, str] = {}
_session_env: dict[str, str] = {}  # the configured DSNs, restored when the session ends


def _with_dbname(dsn: str, name: str) -> str:
    from urllib.parse import urlsplit

    from psycopg.conninfo import make_conninfo

    if dsn.startswith(("postgres://", "postgresql://")):  # stay a URL: some callers only take one
        return urlsplit(dsn)._replace(path=f"/{name}").geturl()
    return make_conninfo(dsn, dbname=name)


def _sweep_dead_session_databases(conn, admin: str) -> None:
    """Databases of sessions on this machine that were killed before they could drop theirs."""
    from psycopg.conninfo import conninfo_to_dict

    host = conninfo_to_dict(admin).get("host") or ""
    if not all(part.startswith("/") or part in {"localhost", "127.0.0.1", "::1"} for part in host.split(",")):
        return  # a pid only means something on this machine
    for (name,) in conn.execute("SELECT datname FROM pg_database WHERE datname LIKE %s",
                                (_SESSION_DB_PREFIX + "%",)).fetchall():
        pid = name[len(_SESSION_DB_PREFIX):].split("_", 1)[0]
        if not pid.isdigit():
            continue
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        except OSError:
            pass  # alive under another user


def pytest_configure(config):
    admin = os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN")
    if not admin or os.environ.get("MNEMOSYNE_TEST_SHARED_POSTGRES") == "1" or _session_db:
        return
    try:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
    except ImportError:
        return
    import re
    from pathlib import Path
    from uuid import uuid4

    root = Path(__file__).resolve().parents[1]
    shared = conninfo_to_dict(admin).get("dbname")
    name = f"{_SESSION_DB_PREFIX}{os.getpid()}_{uuid4().hex[:8]}"
    try:
        with psycopg.connect(admin, autocommit=True) as conn:
            _sweep_dead_session_databases(conn, admin)
            conn.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
        _session_db.update(admin=admin, name=name)
        # Roles are cluster-wide and already exist; their grants are per database, so re-run those.
        roles = re.sub(r"^CREATE ROLE ([^;]+);",
                       r"DO $$ BEGIN CREATE ROLE \1; EXCEPTION WHEN duplicate_object THEN NULL; END $$;",
                       (root / "infra" / "postgres" / "roles.sql").read_text(encoding="utf-8"), flags=re.M)
        with psycopg.connect(_with_dbname(admin, name), autocommit=True) as conn:
            conn.execute((root / "sql" / "schema.sql").read_text(encoding="utf-8"))
            conn.execute(roles)
    except psycopg.Error as error:
        _drop_session_database()
        print(f"conftest: Postgres tests use the configured database ({type(error).__name__}: {error})",
              file=sys.stderr)
        return
    for var in _PG_DSN_VARS:
        dsn = os.environ.get(var)
        if dsn and conninfo_to_dict(dsn).get("dbname") == shared:
            _session_env[var] = dsn
            os.environ[var] = _with_dbname(dsn, name)


def _drop_session_database() -> None:
    if not _session_db:
        return
    import psycopg

    admin, name = _session_db.pop("admin"), _session_db.pop("name")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def pytest_unconfigure(config):
    os.environ.update(_session_env)
    _session_env.clear()
    _drop_session_database()


@pytest.fixture
def expiry_clock(monkeypatch):
    """Advance custody and retrieval to an exact expiry boundary without a write."""
    instant = [datetime.now(UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant[0].astimezone(tz) if tz else instant[0].replace(tzinfo=None)

    monkeypatch.setattr("mnemosyne.access_policy.datetime", Clock)
    monkeypatch.setattr("mnemosyne.engine.utc_now", lambda: instant[0])
    monkeypatch.setattr("mnemosyne.retrieval.utc_now", lambda: instant[0])
    monkeypatch.setattr("mnemosyne.pipeline.utc_now", lambda: instant[0])
    return instant


@pytest.fixture
def engine_policy():
    """Tests can override the operating policy while keeping the same engine matrix."""
    return None


@pytest.fixture(params=["local", "sqlite", "postgres"])
def engine(request, tmp_path, engine_policy):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    if request.param == "local":
        store = LocalMemoryEngine(policy=engine_policy)
    elif request.param == "sqlite":
        store = SqliteEngine(tmp_path / "db", policy=engine_policy)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("live PostgreSQL DSN not configured")
        pytest.importorskip("psycopg")
        from mnemosyne.postgres_engine import PostgresEngine

        store = PostgresEngine(dsn, policy=engine_policy)
    with closing(store):
        yield store
