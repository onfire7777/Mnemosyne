"""Authenticated Codex lifecycle adapter with a hard, process-bounded deadline."""

import hashlib
import json
import os
import socket
import sys
import time
from datetime import UTC, datetime
from pathlib import Path


# The warm recall server (recall_server.py) answers prompt recall without the cold facade
# open (~6 s) and without importing runtime/mnemosyne in the hook process (~18 ms vs ~442 ms).
# When it is missing or fails, the hook lazily loads runtime/mnemosyne and uses the bounded cold path.
def _resolve_state():
    runtime_mod = sys.modules.get("runtime")
    if runtime_mod is not None and hasattr(runtime_mod, "STATE"):
        return Path(runtime_mod.STATE)
    return Path(os.environ.get("MNEMOSYNE_HOST_STATE", Path.home() / ".local/state/mnemosyne"))


STATE = _resolve_state()
RECALL_SOCKET = STATE / "recall.sock"
WARM_TIMEOUT = 6.5  # inside supervise()'s 8 s child deadline
# The registered prompt hook has a 15 s outer budget. Reserve time to emit
# the result and its confirmation. The detached preparation owns its own bounded
# deadline so a slow store need not drop the turn at the hook boundary.
PROMPT_BUDGET = 14.25
PROMPT_PROVIDER_BUDGET = 45.0
PREPARE_BUDGET = 75.0
PREPARED_CONTEXT_TTL = 3600.0
WARM_EMBED_DEADLINE = 4.0  # query embedding; past it the server answers by local recall


def _runtime():
    """Lazily load runtime.py only when the pure-stdlib warm socket fast-path is not used."""
    global STATE, RECALL_SOCKET
    import runtime as runtime_mod
    if hasattr(runtime_mod, "STATE"):
        STATE = Path(runtime_mod.STATE)
        RECALL_SOCKET = STATE / "recall.sock"
    return runtime_mod


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _is_subagent_fast(metadata):
    source = metadata.get("source")
    return bool(
        metadata.get("parent_thread_id")
        or source == "subagent"
        or isinstance(source, dict)
        and ("subagent" in source or source.get("parent_thread_id"))
    )


def _redact_error(text):
    try:
        from mnemosyne.hosts.codex import redact
        return redact(text)
    except Exception:
        import re
        cleaned = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}", "Bearer [REDACTED]", str(text))
        cleaned = re.sub(r"\b(?:sk-|ghp_|github_pat_|gbrain_at_)[A-Za-z0-9_-]{12,}", "[REDACTED]", cleaned)
        return re.sub(
            r"""(?i)((?:password|secret|api[_-]?key|access[_-]?token)["']?\s*[=:]\s*["']?)[^\s"',}]{8,}""",
            r"\1[REDACTED]",
            cleaned,
        )


def _can_use_fast_socket():
    """Enable pure-stdlib socket dispatch for installed hooks or explicit MNEMOSYNE_HOST_STATE."""
    if os.environ.get("MNEMOSYNE_HOST_STATE"):
        return True
    installed_dir = (Path(os.environ.get("MNEMOSYNE_HOST_ROOT", Path.home() / ".local/share/mnemosyne")) / "codex").resolve()
    try:
        return Path(__file__).resolve().parent == installed_dir
    except OSError:
        return False


