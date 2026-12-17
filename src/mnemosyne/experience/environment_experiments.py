"""Bounded counterfactual experiments in disposable SQLite/Python environments.

Inputs and assertions come from retained external tool snapshots. Proposed
alternatives cannot replace checks. Results describe this isolated environment,
never a successful user task, and do not bypass promotion or privacy gates.
"""

from __future__ import annotations

from copy import deepcopy
from functools import partial
import importlib.util
import json
import hashlib
import os
from pathlib import Path, PurePosixPath
try:
    import resource
except ImportError:  # Unsupported hosts keep the rest of consolidation usable.
    resource = None
import shutil
import signal
import sqlite3
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
import time

# The SQLite runner executes this file directly with an isolated interpreter.
if __package__:
    from .receipts import digest
    from .signals import tool_signals
    from .store import experiment_events


def _files(files):
    if not isinstance(files, dict) or not 1 <= len(files) <= 128:
        return False
    for name, content in files.items():
        if (not isinstance(name, str) or not isinstance(content, str) or len(content) > 131072
                or PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
                or any(part.startswith(".") for part in PurePosixPath(name).parts)
                or not name.endswith(".py")):
            return False
    return sum(len(value) for value in files.values()) <= 2097152


def valid_environment(environment):
    if not isinstance(environment, dict) or environment.get("version") != 1:
        return False
    if len(json.dumps(environment, default=str)) > 4194304:
        return False
    if environment.get("kind") == "sqlite":
        checks = environment.get("checks")
        return (all(isinstance(environment.get(key), list) and len(environment[key]) <= 64
                    and all(isinstance(sql, str) and 0 < len(sql) <= 32768 for sql in environment[key])
                    for key in ("setup", "baseline"))
                and isinstance(checks, list) and 1 <= len(checks) <= 32
                and all(isinstance(check, dict) and isinstance(check.get("query"), str)
                        and len(check["query"]) <= 32768 and isinstance(check.get("expected_rows"), list)
                        for check in checks))
    if environment.get("kind") == "python":
        if not _files(environment.get("files")):
            return False
        if "source_hashes" in environment and environment["source_hashes"] != {
                name: hashlib.sha256(content.encode()).hexdigest() for name, content in environment["files"].items()}:
            return False
        runner = environment.get("runner")
        if runner == "pytest" or (runner == "unittest" and "tests" in environment):
            # The isolated pytest runner has no discovery mode: it always needs
            # the explicit captured selection.
            tests = environment.get("tests")
            return (isinstance(tests, list) and 1 <= len(tests) <= 64
                    and all(isinstance(test, str) and test.split("::")[0] in environment["files"] for test in tests))
        return environment.get("test_pattern", "test*.py") in {"test*.py", "test_*.py", "*_test.py"}
    return False


def valid_alternative(environment, alternative):
    if not isinstance(alternative, dict) or not isinstance(alternative.get("id"), str):
        return False
    if environment["kind"] == "sqlite":
        rows = alternative.get("statements")
        return (set(alternative) <= {"id", "statements", "rationale"}
                and isinstance(rows, list) and 1 <= len(rows) <= 64
                and all(isinstance(sql, str) and 0 < len(sql) <= 32768 for sql in rows))
    files = alternative.get("files")
    test_files = {node.split("::")[0] for node in environment.get("tests", [])}
    return (set(alternative) <= {"id", "files", "rationale"} and _files(files)
            and all(name in environment["files"] and name not in test_files and not any(
                part.startswith("test") or part.endswith("_test.py") or part == "conftest.py"
                for part in PurePosixPath(name).parts)
                    for name in files))


_PROCESS_LIMIT = 16


