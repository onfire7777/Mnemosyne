"""Mnemosyne memory compiler package.

Public names are re-exported lazily (PEP 562): importing :mod:`mnemosyne`
— e.g. as a side effect of ``import mnemosyne.cli`` — no longer pulls the
heavy engine/retrieval stack. ``from mnemosyne import X`` keeps working for
every name in ``__all__``; the providing module is imported on first access
and the resolved value is cached in the package namespace.
"""

from __future__ import annotations

import importlib
from typing import Any

# In public import order. Tests check this list against the published API.
_EXPORTS: dict[str, str] = {
    "Assertion": "mnemosyne.models",
    "AnticipatoryPrefetcher": "mnemosyne.prefetch",
    "AutoMemorySession": "mnemosyne.frameworks",
    "BeliefRevisionCore": "mnemosyne.belief",
    "CalibrationSet": "mnemosyne.calibration",
    "CALIBRATE_JOB": "mnemosyne.jobs",
    "CommandMediaEmbeddingProvider": "mnemosyne.retrieval",
    "ContextualBanditLearner": "mnemosyne.self_optimization",
    "Evidence": "mnemosyne.models",
    "EVAL_SUITE_JOB": "mnemosyne.jobs",
    "FidelityTier": "mnemosyne.lifecycle",
    "GraphBenchmarkResult": "mnemosyne.graph",
    "Hit": "mnemosyne.models",
    "HashingEmbeddingProvider": "mnemosyne.retrieval",
    "InProcessQueue": "mnemosyne.queue",
    "LifecycleState": "mnemosyne.lifecycle",
    "LocalMemoryEngine": "mnemosyne.engine",
    "LocalSimilarityReranker": "mnemosyne.retrieval",
    "LocalRelationGraphAdapter": "mnemosyne.graph",
    "LocalObjectStore": "mnemosyne.storage",
    "LatentUserProfile": "mnemosyne.user_model",
    "LatencyBenchmarkResult": "mnemosyne.benchmarks",
    "LearningSystem": "mnemosyne.learning",
    "LIFECYCLE_SWEEP_JOB": "mnemosyne.jobs",
    "LongHorizonDegradationResult": "mnemosyne.guard",
    "LongHorizonNoDegradationTracker": "mnemosyne.guard",
    "MemoryEngine": "mnemosyne.engine",
    "NoDegradationResult": "mnemosyne.guard",
    "OBSERVABILITY_SNAPSHOT_JOB": "mnemosyne.jobs",
    "OperatingPolicy": "mnemosyne.policy",
    "ObjectRecord": "mnemosyne.storage",
    "ParametricArtifact": "mnemosyne.parametric",
    "ParametricPromotionDecision": "mnemosyne.parametric",
    "ParametricTier": "mnemosyne.parametric",
    "PolicyOutcome": "mnemosyne.self_optimization",
    "Preference": "mnemosyne.models",
    "PredictabilityGate": "mnemosyne.prefetch",
    "PrefetchCandidate": "mnemosyne.prefetch",
    "PrefetchResult": "mnemosyne.prefetch",
    "PrivacyClassification": "mnemosyne.privacy",
    "ProvenanceDecision": "mnemosyne.provenance",
    "QueueJob": "mnemosyne.queue",
    "QueueWorker": "mnemosyne.queue",
    "Relation": "mnemosyne.models",
    "RetrievalAdapters": "mnemosyne.retrieval",
    "RoutePlan": "mnemosyne.engine",
    "RuntimeJobHandlers": "mnemosyne.jobs",
    "SecurityPolicy": "mnemosyne.security",
    "SignedProvenanceVerifier": "mnemosyne.provenance",
    "SelfModelStore": "mnemosyne.self_optimization",
    "ShadowPolicyOptimizer": "mnemosyne.self_optimization",
    "TrustTier": "mnemosyne.security",
    "Trajectory": "mnemosyne.learning",
    "UserMemoryKind": "mnemosyne.user_model",
    "UserModel": "mnemosyne.user_model",
    "UserModelEntry": "mnemosyne.user_model",
    "EventLedger": "mnemosyne.event_ledger",
    "EventLedgerEntry": "mnemosyne.event_ledger",
    "SetAggregationResult": "mnemosyne.event_ledger",
    "PremiseConsistencyVerifier": "mnemosyne.premise_verifier",
    "PremiseMismatch": "mnemosyne.premise_verifier",
    "PremiseVerificationResult": "mnemosyne.premise_verifier",
    "route": "mnemosyne.engine",
    "semantic_entropy": "mnemosyne.retrieval",
    "wrap_chat_callable": "mnemosyne.frameworks",
}
__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
