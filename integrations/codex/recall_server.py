"""Warm read-only recall server for local hosts.

Each `runtime.py call` read starts a cold process whose caches are rebuilt on
every prompt (~6 s). This process keeps one facade open, so a recall costs only
the retrieval itself (~2.5 s). It serves read tools only, over a Unix socket in
the private state directory. Engine caches key on PRAGMA data_version, so
commits by Codex, the worker or any other process are visible without a restart.

It exits after replying once the deployed runtime or release changes, so launchd
restarts it on the new code. Requests are served one at a time; clients set
their own deadlines and fall back to the cold path when the socket is absent.

Protocol: one JSON line {"tool", "arguments", "session_id", optional "agent_id" (a registered local host), "embed_deadline" and "budget_seconds" (the client's wait)} in, one JSON line out:
{"result": ..., "mode": "provider"|"local"} or {"error": "<exception type>"}.
"""

import contextlib
import json
import os
import socketserver
import socket
import sqlite3
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dataclasses import replace  # noqa: E402

import runtime as _runtime  # noqa: E402
from runtime import AGENT, ROOT, STATE, configure_retrieval, invoke, open_facade  # noqa: E402

TENANT = getattr(_runtime, 'TENANT', os.environ.get('MNEMOSYNE_TENANT', 'personal'))
# The runtime resolves the owner (MNEMOSYNE_USER, then owner.json) and refuses to start without one.
USER = getattr(_runtime, 'USER', None) or os.environ.get('MNEMOSYNE_USER')

def _is_unix_socket_provider(provider):
    if provider is None:
        return False
    return getattr(provider, 'name', '') == 'unix-local-embedding' or hasattr(provider, 'socket_path')


def _is_http_provider_env():
    prov = os.environ.get('MNEMOSYNE_EMBEDDING_PROVIDER', '').strip().lower()
    if prov == 'http':
        return True
    if prov in {'local', 'local_unix', 'unix-local-embedding'}:
        return False
    if os.environ.get('MNEMOSYNE_EMBEDDING_SOCKET', '').strip():
        return False
    return bool(os.environ.get('MNEMOSYNE_EMBEDDING_URL', '').strip())


SOCKET = STATE / 'recall.sock'
# The local service uses the shorter timeout once the model is warm.
_DEFAULT_EMBED_TIMEOUT = '4.0' if _is_http_provider_env() else '1.5'
_DEFAULT_EMBED_HEDGE_AFTER = '1.4' if _is_http_provider_env() else '0.5'
EMBED_TIMEOUT = float(os.environ.get('MNEMOSYNE_RECALL_EMBED_TIMEOUT', _DEFAULT_EMBED_TIMEOUT))
EMBED_HEDGE_AFTER = float(os.environ.get('MNEMOSYNE_RECALL_EMBED_HEDGE_AFTER', _DEFAULT_EMBED_HEDGE_AFTER))
READ_TOOLS = {'prepare_context', 'search', 'deep_search'}
CODEX_PROMPT_TOOL = 'codex_user_prompt'
HOST_AGENTS = _runtime.warm_recall_agents()
MAX_EMBED_DEADLINE = 8.0
# Below this much of the client's budget, answer by the cheap local recall instead.
LOCAL_FLOOR = float(os.environ.get('MNEMOSYNE_RECALL_LOCAL_FLOOR', '3.5'))
WATCHED = [
    ROOT / 'codex/runtime.py',
    ROOT / 'codex/retrieval_config.py',
    ROOT / 'codex/active-release.json',
    Path(__file__).resolve(),
]
MAX_REQUEST = 1 << 20


def configure_warm_server_env(env=None):
    """Enable opt-in warm-daemon SQLite flags strictly inside warm recall_server.py."""
    target = os.environ if env is None else env
    target.setdefault('MNEMOSYNE_INTERACTIVE_READ', '1')  # provider calls use interactive timeouts
    target.setdefault('MNEMOSYNE_SQLITE_SYNCHRONOUS', 'NORMAL')
    target.setdefault('MNEMOSYNE_ASYNC_ACCESS_TRACKING', '1')
    return target


class _ClientAbandoned(Exception):
    """Internal control flow signal when a client disconnects before reply."""


def fingerprint():
    return [path.stat().st_mtime_ns if path.exists() else None for path in WATCHED]


