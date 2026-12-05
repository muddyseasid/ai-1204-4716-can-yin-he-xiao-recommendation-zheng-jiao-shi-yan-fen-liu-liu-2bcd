"""Unit tests for M3 mutex_arbiter (TRAP-19, TRAP-23)."""

from __future__ import annotations

import itertools
import unittest

from coupon_ab_breaker.core.exp_store import ExperimentStore
from coupon_ab_breaker.layer_topology import (
    LayerTopologyService,
    LayerUpdateRequest,
    VariantWeightSpec,
)
from coupon_ab_breaker.mutex_arbiter import (
    MutexArbiterService,
    TargetingRule,
    TrafficContext,
)


class TestMutexArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.topology = LayerTopologyService(self.store)
        self.topology.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_coupon_rank",
                layer_name="coupon_rank",
                domain_id="dining_home",
                salt="salt_arbiter_01",
                experiment_start_ts=1735689600,
                variants=(
                    VariantWeightSpec("exp_rank", "control", 0.5, is_control=True),
                    VariantWeightSpec("exp_rank", "treatment_a", 0.5),
                ),
            )
        )
        self.arbiter = MutexArbiterService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_trap19_rule_arbitration_is_invariant_to_all_rule_permutations(self) -> None:
        """TRAP-19: BLACKLIST/WHITELIST/GRAYLIST/MUTEX overlapping hits are order-independent."""
        base_ts = 1735689600
        rules = [
            TargetingRule(
                rule_id="r_mutex",
                layer_id="layer_coupon_rank",
                experiment_id="exp_rank",
                rule_type="MUTEX_DOMAIN",
                priority=999,
                target_variant="treatment_a",
                match_field="city_id",
                match_values=("shanghai",),
                window_start_ts=base_ts,
                window_end_ts=base_ts + 3600,
            ),
            TargetingRule(
                rule_id="r_gray",
                layer_id="layer_coupon_rank",
                experiment_id="exp_rank",
                rule_type="GRAYLIST",
                priority=500,
                target_variant="treatment_a",
                match_field="crowd_tag",
                match_values=("vip_diner",),
                window_start_ts=base_ts,
                window_end_ts=base_ts + 3600,
            ),
            TargetingRule(
                rule_id="r_white",
                layer_id="layer_coupon_rank",
                experiment_id="exp_rank",
                rule_type="WHITELIST",
                priority=10,
                target_variant="treatment_a",
                match_field="user_id",
                match_values=("diner_conflict",),
                window_start_ts=base_ts,
                window_end_ts=base_ts + 3600,
            ),
            TargetingRule(
                rule_id="r_black",
                layer_id="layer_coupon_rank",
                experiment_id="exp_rank",
                rule_type="BLACKLIST",
                priority=1,
                target_variant="control",
                match_field="crowd_tag",
                match_values=("risk_flag",),
                window_start_ts=base_ts,
                window_end_ts=base_ts + 3600,
            ),
        ]
        ctx = TrafficContext(
            request_id="req_perm",
            user_id="diner_conflict",
            layer_id="layer_coupon_rank",
            request_ts=base_ts + 120,
            city_id="shanghai",
            crowd_tags=("vip_diner", "risk_flag"),
        )
        winners = set()
        variants = set()
        for perm in itertools.permutations(rules):
            rcpt = self.arbiter.assign_traffic(ctx, persist_receipt=False, override_rules=perm)
            winners.add(rcpt.matched_rule_id)
            variants.add(rcpt.variant_id)
        self.assertEqual(winners, {"r_black"})
        self.assertEqual(variants, {"control"})

    def test_trap19_deterministic_tie_breaker_for_same_type_and_priority(self) -> None:
        """TRAP-19: identical rule_type and priority break ties deterministically by rule_id."""
        base_ts = 1735689600
        r_b = TargetingRule(
            rule_id="rule_b",
            layer_id="layer_coupon_rank",
            experiment_id="exp_rank",
            rule_type="WHITELIST",
            priority=50,
            target_variant="control",
            match_field="user_id",
            match_values=("diner_tie",),
            window_start_ts=base_ts,
            window_end_ts=base_ts + 3600,
        )
        r_a = TargetingRule(
            rule_id="rule_a",
            layer_id="layer_coupon_rank",
            experiment_id="exp_rank",
            rule_type="WHITELIST",
            priority=50,
            target_variant="treatment_a",
            match_field="user_id",
            match_values=("diner_tie",),
            window_start_ts=base_ts,
            window_end_ts=base_ts + 3600,
        )
        ctx = TrafficContext("req_tie", "diner_tie", "layer_coupon_rank", base_ts + 10)
        res1 = self.arbiter.assign_traffic(ctx, persist_receipt=False, override_rules=[r_b, r_a])
        res2 = self.arbiter.assign_traffic(ctx, persist_receipt=False, override_rules=[r_a, r_b])
        self.assertEqual(res1.matched_rule_id, "rule_a")
        self.assertEqual(res2.matched_rule_id, "rule_a")
        self.assertEqual(res1.variant_id, res2.variant_id)

    def test_trap23_half_open_attribution_window_excludes_exact_end_boundary(self) -> None:
        """TRAP-23: [start, end) includes start and end-1, excludes exact end without double count."""
        imp = 1735689600
        win = 3600
        at_start = self.arbiter.check_attribution("e1", imp, imp, win)
        before_end = self.arbiter.check_attribution("e2", imp, imp + win - 1, win)
        at_end = self.arbiter.check_attribution("e3", imp, imp + win, win)
        before_start = self.arbiter.check_attribution("e4", imp, imp - 1, win)

        self.assertTrue(at_start.attributed)
        self.assertTrue(before_end.attributed)
        self.assertFalse(at_end.attributed)
        self.assertEqual(at_end.status_code, "BOUNDARY_EXCLUDED_HALF_OPEN")
        self.assertFalse(before_start.attributed)
        self.assertEqual(before_start.status_code, "PRE_IMPRESSION_EVENT")

    def test_trap23_contiguous_half_open_windows_prevent_duplicate_attribution(self) -> None:
        """TRAP-23: exact boundary timestamp belongs to exactly one adjacent window."""
        windows = [
            ("win_day1", 1000, 2000),
            ("win_day2", 2000, 3000),
            ("win_day3", 3000, 4000),
        ]
        self.assertEqual(self.arbiter.resolve_contiguous_windows(1000, windows), ["win_day1"])
        self.assertEqual(self.arbiter.resolve_contiguous_windows(1999, windows), ["win_day1"])
        self.assertEqual(self.arbiter.resolve_contiguous_windows(2000, windows), ["win_day2"])
        self.assertEqual(self.arbiter.resolve_contiguous_windows(3000, windows), ["win_day3"])
        self.assertEqual(self.arbiter.resolve_contiguous_windows(4000, windows), [])

    def test_open_circuit_breaker_overrides_whitelist_treatment_to_control(self) -> None:
        base_ts = 1735689600
        self.arbiter.register_rules(
            [
                TargetingRule(
                    rule_id="wl_treat",
                    layer_id="layer_coupon_rank",
                    experiment_id="exp_rank",
                    rule_type="WHITELIST",
                    priority=90,
                    target_variant="treatment_a",
                    match_field="user_id",
                    match_values=("vip_user_1",),
                    window_start_ts=base_ts,
                    window_end_ts=base_ts + 7200,
                )
            ]
        )
        ctx = TrafficContext("req_wl", "vip_user_1", "layer_coupon_rank", base_ts + 500)
        before = self.arbiter.assign_traffic(ctx)
        self.assertEqual(before.variant_id, "treatment_a")
        self.assertFalse(before.forced_control_fallback)

        self.store.save_breaker_state(
            layer_id="layer_coupon_rank",
            state="OPEN",
            fallback_variant="control",
            reason_code="SRM_BREACH_TRIP",
            reason_detail="breaker open",
            srm_p_value=1e-6,
            uplift_delta=-0.08,
            expected_version=1,
        )
        after = self.arbiter.assign_traffic(ctx)
        self.assertEqual(after.variant_id, "control")
        self.assertTrue(after.forced_control_fallback)
        self.assertEqual(after.reason_code, "CIRCUIT_BREAKER_OPEN")

    def test_expired_targeting_rule_falls_through_to_hash_routing(self) -> None:
        base_ts = 1735689600
        self.arbiter.register_rules(
            [
                TargetingRule(
                    rule_id="expired_wl",
                    layer_id="layer_coupon_rank",
                    experiment_id="exp_rank",
                    rule_type="WHITELIST",
                    priority=95,
                    target_variant="treatment_a",
                    match_field="user_id",
                    match_values=("diner_exp",),
                    window_start_ts=base_ts,
                    window_end_ts=base_ts + 600,
                )
            ]
        )
        ctx_at_end = TrafficContext("req_end", "diner_exp", "layer_coupon_rank", base_ts + 600)
        rcpt = self.arbiter.assign_traffic(ctx_at_end)
        self.assertIsNone(rcpt.matched_rule_id)
        self.assertEqual(rcpt.reason_code, "HASH_BUCKET_ASSIGNED")


if __name__ == "__main__":
    unittest.main()
