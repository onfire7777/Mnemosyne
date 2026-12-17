"""Per-segment child vectors for long evidence rows, on the Local, SQLite and Postgres engines.

A long row that covers several topics gets one averaged vector, so a fact buried in it is
out-ranked by short notes that merely share a word. Maintenance now also stores a vector per
segment (char span) of such rows; the dense channel scores the row as max(own vector, best
segment), still returning the row itself. Segments die with the row's text or vector.
"""

from __future__ import annotations

import json
import os
import random
import uuid
from dataclasses import replace

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Hit
from mnemosyne.passages import SEGMENT_MAX_CHARS, SEGMENT_MAX_COUNT, SEGMENT_MIN_CHARS, segment_spans
from mnemosyne.pipeline import _trim_hit_window
from mnemosyne.retrieval import HashingEmbeddingProvider, LocalSimilarityReranker, RetrievalAdapters
from mnemosyne.retrieval_maintenance import maintain_retrieval_index
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.text import cosine, normalize_vector
from tests.records import seed_evidence

TARGET = "Garage router admin password: written inside the blue notebook."
QUERY = "garage router admin password notebook"
TOPICS = [
    ["sourdough", "starter", "flour", "hydration", "oven", "crumb", "proofing", "dough", "knead", "loaf"],
    ["trail", "summit", "backpack", "boots", "ridge", "campsite", "elevation", "compass", "switchback", "tent"],
    ["budget", "invoice", "mortgage", "savings", "dividend", "portfolio", "taxes", "ledger", "expense", "payroll"],
]
EMBEDDER = HashingEmbeddingProvider(dims=1024)  # Postgres stores VECTOR(1024); all engines share it here


def _long_row(topic: int) -> str:
    """Three topics, four paragraphs each (~12k chars); the fact sits inside topic ``topic``."""
    rng = random.Random(topic)
    paragraphs = []
    for index, words in enumerate(TOPICS):
        vocab = [f"{word}{n}" for word in words for n in range(8)]
        for part in range(4):
            paragraph = " ".join(" ".join(rng.sample(vocab, 6)) + "." for _ in range(20))
            paragraphs.append(paragraph + (" " + TARGET if index == topic and part == 2 else ""))
    return "\n\n".join(paragraphs)


def _adapters() -> RetrievalAdapters:
    return RetrievalAdapters(embedding=EMBEDDER, reranker=LocalSimilarityReranker(embedding_provider=EMBEDDER))


@pytest.fixture(params=["local", "sqlite", "postgres"])
def engine_and_tenant(request, tmp_path):
    if request.param == "local":
        yield LocalMemoryEngine(adapters=_adapters()), "t"
    elif request.param == "sqlite":
        engine = SqliteEngine(tmp_path / "store", adapters=_adapters())
        yield engine, "t"
        engine.close()
    else:
        pytest.importorskip("psycopg")
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
        from mnemosyne.postgres_engine import PostgresEngine

        yield PostgresEngine(dsn), f"seg-{uuid.uuid4().hex[:10]}"


def _segment_rows(engine, tenant: str, cid: str) -> int:
    if isinstance(engine, LocalMemoryEngine):
        return len(engine._segment_vectors.get((tenant, "main", cid), []))
    if isinstance(engine, SqliteEngine):
        return engine._connect(tenant).execute(
            "SELECT count(*) FROM evidence_segment_vectors WHERE tenant_id = ? AND cid = ?", (tenant, cid)
        ).fetchone()[0]
    from mnemosyne.postgres_engine import _cid_to_bytes, _stable_uuid

    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, _stable_uuid("tenant", tenant))
        cur.execute("SELECT count(*) FROM evidence_segment_vectors WHERE cid = %s", (_cid_to_bytes(cid),))
        return cur.fetchone()[0]


def _seed(engine, tenant: str, content: str, **row) -> str:
    distractors = ["garage", "router", "admin", "password", "notebook"]
    for i in range(80):
        seed_evidence(engine, tenant, "u", f"Reminder {i}: the {distractors[i % 5]} needs a look on day {i}.")
    return engine.append_evidence(Evidence(
        tenant_id=tenant, user_id="u", actor="user", source_type="chat", content=content, **row,
    ))


def _filt(tenant: str) -> dict:
    return {"tenant_id": tenant, "user_id": "u", "principal": "u", "branch": "main", "role": "reader"}


