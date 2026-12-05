"""SHA-256 deterministic bucket hashing, cache version guard, and orthogonality test."""

from __future__ import annotations

import hashlib
import math
from typing import Iterable

from coupon_ab_breaker.layer_topology.contracts import BucketAllocation, LayerDefinition
from coupon_ab_breaker.ortho_hasher.contracts import (
    HashRouteDecision,
    OrthogonalityAudit,
    RoutingCacheStats,
)

# Upper-tail critical values at alpha=0.01 for df=1..12; Wilson-Hilferty fallback for df>12
CHI2_CRITICAL_001: dict[int, float] = {
    1: 6.6349,
    2: 9.2103,
    3: 11.3449,
    4: 13.2767,
    5: 15.0863,
    6: 16.8119,
    7: 18.4753,
    8: 20.0902,
    9: 21.6660,
    10: 23.2093,
    11: 24.7250,
    12: 26.2170,
}


def compute_sha256_bucket(user_id: str, layer_id: str, salt: str, total_buckets: int) -> int:
    """Compute deterministic bucket index in [0, total_buckets) using SHA-256."""
    if not user_id:
        raise ValueError("user_id must be non-empty")
    if total_buckets <= 0:
        raise ValueError("total_buckets must be positive")
    material = f"{layer_id}|{salt}|{user_id}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    numeric = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return numeric % total_buckets


def locate_allocation(layer: LayerDefinition, bucket_id: int) -> BucketAllocation:
    """Locate the unique bucket allocation containing bucket_id."""
    for alloc in layer.allocations:
        if alloc.contains(bucket_id):
            return alloc
    raise LookupError(
        f"bucket_id={bucket_id} not covered by layer {layer.layer_id} "
        f"(total_buckets={layer.total_buckets})"
    )


def chi2_critical_value(df: int) -> float:
    """Return alpha=0.01 chi-square upper-tail threshold for given degrees of freedom."""
    if df <= 0:
        return 0.0
    if df in CHI2_CRITICAL_001:
        return CHI2_CRITICAL_001[df]
    z_001 = 2.3263478740408408
    term = 1.0 - (2.0 / (9.0 * df)) + z_001 * math.sqrt(2.0 / (9.0 * df))
    return df * (term ** 3)


class VersionedRouteCache:
    """Route cache that invalidates stale entries whenever topology_hash or breaker_version changes (TRAP-54)."""

    def __init__(self) -> None:
        self._layer_fingerprints: dict[str, tuple[str, int]] = {}
        self._entries: dict[tuple[str, str], HashRouteDecision] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    def sync_layer_fingerprint(self, layer_id: str, topology_hash: str, breaker_version: int) -> bool:
        """Invalidate cached routes for layer_id if topology_hash or breaker_version changed."""
        current = (topology_hash, breaker_version)
        previous = self._layer_fingerprints.get(layer_id)
        if previous is not None and previous != current:
            stale_keys = [k for k in self._entries if k[0] == layer_id]
            for key in stale_keys:
                del self._entries[key]
            self._invalidations += max(1, len(stale_keys))
            self._layer_fingerprints[layer_id] = current
            return True
        self._layer_fingerprints[layer_id] = current
        return False

    def get(
        self,
        layer_id: str,
        user_id: str,
        topology_hash: str,
        breaker_version: int,
    ) -> HashRouteDecision | None:
        self.sync_layer_fingerprint(layer_id, topology_hash, breaker_version)
        cached = self._entries.get((layer_id, user_id))
        if cached is not None:
            if cached.topology_hash == topology_hash and cached.breaker_version == breaker_version:
                self._hits += 1
                return HashRouteDecision(
                    user_id=cached.user_id,
                    layer_id=cached.layer_id,
                    experiment_id=cached.experiment_id,
                    variant_id=cached.variant_id,
                    bucket_id=cached.bucket_id,
                    topology_version=cached.topology_version,
                    topology_hash=cached.topology_hash,
                    breaker_state=cached.breaker_state,
                    breaker_version=cached.breaker_version,
                    forced_control_fallback=cached.forced_control_fallback,
                    cache_hit=True,
                    reason_code=cached.reason_code,
                )
            del self._entries[(layer_id, user_id)]
            self._invalidations += 1
        self._misses += 1
        return None

    def put(self, decision: HashRouteDecision) -> None:
        self._layer_fingerprints[decision.layer_id] = (
            decision.topology_hash,
            decision.breaker_version,
        )
        self._entries[(decision.layer_id, decision.user_id)] = decision

    def stats(self) -> RoutingCacheStats:
        return RoutingCacheStats(
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
            active_entries=len(self._entries),
        )


def evaluate_cross_layer_independence(
    layer_a: LayerDefinition,
    layer_b: LayerDefinition,
    user_ids: Iterable[str],
) -> OrthogonalityAudit:
    """Measure statistical independence of bucket assignments across two layers."""
    users = list(user_ids)
    if not users:
        return OrthogonalityAudit(
            layer_a=layer_a.layer_id,
            layer_b=layer_b.layer_id,
            sample_size=0,
            chi_square=0.0,
            degrees_of_freedom=0,
            critical_value=0.0,
            is_orthogonal=False,
            contingency={},
            status_code="EMPTY_SAMPLE",
        )

    contingency: dict[str, dict[str, int]] = {}
    row_totals: dict[str, int] = {}
    col_totals: dict[str, int] = {}

    for uid in users:
        b_a = compute_sha256_bucket(uid, layer_a.layer_id, layer_a.salt, layer_a.total_buckets)
        b_b = compute_sha256_bucket(uid, layer_b.layer_id, layer_b.salt, layer_b.total_buckets)
        v_a = locate_allocation(layer_a, b_a).variant_id
        v_b = locate_allocation(layer_b, b_b).variant_id
        contingency.setdefault(v_a, {})[v_b] = contingency.get(v_a, {}).get(v_b, 0) + 1
        row_totals[v_a] = row_totals.get(v_a, 0) + 1
        col_totals[v_b] = col_totals.get(v_b, 0) + 1

    rows = sorted(row_totals)
    cols = sorted(col_totals)
    n = len(users)
    if len(rows) < 2 or len(cols) < 2:
        return OrthogonalityAudit(
            layer_a=layer_a.layer_id,
            layer_b=layer_b.layer_id,
            sample_size=n,
            chi_square=0.0,
            degrees_of_freedom=0,
            critical_value=0.0,
            is_orthogonal=True,
            contingency=contingency,
            status_code="SINGLE_VARIANT_DEGENERATE",
        )

    chi2 = 0.0
    for r in rows:
        for c in cols:
            observed = contingency.get(r, {}).get(c, 0)
            expected = (row_totals[r] * col_totals[c]) / n
            if expected > 0.0:
                chi2 += ((observed - expected) ** 2) / expected

    df = (len(rows) - 1) * (len(cols) - 1)
    crit = chi2_critical_value(df)
    is_indep = chi2 <= crit
    return OrthogonalityAudit(
        layer_a=layer_a.layer_id,
        layer_b=layer_b.layer_id,
        sample_size=n,
        chi_square=round(chi2, 6),
        degrees_of_freedom=df,
        critical_value=round(crit, 6),
        is_orthogonal=is_indep,
        contingency=contingency,
        status_code="ORTHOGONAL_OK" if is_indep else "ORTHOGONAL_DRIFT_DETECTED",
    )
