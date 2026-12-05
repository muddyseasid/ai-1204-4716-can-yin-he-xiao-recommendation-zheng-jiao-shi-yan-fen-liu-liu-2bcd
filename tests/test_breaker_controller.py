"""Unit tests for M6 breaker_controller (TRAP-26 and SQLite WAL control fallback)."""

from __future__ import annotations

import unittest

from coupon_ab_breaker.breaker_controller import BreakerControllerService
from coupon_ab_breaker.core.exp_store import ExperimentStore, OptimisticLockError
from coupon_ab_breaker.cuped_estimator import CupedEstimatorService, RedemptionEventRecord
from coupon_ab_breaker.layer_topology import (
    LayerTopologyService,
    LayerUpdateRequest,
    VariantWeightSpec,
)
from coupon_ab_breaker.srm_watchdog import ArmTrafficObservation, SRMWatchdogService


class TestBreakerController(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.topology = LayerTopologyService(self.store)
        self.topology.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_brk",
                layer_name="breaker_test_layer",
                domain_id="dining_home",
                salt="salt_brk_01",
                experiment_start_ts=1735689600,
                variants=(
                    VariantWeightSpec("exp_brk", "control", 0.5, is_control=True),
                    VariantWeightSpec("exp_brk", "treatment_brk", 0.5),
                ),
            )
        )
        self.srm = SRMWatchdogService(self.store)
        self.cuped = CupedEstimatorService(self.store)
        self.breaker = BreakerControllerService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_srm_breach_automatically_trips_breaker_to_open(self) -> None:
        srm_rep = self.srm.evaluate_observations(
            "layer_brk",
            "exp_brk",
            [
                ArmTrafficObservation("control", 0.5, 800, 200),
                ArmTrafficObservation("treatment_brk", 0.5, 200, 50),
            ],
        )
        decision = self.breaker.evaluate_and_enforce(layer_id="layer_brk", srm_report=srm_rep)
        self.assertTrue(decision.transitioned)
        self.assertEqual(decision.previous_state, "CLOSED")
        self.assertEqual(decision.new_state, "OPEN")
        self.assertEqual(decision.triggered_by, "SRM_BREACH_TRIP")
        self.assertEqual(decision.snapshot.fallback_variant, "control")
        self.assertEqual(decision.snapshot.version, 2)

    def test_redemption_degradation_trips_breaker_even_when_srm_is_healthy(self) -> None:
        start = 1735689600
        srm_ok = self.srm.evaluate_observations(
            "layer_brk",
            "exp_brk",
            [
                ArmTrafficObservation("control", 0.5, 500, 150),
                ArmTrafficObservation("treatment_brk", 0.5, 500, 100),
            ],
        )
        events = []
        for i in range(60):
            uid = f"u_{i}"
            var = "control" if i % 2 == 0 else "treatment_brk"
            val = 1000.0 if var == "control" else 800.0
            events.append(
                RedemptionEventRecord(
                    f"ev_{i}", "layer_brk", "exp_brk", uid, var, start + 100 + i,
                    start + i, True, val, 1, 0.8, "exp"
                )
            )
        cuped_rep = self.cuped.evaluate_events(
            layer_id="layer_brk",
            experiment_id="exp_brk",
            experiment_start_ts=start,
            events=events,
            control_variant="control",
            treatment_variant="treatment_brk",
        )
        decision = self.breaker.evaluate_and_enforce(
            layer_id="layer_brk", srm_report=srm_ok, cuped_report=cuped_rep
        )
        self.assertEqual(decision.new_state, "OPEN")
        self.assertEqual(decision.triggered_by, "REDEMPTION_DEGRADATION_TRIP")

    def test_trap26_breaker_manual_transition_rejects_stale_version(self) -> None:
        """TRAP-26: concurrent stale breaker state mutation must fail with OptimisticLockError."""
        snap1 = self.breaker.get_snapshot("layer_brk")
        self.assertEqual(snap1.version, 1)

        tripped = self.breaker.manual_transition(
            layer_id="layer_brk",
            target_state="OPEN",
            reason_code="MANUAL_TRIP",
            reason_detail="ops emergency stop",
            expected_version=1,
        )
        self.assertEqual(tripped.snapshot.version, 2)

        with self.assertRaises(OptimisticLockError):
            self.breaker.manual_transition(
                layer_id="layer_brk",
                target_state="HALF_OPEN",
                reason_code="STALE_PROBE",
                reason_detail="using stale version 1",
                expected_version=1,
            )

    def test_illegal_direct_open_to_closed_transition_raises_value_error(self) -> None:
        self.breaker.manual_transition(
            layer_id="layer_brk",
            target_state="OPEN",
            reason_code="MANUAL_TRIP",
            reason_detail="trip first",
            expected_version=1,
        )
        with self.assertRaises(ValueError):
            self.breaker.manual_transition(
                layer_id="layer_brk",
                target_state="CLOSED",
                reason_code="SKIP_HALF_OPEN",
                reason_detail="must go through HALF_OPEN",
                expected_version=2,
            )

    def test_half_open_probe_restores_closed_when_guardrails_pass(self) -> None:
        self.breaker.manual_transition(
            layer_id="layer_brk",
            target_state="OPEN",
            reason_code="MANUAL_TRIP",
            reason_detail="trip",
            expected_version=1,
        )
        self.breaker.manual_transition(
            layer_id="layer_brk",
            target_state="HALF_OPEN",
            reason_code="CANARY_PROBE",
            reason_detail="probe recovery",
            expected_version=2,
        )
        healthy_srm = self.srm.evaluate_observations(
            "layer_brk",
            "exp_brk",
            [
                ArmTrafficObservation("control", 0.5, 505, 120),
                ArmTrafficObservation("treatment_brk", 0.5, 495, 130),
            ],
        )
        restored = self.breaker.evaluate_and_enforce(layer_id="layer_brk", srm_report=healthy_srm)
        self.assertTrue(restored.transitioned)
        self.assertEqual(restored.previous_state, "HALF_OPEN")
        self.assertEqual(restored.new_state, "CLOSED")
        self.assertEqual(restored.triggered_by, "HALF_OPEN_PROBE_PASSED")

    def test_healthy_signals_keep_closed_without_spurious_version_bump(self) -> None:
        healthy_srm = self.srm.evaluate_observations(
            "layer_brk",
            "exp_brk",
            [
                ArmTrafficObservation("control", 0.5, 502, 120),
                ArmTrafficObservation("treatment_brk", 0.5, 498, 125),
            ],
        )
        before_v = self.breaker.get_snapshot("layer_brk").version
        decision = self.breaker.evaluate_and_enforce(layer_id="layer_brk", srm_report=healthy_srm)
        self.assertFalse(decision.transitioned)
        self.assertEqual(decision.new_state, "CLOSED")
        self.assertEqual(decision.snapshot.version, before_v)


if __name__ == "__main__":
    unittest.main()