def _maintain(engine, tenant: str) -> dict:
    report = maintain_retrieval_index(engine, tenant, "u", limit=100)
    again = maintain_retrieval_index(engine, tenant, "u", limit=100)
    assert again["segments_indexed"] == 0  # nothing left to segment: rows are not re-listed
    return report


def test_segment_spans_keep_rounds_split_logs_and_cap_count():
    assert segment_spans("x" * (SEGMENT_MIN_CHARS - 1)) == []
    dialogue = "\n".join(
        f"User: what about topic {i}? {'detail ' * 20}\nAssistant: answer {i}. {'reply. ' * 50}" for i in range(12)
    )
    spans = segment_spans(dialogue)
    assert [dialogue[s:e].startswith("User: what about topic") for s, e in spans] == [True] * 12
    assert all(f"answer {i}." in dialogue[s:e] for i, (s, e) in enumerate(spans))  # question stays with answer
    log = "\n".join(f"2026-01-01 12:00:{i % 60:02d} ERROR worker {i} failed to connect" for i in range(400))
    for text in (dialogue, log, "word " * 100_000, "y" * 9000):
        spans = segment_spans(text)
        assert spans == sorted(spans) and all(0 <= s < e <= len(text) for s, e in spans)
        assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))
        assert len(spans) <= SEGMENT_MAX_COUNT and len(spans) >= 2
        covered = {i for s, e in spans for i in range(s, e)}
        assert all(i in covered for i, ch in enumerate(text) if not ch.isspace())
    assert max(e - s for s, e in segment_spans(log)) <= SEGMENT_MAX_CHARS


@pytest.mark.parametrize("topic", [0, 1, 2])
def test_long_row_ranks_by_its_best_segment_on_every_engine(engine_and_tenant, topic):
    engine, tenant = engine_and_tenant
    content = _long_row(topic)
    cid = _seed(engine, tenant, content)
    assert _maintain(engine, tenant)["segments_indexed"] == 1
    assert _segment_rows(engine, tenant, cid) >= 2

    hits = engine.vector_search(QUERY, 20, _filt(tenant))
    assert hits[0].id == cid and hits[0].kind == "evidence"  # the row is the hit, never a segment
    segment = hits[0].metadata["dense_segment"]
    assert TARGET in content[segment["char_start"]:segment["char_end"]]
    assert hits[0].score == pytest.approx(segment["score"])
    # Its own vector alone is out-ranked by every one-word reminder.
    query_vec = EMBEDDER.embed(QUERY)
    assert cosine(query_vec, EMBEDDER.embed(content)) < min(hit.score for hit in hits[1:6])
    assert engine.get_evidence(tenant, cid).content == content


@pytest.mark.parametrize("action", ["branch", "merge"])
def test_branch_transfer_keeps_winning_segment_and_isolates_later_changes(engine_and_tenant, action):
    engine, tenant = engine_and_tenant
    source, target = ("main", "draft") if action == "branch" else ("draft", "main")
    if action == "merge":
        engine.branch(source, tenant_id=tenant)
    row = Evidence(tenant, "u", "user", "chat", "🍃 " + TARGET, embedding=EMBEDDER.embed("garden plan"))
    cid = engine.append_evidence(row, branch=source)
    span = (2, len(row.content), EMBEDDER.embed(QUERY))
    assert engine.set_evidence_segment_vectors(tenant, cid, [span], branch=source)

    def check(branch, expected):
        [hit] = engine.vector_search(QUERY, 1, {**_filt(tenant), "branch": branch})
        assert hit.id == cid
        if expected:
            segment = hit.metadata["dense_segment"]
            assert (segment["char_start"], segment["char_end"]) == span[:2]
            assert hit.score == pytest.approx(1)
        else:
            assert "dense_segment" not in hit.metadata
            assert hit.score == pytest.approx(cosine(span[2], other))

    check(source, True)
    if action == "branch":
        engine.branch(target, tenant_id=tenant)
    else:
        assert engine.merge(source, tenant_id=tenant).evidence_added == 1
    check(target, True)
    other = normalize_vector([a + b for a, b in zip(span[2], EMBEDDER.embed("other recipe"))], EMBEDDER.dims)
    assert engine.set_evidence_embedding(tenant, cid, other, branch=target)
    if action == "merge":
        assert engine.merge(source, tenant_id=tenant).evidence_added == 0
    else:
        engine.branch(target, tenant_id=tenant)
    check(source, True)
    check(target, False)


