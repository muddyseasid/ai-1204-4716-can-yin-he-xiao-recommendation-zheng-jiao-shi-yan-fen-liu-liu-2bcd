"""Tests for M8 ramp_rollout: versioned ratios, receipted group switches, cohort SRM,
verdict invalidation, and receipt/verdict reconciliation (TRAP-55..TRAP-58)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from coupon_ab_breaker.cli import main as cli_main
from coupon_ab_breaker.core.exp_store import ExperimentStore, OptimisticLockError
from coupon_ab_breaker.exp_verdict import ExpVerdictService
from coupon_ab_breaker.mutex_arbiter.contracts import TargetingRule, TrafficContext
from coupon_ab_breaker.ortho_hasher.hash_router import compute_sha256_bucket
from coupon_ab_breaker.ramp_rollout import RampRolloutService
from coupon_ab_breaker.ramp_rollout.demo import LAYER_ID as RAMP_DEMO_LAYER
from coupon_ab_breaker.server import AppContainer, dispatch_request
from coupon_ab_breaker.srm_watchdog import ArmTrafficObservation, SRMWatchdogService

T0 = 1735689600
DAY = 86400
LAYER = "layer_ramp_test"
EXP = "exp_ramp_test"
SALT = "salt_ramp_test_01"
CONTROL = "control"
TREAT = "treatment_coupon"


def ramp_payload(cw: float, tw: float, *, expected_version: int | None = None) -> dict:
    payload = {
        "layer_id": LAYER,
        "layer_name": "ramp_test_layer",
        "domain_id": "dining_coupon_default",
        "salt": SALT,
        "experiment_start_ts": T0,
        "total_buckets": 10000,
        "variants": [
            {"experiment_id": EXP, "variant_id": CONTROL, "weight": cw, "is_control": True},
            {"experiment_id": EXP, "variant_id": TREAT, "weight": tw},
        ],
    }
    if expected_version is not None:
        payload["expected_version"] = expected_version
    return payload


def find_moving_user(*, low: int = 5000, high: int = 9000, prefix: str = "mover") -> str:
    """Find a user whose fixed hash bucket lies in the v1-control/v2-treatment shift band."""
    for i in range(5000):
        uid = f"{prefix}_{i:04d}"
        bucket = compute_sha256_bucket(uid, LAYER, SALT, 10000)
        if low <= bucket < high:
            return uid
    raise RuntimeError("no moving user found in candidate range")


class RampVersioningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.ramp = RampRolloutService(self.store)
        self.verdict_svc = ExpVerdictService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_trap57_every_ratio_round_is_persisted_as_immutable_version(self) -> None:
        """TRAP-57: each ratio round keeps its own allocations/effective time forever."""
        out_v1 = self.ramp.publish_ratio_version(
            ramp_payload(9.0, 1.0),
            ramp_round=1,
            reason="GRAY_10",
            effective_ts=T0,
            now_ts=T0,
        )
        self.assertEqual(out_v1.snapshot.version, 1)
        self.assertEqual(out_v1.snapshot.expected_ratios(EXP), {CONTROL: 0.9, TREAT: 0.1})
        v1_alloc = {a.variant_id: a for a in out_v1.snapshot.allocations}
        self.assertEqual(v1_alloc[CONTROL].bucket_count, 9000)
        self.assertEqual((v1_alloc[CONTROL].start_bucket, v1_alloc[CONTROL].end_bucket), (0, 9000))
        self.assertEqual(v1_alloc[TREAT].bucket_count, 1000)

        out_v2 = self.ramp.publish_ratio_version(
            ramp_payload(1.0, 1.0, expected_version=1),
            expected_version=1,
            ramp_round=2,
            reason="SCALE_50",
            effective_ts=T0 + DAY,
            now_ts=T0 + DAY,
        )
        self.assertEqual(out_v2.snapshot.version, 2)
        self.assertEqual(out_v2.snapshot.expected_ratios(EXP), {CONTROL: 0.5, TREAT: 0.5})

        versions = self.ramp.list_ratio_versions(LAYER)
        self.assertEqual([v.version for v in versions], [1, 2])
        # The v1 snapshot is untouched by the v2 reallocation (no in-place bucket edit).
        v1_stored = self.ramp.get_ratio_version(LAYER, 1)
        self.assertIsNotNone(v1_stored)
        self.assertEqual(v1_stored.expected_ratios(EXP), {CONTROL: 0.9, TREAT: 0.1})
        v1_stored_alloc = {a.variant_id: a for a in v1_stored.allocations}  # type: ignore[union-attr]
        self.assertEqual(v1_stored_alloc[CONTROL].end_bucket, 9000)
        self.assertEqual(v1_stored.effective_ts, T0)  # type: ignore[union-attr]
        self.assertEqual(versions[1].effective_ts, T0 + DAY)

        # Stale optimistic-lock update is rejected (TRAP-26 extended to ramp).
        with self.assertRaises(OptimisticLockError):
            self.ramp.publish_ratio_version(
                ramp_payload(1.0, 4.0, expected_version=99),
                expected_version=99,
                ramp_round=3,
                effective_ts=T0 + 2 * DAY,
            )
        self.assertEqual(len(self.ramp.list_ratio_versions(LAYER)), 2)
        # Snapshots are JSON-serializable for API/audit payloads.
        json.dumps(versions[0].to_dict(), ensure_ascii=False)

    def test_trap57_publishing_new_ratio_invalidates_prior_verdicts(self) -> None:
        """TRAP-57: after a weight change old verdict ledgers are marked SUPERSEDED."""
        self.ramp.publish_ratio_version(
            ramp_payload(0.5, 0.5), effective_ts=T0, now_ts=T0
        )
        old_verdict = self.verdict_svc.evaluate_and_issue_verdict(
            layer_id=LAYER, auto_enforce_breaker=False
        )
        self.assertEqual(old_verdict.topology_version, 1)
        self.assertEqual(len(self.verdict_svc.list_verdicts(LAYER)), 1)
        self.assertEqual(self.verdict_svc.list_verdicts(LAYER)[0]["validity"], "VALID")

        publish_out = self.ramp.publish_ratio_version(
            ramp_payload(0.2, 0.8, expected_version=1),
            expected_version=1,
            ramp_round=2,
            effective_ts=T0 + DAY,
        )
        self.assertEqual(publish_out.superseded_verdicts, 1)

        ledgers = self.verdict_svc.list_verdicts(LAYER)
        self.assertEqual(len(ledgers), 1)
        self.assertEqual(ledgers[0]["validity"], "SUPERSEDED")
        self.assertEqual(ledgers[0]["superseded_by_version"], 2)

        new_verdict = self.verdict_svc.evaluate_and_issue_verdict(
            layer_id=LAYER, auto_enforce_breaker=False
        )
        self.assertEqual(new_verdict.topology_version, 2)
        self.assertNotEqual(new_verdict.verdict_id, old_verdict.verdict_id)
        ledgers = self.verdict_svc.list_verdicts(LAYER)
        by_version = {item["topology_version"]: item for item in ledgers}
        self.assertEqual(by_version[1]["validity"], "SUPERSEDED")
        self.assertEqual(by_version[2]["validity"], "VALID")


class GroupSwitchReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.ramp = RampRolloutService(self.store)
        self.mover = find_moving_user()
        self.ramp.publish_ratio_version(
            ramp_payload(9.0, 1.0), effective_ts=T0, now_ts=T0
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_trap56_switch_leaves_receipt_timestamp_and_half_open_segments(self) -> None:
        """TRAP-56: a boundary move produces a switch receipt; segments bound event attribution."""
        t_enroll = T0 + 1000
        first = self.ramp.assign_cohort(
            TrafficContext(
                request_id="req_enroll_mover",
                user_id=self.mover,
                layer_id=LAYER,
                request_ts=t_enroll,
            )
        )
        self.assertIsNone(first.switch)
        self.assertEqual(first.cohort.enrollment_variant, CONTROL)
        self.assertEqual(first.cohort.enrollment_ratio_version, 1)

        # Pre-switch exposure/redemption under the old arm.
        self.store.append_redemption_events(
            [
                {
                    "event_id": "ev_pre_switch",
                    "layer_id": LAYER,
                    "experiment_id": EXP,
                    "user_id": self.mover,
                    "variant_id": CONTROL,
                    "event_ts": T0 + 2000,
                    "impression_ts": T0 + 1900,
                    "redeemed": True,
                    "gmv_cents": 5200.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                    "phase": "exp",
                }
            ]
        )

        t_switch = T0 + DAY + 1000
        self.ramp.publish_ratio_version(
            ramp_payload(1.0, 1.0, expected_version=1),
            expected_version=1,
            ramp_round=2,
            effective_ts=T0 + DAY,
            now_ts=T0 + DAY,
        )
        second = self.ramp.assign_cohort(
            TrafficContext(
                request_id="req_switch_mover",
                user_id=self.mover,
                layer_id=LAYER,
                request_ts=t_switch,
            )
        )
        self.assertIsNotNone(second.switch, "bucket boundary move must be receipted")
        sw = second.switch
        assert sw is not None
        self.assertEqual(sw.user_id, self.mover)
        self.assertEqual((sw.from_variant, sw.to_variant), (CONTROL, TREAT))
        self.assertEqual((sw.from_ratio_version, sw.to_ratio_version), (1, 2))
        self.assertEqual(sw.switch_ts, t_switch)
        self.assertTrue(sw.switch_at)
        self.assertEqual(sw.receipt_id, second.receipt.receipt_id)
        self.assertEqual(sw.reason_code, "RATIO_BOUNDARY_MOVE")
        self.assertEqual(sw.ratio_effective_ts, T0 + DAY)
        # The receipt is durably queryable.
        persisted = self.ramp.list_switches(LAYER, self.mover)
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0]["switch_id"], sw.switch_id)

        # Half-open boundary events: t_switch-1 -> old arm; exactly t_switch -> new arm.
        self.store.append_redemption_events(
            [
                {
                    "event_id": "ev_before_boundary",
                    "layer_id": LAYER,
                    "experiment_id": EXP,
                    "user_id": self.mover,
                    "variant_id": CONTROL,
                    "event_ts": t_switch - 1,
                    "redeemed": False,
                    "gmv_cents": 0.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                    "phase": "exp",
                },
                {
                    "event_id": "ev_at_switch_boundary",
                    "layer_id": LAYER,
                    "experiment_id": EXP,
                    "user_id": self.mover,
                    "variant_id": TREAT,
                    "event_ts": t_switch,
                    "redeemed": True,
                    "gmv_cents": 4100.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                    "phase": "exp",
                },
                {
                    "event_id": "ev_post_switch",
                    "layer_id": LAYER,
                    "experiment_id": EXP,
                    "user_id": self.mover,
                    "variant_id": TREAT,
                    "event_ts": t_switch + 500,
                    "redeemed": True,
                    "gmv_cents": 4300.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                    "phase": "exp",
                },
            ]
        )

        report = self.ramp.attribute_event_ledger(LAYER, EXP)
        by_id = {item["event_id"]: item for item in report["events"]}
        self.assertEqual(by_id["ev_pre_switch"]["attributed_variant"], CONTROL)
        self.assertEqual(by_id["ev_pre_switch"]["ratio_version"], 1)
        self.assertEqual(by_id["ev_before_boundary"]["attributed_variant"], CONTROL)
        self.assertEqual(by_id["ev_at_switch_boundary"]["attributed_variant"], TREAT)
        self.assertEqual(by_id["ev_at_switch_boundary"]["ratio_version"], 2)
        self.assertEqual(by_id["ev_post_switch"]["attributed_variant"], TREAT)

        counts = report["arm_counts"]
        # Pre-switch redemption stays in the v1 control arm and never enters v2 treatment.
        self.assertGreaterEqual(counts["v1"][CONTROL]["redemptions"], 1)
        v2_treat = counts["v2"][TREAT]
        self.assertEqual(v2_treat["exposures"], 2)  # boundary + post only
        self.assertEqual(v2_treat["redemptions"], 2)
        # The healthy chain reconciles with zero findings.
        audit = self.ramp.reconcile_ramp(LAYER, EXP)
        self.assertTrue(audit.reconciliation_ok, audit.findings)
        self.assertEqual(audit.switch_count, 1)
        self.assertEqual(audit.missing_switch_for_boundary_move, 0)
        self.assertTrue(audit.segment_chain_ok)

    def test_rule_override_and_breaker_fallback_do_not_create_ratio_switch(self) -> None:
        """Only hash/ratio arm migrations count as group switches."""
        uid = "rule_user_01"
        rule = TargetingRule(
            rule_id="rule_whitelist_ramp_test",
            layer_id=LAYER,
            experiment_id=EXP,
            rule_type="WHITELIST",
            priority=80,
            target_variant=TREAT,
            match_field="user_id",
            match_values=(uid,),
            window_start_ts=T0 - 100,
            window_end_ts=T0 + 2 * DAY,
        )
        self.ramp._arbiter.register_rules([rule])  # noqa: SLF001

        outcome = self.ramp.assign_cohort(
            TrafficContext(
                request_id="req_rule_01",
                user_id=uid,
                layer_id=LAYER,
                request_ts=T0 + 500,
            )
        )
        # The whitelist serves treatment, but the ratio/hash arm is whatever the bucket says.
        self.assertEqual(outcome.receipt.variant_id, TREAT)
        self.assertEqual(outcome.receipt.matched_rule_id, "rule_whitelist_ramp_test")
        self.assertIsNone(outcome.switch)
        self.assertIn(outcome.cohort.enrollment_variant, {CONTROL, TREAT})
        self.assertEqual(
            self.store.get_user_arm_state(LAYER, uid)["current_variant"],
            outcome.cohort.enrollment_variant,
        )

        # Manually open the breaker; the next request is served control fallback but the
        # ratio arm is unchanged, so still no group switch receipt.
        from coupon_ab_breaker.breaker_controller import BreakerControllerService

        breaker_svc = BreakerControllerService(self.store)
        breaker_svc.manual_transition(
            layer_id=LAYER,
            target_state="OPEN",
            reason_code="MANUAL_TRIP",
            reason_detail="test",
            expected_version=1,
        )
        after = self.ramp.assign_cohort(
            TrafficContext(
                request_id="req_breaker_01",
                user_id=uid,
                layer_id=LAYER,
                request_ts=T0 + 600,
            )
        )
        self.assertTrue(after.receipt.forced_control_fallback)
        self.assertEqual(after.receipt.variant_id, CONTROL)
        self.assertIsNone(after.switch)
        self.assertEqual(len(self.ramp.list_switches(LAYER, uid)), 0)


class CohortAwareSRMTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.ramp = RampRolloutService(self.store)
        self.srm = SRMWatchdogService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_trap55_cohort_srm_checks_each_enrollment_cohort_against_own_ratio(self) -> None:
        """TRAP-55: balanced cohorts under different ratios pass; pooled latest ratio fails."""
        self.ramp.publish_ratio_version(
            ramp_payload(9.0, 1.0), ramp_round=1, effective_ts=T0, now_ts=T0
        )
        # v1 enrollment cohort: exactly 180 control / 20 treatment vs 90/10.
        for i in range(200):
            arm = CONTROL if i < 180 else TREAT
            self.store.save_cohort(
                {
                    "cohort_id": f"coh_v1_{i:04d}",
                    "layer_id": LAYER,
                    "experiment_id": EXP,
                    "user_id": f"coh_v1_u_{i:04d}",
                    "enrolled_at": T0 + 1 + i,
                    "enrollment_ratio_version": 1,
                    "enrollment_variant": arm,
                    "bucket_id": 0,
                    "first_request_id": f"req_v1_{i:04d}",
                }
            )
        self.ramp.publish_ratio_version(
            ramp_payload(1.0, 1.0, expected_version=1),
            expected_version=1,
            ramp_round=2,
            effective_ts=T0 + DAY,
            now_ts=T0 + DAY,
        )
        # v2 enrollment cohort: exactly 100/100 vs 50/50.
        for i in range(200):
            arm = CONTROL if i < 100 else TREAT
            self.store.save_cohort(
                {
                    "cohort_id": f"coh_v2_{i:04d}",
                    "layer_id": LAYER,
                    "experiment_id": EXP,
                    "user_id": f"coh_v2_u_{i:04d}",
                    "enrolled_at": T0 + DAY + 1 + i,
                    "enrollment_ratio_version": 2,
                    "enrollment_variant": arm,
                    "bucket_id": 0,
                    "first_request_id": f"req_v2_{i:04d}",
                }
            )

        report = self.ramp.evaluate_cohort_srm(LAYER, EXP, min_sample=100)
        self.assertFalse(report.srm_detected, report.to_dict())
        self.assertEqual(report.status_code, "COHORT_SRM_OK_ZERO_CONVERSION")
        self.assertEqual(report.cohort_count, 2)
        self.assertEqual(report.total_samples, 400)
        self.assertEqual(len(report.strata), 2)
        self.assertGreater(report.p_value, 0.05)
        json.dumps(report.to_dict(), ensure_ascii=False)

        # The old buggy view: apply the newest 50/50 ratio to all 400 enrollment samples.
        naive = self.srm.evaluate_observations(
            layer_id=LAYER,
            experiment_id=EXP,
            observations=[
                ArmTrafficObservation(CONTROL, 0.5, 280),
                ArmTrafficObservation(TREAT, 0.5, 120),
            ],
            min_sample=100,
        )
        self.assertTrue(naive.srm_detected)
        self.assertLess(naive.p_value, 1e-6)

    def test_trap55_event_srm_stratifies_by_ratio_era_without_cohort_rows(self) -> None:
        """Even without cohorts/switches, multi-version event history uses era ratios."""
        self.ramp.publish_ratio_version(
            ramp_payload(9.0, 1.0), effective_ts=T0, now_ts=T0
        )
        events = []
        for i in range(1000):
            events.append(
                {
                    "event_id": f"era_v1_{i:04d}",
                    "layer_id": LAYER,
                    "experiment_id": EXP,
                    "user_id": f"era_v1_u_{i:04d}",
                    "variant_id": CONTROL if i < 900 else TREAT,
                    "event_ts": T0 + 100 + i,
                    "redeemed": (i % 5 == 0) if i < 900 else (i % 2 == 0),
                    "gmv_cents": 3000.0 if (i % 5 == 0 or (i >= 900 and i % 2 == 0)) else 0.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                    "phase": "exp",
                }
            )
        self.ramp.publish_ratio_version(
            ramp_payload(1.0, 1.0, expected_version=1),
            expected_version=1,
            ramp_round=2,
            effective_ts=T0 + DAY,
            now_ts=T0 + DAY,
        )
        for i in range(1000):
            events.append(
                {
                    "event_id": f"era_v2_{i:04d}",
                    "layer_id": LAYER,
                    "experiment_id": EXP,
                    "user_id": f"era_v2_u_{i:04d}",
                    "variant_id": CONTROL if i < 500 else TREAT,
                    "event_ts": T0 + DAY + 100 + i,
                    "redeemed": (i % 5 == 0) if i < 500 else (i % 2 == 0),
                    "gmv_cents": 3000.0 if (i % 5 == 0 or (i >= 500 and i % 2 == 0)) else 0.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                    "phase": "exp",
                }
            )
        self.store.append_redemption_events(events)

        aware = self.srm.evaluate_layer_from_store(LAYER, EXP)
        self.assertFalse(aware.srm_detected, aware.to_dict())
        self.assertTrue(aware.status_code.startswith("STRATIFIED_SRM_OK"))
        self.assertEqual(aware.total_exposures, 2000)

        # And the breaker decision driven by this report must stay CLOSED.
        from coupon_ab_breaker.breaker_controller import BreakerControllerService

        decision = BreakerControllerService(self.store).evaluate_and_enforce(
            layer_id=LAYER, srm_report=aware
        )
        self.assertEqual(decision.snapshot.state, "CLOSED")
        self.assertFalse(decision.transitioned)


class RampReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.ramp = RampRolloutService(self.store)
        self.verdict_svc = ExpVerdictService(self.store)
        self.ramp.publish_ratio_version(
            ramp_payload(9.0, 1.0), effective_ts=T0, now_ts=T0
        )
        self.ramp.publish_ratio_version(
            ramp_payload(1.0, 1.0, expected_version=1),
            expected_version=1,
            ramp_round=2,
            effective_ts=T0 + DAY,
            now_ts=T0 + DAY,
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_trap58_reconciliation_detects_unknown_version_orphan_and_missing_switch(self) -> None:
        """TRAP-58: receipt/switch/version disagreement fails the ramp reconciliation."""
        self.store.record_assignment_receipt(
            {
                "receipt_id": "rcpt_unknown_v",
                "request_id": "req_unknown_v",
                "user_id": "ghost_unknown",
                "layer_id": LAYER,
                "experiment_id": EXP,
                "variant_id": CONTROL,
                "bucket_id": 100,
                "topology_version": 99,
                "topology_hash": "deadbeef",
                "breaker_state": "CLOSED",
                "breaker_version": 1,
                "forced_control_fallback": False,
                "matched_rule_id": None,
                "reason_code": "INJECTED",
                "assigned_ts": T0 + 10,
            }
        )
        self.store.insert_group_switch(
            {
                "switch_id": "swt_orphan_01",
                "receipt_id": "rcpt_orphan_missing",
                "request_id": "req_orphan",
                "layer_id": LAYER,
                "experiment_id": EXP,
                "user_id": "orphan_user",
                "from_variant": CONTROL,
                "to_variant": TREAT,
                "from_ratio_version": 1,
                "to_ratio_version": 2,
                "bucket_id": 7000,
                "switch_ts": T0 + DAY + 10,
                "switch_at": "2025-01-02T00:00:00Z",
                "served_variant": TREAT,
                "breaker_state": "CLOSED",
                "breaker_version": 1,
                "forced_control_fallback": False,
                "reason_code": "RATIO_BOUNDARY_MOVE",
            }
        )
        # Two receipts for ghost_user whose hash arm moves across versions but no switch row.
        self.store.record_assignment_receipt(
            {
                "receipt_id": "rcpt_ghost_v1",
                "request_id": "req_ghost_v1",
                "user_id": "ghost_user",
                "layer_id": LAYER,
                "experiment_id": EXP,
                "variant_id": CONTROL,
                "bucket_id": 100,  # v1 90/10: control [0, 9000)
                "topology_version": 1,
                "topology_hash": self.ramp.get_ratio_version(LAYER, 1).topology_hash,  # type: ignore[union-attr]
                "breaker_state": "CLOSED",
                "breaker_version": 1,
                "forced_control_fallback": False,
                "matched_rule_id": None,
                "reason_code": "HASH_BUCKET_ASSIGNED",
                "assigned_ts": T0 + 20,
            }
        )
        self.store.record_assignment_receipt(
            {
                "receipt_id": "rcpt_ghost_v2",
                "request_id": "req_ghost_v2",
                "user_id": "ghost_user",
                "layer_id": LAYER,
                "experiment_id": EXP,
                "variant_id": TREAT,
                "bucket_id": 7000,  # v2 50/50: treatment [5000, 10000)
                "topology_version": 2,
                "topology_hash": self.ramp.get_ratio_version(LAYER, 2).topology_hash,  # type: ignore[union-attr]
                "breaker_state": "CLOSED",
                "breaker_version": 1,
                "forced_control_fallback": False,
                "matched_rule_id": None,
                "reason_code": "HASH_BUCKET_ASSIGNED",
                "assigned_ts": T0 + DAY + 20,
            }
        )

        audit = self.ramp.reconcile_ramp(LAYER, EXP)
        self.assertFalse(audit.reconciliation_ok)
        self.assertEqual(audit.receipts_unknown_version, 1)
        self.assertEqual(audit.orphan_switch_count, 1)
        self.assertGreaterEqual(audit.missing_switch_for_boundary_move, 1)
        joined = " | ".join(audit.findings)
        self.assertIn("unknown ratio version", joined)
        self.assertIn("no backing assignment receipt", joined)
        self.assertIn("ghost_user", joined)
        json.dumps(audit.to_dict(), ensure_ascii=False)

        # The verdict pipeline must surface the failed reconciliation as an audit failure.
        verdict = self.verdict_svc.evaluate_and_issue_verdict(
            layer_id=LAYER, auto_enforce_breaker=False, persist_verdict=False
        )
        self.assertFalse(verdict.reconciliation_ok)
        self.assertEqual(verdict.decision, "AUDIT_RECONCILIATION_FAILED")
        self.assertFalse(verdict.ramp_reconciliation["reconciliation_ok"])


class RampHttpAndCliTests(unittest.TestCase):
    def test_http_ramp_routes_publish_assign_srm_reconcile(self) -> None:
        container = AppContainer(":memory:")
        try:
            st, routes_body = dispatch_request(container, "GET", "/routes")
            self.assertEqual(st, 200)
            paths = {r["path"] for r in routes_body["routes"]}
            for required in (
                "/api/ramp/publish",
                "/api/ramp/assign",
                "/api/ramp/versions",
                "/api/ramp/cohorts",
                "/api/ramp/switches",
                "/api/ramp/srm",
                "/api/ramp/reconcile",
                "/api/ramp/attribute",
            ):
                self.assertIn(required, paths)

            st, body = dispatch_request(
                container, "POST", "/api/ramp/publish",
                json.dumps(ramp_payload(9.0, 1.0)).encode("utf-8"),
            )
            self.assertEqual(st, 200, body)
            self.assertEqual(body["ratio_version"]["version"], 1)

            mover = find_moving_user(prefix="http_mover")
            st, body = dispatch_request(
                container, "POST", "/api/ramp/assign",
                json.dumps(
                    {"request_id": "http_req_m1", "user_id": mover, "layer_id": LAYER, "request_ts": T0 + 1000}
                ).encode("utf-8"),
            )
            self.assertEqual(st, 200, body)
            self.assertIn("cohort", body)
            self.assertIsNone(body["switch"])

            # Plain /api/assign is also cohort-aware now.
            st, body = dispatch_request(
                container, "POST", "/api/assign",
                json.dumps(
                    {"request_id": "http_req_a1", "user_id": "http_plain_user", "layer_id": LAYER, "request_ts": T0 + 1001}
                ).encode("utf-8"),
            )
            self.assertEqual(st, 200, body)
            self.assertIn("cohort", body)
            self.assertIn("cache_stats", body)

            st, body = dispatch_request(
                container, "POST", "/api/ramp/publish",
                json.dumps(ramp_payload(1.0, 1.0, expected_version=1)).encode("utf-8"),
            )
            self.assertEqual(st, 200, body)
            self.assertEqual(body["ratio_version"]["version"], 2)

            st, body = dispatch_request(
                container, "POST", "/api/ramp/assign",
                json.dumps(
                    {"request_id": "http_req_m2", "user_id": mover, "layer_id": LAYER, "request_ts": T0 + DAY + 1000}
                ).encode("utf-8"),
            )
            self.assertEqual(st, 200, body)
            self.assertIsNotNone(body["switch"], body)
            self.assertEqual(body["switch"]["from_variant"], CONTROL)
            self.assertEqual(body["switch"]["to_variant"], TREAT)
            self.assertEqual(body["switch"]["switch_ts"], T0 + DAY + 1000)

            st, body = dispatch_request(container, "GET", f"/api/ramp/versions?layer_id={LAYER}")
            self.assertEqual(st, 200)
            self.assertEqual(len(body["versions"]), 2)

            st, body = dispatch_request(container, "GET", f"/api/ramp/switches?layer_id={LAYER}")
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(body["switches"]), 1)

            st, body = dispatch_request(container, "GET", f"/api/ramp/cohorts?layer_id={LAYER}")
            self.assertEqual(st, 200)
            # mover + http_plain_user are the two distinct enrolled users.
            self.assertEqual(len(body["cohorts"]), 2)

            st, body = dispatch_request(
                container, "POST", "/api/ramp/srm",
                json.dumps({"layer_id": LAYER, "source": "cohort", "min_sample": 1}).encode("utf-8"),
            )
            self.assertEqual(st, 200, body)
            self.assertIn("cohort_srm", body)
            self.assertFalse(body["cohort_srm"]["srm_detected"])

            st, body = dispatch_request(
                container, "GET", f"/api/ramp/reconcile?layer_id={LAYER}"
            )
            self.assertEqual(st, 200, body)
            self.assertTrue(body["ramp_reconciliation"]["reconciliation_ok"], body)

            st, body = dispatch_request(
                container, "POST", "/api/ramp/attribute",
                json.dumps({"layer_id": LAYER}).encode("utf-8"),
            )
            self.assertEqual(st, 200, body)
            self.assertIn("arm_counts", body)

            # Stale optimistic lock -> 409 through the HTTP error mapping.
            st, body = dispatch_request(
                container, "POST", "/api/ramp/publish",
                json.dumps(ramp_payload(1.0, 4.0, expected_version=99)).encode("utf-8"),
            )
            self.assertEqual(st, 409)
            self.assertEqual(body["code"], "OPTIMISTIC_LOCK_CONFLICT")

            # Missing required query parameter -> 400.
            st, body = dispatch_request(container, "GET", "/api/ramp/versions")
            self.assertEqual(st, 400)
        finally:
            container.close()

    def test_cli_ramp_demo_reproduces_false_trip_and_fixes_it(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["ramp-demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "ramp_demo")
        self.assertEqual([v["version"] for v in payload["ratio_versions"]], [1, 2, 3])
        self.assertGreater(payload["counts"]["switch_receipts"], 0)

        # The old buggy behavior is reproduced by the naive latest-ratio check.
        self.assertTrue(payload["naive_latest_ratio_srm"]["srm_detected"])
        # The version-aware and cohort checks stay green on the same history.
        self.assertFalse(payload["version_aware_event_srm"]["srm_detected"])
        self.assertTrue(
            payload["version_aware_event_srm"]["status_code"].startswith("STRATIFIED_SRM_OK")
        )
        self.assertFalse(payload["cohort_enrollment_srm"]["srm_detected"])

        final = payload["final_verdict"]
        self.assertEqual(final["breaker_state"], "CLOSED")
        self.assertNotEqual(final["decision"], "CIRCUIT_TRIPPED_FALLBACK")
        self.assertTrue(final["reconciliation_ok"])
        self.assertTrue(payload["ramp_reconciliation"]["reconciliation_ok"])

        validity = {item["topology_version"]: item["validity"] for item in payload["verdict_ledger"]}
        self.assertEqual(validity[1], "SUPERSEDED")
        self.assertEqual(validity[3], "VALID")
        # Every switch sample carries the mandatory timestamp and version pair.
        for sw in payload["switch_sample"]:
            self.assertTrue(sw["switch_ts"])
            self.assertEqual(sw["from_ratio_version"], 1)
            self.assertEqual(sw["to_ratio_version"], 2)
            self.assertTrue(sw["receipt_id"])

    def test_cli_ramp_demo_persists_versions_and_switches_to_sqlite_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "ramp.sqlite3")
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(["--db", db_path, "ramp-demo"])
            self.assertEqual(code, 0)
            store = ExperimentStore(db_path)
            try:
                versions = store.list_ratio_versions(RAMP_DEMO_LAYER)
                self.assertEqual([v["version"] for v in versions], [1, 2, 3])
                switches = store.list_group_switches(RAMP_DEMO_LAYER)
                self.assertGreater(len(switches), 0)
                self.assertTrue(all(s["switch_ts"] > 0 for s in switches))
                cohorts = store.list_cohorts(RAMP_DEMO_LAYER)
                self.assertEqual(len(cohorts), 600)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
