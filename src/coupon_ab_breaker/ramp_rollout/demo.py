"""Deterministic end-to-end ramp demo: 10% gray -> 50% scale -> 80% full.

The demo deliberately reproduces the production failure described in the task:
one fixed-hash user base crosses shifting bucket boundaries across three ratio
rounds, old cohorts carry history under old ratios, and a naive SRM that applies
the newest 20/80 ratio to every historical sample false-trips — while the
version/cohort-aware check stays green and the breaker remains CLOSED.
"""

from __future__ import annotations

from typing import Any

from coupon_ab_breaker.breaker_controller import BreakerControllerService
from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.cuped_estimator import CupedEstimatorService
from coupon_ab_breaker.exp_verdict import ExpVerdictService
from coupon_ab_breaker.layer_topology import LayerTopologyService
from coupon_ab_breaker.mutex_arbiter import MutexArbiterService, TrafficContext
from coupon_ab_breaker.ortho_hasher import OrthoHasherService
from coupon_ab_breaker.ramp_rollout import RampRolloutService
from coupon_ab_breaker.srm_watchdog import ArmTrafficObservation, SRMWatchdogService

LAYER_ID = "layer_ramp_dining"
EXPERIMENT_ID = "exp_dining_ramp_coupon"
SALT = "salt_ramp_2025q1_g"
CONTROL = "control"
TREATMENT = "treatment_coupon"

T0 = 1735689600  # 2025-01-01T00:00:00Z
DAY = 86400

GRAY_USERS = 240      # cohort enrolled under v1 90/10
SCALE_USERS = 240     # cohort enrolled under v2 50/50
FULL_USERS = 120      # cohort enrolled under v3 20/80
REASSIGNED_GRAY = 80  # old users re-routed under v2 to create switch receipts


def _weights_payload(control_weight: float, treatment_weight: float) -> dict[str, Any]:
    return {
        "layer_id": LAYER_ID,
        "layer_name": "dining_coupon_gradual_ramp",
        "domain_id": "dining_coupon_default",
        "salt": SALT,
        "experiment_start_ts": T0,
        "total_buckets": 10000,
        "variants": [
            {
                "experiment_id": EXPERIMENT_ID,
                "variant_id": CONTROL,
                "weight": control_weight,
                "is_control": True,
            },
            {
                "experiment_id": EXPERIMENT_ID,
                "variant_id": TREATMENT,
                "weight": treatment_weight,
                "is_control": False,
            },
        ],
    }


def _event(
    event_id: str,
    user_id: str,
    variant: str,
    event_ts: int,
    *,
    redeemed: bool,
) -> dict[str, Any]:
    stable_roll = sum(ord(ch) for ch in event_id) % 7
    return {
        "event_id": event_id,
        "layer_id": LAYER_ID,
        "experiment_id": EXPERIMENT_ID,
        "user_id": user_id,
        "variant_id": variant,
        "event_ts": event_ts,
        "impression_ts": event_ts - 120,
        "redeemed": redeemed,
        "gmv_cents": (3200.0 + stable_roll * 250.0) if redeemed else 0.0,
        "slot_position": 1,
        "propensity": 0.8,
        "phase": "exp",
    }


def _redeemed_for(variant: str, index: int) -> bool:
    # Strong, stable treatment lift so outcome guardrails stay healthy throughout.
    return (index % 2 == 0) if variant == TREATMENT else (index % 5 == 0)