def test_changing_the_model_stamp_retires_only_stale_segments(engine_and_tenant):
    engine, tenant = engine_and_tenant
    text = "The green gate is on the west side."
    vector = EMBEDDER.embed(text)
    cid = seed_evidence(engine, tenant, "u", text, embedding=vector, metadata={"embedding_space": "old"})
    assert engine.set_evidence_segment_vectors(tenant, cid, [(0, len(text), vector)], space="old")
    assert engine.update_evidence_metadata(tenant, cid, {"lifecycle": "active"})
    assert _segment_rows(engine, tenant, cid) == 1
    assert engine.update_evidence_metadata(tenant, cid, {"embedding_space": "corrected"})
    assert _segment_rows(engine, tenant, cid) == 0
    assert not engine.set_evidence_segment_vectors(tenant, cid, [(0, len(text), vector)], space="old")


@pytest.mark.parametrize("engine_and_tenant", ["sqlite", "postgres"], indirect=True)
def test_sql_metadata_repairs_invalidate_segments_only_when_the_model_changes(engine_and_tenant):
    engine, tenant = engine_and_tenant
    text = "Meet at the green gate."
    vector = EMBEDDER.embed(text)
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "chat", text, embedding=vector))
    assert engine.set_evidence_segment_vectors(tenant, cid, [(0, len(text), vector)])
    for patch, expected in [({"revision": 2}, 1), ({"embedding_space": "corrected"}, 0)]:
        if isinstance(engine, SqliteEngine):
            with engine._connect(tenant) as conn:
                conn.execute("UPDATE evidence SET metadata=json_patch(metadata, ?) WHERE cid=?", (json.dumps(patch), cid))
        else:
            from mnemosyne.postgres_engine import _cid_to_bytes, _stable_uuid

            with engine.connect() as conn, conn.cursor() as cur:
                engine._set_tenant(cur, _stable_uuid("tenant", tenant))
                cur.execute("UPDATE evidence SET metadata=metadata || %s::jsonb WHERE cid=%s",
                            (json.dumps(patch), _cid_to_bytes(cid)))
        assert _segment_rows(engine, tenant, cid) == expected


@pytest.mark.parametrize("reuse_rowid", [False, True])
def test_sqlite_replacing_a_parent_cannot_inherit_its_old_segments(tmp_path, reuse_rowid):
    from mnemosyne.sqlite_schema import pack_embedding

    with SqliteEngine(tmp_path) as engine:
        cid = engine.append_evidence(Evidence("t", "u", "user", "chat", "green gate", embedding=[1.0, 0.0]))
        assert engine.set_evidence_segment_vectors("t", cid, [(0, 5, [1.0, 0.0])])
        conn = engine._connect("t")
        conn.execute("PRAGMA recursive_triggers=OFF")
        cols = "tenant_id, branch, cid, user_id, actor, source_type, content, created_at"
        if reuse_rowid:
            cols = "rowid, " + cols
        sql = f"INTO evidence({cols}, embedding) SELECT {cols}, ? FROM evidence WHERE cid=?"
        values = pack_embedding([0.0, 1.0]), cid

        def verify(changed):
            expected = [0.0, 1.0] if changed else [1.0, 0.0]
            assert engine.get_evidence("t", cid).embedding == expected
            projection = conn.execute("SELECT rowid FROM evidence_fts WHERE cid=?", (cid,)).fetchall()
            assert projection == conn.execute("SELECT rowid FROM evidence WHERE cid=?", (cid,)).fetchall()
            assert _segment_rows(engine, "t", cid) == (0 if changed else 1)

        with conn:
            conn.execute("INSERT OR IGNORE " + sql, values)
        engine.append_evidence(Evidence("t", "u", "user", "chat", "another note"))
        verify(False)
        scope = {"tenant_id": "t", "user_id": "u"}
        assert [e.content for e in engine._scan_oracle(scope).evidence.values()] == ["green gate", "another note"]
        conn.execute("BEGIN")
        conn.execute("INSERT OR REPLACE " + sql, values)
        conn.rollback()
        verify(False)
        with conn:
            conn.execute("INSERT OR REPLACE " + sql, values)
        verify(True)
        expected = ["green gate", "another note"]
        assert [e.content for e in engine._scan_oracle(scope).evidence.values()] == (expected if reuse_rowid else expected[::-1])
        engine.forget("t", cid)
        assert not conn.execute("SELECT 1 FROM evidence_fts WHERE cid=?", (cid,)).fetchone()


