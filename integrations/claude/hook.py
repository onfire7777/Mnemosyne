"""Claude Code hooks for shared Mnemosyne memory (same runtime and store as the Codex host).

UserPromptSubmit: inject prepare_context memory and remember the prompt for this session.
Stop: record the finished turn (prompt + Claude's reply) with observe_turn.

Not captured: tool events and memory-use receipts (the Codex adapter's formats are Codex-specific).
Never blocks Claude: on any failure it prints nothing and exits 0; errors go to claude-hook-errors.log.
"""

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import traceback
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(os.environ.get("MNEMOSYNE_HOST_ROOT", Path.home() / ".local/share/mnemosyne"))
HOST_STATE = Path(os.environ.get("MNEMOSYNE_HOST_STATE", Path.home() / ".local/state/mnemosyne"))
STATE = HOST_STATE / "claude"
SOCKET = HOST_STATE / "recall.sock"
RUNTIME = ROOT / "codex/runtime.py"
# The runtime binds every call to its own identity; these only have to be present.
TENANT = os.environ.get("MNEMOSYNE_TENANT", "personal")
USER = os.environ.get("MNEMOSYNE_USER", "jake")
try:  # judge prompts with the installed release, as runtime.py does, not a development checkout
    sys.path.insert(0, json.loads((ROOT / "codex/active-release.json").read_text())["path"])
except (OSError, ValueError, KeyError):
    pass


def warm_read(tool, arguments, timeout):
    """Ask the warm recall server (recall_server.py). None when it is unavailable (not running or
    restarting), so the caller can use the cold path; a slow reply raises TimeoutError instead."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        try:
            client.connect(str(SOCKET))
            client.sendall((json.dumps({"tool": tool, "arguments": arguments,
                                        "session_id": arguments.get("session_id"),
                                        "agent_id": "claude"}) + "\n").encode())
            reply = client.makefile("rb").readline()
        except TimeoutError:
            raise
        except OSError:  # missing socket, refused, or closed mid-request by a restart
            return None
    if not reply:  # closed without answering (restart)
        return None
    reply = json.loads(reply)
    if "error" in reply:
        raise RuntimeError(f"recall server {tool} failed: {reply['error']}")
    return reply["result"]


def runtime(tool, arguments, timeout):
    result = subprocess.run([sys.executable, str(RUNTIME), "call", tool], input=json.dumps(arguments),
                            capture_output=True, text=True, timeout=timeout,
                            env={**os.environ, "MNEMOSYNE_AGENT_ID": "claude"})
    if result.returncode:
        # stderr can hold private input, so only the exit code is logged (as runtime.py does).
        raise RuntimeError(f"{tool} failed (exit {result.returncode})")
    return json.loads(result.stdout)


def state_path(session):
    return STATE / ("session-" + hashlib.sha256(session.encode()).hexdigest() + ".json")


def save(path, data):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data))
    temporary.chmod(0o600)
    temporary.replace(path)


def host_generated(prompt):
    """True when the app, not the person, wrote this prompt (a task notification, say)."""
    try:
        from mnemosyne.host_envelopes import strip_host_envelopes
    except ImportError:  # release older than the envelope rules
        return False
    return not strip_host_envelopes(prompt).strip()


MAX_PENDING = 20  # unrecorded turns kept per session; older ones are dropped


def pending_turns(path):
    """Turns of this session not yet recorded, oldest first. A turn gains its reply at Stop."""
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    turns = state["turns"] if "turns" in state else [state]  # a state file written before turns were a list
    return [turn for turn in turns if not turn.get("observed")]


def on_prompt(payload, session):
    from mnemosyne.hosts.codex import redact  # same secret redaction Codex applies
    prompt = redact((payload.get("prompt") or "").strip())
    if not prompt or prompt.startswith("/"):
        return None
    path = state_path(session)
    turns = pending_turns(path)
    # An app notice must not replace the person's prompt while it still waits for its reply.
    if not (host_generated(prompt) and turns and "reply" not in turns[-1]):
        # A turn whose capture failed already has its reply and stays until it is recorded;
        # one that never got a reply has nothing to record and gives way to the new prompt.
        turns = [turn for turn in turns if "reply" in turn]
        turns.append({"prompt": prompt, "turn": uuid.uuid4().hex, "submitted_at": datetime.now(UTC).isoformat()})
        save(path, {"turns": turns[-MAX_PENDING:]})
    arguments = {
        "tenant_id": TENANT, "user_id": USER, "session_id": session,
        "query": prompt[:4000],  # shortcut: long prompts truncated, fine for a retrieval query
    }
    # Warm server first (~2.5 s); the cold per-call path (~6 s) only when the server is not running.
    result = warm_read("prepare_context", arguments, timeout=10)
    if result is None:
        result = runtime("prepare_context", arguments, timeout=25)
    context = result.get("_context_text")
    if context:
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}}
    return None


def reply_text(payload, since):
    """Claude's visible text for this turn: main-thread assistant text blocks written after the prompt."""
    if payload.get("last_assistant_message"):
        return str(payload["last_assistant_message"])
    parts = []
    with open(payload["transcript_path"]) as transcript:
        for line in transcript:
            row = json.loads(line)
            if row.get("type") != "assistant" or row.get("isSidechain"):
                continue
            if datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")) < since:
                continue
            parts += [block["text"] for block in row["message"].get("content", [])
                      if block.get("type") == "text" and block.get("text")]
    return "\n\n".join(parts)


