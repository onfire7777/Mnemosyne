# Share one memory across AI clients

A personal profile identifies an absolute SQLite directory, a tenant and its owner. Connect each account or application to that profile. Each client connection supplies its own agent label and session ID. The evidence ID stays the same when another client recalls it.

## Start on one computer

From the [repository checkout](../README.md#quick-start), install Python 3.12 or newer
and run `uv sync --locked --extra mcp --extra native`. The optional `native` extra
requires Cargo. Omit it to use the Python implementation. Each exact sync can remove
omitted extras, so include every feature you use in a single command.

Activate the environment with `source .venv/bin/activate` in Bash or Zsh, or
`.\.venv\Scripts\Activate.ps1` in PowerShell. Alternatively, prefix the commands with
`uv run --no-sync` after syncing. If you have previous captures, check
[Existing memories](#existing-memories) before initializing.

```sh
mneme profile init
mneme profile clients
mneme profile connect claude-code
mneme profile connect codex
mneme profile connect hermes
mneme profile connect gemini-cli
mneme profile doctor
```

Choose the clients you use, then reopen their sessions. The doctor opens a new MCP connection, discovers its tools and performs a read against the selected store. It also lists the profile launchers registered in each client's default settings file and exits with status 1 when one runs a missing interpreter or names a missing profile file. Settings files passed with `--config` are not discovered. In a connected chat, ask the assistant to use Mnemosyne to remember a fictional detail. From a second chat, ask for the detail and the evidence ID. Opening a session in a different project directory still selects the registered store.

### Existing memories

Use the original tenant and user IDs when attaching an existing **personal SQLite store**. For example, the legacy Codex host on macOS normally stores its databases in `~/.local/share/mnemosyne/codex-memory`. Its configured tenant and user determine which records the new profile can recall. Existing model, lifecycle and provider settings belong to the host that configured them.

```sh
mneme profile init --store "/path/to/existing/sqlite-directory" --tenant personal --user YOUR_EXISTING_USER_ID
mneme profile show
```

Dated reminders such as "remind me to call the bank tomorrow" resolve in the owner's timezone. The local server uses this computer's zone. To fix one, for example on a hosted server, run `mneme profile init --timezone Europe/Lisbon`; running it again with another zone updates it.

Initializing reserves the selected tenant for that owner. Setup checks existing owner-bearing records and rejects a conflicting owner. Legacy writers to that tenant must use the same owner. Give each person and each separate data space a dedicated tenant or store. For another profile, pass `--profile "/absolute/path/work.json"` to init and to its subsequent commands.

Shared-profile retrieval computes its text similarities locally so clients can search a store populated by an earlier embedding model. Existing vectors stay on disk for the hosts that created them. A host running provider-backed consolidation on a claimed tenant should use this version of Mnemosyne so its new system-generated records carry the tenant owner's ID. Existing proposals with verifiable owner sources keep their original IDs and authorship.

`mneme profile serve` and `mneme profile host` run one background maintenance tick after a capture when the last tick is more than ten minutes old. `mneme profile maintain` runs one tick on demand. A tick refreshes knowledge pages and expires working memory under a lock in the store directory, so every maintainer of one store takes turns. It never writes embeddings, and it leaves alone any page that a host with another embedding model published.

### Upgrade a shared store

All launchers, workers and interactive clients using a store must understand its
schema. Even two checkouts with the same package version can have different
[SQLite schemas](../src/mnemosyne/sqlite_schema.py).

1. In the existing installation, run `mneme profile show` and note the store, tenant,
   owner and profile file. Stop captures and maintenance, run `mneme profile backup`
   and retain the backup path. See [Backups](#backups) for scope and erasure rules.
2. Quit clients and servers using the directory. Update each installation to the
   same revision and sync the extras it needs. Verify the interpreter behind each
   launcher, including any registered with desktop clients.
3. Use the upgraded installation for the first open. Run `mneme profile doctor`.
   Reconnect any moved launchers, then reopen the clients. Verify a known source
   ID from two clients and check that the original tenant and owner are unchanged.

If a process reports a newer schema, stop it and upgrade its environment. Do not
edit the schema version or initialize an empty replacement. Reverting the code
alone cannot reverse a migration. Before recovery, review the restore procedure
and account for writes and erasures since the backup.

### Semantic recall

By default a profile searches by keyword plus hashing vectors, so a question worded differently from the stored memory can miss it. `mneme profile show` and `mneme profile doctor` report the active mode. To add a local embedding model, install the `semantic` extra in the same environment (add `--extra semantic` to your usual `uv sync` command) and run:

```sh
mneme profile embeddings enable --yes            # default model: BAAI/bge-small-en-v1.5
mneme profile embeddings enable --model NAME --yes
mneme profile embeddings disable
```

Without `--yes` the command only describes what it would do. With it, the model downloads once, the store is pinned to that model's vector space (`embedding-space.json` beside the tenant databases), the owner's old text vectors are cleared and every memory the owner can read is re-embedded. Sensitive memories stay out of the stored index and are embedded in-process when an authorized read needs them. After that, every profile client loads the model from the local cache with no network access. If the model cannot load, clients fall back to keyword + hashing. Processes whose embedding model differs from the pin never score or write stored vectors, including a different model of the same width. `disable` removes the model vectors and the pin. Run `enable` again to index memories saved since the last run. Restart connected clients after `enable` or `disable`: a running client keeps the retrieval mode it started with.

| OS | Default profile file |
| --- | --- |
| macOS | `~/Library/Application Support/mnemosyne/profile.json` |
| Windows | `%LOCALAPPDATA%\mnemosyne\profile.json` |
| Linux | `$XDG_DATA_HOME/mnemosyne/profile.json`, defaulting to `~/.local/share/mnemosyne/profile.json` |

`mneme profile show` prints the actual paths. The registered launcher uses the absolute Python interpreter in your installation. If you move the installation, rerun `mneme profile connect <client>` from the new installation; it updates its own entry for the same profile and keeps the entry's writer label and client settings.

## Import ChatGPT and Claude.ai history

Request a data export from ChatGPT (Settings → Data controls → Export data) or Claude.ai (Settings → Privacy → Export data), then point the importer at the zip, the unpacked folder or its `conversations.json`. Exports that split conversations across `conversations-000.json`-style shards are read whole (anywhere in a zip; in a folder, at its top or one subfolder down; a home folder or filesystem root is refused), and a conversation found in more than one file is imported once (its most recently updated copy):

```sh
mneme profile import ~/Downloads/chatgpt-export.zip            # dry run: counts only, writes nothing
mneme profile import ~/Downloads/chatgpt-export.zip --apply
mneme profile import ~/Downloads/claude-export.zip --apply --since 2025-01-01
```

Each user and assistant message becomes one capture through the same path as a connected client's `capture`: owned by the profile owner, `source_type` `chat`, dated with `mentioned_at` from the message's timestamp, your words at the user trust tier and the assistant's replies at the lower assistant tier. Each conversation is its own session (`chatgpt-export:<id>` or `claude-ai-export:<id>`), and every memory records `conversation_id`, `conversation_title`, `import_source` and `import_message_id` in its metadata. Text is redacted like the automatic turn hooks before it is stored.

Only the conversation you see is imported: for ChatGPT the branch ending at `current_node`, so edited prompts and regenerated replies you moved away from are left out; for Claude.ai the branch ending at the current leaf when the export carries message parents. System, tool and hidden messages, code-interpreter calls, reasoning and thinking blocks, and empty messages are skipped. Attachments and images are never imported (the report counts them). Conversations are imported oldest first, so a later statement supersedes an earlier one.

Re-running the import adds nothing: messages whose `import_message_id` is already stored are skipped (a message whose exact words were already stored records its key in `import_message_ids` on that memory), a message you have since revised stays revised, and one you have forgotten stays forgotten. Assistant replies count against the self-generation budget like any other assistant capture, so a large export can report some as `not_stored`; run the import again later to add the deferred ones.

## Backups

`mneme profile backup` copies the whole memory store into `<profile>.data/backups/<UTC time>/` while clients keep running: every SQLite file through SQLite's online backup, plus runtime state and the stored payloads (and their keys) the copied store still uses, with a `manifest.json` of SHA-256 hashes. The folder is readable only by you. `--to DIR` writes elsewhere. `mneme profile doctor` reports the newest backup and suggests one when it is older than seven days.

`mneme profile restore BACKUP_DIR` checks every hash and SQLite file first, and refuses while any client still has the store open: close your agents and `mneme profile serve` processes. The store you replace becomes `backups/pre-restore-<time>/`, so a restore can itself be undone. Erasures made after the backup stay erased: restore re-applies every `forget` and branch discard the current store records, and keeps the current payload store, so shredded payloads stay shredded. A store too damaged to read cannot supply that record; `--skip-erasure-replay` restores anyway.

Forgetting a memory also erases it from every backup in `backups/`, and its report counts them (`"backups": {"scrubbed": n, "failed": n}`). Only backups that may hold the memory are rewritten; the rest are checked cheaply (a keyed lookup in a SQLite backup, a scan of the JSON files in a Local one) and counted as scrubbed, because they are already clean of it. The forgotten memory's stored payload (an ingested file or long text) leaves every backup too, and `mneme residue-cleanup --apply` removes payloads older forgets left in backups. Every backup is recorded in `backups/registry.json`, so one written with `--to DIR` is scrubbed the same way; a registered backup that cannot be reached (a drive not mounted, an unreadable folder) is listed under `"unreachable"` in the forget report and under `unreachable_backups` by `mneme residue-cleanup`, and one you deleted leaves the registry. A backup you copied somewhere else by hand, or one written with `--to` by an older version, is outside that reach, so delete such copies when you erase something from memory.

Discarding a branch shreds the stored payloads of its memories that no other memory in any branch, or in another store sharing the object store, still uses, here and in every backup (`"object_shred"` in the discard report, which lists registered backups it could not reach under `unreachable_backups`). Proposal branches merged by `confirm` and the promotion gate's canary branches are discarded the same way. A backup keeps a payload that one of its own memories on `main`, or on a branch the store still has, points at. Older versions left those payloads behind: `mneme residue-cleanup` counts them as `orphaned_objects` (payloads in the object folder or S3 bucket, older than an hour, that no store sharing it names) and `backup_orphaned_objects`, and `--apply` removes them.

Several stores can share one object folder or bucket (a JSON store and a SQLite store side by side, a Postgres store run with the default `--store`, or one `--object-store` given to several). Each store records itself in the object store's `.stores/` folder when it opens it or writes a payload (a store opening a bucket asks the bucket once per process, not on every write). A Postgres store is recorded by the host, port, database, user, connection options and schema search path its live connection reached, and the schema its Mnemosyne tables resolve to, whatever `PGHOST`, `PGPORT`, `PGDATABASE`, `PGSERVICE` or `PGOPTIONS` said, never by its password; a sweep connects with exactly those fields and treats the store as unreadable if the host, port, database or the schema holding the Mnemosyne tables it reaches is not the recorded one (a search path that drifted but still resolves the tables to the same schema is the same store). A Postgres store whose connection cannot be identified when it opens or writes still writes; it records a registration-pending marker in `.stores/` instead, which every sweep, forget and discard from any store treats as an unreadable store (nothing unnamed is shredded) until that store's next successful registration removes it. The sweep keeps every payload a recorded store, or a JSON or SQLite store beside the object folder, names. While a recorded store cannot be read (a Postgres database this process cannot log in to, a drive not mounted) it shreds no unnamed payload and lists that store under `unreadable_object_stores` (a discard meanwhile shreds none of its branch's payloads and reports the same key); a recorded JSON or SQLite store you deleted (its folder gone while its parent is still on the recorded drive) leaves the registry, and so does a recorded Postgres store, or a registration-pending marker naming its host, port and database, whose server refuses the recorded connection because that database does not exist and, logged in to with this process's credentials, has no row for it in `pg_database` (a server whose messages are not in English keeps the record). Forget, discard and `residue-cleanup` list the records they removed under `pruned_store_records`. A server that cannot be reached or refuses the login, a record that leaves its host, port or database to libpq's defaults or a service file, and a machine-local server (a socket, `localhost`) recorded in a bucket keep the record. To read a recorded Postgres store, run the sweep with `MNEMOSYNE_POSTGRES_DSN` set to it or with its password in `PGPASSWORD` or `~/.pgpass`; to drop a record the sweep keeps, delete its file in `.stores/`.

A bucket has no "beside": a store sharing it that has not opened since stores began recording themselves is invisible to the sweep. So until you confirm, once, that every store sharing the bucket has opened with this version (`mneme residue-cleanup --apply --every-bucket-store-registered`, which records who confirmed and when in the bucket's `.registry-acknowledged.json`), an S3 object store is unconfirmed: `residue-cleanup --apply` counts `orphaned_objects` without shredding them (`orphaned_objects_report_only`), and forget, discard, residue's `erased_objects` pass and its pending-shred retry erase this store's pointers at once but shred only payload bytes this store alone wrote (the bucket keeps which registered stores wrote each payload in `.writers/`); the rest wait on the pending-shred list and are reported under `pending_unconfirmed_bucket`. Once confirmed, those waiting payloads are shredded by the next `residue-cleanup --apply` and nothing more is held back for unknown stores.

Payloads are stored once per content, so one file can belong to memories in several stores. Forgetting a memory erases this store's pointers to it and every copy derived from it, and removes its payload from this store's backups, but keeps the payload's bytes while another store sharing the object store still holds them in a memory it has not forgotten: the forget report counts them under `retained_shared_with_other_store` with the stores that hold them (never the content). If another recorded store cannot be read at that moment, or a shred fails (a bucket down), the forget still erases this store's pointers and puts the payload on the object store's pending-shred list (`.pending-shred/`, reported under `pending_shred`); `mneme residue-cleanup --apply` retries that list (`pending_shreds`), shredding each payload once no store names it in a live memory, and reports `ok: false` while any wait. A promotion-gate canary is always discarded the same way: a payload it cannot shred waits on that list, and the evaluation goes on.

## More than one account

Two subscriptions used by the same person can attach to the same profile. For clients with separate settings files, point each registration at its own file and choose a descriptive writer label.

```sh
mneme profile connect claude-code --config "/path/to/personal/.claude.json" --agent claude-personal
mneme profile connect claude-code --config "/path/to/work/.claude.json" --agent claude-work
```

For clients that share a single settings file across logins, one registration serves those logins. Use separate client settings when you need distinct writer labels. `--preview` prints the target file and exact configuration. Repeating a matching registration succeeds. If an entry named `mnemosyne` already points elsewhere, choose `--name mnemosyne-personal` or remove the old entry using that client's settings.

## Hosted subscriptions and other devices

Run one OAuth-protected HTTPS endpoint on the machine that holds the profile. Sign in to the memory identity provider from each authorized subscription. OAuth client registrations identify the calling app. Authorized subjects map to the same profile owner. A remote CLI can use the same endpoint without a local database.

```sh
mneme profile host --oauth-config hosted.json
mneme profile connect chatgpt --url https://memory.example.com/mcp
mneme profile connect claude-web --url https://memory.example.com/mcp
mneme profile connect gemini --url https://memory.example.com/mcp
mneme profile connect codex --url https://memory.example.com/mcp
```

The hosted app commands print the steps to complete in that account. The CLI command writes its native remote MCP configuration. `mneme profile clients` lists the available local and remote targets. Each remote device connects to the server over HTTPS. Keep the SQLite files on the server's local disk. [Hosted account setup and plan requirements](hosted-clients.md)

## Claude Code and Codex lifecycle hooks

`mneme profile connect claude-code --hooks` and `mneme profile connect codex --hooks` also install automatic memory. A UserPromptSubmit hook injects the compiled memory digest under the no-instruction-authority header, and a Stop hook records the completed turn with the served receipt, as the writer label given by `--agent`. Hooks and MCP tools use the same store and owner, so a turn captured in Claude Code is recalled in Codex, Gemini CLI or Hermes. Claude Code hooks go to `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`). Codex hooks go to `~/.codex/hooks.json` (or `$CODEX_HOME/hooks.json`), and connect turns on `hooks = true` under `[features]` in its `config.toml`; Codex asks you to trust the new hooks. Other hooks in those files stay, and the previous file is kept as `<name>.mnemosyne-backup`. Each hook starts a fresh process, so recall takes a few seconds per prompt; a failing hook injects nothing, never blocks the client, and logs to `hook-errors.log` beside the profile. `mneme profile disconnect claude-code` (or `codex`) removes the hooks and leaves the MCP registration. Claude Code hooks need this source checkout.

## Hermes lifecycle integration

`mneme profile connect hermes` gives Hermes the same on-demand memory tools as other clients. For automatic recall and completed-turn capture, install this checkout or its wheel in Hermes's Python environment. Hermes discovers Mnemosyne through the package's `hermes_agent.memory_providers` entry point. In `hermes memory setup`, select Mnemosyne and enter the absolute profile path shown by `mneme profile show`. Leaving the field empty keeps Hermes's profile-local database. A hosted Hermes session using this option must supply the matching owner ID. [Hermes provider](../src/mnemosyne/hosts/hermes_plugin) · [Learning lifecycle](learning-host-integration.md)

## Other agents and custom integrations

For a desktop or command-line app with MCP stdio support, print a generic registration and copy its executable and argument list into the client's MCP settings.

```sh
mneme profile connect generic --agent my-agent --preview
```

The local MCP connection provides `capture`, `search`, `deep_search`, `get`, `reflect`, `list_intentions`, `supersede` and `forget`. `list_intentions` lists the dated reminders and commitments formed from what the user said. Capture accepts content, an optional actor and an optional `mentioned_at`. `supersede` replaces an outdated memory by ID and keeps the old value as history: pass corrected `content` for a memory cid, or `object_value` with actor `user` for an assertion ID. A writer cannot replace a memory saved at a more trusted actor level. `forget` is a real erasure of one owned memory and everything derived from it, on every branch; clients mark it destructive so the user confirms it. Operators can also run the full CLI's `correct`, `supersede` and `forget` commands against the profile store. The server fills in the owner and writer. Hosted MCP also supports the search-and-fetch citation format. Reflection requires a configured grounded-answer provider. Dedicated native integrations can forward completed turns and tool outcomes through the learning APIs.

An agent that can launch a process can call those same local tools by passing a UTF-8 JSON object on standard input. Standard output contains the JSON result. The process exits nonzero and writes diagnostics to standard error on failure. For example, run `mneme profile call capture --agent my-agent` with the following input.

```json
{"content":"The fictional workshop is named Cedar Lantern.","actor":"user"}
```

Run `mneme profile call get --agent another-agent` with `{"id":"<returned cid>"}` to read it back. Use `user` for user-supplied facts, `assistant` for assistant material and `external` for imported material. On-demand tools operate when the host calls them. Automatic turn capture requires a lifecycle integration. To backfill older history, such as an exported chat or old notes, capture each message with its original time as `mentioned_at` (ISO 8601 with an offset, for example `{"content":"...","actor":"user","mentioned_at":"2025-03-10T12:00:00+00:00"}`). Relative dates like "yesterday" then resolve against that day, time-window searches and recency use it, and an older message never replaces a newer fact. The memory's recorded `created_at` stays the time it was saved.
