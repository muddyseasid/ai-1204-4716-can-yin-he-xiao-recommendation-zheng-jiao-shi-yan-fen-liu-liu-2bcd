"""Stratified SRM combination for versioned ratio history (TRAP-55).

A legal ramp changes the expected split between ratio rounds. Applying the newest
ratio to every historical sample produces a bogus SRM breach and false breaker
trips. Instead each stratum (one ratio version / one enrollment cohort) is tested
against its own expected ratios; the per-stratum Pearson statistics and degrees of
freedom are summed into one stratified chi-square statistic.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from coupon_ab_breaker.srm_watchdog.chi_square import chi2_survival_function
from coupon_ab_breaker.srm_watchdog.contracts import SRMReport


def combine_stratified_reports(
    *,
    layer_id: str,
    experiment_id: str,
    reports: Sequence[SRMReport],
    alpha: float,
    min_sample: int,
    ok_status: str = "STRATIFIED_SRM_OK",
    detected_status: str = "STRATIFIED_SRM_DETECTED",
    zero_conversion_status: str = "STRATIFIED_SRM_OK_ZERO_CONVERSION",
) -> SRMReport:
    """Combine per-version/per-cohort SRM reports into one verdict-ready report."""
    report_list = list(reports)
    if not report_list:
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
            status_code="EMPTY_STRATA",
            arm_details=(),
        )

    total_exposures = sum(r.total_exposures for r in report_list)
    total_redemptions = sum(r.total_redemptions for r in report_list)
    chi2_stat = round(sum(r.chi_square_stat for r in report_list), 6)
    df = sum(r.degrees_of_freedom for r in report_list)
    arm_details = tuple(detail for r in report_list for detail in r.arm_details)

    if any(r.status_code == "SRM_ZERO_QUOTA_LEAK" for r in report_list):
        return SRMReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            total_exposures=total_exposures,
            total_redemptions=total_redemptions,
            chi_square_stat=chi2_stat,
            degrees_of_freedom=df,
            p_value=0.0,
            alpha=alpha,
            srm_detected=True,
            status_code="SRM_ZERO_QUOTA_LEAK",
            arm_details=arm_details,
        )

    if total_exposures == 0:
        return SRMReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            total_exposures=0,
            total_redemptions=0,
            chi_square_stat=0.0,
            degrees_of_freedom=df,
            p_value=1.0,
            alpha=alpha,
            srm_detected=False,
            status_code="EMPTY_TRAFFIC",
            arm_details=arm_details,
        )

    p_value = chi2_survival_function(chi2_stat, df) if df > 0 else 1.0
    p_value = round(max(0.0, min(1.0, p_value)), 10)

    if total_exposures < min_sample:
        return SRMReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            total_exposures=total_exposures,
            total_redemptions=total_redemptions,
            chi_square_stat=chi2_stat,
            degrees_of_freedom=df,
            p_value=p_value,
            alpha=alpha,
            srm_detected=False,
            status_code="INSUFFICIENT_SAMPLE",
            arm_details=arm_details,
        )

    detected = p_value < alpha
    if detected:
        status_code = detected_status
    elif total_redemptions == 0:
        status_code = zero_conversion_status
    else:
        status_code = ok_status

    return SRMReport(
        layer_id=layer_id,
        experiment_id=experiment_id,
        total_exposures=total_exposures,
        total_redemptions=total_redemptions,
        chi_square_stat=chi2_stat,
        degrees_of_freedom=df,
        p_value=p_value,
        alpha=alpha,
        srm_detected=detected,
        status_code=status_code,
        arm_details=arm_details,
    )


def stratified_chi_square_from_counts(
    strata_counts: dict[int, dict[str, tuple[int, int]]],
    ratio_versions: dict[int, dict[str, float]],
    *,
    alpha: float,
    min_sample: int,
    layer_id: str,
    experiment_id: str,
) -> SRMReport:
    """Build per-version observations from ``{version: {variant: (exposures, redemptions)}}``."""
    from coupon_ab_breaker.srm_watchdog.contracts import ArmTrafficObservation
    from coupon_ab_breaker.srm_watchdog.chi_square import evaluate_srm_goodness_of_fit

    reports: list[SRMReport] = []
    for version in sorted(strata_counts):
        ratios = ratio_versions.get(version, {})
        counts = strata_counts[version]
        variant_ids = sorted(set(ratios) | set(counts))
        observations = [
            ArmTrafficObservation(
                variant_id=variant,
                expected_ratio=float(ratios.get(variant, 0.0)),
                observed_exposures=int(counts.get(variant, (0, 0))[0]),
                observed_redemptions=int(counts.get(variant, (0, 0))[1]),
            )
            for variant in variant_ids
        ]
        reports.append(
            evaluate_srm_goodness_of_fit(
                layer_id=f"{layer_id}#v{version}",
                experiment_id=experiment_id,
                observations=observations,
                alpha=alpha,
                min_sample=min_sample,
            )
        )
    return combine_stratified_reports(
        layer_id=layer_id,
        experiment_id=experiment_id,
        reports=reports,
        alpha=alpha,
        min_sample=min_sample,
    )
