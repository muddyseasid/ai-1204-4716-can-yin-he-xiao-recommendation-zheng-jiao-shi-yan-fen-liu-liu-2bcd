"""Unit tests for M7 exp_verdict (reconciliation, propagation audit, and verdict ledger)."""

from __future__ import annotations

import unittest

from coupon_ab_breaker.core.exp_store import ExperimentStore
from coupon_ab_breaker.cuped_estimator import CupedEstimatorService
from coupon_ab_breaker.exp_verdict import ExpVerdictService
from coupon_ab_breaker.layer_topology import (
    LayerTopologyService,
    LayerUpdateRequest,
    VariantWeightSpec,
)


class TestExpVerdict(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.start_ts = 1735689600
        self.topology = LayerTopologyService(self.store)
        self.cuped = CupedEstimatorService(self.store)
        self.verdict_svc = ExpVerdictService(self.store)
        self.topology.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_verdict",
                layer_name="verdict_layer",
                domain_id="dining_home",
                salt="salt_verdict_01",
                experiment_start_ts=self.start_ts,
                variants=(
                    VariantWeightSpec("exp_v", "control", 0.5, is_control=True),
                    VariantWeightSpec("exp_v", "treatment_v", 0.5),
                ),
            )
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_healthy_positive_experiment_issues_release_approved_verdict(self) -> None:
        events = []
        for i in range(1, 141):
            uid = f"ok_u_{i}"
            var = "control" if i % 2 == 0 else "treatment_v"
            base = 1000.0 + (i % 10) * 100.0
            events.append(
                {
                    "event_id": f"pre_{i}",
                    "layer_id": "layer_verdict",
                    "experiment_id": "exp_v",
                    "user_id": uid,
                    "variant_id": "control",
                    "event_ts": self.start_ts - 3600,
                    "redeemed": True,
                    "gmv_cents": base,
                    "slot_position": 1,
                    "propensity": 0.7,
                    "phase": "pre",
                }
            )
            redeemed = (i % 4 != 0) if var == "treatment_v" else (i % 2 == 0)
            events.append(
                {
                    "event_id": f"exp_{i}",
                    "layer_id": "layer_verdict",
                    "experiment_id": "exp_v",
                    "user_id": uid,
                    "variant_id": var,
                    "event_ts": self.start_ts + 1000 + i,
                    "redeemed": redeemed,
                    "gmv_cents": (base + 300.0) if (var == "treatment_v" and redeemed) else (base if redeemed else 0.0),
                    "slot_position": 1,
                    "propensity": 0.7,
                    "phase": "exp",
                }
            )
        self.cuped.ingest_events(events)

        verdict = self.verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_verdict",
            probe_user_ids=["probe_1", "probe_2", "probe_3"],
        )
        self.assertEqual(verdict.decision, "RELEASE_APPROVED")
        self.assertEqual(verdict.breaker_state, "CLOSED")
        self.assertTrue(verdict.reconciliation_ok)
        self.assertEqual(len(verdict.audit_checksum), 24)
        self.assertEqual(len(self.verdict_svc.list_verdicts("layer_verdict")), 1)

    def test_srm_breach_verdict_trips_breaker_and_proves_probe_fallback(self) -> None:
        events = []
        for i in range(1, 161):
            var = "control" if i <= 125 else "treatment_v"
            events.append(
                {
                    "event_id": f"srm_e_{i}",
                    "layer_id": "layer_verdict",
                    "experiment_id": "exp_v",
                    "user_id": f"srm_u_{i}",
                    "variant_id": var,
                    "event_ts": self.start_ts + 500 + i,
                    "redeemed": (i % 3 == 0),
                    "gmv_cents": 1500.0 if (i % 3 == 0) else 0.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                    "phase": "exp",
                }
            )
        self.cuped.ingest_events(events)

        verdict = self.verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_verdict",
            probe_user_ids=[f"post_trip_{i}" for i in range(15)],
        )
        self.assertEqual(verdict.decision, "CIRCUIT_TRIPPED_FALLBACK")
        self.assertEqual(verdict.breaker_state, "OPEN")
        self.assertTrue(verdict.reconciliation_ok)
        self.assertTrue(verdict.reconciliation.breaker_propagation_ok)
        self.assertEqual(verdict.reconciliation.open_breaker_violations, 0)
        self.assertEqual(verdict.reconciliation.receipt_count, 15)

    def test_reconciliation_catches_open_breaker_propagation_violation(self) -> None:
        self.store.save_breaker_state(
            layer_id="layer_verdict",
            state="OPEN",
            fallback_variant="control",
            reason_code="MANUAL_TRIP",
            reason_detail="open breaker",
            srm_p_value=0.0001,
            uplift_delta=-0.1,
            expected_version=1,
        )
        # Inject a rogue receipt that routed to treatment_v AFTER breaker_version=2 OPEN
        self.store.record_assignment_receipt(
            {
                "receipt_id": "rogue_rcpt_01",
                "request_id": "req_rogue",
                "user_id": "u_rogue",
                "layer_id": "layer_verdict",
                "experiment_id": "exp_v",
                "variant_id": "treatment_v",
                "bucket_id": 7500,
                "topology_version": 1,
                "topology_hash": self.topology.get_layer("layer_verdict").topology_hash,  # type: ignore[union-attr]
                "breaker_state": "OPEN",
                "breaker_version": 2,
                "forced_control_fallback": False,
                "matched_rule_id": None,
                "reason_code": "ROGUE_BYPASS",
            }
        )
        verdict = self.verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_verdict",
            auto_enforce_breaker=False,
        )
        self.assertFalse(verdict.reconciliation_ok)
        self.assertEqual(verdict.reconciliation.open_breaker_violations, 1)
        self.assertEqual(verdict.decision, "AUDIT_RECONCILIATION_FAILED")

    def test_empty_traffic_layer_issues_degraded_empty_state_verdict(self) -> None:
        verdict = self.verdict_svc.evaluate_and_issue_verdict(layer_id="layer_verdict")
        self.assertEqual(verdict.decision, "DEGRADED_EMPTY_STATE")
        self.assertEqual(verdict.srm_status, "EMPTY_TRAFFIC")
        self.assertTrue(verdict.reconciliation_ok)

    def test_verdict_checksum_is_deterministic_for_identical_state(self) -> None:
        v1 = self.verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_verdict", persist_verdict=False
        )
        v2 = self.verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_verdict", persist_verdict=False
        )
        self.assertEqual(v1.verdict_id, v2.verdict_id)
        self.assertEqual(v1.audit_checksum, v2.audit_checksum)

    def test_unknown_layer_raises_key_error_on_verdict(self) -> None:
        with self.assertRaises(KeyError):
            self.verdict_svc.evaluate_and_issue_verdict(layer_id="missing_layer")


if __name__ == "__main__":
    unittest.main()
