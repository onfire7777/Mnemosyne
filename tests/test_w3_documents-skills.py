"""Regression tests for the wave-3 documents and skills batch."""

import json
from uuid import uuid4

import pytest

from mnemosyne.answering import AnswerReadContext
from mnemosyne.documents import DocumentService, split_document_text
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.sqlite_engine import SqliteEngine

POLICY = """# Expense policy

## Refunds

They are processed within 14 business days after the receipt is approved.

## Travel

Economy class only. Hotels capped at 180 EUR per night.

## Equipment

Laptops are replaced every three years.
"""


@pytest.fixture(params=["local", "sqlite"])
def docs(request, tmp_path):
    engine = (LocalMemoryEngine(tmp_path / "memory.json") if request.param == "local"
              else SqliteEngine(tmp_path / "sqlite"))
    context = AnswerReadContext(tenant_id=f"w3-{uuid4().hex}", user_id="owner", role="agent")
    yield engine, DocumentService(engine), context
    engine.close()


def _heading_only(segment):
    lines = [line for line in segment.splitlines() if line.strip()]
    return bool(lines) and all(line.lstrip().startswith("#") for line in lines)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("text", ["", "A", "\n\n", "# H\n\n", "# A\n\n## B\n\nbody\n\n# end",
                                  "word " * 60, "x" * 200, "🙂é" * 2300, "  x\n y  "])
def test_splitter_versions_are_lossless_and_bounded(text, version):
    parts = split_document_text(text, chunk_chars=64, version=version)
    assert "".join(parts) == text
    assert all(0 < len(part) <= 64 for part in parts)


def test_v2_splitter_keeps_headings_with_text_and_cuts_at_whitespace():
    parts = split_document_text(POLICY, version=2)
    assert not any(_heading_only(part) for part in parts)
    assert parts[0].startswith("# Expense policy\n\n## Refunds\n\nThey are processed")
    assert all(part.endswith(" ") for part in split_document_text("word " * 60, chunk_chars=64, version=2))


def test_document_hits_carry_heading_topic_and_document_id(docs):
    engine, service, ctx = docs
    service.create(ctx, "expense-policy", POLICY, operation_id="create")
    record = engine.get_document_record(ctx.tenant_id, ctx.user_id, "expense-policy", ctx.branch)
    assert record["settings"]["splitter_version"] == 2
    for question, body in (("How long do refunds take?", "14 business days"),
                           ("What is the hotel cap when travelling?", "180 EUR")):
        hits = engine.retrieve(question, tenant_id=ctx.tenant_id, filt=ctx.to_filter(), record_access=False).hits
        assert body in hits[0].text
        assert hits[0].metadata["document_id"] == "expense-policy"


def test_v1_document_upgrades_to_v2_on_replace(docs):
    engine, service, ctx = docs
    settings = {"splitter_version": 1, "chunk_chars": 2048, "trust_tier": 0, "sensitivity": 0,
                "access_policy": {"allow_principals": [ctx.user_id]}, "capability_tags": []}
    service._publish(ctx, "expense-policy", POLICY, operation_id="create", action="create",
                     expected_revision=None, settings=settings)
    old = service.get(ctx, "expense-policy")
    assert any(_heading_only(engine.get_evidence(ctx.tenant_id, cid).content) for cid in old.segment_cids)
    receipt = service.replace(ctx, "expense-policy", POLICY, operation_id="replace", expected_revision=1)
    record = engine.get_document_record(ctx.tenant_id, ctx.user_id, "expense-policy", ctx.branch)
    new = service.get(ctx, "expense-policy")
    assert record["settings"]["splitter_version"] == 2 and new.content == POLICY
    assert not any(_heading_only(engine.get_evidence(ctx.tenant_id, cid).content) for cid in new.segment_cids)
    assert set(receipt.retired_cids) == set(old.segment_cids) - set(new.segment_cids)
    for cid in receipt.retired_cids:
        assert engine.get_evidence(ctx.tenant_id, cid).retired_at is not None