@pytest.mark.parametrize("command", ["INSERT OR REPLACE", "UPDATE OR REPLACE"])
def test_sqlite_replacing_two_rows_removes_both_old_search_projections(tmp_path, command):
    with SqliteEngine(tmp_path) as engine:
        first, second = (
            engine.append_evidence(Evidence("t", "u", "user", "chat", item, embedding=[1.0, 0.0]))
            for item in ("yellow awning", "indigo shutters")
        )
        conn = engine._connect("t")
        conn.execute("PRAGMA recursive_triggers=OFF")
        for cid in (first, second):
            assert engine.set_evidence_segment_vectors("t", cid, [(0, 4, [1.0, 0.0])])
        scope = {"tenant_id": "t", "user_id": "u"}
        assert engine._scan_oracle(scope).get_evidence("t", first).content == "yellow awning"
        with conn:
            if command.startswith("INSERT"):
                conn.execute("""INSERT OR REPLACE INTO evidence
                    (rowid, tenant_id, cid, user_id, actor, source_type, content, created_at)
                    SELECT rowid, tenant_id, ?, user_id, actor, 'learning_tool_result', 'output', created_at
                    FROM evidence WHERE cid=?""", (second, first))
            else:
                conn.execute("UPDATE OR REPLACE evidence SET cid=?, source_type='learning_tool_result' WHERE cid=?",
                             (second, first))
        assert not conn.execute("SELECT cid FROM evidence_fts").fetchall()
        assert not conn.execute("SELECT cid FROM evidence_segment_vectors").fetchall()
        assert engine._scan_oracle(scope).get_evidence("t", first) is None


def test_sqlite_moving_a_row_keeps_its_vectors_and_retires_the_displaced_item(tmp_path):
    with SqliteEngine(tmp_path) as engine:
        scope = {"tenant_id": "t", "user_id": "u"}
        conn = engine._connect("t")
        conn.execute("PRAGMA recursive_triggers=OFF")
        for text in ("yellow awning", "indigo shutters"):
            cid = engine.append_evidence(Evidence("t", "u", "user", "chat", text, embedding=[1.0, 0.0]))
            assert engine.set_evidence_segment_vectors("t", cid, [(0, 4, [1.0, 0.0])])
        assert len(engine._scan_oracle(scope).evidence) == 2
        with conn:
            conn.execute("UPDATE OR REPLACE evidence SET rowid=(SELECT min(rowid) FROM evidence) WHERE cid=?", (cid,))
        assert [r[0] for r in conn.execute("SELECT cid FROM evidence_fts WHERE evidence_fts MATCH 'indigo'")] == [cid]
        assert [r[0] for r in conn.execute("SELECT cid FROM evidence_segment_vectors")] == [cid]
        assert [e.content for e in engine._scan_oracle(scope).evidence.values()] == ["indigo shutters"]


@pytest.mark.parametrize("change", ["vector", "model"])
def test_local_reload_drops_segments_only_when_the_parent_changes(tmp_path, change):
    store = tmp_path / "shared.json"
    checkpoint = tmp_path / "external.json"

    def publish():
        # Simulate a checkpoint saved by a different process without a second writer on the same path.
        pending = tmp_path / "pending.json"
        pending.write_bytes(checkpoint.read_bytes())
        pending.replace(store)

    with LocalMemoryEngine(store) as reader:
        cid = reader.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="chat", content="North gate",
            embedding=[1, 0], metadata={"embedding_space": "old"},
        ))
        assert reader.set_evidence_segment_vectors("t", cid, [(0, 5, [1, 0])], space="old")
        checkpoint.write_bytes(store.read_bytes())
        with LocalMemoryEngine(checkpoint) as writer:
            assert writer.update_evidence_metadata("t", cid, {"revision": 2})
            publish()
            with reader.store_operation():
                assert reader.get_evidence("t", cid).metadata["revision"] == 2
                assert _segment_rows(reader, "t", cid) == 1
            if change == "vector":
                assert writer.set_evidence_embedding("t", cid, [0, 1], space="old")
            else:
                assert writer.update_evidence_metadata("t", cid, {"embedding_space": "new"})
            publish()
            with reader.store_operation():
                assert _segment_rows(reader, "t", cid) == 0


