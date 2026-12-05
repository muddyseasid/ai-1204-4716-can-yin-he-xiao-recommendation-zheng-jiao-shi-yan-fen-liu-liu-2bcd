"""Service facade for circuit breaker state persistence and optimistic locking."""

from __future__ import annotations

from typing import Any

from coupon_ab_breaker.breaker_controller.circuit import (
    decide_breaker_action,
    validate_state_transition,
)
from coupon_ab_breaker.breaker_controller.contracts import (
    BreakerEvaluationInput,
    BreakerSnapshot,
    BreakerTransitionDecision,
)
from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.cuped_estimator.contracts import CupedEstimateReport
from coupon_ab_breaker.layer_topology.contracts import LayerDefinition
from coupon_ab_breaker.srm_watchdog.contracts import SRMReport


class BreakerControllerService:
    """Controls circuit breaker states with optimistic locks and SQLite WAL writeback."""

    def __init__(
        self,
        store: ExperimentStore,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._policy = policy if policy is not None else load_policy()

    def get_snapshot(self, layer_id: str) -> BreakerSnapshot:
        return BreakerSnapshot.from_store_row(self._store.get_breaker_state(layer_id))

    def _resolve_fallback_variant(self, layer_id: str, explicit_fallback: str | None) -> str:
        if explicit_fallback:
            return explicit_fallback
        row = self._store.get_layer(layer_id)
        if row is not None:
            layer = LayerDefinition.from_store_row(row)
            return layer.control_variant_for()
        return str(self._policy.get("default_control_variant", "control"))

    def evaluate_and_enforce(
        self,
        *,
        layer_id: str,
        srm_report: SRMReport | None = None,
        cuped_report: CupedEstimateReport | None = None,
        fallback_variant: str | None = None,
        max_redemption_drop_relative: float | None = None,
        expected_version: int | None = None,
    ) -> BreakerTransitionDecision:
        """Inspect SRM & CUPED/IPS signals; trip to OPEN and persist to SQLite WAL on breach."""
        current = self.get_snapshot(layer_id)
        eff_fallback = self._resolve_fallback_variant(layer_id, fallback_variant)
        drop_limit = (
            float(self._policy.get("max_redemption_drop_relative", 0.05))
            if max_redemption_drop_relative is None
            else float(max_redemption_drop_relative)
        )
        signal = BreakerEvaluationInput(
            layer_id=layer_id,
            fallback_variant=eff_fallback,
            srm_report=srm_report,
            cuped_report=cuped_report,
            max_redemption_drop_relative=drop_limit,
        )
        target_state, reason_code, reason_detail, srm_p, uplift_delta = decide_breaker_action(
            current, signal
        )
        validate_state_transition(current.state, target_state)

        should_write = (
            target_state != current.state
            or reason_code != current.reason_code
            or expected_version is not None
        )
        if not should_write:
            return BreakerTransitionDecision(
                layer_id=layer_id,
                previous_state=current.state,
                new_state=current.state,
                transitioned=False,
                triggered_by=reason_code,
                reason_detail=reason_detail,
                snapshot=current,
            )

        version_to_check = current.version if expected_version is None else expected_version
        saved = self._store.save_breaker_state(
            layer_id=layer_id,
            state=target_state,
            fallback_variant=eff_fallback,
            reason_code=reason_code,
            reason_detail=reason_detail,
            srm_p_value=srm_p,
            uplift_delta=uplift_delta,
            expected_version=version_to_check,
        )
        updated = BreakerSnapshot.from_store_row(saved)
        return BreakerTransitionDecision(
            layer_id=layer_id,
            previous_state=current.state,
            new_state=updated.state,
            transitioned=(updated.state != current.state),
            triggered_by=reason_code,
            reason_detail=reason_detail,
            snapshot=updated,
        )

    def manual_transition(
        self,
        *,
        layer_id: str,
        target_state: str,
        reason_code: str,
        reason_detail: str,
        expected_version: int,
        fallback_variant: str | None = None,
    ) -> BreakerTransitionDecision:
        """Manually trip, move to HALF_OPEN, or reset breaker with optimistic lock (TRAP-26)."""
        current = self.get_snapshot(layer_id)
        normalized = target_state.upper()
        validate_state_transition(current.state, normalized)
        eff_fallback = self._resolve_fallback_variant(layer_id, fallback_variant)

        saved = self._store.save_breaker_state(
            layer_id=layer_id,
            state=normalized,
            fallback_variant=eff_fallback,
            reason_code=reason_code,
            reason_detail=reason_detail,
            srm_p_value=current.srm_p_value,
            uplift_delta=current.uplift_delta,
            expected_version=expected_version,
        )
        updated = BreakerSnapshot.from_store_row(saved)
        return BreakerTransitionDecision(
            layer_id=layer_id,
            previous_state=current.state,
            new_state=updated.state,
            transitioned=(updated.state != current.state),
            triggered_by=reason_code,
            reason_detail=reason_detail,
            snapshot=updated,
        )