def test_reconcile_keeps_the_target_splitter_version(docs):
    from dataclasses import replace

    engine, service, ctx = docs
    ctx = replace(ctx, role="operator")
    settings = {"splitter_version": 1, "chunk_chars": 2048, "trust_tier": 0, "sensitivity": 0,
                "access_policy": {"allow_principals": [ctx.user_id]}, "capability_tags": []}
    engine.branch("staging", tenant_id=ctx.tenant_id)
    service._publish(ctx, "doc", "# A\n\nbody one\n", operation_id="c", action="create",
                     expected_revision=None, settings=settings)
    service.create(replace(ctx, branch="staging"), "doc", "# A\n\nbody two\n", operation_id="c2")
    assert service.reconcile_branch_manifests(ctx, "main", "staging")["reconciled_count"] == 1
    record = engine.get_document_record(ctx.tenant_id, ctx.user_id, "doc", "staging")
    assert record["settings"]["splitter_version"] == 2


def _skill(store, root, name, description, body="Steps."):
    folder = root / name
    folder.mkdir()
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n{body}\n")
    return store.import_skill(str(folder), "m")["skill_id"]


def test_common_word_skill_name_boosts_instead_of_hijacking_search(tmp_path):
    from mnemosyne.skills import SkillStore

    store = SkillStore(str(tmp_path / "skills.sqlite"))
    _skill(store, tmp_path, "search", "Scrape Google result pages through a proxy.")
    _skill(store, tmp_path, "relational-modeling", "Design a database schema with tables, keys and indexes.",
           "Model the user tables and their indexes.")
    _skill(store, tmp_path, "pdf", "Read and fill PDF files.")
    _skill(store, tmp_path, "caveman", "Talk like a caveman.")
    _skill(store, tmp_path, "caveman-review", "Review code tersely.")
    ranked = store.search("design a database schema with indexes for user search", limit=2)
    assert [hit["name"] for hit in ranked["skills"]][0] == "relational-modeling"
    assert len(ranked["skills"]) == 2 and ranked["matched"] == "words"
    for query, name in (("pdf", "pdf"), ("use the pdf skill", "pdf"), ("caveman-review", "caveman-review")):
        hits = store.search(query)["skills"]
        assert hits[0]["name"] == name, query
    assert [hit["name"] for hit in store.search("caveman-review")["skills"]] == ["caveman-review"]


def test_front_matter_reads_yaml_block_scalars():
    from mnemosyne.skills import front_matter

    meta, body = front_matter("---\nname: x\ndescription: >\n  Folded\n  text.\ntags:\n  - a\n"
                              "notes: |-\n  line one\n  line two\n---\nbody")
    assert meta == {"name": "x", "description": "Folded text.", "tags": ["a"], "notes": "line one\nline two"}
    assert body == "body"


def _live_texts(tools, tenant, word):
    rows = tools.engine.export_tenant(tenant)["evidence"]
    return [r["content"] for r in rows if word in r.get("content", "") and not r.get("retired_at")]


def test_reimported_skill_forgets_superseded_text_but_keeps_shared_and_library(tmp_path, monkeypatch):
    from mnemosyne.mcp_server import MnemosyneMcpServer

    monkeypatch.delenv("MNEMOSYNE_SKILLS_DB", raising=False)
    head = "---\nname: {}\ndescription: Steps to deploy the billing service\n---\n# Deploy\n\n"
    shared = "Notify the oncall channel on Slack.\n"
    deploy, twin = tmp_path / "deploy-checklist", tmp_path / "flyway-notes"
    deploy.mkdir()
    twin.mkdir()
    (deploy / "SKILL.md").write_text(head.format("deploy-checklist") + "Run the migration with flyway.\n\n"
                                     + "Warm the cache with redis.\n\n" + shared)
    (twin / "SKILL.md").write_text(head.format("flyway-notes") + "Run the migration with flyway.\n")
    with MnemosyneMcpServer(store_path=tmp_path / "store.json") as server:
        tools = server.tools
        first = tools.framework_import(str(deploy), tenant_id="t", user_id="u")
        other = tools.framework_import(str(twin), tenant_id="t", user_id="u")
        (deploy / "SKILL.md").write_text(head.format("deploy-checklist") + "Run the migration with liquibase.\n\n" + shared)
        assert tools.framework_import(str(deploy), tenant_id="t", user_id="u")["revision"] == 2
        tools.framework_import(str(deploy), tenant_id="t", user_id="u")  # no re-ingest loop
        assert _live_texts(tools, "t", "redis") == []  # the superseded step left memory
        assert len(_live_texts(tools, "t", "liquibase")) == 1
        assert len(_live_texts(tools, "t", "oncall")) == 1
        assert len(_live_texts(tools, "t", "flyway")) == 1  # still held by the other skill
        store = tools.skill_store
        old = store._skill(first["skill_id"], 1)
        assert old["name"] == "deploy-checklist" and "flyway" in old["units"]
        assert json.loads(old["memory"])["source_cids"] == []
        assert store._skill(other["skill_id"])["name"] == "flyway-notes"
        tools.skill_forget(other["skill_id"])
        assert _live_texts(tools, "t", "flyway") == []
        assert store._skill(first["skill_id"], 1)["name"] == "deploy-checklist"  # history is kept


