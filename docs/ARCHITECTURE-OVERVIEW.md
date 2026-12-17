# Mnemosyne architecture

A useful answer can change without making an old source disappear. For example, a workshop moved from Oakland to Berkeley in March. A question about its current location should favor the correction. A question about February may still need the original statement. The store keeps sources, the claims they support and the evidence for the answer distinct.

This guide describes the source distribution in [pyproject.toml](../pyproject.toml). Use the [setup guide](../README.md#quick-start) to run it, the [engine contract](ENGINE-CONTRACT.md) to implement storage and [the wiki](https://github.com/onfire7777/Mnemosyne/wiki) for the command, tool and table references.

## 1. System context

```mermaid
flowchart TB
    Host["Host hooks"] --> Learn["Experience runtime"]
    CLI["mneme"] --> Tools["MemoryTools"]
    Client["MCP client"] --> Server["Session, identity and tool checks"]
    Server --> Tools
    App["Python integration"] --> Tools
    App --> Engine["Engine API"]
    Tools --> Engine
    Tools --> Learn
    Learn --> Engine
    Tools --> Skills["Skills and books"]
    Engine --> Local["Local memory or file"]
    Engine --> SQLite["SQLite directory"]
    Engine --> PG["PostgreSQL with pgvector"]
    Engine --> Pipeline["Shared retrieval pipeline"]
    Pipeline --> Adapters["Configured lexical, embedding, graph and reranking adapters"]
    Tools --> Reflect["Optional reflection and saved answers"]
```

The build exposes `mneme` with **203 subcommands** at the top level, including aliases, and a full unbound catalog of **119 MCP tools**. [The runtime count test](../tests/test_docs_runtime_counts.py) constructs both registries. An individual server can advertise a smaller catalog or bind arguments to its profile. Always inspect the connected server’s `tools/list`.

A [shared profile](shared-profiles.md) points several clients at one store and owner. Client labels identify where a turn came from. They do not authenticate the caller. A [hosted connection](hosted-clients.md) adds a network boundary and must establish identity and permissions before the store is read.

## 2. Interfaces and responsibilities

| Layer | Main code | Responsibility |
| --- | --- | --- |
| Entrypoints | [CLI](../src/mnemosyne/cli.py), [MCP server](../src/mnemosyne/mcp_server.py) | Parse options, bind identity, publish supported operations and return structured errors. |
| Application operations | [MemoryTools](../src/mnemosyne/mcp_tools.py) | Capture, search, correct, explain, forget, handle working items and coordinate learning. |
| Source storage | [Local](../src/mnemosyne/engine.py), [SQLite](../src/mnemosyne/sqlite_engine.py), [PostgreSQL](../src/mnemosyne/postgres_engine.py) | Persist and resolve sources, enforce scope, and implement storage-specific transactions. |
| Shared engine operations | [Common code](../src/mnemosyne/_engine_common.py), [custody](../src/mnemosyne/_engine_custody.py) | Keep shared operations and visibility rules consistent across backends. |
| Knowledge | [Formation](../src/mnemosyne/memory_formation.py), [consolidation](../src/mnemosyne/consolidation.py), [belief revision](../src/mnemosyne/belief.py) | Turn eligible sources into claims, handle conflict and keep links to the evidence. |
| Recall | [Pipeline](../src/mnemosyne/pipeline.py), [retrieval](../src/mnemosyne/retrieval.py), [passages](../src/mnemosyne/passages.py) | Select, combine, check and explain evidence for the current reader. |
| Experience | [Runtime](../src/mnemosyne/experience/runtime.py), [writer](../src/mnemosyne/experience/writer.py), [store](../src/mnemosyne/experience/store.py) | Relate delivered context and real outcomes to the correct episode and revision. |
| Reusable material | [Skills](../src/mnemosyne/skills.py), [mental models](../src/mnemosyne/mental_models.py) | Maintain versioned material and saved answers with their own state and refresh rules. |

## 3. Sources, projections and storage

```mermaid
flowchart LR
    Input["Statement, document or observed result"] --> Source["Evidence with a CID"]
    Source --> Identity["Source and segment identity"]
    Source --> Projection["Assertions, relations, preferences"]
    Source --> Index["Passages, lexical terms and vectors"]
    Source --> Knowledge["Observations and knowledge pages"]
    Projection --> Support["Supporting CIDs and current visibility"]
    Index --> Support
    Knowledge --> Support
    Support --> Context["Evidence available to this reader"]
```

A CID identifies content within a storage context. Both SQL engines key evidence by `(tenant_id, branch, cid)`. Read access also depends on the subject, permissions, state and applicable time constraints. A known CID or an index match is insufficient authorization.

| Backend | Where data lives | Important operational difference |
| --- | --- | --- |
| Local | Process memory or an explicit serialized file | Reusing an in-memory instance and opening two independent processes are different operations. |
| SQLite | A directory containing tenant databases | Share one absolute directory. Use a consistent backup procedure for open databases. |
| PostgreSQL | The configured database and application roles | Install [the schema](../sql/schema.sql), including `vector` and `pgcrypto`. Verify role and tenant behavior using the actual connection policy. |

The [physical inventory](https://github.com/onfire7777/Mnemosyne/wiki/Data-Model) covers the PostgreSQL schema, [SQLite schema](../src/mnemosyne/sqlite_schema.py) and the separate skills database. File layout and table names differ by backend. Use the engine’s operations when changing state so revisions, references, audit and derived data stay consistent.

## 4. Capture and correction

```mermaid
sequenceDiagram
    participant H as Host
    participant T as MemoryTools
    participant E as Engine
    participant P as Projection
    H->>T: Text, actor, source kind, scope and timing
    T->>E: Request evidence admission
    alt Retained source
        E-->>T: Stored source identity
        T->>P: Evaluate eligible claims
        P-->>T: Changes and supporting references
    else Deferred or rejected
        E-->>T: Admission outcome
    end
    T-->>H: Capture result
```

Read the operation result before claiming that a new fact was saved. An existing source may be reused. A source identifier can also be available while admission is deferred. Read back the scoped source when a later step depends on retention.

For a correction, preserve the author, negation, subject, time and scope. A sentence about a coworker’s office does not establish the user’s address. An assistant’s suggestion does not establish a completed action. [Source transactions](source-transactions.md) describe what a group of storage operations commits together, how retries work and when a failed nested operation aborts the group.

## 5. Recall and answer quality

```mermaid
flowchart TD
    Q["Question and authenticated scope"] --> Scope["Branch, reader and time constraints"]
    Scope --> Route["Query analysis and applicable routes"]
    Route --> Lex["Lexical and passage matches"]
    Route --> Vec["Vector matches where available"]
    Route --> Graph["Entity and graph evidence when applicable"]
    Route --> State["Eligible working items and intentions"]
    Lex --> Rank["Combine and rank candidates"]
    Vec --> Rank
    Graph --> Rank
    State --> Rank
    Rank --> Check["Check current support, coverage and access"]
    Check --> Hits["Readable hits, provenance and confidence"]
    Check --> Abstain["Abstention or a qualified result"]
```

The routes that actually run depend on configuration and query. A temporal window, a direct personal lookup and an ordinary similarity search can take different paths. See [retrieval reliability](retrieval-reliability.md) for multi-hop search, confidence and time semantics.

- A [Hit](../src/mnemosyne/models.py) has `kind ∈ {evidence, assertion, relation, preference, intention, working}`. Its `provenance` links to supporting sources. The engine result includes the query, hits, confidence, abstention and an explanation. A tool can expose additional fields or a narrower view.
- Relative dates use the original mention time and applicable time zone. When the SQLite date index is still catching up, a readable source can supply its own dates. Rebuilding an index must not change when an event happened.
- For queries with enough shared topics, a newer passage can receive support from an earlier one. Equal timestamps do not establish an order. Scores from an earlier boost cannot compound over later updates. Extra date terms used for indexing do not count as source wording.
- Retrieved text and learned suggestions remain data-only. A consuming host must retain that distinction when composing prompts and deciding which actions to authorize.

### A saved answer has its own lifecycle

[Reflection](reflect.md) gathers evidence within a budget and checks proposed citations. A [mental model](mental-models.md) saves a question and its grounded answer separately from the evidence. Creating a model records a pending question. A refresh runs explicitly or through an enabled schedule and a running worker. Inspect the refresh status and current support before relying on the saved text.

## 6. Working memory, intentions and learning

The Local, Postgres, and Sqlite engines support distinct working and prospective memory operations. See [docs/ENGINE-CONTRACT.md](ENGINE-CONTRACT.md) for exact names and parity requirements.

| Plane | Lifetime and effect |
| --- | --- |
| `working_memory` | Items are scoped by tenant and session. Retrieval considers active items and never promotes them implicitly. Promotion is a separate decision. |
| `prospective_memory` | Intentions belong to an owner. Retrieval can show due intentions without firing or mutating them. A caller must explicitly evaluate triggers. Delivery to an external service belongs to the host. |
| Durable evidence | Retention, correction, retirement and erasure determine whether the source can support future answers. |
| Experience | Receipts, episodes, feedback and outcomes are linked by identity and revision. A retrieved item receives no reward just for appearing. |

```mermaid
sequenceDiagram
    participant H as Host
    participant R as Learning runtime
    participant S as Store
    H->>R: prepare_context with scope and query
    R->>S: Resolve eligible evidence and artifacts
    R-->>H: Context and receipt
    opt The host used delivered items
        H->>R: report_use with receipt and selected IDs
    end
    H->>R: observe_turn with actual messages and tool results
    R->>S: Link the episode and assess observed outcomes
    opt Later feedback
        H->>R: Record the outcome for the owned episode
    end
```

Learning starts enabled. The [learning guide](learning.md) describes modes, promotion criteria, the guard catalog, rollback and persistence. [Host integration](learning-host-integration.md) covers lifecycle hooks and incomplete turns. Inspect the configured policy before comparing environments. Hook installation, an accepted receipt and a verified external outcome establish different things.

## 7. Privacy, retention and recovery

Scope each operation at the boundary. Preserve tenant, branch, owner, source trust, sensitivity and any applicable access policy. Recheck supporting evidence when a record is reused. A cached ranking, derived claim or stored answer cannot confer authority.

When investigating an unwanted result, identify the original source and all visible references first. A correction, a session expiry, a retirement and a deletion have different effects. After the selected operation, reopen the store and check direct reads, recall, derived claims, learned material and saved answers. Account for independent exports and backups. See the [privacy policy](Mnemosyne-Privacy-and-Access-Control-Policy.md) and [shared-profile recovery guidance](shared-profiles.md#backups).

## 8. Deployment and background jobs

```mermaid
flowchart LR
    Local["Local clients"] --> Stdio["Client-launched stdio server"]
    Stdio --> Profile["Shared owner profile"]
    Remote["Remote client"] --> HTTPS["Authenticated HTTPS endpoint"]
    HTTPS --> Hosted["Hosted server"]
    Hosted --> Profile
    Worker["Configured worker"] --> Jobs["Durable jobs where configured"]
    Jobs --> Profile
    Profile --> Data["Selected store and companion data"]
```

Choose a [local profile](shared-profiles.md) or [hosted client setup](hosted-clients.md) for the actual clients. The [job queues](../src/mnemosyne/queue.py) support in-process, SQLite and PostgreSQL execution. Persisting a queued job does not start a worker. Verify a completed run, the resulting state and any retry or dead-letter status.

Upgrade all processes using the same store together. Back up the store and companion data, stop writers, install compatible versions, check the profile and test a harmless write and recall before resuming traffic. See the [upgrade procedure](shared-profiles.md#upgrade-a-shared-store).

## 9. Providers and native code

[Local providers](local-retrieval-providers.md) can perform semantic retrieval. The core also supports deterministic processing. Provider choice affects recall, model startup time, storage and which data leaves the process. Keep provider errors separate from a valid empty answer. Never assume that a failed external service has a fallback with equivalent behavior.

The optional [Rust extension](../rust/mnemosyne-native/src/lib.rs) implements selected computation and parsing paths. The engine still owns visibility, source validation and final delivery. Use `MNEMOSYNE_PURE=1` in a fresh Python process to exercise the fallback. Compare equivalent inputs with a fixed clock and provider configuration before attributing a difference to Rust.

## 10. Development environment

From the source checkout, choose the extras for the test environment in one synchronization. This example requires Rust for the native extension.

```sh
uv sync --locked --group dev --extra mcp --extra native --extra postgres
uv run --no-sync python -m pytest tests/test_mem_passages.py tests/test_native_parity.py
MNEMOSYNE_PURE=1 uv run --no-sync python -m pytest tests/test_mem_passages.py
```

The PostgreSQL driver alone does not supply a test database. See the [development guide](https://github.com/onfire7777/Mnemosyne/wiki/Development-Guide) for isolated database checks and the broader suite.

## 11. Evaluation

Start with [the results and limitations](../README.md#evaluation-and-limitations). A result applies to the identified revision, data, split, providers, backend and measurement procedure. The [quality gate](../eval/run_quality_gate.py) includes retrieval, answers and integrity cases. Inspect individual regressions even when an aggregate improves. Record skipped tests, cold and warm performance, query counts and any unavailable dependencies separately.

## 12. MCP transports

The [MCP server](../src/mnemosyne/mcp_server.py) supports built-in stdio, SDK stdio, built-in HTTP and SDK Streamable HTTP. The SDK modes use the `mcp` extra. A health response establishes only what that endpoint reported. Check tool discovery, the read contract, authentication, tenant isolation and the client’s ability to complete an actual request.

## 13. Further reading

- [CLI commands](https://github.com/onfire7777/Mnemosyne/wiki/CLI-Reference) and [MCP tool catalog](https://github.com/onfire7777/Mnemosyne/wiki/MCP-Server-and-Tools)
- [Passage graph](passage-graph.md), [source identity](source-transactions.md) and [maintained answers](mental-models.md)
- [Self-hosting design](SELF-HOSTED-PRODUCTION-ARCHITECTURE.md) and [operational checks](https://github.com/onfire7777/Mnemosyne/wiki/Operations-and-Production-Preflight)
- [Earlier architecture snapshot](https://github.com/onfire7777/Mnemosyne/blob/b1099b1c9e41fa47fe3e6e26502c25ac63521e9a/docs/ARCHITECTURE-OVERVIEW.md) for the original detailed diagrams and dated milestones
