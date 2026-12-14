# Codex host

The host binds authenticated local calls to the package's memory and learning
runtime. `runtime_template.py` is installed as `runtime.py`; keeping a template
name avoids shadowing runtime fixtures when running isolated integration checks.
Credentials and model configuration remain in the destination's `reader.json`
and `retrieval_config.py`, outside the repository.

## Upgrade an existing local host

Back up the store and pause its maintenance job. Build the Python wheel from the
revision you intend to run. For native acceleration, build the Rust wheel from
the same checkout for the host's Python and platform. Supply both paths to the
installer with a new backup directory.

```sh
.venv/bin/python integrations/codex/install.py \
  --backup "$HOME/.local/share/mnemosyne/backups/host-$(date +%Y%m%d-%H%M%S)" \
  --embedding-mode keep --wheel "$PYTHON_WHEEL" --native-wheel "$NATIVE_WHEEL"
```

Set `PYTHON_WHEEL` and `NATIVE_WHEEL` to the built files first. Omit
`--native-wheel` for a Python snapshot. Omitting both wheel arguments refreshes
scripts and keeps the current package selection. The installer checks the native
import in isolation and records both hashes in `active-release.json`. The
script backup contains the previous selector. Keep its referenced release
directory for rollback. Back up data separately before migrating the store.

The installer records the memory owner in `owner.json` (mode 0600), which the
runtime, recall server and hooks read. `MNEMOSYNE_USER` and `MNEMOSYNE_TENANT`
override it. On an update it keeps the installed owner or takes the store's
single owner. Pass `--user <id>` for a new host or a store with several owners.
There is no default owner. For a new machine, prefer `mneme profile connect
claude-code --hooks` and `mneme profile connect codex --hooks`, which need none
of this host's configuration.

The installer atomically replaces each script and writes content hashes into the
backup directory. Stop the maintenance LaunchAgent during deployment and start
it afterward. Existing stdio processes must reconnect to load package changes.
The hook command stays unchanged, so existing command trust entries are retained.
The installer also updates the CLI adapter, which selects the same installed
package snapshot as MCP and the worker.

## Share the warm reader

