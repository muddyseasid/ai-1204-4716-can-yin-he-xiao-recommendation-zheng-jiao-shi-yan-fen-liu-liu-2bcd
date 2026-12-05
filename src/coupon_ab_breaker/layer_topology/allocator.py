"""Largest-remainder 10,000-bucket allocator and topology integrity verifier."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_FLOOR
from typing import Iterable

from coupon_ab_breaker.layer_topology.contracts import (
    BucketAllocation,
    LayerDefinition,
    VariantWeightSpec,
)


def allocate_buckets_largest_remainder(
    variants: Iterable[VariantWeightSpec],
    total_buckets: int = 10000,
) -> tuple[BucketAllocation, ...]:
    """Allocate integer buckets with exact conservation (TRAP-24).

    Uses Decimal exact arithmetic and Hamilton's largest-remainder method so that
    sum(bucket_count) == total_buckets holds strictly even for repeating fractions
    such as 1/3, 1/3, 1/3 or 7-way splits.
    """
    specs = list(variants)
    if total_buckets <= 0:
        raise ValueError(f"total_buckets must be positive, got {total_buckets}")
    if not specs:
        raise ValueError("at least one variant specification is required")

    seen_keys: set[tuple[str, str]] = set()
    for spec in specs:
        spec.validate()
        if not math.isfinite(spec.weight):
            raise ValueError(f"non-finite weight for {spec.experiment_id}:{spec.variant_id}")
        key = (spec.experiment_id, spec.variant_id)
        if key in seen_keys:
            raise ValueError(f"duplicate variant specification: {spec.experiment_id}/{spec.variant_id}")
        seen_keys.add(key)

    decimal_weights = [Decimal(str(spec.weight)) for spec in specs]
    total_weight = sum(decimal_weights, Decimal("0"))
    if total_weight <= Decimal("0"):
        raise ValueError("total weight across variants must be strictly positive")

    total_dec = Decimal(total_buckets)
    exact_quotas: list[Decimal] = []
    floors: list[int] = []
    remainders: list[Decimal] = []

    for dec_w in decimal_weights:
        exact = (dec_w * total_dec) / total_weight
        floor_val = int(exact.to_integral_value(rounding=ROUND_FLOOR))
        exact_quotas.append(exact)
        floors.append(floor_val)
        remainders.append(exact - Decimal(floor_val))

    residual = total_buckets - sum(floors)
    if residual < 0:
        raise RuntimeError("floor allocation exceeded total_buckets")

    ranked_indices = sorted(
        range(len(specs)),
        key=lambda idx: (
            -remainders[idx],
            specs[idx].experiment_id,
            specs[idx].variant_id,
        ),
    )

    counts = list(floors)
    for idx in ranked_indices[:residual]:
        counts[idx] += 1

    if sum(counts) != total_buckets:
        raise RuntimeError(
            f"bucket conservation violated: sum={sum(counts)} != {total_buckets}"
        )

    allocations: list[BucketAllocation] = []
    cursor = 0
    for idx, spec in enumerate(specs):
        count = counts[idx]
        ratio = float(decimal_weights[idx] / total_weight)
        allocations.append(
            BucketAllocation(
                experiment_id=spec.experiment_id,
                variant_id=spec.variant_id,
                target_ratio=round(ratio, 8),
                bucket_count=count,
                start_bucket=cursor,
                end_bucket=cursor + count,
                is_control=spec.is_control,
            )
        )
        cursor += count

    return tuple(allocations)


def verify_layer_conservation(layer: LayerDefinition) -> list[str]:
    """Check that bucket intervals are contiguous, disjoint, and sum to total_buckets."""
    issues: list[str] = []
    if not layer.allocations:
        return [f"layer {layer.layer_id} has zero allocations"]

    sorted_allocs = sorted(layer.allocations, key=lambda a: (a.start_bucket, a.end_bucket))
    expected_cursor = 0
    total_assigned = 0

    for alloc in sorted_allocs:
        if alloc.bucket_count < 0:
            issues.append(f"negative bucket count on {alloc.variant_id}")
        if alloc.end_bucket - alloc.start_bucket != alloc.bucket_count:
            issues.append(
                f"interval length mismatch on {alloc.variant_id}: "
                f"[{alloc.start_bucket}, {alloc.end_bucket}) != {alloc.bucket_count}"
            )
        if alloc.start_bucket != expected_cursor:
            issues.append(
                f"bucket gap or overlap before {alloc.variant_id}: "
                f"expected start {expected_cursor}, got {alloc.start_bucket}"
            )
        expected_cursor = alloc.end_bucket
        total_assigned += alloc.bucket_count

    if total_assigned != layer.total_buckets:
        issues.append(
            f"total bucket conservation mismatch: {total_assigned} != {layer.total_buckets}"
        )
    if expected_cursor != layer.total_buckets:
        issues.append(
            f"coverage endpoint mismatch: {expected_cursor} != {layer.total_buckets}"
        )
    return issues


def check_cross_layer_salts(layers: Iterable[LayerDefinition]) -> list[str]:
    """Verify distinct orthogonal layers do not share identical hashing salts."""
    seen: dict[str, str] = {}
    conflicts: list[str] = []
    for layer in layers:
        if layer.salt in seen:
            conflicts.append(
                f"salt collision between {seen[layer.salt]} and {layer.layer_id}: {layer.salt}"
            )
        else:
            seen[layer.salt] = layer.layer_id
    return conflicts


def summarize_bucket_balance(allocations: Iterable[BucketAllocation], total_buckets: int) -> dict[str, float]:
    """Compute max absolute rounding deviation between target ratios and bucket shares."""
    alloc_list = list(allocations)
    if not alloc_list or total_buckets <= 0:
        return {"max_abs_deviation": 0.0, "total_assigned": 0.0}
    deviations = [
        abs((item.bucket_count / total_buckets) - item.target_ratio) for item in alloc_list
    ]
    return {
        "max_abs_deviation": round(max(deviations), 8),
        "total_assigned": float(sum(item.bucket_count for item in alloc_list)),
    }