def run_ramp_demo(db_path: str = ":memory:") -> dict[str, Any]:
    """Build the three-round ramp scenario and return the full auditable summary."""
    policy = load_policy()
    store = ExperimentStore(db_path)
    try:
        topology = LayerTopologyService(store, policy)
        hasher = OrthoHasherService(store, topology)
        arbiter = MutexArbiterService(store, hasher, policy)
        srm_svc = SRMWatchdogService(store, policy)
        cuped_svc = CupedEstimatorService(store, policy)
        breaker_svc = BreakerControllerService(store, policy)
        ramp = RampRolloutService(
            store,
            policy,
            topology_service=topology,
            hasher_service=hasher,
            arbiter_service=arbiter,
            srm_service=srm_svc,
        )
        verdict_svc = ExpVerdictService(
            store,
            policy,
            topology,
            hasher,
            arbiter,
            srm_svc,
            cuped_svc,
            breaker_svc,
            ramp,
        )

        events: list[dict[str, Any]] = []
        switch_records: list[dict[str, Any]] = []

        # ---- Round 1: gray 10% treatment (90/10), effective at experiment start.
        ramp.publish_ratio_version(
            _weights_payload(9.0, 1.0),
            ramp_round=1,
            reason="GRAY_10PCT_INITIAL",
            change_kind="INITIAL",
            effective_ts=T0,
            now_ts=T0,
        )
        for i in range(GRAY_USERS):
            uid = f"ramp_gray_{i:04d}"
            ts = T0 + 100 + i
            outcome = ramp.assign_cohort(
                TrafficContext(
                    request_id=f"ramp_v1_req_{i:04d}",
                    user_id=uid,
                    layer_id=LAYER_ID,
                    request_ts=ts,
                )
            )
            arm = outcome.cohort.enrollment_variant
            events.append(
                _event(
                    f"ramp_v1_ev_{i:04d}",
                    uid,
                    arm,
                    T0 + 1000 + i,
                    redeemed=_redeemed_for(arm, i),
                )
            )

        # Ingest the v1 cohort history so the first verdict is a real conclusion;
        # the final bulk ingest below is idempotent (event_id upsert).
        cuped_svc.ingest_events(list(events))
        early_verdict = verdict_svc.evaluate_and_issue_verdict(
            layer_id=LAYER_ID, auto_enforce_breaker=True
        )

        # ---- Round 2: scale to 50/50, effective at T0 + 1 day (immediate routing).
        t1 = T0 + DAY
        ramp.publish_ratio_version(
            _weights_payload(1.0, 1.0),
            expected_version=1,
            ramp_round=2,
            reason="SCALE_TO_50PCT",
            change_kind="RAMP_UP",
            effective_ts=t1,
            now_ts=t1,
        )
        for i in range(SCALE_USERS):
            uid = f"ramp_scale_{i:04d}"
            ts = t1 + 100 + i
            outcome = ramp.assign_cohort(
                TrafficContext(
                    request_id=f"ramp_v2_req_{i:04d}",
                    user_id=uid,
                    layer_id=LAYER_ID,
                    request_ts=ts,
                )
            )
            arm = outcome.cohort.enrollment_variant
            events.append(
                _event(
                    f"ramp_v2_ev_{i:04d}",
                    uid,
                    arm,
                    t1 + 2000 + i,
                    redeemed=_redeemed_for(arm, i),
                )
            )

        # Re-route a slice of old gray users; bucket-boundary movers get switch receipts.
        for i in range(REASSIGNED_GRAY):
            uid = f"ramp_gray_{i:04d}"
            ts = t1 + 5000 + i
            outcome = ramp.assign_cohort(
                TrafficContext(
                    request_id=f"ramp_v2_move_req_{i:04d}",
                    user_id=uid,
                    layer_id=LAYER_ID,
                    request_ts=ts,
                )
            )
            if outcome.switch is not None:
                switch_records.append(outcome.switch.to_dict())
            new_arm = (
                outcome.switch.to_variant
                if outcome.switch is not None
                else outcome.cohort.enrollment_variant
            )
            events.append(
                _event(
                    f"ramp_v2_move_ev_{i:04d}",
                    uid,
                    new_arm,
                    t1 + 6000 + i,
                    redeemed=_redeemed_for(new_arm, i),
                )
            )

        # ---- Round 3: full scale to 80% treatment (20/80).
        t2 = T0 + 2 * DAY
        ramp.publish_ratio_version(
            _weights_payload(1.0, 4.0),
            expected_version=2,
            ramp_round=3,
            reason="FULL_SCALE_80PCT",
            change_kind="RAMP_UP",
            effective_ts=t2,
            now_ts=t2,
        )
        for i in range(FULL_USERS):
            uid = f"ramp_full_{i:04d}"
            ts = t2 + 100 + i
            outcome = ramp.assign_cohort(
                TrafficContext(
                    request_id=f"ramp_v3_req_{i:04d}",
                    user_id=uid,
                    layer_id=LAYER_ID,
                    request_ts=ts,
                )
            )
            arm = outcome.cohort.enrollment_variant
            events.append(
                _event(
                    f"ramp_v3_ev_{i:04d}",
                    uid,
                    arm,
                    t2 + 2000 + i,
                    redeemed=_redeemed_for(arm, i),
                )
            )

        cuped_svc.ingest_events(events)

        # ---- Contrast: the legacy check applies the newest 20/80 ratio to all history.
        all_rows = store.list_redemption_events(LAYER_ID, EXPERIMENT_ID, since_ts=T0)
        current_layer = topology.get_layer(LAYER_ID)
        assert current_layer is not None
        latest_ratios = current_layer.expected_ratios(EXPERIMENT_ID)
        exp_counts: dict[str, int] = {v: 0 for v in latest_ratios}
        red_counts: dict[str, int] = {v: 0 for v in latest_ratios}
        for ev in all_rows:
            variant = str(ev["variant_id"])
            exp_counts[variant] = exp_counts.get(variant, 0) + 1
            if ev["redeemed"]:
                red_counts[variant] = red_counts.get(variant, 0) + 1
            if variant not in latest_ratios:
                latest_ratios[variant] = 0.0
        naive_observations = [
            ArmTrafficObservation(
                variant_id=variant,
                expected_ratio=ratio,
                observed_exposures=exp_counts.get(variant, 0),
                observed_redemptions=red_counts.get(variant, 0),
            )
            for variant, ratio in sorted(latest_ratios.items())
        ]
        naive_srm = srm_svc.evaluate_observations(
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            observations=naive_observations,
        )

        aware_srm = ramp.evaluate_version_aware_event_srm(LAYER_ID, EXPERIMENT_ID)
        cohort_srm = ramp.evaluate_cohort_srm(LAYER_ID, EXPERIMENT_ID)
        attribution = ramp.attribute_event_ledger(LAYER_ID, EXPERIMENT_ID)
        audit = ramp.reconcile_ramp(LAYER_ID, EXPERIMENT_ID)

        final_verdict = verdict_svc.evaluate_and_issue_verdict(
            layer_id=LAYER_ID, auto_enforce_breaker=True
        )
        ledgers = verdict_svc.list_verdicts(LAYER_ID)

        return {
            "mode": "ramp_demo",
            "layer_id": LAYER_ID,
            "experiment_id": EXPERIMENT_ID,
            "timeline_ts": {"v1_effective": T0, "v2_effective": t1, "v3_effective": t2},
            "ratio_versions": [snap.to_dict() for snap in ramp.list_ratio_versions(LAYER_ID)],
            "counts": {
                "gray_cohort_users": GRAY_USERS,
                "scale_cohort_users": SCALE_USERS,
                "full_cohort_users": FULL_USERS,
                "reassigned_gray_users": REASSIGNED_GRAY,
                "events_ingested": len(events),
                "switch_receipts": len(switch_records),
                "attributed_events": attribution["attributed_count"],
                "reattributed_events": attribution["reattributed_count"],
            },
            "switch_sample": switch_records[:10],
            "naive_latest_ratio_srm": naive_srm.to_dict(),
            "version_aware_event_srm": aware_srm.to_dict(),
            "cohort_enrollment_srm": cohort_srm.to_dict(),
            "segment_arm_counts": attribution["arm_counts"],
            "early_v1_verdict": {
                "verdict_id": early_verdict.verdict_id,
                "topology_version": early_verdict.topology_version,
                "decision": early_verdict.decision,
                "breaker_state": early_verdict.breaker_state,
                "reconciliation_ok": early_verdict.reconciliation_ok,
            },
            "final_verdict": final_verdict.to_dict(),
            "ramp_reconciliation": audit.to_dict(),
            "verdict_ledger": [
                {
                    "verdict_id": item.get("verdict_id"),
                    "topology_version": item.get("topology_version"),
                    "decision": item.get("decision"),
                    "validity": item.get("validity"),
                    "superseded_by_version": item.get("superseded_by_version"),
                }
                for item in ledgers
            ],
        }
    finally:
        store.close()