Give each local client its own `MNEMOSYNE_AGENT_ID` in the server environment.
The shared socket accepts `codex`, `claude`, `claude-desktop`, `gemini-cli`,
`antigravity` and `grokbot`. Add other trusted local labels to the comma-separated
`MNEMOSYNE_HOST_AGENTS` in both the server and client environments. Unlisted
clients keep their identity and use a separate process. Each client still
needs access to the same local runtime. A [Grok Bot command connector](https://docs.grok.com/grok-bot/mcp)
runs on the bot's cloud computer, outside this Mac.

With local embeddings, `--update-host-configs` refreshes existing Codex, Claude
Code, Claude Desktop, Gemini CLI and Antigravity settings on macOS. It leaves
hosted entries, explicit agent labels and unrelated settings intact. Check
the installer manifest for changed paths. See [shared profiles](../../docs/shared-profiles.md)
to connect a new client.

## Prompt handling

`hook.py` runs lifecycle handling in a bounded child process. Prompt recall gets
8 seconds, followed by a 5-second local-only attempt if needed. Local fallback
uses the same custody checks and does not mix replacement vectors into the
persistent embedding index. Fresh MCP `prepare_context`, `search` and `deep_search` calls use the same provider/local deadlines. Session state uses short per-session locks. Storage
transactions protect memory writes. No provider call holds the global host lock.

Foreground retrieval scores retained vectors instead of embedding every missing
document during a read. Maintenance repairs missing source vectors with the
configured provider. The authenticated single-owner host shares its existing
query cache between wiki lookup and retrieval; private page/source embeddings
bypass that cache. Delivery markers record the mode, duration and outcome of
each provider/local attempt. A provider failure is never labeled a provider success.

The injected memory string is the compiled digest (`CodexAdapter._context_text`:
`compiled_context.text` with any retained host sections), falling back to
`prepare_context._context_text`. Its UTF-8 byte length is a conservative token upper bound, including the instruction-
authority statement, reporting information and every memory section. Structured
API fields retain diagnostics for admitted items; clients should not serialize
the entire API response into the prompt. Atomic claims are omitted rather than
cut mid-negation or qualifier. Overflow is explicit. When nothing is recalled
(for example "thanks" or "continue") `_context_text` is empty and the hook
returns only `_mnemosyne_delivery`, which still carries the receipt id. The host
hook also leaves out the session's own last eight turns, which the agent
already holds, unless the prompt asks about earlier conversation.

A failing tool call (nonzero exit, failed tests) asks the warm recall server for
earlier memory matching its first error line, once per distinct error per turn and
within 0.5 seconds, and injects it through PostToolUse without a receipt. Set
`MNEMOSYNE_FAILURE_RECALL=0` to turn it off. A subagent's prompt gets the same
digest read-only (`prepare_context` with `record=false`) under its parent thread;
nothing from a subagent thread is captured.

The immutable receipt records preparation. A separate marker, written only
after the hook response is flushed, records return. Completion capture does not
associate an unreturned receipt with a turn. `MemoryUse` is explicit acknowledgement
and application reporting, never a success grade. External checks must identify
the exact receipt, used target and checker call. Hosts that supply a current
`available_tools` array enable matching capabilities; absent manifests remain
unknown, and historical tool calls do not become current capability claims.

Every host reports application through the `report_use` MCP tool: the memory
block carries the `receipt_id` and an ID after each memory, the model passes the
IDs it applied, and the report is kept until that turn is recorded, where it is
merged whichever host records it (Codex, Claude Code). A reported memory with a
frozen claim is then checked against that turn's tool results.

Codex can also use `--report-use` with `used_items` for actually used ordinary memories or
knowledge pages, and `used_lessons` for lessons. Usage alone earns no reward.
Structured verifier evidence retains its original claims and exact target.
The `--report-capabilities` route accepts an explicit current tool manifest,
bound to `session_id`, `turn_id` and `receipt_id`, and returns refreshed context.
Report capabilities before using memory; the new receipt replaces the old one.

Use `used_skills` for actually applied skills, chunks or procedures served by
the receipt. Reading a skill, observation or knowledge page does not itself
report application. Tool events that arrive during session-lock contention are
durably spooled and remain tied to their original turn. Timeout diagnostics
include sanitized session/turn identity and the last completed host stage.

The stdio MCP server lists a compact agent surface (search, deep_search, get,
capture, correct, supersede, forget, reflect, explain, intentions and
profile_record_explicit) with session-bound fields left out, and answers
`search`/`deep_search` lean unless a call passes `lean=false`. Every other tool
stays callable by name; set `MNEMOSYNE_MCP_TOOL_PROFILE=full` to list them all.
A `capture` or `ingest` without a trust argument whose actor is not `user` is
stored at the authenticated-agent tier rather than as the user's own word.

Completed authenticated turns mirror their existing direct-user sources into session working memory with the original one-hour expiry and stable IDs.

`worker.py` recovers completed turns, advances source-grounded learning reviews,
updates automatic topic pages, and refreshes maintained answers. Its nonblocking
singleton lock prevents overlapping maintenance without blocking foreground
hooks. The knowledge checkpoint retains identifiers and hashes, not source prose. `install.py
--install-launchagents` writes `com.<label>.mnemosyne-maintenance.plist` (label from
`--launchd-label`, default `jake`), which runs it every 60 seconds; an existing agent keeps
its interpreter and environment.

Backfill is explicit and previewable:

```sh
python /path/to/deployed/backfill.py --dry-run --limit 20
python /path/to/deployed/backfill.py --apply --limit 20
```

Use the returned `next_cursor` for the next batch. Only eligible direct-user
sources are reprojected. Source text is never rewritten; imported historical
records never become fresh user assertions. No backfill creates a task outcome,
changes an acceptance threshold, or sends a reminder.

## Claude Code

The installer also writes `integrations/claude_code/hook.py` to `claude/hook.py`
beside this directory. It uses the same runtime, warm recall server and store,
with agent `claude` and `claude-` session ids. UserPromptSubmit injects the
compiled digest under the no-instruction-authority header and queues the turn
with its receipt. Stop records every queued turn with `observe_turn`, including
the served `receipt_ids` and the main-thread tool results from the transcript.
Pass `--claude-hooks` to add the UserPromptSubmit and Stop entries to
`~/.claude/settings.json` (existing hooks are kept, a backup is written);
without it the printed manifest includes the entries as `claude_hooks_snippet`.
Remove any hand-written Mnemosyne hook first so memory is not injected twice.
