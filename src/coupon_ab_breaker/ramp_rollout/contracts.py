"""M8: Versioned ratio ramp (灰度扩量), group-switch receipts, and cohort attribution.

The package turns the unsafe flow "edit weights -> bucket positions move silently ->
latest ratio applied to all history -> legitimate ramp trips SRM breaker" into a
versioned, receipted, cohort-aware pipeline:

* every ratio round is persisted as an immutable :class:`RatioVersionSnapshot`;
* every ratio-driven arm change for an existing user gets a
  :class:`GroupSwitchReceipt` with an authoritative switch timestamp;
* arm membership is modeled as half-open ``[start_ts, end_ts)`` segments so that
  pre-switch exposures/redemptions stay in the previous arm;
* SRM is checked per enrollment cohort / ratio version instead of applying the
  newest ratio to every historical sample;
* publishing a new ratio version invalidates prior verdict ledgers and the
  ramp reconciliation proves receipts, switches, versions and verdicts agree.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from coupon_ab_breaker.layer_topology.contracts import BucketAllocation
from coupon_ab_breaker.srm_watchdog.contracts import SRMReport


@dataclass(frozen=True)
class RatioVersionSnapshot:
    """Immutable snapshot of one traffic-ratio round (a.k.a. topology version)."""

    layer_id: str
    version: int
    experiment_id: str
    salt: str
    topology_hash: str
    total_buckets: int
    allocations: tuple[BucketAllocation, ...]
    weights: tuple[dict[str, Any], ...] = ()
    ramp_round: int | None = None
    change_kind: str = "RATIO_UPDATE"
    reason: str = "RAMP_PUBLISH"
    effective_ts: int = 0
    published_at: str = ""
    parent_version: int | None = None
    note: str = ""

    def expected_ratios(self, experiment_id: str | None = None) -> dict[str, float]:
        filtered = [
            item
            for item in self.allocations
            if experiment_id is None or item.experiment_id == experiment_id
        ]
        bucket_sum = sum(item.bucket_count for item in filtered)
        if bucket_sum <= 0:
            return {}
        return {item.variant_id: item.bucket_count / bucket_sum for item in filtered}

    def to_row_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "version": self.version,
            "experiment_id": self.experiment_id,
            "ramp_round": self.ramp_round,
            "change_kind": self.change_kind,
            "reason": self.reason,
            "salt": self.salt,
            "topology_hash": self.topology_hash,
            "total_buckets": self.total_buckets,
            "weights": list(self.weights),
            "allocations": [item.to_dict() for item in self.allocations],
            "effective_ts": self.effective_ts,
            "published_at": self.published_at,
            "parent_version": self.parent_version,
            "note": self.note,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "version": self.version,
            "experiment_id": self.experiment_id,
            "ramp_round": self.ramp_round,
            "change_kind": self.change_kind,
            "reason": self.reason,
            "salt": self.salt,
            "topology_hash": self.topology_hash,
            "total_buckets": self.total_buckets,
            "allocations": [item.to_dict() for item in self.allocations],
            "weights": list(self.weights),
            "expected_ratios": self.expected_ratios(),
            "effective_ts": self.effective_ts,
            "published_at": self.published_at,
            "parent_version": self.parent_version,
            "note": self.note,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> RatioVersionSnapshot:
        return cls(
            layer_id=str(row["layer_id"]),
            version=int(row["version"]),
            experiment_id=str(row["experiment_id"]),
            salt=str(row["salt"]),
            topology_hash=str(row["topology_hash"]),
            total_buckets=int(row["total_buckets"]),
            allocations=tuple(
                BucketAllocation.from_dict(item) for item in row["allocations"]
            ),
            weights=tuple(row.get("weights", [])),
            ramp_round=(
                int(row["ramp_round"]) if row.get("ramp_round") is not None else None
            ),
            change_kind=str(row.get("change_kind", "RATIO_UPDATE")),
            reason=str(row.get("reason", "RAMP_PUBLISH")),
            effective_ts=int(row.get("effective_ts", 0)),
            published_at=str(row.get("published_at", "")),
            parent_version=(
                int(row["parent_version"]) if row.get("parent_version") is not None else None
            ),
            note=str(row.get("note", "")),
        )


@dataclass(frozen=True)
class CohortEnrollment:
    """User enrollment record pinning the ratio version active at first assignment."""

    cohort_id: str
    layer_id: str
    experiment_id: str
    user_id: str
    enrolled_at: int
    enrollment_ratio_version: int
    enrollment_variant: str
    bucket_id: int
    first_request_id: str
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "user_id": self.user_id,
            "enrolled_at": self.enrolled_at,
            "enrollment_ratio_version": self.enrollment_ratio_version,
            "enrollment_variant": self.enrollment_variant,
            "bucket_id": self.bucket_id,
            "first_request_id": self.first_request_id,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class GroupSwitchReceipt:
    """Auditable receipt for one ratio-driven arm migration of an existing user."""

    switch_id: str
    receipt_id: str
    request_id: str
    layer_id: str
    experiment_id: str
    user_id: str
    from_variant: str
    to_variant: str
    from_ratio_version: int
    to_ratio_version: int
    bucket_id: int
    switch_ts: int
    switch_at: str
    served_variant: str
    breaker_state: str
    breaker_version: int
    forced_control_fallback: bool
    reason_code: str
    ratio_effective_ts: int | None = None
    matched_rule_id: str | None = None
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "switch_id": self.switch_id,
            "receipt_id": self.receipt_id,
            "request_id": self.request_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "user_id": self.user_id,
            "from_variant": self.from_variant,
            "to_variant": self.to_variant,
            "from_ratio_version": self.from_ratio_version,
            "to_ratio_version": self.to_ratio_version,
            "bucket_id": self.bucket_id,
            "switch_ts": self.switch_ts,
            "switch_at": self.switch_at,
            "ratio_effective_ts": self.ratio_effective_ts,
            "served_variant": self.served_variant,
            "breaker_state": self.breaker_state,
            "breaker_version": self.breaker_version,
            "forced_control_fallback": self.forced_control_fallback,
            "matched_rule_id": self.matched_rule_id,
            "reason_code": self.reason_code,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ArmSegment:
    """Half-open arm membership interval ``[start_ts, end_ts)`` for one user."""

    segment_id: str
    layer_id: str
    experiment_id: str
    user_id: str
    variant_id: str
    ratio_version: int
    start_ts: int
    end_ts: int | None = None
    source_switch_id: str | None = None
    created_at: str = ""

    def contains(self, ts: int) -> bool:
        return self.start_ts <= ts and (self.end_ts is None or ts < self.end_ts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "user_id": self.user_id,
            "variant_id": self.variant_id,
            "ratio_version": self.ratio_version,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "source_switch_id": self.source_switch_id,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class CohortAssignmentOutcome:
    """Result of a cohort-aware assignment: routing receipt plus cohort/switch side effects."""

    receipt: Any  # AssignmentReceipt
    cohort: CohortEnrollment
    switch: GroupSwitchReceipt | None
    arm_state: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt": self.receipt.to_dict(),
            "cohort": self.cohort.to_dict(),
            "switch": self.switch.to_dict() if self.switch is not None else None,
            "arm_state": dict(self.arm_state),
        }


@dataclass(frozen=True)
class CohortSRMReport:
    """Stratified SRM report checked against each cohort/version's own ratio."""

    layer_id: str
    experiment_id: str
    mode: str  # ENROLLMENT_COHORT | EVENT_VERSION_STRATA
    sample_unit: str  # users | events
    total_samples: int
    cohort_count: int
    switch_count: int
    chi_square_stat: float
    degrees_of_freedom: int
    p_value: float
    alpha: float
    srm_detected: bool
    status_code: str
    strata: tuple[SRMReport, ...]
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "mode": self.mode,
            "sample_unit": self.sample_unit,
            "total_samples": self.total_samples,
            "cohort_count": self.cohort_count,
            "switch_count": self.switch_count,
            "chi_square_stat": self.chi_square_stat,
            "degrees_of_freedom": self.degrees_of_freedom,
            "p_value": self.p_value,
            "alpha": self.alpha,
            "srm_detected": self.srm_detected,
            "status_code": self.status_code,
            "strata": [item.to_dict() for item in self.strata],
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class RampReconciliationReport:
    """Cross-check of ratio versions, receipts, switch receipts, segments, and verdicts."""

    layer_id: str
    experiment_id: str
    ratio_version_count: int
    current_version: int
    current_hash: str
    receipts_total: int
    receipts_known_version: int
    receipts_unknown_version: int
    cohort_count: int
    switch_count: int
    orphan_switch_count: int
    segment_chain_ok: bool
    missing_switch_for_boundary_move: int
    valid_verdict_count: int
    superseded_verdict_count: int
    reconciliation_ok: bool
    findings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "ratio_version_count": self.ratio_version_count,
            "current_version": self.current_version,
            "current_hash": self.current_hash,
            "receipts_total": self.receipts_total,
            "receipts_known_version": self.receipts_known_version,
            "receipts_unknown_version": self.receipts_unknown_version,
            "cohort_count": self.cohort_count,
            "switch_count": self.switch_count,
            "orphan_switch_count": self.orphan_switch_count,
            "segment_chain_ok": self.segment_chain_ok,
            "missing_switch_for_boundary_move": self.missing_switch_for_boundary_move,
            "valid_verdict_count": self.valid_verdict_count,
            "superseded_verdict_count": self.superseded_verdict_count,
            "reconciliation_ok": self.reconciliation_ok,
            "findings": list(self.findings),
        }


@dataclass(frozen=True)
class RampPublishOutcome:
    """Result of publishing one ramp ratio version."""

    snapshot: RatioVersionSnapshot
    layer: dict[str, Any]
    superseded_verdicts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ratio_version": self.snapshot.to_dict(),
            "layer": self.layer,
            "superseded_verdicts": self.superseded_verdicts,
        }


@dataclass(frozen=True)
class EventAttributionItem:
    """One event projected onto the arm segment active at its timestamp."""

    event_id: str
    user_id: str
    event_ts: int
    stamped_variant: str
    attributed_variant: str
    ratio_version: int | None
    status_code: str
    reattributed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "user_id": self.user_id,
            "event_ts": self.event_ts,
            "stamped_variant": self.stamped_variant,
            "attributed_variant": self.attributed_variant,
            "ratio_version": self.ratio_version,
            "status_code": self.status_code,
            "reattributed": self.reattributed,
        }
