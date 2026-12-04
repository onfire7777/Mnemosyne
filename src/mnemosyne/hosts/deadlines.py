"""Process deadlines shared by interactive hooks and the local MCP adapter."""
from __future__ import annotations

import json
import os
import subprocess
import time


def run_bounded(command, payload, *, primary_timeout=8.0, allow_local=True):
    """Return a response and sanitized attempt telemetry; never retain payloads.

    A killed provider process cannot hold a lock or leak an unfinished thread
    into subsequent requests. Failure type and duration remain distinguishable.
    """
    attempts = []
    # Local recall still validates custody, expires pending episodes and commits
    # a receipt. Measured stores need headroom for that work after the expensive
    # candidate-scoring path has been removed; keep the fallback process bounded.
    phases = [(False, primary_timeout)] + ([(True, 5.0)] if allow_local else [])
    for local, timeout in phases:
        environment = dict(os.environ, MNEMOSYNE_INTERACTIVE_READ="1",
                           MNEMOSYNE_PROVIDER_TIMEOUT="2.5")
        if local:
            environment["MNEMOSYNE_LOCAL_RECALL"] = "1"
        start = time.monotonic()
        attempt = {"mode": "local" if local else "provider", "deadline_seconds": timeout}
        try:
            result = subprocess.run(command, input=json.dumps(payload), text=True,
                                    capture_output=True, timeout=timeout,
                                    env=environment, check=True)
            response = json.loads(result.stdout)
            if not isinstance(response, dict):
                raise ValueError("host response must be an object")
            attempt["status"] = "returned"
            attempt["seconds"] = round(time.monotonic() - start, 3)
            attempts.append(attempt)
            return response, {"degraded": local, "attempts": attempts,
                              "provider_deadline_seconds": primary_timeout}
        except subprocess.TimeoutExpired:
            attempt["status"] = "timeout"
        except subprocess.CalledProcessError as error:
            attempt.update(status="process_error", returncode=error.returncode)
        except (json.JSONDecodeError, ValueError):
            attempt["status"] = "invalid_response"
        attempt["seconds"] = round(time.monotonic() - start, 3)
        attempts.append(attempt)
    return None, {"degraded": True, "attempts": attempts,
                  "provider_deadline_seconds": primary_timeout}


def _percentile(values, q):
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 3) if ordered else None


def _recall_shares(entries):
    """entries: (day, outcome, seconds) with outcome in full/degraded/empty."""
    def block(rows):
        n = len(rows)
        return {"n": n, **{k: round(sum(1 for _, o, _ in rows if o == k) / n, 4) if n else None
                           for k in ("full", "degraded", "empty")},
                "wait_p50_seconds": _percentile([s for _, _, s in rows], 0.5),
                "wait_p95_seconds": _percentile([s for _, _, s in rows], 0.95)}
    days = sorted({day for day, _, _ in entries})
    return {"total": block(entries), "per_day": {d: block([e for e in entries if e[0] == d]) for d in days}}


def summarize_recall_telemetry(state_dir, days=7, now=None):
    """Read-only, stdlib-only summary of recall outcomes from the host state dir.

    ``deliveries.jsonl`` (full or degraded) plus ``UserPromptSubmit`` rows of
    ``host-attempts.jsonl`` (empty) give the hook view; ``recall-requests.jsonl``
    gives the warm recall server view. Rows without a timestamp, other events
    and unreadable lines are ignored. Never opens the memory store.
    """
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=days)

    def rows(name):
        try:
            lines = (Path(state_dir) / name).read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row

    def day(value):
        try:
            when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        when = when if when.tzinfo else when.replace(tzinfo=UTC)
        return when.date().isoformat() if cutoff <= when <= now else None

    def waited(execution):
        attempts = execution.get("attempts") if isinstance(execution, dict) else None
        return round(sum(float(a.get("seconds") or 0.0) for a in attempts or [] if isinstance(a, dict)), 3)

    hook, server = [], []
    for row in rows("deliveries.jsonl"):
        hook.append((day(row.get("returned_at")), "degraded" if row.get("degraded") else "full",
                     waited(row.get("retrieval_execution"))))
    for row in rows("host-attempts.jsonl"):
        if row.get("event") == "UserPromptSubmit":
            hook.append((day(row.get("at")), "empty", waited(row)))
    for row in rows("recall-requests.jsonl"):
        outcome = {"provider": "full", "local": "degraded"}.get(row.get("mode"), "empty")
        server.append((day(row.get("at")), outcome, float(row.get("seconds") or 0.0)))
    return {"days": days, "hook": _recall_shares([e for e in hook if e[0]]),
            "recall_server": _recall_shares([e for e in server if e[0]])}
