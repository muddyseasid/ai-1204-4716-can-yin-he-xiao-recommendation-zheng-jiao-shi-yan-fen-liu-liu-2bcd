"""Service facade for PIT CUPED and IPS position-debiasing evaluation."""

from __future__ import annotations

from typing import Any, Iterable

from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.cuped_estimator.contracts import (
    CupedEstimateReport,
    IPSDebiasedReport,
    RedemptionEventRecord,
)
from coupon_ab_breaker.cuped_estimator.estimator import (
    compute_cuped_report,
    estimate_ips_debiased_uplift,
    slice_pit_covariates_and_outcomes,
)
from coupon_ab_breaker.layer_topology.contracts import LayerDefinition


class CupedEstimatorService:
    """Ingests redemption logs and computes PIT CUPED + SNIPS uplift reports."""

    def __init__(
        self,
        store: ExperimentStore,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._policy = policy if policy is not None else load_policy()

    def ingest_events(self, raw_events: Iterable[dict[str, Any]]) -> int:
        return self._store.append_redemption_events(list(raw_events))

    def evaluate_events(
        self,
        *,
        layer_id: str,
        experiment_id: str,
        experiment_start_ts: int,
        events: Iterable[RedemptionEventRecord],
        control_variant: str = "control",
        treatment_variant: str = "treatment",
    ) -> CupedEstimateReport:
        min_p = float(self._policy.get("min_ips_propensity", 0.05))
        max_w = float(self._policy.get("max_ips_weight", 20.0))
        return compute_cuped_report(
            layer_id=layer_id,
            experiment_id=experiment_id,
            experiment_start_ts=experiment_start_ts,
            events=events,
            control_variant=control_variant,
            treatment_variant=treatment_variant,
            min_propensity=min_p,
            max_weight=max_w,
        )

    def evaluate_layer_from_store(
        self,
        layer_id: str,
        experiment_id: str | None = None,
        control_variant: str | None = None,
        treatment_variant: str | None = None,
    ) -> CupedEstimateReport:
        row = self._store.get_layer(layer_id)
        if row is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        layer = LayerDefinition.from_store_row(row)
        target_exp = experiment_id or (
            layer.allocations[0].experiment_id if layer.allocations else "unknown"
        )
        ctrl = control_variant or layer.control_variant_for(target_exp)
        trt = treatment_variant
        if trt is None:
            non_ctrl = [
                a.variant_id
                for a in layer.allocations
                if a.experiment_id == target_exp and a.variant_id != ctrl
            ]
            trt = non_ctrl[0] if non_ctrl else "treatment"

        raw_rows = self._store.list_redemption_events(
            layer_id=layer_id,
            experiment_id=target_exp,
        )
        records = [RedemptionEventRecord.from_dict(item) for item in raw_rows]
        return self.evaluate_events(
            layer_id=layer_id,
            experiment_id=target_exp,
            experiment_start_ts=layer.experiment_start_ts,
            events=records,
            control_variant=ctrl,
            treatment_variant=trt,
        )

    def extract_pit_covariates(
        self,
        events: Iterable[RedemptionEventRecord],
        experiment_start_ts: int,
        control_variant: str = "control",
        treatment_variant: str = "treatment",
    ) -> dict[str, float]:
        pre_cov, _, _, _ = slice_pit_covariates_and_outcomes(
            events=events,
            experiment_start_ts=experiment_start_ts,
            control_variant=control_variant,
            treatment_variant=treatment_variant,
        )
        return pre_cov

    def evaluate_ips_only(
        self,
        events: Iterable[RedemptionEventRecord],
        experiment_start_ts: int,
        control_variant: str = "control",
        treatment_variant: str = "treatment",
    ) -> IPSDebiasedReport:
        min_p = float(self._policy.get("min_ips_propensity", 0.05))
        max_w = float(self._policy.get("max_ips_weight", 20.0))
        return estimate_ips_debiased_uplift(
            events=events,
            experiment_start_ts=experiment_start_ts,
            control_variant=control_variant,
            treatment_variant=treatment_variant,
            min_propensity=min_p,
            max_weight=max_w,
        )
