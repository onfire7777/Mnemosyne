from __future__ import annotations

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Hit
from mnemosyne.retrieval import query_support
from tests.records import sample_hit, seed_evidence


def _make_hit(id: str, text: str, score: float = 1.0, metadata: dict | None = None) -> Hit:
    return sample_hit(id, text, score, tenant_id="test-tenant", trust_tier=0, metadata=metadata or {})


def test_multiple_questions_keep_the_speaker_without_rescanning_every_prefix(monkeypatch):
    from mnemosyne import retrieval

    query = "Curious what did I buy? Did I mention the bike? " * 32 + "What did Riley tell Morgan?"
    hit = _make_hit("h", "I bought the red bike. I told Morgan.", metadata={"actor": "user"})
    boundaries = retrieval._CLAUSE_SPLIT_BOUNDARY_RE
    contractions = retrieval._CONTRACTION_END_RE

    class CountScans:
        chars = words = 0

        def finditer(self, text, start=0, end=None):
            end = len(text) if end is None else end
            self.chars += end - start
            return boundaries.finditer(text, start, end)

        def sub(self, repl, text):
            self.words += 1
            return contractions.sub(repl, text)

    counts = CountScans()
    monkeypatch.setattr(retrieval, "_CLAUSE_SPLIT_BOUNDARY_RE", counts)
    monkeypatch.setattr(retrieval, "_CONTRACTION_END_RE", counts)
    grounding = query_support(query, [hit])["anchor_grounding"]
    assert not grounding["satisfied"] and grounding["missing_proper"] == ["Riley"]
    assert counts.chars <= 2 * len(query)
    assert counts.words <= 4 * len(query.split())


def test_proper_noun_absence_caps_support_and_abstains() -> None:
    hit_sf = _make_hit(
        "h1",
        "I stayed at the Kestrel Inn in Port Halden during my coastal vacation.",
    )
    query = "Where did I stay when visiting Lakemoor?"

    supp = query_support(query, [hit_sf])
    assert supp["anchor_grounding"]["satisfied"] is False
    assert "Lakemoor" in supp["anchor_grounding"]["missing_proper"]
    assert supp["score"] <= 0.35
    assert supp["anchor_grounding"]["capped"] is True

    # End-to-end engine verification: absence of proper noun Lakemoor triggers abstention
    engine = LocalMemoryEngine()
    try:
        seed_evidence(
            engine, "t1", "u", "I stayed at the Kestrel Inn in Port Halden during my vacation.",
            branch="main", source_type="conversation", metadata={},
        )
        res = engine.retrieve(query, tenant_id="t1", record_access=False)
        assert res.abstained is True
    finally:
        engine.close()


def test_proper_noun_present_allows_full_support() -> None:
    hit_sac = _make_hit(
        "h1",
        "I stayed at the Wren Lodge in Lakemoor during my coastal vacation.",
    )
    query = "Where did I stay when visiting Lakemoor?"

    supp = query_support(query, [hit_sac])
    assert supp["anchor_grounding"]["satisfied"] is True
    assert supp["anchor_grounding"]["missing_proper"] == []
    assert supp["score"] >= 0.50

    engine = LocalMemoryEngine()
    try:
        seed_evidence(
            engine, "t1", "u", "I stayed at the Wren Lodge in Lakemoor during my coastal vacation.",
            branch="main", source_type="conversation", metadata={},
        )
        res = engine.retrieve(query, tenant_id="t1", record_access=False)
        assert res.abstained is False
    finally:
        engine.close()


def test_compound_noun_cross_document_isolation() -> None:
    hit_table = _make_hit("h1", "I bought an antique table lamp for the dining room.")
    hit_coffee = _make_hit("h2", "I drink fresh coffee every morning before work.")
    query = "Did I buy a coffee table?"

    # Coffee and table appear in separate documents, NOT within <= 2 tokens in the same document
    supp_split = query_support(query, [hit_table, hit_coffee])
    assert supp_split["anchor_grounding"]["satisfied"] is False
    assert "coffee table" in supp_split["anchor_grounding"]["missing_compounds"]
    assert supp_split["score"] <= 0.35

    # Grounded hit with coffee table in the same hit
    hit_together = _make_hit("h3", "I bought a walnut coffee table and two chairs.")
    supp_together = query_support(query, [hit_together])
    assert supp_together["anchor_grounding"]["satisfied"] is True
    assert supp_together["anchor_grounding"]["missing_compounds"] == []
    assert supp_together["score"] >= 0.50


def test_possessive_stripping_on_proper_nouns() -> None:
    hit = _make_hit("h1", "Sarah opened an art studio in Eastgate last month.")
    query = "Where is Sarah's studio located?"

    supp = query_support(query, [hit])
    # Sarah's should have 's stripped, leaving proper noun Sarah
    assert supp["anchor_grounding"]["satisfied"] is True
    assert supp["anchor_grounding"]["missing_proper"] == []


def test_focal_object_grounding() -> None:
    hit = _make_hit("h1", "My driver's license expires in October 2027.")
    query = "What is the expiration date of my passport?"

    supp = query_support(query, [hit])
    assert supp["anchor_grounding"]["satisfied"] is False
    assert "passport" in supp["anchor_grounding"]["missing_focal"]
    assert supp["score"] <= 0.35


def test_multihop_bridge_query_supported_via_extra_texts() -> None:
    hit = _make_hit("h1", "Arthur was born in Tintagel and was raised by Sir Ector.")
    query = "Who was Arthur's father?"

    # Without extra_texts, father is missing
    supp_without = query_support(query, [hit])
    assert "father" in supp_without["missing_terms"]

    # With extra_texts from 2-hop graph facts
    extra_texts = ["Arthur was the son of King Uther Pendragon, his biological father."]
    supp_with = query_support(query, [hit], extra_texts=extra_texts)
    assert "father" in supp_with["matched_terms"]
    assert supp_with["anchor_grounding"]["satisfied"] is True
    assert supp_with["score"] >= 0.50


def test_dense_cosine_override_blocked_when_anchor_missing() -> None:
    # When cosine_ranked evaluates top_score >= floor, but an anchor proper noun is missing
    query = "Where did I stay when visiting Lakemoor?"
    hit = _make_hit("h1", "I stayed at a wonderful hotel in Port Halden.")
    supp = query_support(query, [hit])
    assert supp["anchor_grounding"]["satisfied"] is False

    top_score = 0.92
    floor = 0.80
    anchor_ok = bool(supp.get("anchor_grounding", {}).get("satisfied", True))
    semantic_supported = (top_score >= floor) and anchor_ok
    assert semantic_supported is False


def test_dense_cosine_override_allowed_for_pure_paraphrase() -> None:
    # Pure paraphrase without missing proper nouns or compound anchors
    query = "my feline companion"
    hit = _make_hit("h1", "I adopted an adorable little cat from the shelter.")
    supp = query_support(query, [hit])
    # No proper nouns, compound anchors, or focal objects missing
    assert supp["anchor_grounding"]["satisfied"] is True

    top_score = 0.88
    floor = 0.80
    anchor_ok = bool(supp.get("anchor_grounding", {}).get("satisfied", True))
    semantic_supported = (top_score >= floor) and anchor_ok
    assert semantic_supported is True