class LazyFacade:
    """open_facade() that opens only when something touches the facade."""

    def __init__(self):
        self._real = None

    def _open(self):
        if self._real is None:
            self._context = _runtime().open_facade()
            self._real = self._context.__enter__()
        return self._real

    def __getattr__(self, name):
        return getattr(self._open(), name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self._context.__exit__(*exc) if self._real is not None else None


def fast_user_prompt(payload, deadline):
    """Return the warm response or a sanitized record of the attempted read."""
    session = str(payload.get("session_id") or "")
    if not session or os.environ.get("MNEMOSYNE_INTERNAL") == "1":
        return {}, None
    if os.environ.get("MNEMOSYNE_LOCAL_RECALL") == "1" or not RECALL_SOCKET.exists():
        return None, None
    start = time.monotonic()
    end = min(deadline, start + PROMPT_PROVIDER_BUDGET)
    budget = max(0.0, end - start)
    attempt = {"mode": "provider", "deadline_seconds": round(budget, 3)}
    request = {
        "tool": "codex_user_prompt",
        "payload": payload,
        "agent_id": "codex",
        "embed_deadline": min(WARM_EMBED_DEADLINE, budget),
        "budget_seconds": round(budget, 3),
    }

    def set_remaining_timeout(client):
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        client.settimeout(remaining)

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            set_remaining_timeout(client)
            client.connect(str(RECALL_SOCKET))
            set_remaining_timeout(client)
            attempt["submitted"] = True
            client.sendall((json.dumps(request, default=str) + "\n").encode())
            frame = bytearray()
            while not frame.endswith(b"\n"):
                set_remaining_timeout(client)
                chunk = client.recv(65536)
                if not chunk:
                    break
                frame.extend(chunk)
        reply = json.loads(frame)
        if not isinstance(reply, dict) or not isinstance(reply.get("result"), dict):
            attempt["status"] = "provider_error" if isinstance(reply, dict) and "error" in reply else "invalid_response"
            if isinstance(reply, dict) and reply.get("error") == "PermissionError":
                attempt["status"] = "permission_denied"
            return None, attempt
        mode = reply.get("mode", "provider")
        attempt.update(mode=mode, status="returned")
        output = dict(reply["result"])
        if isinstance(output.get("_mnemosyne_delivery"), dict):
            output["_mnemosyne_delivery"]["retrieval_execution"] = {
                "degraded": mode == "local", "attempts": [attempt], "provider_deadline_seconds": round(budget, 3),
            }
        return output, None
    except TimeoutError:
        attempt["status"] = "timeout"
    except OSError:
        attempt["status"] = "socket_error"
    except ValueError:
        attempt["status"] = "invalid_response"
    finally:
        attempt["seconds"] = round(time.monotonic() - start, 3)
    return None, attempt


def warm_prepare(arguments, session_id, *, tool="prepare_context", timeout=WARM_TIMEOUT):
    """The server's reply, or None when it is unavailable. A slow reply raises TimeoutError
    so supervise() moves on to its local retry instead of a cold open it cannot finish."""
    request = {"tool": tool, "arguments": arguments, "session_id": session_id, "agent_id": "codex",
               "embed_deadline": min(WARM_EMBED_DEADLINE, timeout), "budget_seconds": timeout}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        try:
            client.connect(str(RECALL_SOCKET))
            client.sendall((json.dumps(request, default=str) + "\n").encode())
            reply = client.makefile("rb").readline()
        except TimeoutError:
            raise
        except OSError:  # no server, refused, or closed by a restart
            return None
    reply = json.loads(reply) if reply else {}
    return reply if "result" in reply else None


def warm_invoke(facade, name, arguments, session_id=None):
    # Validating a capability refresh opens the facade to check the original
    # receipt. Its read is complete before we request the replacement context.
    if (name == "prepare_context" and isinstance(facade, LazyFacade)
            and os.environ.get("MNEMOSYNE_LOCAL_RECALL") != "1"
            and os.environ.get("MNEMOSYNE_DEDICATED_PROMPT") != "1"):
        reply = warm_prepare(arguments, session_id)
        if reply is not None:
            if reply.get("mode") == "local":
                # The adapter reports a local-recall answer as a degraded delivery.
                os.environ["MNEMOSYNE_LOCAL_RECALL"] = "1"
            return reply["result"]
    return _runtime().invoke(facade, name, arguments, session_id)


def warm_failure_search(query, session_id):
    """Read-only search for a failing tool call, warm server only, within half a second."""
    try:
        reply = warm_prepare({"query": query, "session_id": session_id}, session_id, tool="search", timeout=0.5)
    except TimeoutError:
        return None
    return reply["result"] if reply else None


def adapter(stage_callback=None):
    rt = _runtime()
    from mnemosyne.hosts.codex import CodexAdapter
    return CodexAdapter(state_dir=STATE, tenant_id=rt.TENANT, user_id=rt.USER,
        open_facade=LazyFacade, locked=rt.locked, invoke=warm_invoke, require_delivery_confirmation=True,
        report_command=[sys.executable, str(Path(__file__).resolve()), "--report-use"],
        stage_callback=stage_callback,
        # Codex CLI 0.173 accepts additionalContext on PostToolUse; MNEMOSYNE_FAILURE_RECALL=0 turns it off.
        failure_recall=None if os.environ.get("MNEMOSYNE_FAILURE_RECALL") == "0" else warm_failure_search)


def _diagnostic_identity(value):
    import re
    value = str(value or "")
    return value if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else hashlib.sha256(value.encode()).hexdigest()


def _stage_path(payload):
    import re
    identity = payload.get("_hook_diagnostic_id", "")
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}", identity):
        return None
    return STATE / ("hook-stage-" + identity + ".json")


