"""Promotion gate, protected regression cases, and branch rollback."""

from __future__ import annotations

from copy import copy
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Any, Callable, Literal, Mapping, Sequence

from mnemosyne._callables import call_for_tenant
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.payloads import discard_branch
from mnemosyne.policy import OperatingPolicy
from mnemosyne.standing import standing

CaseTier = Literal["smoke", "core", "archive"]
CaseOrigin = Literal["curated", "genuine", "synthetic"]
VALID_CASE_ORIGINS = frozenset({"curated", "genuine", "synthetic"})
GATING_CASE_ORIGINS = frozenset({"curated", "genuine"})
VALID_CASE_MODES = frozenset({"shadow", "active"})


@dataclass(slots=True)
class FactCorroborationVerdict:
    """§23.3 / §7 #17 verdict: may a fact-candidate proceed to promotion?

    Fail-closed when independent *external* corroboration is missing or when
    only self-generated echoes are present. Consumes Standing's effective
    independent count (self-echo zeroed for non-grounded reality classes).
    """

    allowed: bool
    independent_external_count: int
    required: int
    reason: str
    standing: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_fact_external_corroboration(
    *,
    unit_signals: Mapping[str, Any] | None,
    policy: OperatingPolicy | None = None,
    min_external: int | None = None,
) -> FactCorroborationVerdict:
    """Gate fact-candidates on provenance-independent external corroboration.

    Uses Standing to derive the *effective* independent external count. Raw
    self-generated corroboration never raises the effective count and cannot
    satisfy the floor. Missing signals fail closed.
    """

    pol = policy if policy is not None else OperatingPolicy()
    required = max(
        1,
        int(
            min_external
            if min_external is not None
            else getattr(pol, "min_external_corroboration_for_fact", 2)
        ),
    )
    score = standing(unit_signals)
    payload = score.to_dict()
    inputs = dict(payload.get("explain", {}).get("inputs", {}))
    independent = int(inputs.get("effective_independent_corroboration_count", 0) or 0)
    self_echo = int(inputs.get("self_generated_corroboration_count", 0) or 0)
    reality = str(inputs.get("reality_class", "unknown"))

    if reality != "grounded":
        return FactCorroborationVerdict(
            allowed=False,
            independent_external_count=0,
            required=required,
            reason=(
                f"fail-closed: reality_class={reality!r} is not externally grounded; "
                "self-only or unknown corroboration cannot promote fact-candidates (§23.3)"
            ),
            standing=payload,
        )
    if independent < required:
        detail = (
            f"insufficient independent external corroboration: {independent} < required {required}"
        )
        if self_echo > 0:
            detail += f" (rejected {self_echo} self-generated corroborator(s))"
        if independent == 0:
            detail = f"missing independent external corroboration: {detail}"
        return FactCorroborationVerdict(
            allowed=False,
            independent_external_count=independent,
            required=required,
            reason=detail,
            standing=payload,
        )
    return FactCorroborationVerdict(
        allowed=True,
        independent_external_count=independent,
        required=required,
        reason=(
            f"external corroboration satisfied: {independent} independent source(s) "
            f">= required {required}"
        ),
        standing=payload,
    )


def answer_present(expected: str, hits, *, abstained: bool) -> bool:
    """Promotion, replay and adapter checks require a nonblank, supported answer."""
    if abstained or not isinstance(expected, str) or not expected.strip():
        return False
    return expected.lower() in "\n".join(getattr(hit, "text", "") for hit in hits).lower()


