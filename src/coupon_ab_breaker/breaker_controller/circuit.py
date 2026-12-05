"""Circuit breaker transition rules for SRM imbalance and metric degradation."""

from __future__ import annotations

from coupon_ab_breaker.breaker_controller.contracts import (
    BreakerEvaluationInput,
    BreakerSnapshot,
    VALID_BREAKER_STATES,
)

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "CLOSED": {"CLOSED", "OPEN"},
    "OPEN": {"OPEN", "HALF_OPEN"},
    "HALF_OPEN": {"OPEN", "CLOSED", "HALF_OPEN"},
}


def validate_state_transition(current_state: str, target_state: str) -> None:
    """Verify circuit state transition adheres to CLOSED <-> OPEN -> HALF_OPEN rules."""
    if current_state not in VALID_BREAKER_STATES:
        raise ValueError(f"invalid current breaker state: {current_state}")
    if target_state not in VALID_BREAKER_STATES:
        raise ValueError(f"invalid target breaker state: {target_state}")
    if target_state not in ALLOWED_TRANSITIONS[current_state]:
        raise ValueError(
            f"illegal breaker state transition: {current_state} -> {target_state}"
        )


def decide_breaker_action(
    current: BreakerSnapshot,
    signal: BreakerEvaluationInput,
) -> tuple[str, str, str, float | None, float | None]:
    """Evaluate SRM and CUPED/IPS signals to determine target breaker state and reason.

    Returns (target_state, reason_code, reason_detail, srm_p_value, uplift_delta).
    """
    srm = signal.srm_report
    cuped = signal.cuped_report
    srm_p = srm.p_value if srm is not None else None
    uplift_delta: float | None = None
    if cuped is not None:
        uplift_delta = (
            cuped.relative_uplift if cuped.relative_uplift is not None else cuped.cuped_uplift
        )

    if srm is not None and srm.srm_detected:
        detail = (
            f"SRM breach detected (status={srm.status_code}, "
            f"chi2={srm.chi_square_stat}, p={srm.p_value} < alpha={srm.alpha})"
        )
        return "OPEN", "SRM_BREACH_TRIP", detail, srm_p, uplift_delta

    drop_limit = abs(signal.max_redemption_drop_relative)
    if cuped is not None and cuped.cuped_status != "EMPTY_VARIANT_GROUP":
        if cuped.relative_uplift is not None and cuped.relative_uplift < -drop_limit:
            detail = (
                f"CUPED relative uplift regressed ({cuped.relative_uplift:.4f} < "
                f"-{drop_limit:.4f}, p={cuped.p_value:.6f})"
            )
            return "OPEN", "REDEMPTION_DEGRADATION_TRIP", detail, srm_p, cuped.relative_uplift

        ips = cuped.ips_report
        if ips.status_code == "IPS_OK" and ips.control_ips_rate > 1e-9:
            ips_rel = ips.ips_uplift / ips.control_ips_rate
            if ips_rel < -drop_limit:
                detail = (
                    f"IPS position-debiased uplift regressed ({ips_rel:.4f} < -{drop_limit:.4f}, "
                    f"naive_uplift={ips.naive_uplift:.4f}, ips_uplift={ips.ips_uplift:.4f})"
                )
                return "OPEN", "IPS_DEGRADATION_TRIP", detail, srm_p, round(ips_rel, 8)

    if current.state == "OPEN":
        return (
            "OPEN",
            current.reason_code,
            "breaker remains OPEN pending explicit HALF_OPEN probe",
            srm_p,
            uplift_delta,
        )

    if current.state == "HALF_OPEN":
        return (
            "CLOSED",
            "HALF_OPEN_PROBE_PASSED",
            "guardrail checks healthy in HALF_OPEN probe; circuit restored to CLOSED",
            srm_p,
            uplift_delta,
        )

    return (
        "CLOSED",
        "HEALTHY",
        "SRM and redemption guardrails within policy limits",
        srm_p,
        uplift_delta,
    )
