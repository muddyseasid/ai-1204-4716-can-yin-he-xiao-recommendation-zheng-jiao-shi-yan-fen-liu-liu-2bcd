"""Service facade for SRM watchdog diagnostics backed by SQLite WAL logs."""

from __future__ import annotations

from typing import Any, Iterable

from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.layer_topology.contracts import LayerDefinition
from coupon_ab_breaker.srm_watchdog.chi_square import evaluate_srm_goodness_of_fit
from coupon_ab_breaker.srm_watchdog.contracts import ArmTrafficObservation, SRMReport


class SRMWatchdogService:
    """Monitors traffic split health against expected 10,000-bucket quotas."""

    def __init__(
        self,
        store: ExperimentStore,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._policy = policy if policy is not None else load_policy()

    def evaluate_observations(
        self,
        layer_id: str,
        experiment_id: str,
        observations: Iterable[ArmTrafficObservation],
        alpha: float | None = None,
        min_sample: int | None = None,
    ) -> SRMReport:
        eff_alpha = float(self._policy.get("srm_alpha", 0.001)) if alpha is None else alpha
        eff_min = int(self._policy.get("min_sample_for_srm", 100)) if min_sample is None else min_sample
        return evaluate_srm_goodness_of_fit(
            layer_id=layer_id,
            experiment_id=experiment_id,
            observations=observations,
            alpha=eff_alpha,
            min_sample=eff_min,
        )

    def evaluate_layer_from_store(
        self,
        layer_id: str,
        experiment_id: str | None = None,
        alpha: float | None = None,
        min_sample: int | None = None,
    ) -> SRMReport:
        """Compute SRM directly from persisted experiment-phase redemption events."""
        row = self._store.get_layer(layer_id)
        if row is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        layer = LayerDefinition.from_store_row(row)
        target_exp = experiment_id or (
            layer.allocations[0].experiment_id if layer.allocations else "unknown"
        )
        expected_ratios = layer.expected_ratios(target_exp)
        events = self._store.list_redemption_events(
            layer_id=layer_id,
            experiment_id=target_exp,
            since_ts=layer.experiment_start_ts,
        )

        exposures_by_variant: dict[str, int] = {v: 0 for v in expected_ratios}
        redemptions_by_variant: dict[str, int] = {v: 0 for v in expected_ratios}
        for ev in events:
            variant = str(ev["variant_id"])
            exposures_by_variant[variant] = exposures_by_variant.get(variant, 0) + 1
            if ev["redeemed"]:
                redemptions_by_variant[variant] = redemptions_by_variant.get(variant, 0) + 1
            if variant not in expected_ratios:
                expected_ratios[variant] = 0.0

        observations = [
            ArmTrafficObservation(
                variant_id=variant,
                expected_ratio=ratio,
                observed_exposures=exposures_by_variant.get(variant, 0),
                observed_redemptions=redemptions_by_variant.get(variant, 0),
            )
            for variant, ratio in sorted(expected_ratios.items())
        ]
        return self.evaluate_observations(
            layer_id=layer_id,
            experiment_id=target_exp,
            observations=observations,
            alpha=alpha,
            min_sample=min_sample,
        )
