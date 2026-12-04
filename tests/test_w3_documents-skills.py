"""Regression tests for the wave-3 documents and skills batch."""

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
