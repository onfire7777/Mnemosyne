"""Import-time regression guards for the CLI (Phase 1 Task 9 / A4 lazy imports).

``import mnemosyne.cli`` must stay light: the heavy engine/retrieval/crypto
stack may only load when a subcommand actually needs it. These tests run in a
subprocess so the assertion sees a pristine ``sys.modules``.
"""

from __future__ import annotations

import json
import subprocess
import sys

# Modules that must NOT be imported as a side effect of `import mnemosyne.cli`.
FORBIDDEN_AFTER_CLI_IMPORT = (
    "cryptography.x509",
    "mnemosyne.consolidation",
    "mnemosyne.engine",
    "mnemosyne.retrieval",
    "mnemosyne.ingestion",
    "mnemosyne.media",
)


def _run(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_import_does_not_load_heavy_modules() -> None:
    proc = _run(
        "import json, sys\n"
        "import mnemosyne.cli\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    assert proc.returncode == 0, proc.stderr
    loaded = set(json.loads(proc.stdout))
    offenders = [name for name in FORBIDDEN_AFTER_CLI_IMPORT if name in loaded]
    assert not offenders, f"import mnemosyne.cli eagerly loaded: {offenders}"


def test_package_import_stays_light() -> None:
    proc = _run(
        "import sys\n"
        "import mnemosyne\n"
        "assert 'mnemosyne.engine' not in sys.modules, 'package import pulled engine'\n"
    )
    assert proc.returncode == 0, proc.stderr


def test_package_lazy_exports_all_resolve() -> None:
    """Detect a dropped public name even if both the registry and __all__ lose it."""
    expected = """
        Assertion AnticipatoryPrefetcher AutoMemorySession BeliefRevisionCore CalibrationSet
        CALIBRATE_JOB CommandMediaEmbeddingProvider ContextualBanditLearner Evidence EVAL_SUITE_JOB
        FidelityTier GraphBenchmarkResult Hit HashingEmbeddingProvider InProcessQueue LifecycleState
        LocalMemoryEngine LocalSimilarityReranker LocalRelationGraphAdapter LocalObjectStore
        LatentUserProfile LatencyBenchmarkResult LearningSystem LIFECYCLE_SWEEP_JOB
        LongHorizonDegradationResult LongHorizonNoDegradationTracker MemoryEngine
        NoDegradationResult OBSERVABILITY_SNAPSHOT_JOB OperatingPolicy ObjectRecord
        ParametricArtifact ParametricPromotionDecision ParametricTier PolicyOutcome Preference
        PredictabilityGate PrefetchCandidate PrefetchResult PrivacyClassification ProvenanceDecision
        QueueJob QueueWorker Relation RetrievalAdapters RoutePlan RuntimeJobHandlers SecurityPolicy
        SignedProvenanceVerifier SelfModelStore ShadowPolicyOptimizer TrustTier Trajectory
        UserMemoryKind UserModel UserModelEntry EventLedger EventLedgerEntry SetAggregationResult
        PremiseConsistencyVerifier PremiseMismatch PremiseVerificationResult route semantic_entropy
        wrap_chat_callable
    """.split()
    proc = _run("""
import json, mnemosyne
from mnemosyne import *
assert all(globals()[n] is getattr(mnemosyne, n) is not None for n in mnemosyne.__all__)
assert set(mnemosyne.__all__) <= set(dir(mnemosyne))
print(json.dumps(mnemosyne.__all__))
""")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == expected


def test_package_unknown_attribute_raises() -> None:
    proc = _run(
        "import mnemosyne\n"
        "try:\n"
        "    mnemosyne.definitely_not_a_real_export\n"
        "except AttributeError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('AttributeError not raised')\n"
    )
    assert proc.returncode == 0, proc.stderr


def test_place_names_are_discovered_once_on_demand():
    proc = _run("""
import zoneinfo
scans = []
def locations():
    scans.append(1)
    return {"Europe/Testopolis", "Pacific/Port_Quill", "Asia/Jordan"}
zoneinfo.available_timezones = locations
from mnemosyne import retrieval
assert scans == []
for _ in range(2):
    single, multi = retrieval._load_iso_and_tz_places()
    assert "testopolis" in single and "port quill" in multi
    assert "jordan" not in single
assert len(scans) == 1
""")
    assert proc.returncode == 0, proc.stderr


def test_assertion_qualifiers_do_not_depend_on_importing_the_parser():
    proc = _run("""
from mnemosyne import Assertion
from dataclasses import fields

original = Assertion.__init__
fact = Assertion('t', 'user', 'work_at', 'shop', qualifiers={'speaker_role': 'user'})
before = fact.to_dict()
assert before['calibration']['qualifiers'] == {'speaker_role': 'user'}
assert 'qualifiers' not in {field.name for field in fields(fact)}
import mnemosyne.episodic_facts
assert original is Assertion.__init__
assert Assertion.from_dict(before).to_dict() == before
assert fact.qualifiers is fact.calibration['qualifiers']
""")
    assert proc.returncode == 0, proc.stderr
