"""Contracts for deterministic orthogonal hashing and independence checks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class HashRouteDecision:
    """Result of routing one user on one orthogonal layer."""

    user_id: str
    layer_id: str
    experiment_id: str
    variant_id: str
    bucket_id: int
    topology_version: int
    topology_hash: str
    breaker_state: str
    breaker_version: int
    forced_control_fallback: bool
    cache_hit: bool
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "bucket_id": self.bucket_id,
            "topology_version": self.topology_version,
            "topology_hash": self.topology_hash,
            "breaker_state": self.breaker_state,
            "breaker_version": self.breaker_version,
            "forced_control_fallback": self.forced_control_fallback,
            "cache_hit": self.cache_hit,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class RoutingCacheStats:
    """Observability counters for hash-routing cache hits and version invalidations."""

    hits: int
    misses: int
    invalidations: int
    active_entries: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "invalidations": self.invalidations,
            "active_entries": self.active_entries,
        }


@dataclass(frozen=True)
class OrthogonalityAudit:
    """Chi-square independence test summary between two orthogonal layers."""

    layer_a: str
    layer_b: str
    sample_size: int
    chi_square: float
    degrees_of_freedom: int
    critical_value: float
    is_orthogonal: bool
    contingency: dict[str, dict[str, int]]
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_a": self.layer_a,
            "layer_b": self.layer_b,
            "sample_size": self.sample_size,
            "chi_square": self.chi_square,
            "degrees_of_freedom": self.degrees_of_freedom,
            "critical_value": self.critical_value,
            "is_orthogonal": self.is_orthogonal,
            "contingency": self.contingency,
            "status_code": self.status_code,
        }