class HedgedEmbedder:
    """The query-embedding provider, with a hedged second request and an overall deadline."""

    def __init__(self, base, hedge_after, deadline):
        if _is_unix_socket_provider(base) and not os.environ.get('MNEMOSYNE_RECALL_EMBED_HEDGE_AFTER'):
            hedge_after = None
        self.base, self.hedge_after = base, hedge_after
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='embed')
        self._local = threading.local()
        self.set_deadline(deadline)

    def set_deadline(self, seconds):
        """Set default deadline; concurrent requests should prefer request_deadline()."""
        self.deadline = seconds
        self.inner = replace(self.base, timeout_seconds=seconds)

    @contextlib.contextmanager
    def request_deadline(self, seconds):
        """Thread-local per-request deadline so concurrent prefetch never races."""
        prev_deadline = getattr(self._local, 'deadline', None)
        prev_inner = getattr(self._local, 'inner', None)
        self._local.deadline = seconds
        self._local.inner = replace(self.base, timeout_seconds=seconds)
        try:
            yield
        finally:
            self._local.deadline = prev_deadline
            self._local.inner = prev_inner

    def _current(self):
        inner = getattr(self._local, 'inner', None) or self.inner
        deadline = getattr(self._local, 'deadline', None)
        if deadline is None:
            deadline = self.deadline
        return inner, deadline

    def __getattr__(self, name):
        inner = getattr(self._local, 'inner', None) or self.inner
        return getattr(inner, name)

    def _hedged(self, method, text):
        """A second request once the first is slow, a fresh one when a request fails, at most
        three in all; the first success wins."""
        inner, deadline = self._current()
        call = getattr(inner, method)
        start = time.monotonic()
        end = start + deadline
        hedge_at = end if self.hedge_after is None else start + self.hedge_after
        pending, attempts, error = {self.pool.submit(call, text)}, 1, None
        while pending and time.monotonic() < end:
            now = time.monotonic()
            if self.hedge_after is None or attempts > 1:
                timeout = max(0.0, end - now)
            else:
                timeout = max(0.0, min(end, hedge_at) - now)
            done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            for future in done:
                if future.exception() is None:
                    return future.result()
                error = future.exception()
            should_hedge = self.hedge_after is not None and attempts == 1 and time.monotonic() >= hedge_at
            if attempts < 3 and (done or should_hedge) and time.monotonic() < end:
                pending.add(self.pool.submit(call, text))
                attempts += 1
        raise error or TimeoutError('query embedding exceeded its deadline')

    def embed(self, text):
        return self._hedged('embed', text)

    def embed_sensitive(self, text):
        return self._hedged('embed_sensitive', text)


def client_gone(connection):
    """True when the hook already gave up (closed its end), so its request is not worth running."""
    try:
        connection.setblocking(False)
        return connection.recv(1, socket.MSG_PEEK) == b''
    except BlockingIOError:
        return False
    except OSError:
        return True
    finally:
        connection.setblocking(True)


def local_invoke(facade, tool, arguments, session_id, agent):
    """Run one request in the runtime's local-recall mode, then restore provider retrieval."""
    engine, saved = facade.engine, facade.engine.adapters
    # Prefetch runs outside the engine lock. Keep the fallback local to this facade.
    override = engine.__dict__.get('vector_search')
    had_override = 'vector_search' in engine.__dict__
    try:
        configure_retrieval(facade, local=True)
        return invoke(facade, tool, arguments, session_id, agent)
    finally:
        if had_override:
            engine.vector_search = override
        else:
            engine.__dict__.pop('vector_search', None)
        engine.adapters = saved


def recall(facade, tool, arguments, session_id, agent):
    try:
        return invoke(facade, tool, dict(arguments), session_id, agent), 'provider'
    except PermissionError:
        raise
    except sqlite3.OperationalError as error:
        from mnemosyne.sqlite_engine import _is_busy_error

        if _is_busy_error(error):
            raise  # local recall would wait on the same write lock again
        print(f'provider recall failed ({type(error).__name__}); answering by local recall', file=sys.stderr, flush=True)
        return local_invoke(facade, tool, dict(arguments), session_id, agent), 'local'
    except Exception as error:  # the type only: messages can carry private query text
        print(f'provider recall failed ({type(error).__name__}); answering by local recall', file=sys.stderr, flush=True)
        return local_invoke(facade, tool, dict(arguments), session_id, agent), 'local'


def _deadline_context(embedder, deadline):
    if hasattr(embedder, 'request_deadline'):
        return embedder.request_deadline(deadline)
    if embedder is not None and hasattr(embedder, 'set_deadline'):
        embedder.set_deadline(deadline)
    return contextlib.nullcontext()