def _write_stage(payload, stage, session, turn_id):
    path = _stage_path(payload)
    if path is None:
        return
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    row = {"stage": stage, "session_id": _diagnostic_identity(session),
           "turn_id": _diagnostic_identity(turn_id), "pid": os.getpid(),
           "at": datetime.now(UTC).isoformat()}
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        temporary.chmod(0o600)
        json.dump(row, stream)
    temporary.replace(path)


def handle(payload):
    return adapter(lambda stage, session, turn: _write_stage(payload, stage, session, turn)).handle(payload)


def _run_local_fallback(command, payload, deadline, attempts):
    """Run local-only bounded child directly after a warm socket timeout."""
    import subprocess
    environment = dict(os.environ, MNEMOSYNE_INTERACTIVE_READ="1",
                       MNEMOSYNE_PROVIDER_TIMEOUT="2.5", MNEMOSYNE_LOCAL_RECALL="1")
    start = time.monotonic()
    budget = max(0.0, deadline - start)
    execution = {"degraded": True, "attempts": attempts, "provider_deadline_seconds": PROMPT_PROVIDER_BUDGET}
    attempt = {"mode": "local", "deadline_seconds": round(budget, 3)}
    if budget <= 0:
        attempts.append({**attempt, "status": "deadline_exhausted", "seconds": 0.0})
        return None, execution
    try:
        result = subprocess.run(command, input=json.dumps(payload), text=True,
                                capture_output=True, timeout=budget, env=environment, check=True)
        response = json.loads(result.stdout)
        if not isinstance(response, dict):
            raise ValueError("host response must be an object")
        attempt["status"] = "returned"
        attempt["seconds"] = round(time.monotonic() - start, 3)
        attempts.append(attempt)
        return response, execution
    except subprocess.TimeoutExpired:
        attempt["status"] = "timeout"
    except subprocess.CalledProcessError as error:
        attempt.update(status="process_error", returncode=error.returncode)
    except (json.JSONDecodeError, ValueError):
        attempt["status"] = "invalid_response"
    attempt["seconds"] = round(time.monotonic() - start, 3)
    attempts.append(attempt)
    return None, execution


