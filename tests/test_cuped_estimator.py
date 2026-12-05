"""Unit tests for M5 cuped_estimator (TRAP-32, TRAP-42, TRAP-50)."""

from __future__ import annotations

import math
import unittest

from coupon_ab_breaker.core.exp_store import ExperimentStore
from coupon_ab_breaker.cuped_estimator import (
    CupedEstimatorService,
    RedemptionEventRecord,
)


class TestCupedEstimator(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.svc = CupedEstimatorService(self.store)
        self.start_ts = 1735689600

    def tearDown(self) -> None:
        self.store.close()

    def test_cuped_reduces_variance_with_correlated_pre_experiment_history(self) -> None:
        events: list[RedemptionEventRecord] = []
        for i in range(1, 81):
            uid = f"u_{i:03d}"
            base = 1000.0 + (i % 20) * 250.0
            variant = "control" if i % 2 == 0 else "treatment"
            lift = 120.0 if variant == "treatment" else 0.0
            events.append(
                RedemptionEventRecord(
                    f"pre_{i}", "l1", "e1", uid, "control", self.start_ts - 3600,
                    self.start_ts - 4000, True, base, 1, 0.7, "pre"
                )
            )
            events.append(
                RedemptionEventRecord(
                    f"exp_{i}", "l1", "e1", uid, variant, self.start_ts + 3600,
                    self.start_ts + 3000, True, base * 0.95 + lift + ((i % 3) - 1) * 15.0,
                    1, 0.7, "exp"
                )
            )

        report = self.svc.evaluate_events(
            layer_id="l1",
            experiment_id="e1",
            experiment_start_ts=self.start_ts,
            events=events,
        )
        self.assertEqual(report.cuped_status, "CUPED_OK")
        self.assertGreater(report.variance_reduction_ratio, 0.90)
        self.assertLess(report.cuped_variance, report.raw_variance * 0.1)
        self.assertAlmostEqual(report.cuped_uplift, 120.0, delta=10.0)

    def test_trap32_welford_handles_large_offset_without_catastrophic_cancellation(self) -> None:
        """TRAP-32: large offset (1e9 + small delta) keeps accurate variance and theta without NaN."""
        offset = 1_000_000_000.0
        events: list[RedemptionEventRecord] = []
        for i in range(40):
            uid = f"big_{i}"
            delta = float((i % 5) - 2)
            variant = "control" if i % 2 == 0 else "treatment"
            events.append(
                RedemptionEventRecord(
                    f"pre_{i}", "l_big", "e_big", uid, "control", self.start_ts - 600,
                    self.start_ts - 700, True, offset + delta, 1, 0.8, "pre"
                )
            )
            events.append(
                RedemptionEventRecord(
                    f"exp_{i}", "l_big", "e_big", uid, variant, self.start_ts + 600,
                    self.start_ts + 500, True,
                    offset + 2.0 * delta + (1.5 if variant == "treatment" else 0.0),
                    1, 0.8, "exp"
                )
            )
        report = self.svc.evaluate_events(
            layer_id="l_big",
            experiment_id="e_big",
            experiment_start_ts=self.start_ts,
            events=events,
        )
        self.assertEqual(report.cuped_status, "CUPED_OK")
        self.assertFalse(math.isnan(report.theta))
        self.assertAlmostEqual(report.theta, 2.0, delta=0.05)
        self.assertAlmostEqual(report.cuped_uplift, 1.5, delta=0.1)

    def test_trap32_constant_covariate_zero_variance_falls_back_safely(self) -> None:
        """TRAP-32: constant pre-experiment covariate yields theta=0.0 and ZERO_VARIANCE_FALLBACK."""
        events: list[RedemptionEventRecord] = []
        for i in range(20):
            uid = f"const_{i}"
            variant = "control" if i % 2 == 0 else "treatment"
            events.append(
                RedemptionEventRecord(
                    f"pre_{i}", "l_c", "e_c", uid, "control", self.start_ts - 100,
                    self.start_ts - 200, True, 500.0, 1, 0.6, "pre"
                )
            )
            events.append(
                RedemptionEventRecord(
                    f"exp_{i}", "l_c", "e_c", uid, variant, self.start_ts + 100,
                    self.start_ts + 50, True, 600.0 if variant == "treatment" else 500.0,
                    1, 0.6, "exp"
                )
            )
        report = self.svc.evaluate_events(
            layer_id="l_c",
            experiment_id="e_c",
            experiment_start_ts=self.start_ts,
            events=events,
        )
        self.assertEqual(report.cuped_status, "ZERO_VARIANCE_FALLBACK")
        self.assertEqual(report.theta, 0.0)
        self.assertFalse(math.isnan(report.cuped_uplift))
        self.assertAlmostEqual(report.cuped_uplift, 100.0, places=4)

    def test_trap42_pit_covariate_unaffected_by_mutating_post_start_records(self) -> None:
        """TRAP-42: mutating or injecting records with event_ts >= start_ts never alters PIT covariates."""
        base_events = [
            RedemptionEventRecord(
                "pre_1", "l_pit", "e_pit", "u1", "control", self.start_ts - 1,
                self.start_ts - 10, True, 320.0, 1, 0.8, "pre"
            ),
            RedemptionEventRecord(
                "exp_1", "l_pit", "e_pit", "u1", "control", self.start_ts,
                self.start_ts - 5, True, 450.0, 1, 0.8, "exp"
            ),
        ]
        mutated_events = list(base_events) + [
            # Poisoned record at exact experiment_start_ts tagged as phase="pre"
            RedemptionEventRecord(
                "poison_at_start", "l_pit", "e_pit", "u1", "control", self.start_ts,
                self.start_ts, True, 888888.0, 1, 0.8, "pre"
            ),
            # Poisoned record after experiment_start_ts tagged as phase="pre"
            RedemptionEventRecord(
                "poison_future", "l_pit", "e_pit", "u1", "treatment", self.start_ts + 7200,
                self.start_ts + 7000, True, 999999.0, 1, 0.8, "pre"
            ),
        ]
        cov_before = self.svc.extract_pit_covariates(base_events, self.start_ts)
        cov_after = self.svc.extract_pit_covariates(mutated_events, self.start_ts)
        self.assertEqual(cov_before, cov_after)
        self.assertEqual(cov_after["u1"], 320.0)

    def test_trap50_ips_exposes_position_bias_false_lift_anti_naive(self) -> None:
        """TRAP-50: treatment biased to slot 1 looks positive naively, but SNIPS reveals true negative lift."""
        events: list[RedemptionEventRecord] = []
        # Control: 20 slot-1 (prop=0.80, 40% CTR -> 8) + 80 slot-4 (prop=0.20, 20% CTR -> 16)
        # Naive control = 0.24; SNIPS control = 90/425 = 0.211765
        for i in range(20):
            events.append(
                RedemptionEventRecord(
                    f"c1_{i}", "l_ips", "e_ips", f"c_{i}", "control", self.start_ts + 10 + i,
                    self.start_ts + i, i < 8, 1.0 if i < 8 else 0.0, 1, 0.80, "exp"
                )
            )
        for i in range(80):
            events.append(
                RedemptionEventRecord(
                    f"c4_{i}", "l_ips", "e_ips", f"c_{20 + i}", "control", self.start_ts + 100 + i,
                    self.start_ts + 90 + i, i < 16, 1.0 if i < 16 else 0.0, 4, 0.20, "exp"
                )
            )
        # Treatment: 80 slot-1 (prop=0.80, 35% CTR -> 28) + 20 slot-4 (prop=0.20, 0% CTR -> 0)
        # Naive treatment = 0.28 (+0.04 fake lift!); SNIPS treatment = 35/200 = 0.175 (-0.036765 true drop!)
        for i in range(80):
            events.append(
                RedemptionEventRecord(
                    f"t1_{i}", "l_ips", "e_ips", f"t_{i}", "treatment", self.start_ts + 300 + i,
                    self.start_ts + 290 + i, i < 28, 1.0 if i < 28 else 0.0, 1, 0.80, "exp"
                )
            )
        for i in range(20):
            events.append(
                RedemptionEventRecord(
                    f"t4_{i}", "l_ips", "e_ips", f"t_{80 + i}", "treatment", self.start_ts + 500 + i,
                    self.start_ts + 490 + i, False, 0.0, 4, 0.20, "exp"
                )
            )

        ips = self.svc.evaluate_ips_only(events, self.start_ts, "control", "treatment")
        self.assertEqual(ips.status_code, "IPS_OK")
        self.assertGreater(ips.naive_uplift, 0.03)
        self.assertLess(ips.ips_uplift, -0.03)
        self.assertGreater(ips.position_bias_delta, 0.06)

    def test_empty_treatment_group_returns_explicit_empty_status(self) -> None:
        only_ctrl = [
            RedemptionEventRecord(
                "only_c", "l_e", "e_e", "u1", "control", self.start_ts + 10,
                self.start_ts, True, 100.0, 1, 0.7, "exp"
            )
        ]
        report = self.svc.evaluate_events(
            layer_id="l_e",
            experiment_id="e_e",
            experiment_start_ts=self.start_ts,
            events=only_ctrl,
        )
        self.assertEqual(report.cuped_status, "EMPTY_VARIANT_GROUP")
        self.assertEqual(report.ips_report.status_code, "INSUFFICIENT_ARM_EVENTS")


if __name__ == "__main__":
    unittest.main()
