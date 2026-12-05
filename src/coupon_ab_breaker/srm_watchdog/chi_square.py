"""Pure-stdlib chi-square SRM goodness-of-fit engine with zero-division guards."""

from __future__ import annotations

import math
from typing import Iterable

from coupon_ab_breaker.srm_watchdog.contracts import (
    ArmTrafficObservation,
    BucketConversionHealth,
    SRMReport,
)


def _gamma_series_lower(a: float, x: float, eps: float = 1e-14, max_iter: int = 400) -> float:
    """Regularized lower incomplete gamma P(a, x) via power series for x < a + 1."""
    if x <= 0.0:
        return 0.0
    gln = math.lgamma(a)
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(max_iter):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) <= abs(total) * eps:
            break
    log_val = -x + a * math.log(x) - gln
    if log_val < -740.0:
        return 0.0
    return min(1.0, max(0.0, total * math.exp(log_val)))


def _gamma_cf_upper(a: float, x: float, eps: float = 1e-14, max_iter: int = 400) -> float:
    """Regularized upper incomplete gamma Q(a, x) via Lentz continued fraction for x >= a + 1."""
    gln = math.lgamma(a)
    fpmin = 1e-300
    b = x + 1.0 - a
    c = 1.0 / fpmin
    d = 1.0 / b if abs(b) > fpmin else 1.0 / fpmin
    h = d
    for i in range(1, max_iter + 1):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < fpmin:
            d = fpmin
        c = b + an / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= eps:
            break
    log_val = -x + a * math.log(x) - gln
    if log_val < -740.0:
        return 0.0
    return min(1.0, max(0.0, math.exp(log_val) * h))


def chi2_survival_function(chi2_stat: float, df: int) -> float:
    """Compute exact upper-tail p-value P(Chi2_df >= chi2_stat) using stdlib math."""
    if df <= 0:
        return 1.0
    if not math.isfinite(chi2_stat) or chi2_stat <= 0.0:
        return 1.0
    a = 0.5 * df
    x = 0.5 * chi2_stat
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _gamma_series_lower(a, x)))
    return max(0.0, min(1.0, _gamma_cf_upper(a, x)))


def safe_redemption_rate(exposures: int, redemptions: int) -> tuple[float | None, str]:
    """Safely compute conversion rate without 0/0 crashes or silent NaN (TRAP-43)."""
    if exposures < 0 or redemptions < 0:
        return None, "INVALID_NEGATIVE_COUNT"
    if exposures == 0:
        if redemptions > 0:
            return None, "REDEMPTION_WITHOUT_EXPOSURE"
        return None, "EMPTY_EXPOSURE_BUCKET"
    if redemptions == 0:
        return 0.0, "ZERO_CONVERSION"
    if redemptions > exposures:
        return 1.0, "OVER_REDEEMED_CLAMPED"
    return round(redemptions / exposures, 8), "OK"


