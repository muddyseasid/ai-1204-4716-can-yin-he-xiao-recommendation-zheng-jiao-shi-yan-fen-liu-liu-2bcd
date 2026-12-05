"""Welford single-pass CUPED estimator, PIT covariate slicer, and SNIPS debiaser."""

from __future__ import annotations

import math
from typing import Iterable

from coupon_ab_breaker.cuped_estimator.contracts import (
    CupedEstimateReport,
    IPSDebiasedReport,
    RedemptionEventRecord,
    WelfordStats,
)

VARIANCE_EPS = 1e-15


class WelfordBivariateAccumulator:
    """Single-pass Welford online mean, variance, and covariance accumulator (TRAP-32)."""

    def __init__(self) -> None:
        self._n = 0
        self._mean_x = 0.0
        self._mean_y = 0.0
        self._m2_x = 0.0
        self._m2_y = 0.0
        self._c_xy = 0.0

    def update(self, x: float, y: float) -> None:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"non-finite observation passed to Welford accumulator: ({x}, {y})")
        self._n += 1
        dx = x - self._mean_x
        self._mean_x += dx / self._n
        dx2 = x - self._mean_x

        dy = y - self._mean_y
        self._mean_y += dy / self._n
        dy2 = y - self._mean_y

        self._m2_x += dx * dx2
        self._m2_y += dy * dy2
        self._c_xy += dx * dy2

    def finalize(self) -> WelfordStats:
        if self._n == 0:
            return WelfordStats(0, 0.0, 0.0, 0.0, 0.0, 0.0)
        if self._n == 1:
            return WelfordStats(1, self._mean_x, self._mean_y, 0.0, 0.0, 0.0)
        denom = float(self._n - 1)
        return WelfordStats(
            count=self._n,
            mean_x=self._mean_x,
            mean_y=self._mean_y,
            var_x=max(0.0, self._m2_x / denom),
            var_y=max(0.0, self._m2_y / denom),
            cov_xy=self._c_xy / denom,
        )


def welford_univariate(values: Iterable[float]) -> tuple[int, float, float]:
    """Compute (count, mean, sample_variance) in one numerically stable pass (TRAP-32)."""
    n = 0
    mean = 0.0
    m2 = 0.0
    for val in values:
        if not math.isfinite(val):
            raise ValueError(f"non-finite value in univariate Welford: {val}")
        n += 1
        delta = val - mean
        mean += delta / n
        m2 += delta * (val - mean)
    if n < 2:
        return n, mean, 0.0
    return n, mean, max(0.0, m2 / (n - 1))


def slice_pit_covariates_and_outcomes(
    events: Iterable[RedemptionEventRecord],
    experiment_start_ts: int,
    control_variant: str,
    treatment_variant: str,
) -> tuple[dict[str, float], dict[str, tuple[str, float]], int, int]:
    """Build strict Point-in-Time pre-experiment covariates and experiment outcomes (TRAP-42).

    Only events with event_ts < experiment_start_ts contribute to user covariate X_i.
    Only events with event_ts >= experiment_start_ts contribute to experiment outcome Y_i.
    Mutating or appending records with event_ts >= experiment_start_ts can never alter X_i.
    """
    pre_totals: dict[str, float] = {}
    exp_totals: dict[str, float] = {}
    exp_variants: dict[str, str] = {}
    pre_count = 0
    exp_count = 0

    for ev in events:
        metric_val = float(ev.gmv_cents) if ev.gmv_cents > 0.0 else (1.0 if ev.redeemed else 0.0)
        if ev.event_ts < experiment_start_ts:
            pre_count += 1
            pre_totals[ev.user_id] = pre_totals.get(ev.user_id, 0.0) + metric_val
        else:
            if ev.variant_id not in (control_variant, treatment_variant):
                continue
            exp_count += 1
            exp_totals[ev.user_id] = exp_totals.get(ev.user_id, 0.0) + metric_val
            if ev.user_id not in exp_variants:
                exp_variants[ev.user_id] = ev.variant_id

    outcomes: dict[str, tuple[str, float]] = {
        uid: (exp_variants[uid], exp_totals[uid]) for uid in sorted(exp_variants)
    }
    return pre_totals, outcomes, pre_count, exp_count