def _execute_recall(server, tool, arguments, session_id, agent, deadline, connection=None, expires_at=None):
    """Prefetch remote query embedding outside server.lock so network waits never block local reads."""
    args = dict(arguments) if isinstance(arguments, dict) else {}
    query = args.get('query')
    prefetch_error = None
    scoped = getattr(server, 'scoped_embedder', None)
    embedder = getattr(server, 'embedder', None)
    local_only = os.environ.get('MNEMOSYNE_LOCAL_RECALL') == '1'
    provider_budget = expires_at - time.monotonic() - LOCAL_FLOOR if expires_at is not None else deadline
    if provider_budget > 0 and isinstance(query, str) and query.strip() and scoped is not None and not local_only:
        if connection is not None and client_gone(connection):
            raise _ClientAbandoned()
        deadline = min(deadline, provider_budget)
        with _deadline_context(embedder, deadline):
            try:
                scoped.embed_query(query)
                if isinstance(embedder, HedgedEmbedder):
                    server.default_embed_timeout = embedder.deadline
            except PermissionError:
                raise
            except Exception as error:
                prefetch_error = error
    with server.lock:
        if connection is not None and client_gone(connection):
            raise _ClientAbandoned()
        remaining = None if expires_at is None else expires_at - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise _ClientAbandoned()  # the client stopped waiting while this request queued
        if local_only:
            return invoke(server.facade, tool, args, session_id, agent), 'local'
        if remaining is not None and remaining < LOCAL_FLOOR:
            return local_invoke(server.facade, tool, args, session_id, agent), 'local'
        if prefetch_error is not None:
            print(
                f'provider recall failed ({type(prefetch_error).__name__}); answering by local recall',
                file=sys.stderr,
                flush=True,
            )
            return local_invoke(server.facade, tool, args, session_id, agent), 'local'
        with _deadline_context(embedder, deadline):
            return recall(server.facade, tool, args, session_id, agent)


def _handle_codex_user_prompt(server, payload, deadline, connection=None, expires_at=None):
    """Run CodexAdapter UserPromptSubmit bookkeeping in-process against the warm facade."""
    if not isinstance(payload, dict) or payload.get('hook_event_name') != 'UserPromptSubmit':
        raise PermissionError('codex_user_prompt serves UserPromptSubmit only')
    from mnemosyne.hosts.codex import CodexAdapter

    mode_box = ['provider']

    def warm_adapter_invoke(facade, name, arguments, session_id=None):
        if name != 'prepare_context':
            raise PermissionError('codex_user_prompt invokes prepare_context only')
        result, mode = _execute_recall(
            server, name, arguments, session_id, 'codex', deadline, connection=connection,
            expires_at=expires_at,
        )
        mode_box[0] = mode
        return result

    hook_script = getattr(server, 'hook_script', None) or Path(__file__).resolve().with_name('hook.py')
    state_dir = getattr(server, 'state_dir', STATE)
    tenant_id = getattr(server, 'tenant_id', TENANT)
    user_id = getattr(server, 'user_id', USER)
    if not user_id:
        raise RuntimeError('no memory owner configured; run install.py --user <id>')
    codex_adapter = CodexAdapter(
        state_dir=state_dir,
        tenant_id=tenant_id,
        user_id=user_id,
        open_facade=lambda: contextlib.nullcontext(server.facade),
        locked=contextlib.nullcontext,
        invoke=warm_adapter_invoke,
        require_delivery_confirmation=True,
        report_command=[sys.executable, str(hook_script), '--report-use'],
    )
    output = codex_adapter.handle(payload)
    if isinstance(output, dict) and isinstance(output.get('_mnemosyne_delivery'), dict):
        output['_mnemosyne_delivery']['degraded'] = (mode_box[0] == 'local')
    return output, mode_box[0]


def _log_request(server, tool, agent, mode, started, query_chars, error):
    """Append one line per request to recall-requests.jsonl; never query text or session ids."""
    try:
        record = {
            'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            # Known names only: a client-chosen string could carry private text.
            'tool': tool if isinstance(tool, str) and (tool in READ_TOOLS or tool == CODEX_PROMPT_TOOL) else None,
            'agent': agent if isinstance(agent, str) and agent in HOST_AGENTS else None,
            'mode': mode,
            'seconds': round(time.monotonic() - started, 4),
            'query_chars': query_chars,
            'error': error,
        }
        path = Path(getattr(server, 'state_dir', STATE)) / 'recall-requests.jsonl'
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(record) + '\n')
    except Exception:
        pass  # A logging failure must never fail a recall.


