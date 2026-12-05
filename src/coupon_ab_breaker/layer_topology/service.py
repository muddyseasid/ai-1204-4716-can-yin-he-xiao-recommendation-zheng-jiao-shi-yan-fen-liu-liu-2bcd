"""Service facade for orthogonal layer topology management."""

from __future__ import annotations

from typing import Any

from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.layer_topology.allocator import (
    allocate_buckets_largest_remainder,
    check_cross_layer_salts,
    summarize_bucket_balance,
    verify_layer_conservation,
)
from coupon_ab_breaker.layer_topology.contracts import (
    LayerDefinition,
    LayerUpdateRequest,
    VariantWeightSpec,
)


class LayerTopologyService:
    """Manages orthogonal experiment layers with bucket conservation and optimistic locks."""

    def __init__(
        self,
        store: ExperimentStore,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._policy = policy if policy is not None else load_policy()

    def register_or_update_layer(self, request: LayerUpdateRequest) -> LayerDefinition:
        """Allocate exact bucket ranges and persist with optimistic lock check (TRAP-24, TRAP-26)."""
        if not request.layer_id.strip():
            raise ValueError("layer_id must be non-empty")
        if not request.salt.strip():
            raise ValueError("salt must be non-empty")

        total_buckets = request.total_buckets or int(self._policy.get("total_buckets", 10000))
        allocations = allocate_buckets_largest_remainder(
            variants=request.variants,
            total_buckets=total_buckets,
        )
        saved_row = self._store.save_layer(
            layer_id=request.layer_id,
            layer_name=request.layer_name,
            domain_id=request.domain_id,
            salt=request.salt,
            total_buckets=total_buckets,
            allocations=[item.to_dict() for item in allocations],
            experiment_start_ts=request.experiment_start_ts,
            expected_version=request.expected_version,
        )
        definition = LayerDefinition.from_store_row(saved_row)
        issues = verify_layer_conservation(definition)
        if issues:
            raise RuntimeError(f"layer conservation failed after save: {'; '.join(issues)}")
        return definition

    def register_from_dict(self, payload: dict[str, Any]) -> LayerDefinition:
        variants = tuple(
            VariantWeightSpec(
                experiment_id=str(item["experiment_id"]),
                variant_id=str(item["variant_id"]),
                weight=float(item["weight"]),
                is_control=bool(item.get("is_control", False)),
            )
            for item in payload["variants"]
        )
        request = LayerUpdateRequest(
            layer_id=str(payload["layer_id"]),
            layer_name=str(payload.get("layer_name", payload["layer_id"])),
            domain_id=str(payload.get("domain_id", "dining_coupon_default")),
            salt=str(payload["salt"]),
            variants=variants,
            experiment_start_ts=int(payload["experiment_start_ts"]),
            total_buckets=int(payload.get("total_buckets", self._policy.get("total_buckets", 10000))),
            expected_version=(
                int(payload["expected_version"])
                if payload.get("expected_version") is not None
                else None
            ),
        )
        return self.register_or_update_layer(request)

    def get_layer(self, layer_id: str) -> LayerDefinition | None:
        row = self._store.get_layer(layer_id)
        return LayerDefinition.from_store_row(row) if row is not None else None

    def list_layers(self) -> list[LayerDefinition]:
        return [LayerDefinition.from_store_row(row) for row in self._store.list_layers()]

    def audit_topology(self) -> dict[str, Any]:
        layers = self.list_layers()
        conservation_issues: dict[str, list[str]] = {}
        balances: dict[str, dict[str, float]] = {}
        for layer in layers:
            issues = verify_layer_conservation(layer)
            if issues:
                conservation_issues[layer.layer_id] = issues
            balances[layer.layer_id] = summarize_bucket_balance(
                layer.allocations, layer.total_buckets
            )
        salt_conflicts = check_cross_layer_salts(layers)
        return {
            "layer_count": len(layers),
            "conservation_ok": not conservation_issues,
            "conservation_issues": conservation_issues,
            "salt_conflicts": salt_conflicts,
            "balances": balances,
        }
