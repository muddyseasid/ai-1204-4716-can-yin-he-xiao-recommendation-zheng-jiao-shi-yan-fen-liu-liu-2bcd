"""Contracts for cross-module reconciliation and auditable verdict ledgers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ReconciliationAudit:
    """Cross-module consistency checks across topology, routing receipts, and breaker state."""

    layer_id: str
    experiment_id: str
    bucket_total: int
    expected_bucket_total: int
    bucket_conservation_ok: bool
    receipt_count: int
    latest_version_receipt_count: int
    stale_version_receipt_count: int
    open_breaker_violations: int
    breaker_propagation_ok: bool
    reconciliation_ok: bool
    findings: tuple[str, ...]
    ramp_switch_count: int = 0
    ramp_reconciliation_ok: bool = True
    ramp_findings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "bucket_total": self.bucket_total,
            "expected_bucket_total": self.expected_bucket_total,
            "bucket_conservation_ok": self.bucket_conservation_ok,
            "receipt_count": self.receipt_count,
            "latest_version_receipt_count": self.latest_version_receipt_count,
            "stale_version_receipt_count": self.stale_version_receipt_count,
            "open_breaker_violations": self.open_breaker_violations,
            "breaker_propagation_ok": self.breaker_propagation_ok,
            "reconciliation_ok": self.reconciliation_ok,
            "findings": list(self.findings),
            "ramp_switch_count": self.ramp_switch_count,
            "ramp_reconciliation_ok": self.ramp_reconciliation_ok,
            "ramp_findings": list(self.ramp_findings),
        }


@dataclass(frozen=True)
class ExperimentVerdict:
    """Final auditable release or circuit-breaker fallback verdict record."""

    verdict_id: str
    layer_id: str
    experiment_id: str
    topology_version: int
    topology_hash: str
    breaker_version: int
    breaker_state: str
    fallback_variant: str
    decision: str
    srm_status: str
    srm_p_value: float
    cuped_status: str
    cuped_uplift: float
    ips_uplift: float
    position_bias_delta: float
    reconciliation_ok: bool
    reconciliation: ReconciliationAudit
    audit_checksum: str
    summary: str
    ramp_reconciliation: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict_id": self.verdict_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "topology_version": self.topology_version,
            "topology_hash": self.topology_hash,
            "breaker_version": self.breaker_version,
            "breaker_state": self.breaker_state,
            "fallback_variant": self.fallback_variant,
            "decision": self.decision,
            "srm_status": self.srm_status,
            "srm_p_value": self.srm_p_value,
            "cuped_status": self.cuped_status,
            "cuped_uplift": self.cuped_uplift,
            "ips_uplift": self.ips_uplift,
            "position_bias_delta": self.position_bias_delta,
            "reconciliation_ok": self.reconciliation_ok,
            "reconciliation": self.reconciliation.to_dict(),
            "audit_checksum": self.audit_checksum,
            "summary": self.summary,
            "ramp_reconciliation": self.ramp_reconciliation,
        }