@dataclass(slots=True)
class RegressionCase:
    id: str
    signature: str
    query: str
    expected_substring: str
    tier: CaseTier = "smoke"
    protected: bool = False
    origin: CaseOrigin = "curated"
    mode: Literal["shadow", "active"] = "active"

    def __post_init__(self) -> None:
        if self.origin not in VALID_CASE_ORIGINS:
            raise ValueError(f"regression case origin must be one of {sorted(VALID_CASE_ORIGINS)}")
        if self.mode not in VALID_CASE_MODES:
            raise ValueError(f"regression case mode must be one of {sorted(VALID_CASE_MODES)}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RegressionCase":
        return cls(**dict(data))


@dataclass(slots=True)
class Candidate:
    id: str
    kind: Literal["lesson", "procedure", "policy", "preference", "fact"]
    signature: str
    description: str
    branch: str
    source_evidence_cids: list[str]
    # Optional Standing-shaped unit signals for §7 #17 fact corroboration.
    # When omitted on kind=="fact", PromotionGate derives a local oracle from
    # distinct source_evidence_cids (grounded count only — not self-echo).
    unit_signals: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CounterfactualVerdict:
    """Verdict from a counterfactual-replay hook (§30.6).

    Produced by the CC-LS counterfactual-replay scorer: replaying a historical
    session against the candidate predicts whether the change actually lifts task
    success. ``passed`` False vetoes promotion even when the point-check
    regression suite is green.
    """

    passed: bool
    predicted_lift: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# A counterfactual-replay hook receives the gate decision context and returns a
# verdict. Owned/implemented by CC-LS; the gate only provides the seam.
CounterfactualHook = Callable[[str, "Candidate", LocalMemoryEngine, list[str], list[str]], CounterfactualVerdict]


@dataclass(slots=True)
class GateResult:
    candidate_id: str
    promoted: bool
    protected_regressions: list[str]
    failed_cases: list[str]
    passed_cases: list[str]
    margin: float
    rollback_branch: str | None
    counterfactual: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class GroupGateResult:
    """One promotion-gate run over several candidates applied together on one canary branch."""

    branch: str
    candidate_ids: list[str]
    promoted: bool
    protected_regressions: list[str]
    failed_cases: list[str]
    passed_cases: list[str]
    margin: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


IGNITION_N_ACTIVE = 30
IGNITION_MIN_CURATED = 20
IGNITION_MIN_GENUINE = 5


@dataclass(slots=True)
class IgnitionStatus:
    """Suite-ignition readiness for the OQ5 shadow-to-active promotion flip."""

    mode: Literal["SHADOW", "ACTIVE"]
    ready: bool
    n_active: int
    n_active_target: int
    counts: dict[str, int]
    blocking_reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def canary_branch_name(signature: str) -> str:
    """A content-free canary name: memory text never becomes a branch identifier."""
    return f"canary-{sha256(str(signature).encode('utf-8')).hexdigest()[:16]}"


def _gate_branches(engine, tenant_id, name=None):
    lookup = getattr(engine, "_gate_branches", None)
    return lookup(tenant_id, name) if callable(lookup) else getattr(engine, "branches", None)


def sweep_stale_canaries(engine: Any, tenant_id: str, *, older_than_seconds: float = 3600.0, now: Any = None) -> list[str]:
    """Discard canary branches left behind by an interrupted evaluation.

    A gate removes its own canary, but a process killed mid-evaluation (for
    example at a runtime limit) cannot. Only branches of kind ``canary`` older
    than ``older_than_seconds`` are removed, so a live evaluation is never touched.
    """
    from datetime import UTC, datetime

    from mnemosyne.models import parse_dt

    registry = _gate_branches(engine, tenant_id)
    if not isinstance(registry, Mapping):
        return []
    current = now or datetime.now(UTC)
    removed: list[str] = []
    for name, info in list(registry.items()):
        if name == "main" or not isinstance(info, Mapping) or info.get("kind") != "canary":
            continue
        created = info.get("created_at")
        created_at = parse_dt(created) if isinstance(created, str) else created
        if created_at is None or (current - created_at).total_seconds() < older_than_seconds:
            continue
        try:
            discard_branch(engine, name, tenant_id, always_discard=True)
        except (KeyError, ValueError):
            continue  # another tenant's branch or already gone
        removed.append(name)
    return removed


class PromotionGate:
    def __init__(
        self,
        engine: LocalMemoryEngine,
        cases: list[RegressionCase],
        noise_margin: float = 0.01,
        counterfactual_hook: CounterfactualHook | None = None,
        require_ignition: bool = False,
        policy: OperatingPolicy | None = None,
        retrieval_context: Mapping[str, Any] | None = None,
    ):
        self.engine = engine
        self.cases = cases
        self.retrieval_context = dict(retrieval_context or {})
        # Regression cases inspect retained evidence, including execution traces.
        # Ordinary recall's relevance filter must not hide a case's source.
        self.retrieval_context.setdefault("include_operational", True)
        self.noise_margin = noise_margin
        # Optional §30.6 seam: when set, a counterfactual-replay verdict can veto an
        # otherwise-promotable candidate. Default ``None`` preserves prior behaviour.
        self.counterfactual_hook = counterfactual_hook
        self.require_ignition = require_ignition
        # §23.3 / §7 #17 policy floor for fact-candidate external corroboration.
        self.policy = policy if policy is not None else OperatingPolicy()

    def _reader_context(self, reader: str | None) -> dict[str, Any]:
        # Cases replay as the candidate's owner, who alone can read its owner-scoped sources.
        if not reader:
            return self.retrieval_context
        return {**self.retrieval_context, "user_id": reader, "principal": reader}

    def relevant_cases(self, candidate: Candidate) -> list[RegressionCase]:
        return self.group_relevant_cases((candidate,))

    def ignition_status(self) -> IgnitionStatus:
        """Return the private-suite readiness gate for OQ5 cold-loop promotion."""

        counts = {"curated": 0, "genuine": 0, "synthetic": 0}
        protected_present = False
        for case in self.cases:
            origin = getattr(case, "origin", "curated")
            if getattr(case, "mode", "active") != "active":
                continue
            if origin not in counts:
                continue
            counts[origin] += 1
            if origin in GATING_CASE_ORIGINS and case.protected:
                protected_present = True
        n_active = counts["curated"] + counts["genuine"]
        blocking: list[str] = []
        if counts["curated"] < IGNITION_MIN_CURATED:
            blocking.append(f"curated {counts['curated']} < required {IGNITION_MIN_CURATED}")
        if counts["genuine"] < IGNITION_MIN_GENUINE:
            blocking.append(f"genuine {counts['genuine']} < required {IGNITION_MIN_GENUINE}")
        if n_active < IGNITION_N_ACTIVE:
            blocking.append(f"N_active {n_active} < target {IGNITION_N_ACTIVE}")
        if not protected_present:
            blocking.append("no protected active curated/genuine case present")
        ready = not blocking
        return IgnitionStatus(
            mode="ACTIVE" if ready else "SHADOW",
            ready=ready,
            n_active=n_active,
            n_active_target=IGNITION_N_ACTIVE,
            counts=counts,
            blocking_reasons=blocking,
        )

    def _run_canary(self, tenant_id, branch, recheck, evaluate):
        """Keep public callbacks on a writable fork. Only the fact worker shares evidence."""
        self._reset_branch(branch, tenant_id)

        def run(engine):
            gate = self
            if engine is not self.engine:
                if refused := recheck(branch):
                    return refused
                gate = copy(self)
                gate.engine = engine
            gate._branch(branch, tenant_id)
            try:
                return evaluate(gate)
            except BaseException:
                # A private trial rolls back on close. Clean up persistent forks explicitly.
                if gate is self:
                    self._discard_quietly(branch, tenant_id)
                raise

        preview = getattr(self.engine, "_fact_trial", None)
        if recheck and preview and self.counterfactual_hook is None and self.retrieval_context.get("include_operational"):
            return preview(tenant_id, branch, run)
        return run(self.engine)

    def _check_cases(self, tenant, branch, cases, context, evaluator=None):
        passed, failed, protected = [], [], []
        for case in cases:
            ok = evaluator(case, branch) if evaluator is not None else None
            if ok is None:
                result = self.engine.retrieve(case.query, tenant_id=tenant, branch=branch,
                                              deep=case.tier != "smoke", record_access=False, filt=context)
                ok = answer_present(case.expected_substring, result.hits, abstained=result.abstained)
            if ok:
                passed.append(case.id)
            else:
                failed.append(case.id)
                if case.protected:
                    protected.append(case.id)
        # Pin the tested snapshot before any rail charges the caller's budget.
        if getattr(self.engine, "_fact_branch", None) == branch:
            self.engine._publish_trial(tenant, branch)
        return passed, failed, protected, len(passed) / max(len(passed) + len(failed), 1) - self.noise_margin

    def evaluate(
        self,
        tenant_id: str,
        candidate: Candidate,
        apply_candidate: Callable[[LocalMemoryEngine, str], None],
        pre_merge_check: Callable[[LocalMemoryEngine, str], str | None] | None = None,
        *,
        _case_evaluator: Callable[[RegressionCase, str], bool | None] | None = None,
        _recheck=None,
        reader: str | None = None,
    ) -> GateResult:
        branch = candidate.branch
        context = self._reader_context(reader)
        return self._run_canary(
            tenant_id, branch, _recheck,
            lambda gate: gate._evaluate_on_branch(
                tenant_id, candidate, branch, apply_candidate, pre_merge_check, _case_evaluator, context
            ),
        )

    def _evaluate_on_branch(
        self,
        tenant_id: str,
        candidate: Candidate,
        branch: str,
        apply_candidate: Callable[[LocalMemoryEngine, str], None],
        pre_merge_check: Callable[[LocalMemoryEngine, str], str | None] | None,
        _case_evaluator: Callable[[RegressionCase, str], bool | None] | None,
        context: dict[str, Any],
    ) -> GateResult:
        apply_candidate(self.engine, branch)
        passed, failed, protected_regressions, margin = self._check_cases(
            tenant_id, branch, self.relevant_cases(candidate), context, _case_evaluator
        )
        promoted = not protected_regressions and not failed and margin > 0
        if not promoted and not passed and not failed:
            failed.append("no_relevant_gate_cases")  # an honest reason instead of an empty rejection
        counterfactual: dict[str, Any] | None = None
        if self.counterfactual_hook is not None:
            verdict = self.counterfactual_hook(tenant_id, candidate, self.engine, passed, failed)
            counterfactual = verdict.to_dict()
            # Replay-fidelity term consumed by the cold-loop counterfactual rail.
            counterfactual["replay_predicted_lift"] = verdict.predicted_lift
            # Counterfactual replay can veto an otherwise-promotable candidate, but
            # never rescues one the regression suite already failed.
            if promoted and not verdict.passed:
                promoted = False
        if promoted and pre_merge_check is not None:
            rail_violation = pre_merge_check(self.engine, branch)
            if rail_violation:
                failed.append(rail_violation)
                protected_regressions.append(rail_violation)
                promoted = False
        if promoted and self.require_ignition:
            ignition = self.ignition_status()
            if not ignition.ready:
                failed.append("ignition_not_ready: " + "; ".join(ignition.blocking_reasons))
                promoted = False
        # §23.3 / §7 #17: fact-candidates require independent external corroboration
        # (Standing effective count). Self-echo and missing signals fail closed and
        # can veto an otherwise-promotable candidate; never rescue a failed suite.
        # Explicit unit_signals enforce the full policy floor (default 2). When only
        # source CIDs are available, derive local-oracle signals and apply a
        # transitional min_external=1 so consolidation's dual-standard CID floor
        # (min_corroboration default 1) is not silently rewritten here — Plan may
        # later admit consolidation migration onto the Standing rail.
        if candidate.kind == "fact":
            explicit = getattr(candidate, "unit_signals", None)
            fact_verdict = evaluate_fact_external_corroboration(
                unit_signals=self._fact_unit_signals(candidate),
                policy=self.policy,
                min_external=None if explicit is not None else 1,
            )
            if promoted and not fact_verdict.allowed:
                reason = f"fact_external_corroboration: {fact_verdict.reason}"
                failed.append(reason)
                protected_regressions.append(reason)
                promoted = False
        rollback_branch = None
        if promoted:
            self._merge(branch, tenant_id)
        else:
            rollback_branch = branch
            self._discard(branch, tenant_id)
        return GateResult(candidate.id, promoted, protected_regressions, failed, passed, margin, rollback_branch, counterfactual)

    # --- group evaluation (blueprint §17.4 / §23.3: "the gate runs once per batch") -------

    def supports_group_evaluation(self) -> bool:
        """Group runs are offered only when no rail needs a per-candidate verdict.

        A counterfactual hook scores one candidate at a time and the ignition rail would
        reject every candidate alike, so either keeps the per-candidate gate.
        """
        return self.counterfactual_hook is None and not self.require_ignition

    def group_eligible(self, candidate: Candidate) -> bool:
        """May ``candidate`` share a group run?

        A candidate the per-candidate gate rejects whatever the cases say - one with no
        relevant case (its margin can never be positive) or one the fact-corroboration rail
        refuses - is evaluated alone, so its rejection is exactly the per-candidate one.
        """
        if not self.relevant_cases(candidate):
            return False
        if candidate.kind == "fact":
            explicit = getattr(candidate, "unit_signals", None)
            verdict = evaluate_fact_external_corroboration(
                unit_signals=self._fact_unit_signals(candidate),
                policy=self.policy,
                min_external=None if explicit is not None else 1,
            )
            if not verdict.allowed:
                return False
        return True

    def group_relevant_cases(self, candidates: Sequence[Candidate]) -> list[RegressionCase]:
        """Every case relevant to any of ``candidates``, in suite order, each once."""
        terms = None
        relevant = []
        for case in self.cases:
            if not case.protected and case.tier != "smoke":
                if terms is None:
                    terms = {term for candidate in candidates for term in candidate.signature.lower().split()}
                if terms.isdisjoint((case.signature + " " + case.query).lower().split()):
                    continue
            relevant.append(case)
        return relevant

    def evaluate_group(
        self,
        tenant_id: str,
        candidates: Sequence[Candidate],
        apply_candidates: Callable[[LocalMemoryEngine, str], None],
        pre_merge_check: Callable[[LocalMemoryEngine, str], str | None] | None = None,
        *,
        _recheck=None,
        reader: str | None = None,
    ) -> GroupGateResult:
        """Apply every candidate on ONE canary branch, run the union of their relevant cases
        once, and merge the branch only when every case passes and the rail check is clean.

        The same decision rule as :meth:`evaluate` (no failed case, no protected regression,
        margin above noise, clean pre-merge rail), taken over the combined change. A group
        that fails is discarded whole; the caller splits it and evaluates the parts, so a
        merge into main always follows a passing run on the exact state it lands on. Only
        candidates :meth:`group_eligible` accepts belong here, and only while
        :meth:`supports_group_evaluation` holds.
        """
        if not self.supports_group_evaluation():
            raise ValueError("group evaluation needs no counterfactual hook and no ignition rail")
        digest = sha256("\n".join(candidate.signature for candidate in candidates).encode("utf-8")).hexdigest()
        branch = f"canary-batch-{digest[:16]}"
        context = self._reader_context(reader)
        return self._run_canary(
            tenant_id, branch, _recheck,
            lambda gate: gate._evaluate_group_on_branch(
                tenant_id, candidates, branch, apply_candidates, pre_merge_check, context
            ),
        )

    def _evaluate_group_on_branch(
        self,
        tenant_id: str,
        candidates: Sequence[Candidate],
        branch: str,
        apply_candidates: Callable[[LocalMemoryEngine, str], None],
        pre_merge_check: Callable[[LocalMemoryEngine, str], str | None] | None,
        context: dict[str, Any],
    ) -> GroupGateResult:
        apply_candidates(self.engine, branch)
        passed, failed, protected_regressions, margin = self._check_cases(
            tenant_id, branch, self.group_relevant_cases(candidates), context
        )
        promoted = not protected_regressions and not failed and margin > 0
        if promoted and pre_merge_check is not None:
            rail_violation = pre_merge_check(self.engine, branch)
            if rail_violation:
                failed.append(rail_violation)
                protected_regressions.append(rail_violation)
                promoted = False
        if promoted:
            self._merge(branch, tenant_id)
        else:
            self._discard(branch, tenant_id)
        return GroupGateResult(
            branch=branch,
            candidate_ids=[candidate.id for candidate in candidates],
            promoted=promoted,
            protected_regressions=protected_regressions,
            failed_cases=failed,
            passed_cases=passed,
            margin=margin,
        )

    @staticmethod
    def _fact_unit_signals(candidate: Candidate) -> Mapping[str, Any] | None:
        """Resolve Standing-shaped signals for the fact external-corroboration rail.

        Prefer explicit ``candidate.unit_signals``. Otherwise derive a local-oracle
        mapping from distinct source evidence CIDs (count as independent grounded
        sources). Empty/missing CIDs yield no signals → fail closed.
        """

        explicit = getattr(candidate, "unit_signals", None)
        if explicit is not None:
            return explicit
        distinct = {cid for cid in (candidate.source_evidence_cids or []) if cid}
        if not distinct:
            return None
        n = len(distinct)
        return {
            "reality_class": "grounded",
            "trust_tier": 0,
            "independent_corroboration_count": n,
            "independent_corroboration_weight": min(n, 5) / 5.0,
        }

    def _reset_branch(self, branch: str, tenant_id: str) -> None:
        branches = _gate_branches(self.engine, tenant_id, branch)
        if isinstance(branches, Mapping):
            if branch not in branches:
                return
            if (branches[branch] or {}).get("kind", "canary") != "canary":
                raise ValueError("a canary cannot replace a user branch")
        self._discard(branch, tenant_id)

    def _branch(self, branch: str, tenant_id: str) -> None:
        call_for_tenant(self.engine.branch, tenant_id, branch, frm="main", kind="canary")

    def _merge(self, branch: str, tenant_id: str) -> None:
        call_for_tenant(self.engine.merge, tenant_id, branch, into="main")
        if not isinstance(self.engine, LocalMemoryEngine):
            # A row store (SQLite, Postgres) copies the whole tenant into a canary and keeps the
            # copy after the merge, so every promoted fact used to leave a full copy behind. The
            # in-memory engine drops its thin canary itself (canary_overlay) and, with thin
            # canaries off, keeps the branch exactly as the golden fixtures record.
            self._discard(branch, tenant_id)

    def _discard_quietly(self, branch: str, tenant_id: str) -> None:
        try:
            self._reset_branch(branch, tenant_id)
        except Exception:
            pass  # the original error is the one worth reporting

    def _discard(self, branch: str, tenant_id: str) -> None:
        # Shreds what only the canary's rows held; a failed payload query or shred never keeps the canary
        # (or fails the evaluation): its payloads wait on the pending-shred list, and it is logged.
        discard_branch(self.engine, branch, tenant_id, always_discard=True)