def estimate_ips_debiased_uplift(
    events: Iterable[RedemptionEventRecord],
    experiment_start_ts: int,
    control_variant: str,
    treatment_variant: str,
    min_propensity: float = 0.05,
    max_weight: float = 20.0,
) -> IPSDebiasedReport:
    """Self-Normalized Inverse Propensity Scoring (SNIPS) for slot position debiasing (TRAP-50)."""
    ctrl_n = 0
    ctrl_red = 0.0
    ctrl_w_sum = 0.0
    ctrl_wy_sum = 0.0

    trt_n = 0
    trt_red = 0.0
    trt_w_sum = 0.0
    trt_wy_sum = 0.0

    clipped = 0
    floor_p = max(1e-6, min_propensity)

    for ev in events:
        if ev.event_ts < experiment_start_ts:
            continue
        if ev.variant_id not in (control_variant, treatment_variant):
            continue
        y = 1.0 if ev.redeemed else 0.0
        raw_p = ev.propensity if math.isfinite(ev.propensity) and ev.propensity > 0.0 else floor_p
        eff_p = max(floor_p, min(1.0, raw_p))
        raw_w = 1.0 / eff_p
        if raw_w > max_weight or raw_p < floor_p:
            clipped += 1
        w = min(max_weight, raw_w)

        if ev.variant_id == control_variant:
            ctrl_n += 1
            ctrl_red += y
            ctrl_w_sum += w
            ctrl_wy_sum += w * y
        else:
            trt_n += 1
            trt_red += y
            trt_w_sum += w
            trt_wy_sum += w * y

    if ctrl_n == 0 or trt_n == 0 or ctrl_w_sum <= 0.0 or trt_w_sum <= 0.0:
        return IPSDebiasedReport(
            control_variant=control_variant,
            treatment_variant=treatment_variant,
            control_naive_rate=0.0 if ctrl_n == 0 else round(ctrl_red / ctrl_n, 8),
            treatment_naive_rate=0.0 if trt_n == 0 else round(trt_red / trt_n, 8),
            naive_uplift=0.0,
            control_ips_rate=0.0,
            treatment_ips_rate=0.0,
            ips_uplift=0.0,
            position_bias_delta=0.0,
            clipped_weight_count=clipped,
            status_code="INSUFFICIENT_ARM_EVENTS",
        )

    ctrl_naive = ctrl_red / ctrl_n
    trt_naive = trt_red / trt_n
    naive_uplift = trt_naive - ctrl_naive

    ctrl_ips = ctrl_wy_sum / ctrl_w_sum
    trt_ips = trt_wy_sum / trt_w_sum
    ips_uplift = trt_ips - ctrl_ips
    bias_delta = naive_uplift - ips_uplift

    return IPSDebiasedReport(
        control_variant=control_variant,
        treatment_variant=treatment_variant,
        control_naive_rate=round(ctrl_naive, 8),
        treatment_naive_rate=round(trt_naive, 8),
        naive_uplift=round(naive_uplift, 8),
        control_ips_rate=round(ctrl_ips, 8),
        treatment_ips_rate=round(trt_ips, 8),
        ips_uplift=round(ips_uplift, 8),
        position_bias_delta=round(bias_delta, 8),
        clipped_weight_count=clipped,
        status_code="IPS_OK",
    )