def test_segment_spans_are_character_offsets_not_fractional_or_boolean(engine_and_tenant):
    engine, tenant = engine_and_tenant
    text = "North 📖 gate"
    vector = EMBEDDER.embed(text)
    cid = seed_evidence(engine, tenant, "u", text, embedding=vector)
    assert engine.set_evidence_segment_vectors(tenant, cid, [(0, 5, vector), (6, len(text), vector)])
    for start, end in [(0.25, 0.75), (False, 1), (0, len(text) + 1)]:
        assert not engine.set_evidence_segment_vectors(tenant, cid, [(start, end, vector)])
        assert _segment_rows(engine, tenant, cid) == 2


@pytest.mark.parametrize("target", ["parent", "segment"])
def test_invalid_vector_cannot_replace_a_usable_projection(engine_and_tenant, target):
    engine, tenant = engine_and_tenant
    text = "The north gate closes first."
    vector = EMBEDDER.embed(text)
    cid = seed_evidence(engine, tenant, "u", text, embedding=vector)
    assert engine.set_evidence_segment_vectors(tenant, cid, [(0, 5, vector)])
    before = engine.get_evidence(tenant, cid)
    for bad in ([], [*vector[:-1], float("inf")], [float("nan"), *vector[1:]]):
        if target == "parent":
            assert not engine.set_evidence_embedding(tenant, cid, bad)
        else:
            assert not engine.set_evidence_segment_vectors(tenant, cid, [(0, 5, vector), (6, len(text), bad)])
        assert engine.get_evidence(tenant, cid) == before
        assert _segment_rows(engine, tenant, cid) == 1


@pytest.mark.parametrize("dtype", ["f64", "f32", "f16"])
def test_sqlite_segment_bounds_cover_unicode_after_nul_in_each_storage_format(tmp_path, dtype):
    from mnemosyne.sqlite_schema import pack_embedding

    with SqliteEngine(tmp_path) as engine:
        text, vector = "East\x00🌐 entrance", [1., 2., 3.]
        cid = seed_evidence(engine, "t", "u", text, embedding=vector)
        conn = engine._connect("t")
        with conn:
            # New writes replace NUL with U+FFFD. A legacy SQLite row can still contain the original byte.
            conn.execute("UPDATE evidence SET content = ?, embedding = ? WHERE cid = ?",
                         (text, pack_embedding(vector, dtype=dtype), cid))
        assert conn.execute("SELECT length(content) FROM evidence WHERE cid = ?", (cid,)).fetchone()[0] == 4
        assert engine.get_evidence("t", cid).content == text
        assert engine.stored_embedding_dims() == len(vector)
        assert engine.set_evidence_segment_vectors("t", cid, [(5, len(text), vector)])
        assert not engine.set_evidence_segment_vectors("t", cid, [(5, len(text) + 1, vector)])
        assert not engine.set_evidence_segment_vectors("t", cid, [(5, len(text), [1., 2.])])


@pytest.mark.parametrize("native", [True, False])
def test_equal_scores_after_segment_boost_keep_the_same_winner_at_every_width(tmp_path, native, monkeypatch):
    from mnemosyne import text

    if not native:
        monkeypatch.setattr(text, "NATIVE", None)
    elif text.NATIVE is None:
        pytest.skip("requires the packed SQLite scan")
    with SqliteEngine(tmp_path, adapters=_adapters()) as engine:
        best = EMBEDDER.embed(QUERY)
        weaker = EMBEDDER.embed(QUERY + " green valley")
        ids = [engine.append_evidence(Evidence(
            "t", "u", "user", "chat", content, embedding=vec,
        )) for content, vec in [("Green valley", weaker), ("Direct answer", best)]]
        assert engine.set_evidence_segment_vectors("t", ids[0], [(0, 5, best)])
        full = engine.vector_search(QUERY, 2, _filt("t"))
        assert full[0].score == full[1].score and [h.id for h in full] == ids
        assert engine.vector_search(QUERY, 1, _filt("t")) == full[:1]