class _Procedure:
    def __init__(self, name, body):
        self.name, self.body, self.signature = name, body, ""

    def to_dict(self):
        return {"name": self.name}


def test_procedure_search_ranks_reworded_queries():
    from mnemosyne.mcp_tools import MemoryTools

    records = [_Procedure("Procedure for date math in deploy", "Use UTC offsets."),
               _Procedure("Procedure for pytest import error in billing service", "Fix sys.path in conftest."),
               _Procedure("Procedure for alias drift", "Re-resolve entity aliases.")]

    def rank(query, limit=10):
        found = MemoryTools._rank_learning(query, records, lambda r: f"{r.name} {r.body} {r.signature}", limit)
        return [r["name"] for r in found]

    billing = "Procedure for pytest import error in billing service"
    assert rank("import error pytest")[0] == billing
    assert rank("pytest fails with ImportError in billing")[0] == billing
    assert rank("alias drift") == ["Procedure for alias drift"]
    assert rank("quantum chromodynamics") == []
    assert len(rank("")) == 3 and len(rank("procedure", limit=1)) == 1


def test_book_passages_are_ingested_once(tmp_path, monkeypatch):
    import zipfile

    from mnemosyne.mcp_server import MnemosyneMcpServer
    from mnemosyne.skills import SkillStore

    monkeypatch.setattr(SkillStore, "_convert", lambda self, s, r: None)  # the framework never comes
    monkeypatch.delenv("MNEMOSYNE_SKILLS_DB", raising=False)
    book = tmp_path / "Garden.epub"
    with zipfile.ZipFile(book, "w") as z:
        z.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>')
        z.writestr("OEBPS/content.opf", '<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
                   '<item id="a" href="one.xhtml"/><item id="b" href="two.xhtml"/></manifest>'
                   '<spine><itemref idref="a"/><itemref idref="b"/></spine></package>')
        z.writestr("OEBPS/one.xhtml", "<html><body><p>Let compost rest for six weeks.</p></body></html>")
        z.writestr("OEBPS/two.xhtml", "<html><body><p>Water seedlings at dawn.</p></body></html>")
    with MnemosyneMcpServer(store_path=tmp_path / "store.json") as server:
        tools = server.tools
        imported = tools.framework_import(str(book), tenant_id="t", user_id="u")
        tools.framework_status(imported["skill_id"])
        rows = [r for r in tools.engine.export_tenant("t")["evidence"]
                if "compost" in r.get("content", "") and not r.get("retired_at")]
        assert [r["source_type"] for r in rows] == ["book-passage"]
        memory = json.loads(tools.skill_store._skill(imported["skill_id"])["memory"])
        assert memory["source_cids"] == memory["passages"] and len(memory["passages"]) >= 1


def test_skill_search_reuses_its_index_until_any_store_writes(tmp_path, monkeypatch):
    import mnemosyne.passages as passages
    from mnemosyne.skills import SkillStore

    built = []
    real = passages.PassageIndex

    class Counting(real):
        def __init__(self, *args, **kwargs):
            built.append(1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(passages, "PassageIndex", Counting)
    store = SkillStore(str(tmp_path / "skills.sqlite"))
    deploy = _skill(store, tmp_path, "deploy-billing", "Deploy the billing service with liquibase migrations.")
    _skill(store, tmp_path, "garden", "Plant tomatoes and water seedlings.")
    assert store.search("liquibase migrations")["skills"][0]["skill_id"] == deploy
    assert store.search("water the seedlings")["skills"][0]["name"] == "garden"
    assert len(built) == 1
    other = SkillStore(str(tmp_path / "skills.sqlite"))  # a second process on the same file
    with other._sql() as conn:
        conn.execute("UPDATE skill_revisions SET name = 'erased skill', applicability = '', units = '[]', "
                     "state = 'retired' WHERE skill_id = ?", (deploy,))
    assert store.search("liquibase migrations")["skills"] == []
    assert store.search("deploy-billing")["skills"] == []
    assert len(built) == 2