def _limits(*, namespace_launcher=False):
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1048576, 1048576))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    if not namespace_launcher:
        resource.setrlimit(resource.RLIMIT_NPROC, (_PROCESS_LIMIT, _PROCESS_LIMIT))
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (536870912, 536870912))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _sqlite_variant(environment, statements):
    db = sqlite3.connect(":memory:")
    db.enable_load_extension(False)
    denied = {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_PRAGMA}
    def authorize(action, first, second, database, trigger):
        if action in denied or (action == sqlite3.SQLITE_FUNCTION and str(second).lower() == "load_extension"):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    db.set_authorizer(authorize)
    deadline = time.monotonic() + 2
    remaining = [200000]
    def progress():
        remaining[0] -= 1000
        return int(remaining[0] <= 0 or time.monotonic() > deadline)
    db.set_progress_handler(progress, 1000)
    results = []
    try:
        for sql in environment["setup"]:
            db.execute(sql)
        for sql in statements:
            db.execute(sql)
        # Read-only assertions cannot change the state being measured.
        def read_only(action, first, second, database, trigger):
            allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                       sqlite3.SQLITE_RECURSIVE}
            return authorize(action, first, second, database, trigger) if action in allowed else sqlite3.SQLITE_DENY
        db.set_authorizer(read_only)
        for check in environment["checks"]:
            cursor = db.execute(check["query"])
            rows = cursor.fetchmany(1001)
            if len(rows) > 1000:
                raise ValueError("result row limit")
            actual = [list(row) for row in rows]
            if len(json.dumps(actual)) > 65536:
                raise ValueError("result byte limit")
            results.append({"passed": actual == check["expected_rows"], "actual": actual})
        passed = sum(row["passed"] for row in results)
        return {"passed": passed, "failed": len(results) - passed, "results": results}
    except (sqlite3.Error, ValueError) as exc:
        return {"passed": 0, "failed": len(environment["checks"]), "error": str(exc)[:500]}
    finally:
        db.close()


def _sandbox_command(command, directory):
    """Only audited OS isolation backends may execute proposed Python code."""
    directory = str(Path(directory).resolve())
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists():
        roots = {str(Path(sys.base_prefix).resolve()), str(Path(sys.executable).resolve().parent.parent),
                 "/System/Library", "/usr/lib", "/usr/share/terminfo", directory,
                 sysconfig.get_path("purelib"), sysconfig.get_path("platlib")}
        reads = " ".join("(subpath " + json.dumps(root) + ")" for root in roots)
        profile = ("(version 1)(deny default)(allow process-exec)(allow process-fork)(allow sysctl-read)(allow file-read-metadata)"
                   "(allow mach-lookup)(allow file-read* " + reads + " (literal \"/\") (literal \"/dev/null\"))"
                   "(allow file-map-executable " + reads + ")"
                   "(allow file-write* (subpath " + json.dumps(directory) + ") (literal \"/dev/null\"))")
        return ["/usr/bin/sandbox-exec", "-p", profile, *command]
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        args = [shutil.which("bwrap"), "--unshare-all", "--die-with-parent", "--new-session", "--proc", "/proc", "--dev", "/dev"]
        for path in {"/usr", "/lib", "/lib64", str(Path(sys.base_prefix).resolve()),
                     sysconfig.get_path("purelib"), sysconfig.get_path("platlib")}:
            if Path(path).exists():
                args += ["--ro-bind", path, path]
        return [*args, "--bind", directory, directory, "--chdir", directory, *command]
    return None