def compute_cuped_report(
    *,
    layer_id: str,
    experiment_id: str,
    experiment_start_ts: int,
    events: Iterable[RedemptionEventRecord],
    control_variant: str = "control",
    treatment_variant: str = "treatment",
    min_propensity: float = 0.05,
    max_weight: float = 20.0,
) -> CupedEstimateReport:
    """Run full PIT CUPED (Welford) + SNIPS evaluation without NaN or future leakage."""
    event_list = list(events)
    ips_report = estimate_ips_debiased_uplift(
        events=event_list,
        experiment_start_ts=experiment_start_ts,
        control_variant=control_variant,
        treatment_variant=treatment_variant,
        min_propensity=min_propensity,
        max_weight=max_weight,
    )
    pre_cov, outcomes, pre_count, exp_count = slice_pit_covariates_and_outcomes(
        events=event_list,
        experiment_start_ts=experiment_start_ts,
        control_variant=control_variant,
        treatment_variant=treatment_variant,
    )

    ctrl_pairs: list[tuple[float, float]] = []
    trt_pairs: list[tuple[float, float]] = []
    pooled = WelfordBivariateAccumulator()

    for uid, (variant, y_val) in outcomes.items():
        x_val = pre_cov.get(uid, 0.0)
        pooled.update(x_val, y_val)
        if variant == control_variant:
            ctrl_pairs.append((x_val, y_val))
        else:
            trt_pairs.append((x_val, y_val))

    if not ctrl_pairs or not trt_pairs:
        return CupedEstimateReport(
            layer_id=layer_id,
            experiment_id=experiment_id,
            experiment_start_ts=experiment_start_ts,
            control_variant=control_variant,
            treatment_variant=treatment_variant,
            control_users=len(ctrl_pairs),
            treatment_users=len(trt_pairs),
            theta=0.0,
            raw_control_mean=0.0,
            raw_treatment_mean=0.0,
            raw_uplift=0.0,
            cuped_control_mean=0.0,
            cuped_treatment_mean=0.0,
            cuped_uplift=0.0,
            relative_uplift=None,
            raw_variance=0.0,
            cuped_variance=0.0,
            variance_reduction_ratio=0.0,
            z_score=0.0,
            p_value=1.0,
            pit_pre_event_count=pre_count,
            pit_exp_event_count=exp_count,
            cuped_status="EMPTY_VARIANT_GROUP",
            ips_report=ips_report,
        )

    stats = pooled.finalize()
    if stats.var_x <= VARIANCE_EPS:
        theta = 0.0
        cuped_status = "ZERO_VARIANCE_FALLBACK"
    else:
        theta = stats.cov_xy / stats.var_x
        cuped_status = "CUPED_OK"

    _, raw_ctrl_mean, _ = welford_univariate(y for _, y in ctrl_pairs)
    _, raw_trt_mean, _ = welford_univariate(y for _, y in trt_pairs)
    raw_uplift = raw_trt_mean - raw_ctrl_mean

    ctrl_adj = [y - theta * (x - stats.mean_x) for x, y in ctrl_pairs]
    trt_adj = [y - theta * (x - stats.mean_x) for x, y in trt_pairs]
    all_adj = ctrl_adj + trt_adj

    n_c, cuped_ctrl_mean, var_c = welford_univariate(ctrl_adj)
    n_t, cuped_trt_mean, var_t = welford_univariate(trt_adj)
    _, _, cuped_var = welford_univariate(all_adj)

    cuped_uplift = cuped_trt_mean - cuped_ctrl_mean
    relative_uplift = (
        round(cuped_uplift / abs(cuped_ctrl_mean), 8)
        if abs(cuped_ctrl_mean) > VARIANCE_EPS
        else None
    )
    if stats.var_y > VARIANCE_EPS:
        vr_ratio = max(0.0, min(1.0, 1.0 - (cuped_var / stats.var_y)))
    else:
        vr_ratio = 0.0

    se = math.sqrt((var_c / n_c if n_c > 0 else 0.0) + (var_t / n_t if n_t > 0 else 0.0))
    if se <= VARIANCE_EPS:
        z_score = 0.0
        p_value = 1.0
    else:
        z_score = cuped_uplift / se
        p_value = math.erfc(abs(z_score) / math.sqrt(2.0))

    return CupedEstimateReport(
        layer_id=layer_id,
        experiment_id=experiment_id,
        experiment_start_ts=experiment_start_ts,
        control_variant=control_variant,
        treatment_variant=treatment_variant,
        control_users=n_c,
        treatment_users=n_t,
        theta=round(theta, 8),
        raw_control_mean=round(raw_ctrl_mean, 8),
        raw_treatment_mean=round(raw_trt_mean, 8),
        raw_uplift=round(raw_uplift, 8),
        cuped_control_mean=round(cuped_ctrl_mean, 8),
        cuped_treatment_mean=round(cuped_trt_mean, 8),
        cuped_uplift=round(cuped_uplift, 8),
        relative_uplift=relative_uplift,
        raw_variance=round(stats.var_y, 8),
        cuped_variance=round(cuped_var, 8),
        variance_reduction_ratio=round(vr_ratio, 8),
        z_score=round(z_score, 6),
        p_value=round(p_value, 10),
        pit_pre_event_count=pre_count,
        pit_exp_event_count=exp_count,
        cuped_status=cuped_status,
        ips_report=ips_report,
    )
