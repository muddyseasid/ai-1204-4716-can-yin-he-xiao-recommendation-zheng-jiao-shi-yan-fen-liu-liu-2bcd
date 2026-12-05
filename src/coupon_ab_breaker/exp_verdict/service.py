"""Service facade orchestrating end-to-end evaluation, breaker enforcement, and verdicts."""

from __future__ import annotations

from typing import Any

from coupon_ab_breaker.breaker_controller.service import BreakerControllerService
from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.cuped_estimator.service import CupedEstimatorService
from coupon_ab_breaker.exp_verdict.contracts import ExperimentVerdict
from coupon_ab_breaker.exp_verdict.reconciler import (
    reconcile_layer_state,
    synthesize_verdict,
)
from coupon_ab_breaker.layer_topology.service import LayerTopologyService
from coupon_ab_breaker.mutex_arbiter.contracts import TrafficContext
from coupon_ab_breaker.mutex_arbiter.service import MutexArbiterService
from coupon_ab_breaker.ortho_hasher.service import OrthoHasherService
from coupon_ab_breaker.ramp_rollout.service import RampRolloutService
from coupon_ab_breaker.srm_watchdog.service import SRMWatchdogService


class ExpVerdictService:
    """Produces auditable experiment verdicts and verifies breaker propagation end-to-end."""

    def __init__(
        self,
        store: ExperimentStore,
        policy: dict[str, Any] | None = None,
        topology_service: LayerTopologyService | None = None,
        hasher_service: OrthoHasherService | None = None,
        arbiter_service: MutexArbiterService | None = None,
        srm_service: SRMWatchdogService | None = None,
        cuped_service: CupedEstimatorService | None = None,
        breaker_service: BreakerControllerService | None = None,
        ramp_service: RampRolloutService | None = None,
    ) -> None:
        self._store = store
        self._policy = policy if policy is not None else load_policy()
        self._topology = topology_service or LayerTopologyService(store, self._policy)
        self._hasher = hasher_service or OrthoHasherService(store, self._topology)
        self._arbiter = arbiter_service or MutexArbiterService(store, self._hasher, self._policy)
        self._srm = srm_service or SRMWatchdogService(store, self._policy)
        self._cuped = cuped_service or CupedEstimatorService(store, self._policy)
        self._breaker = breaker_service or BreakerControllerService(store, self._policy)
        self._ramp = ramp_service or RampRolloutService(
            store,
            self._policy,
            topology_service=self._topology,
            hasher_service=self._hasher,
            arbiter_service=self._arbiter,
            srm_service=self._srm,
        )

    def evaluate_and_issue_verdict(
        self,
        *,
        layer_id: str,
        experiment_id: str | None = None,
        auto_enforce_breaker: bool = True,
        probe_user_ids: list[str] | None = None,
        probe_ts: int | None = None,
        persist_verdict: bool = True,
    ) -> ExperimentVerdict:
        """Run SRM + PIT CUPED/IPS, enforce circuit breaker, probe post-trip routing, and reconcile."""
        layer = self._topology.get_layer(layer_id)
        if layer is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        target_exp = experiment_id or (
            layer.allocations[0].experiment_id if layer.allocations else "unknown"
        )

        # Safety net (TRAP-57): any verdict still VALID against an older ratio version
        # is invalidated before a fresh conclusion is synthesized, regardless of which
        # entry point advanced the layer version. The ramp publish path does this too.
        self._store.mark_verdicts_superseded(layer_id=layer_id, new_version=layer.version)

        srm_report = self._srm.evaluate_layer_from_store(layer_id=layer_id, experiment_id=target_exp)
        cuped_report = self._cuped.evaluate_layer_from_store(
            layer_id=layer_id, experiment_id=target_exp
        )

        if auto_enforce_breaker:
            transition = self._breaker.evaluate_and_enforce(
                layer_id=layer_id,
                srm_report=srm_report,
                cuped_report=cuped_report,
            )
            breaker_snap = transition.snapshot
        else:
            breaker_snap = self._breaker.get_snapshot(layer_id)

        if probe_user_ids:
            ts = probe_ts if probe_ts is not None else (layer.experiment_start_ts + 3600)
            for idx, uid in enumerate(probe_user_ids):
                ctx = TrafficContext(
                    request_id=f"probe_{layer_id}_{breaker_snap.version}_{idx}",
                    user_id=uid,
                    layer_id=layer_id,
                    request_ts=ts,
                )
                self._arbiter.assign_traffic(ctx, persist_receipt=True)

        receipts = self._store.list_assignment_receipts(layer_id=layer_id)
        ramp_audit = self._ramp.reconcile_ramp(layer_id=layer_id, experiment_id=target_exp)
        reconciliation = reconcile_layer_state(
            layer=layer,
            experiment_id=target_exp,
            breaker=breaker_snap,
            receipts=receipts,
            ramp_audit=ramp_audit,
        )
        verdict = synthesize_verdict(
            layer=layer,
            experiment_id=target_exp,
            breaker=breaker_snap,
            srm_report=srm_report,
            cuped_report=cuped_report,
            reconciliation=reconciliation,
            ramp_audit=ramp_audit,
        )
        if persist_verdict:
            self._store.save_verdict_ledger(verdict.to_dict())
        return verdict

    def list_verdicts(self, layer_id: str | None = None) -> list[dict[str, Any]]:
        return self._store.list_verdict_ledgers(layer_id=layer_id)
