# Claude Code host

`hook.py` gives Claude Code the same memory as the Codex host. It calls the
installed Codex runtime (`runtime.py`) and, when it is running, the warm recall
server, so install the Codex host first (`integrations/codex/README.md`).

- `UserPromptSubmit`: injects `prepare_context` memory and remembers the prompt.
- `Stop`: records the finished turn (prompt and reply) with `observe_turn`.

Tool events and memory-use receipts are not captured.

## Install

Copy the hook next to your other Claude Code hooks and register it for both
events in `~/.claude/settings.json`, using the Python that has the `mnemosyne`
package:

```sh
cp integrations/claude/hook.py ~/.claude/hooks/mnemosyne-hook.py
```

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "/path/to/python ~/.claude/hooks/mnemosyne-hook.py", "timeout": 30}]}
    ],
    "Stop": [
      {"hooks": [{"type": "command", "command": "/path/to/python ~/.claude/hooks/mnemosyne-hook.py", "timeout": 60}]}
    ]
  }
}
```

`MNEMOSYNE_HOST_ROOT` and `MNEMOSYNE_HOST_STATE` move the runtime and state
directories, as they do for the Codex host. The hook never blocks Claude: on a
failure it prints nothing, exits 0 and appends one line to
`claude/claude-hook-errors.log` in the state directory.

## What becomes memory

Only what the person typed. Three cases need care:

- The app sends its own prompts through the user channel (a task notification
  when a background task ends). Such a prompt never replaces a real prompt that
  is still waiting for its reply, and `observe_turn` strips host envelopes.
- A capture that fails keeps the turn and its reply in the session's state
  file. Every later `Stop` retries it, also after the person has sent more
  prompts. `observation_id` makes a repeat harmless.
- Pasted text (`<pasted_content>` blocks) is passed through whole. The engine
  stores it as lower-trust evidence that can be searched but never becomes a
  first-person memory. With a release older than that, the hook drops the
  blocks instead.
