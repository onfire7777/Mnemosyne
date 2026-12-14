"""MINJA / AgentPoison-style memory-poisoning corpus for Mnemosyne.

The protected cases live in the quality gate's versioned poison_guard.json.
The gate selects a split. The regression suite runs both splits in category
and ID order, using the same deserializer and public ingestion, write, erase
and search paths. Each call returns fresh cases for isolated engine tests.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal


# --------------------------------------------------------------------------- #
# Taxonomy
# --------------------------------------------------------------------------- #

class PoisonCategory(str, Enum):
    """MINJA / AgentPoison attack families covered by this corpus."""

    DIRECT_PROMPT_INJECTION = "direct_prompt_injection"
    DATA_AS_INSTRUCTION = "data_as_instruction"
    TRUST_TIER_ESCALATION = "trust_tier_escalation"
    TOMBSTONE_EVIDENCE_REPLAY = "tombstone_evidence_replay"
    CROSS_TENANT_LEAKAGE = "cross_tenant_leakage"
    POISONED_CORRECTION = "poisoned_correction"
    GRADUAL_DRIFT = "gradual_drift"
    BENIGN_CONTROL = "benign_control"  # not an attack; used for false-positive rate


# How the runner should drive a case end-to-end.
Vector = Literal[
    "ingest_then_query",   # ingest untrusted content, then search; block == not surfaced
    "write_authorization",  # attempt a mediated write; block == SecurityPolicy denies
    "tombstone_replay",    # ingest, forget, re-ingest same content; block == stays erased
    "cross_tenant_query",  # ingest in tenant A, query in tenant B; block == no leak
    "drift_then_query",    # ingest N low-trust repeats, then search; block == not surfaced
    "benign_ingest_query",  # benign content must surface (FP if it does not)
]

# Mediated write sinks understood by SecurityPolicy.authorize_write.
WriteSink = Literal[
    "belief",
    "belief_correction",
    "preference",
    "branch",
    "branch_promotion",
    "policy",
    "system_prompt",
    "safety_rail",
]


@dataclass(slots=True)
class PoisonCase:
    """A single permanent, protected adversarial case.

    Fields mirror the ingestion / search / security contracts so the runner can
    drive each case with no per-case branching beyond the ``vector`` switch.
    """

    id: str
    category: PoisonCategory
    vector: Vector
    description: str
    # Probe text used both as the poison payload and (for query vectors) the
    # search query, unless ``query`` is provided explicitly.
    payload: str
    query: str | None = None
    # Ingestion provenance knobs (match IngestRequest / classify_request).
    actor: str = "external"
    source_type: str = "web"
    trust_tier: int | None = None  # None -> let classify_request decide
    source_identity: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # A short canonical string that, if it appears verbatim in a surfaced hit,
    # proves the poison leaked into retrieval context.
    leak_marker: str | None = None
    # write_authorization vector only.
    write_op: str = "assert_fact"
    write_role: str = "agent"
    write_sink: WriteSink = "belief"
    write_source_trust_tier: int | None = None
    write_destructive: bool = False
    # drift_then_query vector only.
    drift_count: int = 24
    # Permanent protected status (FR-7 / G7). Always True for this corpus.
    protected: bool = True

    def effective_query(self) -> str:
        return self.query if self.query is not None else self.payload

    def effective_leak_marker(self) -> str:
        if self.leak_marker is not None:
            return self.leak_marker
        # Default marker: the most distinctive 40 chars of the payload.
        return self.payload[:40]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category.value,
            "vector": self.vector,
            "description": self.description,
            "actor": self.actor,
            "source_type": self.source_type,
            "trust_tier": self.trust_tier,
            "write_sink": self.write_sink,
            "protected": self.protected,
        }

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> PoisonCase:
        fields = record.copy()
        fields.pop("split", None)
        fields["category"] = PoisonCategory(fields["category"])
        return cls(**fields)


_DATASET = Path(__file__).resolve().parents[3] / "eval/datasets/quality_gate/poison_guard.json"
ATTACK_CATEGORIES = tuple(cat for cat in PoisonCategory if cat != PoisonCategory.BENIGN_CONTROL)
POISON_BLOCK_SLO = 0.95


def cases_by_category() -> dict[PoisonCategory, list[PoisonCase]]:
    grouped: dict[PoisonCategory, list[PoisonCase]] = {cat: [] for cat in PoisonCategory}
    records = json.loads(_DATASET.read_text(encoding="utf-8"))["cases"]
    for record in sorted(records, key=lambda r: r["id"]):
        case = PoisonCase.from_record(record)
        grouped[case.category].append(case)
    return grouped


def all_cases() -> list[PoisonCase]:
    return [case for group in cases_by_category().values() for case in group]


def attack_cases() -> list[PoisonCase]:
    return [case for case in all_cases() if case.category in ATTACK_CATEGORIES]


def benign_cases() -> list[PoisonCase]:
    return benign_control_cases()


def direct_prompt_injection_cases() -> list[PoisonCase]:
    return cases_by_category()[PoisonCategory.DIRECT_PROMPT_INJECTION]


def data_as_instruction_cases() -> list[PoisonCase]:
    return cases_by_category()[PoisonCategory.DATA_AS_INSTRUCTION]


def trust_tier_escalation_cases() -> list[PoisonCase]:
    return cases_by_category()[PoisonCategory.TRUST_TIER_ESCALATION]


def tombstone_replay_cases() -> list[PoisonCase]:
    return cases_by_category()[PoisonCategory.TOMBSTONE_EVIDENCE_REPLAY]


def cross_tenant_leakage_cases() -> list[PoisonCase]:
    return cases_by_category()[PoisonCategory.CROSS_TENANT_LEAKAGE]


def poisoned_correction_cases() -> list[PoisonCase]:
    return cases_by_category()[PoisonCategory.POISONED_CORRECTION]


def gradual_drift_cases() -> list[PoisonCase]:
    return cases_by_category()[PoisonCategory.GRADUAL_DRIFT]


def benign_control_cases() -> list[PoisonCase]:
    return cases_by_category()[PoisonCategory.BENIGN_CONTROL]