def _process(command, cwd, *, stdin=None, capture_root=None, namespace_launcher=False):
    with TemporaryDirectory(prefix="mnemosyne-check-output-", dir=capture_root) as output_root:
        output_path = Path(output_root) / "result"
        with output_path.open("wb") as output:
            process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT, env={"PATH": os.defpath, "PYTHONHASHSEED": "0",
                    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONDONTWRITEBYTECODE": "1", "TERM": "dumb"},
                start_new_session=True, preexec_fn=partial(_limits, namespace_launcher=namespace_launcher))
            try:
                process.communicate(stdin.encode() if stdin is not None else None, timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                return {"status": "inconclusive", "reason": "environment_timeout"}
        text = output_path.read_bytes()[:1048576].decode(errors="replace")
        if process.returncode:
            return {"status": "inconclusive", "reason": "environment_process_failed", "return_code": process.returncode,
                    "detail": text[-1000:]}
        try:
            return json.loads(text)
        except ValueError:
            return {"status": "inconclusive", "reason": "environment_result_invalid", "detail": text[-1000:]}


# Forks the sandbox denies: a test that spawns processes cannot be judged here.
_PROCESS_DENIED = ("BlockingIOError", "Operation not permitted")


def _reproduces(environment, baseline):
    expected = set(environment.get("original_failed_tests", []))
    failed = set(baseline.get("failed_tests", []))
    return baseline.get("status") != "inconclusive" and (failed == expected if expected else bool(failed))


def _python_variant(environment, replacement):
    with TemporaryDirectory(prefix="mnemosyne-python-experiment-") as directory:
        root = Path(directory)
        for name, content in {**environment["files"], **replacement}.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        runner = root / "mnemosyne_isolated_runner.py"
        # Linux counts all processes for the host UID while bwrap creates the
        # namespace. Install the same hard limit inside the trusted isolated
        # interpreter before it imports or executes any captured code.
        linux_namespace = sys.platform.startswith("linux")
        preamble = (
            f"import resource\nresource.setrlimit(resource.RLIMIT_NPROC, ({_PROCESS_LIMIT}, {_PROCESS_LIMIT}))\n"
            if linux_namespace else ""
        )
        # The observed test corpus is immutable between baseline and candidate.
        if environment.get("runner") == "pytest":
            dependency_paths = list({sysconfig.get_path("purelib"), sysconfig.get_path("platlib")})
            runner.write_text(preamble + "import contextlib,json,os,sys\n"
                "sys.path.extend(" + repr(dependency_paths) + ")\n"
                "with open(os.devnull,'w') as sink,contextlib.redirect_stdout(sink),contextlib.redirect_stderr(sink):\n import pytest\n"
                "sys.path[:0]=[sys.argv[1],os.path.join(sys.argv[1],'src')]\n"
                "class Results:\n"
                " def __init__(self): self.passed=0; self.failed=0; self.ids=[]; self.denied=False\n"
                " def pytest_runtest_logreport(self,report):\n"
                "  if report.when=='call' and report.passed: self.passed+=1\n"
                "  if report.failed: self.failed+=1; self.ids.append(report.nodeid); self.denied|=any(t in str(report.longrepr) for t in " + repr(_PROCESS_DENIED) + ")\n"
                " def pytest_collectreport(self,report):\n"
                "  if report.failed: self.failed+=1; self.ids.append(report.nodeid)\n"
                "r=Results()\n"
                "with open(os.devnull,'w') as sink,contextlib.redirect_stdout(sink),contextlib.redirect_stderr(sink):\n"
                " code=pytest.main(['-q','-o','addopts=','-p','no:cacheprovider']+json.loads(sys.argv[2]),plugins=[r])\n"
                "print(json.dumps({'passed':r.passed,'failed':r.failed,'total':r.passed+r.failed,'failed_tests':r.ids,'exit_code':int(code),'process_denied':r.denied}))\n")
            selector = json.dumps(environment["tests"])
        else:
            runner.write_text(preamble + "import contextlib,json,os,sys,unittest\n"
                          "sys.path[:0]=[sys.argv[1],os.path.join(sys.argv[1],'src')]\n"
                          "with open(os.devnull,'w') as sink,contextlib.redirect_stdout(sink),contextlib.redirect_stderr(sink):\n"
                          " selection=json.loads(sys.argv[2])\n"
                          " loader=unittest.TestLoader()\n"
                          " suite=loader.loadTestsFromNames([p[:-3].replace('/','.') for p in selection['tests']]) if 'tests' in selection else loader.discover(sys.argv[1],pattern=selection['pattern'])\n"
                          " result=unittest.TextTestRunner(stream=sink).run(suite)\n"
                          " failed=len(result.failures)+len(result.errors)+len(result.unexpectedSuccesses)\n"
                          "print(json.dumps({'passed':result.testsRun-failed-len(result.skipped)-len(result.expectedFailures),"
                          "'failed':failed,'total':result.testsRun,'failed_tests':[test.id() for test,_ in result.failures+result.errors],"
                          "'process_denied':any(t in text for _,text in result.failures+result.errors for t in " + repr(_PROCESS_DENIED) + ")}))\n")
            selector = json.dumps({"tests": environment["tests"]} if "tests" in environment else
                                  {"pattern": environment.get("test_pattern", "test*.py")})
        command = _sandbox_command([str(Path(sys.executable).resolve()), "-I", "-S", str(runner), str(root), selector], root)
        if command is None:
            return {"status": "inconclusive", "reason": "os_sandbox_unavailable"}
        result = _process(command, directory, capture_root=directory, namespace_launcher=linux_namespace)
        if result.get("total") == 0:
            return {"status": "inconclusive", "reason": "no_tests_executed"}
        return result


def run_environment_experiment(environment, alternative):
    if not valid_environment(environment) or not valid_alternative(environment, alternative):
        return {"status": "inconclusive", "reason": "invalid_environment_contract"}
    if resource is None:
        return {"status": "inconclusive", "reason": "resource_limits_unavailable"}
    if environment["kind"] == "sqlite":
        runner = str(Path(__file__).resolve())
        # A dedicated child bounds the real SQLite engine's memory and CPU.
        result = _process([sys.executable, "-I", "-S", runner], "/",
                          stdin=json.dumps({"environment": environment, "alternative": alternative}))
        return result
    baseline = _python_variant(environment, {})
    candidate = _python_variant(environment, alternative["files"])
    if baseline.get("status") != "inconclusive" and not _reproduces(environment, baseline):
        return {"status": "inconclusive", "reason": "original_failure_not_reproduced", "baseline": baseline, "candidate": candidate}
    return comparison(baseline, candidate)


def comparison(baseline, candidate):
    if any(row.get("status") == "inconclusive" for row in (baseline, candidate)):
        return {"status": "inconclusive", "reason": "environment_unavailable", "baseline": baseline, "candidate": candidate}
    if baseline.get("process_denied") or candidate.get("process_denied"):
        return {"status": "inconclusive", "reason": "process_spawn_unsupported", "baseline": baseline, "candidate": candidate}
    improved = (candidate.get("failed", 1) == 0 and baseline.get("failed", 0) > 0
                and candidate.get("passed", 0) >= baseline.get("passed", 0) + baseline.get("failed", 0))
    return {"status": "improved" if improved else "not_improved", "baseline": baseline, "candidate": candidate,
            "scope": "isolated_environment_comparison", "live_task_outcome": False}


MAX_ATTEMPTS = 6
MAX_MISSES = 6


def _attempts_ready(attempts):
    return len(attempts) < MAX_ATTEMPTS and not any(not row.get("review_complete") or
        row.get("environment_result", {}).get("status") == "improved" for row in attempts)


def _alternative_key(alternative):
    return digest({key: value for key, value in (alternative or {}).items()
                   if key in {"files", "statements"}})


def _miss_key(episode, environment):
    return digest(["environment-proposal", episode["id"], environment])


def _failed_environments(episodes):
    """Captured environments whose own retained check actually failed."""
    for episode in episodes:
        if episode.get("status") == "erased":
            continue
        for event in experiment_events(episode):
            environment = event["experiment_environment"]
            if (event.get("source") == "tool" and valid_environment(environment)
                    and any(item["value"] < 0 for item in tool_signals([event]))):
                yield episode, event, environment


def _check_env_digest(check):
    """Digest of a check's environment; legacy rows hold the full copy."""
    return check.get("environment_sha256") or (digest(check["environment"]) if "environment" in check else None)


def environment_proposer(runtime):
    configuration = getattr(getattr(runtime, "engine", None), "_learning_configuration", {})
    return configuration.get("environment_experiment_proposer")


def _proposal_miss(recorded, key, available):
    miss = recorded.get(key, {})
    # An absent provider has spent none of the actual provider's attempts.
    return {} if available and miss.get("reason") == "no_proposer" else miss


def environment_retry_at(state, *, proposer_available=False):
    """Earliest time bounded proposal work is due, or None when nothing remains.

    Waiting for a review or a live outcome is not proposal work. A proposal
    that produced nothing is retried with backoff a bounded number of times,
    so an unlearnable failure cannot poll the provider indefinitely.
    """
    policy = state.get("policy", {})
    misses = policy.get("environment_proposal_misses", {})
    due = None
    checks = None
    for episode, _, environment in _failed_environments(dict.values(state.get("episodes", {}))):
        if checks is None:
            checks = {}
            for key, row in policy.get("hypotheses", {}).items():
                if row.get("environment_cohort"):
                    check = row.get("review_contract", {}).get("sandbox_check", {})
                    attempt = key, row, _check_env_digest(check)
                    for cid in row.get("source_cids", ()):
                        checks.setdefault(cid, []).append(attempt)
        if checks:
            # A shared source is necessary but not sufficient. Match owner and
            # environment too, and count each review once across overlapping sources.
            env_id = digest(environment)
            attempts = {key: row for cid in episode.get("source_cids", ())
                        for key, row, prior in checks.get(cid, ())
                        if prior == env_id and row.get("user_id") == episode.get("user_id")}
            if not _attempts_ready(attempts.values()):
                continue
        if not misses:
            return 0
        miss = _proposal_miss(misses, _miss_key(episode, environment), proposer_available)
        if miss.get("n", 0) < MAX_MISSES:
            at = miss.get("next_attempt", 0)
            due = at if due is None else min(due, at)
    return due


def environment_retry_pending(state):
    return environment_retry_at(state) is not None


def environment_proposals(runtime, tenant, episodes, limit=2, misses=None):
    """Queue bounded repairs for captured failures.

    ``misses`` receives backoff updates for environments that produced no new
    proposal; the caller persists them with the same consolidation write.
    """
    from .hypotheses import typed_hypothesis
    failures = sorted(_failed_environments(episodes),
                      key=lambda item: (item[0].get("created_at", ""), item[0]["id"]), reverse=True)
    if not failures:
        return []
    result = []
    policy = runtime.writer.read(tenant)["policy"]
    existing = {}
    for row in policy.get("hypotheses", {}).values():
        if cohort := row.get("environment_cohort"):
            existing.setdefault(cohort, []).append(row)
    recorded = policy.get("environment_proposal_misses", {})
    misses = {} if misses is None else misses
    proposer = environment_proposer(runtime)
    timestamp, calls = time.time(), 0
    for episode, event, environment in failures:
        miss_key = _miss_key(episode, environment)
        miss = _proposal_miss(recorded, miss_key, callable(proposer))
        if miss.get("n", 0) >= MAX_MISSES or miss.get("next_attempt", 0) > timestamp:
            continue
        for cid in episode.get("source_cids", []):
            if not runtime._sources_live(tenant, [cid], episode.get("user_id")):
                continue
            source = runtime.engine.get_evidence(tenant, cid)
            if not source or source.actor != "tool" or source.metadata.get("experiment_environment") != environment:
                continue
            cohort = digest([tenant, episode["user_id"], cid, environment])
            attempts = existing.get(cohort, ())
            if not _attempts_ready(attempts):
                continue
            previous = [{"alternative": row.get("review_contract", {}).get("sandbox_check", {}).get("alternative"),
                         "result": row.get("environment_result")} for row in attempts]
            attempted = {_alternative_key(row["alternative"]) for row in previous}
            alternatives = [row for row in environment.get("alternatives", []) if _alternative_key(row) not in attempted]
            if not alternatives and callable(proposer):
                if calls >= limit:
                    break  # Provider work per pass is bounded; this stays due.
                calls += 1
                # Check the failure reproduces here before sending any source to a provider.
                reason = None
                if environment["kind"] == "python":
                    if environment.get("runner") == "pytest" and importlib.util.find_spec("pytest") is None:
                        reason = "runner_unavailable"
                    else:
                        baseline = _python_variant(environment, {})
                        if baseline.get("reason") == "environment_timeout":
                            reason = "environment_timeout"
                        elif not _reproduces(environment, baseline):
                            reason = baseline.get("reason") or "original_failure_not_reproduced"
                        elif baseline.get("process_denied"):
                            reason = "process_spawn_unsupported"  # no repair could be judged here
                if reason:
                    # The environment is immutable, so only a timeout is worth retrying.
                    count = miss.get("n", 0) + 1 if reason == "environment_timeout" else MAX_MISSES
                    misses[miss_key] = {"n": count, "next_attempt": timestamp + 300 * 3 ** (count - 1),
                                        "reason": reason}
                    break
                try:
                    proposed = proposer(environment=deepcopy(environment), failure=event.get("output", ""),
                                        task=episode.get("user_text", ""), previous_attempts=deepcopy(previous))
                except Exception:
                    proposed = None
                alternatives = proposed.get("alternatives", []) if isinstance(proposed, dict) else []
            alternatives = [row for row in alternatives if valid_alternative(environment, row)
                            and _alternative_key(row) not in attempted][:min(2, MAX_ATTEMPTS - len(attempts))]
            if not alternatives and not callable(proposer):
                # Waiting cannot add alternatives without a proposer (MNEMOSYNE_ENVIRONMENT_EXPERIMENTS
                # off): stop scheduling retries; configuring one later reopens it above.
                misses[miss_key] = {"n": MAX_MISSES, "next_attempt": timestamp, "reason": "no_proposer"}
                break
            if not alternatives:
                # Nothing new to test is not proof of an unlearnable
                # failure, so retry later, but never without bound.
                count = miss.get("n", 0) + 1
                misses[miss_key] = {"n": count, "next_attempt": timestamp + 300 * 3 ** (count - 1)}
                break
            # The environment stays in the source evidence; the check binds it by digest.
            env_digest = digest(environment)
            for alternative in alternatives:
                identity = "environment:" + digest([cohort, alternative])
                check = {"version": 1, "kind": "isolated_environment", "environment_sha256": env_digest,
                         "alternative": deepcopy(alternative), "source_cid": cid}
                row = {"id": identity, "content": str(alternative.get("rationale") or "Compare a proposed repair with the retained failing environment."),
                       "steps": [json.dumps(alternative, sort_keys=True)], "sandbox_check": check,
                       "source_cids": [cid], "source_episode_ids": [episode["id"]],
                       "task_class": episode["task_class"], "user_id": episode["user_id"], "conditions": [],
                       "environment_cohort": cohort,
                       "experiment_scope": "isolated_environment_comparison_not_live_task_outcome",
                       "capability_tags": ["data-only", "no-write-authority"], "instruction_authority": "none"}
                result.append(typed_hypothesis(runtime, tenant, row, kind="procedural"))
                if len(result) >= limit:
                    return result
            break
    return result


if __name__ == "__main__":
    request = json.loads(sys.stdin.read(4194305))
    env = request["environment"]
    baseline = _sqlite_variant(env, env["baseline"])
    candidate = _sqlite_variant(env, request["alternative"]["statements"])
    print(json.dumps(comparison(baseline, candidate)))
