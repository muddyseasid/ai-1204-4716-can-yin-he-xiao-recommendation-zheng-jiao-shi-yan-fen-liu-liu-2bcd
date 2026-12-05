"""Service facade for deterministic orthogonal layer routing."""

from __future__ import annotations

from typing import Iterable

from coupon_ab_breaker.core.exp_store import ExperimentStore
from coupon_ab_breaker.layer_topology.contracts import LayerDefinition
from coupon_ab_breaker.layer_topology.service import LayerTopologyService
from coupon_ab_breaker.ortho_hasher.contracts import (
    HashRouteDecision,
    OrthogonalityAudit,
    RoutingCacheStats,
)
from coupon_ab_breaker.ortho_hasher.hash_router import (
    VersionedRouteCache,
    compute_sha256_bucket,
    evaluate_cross_layer_independence,
    locate_allocation,
)


class OrthoHasherService:
    """Routes users across orthogonal experiment layers with automatic version invalidation."""

    def __init__(
        self,
        store: ExperimentStore,
        topology_service: LayerTopologyService | None = None,
    ) -> None:
        self._store = store
        self._topology = topology_service or LayerTopologyService(store)
        self._cache = VersionedRouteCache()

    def route_user(self, user_id: str, layer_id: str) -> HashRouteDecision:
        """Compute or retrieve a version-safe route decision for one user on one layer."""
        layer = self._topology.get_layer(layer_id)
        if layer is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        breaker = self._store.get_breaker_state(layer_id)
        breaker_state = str(breaker["state"])
        breaker_version = int(breaker["version"])

        cached = self._cache.get(
            layer_id=layer.layer_id,
            user_id=user_id,
            topology_hash=layer.topology_hash,
            breaker_version=breaker_version,
        )
        if cached is not None:
            return cached

        bucket_id = compute_sha256_bucket(
            user_id=user_id,
            layer_id=layer.layer_id,
            salt=layer.salt,
            total_buckets=layer.total_buckets,
        )
        alloc = locate_allocation(layer, bucket_id)

        if breaker_state == "OPEN":
            fallback_variant = str(
                breaker.get("fallback_variant") or layer.control_variant_for(alloc.experiment_id)
            )
            decision = HashRouteDecision(
                user_id=user_id,
                layer_id=layer.layer_id,
                experiment_id=alloc.experiment_id,
                variant_id=fallback_variant,
                bucket_id=bucket_id,
                topology_version=layer.version,
                topology_hash=layer.topology_hash,
                breaker_state=breaker_state,
                breaker_version=breaker_version,
                forced_control_fallback=True,
                cache_hit=False,
                reason_code="CIRCUIT_BREAKER_OPEN",
            )
        else:
            decision = HashRouteDecision(
                user_id=user_id,
                layer_id=layer.layer_id,
                experiment_id=alloc.experiment_id,
                variant_id=alloc.variant_id,
                bucket_id=bucket_id,
                topology_version=layer.version,
                topology_hash=layer.topology_hash,
                breaker_state=breaker_state,
                breaker_version=breaker_version,
                forced_control_fallback=False,
                cache_hit=False,
                reason_code="HASH_BUCKET_ASSIGNED",
            )

        self._cache.put(decision)
        return decision

    def route_all_layers(self, user_id: str) -> list[HashRouteDecision]:
        """Assign a single user across every registered orthogonal layer."""
        layers = self._topology.list_layers()
        return [self.route_user(user_id=user_id, layer_id=layer.layer_id) for layer in layers]

    def audit_orthogonality(
        self, layer_a_id: str, layer_b_id: str, user_ids: Iterable[str]
    ) -> OrthogonalityAudit:
        layer_a = self._require_layer(layer_a_id)
        layer_b = self._require_layer(layer_b_id)
        return evaluate_cross_layer_independence(layer_a, layer_b, user_ids)

    def cache_stats(self) -> RoutingCacheStats:
        return self._cache.stats()

    def _require_layer(self, layer_id: str) -> LayerDefinition:
        layer = self._topology.get_layer(layer_id)
        if layer is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        return layer