PASTED = re.compile(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", re.S)


def user_text(prompt):
    """The prompt as observe_turn should receive it.

    The engine keeps pasted blocks as lower-trust evidence that never becomes a first-person memory,
    so the prompt goes through whole. A release older than that read a paste as the person's own
    statements; there the blocks are dropped (a prompt that is only a paste is kept, it is the message).
    """
    try:
        from mnemosyne.host_envelopes import split_pasted_content  # noqa: F401
    except ImportError:
        return PASTED.sub("", prompt).strip() or prompt
    return prompt


def on_stop(payload, session):
    path = state_path(session)
    turns = pending_turns(path)
    if not turns:
        return None
    from mnemosyne.hosts.codex import redact
    current = turns[-1]
    if "reply" not in current:
        reply = redact(reply_text(payload, datetime.fromisoformat(current["submitted_at"])))
        if reply.strip():
            # Saved before the capture, so a failed capture can be retried with its own reply
            # even after the person has sent another prompt.
            current["reply"] = reply[:20000]
            save(path, {"turns": turns})
    failure = None
    for turn in list(turns):
        if "reply" not in turn:
            continue
        try:
            runtime("observe_turn", {
                "tenant_id": TENANT, "user_id": USER, "session_id": session,
                "user_text": user_text(turn["prompt"]), "assistant_text": turn["reply"],
                "observation_id": "claude:" + turn["turn"],  # observe_turn ignores repeats of this id
            }, timeout=55)
        except Exception as error:  # keep this turn for the next Stop and go on to the others
            failure = failure or error
            continue
        turns.remove(turn)
        save(path, {"turns": turns})
    if failure is not None:
        raise failure
    return None


def main():
    payload = json.load(sys.stdin)
    if os.environ.get("MNEMOSYNE_INTERNAL") == "1":
        return None
    session = "claude-" + str(payload.get("session_id") or "unknown")
    event = payload.get("hook_event_name")
    if event == "UserPromptSubmit":
        return on_prompt(payload, session)
    if event == "Stop":
        return on_stop(payload, session)
    return None


if __name__ == "__main__":
    try:
        output = main()
        if output:
            print(json.dumps(output))
    except Exception as error:
        try:
            STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(STATE / "claude-hook-errors.log", "a") as log:
                log.write(datetime.now(UTC).isoformat() + " " + "".join(
                    traceback.format_exception_only(error)).strip()[:600] + "\n")
        except Exception:
            pass