def test_segment_only_winners_keep_both_tie_orders_without_materializing_losers(tmp_path, monkeypatch):
    from mnemosyne import engine as local

    spans = []
    build = local.dense_segment_metadata

    def record(*args):
        spans.append(args)
        return build(*args)

    with SqliteEngine(tmp_path, adapters=_adapters()) as engine:
        same = EMBEDDER.embed(QUERY)
        opposite = [-v for v in same]
        ids = []
        for i in range(16):
            cid = engine.append_evidence(Evidence(
                "t", "u", "user", "chat", f"row {i}: first second", embedding=opposite,
                access_policy={"allow_principals": ["elsewhere"]} if not i else {},
            ))
            assert engine.set_evidence_segment_vectors("t", cid, [(0, 3, same), (4, 5, same)])
            ids.append(cid)
        monkeypatch.setattr(local, "dense_segment_metadata", record)
        hits = engine.vector_search(QUERY, 3, _filt("t"))
        assert [hit.id for hit in hits] == ids[1:4]
        assert [hit.metadata["dense_segment"]["index"] for hit in hits] == [0, 0, 0]
        assert len(spans) == len(hits)


@pytest.mark.parametrize("dtype", ["f64", "f32", "f16"])
def test_sqlite_segment_rescore_after_in_place_repair(tmp_path, dtype):
    from mnemosyne.sqlite_schema import pack_embedding, unpack_embedding

    with SqliteEngine(tmp_path, adapters=_adapters()) as reader, SqliteEngine(tmp_path) as writer:
        query = EMBEDDER.embed(QUERY)
        other = EMBEDDER.embed("garden plan")
        cid = reader.append_evidence(Evidence("t", "u", "user", "chat", "early later", embedding=other))
        assert reader.set_evidence_segment_vectors("t", cid, [(0, 5, query), (6, 11, other)])

        def winner():
            [hit] = reader.vector_search(QUERY, 1, _filt("t"))
            assert hit.id == cid
            return hit.metadata["dense_segment"]

        assert winner()["char_start"] == 0
        packed = pack_embedding(query, dtype=dtype)
        conn = writer._connect("t")
        with conn:
            conn.executemany(
                "UPDATE evidence_segment_vectors SET embedding = ? WHERE cid = ? AND char_start = ?",
                [(pack_embedding(other, dtype=dtype), cid, 0), (packed, cid, 6)],
            )
        best = winner()
        assert best["char_start"] == 6
        assert best["score"] == cosine(query, unpack_embedding(packed))


def test_sqlite_rolled_back_segments_cannot_win_the_next_search(tmp_path):
    from mnemosyne.sqlite_schema import pack_embedding

    with SqliteEngine(tmp_path, adapters=_adapters()) as engine:
        cid = engine.append_evidence(Evidence("t", "u", "user", "chat", "early later",
                                              embedding=EMBEDDER.embed("garden plan")))
        query = EMBEDDER.embed(QUERY)
        with pytest.raises(RuntimeError, match="cancel"):
            with engine._connect("t") as conn:
                conn.execute(
                    "INSERT INTO evidence_segment_vectors (tenant_id, branch, cid, segment_index, "
                    "char_start, char_end, embedding) VALUES ('t', 'main', ?, 0, 0, 5, ?)",
                    (cid, pack_embedding(query)),
                )
                [hit] = engine.vector_search(QUERY, 1, _filt("t"))
                assert hit.metadata["dense_segment"]["char_start"] == 0
                raise RuntimeError("cancel")
        assert engine.set_evidence_segment_vectors("t", cid, [(6, 11, query)])
        [hit] = engine.vector_search(QUERY, 1, _filt("t"))
        assert hit.metadata["dense_segment"]["char_start"] == 6


def test_erasure_and_vector_changes_drop_segments(engine_and_tenant):
    engine, tenant = engine_and_tenant
    cid = _seed(engine, tenant, _long_row(1))
    _maintain(engine, tenant)
    assert _segment_rows(engine, tenant, cid) >= 2
    export = json.dumps(engine.export_tenant(tenant), default=str)
    assert "segment_index" not in export and "dense_segment" not in export  # derived, never exported

    # A new vector for the row (another model) invalidates its segments; maintenance rebuilds them.
    assert engine.set_evidence_embedding(tenant, cid, EMBEDDER.embed("replacement vector"))
    assert _segment_rows(engine, tenant, cid) == 0
    assert maintain_retrieval_index(engine, tenant, "u", limit=100)["segments_indexed"] == 1

    engine.forget(tenant, cid)
    assert _segment_rows(engine, tenant, cid) == 0
    assert cid not in [hit.id for hit in engine.vector_search(QUERY, 20, _filt(tenant))]


