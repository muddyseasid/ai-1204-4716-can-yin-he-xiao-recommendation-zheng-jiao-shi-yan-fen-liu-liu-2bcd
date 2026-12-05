"""Contracts for Point-in-Time CUPED variance reduction and IPS position debiasing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RedemptionEventRecord:
    """Single exposure/redemption log row used for PIT CUPED and IPS estimation."""

    event_id: str
    layer_id: str
    experiment_id: str
    user_id: str
    variant_id: str
    event_ts: int
    impression_ts: int
    redeemed: bool
    gmv_cents: float
    slot_position: int
    propensity: float
    phase: str = "exp"

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RedemptionEventRecord:
        return cls(
            event_id=str(payload["event_id"]),
            layer_id=str(payload["layer_id"]),
            experiment_id=str(payload["experiment_id"]),
            user_id=str(payload["user_id"]),
            variant_id=str(payload["variant_id"]),
            event_ts=int(payload["event_ts"]),
            impression_ts=int(payload.get("impression_ts", payload["event_ts"])),
            redeemed=bool(payload.get("redeemed", False)),
            gmv_cents=float(payload.get("gmv_cents", 0.0)),
            slot_position=int(payload.get("slot_position", 1)),
            propensity=float(payload.get("propensity", 1.0)),
            phase=str(payload.get("phase", "exp")),
        )


@dataclass(frozen=True)
class WelfordStats:
    """Numerically stable single-pass bivariate statistics."""

    count: int
    mean_x: float
    mean_y: float
    var_x: float
    var_y: float
    cov_xy: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean_x": self.mean_x,
            "mean_y": self.mean_y,
            "var_x": self.var_x,
            "var_y": self.var_y,
            "cov_xy": self.cov_xy,
        }


@dataclass(frozen=True)
class IPSDebiasedReport:
    """Comparison of naive redemption rate vs SNIPS position-debiased uplift."""

    control_variant: str
    treatment_variant: str
    control_naive_rate: float
    treatment_naive_rate: float
    naive_uplift: float
    control_ips_rate: float
    treatment_ips_rate: float
    ips_uplift: float
    position_bias_delta: float
    clipped_weight_count: int
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_variant": self.control_variant,
            "treatment_variant": self.treatment_variant,
            "control_naive_rate": self.control_naive_rate,
            "treatment_naive_rate": self.treatment_naive_rate,
            "naive_uplift": self.naive_uplift,
            "control_ips_rate": self.control_ips_rate,
            "treatment_ips_rate": self.treatment_ips_rate,
            "ips_uplift": self.ips_uplift,
            "position_bias_delta": self.position_bias_delta,
            "clipped_weight_count": self.clipped_weight_count,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class CupedEstimateReport:
    """Full Point-in-Time CUPED + IPS evaluation report for control vs treatment."""

    layer_id: str
    experiment_id: str
    experiment_start_ts: int
    control_variant: str
    treatment_variant: str
    control_users: int
    treatment_users: int
    theta: float
    raw_control_mean: float
    raw_treatment_mean: float
    raw_uplift: float
    cuped_control_mean: float
    cuped_treatment_mean: float
    cuped_uplift: float
    relative_uplift: float | None
    raw_variance: float
    cuped_variance: float
    variance_reduction_ratio: float
    z_score: float
    p_value: float
    pit_pre_event_count: int
    pit_exp_event_count: int
    cuped_status: str
    ips_report: IPSDebiasedReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "experiment_start_ts": self.experiment_start_ts,
            "control_variant": self.control_variant,
            "treatment_variant": self.treatment_variant,
            "control_users": self.control_users,
            "treatment_users": self.treatment_users,
            "theta": self.theta,
            "raw_control_mean": self.raw_control_mean,
            "raw_treatment_mean": self.raw_treatment_mean,
            "raw_uplift": self.raw_uplift,
            "cuped_control_mean": self.cuped_control_mean,
            "cuped_treatment_mean": self.cuped_treatment_mean,
            "cuped_uplift": self.cuped_uplift,
            "relative_uplift": self.relative_uplift,
            "raw_variance": self.raw_variance,
            "cuped_variance": self.cuped_variance,
            "variance_reduction_ratio": self.variance_reduction_ratio,
            "z_score": self.z_score,
            "p_value": self.p_value,
            "pit_pre_event_count": self.pit_pre_event_count,
            "pit_exp_event_count": self.pit_exp_event_count,
            "cuped_status": self.cuped_status,
            "ips_report": self.ips_report.to_dict(),
        }
