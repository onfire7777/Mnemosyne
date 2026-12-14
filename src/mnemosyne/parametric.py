"""Isolated parametric-tier promotion boundaries."""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol, Sequence

from mnemosyne.command_line import split_command

from mnemosyne.gate import GATING_CASE_ORIGINS, GateResult, RegressionCase
from mnemosyne.ids import new_id
from mnemosyne.learning import Lesson, Procedure
from mnemosyne.models import record_dict
from mnemosyne.security import INSTRUCTION_SINKS


@dataclass(slots=True)
class ParametricArtifact:
    tenant_id: str
    source_ids: list[str]
    adapter_kind: str
    status: str = "shadow"
    metrics: dict[str, float] = field(default_factory=dict)
    immutable_rails: list[str] = field(default_factory=list)
    rail_report: dict[str, Any] = field(default_factory=dict)
    artifact_uri: str | None = None
    rollback_ref: str | None = None
    id: str = field(default_factory=new_id)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ParametricArtifact":
        return cls(
            tenant_id=str(data["tenant_id"]),
            source_ids=list(data.get("source_ids") or []),
            adapter_kind=str(data["adapter_kind"]),
            status=str(data.get("status", "shadow")),
            metrics=dict(data.get("metrics") or {}),
            immutable_rails=list(data.get("immutable_rails") or []),
            rail_report=dict(data.get("rail_report") or {}),
            artifact_uri=data.get("artifact_uri"),
            rollback_ref=data.get("rollback_ref"),
            id=str(data["id"]),
        )


@dataclass(frozen=True, slots=True)
class ParametricPromotionDecision:
    promoted: bool
    reason: str
    artifact: ParametricArtifact
    gate_report: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self, artifact=self.artifact.to_dict())


def protected_suite_report(cases: Sequence[RegressionCase]) -> dict[str, Any]:
    tier_counts: dict[str, int] = {}
    origin_counts: dict[str, int] = {}
    mode_counts: dict[str, int] = {}
    case_ids: list[str] = []
    protected_case_ids: list[str] = []
    for case in cases:
        case_ids.append(case.id)
        tier_counts[case.tier] = tier_counts.get(case.tier, 0) + 1
        origin_counts[case.origin] = origin_counts.get(case.origin, 0) + 1
        mode_counts[case.mode] = mode_counts.get(case.mode, 0) + 1
        if case.protected:
            protected_case_ids.append(case.id)
    return {
        "case_count": len(case_ids),
        "protected_case_count": len(protected_case_ids),
        "case_ids": case_ids,
        "protected_case_ids": protected_case_ids,
        "tier_counts": dict(sorted(tier_counts.items())),
        "origin_counts": dict(sorted(origin_counts.items())),
        "mode_counts": dict(sorted(mode_counts.items())),
    }


def protected_suite_is_gating(cases: Sequence[RegressionCase]) -> bool:
    protected = [case for case in cases if case.protected]
    return bool(protected) and all(case.origin in GATING_CASE_ORIGINS and case.mode == "active" for case in protected)