def evaluate_srm_goodness_of_fit(
    *,
    layer_id: str,
    experiment_id: str,
    observations: Iterable[ArmTrafficObservation],
    alpha: float = 0.001,
    min_sample: int = 100,
) -> SRMReport:
    """Run Pearson chi-square SRM test with explicit empty-state codes (TRAP-43)."""
    obs_list = list(observations)
    if not obs_list:
        return SRMReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            total_exposures=0,
            total_redemptions=0,
            chi_square_stat=0.0,
            degrees_of_freedom=0,
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            status_code="EMPTY_ARM_SPEC",
            arm_details=(),
        )

    total_exposures = sum(max(0, item.observed_exposures) for item in obs_list)
    total_redemptions = sum(max(0, item.observed_redemptions) for item in obs_list)
    ratio_sum = sum(max(0.0, item.expected_ratio) for item in obs_list)

    if ratio_sum <= 0.0:
        return SRMReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            total_exposures=total_exposures,
            total_redemptions=total_redemptions,
            chi_square_stat=0.0,
            degrees_of_freedom=0,
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            status_code="ZERO_EXPECTED_RATIO_SUM",
            arm_details=(),
        )

    if total_exposures == 0:
        empty_arms = tuple(
            BucketConversionHealth(
                variant_id=item.variant_id,
                expected_ratio=round(max(0.0, item.expected_ratio) / ratio_sum, 8),
                observed_exposures=0,
                expected_exposures=0.0,
                observed_share=0.0,
                observed_redemptions=max(0, item.observed_redemptions),
                redemption_rate=None,
                pearson_residual=0.0,
                status_code="EMPTY_EXPOSURE_BUCKET",
            )
            for item in obs_list
        )
        return SRMReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            total_exposures=0,
            total_redemptions=total_redemptions,
            chi_square_stat=0.0,
            degrees_of_freedom=max(0, len(obs_list) - 1),
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            status_code="EMPTY_TRAFFIC",
            arm_details=empty_arms,
        )

    chi2 = 0.0
    unexpected_zero_quota = False
    active_arms = 0
    arm_details: list[BucketConversionHealth] = []

    for item in obs_list:
        norm_ratio = max(0.0, item.expected_ratio) / ratio_sum
        expected = total_exposures * norm_ratio
        observed = max(0, item.observed_exposures)
        share = observed / total_exposures
        rate, rate_status = safe_redemption_rate(observed, item.observed_redemptions)

        if expected <= 0.0:
            if observed > 0:
                unexpected_zero_quota = True
                residual = float("inf")
                arm_status = "UNEXPECTED_TRAFFIC_IN_ZERO_QUOTA"
            else:
                residual = 0.0
                arm_status = "ZERO_EXPECTED_BUCKET"
        else:
            active_arms += 1
            diff = observed - expected
            chi2 += (diff * diff) / expected
            residual = round(diff / math.sqrt(expected), 6)
            arm_status = rate_status

        arm_details.append(
            BucketConversionHealth(
                variant_id=item.variant_id,
                expected_ratio=round(norm_ratio, 8),
                observed_exposures=observed,
                expected_exposures=round(expected, 4),
                observed_share=round(share, 8),
                observed_redemptions=max(0, item.observed_redemptions),
                redemption_rate=rate,
                pearson_residual=999999.0 if math.isinf(residual) else residual,
                status_code=arm_status,
            )
        )

    df = max(0, active_arms - 1)
    if unexpected_zero_quota:
        return SRMReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            total_exposures=total_exposures,
            total_redemptions=total_redemptions,
            chi_square_stat=round(chi2, 6),
            degrees_of_freedom=df,
            p_value=0.0,
            alpha=alpha,
            srm_detected=True,
            status_code="SRM_ZERO_QUOTA_LEAK",
            arm_details=tuple(arm_details),
        )

    if active_arms < 2:
        return SRMReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            total_exposures=total_exposures,
            total_redemptions=total_redemptions,
            chi_square_stat=0.0,
            degrees_of_freedom=0,
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            status_code="SINGLE_ACTIVE_ARM",
            arm_details=tuple(arm_details),
        )

    p_value = chi2_survival_function(chi2, df)
    if total_exposures < min_sample:
        return SRMReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            total_exposures=total_exposures,
            total_redemptions=total_redemptions,
            chi_square_stat=round(chi2, 6),
            degrees_of_freedom=df,
            p_value=round(p_value, 10),
            alpha=alpha,
            srm_detected=False,
            status_code="INSUFFICIENT_SAMPLE",
            arm_details=tuple(arm_details),
        )

    detected = p_value < alpha
    if detected:
        status_code = "SRM_DETECTED"
    elif total_redemptions == 0:
        status_code = "SRM_OK_ZERO_CONVERSION"
    else:
        status_code = "SRM_OK"

    return SRMReport(
        layer_id=layer_id,
        experiment_id=experiment_id,
        total_exposures=total_exposures,
        total_redemptions=total_redemptions,
        chi_square_stat=round(chi2, 6),
        degrees_of_freedom=df,
        p_value=round(p_value, 10),
        alpha=alpha,
        srm_detected=detected,
        status_code=status_code,
        arm_details=tuple(arm_details),
    )