def _query_chars(request):
    arguments = request.get('arguments') if isinstance(request.get('arguments'), dict) else {}
    payload = request.get('payload') if isinstance(request.get('payload'), dict) else {}
    text = arguments.get('query') or payload.get('prompt') or ''
    return len(text) if isinstance(text, str) else 0


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        server = self.server
        started = time.monotonic()
        tool = agent = error_name = None
        mode, query_chars = 'error', 0
        try:
            frame = self.rfile.readline(MAX_REQUEST + 1)
            if len(frame) > MAX_REQUEST:
                # Allow a client finishing its write to receive the error. Bound
                # both the discard and the wait on a client that never finishes.
                self.connection.settimeout(0.25)
                if not frame.endswith(b'\n'):
                    try:
                        self.rfile.readline(64 * 1024)
                    except TimeoutError:
                        pass
                raise ValueError('request exceeds frame limit')
            request = json.loads(frame)
            tool = request.get('tool')
            agent = request.get('agent_id') or AGENT
            query_chars = _query_chars(request) if isinstance(request, dict) else 0
            if agent not in HOST_AGENTS:
                raise PermissionError('unknown host agent')
            default_deadline = getattr(server, 'default_embed_timeout', EMBED_TIMEOUT)
            deadline = min(max(float(request.get('embed_deadline') or default_deadline), 0.5), MAX_EMBED_DEADLINE)
            budget = float(request.get('budget_seconds') or 0)  # 0: an older client, no budget
            expires_at = started + budget - 0.3 if budget > 0 else None
            if tool == CODEX_PROMPT_TOOL:
                if agent != 'codex':
                    raise PermissionError('codex_user_prompt requires codex host agent')
                result, mode = _handle_codex_user_prompt(
                    server, request.get('payload'), deadline, connection=self.connection,
                    expires_at=expires_at,
                )
            elif tool in READ_TOOLS:
                result, mode = _execute_recall(
                    server, tool, request.get('arguments') or {},
                    request.get('session_id'), agent, deadline, connection=self.connection,
                    expires_at=expires_at,
                )
            else:
                raise PermissionError('recall server serves read tools only')
            reply = {'result': result, 'mode': mode}
        except _ClientAbandoned:
            _log_request(server, tool, agent, 'abandoned', started, query_chars, None)
            return
        except Exception as error:  # the error type only: messages can carry private query text
            mode, error_name = 'error', type(error).__name__
            reply = {'error': error_name}
        try:
            self.wfile.write((json.dumps(reply, default=str) + '\n').encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            mode = 'abandoned'  # Client timed out and closed the socket before the reply finished.
        _log_request(server, tool, agent, mode, started, query_chars, error_name)


def exit_on_redeploy(server):
    """Stop serving soon after the runtime/release/this file changes; launchd restarts on new code."""
    while not server.stopping.wait(2.0):
        if fingerprint() != server.started_with:
            server.shutdown()
            return


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 128


def main():
    configure_warm_server_env()
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(STATE, 0o700)
    SOCKET.unlink(missing_ok=True)
    started_with = fingerprint()
    with open_facade() as facade:
        scoped = facade.engine.adapters.embedding
        provider = getattr(scoped, 'provider', None)  # absent in local-only mode
        timeout_override = os.environ.get('MNEMOSYNE_RECALL_EMBED_TIMEOUT')
        hedge_override = os.environ.get('MNEMOSYNE_RECALL_EMBED_HEDGE_AFTER')
        unix = _is_unix_socket_provider(provider)
        embed_timeout = float(timeout_override) if timeout_override else (1.5 if unix else 4.0)
        embedder = None
        if provider is not None:
            hedge = float(hedge_override) if hedge_override else (None if unix else 1.4)
            embedder = scoped.provider = HedgedEmbedder(provider, hedge, embed_timeout)
        from mnemosyne.experience.integration import configure_learning
        # Reply before the learning receipt is written; shutdown flushes it.
        configure_learning(facade.engine, defer_receipt_writes=True)
        # Warm local state directly. Even an unrecorded search updates access history
        # and can send real evidence to the configured reranker.
        try:
            facade.tools._learning_runtime().writer.read(TENANT)
        except Exception:
            pass
        try:
            from mnemosyne.knowledge_maintenance import _cached_knowledge_pages
            _cached_knowledge_pages(facade.engine, TENANT, 'main')
        except Exception:
            pass
        try:
            import mnemosyne.hosts.codex  # noqa: F401 - warm adapter import before first prompt
        except Exception:
            pass
        old_umask = os.umask(0o177)  # socket file is user-only (0600)
        try:
            server = Server(str(SOCKET), Handler)
        finally:
            os.umask(old_umask)
        server.facade, server.lock, server.started_with = facade, threading.Lock(), started_with
        server.embedder = embedder
        # The first real query may have to initialize a cold local model.
        # Explicit deadlines and the client's remaining budget always win.
        server.default_embed_timeout = 4.0 if unix and not timeout_override else embed_timeout
        server.scoped_embedder = scoped if embedder is not None else None
        server.stopping = threading.Event()
        threading.Thread(target=exit_on_redeploy, args=(server,), daemon=True).start()
        try:
            server.serve_forever()
        finally:
            server.stopping.set()
            if hasattr(facade.engine, 'flush_access_tracking'):
                try:
                    facade.engine.flush_access_tracking()
                except Exception:
                    pass
            try:
                from mnemosyne.experience.writer import flush_deferred_writes
                flush_deferred_writes(facade.engine)
            except Exception:
                pass
            server.server_close()
            SOCKET.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
