"""Unit tests for M4 srm_watchdog (TRAP-43 and chi-square SRM detection)."""

from __future__ import annotations

import math
import unittest

from coupon_ab_breaker.core.exp_store import ExperimentStore
from coupon_ab_breaker.layer_topology import (
    LayerTopologyService,
    LayerUpdateRequest,
    VariantWeightSpec,
)
from coupon_ab_breaker.srm_watchdog import ArmTrafficObservation, SRMWatchdogService


class TestSRMWatchdog(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.svc = SRMWatchdogService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_balanced_split_passes_srm_check(self) -> None:
        report = self.svc.evaluate_observations(
            layer_id="layer_a",
            experiment_id="exp_a",
            observations=[
                ArmTrafficObservation("control", 0.5, 5020, 1255),
                ArmTrafficObservation("treatment", 0.5, 4980, 1345),
            ],
        )
        self.assertFalse(report.srm_detected)
        self.assertEqual(report.status_code, "SRM_OK")
        self.assertGreater(report.p_value, 0.5)
        self.assertEqual(report.degrees_of_freedom, 1)

    def test_severe_imbalance_triggers_srm_detected(self) -> None:
        report = self.svc.evaluate_observations(
            layer_id="layer_b",
            experiment_id="exp_b",
            observations=[
                ArmTrafficObservation("control", 0.5, 5600, 1100),
                ArmTrafficObservation("treatment", 0.5, 4400, 900),
            ],
        )
        self.assertTrue(report.srm_detected)
        self.assertEqual(report.status_code, "SRM_DETECTED")
        self.assertLess(report.p_value, 1e-10)

    def test_trap43_empty_traffic_returns_explicit_empty_state_no_div_zero(self) -> None:
        """TRAP-43: zero total exposures returns EMPTY_TRAFFIC instead of 0/0 or NaN."""
        report = self.svc.evaluate_observations(
            layer_id="layer_empty",
            experiment_id="exp_empty",
            observations=[
                ArmTrafficObservation("control", 0.5, 0, 0),
                ArmTrafficObservation("treatment", 0.5, 0, 0),
            ],
        )
        self.assertFalse(report.srm_detected)
        self.assertEqual(report.status_code, "EMPTY_TRAFFIC")
        self.assertFalse(math.isnan(report.p_value))
        self.assertFalse(math.isnan(report.chi_square_stat))
        for arm in report.arm_details:
            self.assertIsNone(arm.redemption_rate)
            self.assertEqual(arm.status_code, "EMPTY_EXPOSURE_BUCKET")

    def test_trap43_zero_conversion_buckets_report_explicit_code(self) -> None:
        """TRAP-43: all-negative/zero-conversion arms return ZERO_CONVERSION cleanly."""
        report = self.svc.evaluate_observations(
            layer_id="layer_zero_conv",
            experiment_id="exp_zero_conv",
            observations=[
                ArmTrafficObservation("control", 0.5, 300, 0),
                ArmTrafficObservation("treatment", 0.5, 300, 0),
            ],
        )
        self.assertFalse(report.srm_detected)
        self.assertEqual(report.status_code, "SRM_OK_ZERO_CONVERSION")
        for arm in report.arm_details:
            self.assertEqual(arm.redemption_rate, 0.0)
            self.assertEqual(arm.status_code, "ZERO_CONVERSION")

    def test_trap43_traffic_leaking_into_zero_expected_bucket_avoids_div_zero(self) -> None:
        """TRAP-43: non-zero traffic in a 0%-quota bucket triggers SRM_ZERO_QUOTA_LEAK safely."""
        report = self.svc.evaluate_observations(
            layer_id="layer_leak",
            experiment_id="exp_leak",
            observations=[
                ArmTrafficObservation("control", 1.0, 500, 100),
                ArmTrafficObservation("paused_arm", 0.0, 25, 5),
            ],
        )
        self.assertTrue(report.srm_detected)
        self.assertEqual(report.status_code, "SRM_ZERO_QUOTA_LEAK")
        self.assertEqual(report.p_value, 0.0)

    def test_evaluate_layer_from_store_reads_only_experiment_phase_events(self) -> None:
        topology = LayerTopologyService(self.store)
        topology.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_store_srm",
                layer_name="store_srm",
                domain_id="dining_home",
                salt="salt_store_srm",
                experiment_start_ts=10000,
                variants=(
                    VariantWeightSpec("exp_s", "control", 0.5, is_control=True),
                    VariantWeightSpec("exp_s", "treat", 0.5),
                ),
            )
        )
        events = []
        # Pre-experiment events (all control) must NOT pollute SRM count
        for i in range(150):
            events.append(
                {
                    "event_id": f"pre_{i}",
                    "layer_id": "layer_store_srm",
                    "experiment_id": "exp_s",
                    "user_id": f"u_{i}",
                    "variant_id": "control",
                    "event_ts": 5000 + i,
                    "redeemed": True,
                    "gmv_cents": 1000.0,
                    "phase": "pre",
                }
            )
        # Experiment-phase events are perfectly balanced 100 vs 100
        for i in range(200):
            events.append(
                {
                    "event_id": f"exp_{i}",
                    "layer_id": "layer_store_srm",
                    "experiment_id": "exp_s",
                    "user_id": f"u_{i}",
                    "variant_id": "control" if i % 2 == 0 else "treat",
                    "event_ts": 10000 + i,
                    "redeemed": (i % 4 == 0),
                    "gmv_cents": 1000.0 if (i % 4 == 0) else 0.0,
                    "phase": "exp",
                }
            )
        self.store.append_redemption_events(events)
        report = self.svc.evaluate_layer_from_store("layer_store_srm")
        self.assertEqual(report.total_exposures, 200)
        self.assertFalse(report.srm_detected)
        self.assertEqual(report.status_code, "SRM_OK")


if __name__ == "__main__":
    unittest.main()
