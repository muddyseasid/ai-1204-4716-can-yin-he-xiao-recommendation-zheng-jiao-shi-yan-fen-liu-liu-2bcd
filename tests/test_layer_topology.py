"""Unit tests for M1 layer_topology (TRAP-24, TRAP-26)."""

from __future__ import annotations

import unittest

from coupon_ab_breaker.core.exp_store import ExperimentStore, OptimisticLockError
from coupon_ab_breaker.layer_topology import (
    LayerTopologyService,
    LayerUpdateRequest,
    VariantWeightSpec,
)


class TestLayerTopology(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.svc = LayerTopologyService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_trap24_largest_remainder_exact_10000_conservation_three_way(self) -> None:
        """TRAP-24: 1/3, 1/3, 1/3 traffic split must conserve exact 10,000 buckets."""
        layer = self.svc.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_three_way",
                layer_name="three_way_recall",
                domain_id="dining_home",
                salt="salt_three_way_01",
                experiment_start_ts=1735689600,
                variants=(
                    VariantWeightSpec("exp_r", "control", 1.0, is_control=True),
                    VariantWeightSpec("exp_r", "arm_a", 1.0),
                    VariantWeightSpec("exp_r", "arm_b", 1.0),
                ),
            )
        )
        counts = [a.bucket_count for a in layer.allocations]
        self.assertEqual(sum(counts), 10000)
        self.assertEqual(sorted(counts), [3333, 3333, 3334])
        self.assertEqual(layer.allocations[0].start_bucket, 0)
        self.assertEqual(layer.allocations[-1].end_bucket, 10000)

    def test_trap24_seven_way_repeating_fractions_contiguous_disjoint(self) -> None:
        """TRAP-24: 7-way uneven split yields disjoint contiguous intervals summing to 10,000."""
        weights = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0]
        specs = tuple(
            VariantWeightSpec("exp_7", f"v_{idx}", w, is_control=(idx == 0))
            for idx, w in enumerate(weights)
        )
        layer = self.svc.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_seven_way",
                layer_name="seven_way_split",
                domain_id="dining_home",
                salt="salt_seven_way",
                experiment_start_ts=1735689600,
                variants=specs,
            )
        )
        self.assertEqual(sum(a.bucket_count for a in layer.allocations), 10000)
        cursor = 0
        for alloc in layer.allocations:
            self.assertEqual(alloc.start_bucket, cursor)
            self.assertEqual(alloc.end_bucket - alloc.start_bucket, alloc.bucket_count)
            cursor = alloc.end_bucket
        self.assertEqual(cursor, 10000)

    def test_trap26_optimistic_lock_rejects_stale_version_update(self) -> None:
        """TRAP-26: stale expected_version must be rejected with OptimisticLockError."""
        v1 = self.svc.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_lock_test",
                layer_name="lock_test",
                domain_id="dining_home",
                salt="salt_v1",
                experiment_start_ts=1735689600,
                variants=(
                    VariantWeightSpec("exp_lock", "control", 0.5, is_control=True),
                    VariantWeightSpec("exp_lock", "treat", 0.5),
                ),
            )
        )
        self.assertEqual(v1.version, 1)

        v2 = self.svc.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_lock_test",
                layer_name="lock_test",
                domain_id="dining_home",
                salt="salt_v2",
                experiment_start_ts=1735689600,
                expected_version=1,
                variants=(
                    VariantWeightSpec("exp_lock", "control", 0.6, is_control=True),
                    VariantWeightSpec("exp_lock", "treat", 0.4),
                ),
            )
        )
        self.assertEqual(v2.version, 2)
        self.assertNotEqual(v1.topology_hash, v2.topology_hash)

        with self.assertRaises(OptimisticLockError):
            self.svc.register_or_update_layer(
                LayerUpdateRequest(
                    layer_id="layer_lock_test",
                    layer_name="lock_test",
                    domain_id="dining_home",
                    salt="salt_stale",
                    experiment_start_ts=1735689600,
                    expected_version=1,
                    variants=(
                        VariantWeightSpec("exp_lock", "control", 0.9, is_control=True),
                        VariantWeightSpec("exp_lock", "treat", 0.1),
                    ),
                )
            )
        current = self.svc.get_layer("layer_lock_test")
        self.assertIsNotNone(current)
        assert current is not None
        self.assertEqual(current.version, 2)
        self.assertEqual(current.salt, "salt_v2")

    def test_zero_weight_variant_keeps_zero_buckets_without_breaking_conservation(self) -> None:
        layer = self.svc.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_zero_arm",
                layer_name="zero_arm",
                domain_id="dining_home",
                salt="salt_zero_arm",
                experiment_start_ts=1735689600,
                variants=(
                    VariantWeightSpec("exp_z", "control", 0.7, is_control=True),
                    VariantWeightSpec("exp_z", "treat", 0.3),
                    VariantWeightSpec("exp_z", "paused_arm", 0.0),
                ),
            )
        )
        by_var = {a.variant_id: a.bucket_count for a in layer.allocations}
        self.assertEqual(by_var["paused_arm"], 0)
        self.assertEqual(by_var["control"], 7000)
        self.assertEqual(by_var["treat"], 3000)

    def test_duplicate_variant_specification_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.register_or_update_layer(
                LayerUpdateRequest(
                    layer_id="layer_dup",
                    layer_name="dup",
                    domain_id="dining_home",
                    salt="salt_dup",
                    experiment_start_ts=1735689600,
                    variants=(
                        VariantWeightSpec("exp_d", "control", 0.5, is_control=True),
                        VariantWeightSpec("exp_d", "control", 0.5),
                    ),
                )
            )

    def test_audit_topology_detects_cross_layer_salt_collision(self) -> None:
        for lid in ("layer_alpha", "layer_beta"):
            self.svc.register_or_update_layer(
                LayerUpdateRequest(
                    layer_id=lid,
                    layer_name=lid,
                    domain_id="dining_home",
                    salt="shared_bad_salt",
                    experiment_start_ts=1735689600,
                    variants=(
                        VariantWeightSpec("exp_s", "control", 0.5, is_control=True),
                        VariantWeightSpec("exp_s", "treat", 0.5),
                    ),
                )
            )
        audit = self.svc.audit_topology()
        self.assertTrue(audit["conservation_ok"])
        self.assertEqual(len(audit["salt_conflicts"]), 1)


if __name__ == "__main__":
    unittest.main()
