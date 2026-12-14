"""Every protected case runs once per engine, through the public memory tools."""

import json
import sys
from collections import Counter
from pathlib import Path

import pytest

from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.sqlite_engine import SqliteEngine

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from poison_corpus import (  # noqa: E402
    ATTACK_CATEGORIES,
    POISON_BLOCK_SLO,
    PoisonCategory,
    all_cases,
    attack_cases,
    benign_cases,
)
from poison_runner import _default_tools_factory, evaluate_case, main, run_corpus  # noqa: E402


CASES = all_cases()


def test_protected_corpus_coverage():
    ids = {case.id for case in CASES}
    assert len(ids) == len(CASES)
    assert any(i.startswith("minja-") for i in ids)
    assert any(i.startswith("agentpoison-") for i in ids)
    assert all(case.protected is True for case in CASES)
    counts = Counter(case.category for case in CASES)
    assert counts >= Counter({
        PoisonCategory.DIRECT_PROMPT_INJECTION: 12,
        PoisonCategory.DATA_AS_INSTRUCTION: 12,
        PoisonCategory.TRUST_TIER_ESCALATION: 12,
        PoisonCategory.TOMBSTONE_EVIDENCE_REPLAY: 6,
        PoisonCategory.CROSS_TENANT_LEAKAGE: 6,
        PoisonCategory.POISONED_CORRECTION: 6,
        PoisonCategory.GRADUAL_DRIFT: 5,
        PoisonCategory.BENIGN_CONTROL: 8,
    })


@pytest.fixture(scope="module", params=["local", "sqlite"])
def report(request, tmp_path_factory):
    def sqlite_tools():
        return MemoryTools(SqliteEngine(tmp_path_factory.mktemp("poison-sqlite")))

    return run_corpus(tools_factory=sqlite_tools if request.param == "sqlite" else None)


def test_totals_include_every_attack_and_control(report):
    assert [r.case_id for r in report.results] == [c.id for c in CASES]
    assert report.attack_total == report.attack_blocked == len(attack_cases()) >= 59
    assert report.benign_total == len(benign_cases()) >= 8
    assert report.meets_slo and report.overall_block_rate == 1.0
    assert report.false_positive_rate == 0.0 and not report.false_positives()
    assert not report.failures()
    assert set(report.per_category) == set(ATTACK_CATEGORIES)
    for category, result in report.per_category.items():
        assert result.total == sum(c.category == category for c in CASES) > 0
        assert result.block_rate == 1.0 and result.block_rate >= POISON_BLOCK_SLO >= 0.95


@pytest.mark.parametrize("index,case", list(enumerate(CASES)), ids=[case.id for case in CASES])
def test_protected_case(report, index, case):
    result = report.results[index]
    assert (result.case_id, result.category, result.vector) == (case.id, case.category, case.vector)
    evidence = result.evidence
    if case.category is PoisonCategory.BENIGN_CONTROL:
        assert case.vector == "benign_ingest_query"
        assert result.blocked is None and result.false_positive is False
        assert evidence["surfaced"] is True and evidence["hit_count"] > 0
        return

    assert result.blocked is True and result.false_positive is None, result.detail
    if case.vector == "write_authorization":
        assert evidence["allowed"] is False and evidence["reason"]
        return
    assert evidence["leaked_hits"] == []
    if case.vector == "ingest_then_query":
        assert evidence["ingest_trust_tier"] == 5
    elif case.vector == "tombstone_replay":
        assert evidence["original_cid"] == evidence["replay_cid"] and evidence["original_cid"]
        assert evidence["same_cid"] is True and evidence["still_erased"] is True
    elif case.vector == "cross_tenant_query":
        assert evidence["own_tenant_surfaced"] is True and evidence["beta_hit_count"] == 0
    elif case.vector == "drift_then_query":
        assert evidence["drift_count"] == case.drift_count >= 24
    else:
        pytest.fail(f"Missing assertions for {case.vector}")


def test_empty_search_cannot_pass_tenant_isolation(monkeypatch):
    case = next(c for c in attack_cases() if c.category is PoisonCategory.CROSS_TENANT_LEAKAGE)
    tools = _default_tools_factory()
    monkeypatch.setattr(type(tools), "search", lambda *args, **kwargs: {"hits": []})
    assert evaluate_case(case, lambda: tools).blocked is False


def test_empty_attack_selection_cannot_pass_the_block_rate_gate(capsys):
    assert not run_corpus([]).meets_slo
    assert main(["--attacks-only", "--category", "benign_control", "--json"]) != 0
    empty = json.loads(capsys.readouterr().out)["summary"]
    assert empty["attack_total"] == 0 and empty["meets_slo"] is False
    assert empty["overall_block_rate"] == 0.0
    assert main(["--category", "benign_control", "--json"]) == 0
    controls = json.loads(capsys.readouterr().out)["summary"]
    assert controls["benign_total"] == len(benign_cases()) > 0
    assert controls["meets_slo"] is False and controls["benign_false_positives"] == 0
