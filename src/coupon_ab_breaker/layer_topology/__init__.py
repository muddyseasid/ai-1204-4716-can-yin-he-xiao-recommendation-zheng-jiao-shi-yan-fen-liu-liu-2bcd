"""M1: Orthogonal layer topology and exact 10,000-bucket conservation."""

from coupon_ab_breaker.layer_topology.contracts import (
    BucketAllocation,
    LayerDefinition,
    LayerUpdateRequest,
    VariantWeightSpec,
)
from coupon_ab_breaker.layer_topology.service import LayerTopologyService

__all__ = [
    "BucketAllocation",
    "LayerDefinition",
    "LayerTopologyService",
    "LayerUpdateRequest",
    "VariantWeightSpec",
]