def supervise(payload, *, prompt_deadline=None, warm_attempt=None):
    """Kill a stuck provider process, then retry recall using only local sources.

    Capture retries are recovered from saved state/transcripts by maintenance;
    they never pretend a timed-out observation completed successfully.
    """
    from uuid import uuid4
    if warm_attempt is None:
        _runtime()
    payload = {**payload, "_hook_diagnostic_id": uuid4().hex}
    command = [sys.executable, str(Path(__file__).resolve()), "--child"]
    event = payload.get("hook_event_name")
    if event == "SessionEnd":
        # The host uses no SessionEnd reply and kills slow hooks: finish capture and
        # end_session in a detached child; the worker's recovery retries any failure.
        import subprocess
        environment = dict(os.environ, MNEMOSYNE_INTERACTIVE_READ="1", MNEMOSYNE_PROVIDER_TIMEOUT="2.5")
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, env=environment, start_new_session=True)
        payload.pop("_hook_diagnostic_id")
        child.stdin.write(json.dumps(payload).encode())
        child.stdin.close()
        return {}
    if prompt_deadline is not None:
        attempts = [warm_attempt] if warm_attempt is not None else []
        response = None
        if not attempts and os.environ.get("MNEMOSYNE_LOCAL_RECALL") != "1":
            remaining = min(PROMPT_PROVIDER_BUDGET, prompt_deadline - time.monotonic())
            if remaining > 0:
                from mnemosyne.hosts.deadlines import run_bounded
                response, execution = run_bounded(command, payload, primary_timeout=remaining, allow_local=False)
                attempts.extend(execution["attempts"])
        if response is None:
            if warm_attempt and warm_attempt.get("submitted") and warm_attempt["status"] in {"timeout", "socket_error", "invalid_response", "permission_denied"}:
                # The service may still be preparing this exact receipt. Do not start a
                # second preparation with an unconfirmed outcome from the first one.
                execution = {"degraded": True, "attempts": attempts, "provider_deadline_seconds": PROMPT_PROVIDER_BUDGET}
            else:
                response, execution = _run_local_fallback(command, payload, prompt_deadline, attempts)
    else:
        from mnemosyne.hosts.deadlines import run_bounded
        deadline = 8.0
        response, execution = run_bounded(command, payload, primary_timeout=deadline,
            allow_local=event in {"UserPromptSubmit", "HostCapabilities"})
    stage_path = _stage_path(payload)
    try:
        stage = json.loads(stage_path.read_text())
    except (OSError, ValueError):
        stage = {}
    finally:
        stage_path.unlink(missing_ok=True)
    if response is not None:
        if response.get('_mnemosyne_delivery'):
            response['_mnemosyne_delivery']['retrieval_execution'] = execution
        return response
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(STATE / 'host-attempts.jsonl', os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        record = {"event": event, "session_id": _diagnostic_identity(payload.get("session_id")),
                  "turn_id": _diagnostic_identity(payload.get("turn_id")),
                  "at": datetime.now(UTC).isoformat(), "last_stage": stage, **execution}
        os.write(descriptor, (json.dumps(record) + '\n').encode())
    finally:
        os.close(descriptor)
    if event in {"UserPromptSubmit", "HostCapabilities"}:
        return {"systemMessage": "Memory recall could not complete; this turn has no injected memory."}
    return {"systemMessage": "Memory capture is pending recovery from the retained transcript."}


def _log_delivery(delivery):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = STATE / 'deliveries.jsonl'
    record = {**delivery, 'status': 'returned', 'acknowledged': None, 'applied': None,
              'returned_at': datetime.now(UTC).isoformat()}
    directory = STATE / 'deliveries'
    directory.mkdir(exist_ok=True, mode=0o700)
    marker = directory / (_digest(delivery['receipt_id']) + '.json')
    temporary = marker.with_suffix('.tmp')
    temporary.write_text(json.dumps(record))
    temporary.chmod(0o600)
    temporary.replace(marker)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(descriptor, (json.dumps(record) + '\n').encode())
    finally:
        os.close(descriptor)


def _confirm_delivery(delivery):
    import fcntl
    lockdir = STATE / "deliveries"
    lockdir.mkdir(parents=True, mode=0o700, exist_ok=True)
    lockfd = os.open(lockdir / ".confirm.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lockfd, fcntl.LOCK_EX)
        if not (lockdir / (_digest(delivery["receipt_id"]) + ".json")).exists():
            _log_delivery(delivery)
    finally:
        os.close(lockfd)


def _serve_reader_ack(path, delivery):
    """The trusted worker confirms only after a reader has printed and opened the FIFO."""
    import errno
    marker = STATE / "deliveries" / (_digest(delivery["receipt_id"]) + ".json")
    deadline = time.monotonic() + PREPARED_CONTEXT_TTL
    while not marker.exists() and time.monotonic() < deadline:
        try:
            descriptor = os.open(path / "receipt-ack", os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            if error.errno == errno.ENXIO:
                time.sleep(0.15)
                continue
            return
        try:
            _confirm_delivery(delivery)
            os.write(descriptor, b"1")
        except BrokenPipeError:
            pass
        finally:
            os.close(descriptor)
        return


def _acknowledge_printed_context(path, receipt_id):
    """A read-only Codex shell can acknowledge bytes it already printed."""
    marker = STATE / "deliveries" / (_digest(receipt_id) + ".json")
    if marker.exists():
        return
    descriptor = os.open(path / "receipt-ack", os.O_RDONLY | os.O_NONBLOCK)
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if marker.exists():
                return
            try:
                if os.read(descriptor, 1) == b"1":
                    return
            except BlockingIOError:
                pass
            time.sleep(0.05)
        raise TimeoutError("the memory worker did not confirm printed context")
    finally:
        os.close(descriptor)


def _prompt_job_path(session, turn):
    return STATE / "prompt-jobs" / _digest([session, turn])


def _prompt_result(path, deadline):
    while time.monotonic() < deadline:
        try:
            return json.loads((path / "result.json").read_bytes())
        except FileNotFoundError:
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    return None


def _run_prompt_job(payload):
    path = _prompt_job_path(payload["session_id"], payload["turn_id"])
    deadline = time.monotonic() + PREPARE_BUDGET
    try:
        # A busy shared socket can queue unrelated host requests for longer
        # than an entire turn. This worker owns an authenticated facade with
        # the regular providers; its single child is reaped before a local
        # fallback on an explicit provider failure.
        os.environ["MNEMOSYNE_DEDICATED_PROMPT"] = "1"
        output = supervise(payload, prompt_deadline=deadline)
    except Exception as error:
        # Never put prompt text, recalled content or exception details in a failure note.
        output = {"systemMessage": "Mnemosyne prompt preparation failed (" + type(error).__name__ + ")."}
    delivery = output.get("_mnemosyne_delivery")
    if delivery:
        os.mkfifo(path / "receipt-ack", 0o600)
    temp = path / "result.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(output, stream, ensure_ascii=False, default=str)
    temp.replace(path / "result.json")
    if delivery:
        _serve_reader_ack(path, delivery)


def _submit_prompt(payload, deadline):
    import shlex
    import subprocess

    session, turn = payload.get("session_id"), payload.get("turn_id")
    if not session or os.environ.get("MNEMOSYNE_INTERNAL") == "1":
        return {}
    if _is_subagent_fast(payload):
        # A subagent's read-only recall is warm-only: it fails open instead of
        # starting a cold facade or a detached preparation.
        output, _ = (fast_user_prompt(payload, min(deadline, time.monotonic() + WARM_TIMEOUT))
                     if _can_use_fast_socket() else (None, None))
        return output or {}
    if not turn:  # Older hosts omit turn_id. Keep their existing synchronous behavior.
        output, attempt = fast_user_prompt(payload, deadline) if _can_use_fast_socket() else (None, None)
        return output if output is not None else supervise(payload, prompt_deadline=deadline, warm_attempt=attempt)
    path = _prompt_job_path(session, turn)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Readable only by this host account, including job files retained for idempotent
    # retry. Expire both completed and abandoned jobs after the short replay window.
    now = time.time()
    for previous in path.parent.iterdir():
        if (len(previous.name) != 64 or any(c not in "0123456789abcdef" for c in previous.name)
                or previous.is_symlink() or not previous.is_dir()):
            continue
        try:
            if now - previous.stat().st_mtime > PREPARED_CONTEXT_TTL:
                for filename in ("result.json", "result.tmp", "receipt-ack"):
                    (previous / filename).unlink(missing_ok=True)
                previous.rmdir()
        except OSError:
            continue
    created = False
    try:
        path.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        pass
    if created:
        try:
            worker = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--prepare-prompt"],
                                      stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True, text=True)
            worker.stdin.write(json.dumps(payload))
            worker.stdin.close()
        except OSError:
            path.rmdir()
            raise
    result = _prompt_result(path, deadline)
    if result is not None:
        return result
    command = shlex.join([sys.executable, str(Path(__file__).resolve()), "--await-context", str(session), str(turn)])
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
            "additionalContext": "Mnemosyne is still preparing this turn's authenticated memory context. "
                "Before working on the prompt, run this exact shell command once and read its JSON output. "
                "It waits for the existing preparation and returns its real context and receipt. " + command}}