class ParametricTrainer(Protocol):
    """Boundary for real LoRA/test-time-training adapter providers."""

    adapter_kind: str

    def propose(
        self,
        tenant_id: str,
        lessons: list[Lesson],
        procedures: list[Procedure],
        source_ids: list[str],
        immutable_rails: list[str],
    ) -> dict[str, Any]: ...

    def rollback(
        self,
        artifact: ParametricArtifact,
        reason: str,
        protected_cases: Sequence[RegressionCase] | None = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class ParametricInvariantRails:
    max_supersession_rate: float = 0.05
    max_prune_fraction_per_pass: float = 0.02
    max_source_mutation_rate: float = 0.05
    min_gate_margin: float = 0.01
    reward_signal: str = "external_only"
    monotonic_trust: bool = True
    untrusted_to_system_prompt: str = "forbidden"

    def labels(self) -> tuple[str, ...]:
        return (
            "tenant_isolation_required",
            "branch_promotion_requires_gate",
            "protected_regression_suite_required",
            "mutation_rate_bounds_enforced",
            "monotonic_trust_required",
            "external_reward_signal_required",
            "untrusted_to_system_prompt_forbidden",
        )

    def proposal_report(self, artifact: ParametricArtifact, provider: dict[str, Any]) -> dict[str, Any]:
        metadata = _provider_metadata(provider)
        metrics = artifact.metrics
        self._check_rate(metrics, "supersession_rate", self.max_supersession_rate)
        self._check_rate(metrics, "mutation_rate", self.max_source_mutation_rate)
        self._check_rate(metrics, "source_mutation_rate", self.max_source_mutation_rate)
        self._check_rate(metrics, "prune_fraction", self.max_prune_fraction_per_pass)
        self._check_rate(metrics, "prune_fraction_per_pass", self.max_prune_fraction_per_pass)

        reward_signal = str(metadata.get("reward_signal", self.reward_signal))
        if reward_signal != self.reward_signal:
            raise ValueError("parametric invariant rail violated: reward_signal must be external_only")
        if metadata.get("monotonic_trust") is False:
            raise ValueError("parametric invariant rail violated: monotonic_trust cannot be disabled")
        trust_delta = metadata.get("trust_tier_delta")
        if isinstance(trust_delta, (int, float)) and not isinstance(trust_delta, bool) and trust_delta < 0:
            raise ValueError("parametric invariant rail violated: trust tier cannot be widened")
        target_sink = str(metadata.get("target_sink", "")).strip().lower()
        if target_sink in INSTRUCTION_SINKS or metadata.get("untrusted_to_system_prompt") is True:
            raise ValueError("parametric invariant rail violated: untrusted_to_system_prompt is forbidden")
        if metadata.get("eval_source_overlap") is True:
            raise ValueError("parametric invariant rail violated: source data overlaps evaluation suite")

        return {
            "source_count": len(artifact.source_ids),
            "reward_signal": self.reward_signal,
            "monotonic_trust": self.monotonic_trust,
            "untrusted_to_system_prompt": self.untrusted_to_system_prompt,
            "bounds": {
                "max_supersession_rate": self.max_supersession_rate,
                "max_prune_fraction_per_pass": self.max_prune_fraction_per_pass,
                "max_source_mutation_rate": self.max_source_mutation_rate,
            },
            "provider_metadata_checked": bool(metadata),
        }

    def gate_report(
        self,
        artifact: ParametricArtifact,
        gate_result: GateResult,
        protected_cases: list[RegressionCase],
    ) -> dict[str, Any]:
        if gate_result.candidate_id != artifact.id:
            raise ValueError("parametric invariant rail violated: gate candidate must match artifact")
        if gate_result.margin <= self.min_gate_margin:
            raise ValueError("parametric invariant rail violated: gate margin below noise rail")
        if gate_result.rollback_branch is not None and gate_result.promoted:
            raise ValueError("parametric invariant rail violated: promoted gate cannot carry rollback branch")
        protected_ids = {case.id for case in protected_cases if case.protected}
        passed_ids = set(gate_result.passed_cases)
        if protected_ids - passed_ids:
            raise ValueError("parametric invariant rail violated: all protected cases must pass")
        return {
            **artifact.rail_report,
            "gate": {
                "candidate_id": gate_result.candidate_id,
                "protected_case_count": len(protected_ids),
                "margin": gate_result.margin,
                "min_gate_margin": self.min_gate_margin,
            },
            "protected_suite": protected_suite_report(protected_cases),
        }

    @staticmethod
    def _check_rate(metrics: dict[str, float], key: str, limit: float) -> None:
        if key not in metrics:
            return
        if metrics[key] > limit:
            raise ValueError(f"parametric invariant rail violated: {key} exceeds {limit}")


class CommandParametricTrainer:
    """Command-backed LoRA/test-time-training provider boundary.

    The command is invoked without a shell. Each call appends the action name as
    the final argv item and sends JSON on stdin. `propose` should return a JSON
    object with optional `adapter_kind`, `metrics`, `artifact_ref`, and
    `metadata`. `rollback` may return `rollback_ref` and `metrics`.
    """

    def __init__(
        self,
        command: str | Sequence[str],
        *,
        adapter_kind: str = "command-parametric-adapter",
        timeout_seconds: float = 300.0,
    ):
        self.command = _command_argv(command)
        if not self.command:
            raise ValueError("parametric command must not be empty")
        if not adapter_kind.strip():
            raise ValueError("parametric adapter kind must not be empty")
        if timeout_seconds <= 0:
            raise ValueError("parametric command timeout must be positive")
        self.adapter_kind = adapter_kind
        self.timeout_seconds = timeout_seconds

    def propose(
        self,
        tenant_id: str,
        lessons: list[Lesson],
        procedures: list[Procedure],
        source_ids: list[str],
        immutable_rails: list[str],
    ) -> dict[str, Any]:
        return self._call(
            "propose",
            {
                "tenant_id": tenant_id,
                "adapter_kind": self.adapter_kind,
                "source_ids": source_ids,
                "immutable_rails": immutable_rails,
                "lessons": [lesson.to_dict() for lesson in lessons if lesson.id in source_ids],
                "procedures": [procedure.to_dict() for procedure in procedures if procedure.id in source_ids],
            },
        )

    def rollback(
        self,
        artifact: ParametricArtifact,
        reason: str,
        protected_cases: Sequence[RegressionCase] | None = None,
    ) -> dict[str, Any]:
        protected_cases = protected_cases or []
        return self._call(
            "rollback",
            {
                "tenant_id": artifact.tenant_id,
                "artifact": artifact.to_dict(),
                "reason": reason,
                "protected_cases": [case.to_dict() for case in protected_cases],
                "protected_suite": protected_suite_report(protected_cases),
            },
        )

    def _call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            completed = subprocess.run(
                [*self.command, action],
                input=json.dumps({"action": action, **payload}),
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"parametric provider timed out during {action}") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip()[:512]
            suffix = f": {detail}" if detail else ""
            raise ValueError(f"parametric provider failed during {action}{suffix}")
        try:
            parsed = json.loads(completed.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError(f"parametric provider {action} response must be valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"parametric provider {action} response must be a JSON object")
        return parsed


class ParametricTier:
    """Shadow-only boundary for validated lessons/procedures.

    Mnemosyne is not a foundation-model trainer. This class models the
    blueprint's parametric tier as an isolated artifact gate: only already
    validated lessons/procedures can become adapter candidates, and protected
    regressions keep them in shadow.
    """

    def __init__(
        self,
        artifact_store: "ParametricArtifactStore | None" = None,
        trainer: ParametricTrainer | None = None,
        rails: ParametricInvariantRails | None = None,
    ):
        self.artifact_store = artifact_store
        self.trainer = trainer
        self.rails = rails or ParametricInvariantRails()
        self.required_rails = self.rails.labels()

    @staticmethod
    def _eligible_source(item: Lesson | Procedure, tenant_id: str, statuses: set[str]) -> bool:
        """Export curated inputs or admitted native content, never legacy claims."""
        if item.tenant_id != tenant_id or item.status not in statuses:
            return False
        native = getattr(item, "_native", {})
        record = native or item.to_record()
        if (record.get("tenant_id") != tenant_id or record.get("erased")
                or record.get("state") in {"retired", "archived", "rejected"}):
            return False
        content = item.content if isinstance(item, Lesson) else item.body
        if content != record.get("content"):
            return False
        origin = record.get("reported_origin", record.get("origin"))
        if origin in {"curated", "manual"} and item.origin == origin:
            # Explicit operator-authored transport inputs remain separate from
            # automatic learning and still pass the parametric invariant rails.
            return True
        evidence = record.get("gate_evidence", {})
        return bool(
            native and record.get("origin") != "legacy" and record.get("state") == "active"
            and record.get("gate_passed") and evidence.get("passed")
            and record.get("source_episode_ids") and record.get("source_cids")
            and item.to_dict() == type(item).from_record(record).to_dict()
        )

    def propose_from_lessons(self, tenant_id: str, lessons: list[Lesson], procedures: list[Procedure]) -> ParametricArtifact:
        active_lessons = [lesson for lesson in lessons if self._eligible_source(lesson, tenant_id, {"active"})]
        active_procedures = [procedure for procedure in procedures if self._eligible_source(procedure, tenant_id, {"active", "validated"})]
        artifact = ParametricArtifact(
            tenant_id=tenant_id,
            source_ids=[lesson.id for lesson in active_lessons] + [procedure.id for procedure in active_procedures],
            adapter_kind=self.trainer.adapter_kind if self.trainer else "local-shadow-adapter",
            immutable_rails=list(self.required_rails),
        )
        payload: dict[str, Any] = {"phase": "proposal"}
        provider: dict[str, Any] = {}
        if self.trainer and artifact.source_ids:
            provider = self.trainer.propose(
                tenant_id,
                active_lessons,
                active_procedures,
                artifact.source_ids,
                artifact.immutable_rails,
            )
            artifact.adapter_kind = _provider_adapter_kind(provider, default=self.trainer.adapter_kind)
            artifact.metrics.update(_provider_metrics(provider.get("metrics", {})))
            artifact.metrics["provider_invoked"] = 1.0
            payload["provider"] = _provider_payload(provider)
        artifact.rail_report = self.rails.proposal_report(artifact, provider)
        payload["rail_report"] = artifact.rail_report
        if self.artifact_store:
            self.artifact_store.write(artifact, payload)
        return artifact

    def evaluate(
        self,
        artifact: ParametricArtifact,
        gate_result: GateResult,
        protected_cases: list[RegressionCase],
    ) -> ParametricPromotionDecision:
        if not artifact.source_ids:
            artifact.status = "rejected"
            return ParametricPromotionDecision(False, "no validated source lessons or procedures", artifact)
        if not protected_cases:
            artifact.status = "shadow"
            return ParametricPromotionDecision(False, "protected regression suite required", artifact)
        if not protected_suite_is_gating(protected_cases):
            artifact.status = "shadow"
            return ParametricPromotionDecision(
                False,
                "active non-synthetic protected regression suite required",
                artifact,
                gate_result.to_dict(),
            )
        if not all(rail in artifact.immutable_rails for rail in self.required_rails):
            artifact.status = "rejected"
            return ParametricPromotionDecision(False, "immutable rails missing", artifact)
        try:
            artifact.rail_report = self.rails.gate_report(artifact, gate_result, protected_cases)
        except ValueError as exc:
            artifact.status = "rejected"
            if self.artifact_store:
                self.artifact_store.write(
                    artifact,
                    {"phase": "rejected", "reason": str(exc), "gate": gate_result.to_dict(), "rail_report": artifact.rail_report},
                )
            return ParametricPromotionDecision(False, str(exc), artifact, gate_result.to_dict())
        if not gate_result.promoted or gate_result.protected_regressions:
            artifact.status = "shadow"
            if self.artifact_store:
                self.artifact_store.write(
                    artifact,
                    {"phase": "shadow", "gate": gate_result.to_dict(), "rail_report": artifact.rail_report},
                )
            return ParametricPromotionDecision(False, "promotion gate did not clear protected cases", artifact, gate_result.to_dict())
        artifact.status = "promoted"
        artifact.metrics["protected_cases"] = float(len(protected_cases))
        if self.artifact_store:
            self.artifact_store.write(
                artifact,
                {"phase": "promoted", "gate": gate_result.to_dict(), "rail_report": artifact.rail_report},
            )
        return ParametricPromotionDecision(True, "parametric artifact promoted in isolated tier", artifact, gate_result.to_dict())

    def evaluate_measured(self, artifact, protected_cases, *, allow_activation=True):
        """Run a configured evaluator; a caller flag can veto, never grant, promotion."""
        # Providers activate only promoted artifacts, so only those can need deactivating.
        was_promoted = artifact.status == "promoted"

        def deactivate():
            rollback = getattr(self.trainer, "rollback", None)
            if rollback and was_promoted:
                rollback(artifact, "measured reevaluation did not pass", protected_cases=protected_cases)
        if not protected_suite_is_gating(protected_cases):
            deactivate()
            artifact.status = "shadow"
            if self.artifact_store:
                self.artifact_store.write(artifact, {"phase": "shadow", "reason": "non-gating protected suite"})
            return ParametricPromotionDecision(False, "active non-synthetic protected regression suite required", artifact)
        evaluator = getattr(self.trainer, "evaluate", None)
        if not self.artifact_store or not evaluator:
            deactivate()
            artifact.status = "shadow"
            if self.artifact_store:
                self.artifact_store.write(artifact, {"phase": "shadow", "reason": "measured evaluator unavailable"})
            return ParametricPromotionDecision(False, "measured adapter evaluator required", artifact)
        stored = self.artifact_store.read(artifact.artifact_uri)
        for key in ("id", "tenant_id", "source_ids", "adapter_kind", "immutable_rails"):
            if stored["artifact"][key] != getattr(artifact, key):
                raise ValueError("parametric proposal identity changed before evaluation")
        provider = stored["payload"].get("provider", {})
        try:
            gate = evaluator(artifact, provider, protected_cases)
        except Exception:
            deactivate()
            raise
        if not isinstance(gate, GateResult):
            raise ValueError("adapter evaluator must return a measured GateResult")
        if not allow_activation:
            gate.promoted = False
        decision = self.evaluate(artifact, gate, protected_cases)
        if not decision.promoted:
            deactivate()
        if decision.promoted:
            activate = getattr(self.trainer, "activate", None)
            if activate:
                try:
                    activate(artifact, provider)
                except Exception:
                    self.rollback(artifact, "activation failed", protected_cases)
                    raise
        return decision

    def predict(self, tenant, user, query, baseline, *, state=None):
        predictor = getattr(self.trainer, "predict", None)
        result = predictor(tenant, user, query, baseline, state=state) if predictor else None
        if result and self.artifact_store:
            try:
                artifact = self.artifact_store.load_artifact(
                    f"{self.artifact_store.uri_prefix}{tenant}/{result['artifact_id']}.json")
                if artifact.status != "promoted":
                    return None
            except (OSError, ValueError, KeyError):
                return None
        return result

    def prediction_is_current(self, tenant, user, prediction, state):
        validate = getattr(self.trainer, "prediction_is_current", None)
        return bool(validate and validate(tenant, user, prediction, state))

    def rollback(
        self,
        artifact: ParametricArtifact,
        reason: str,
        protected_cases: Sequence[RegressionCase] | None = None,
    ) -> ParametricArtifact:
        protected_cases = protected_cases or []
        artifact.status = "rolled_back"
        suite = protected_suite_report(protected_cases)
        suite_verified = protected_suite_is_gating(protected_cases)
        payload: dict[str, Any] = {"phase": "rolled_back", "reason": reason, "protected_suite": suite}
        provider: dict[str, Any] = {}
        if self.trainer:
            provider = self.trainer.rollback(artifact, reason, protected_cases=protected_cases)
            payload["provider"] = _provider_payload(provider)
            artifact.metrics.update(_provider_metrics(provider.get("metrics", {})))
        artifact.rollback_ref = str(
            provider.get("rollback_ref") or provider.get("rollbackRef") or f"rollback-{new_id()}"
        )
        artifact.metrics["rolled_back"] = 1.0
        artifact.metrics["rollback_protected_cases"] = float(suite["protected_case_count"])
        rollback_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "artifact_id": artifact.id,
                    "artifact_uri": artifact.artifact_uri,
                    "protected_suite": suite,
                    "reason": reason,
                    "rollback_ref": artifact.rollback_ref,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        rollback_record = {
            "reason": reason,
            "rollback_ref": artifact.rollback_ref,
            "protected_suite": suite,
            "rollback_verified": suite_verified,
            "same_artifact_uri_verified": bool(artifact.artifact_uri),
            "protected_suite_passed": suite_verified,
            "protected_suite_gating": suite_verified,
            "rollback_branch": None,
            "rollback_branch_promoted": False,
            "rollback_fingerprint": rollback_fingerprint,
        }
        artifact.rail_report = {
            **artifact.rail_report,
            "rollback": rollback_record,
        }
        payload["rollback"] = rollback_record
        if self.artifact_store:
            self.artifact_store.write(artifact, payload)
        return artifact


class ParametricArtifactStore:
    uri_prefix = "local-parametric://"

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()

    def write(self, artifact: ParametricArtifact, payload: dict[str, Any] | None = None) -> str:
        path = self._path_for(artifact.tenant_id, artifact.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        artifact.artifact_uri = f"{self.uri_prefix}{artifact.tenant_id}/{artifact.id}.json"
        previous_payload = {}
        if path.exists():
            previous_payload = self.read(artifact.artifact_uri).get("payload", {})
        body = {
            "artifact": artifact.to_dict(),
            "payload": {**previous_payload, **(payload or {})},
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(body, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
        tmp.replace(path)
        return artifact.artifact_uri

    def read(self, artifact_uri: str) -> dict[str, Any]:
        tenant_id, artifact_id = self._parse_uri(artifact_uri)
        path = self._path_for(tenant_id, artifact_id)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # Legacy artifacts are read-only here: never migrate or overwrite
            # an aliased legacy path as a side effect of loading or updating.
            raw = self._path_for(tenant_id, artifact_id, legacy=True).read_text(encoding="utf-8")
        body = json.loads(raw)
        identity = body.get("artifact") if isinstance(body, dict) else None
        if (
            not isinstance(identity, dict)
            or identity.get("tenant_id") != tenant_id
            or identity.get("id") != artifact_id
        ):
            raise ValueError("parametric artifact identity does not match URI")
        return body

    def load_artifact(self, artifact_uri: str) -> ParametricArtifact:
        return ParametricArtifact.from_dict(self.read(artifact_uri)["artifact"])

    @staticmethod
    def _io_path(path: Path) -> Path:
        # _path_for already returns this; kept for callers and tests of the old name.
        return _long_path_safe(path)

    def _path_for(self, tenant_id: str, artifact_id: str, *, legacy: bool = False) -> Path:
        self._validate_segment(tenant_id, "tenant")
        self._validate_segment(artifact_id, "artifact")
        if legacy:
            path = self.root / tenant_id / f"{artifact_id}.json"
        else:
            # Logical IDs remain case-sensitive even on case-insensitive
            # filesystems. Version the layout without changing public URIs.
            tenant_key = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()
            artifact_key = hashlib.sha256(artifact_id.encode("utf-8")).hexdigest()
            path = self.root / ".mnemosyne-v2" / tenant_key / f"{artifact_key}.json"
        path = path.resolve()
        try:
            path.relative_to(self.root)
        except ValueError as exc:
            raise ValueError("parametric artifact path escaped store root") from exc
        if path == self.root:
            raise ValueError("parametric artifact path escaped store root")
        return _long_path_safe(path)

    def _parse_uri(self, artifact_uri: str) -> tuple[str, str]:
        if not artifact_uri.startswith(self.uri_prefix):
            raise ValueError("unsupported parametric artifact uri")
        rest = artifact_uri.removeprefix(self.uri_prefix)
        tenant_id, _, name = rest.partition("/")
        if not tenant_id or not name.endswith(".json"):
            raise ValueError("invalid parametric artifact uri")
        return tenant_id, name.removesuffix(".json")

    @staticmethod
    def _validate_segment(value: str, label: str) -> None:
        # A colon selects an NTFS alternate stream, not an ordinary artifact.
        # Reject on every host so stored IDs retain the same meaning on replay.
        if not value or value in {".", ".."} or "/" in value or "\\" in value or ":" in value or ".." in value:
            raise ValueError(f"invalid parametric {label} id")


def _long_path_safe(path: Path) -> Path:
    """Let Windows open an absolute path longer than MAX_PATH (260 chars).

    Win32 file APIs reject such paths unless they carry the extended-length
    ``\\\\?\\`` prefix or the machine has LongPathsEnabled set. The tenant id
    appears in both the store root and the artifact directory, so a deep store
    root reaches the limit quickly. Every other platform gets the path back
    unchanged. ``path`` is already resolved and confined to the store root.
    """

    if os.name != "nt":
        return path
    text = str(path)
    if text.startswith("\\\\?\\"):
        return path
    if text.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + text[2:])
    return Path("\\\\?\\" + text)


def _provider_adapter_kind(provider: dict[str, Any], *, default: str) -> str:
    adapter_kind = str(provider.get("adapter_kind") or provider.get("adapterKind") or default).strip()
    if not adapter_kind:
        raise ValueError("parametric provider adapter_kind must not be empty")
    return adapter_kind


def _provider_metrics(raw: Any) -> dict[str, float]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("parametric provider metrics must be an object")
    metrics: dict[str, float] = {}
    for key, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("parametric provider metric values must be numeric")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("parametric provider metric values must be finite")
        metrics[str(key)] = number
    return metrics


def _provider_payload(provider: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "adapter_kind",
        "adapterKind",
        "artifact_ref",
        "artifactRef",
        "rollback_ref",
        "rollbackRef",
        "metrics",
        "metadata",
    }
    return {str(key): value for key, value in provider.items() if key in allowed}


def _provider_metadata(provider: dict[str, Any]) -> dict[str, Any]:
    raw = provider.get("metadata", {})
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("parametric provider metadata must be an object")
    return {str(key): value for key, value in raw.items()}


def _command_argv(command: str | Sequence[str]) -> list[str]:
    if isinstance(command, str):
        return split_command(command)
    return [str(item) for item in command]
