"""Pure reconciliation and verdict synthesis engine for dining coupon experiments."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from coupon_ab_breaker.breaker_controller.contracts import BreakerSnapshot
from coupon_ab_breaker.cuped_estimator.contracts import CupedEstimateReport
from coupon_ab_breaker.exp_verdict.contracts import (
    ExperimentVerdict,
    ReconciliationAudit,
)
from coupon_ab_breaker.layer_topology.contracts import LayerDefinition
from coupon_ab_breaker.srm_watchdog.contracts import SRMReport


def reconcile_layer_state(
    *,
    layer: LayerDefinition,
    experiment_id: str,
    breaker: BreakerSnapshot,
    receipts: Iterable[dict[str, Any]],
    ramp_audit: Any | None = None,
) -> ReconciliationAudit:
    """Audit bucket conservation, version alignment, OPEN-breaker fallback, and ramp chains."""
    findings: list[str] = []
    ramp_findings: tuple[str, ...] = ()
    ramp_ok = True
    ramp_switch_count = 0
    if ramp_audit is not None:
        ramp_ok = bool(getattr(ramp_audit, "reconciliation_ok", True))
        ramp_switch_count = int(getattr(ramp_audit, "switch_count", 0))
        ramp_findings = tuple(getattr(ramp_audit, "findings", ()))
        if not ramp_ok:
            findings.extend(f"ramp reconciliation: {item}" for item in ramp_findings[:5])

    bucket_total = sum(alloc.bucket_count for alloc in layer.allocations)
    sorted_allocs = sorted(layer.allocations, key=lambda a: (a.start_bucket, a.end_bucket))

    contiguous = True
    cursor = 0
    for alloc in sorted_allocs:
        if alloc.start_bucket != cursor or alloc.end_bucket - alloc.start_bucket != alloc.bucket_count:
            contiguous = False
            findings.append(
                f"bucket interval discontinuity on {alloc.variant_id}: "
                f"[{alloc.start_bucket}, {alloc.end_bucket})"
            )
        cursor = alloc.end_bucket

    bucket_conservation_ok = (bucket_total == layer.total_buckets) and contiguous
    if not bucket_conservation_ok:
        findings.append(
            f"bucket conservation mismatch: assigned={bucket_total}, expected={layer.total_buckets}"
        )

    receipt_list = list(receipts)
    latest_count = 0
    stale_count = 0
    open_violations = 0

    for rcpt in receipt_list:
        rcpt_topo_v = int(rcpt.get("topology_version", 0))
        rcpt_topo_h = str(rcpt.get("topology_hash", ""))
        rcpt_brk_v = int(rcpt.get("breaker_version", 0))
        rcpt_brk_s = str(rcpt.get("breaker_state", "CLOSED"))
        rcpt_var = str(rcpt.get("variant_id", ""))
        rcpt_fallback = bool(rcpt.get("forced_control_fallback", False))

        if rcpt_topo_v == layer.version and rcpt_topo_h == layer.topology_hash:
            latest_count += 1
        else:
            stale_count += 1

        if breaker.state == "OPEN" and rcpt_brk_v >= breaker.version:
            if rcpt_var != breaker.fallback_variant or not rcpt_fallback:
                open_violations += 1
                findings.append(
                    f"breaker propagation violation on receipt {rcpt.get('receipt_id')}: "
                    f"expected fallback={breaker.fallback_variant}, got variant={rcpt_var}"
                )
        elif rcpt_brk_s == "OPEN" and rcpt_var != breaker.fallback_variant:
            open_violations += 1
            findings.append(
                f"historical OPEN receipt {rcpt.get('receipt_id')} routed to {rcpt_var}"
            )

    breaker_propagation_ok = open_violations == 0
    reconciliation_ok = (
        bucket_conservation_ok and breaker_propagation_ok and ramp_ok
    )

    return ReconciliationAudit(
        layer_id=layer.layer_id,
        experiment_id=experiment_id,
        bucket_total=bucket_total,
        expected_bucket_total=layer.total_buckets,
        bucket_conservation_ok=bucket_conservation_ok,
        receipt_count=len(receipt_list),
        latest_version_receipt_count=latest_count,
        stale_version_receipt_count=stale_count,
        open_breaker_violations=open_violations,
        breaker_propagation_ok=breaker_propagation_ok,
        reconciliation_ok=reconciliation_ok,
        findings=tuple(findings),
        ramp_switch_count=ramp_switch_count,
        ramp_reconciliation_ok=ramp_ok,
        ramp_findings=ramp_findings,
    )


def synthesize_verdict(
    *,
    layer: LayerDefinition,
    experiment_id: str,
    breaker: BreakerSnapshot,
    srm_report: SRMReport,
    cuped_report: CupedEstimateReport,
    reconciliation: ReconciliationAudit,
    ramp_audit: Any | None = None,
) -> ExperimentVerdict:
    """Combine SRM, CUPED/IPS, breaker state, and reconciliation into an auditable verdict."""
    if not reconciliation.reconciliation_ok:
        decision = "AUDIT_RECONCILIATION_FAILED"
        summary = (
            f"Layer {layer.layer_id} failed cross-module reconciliation: "
            + "; ".join(reconciliation.findings[:3])
        )
    elif breaker.state == "OPEN" or srm_report.srm_detected:
        decision = "CIRCUIT_TRIPPED_FALLBACK"
        summary = (
            f"Traffic routed back to {breaker.fallback_variant} due to {breaker.reason_code} "
            f"(SRM={srm_report.status_code}, p={srm_report.p_value:.6g})"
        )
    elif srm_report.status_code in {"EMPTY_TRAFFIC", "INSUFFICIENT_SAMPLE"} or (
        cuped_report.cuped_status == "EMPTY_VARIANT_GROUP"
    ):
        decision = "DEGRADED_EMPTY_STATE"
        summary = (
            f"Degraded evaluation with insufficient traffic "
            f"(srm={srm_report.status_code}, cuped={cuped_report.cuped_status})"
        )
    elif cuped_report.cuped_uplift > 0.0 and cuped_report.ips_report.ips_uplift >= 0.0:
        decision = "RELEASE_APPROVED"
        summary = (
            f"Healthy orthogonal split with positive CUPED uplift={cuped_report.cuped_uplift:.4f} "
            f"and IPS uplift={cuped_report.ips_report.ips_uplift:.4f}"
        )
    else:
        decision = "HOLD_FOR_REVIEW"
        summary = (
            f"No SRM breach, but uplift inconclusive or negative "
            f"(cuped={cuped_report.cuped_uplift:.4f}, ips={cuped_report.ips_report.ips_uplift:.4f})"
        )

    verdict_seed = (
        f"{layer.layer_id}|{experiment_id}|{layer.version}|{layer.topology_hash}|"
        f"{breaker.version}|{breaker.state}|{decision}"
    )
    verdict_id = "vrd_" + hashlib.sha256(verdict_seed.encode("utf-8")).hexdigest()[:16]

    checksum_payload = {
        "verdict_id": verdict_id,
        "layer_id": layer.layer_id,
        "experiment_id": experiment_id,
        "topology_version": layer.version,
        "topology_hash": layer.topology_hash,
        "breaker_version": breaker.version,
        "breaker_state": breaker.state,
        "decision": decision,
        "srm_status": srm_report.status_code,
        "cuped_uplift": cuped_report.cuped_uplift,
        "ips_uplift": cuped_report.ips_report.ips_uplift,
        "reconciliation_ok": reconciliation.reconciliation_ok,
        "ramp_reconciliation_ok": (
            bool(getattr(ramp_audit, "reconciliation_ok", True)) if ramp_audit is not None else True
        ),
        "ratio_version_count": (
            int(getattr(ramp_audit, "ratio_version_count", 1)) if ramp_audit is not None else 1
        ),
    }
    audit_checksum = hashlib.sha256(
        json.dumps(checksum_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]

    return ExperimentVerdict(
        verdict_id=verdict_id,
        layer_id=layer.layer_id,
        experiment_id=experiment_id,
        topology_version=layer.version,
        topology_hash=layer.topology_hash,
        breaker_version=breaker.version,
        breaker_state=breaker.state,
        fallback_variant=breaker.fallback_variant,
        decision=decision,
        srm_status=srm_report.status_code,
        srm_p_value=srm_report.p_value,
        cuped_status=cuped_report.cuped_status,
        cuped_uplift=cuped_report.cuped_uplift,
        ips_uplift=cuped_report.ips_report.ips_uplift,
        position_bias_delta=cuped_report.ips_report.position_bias_delta,
        reconciliation_ok=reconciliation.reconciliation_ok,
        reconciliation=reconciliation,
        audit_checksum=audit_checksum,
        summary=summary,
        ramp_reconciliation=(
            ramp_audit.to_dict() if ramp_audit is not None and hasattr(ramp_audit, "to_dict") else None
        ),
    )