def _await_prompt(session, turn):
    current = os.environ.get("CODEX_THREAD_ID")
    if current and current != session:
        raise PermissionError("the prepared context belongs to another chat")
    path = _prompt_job_path(session, turn)
    if path.is_symlink() or not path.is_dir() or time.time() - path.stat().st_mtime > PREPARED_CONTEXT_TTL:
        raise ValueError("the prompt preparation is missing or expired")
    age = max(0.0, time.time() - path.stat().st_mtime)
    result = _prompt_result(path, time.monotonic() + max(0.0, PREPARE_BUDGET - age) + 2)
    if result is None:
        return {"systemMessage": "Mnemosyne did not return a context for this turn."}
    return result


if __name__ == "__main__":
    child_failed = False
    started = time.monotonic()
    try:
        arguments = sys.argv[1:]
        if len(arguments) == 3 and arguments[0] == "--await-context":
            output = _await_prompt(arguments[1], arguments[2])
        else:
            payload = json.load(sys.stdin)
            if arguments == ["--prepare-prompt"]:
                _run_prompt_job(payload)
                raise SystemExit(0)
            if arguments == ["--report-use"]:
                payload["hook_event_name"] = "MemoryUse"
            elif arguments == ["--report-capabilities"]:
                payload["hook_event_name"] = "HostCapabilities"
            elif arguments not in ([], ["--child"]):
                raise ValueError("unsupported lifecycle hook arguments")
            if arguments == [] and payload.get("hook_event_name") == "UserPromptSubmit":
                output = _submit_prompt(payload, started + PROMPT_BUDGET)
            else:
                output = handle(payload) if arguments == ["--child"] else supervise(payload)
    except Exception as error:
        import traceback
        child_failed = True
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (STATE / "hook-errors.log").open("a") as log:
            (STATE / "hook-errors.log").chmod(0o600)
            log.write(datetime.now(UTC).isoformat() + " " + type(error).__name__ + "\n")
            log.write(_redact_error("".join(traceback.format_exception(error))) + "\n")
        output = {"systemMessage": "Mnemosyne lifecycle capture needs attention. Check the local hook error log."}
    delivery = output.pop('_mnemosyne_delivery', None) if sys.argv[1:] != ['--child'] else None
    awaiting = len(sys.argv) == 4 and sys.argv[1] == "--await-context"
    if awaiting and delivery:
        output = {"returnedReceiptId": delivery["receipt_id"], **output}
    print(json.dumps(output, ensure_ascii=False, default=str), flush=True)
    if delivery:
        if awaiting:
            _acknowledge_printed_context(_prompt_job_path(sys.argv[2], sys.argv[3]), delivery["receipt_id"])
        else:
            _confirm_delivery(delivery)
    elif awaiting:
        raise SystemExit(1)
    if child_failed and sys.argv[1:] == ["--child"]:
        raise SystemExit(1)