def test_privacy_backfill_that_clears_the_vector_drops_segments(engine_and_tenant):
    engine, tenant = engine_and_tenant
    cid = _seed(engine, tenant, _long_row(2))
    _maintain(engine, tenant)
    assert _segment_rows(engine, tenant, cid) >= 2
    assert engine.backfill_evidence_privacy(tenant, cid, ["email"], pii_sensitivity=4)
    assert _segment_rows(engine, tenant, cid) == 0
    assert maintain_retrieval_index(engine, tenant, "u", limit=100)["segments_indexed"] == 0


def test_readable_ancestor_opt_out_applies_to_existing_segments(engine_and_tenant):
    engine, tenant = engine_and_tenant
    filt = _filt(tenant)
    original = engine.append_evidence(Evidence(tenant, "u", "user", "chat", "Source note"))
    cid = engine.append_evidence(Evidence(
        tenant, "u", "user", "chat", "Depot location", embedding=EMBEDDER.embed("garage"),
        metadata={"source_evidence_cids": [original]},
    ))
    assert engine.set_evidence_segment_vectors(tenant, cid, [(0, 5, EMBEDDER.embed(QUERY))])
    assert cid in {h.id for h in engine.vector_search(QUERY, 3, filt) if "dense_segment" in h.metadata}
    # An imported policy can change independently of both vector tables.
    if isinstance(engine, LocalMemoryEngine):
        engine.evidence[engine._evidence_key(tenant, "main", original)].access_policy = {"embed_ok": False}
    elif isinstance(engine, SqliteEngine):
        with engine._connect(tenant) as conn:
            conn.execute("UPDATE evidence SET access_policy=? WHERE cid=?", ('{"embed_ok":false}', original))
    else:
        from mnemosyne.postgres_engine import _cid_to_bytes, _stable_uuid

        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, _stable_uuid("tenant", tenant))
            cur.execute("UPDATE evidence SET access_policy=%s WHERE cid=%s", ('{"embed_ok":false}', _cid_to_bytes(original)))
    assert cid in {h.id for h in engine.lexical_search("Depot", 3, filt)}
    assert cid not in {h.id for h in engine.vector_search(QUERY, 3, filt)}


def test_rows_that_may_not_be_embedded_get_no_segments(engine_and_tenant):
    engine, tenant = engine_and_tenant
    cid = _seed(engine, tenant, _long_row(0), access_policy={"embed_ok": False})
    maintain_retrieval_index(engine, tenant, "u", limit=100)
    assert _segment_rows(engine, tenant, cid) == 0
    assert not engine.set_evidence_segment_vectors(tenant, cid, [(0, 10, EMBEDDER.embed("x"))])


def test_segment_spans_must_fit_the_row_and_its_vector_width():
    engine = LocalMemoryEngine(adapters=_adapters())
    content = _long_row(0)
    cid = _seed(engine, "t", content)
    assert engine.set_evidence_embedding("t", cid, EMBEDDER.embed(content))
    assert not engine.set_evidence_segment_vectors("t", cid, [(0, len(content) + 1, EMBEDDER.embed("x"))])
    assert not engine.set_evidence_segment_vectors("t", cid, [(0, 10, [1.0, 0.0])])
    assert engine.set_evidence_segment_vectors("t", cid, [(0, 10, EMBEDDER.embed(content[:10]))])


def test_trim_window_centres_on_the_dense_segment():
    paragraphs = [f"Paragraph {i} " + " ".join(f"filler{i}x{j}" for j in range(120)) for i in range(8)]
    text = "\n\n".join(paragraphs)
    start = text.index("Paragraph 5")
    hit = Hit(id="c", kind="evidence", tenant_id="t", branch="main", text=text, score=1.0, channel="dense")
    plain = _trim_hit_window(hit, "unrelated words", max_tokens=200)
    assert "Paragraph 0" in plain.text  # no term overlap anywhere: the first window wins
    segment = {"index": 5, "char_start": start, "char_end": start + len(paragraphs[5]), "score": 0.9}
    located = _trim_hit_window(replace(hit, metadata={"dense_segment": segment}), "unrelated words", max_tokens=200)
    assert "Paragraph 5" in located.text and located.id == "c"
    window = located.metadata["text_window"]
    assert window["char_start"] <= start < window["char_end"]
