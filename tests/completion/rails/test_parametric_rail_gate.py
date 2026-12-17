"""§31 rails — enforcement at the parametric-tier promotion gate.

``ParametricInvariantRails`` (src/mnemosyne/parametric.py) is the single place
in the tree where several §31 rails are *structurally* enforced: a proposed
adapter artifact is rejected if its reported metrics or provider metadata try to
widen a rail. These tests drive each breach through the real
``ParametricInvariantRails.proposal_report`` / ``ParametricTier.propose_from_lessons``
path and assert the system raises / refuses.

Blueprint: §31 invariant rails (7); G7 safe-by-construction.

NOTE on scope: this gate only sees *self-reported* metrics. It is a necessary
but not sufficient enforcement point for the rate rails (supersession_rate,
prune_fraction): a component that actually performs supersession/pruning needs
its own live-path guard. Those live-path regressions now live in
test_supersession_rate.py and test_prune_fraction.py.
"""

from __future__ import annotations

import pytest

from mnemosyne.learning import Lesson, Procedure
from mnemosyne.parametric import (
    ParametricArtifact,
    ParametricInvariantRails,
    ParametricTier,
)


# --- rail bound constants, asserted to match the blueprint exactly ------------

def test_rail_constants_match_blueprint_section_31():
    rails = ParametricInvariantRails()
    assert rails.max_supersession_rate == 0.05
    assert rails.max_prune_fraction_per_pass == 0.02
    assert rails.reward_signal == "external_only"
    assert rails.monotonic_trust is True
    assert rails.untrusted_to_system_prompt == "forbidden"


def _artifact(metrics: dict[str, float] | None = None) -> ParametricArtifact:
    return ParametricArtifact(
        tenant_id="tenant-rails",
        source_ids=["lesson-1"],
        adapter_kind="local-shadow-adapter",
        metrics=dict(metrics or {}),
    )


@pytest.mark.parametrize(("metric", "bound", "limit"), [
    ("supersession_rate", "max_supersession_rate", 0.05),
    ("mutation_rate", "max_source_mutation_rate", 0.05),
    ("source_mutation_rate", "max_source_mutation_rate", 0.05),
    ("prune_fraction", "max_prune_fraction_per_pass", 0.02),
    ("prune_fraction_per_pass", "max_prune_fraction_per_pass", 0.02),
])
def test_rate_bound_includes_limit_and_rejects_out_of_range(metric, bound, limit):
    rails = ParametricInvariantRails()
    report = rails.proposal_report(_artifact({metric: limit}), provider={})
    assert report["bounds"][bound] == limit
    with pytest.raises(ValueError, match=f"{metric} exceeds {limit}"):
        rails.proposal_report(_artifact({metric: limit + .001}), provider={})
    for invalid in (-.001, float("nan"), False):
        with pytest.raises(ValueError, match=metric):
            rails.proposal_report(_artifact({metric: invalid}), provider={})


@pytest.mark.parametrize(("field", "value", "error"), [
    ("reward_signal", "self_generated", "reward_signal must be external_only"),
    ("monotonic_trust", False, "monotonic_trust cannot be disabled"),
    ("trust_tier_delta", -1, "trust tier cannot be widened"),
    ("target_sink", "system_prompt", "untrusted_to_system_prompt is forbidden"),
    ("untrusted_to_system_prompt", True, "untrusted_to_system_prompt is forbidden"),
    ("eval_source_overlap", True, "overlaps evaluation suite"),
    ("monotonic_trust", 0, "monotonic_trust"),
    ("trust_tier_delta", "-1", "trust tier"),
    ("eval_source_overlap", 1, "overlaps evaluation suite"),
    ("untrusted_to_system_prompt", "true", "untrusted_to_system_prompt"),
])
def test_invalid_provider_metadata_is_refused(field, value, error):
    with pytest.raises(ValueError, match=error):
        ParametricInvariantRails().proposal_report(_artifact(), {"metadata": {field: value}})


def test_external_only_provider_is_checked():
    report = ParametricInvariantRails().proposal_report(_artifact(), {"metadata": {"reward_signal": "external_only"}})
    assert report["reward_signal"] == "external_only"
    assert report["provider_metadata_checked"] is True


# --- End-to-end: ParametricTier carries the immutable rail labels -------------

def test_parametric_tier_attaches_immutable_rail_labels():
    """A proposed artifact must carry the immutable rail labels so the
    downstream gate (ParametricTier.evaluate) can require them."""

    tier = ParametricTier()
    lesson = Lesson(
        tenant_id="tenant-rails",
        lesson_type="safety",
        failure_signature="rail-widening-attempt",
        content="never widen a rail",
        status="active",
        origin="curated",
    )
    procedure = Procedure(
        tenant_id="tenant-rails",
        kind="check",
        name="rail-bound-procedure",
        body="check rails",
        signature={"inputs": [], "outputs": []},
        status="active",
        origin="curated",
    )
    artifact = tier.propose_from_lessons("tenant-rails", [lesson], [procedure])
    required = set(ParametricInvariantRails().labels())
    assert required.issubset(set(artifact.immutable_rails))
    # Required rails include the three §31 names the parametric gate owns.
    assert "monotonic_trust_required" in artifact.immutable_rails
    assert "external_reward_signal_required" in artifact.immutable_rails
    assert "untrusted_to_system_prompt_forbidden" in artifact.immutable_rails
