"""Data contracts for orthogonal layers and bucket quota allocations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class VariantWeightSpec:
    """Requested traffic share for an experiment variant inside one orthogonal layer."""

    experiment_id: str
    variant_id: str
    weight: float
    is_control: bool = False

    def validate(self) -> None:
        if not self.experiment_id.strip():
            raise ValueError("experiment_id must be non-empty")
        if not self.variant_id.strip():
            raise ValueError("variant_id must be non-empty")
        if self.weight < 0.0:
            raise ValueError(f"weight must be non-negative, got {self.weight}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "weight": self.weight,
            "is_control": self.is_control,
        }


@dataclass(frozen=True)
class BucketAllocation:
    """Exact half-open bucket interval [start_bucket, end_bucket) assigned to one variant."""

    experiment_id: str
    variant_id: str
    target_ratio: float
    bucket_count: int
    start_bucket: int
    end_bucket: int
    is_control: bool = False

    def contains(self, bucket_id: int) -> bool:
        return self.start_bucket <= bucket_id < self.end_bucket

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "target_ratio": self.target_ratio,
            "bucket_count": self.bucket_count,
            "start_bucket": self.start_bucket,
            "end_bucket": self.end_bucket,
            "is_control": self.is_control,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> BucketAllocation:
        return cls(
            experiment_id=str(payload["experiment_id"]),
            variant_id=str(payload["variant_id"]),
            target_ratio=float(payload["target_ratio"]),
            bucket_count=int(payload["bucket_count"]),
            start_bucket=int(payload["start_bucket"]),
            end_bucket=int(payload["end_bucket"]),
            is_control=bool(payload.get("is_control", False)),
        )


@dataclass(frozen=True)
class LayerUpdateRequest:
    """Command payload to register or update an orthogonal experiment layer."""

    layer_id: str
    layer_name: str
    domain_id: str
    salt: str
    variants: tuple[VariantWeightSpec, ...]
    experiment_start_ts: int
    total_buckets: int = 10000
    expected_version: int | None = None


@dataclass(frozen=True)
class LayerDefinition:
    """Persisted snapshot of an orthogonal layer with optimistic lock version."""

    layer_id: str
    layer_name: str
    domain_id: str
    salt: str
    total_buckets: int
    allocations: tuple[BucketAllocation, ...]
    experiment_start_ts: int
    version: int
    topology_hash: str
    updated_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def control_variant_for(self, experiment_id: str | None = None) -> str:
        for item in self.allocations:
            if experiment_id is not None and item.experiment_id != experiment_id:
                continue
            if item.is_control:
                return item.variant_id
        for item in self.allocations:
            if item.is_control:
                return item.variant_id
        return self.allocations[0].variant_id if self.allocations else "control"

    def expected_ratios(self, experiment_id: str | None = None) -> dict[str, float]:
        filtered = [
            item
            for item in self.allocations
            if experiment_id is None or item.experiment_id == experiment_id
        ]
        bucket_sum = sum(item.bucket_count for item in filtered)
        if bucket_sum <= 0:
            return {}
        return {item.variant_id: item.bucket_count / bucket_sum for item in filtered}

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "layer_name": self.layer_name,
            "domain_id": self.domain_id,
            "salt": self.salt,
            "total_buckets": self.total_buckets,
            "allocations": [a.to_dict() for a in self.allocations],
            "experiment_start_ts": self.experiment_start_ts,
            "version": self.version,
            "topology_hash": self.topology_hash,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_store_row(cls, row: dict[str, Any]) -> LayerDefinition:
        return cls(
            layer_id=str(row["layer_id"]),
            layer_name=str(row["layer_name"]),
            domain_id=str(row["domain_id"]),
            salt=str(row["salt"]),
            total_buckets=int(row["total_buckets"]),
            allocations=tuple(
                BucketAllocation.from_dict(item) for item in row["allocations"]
            ),
            experiment_start_ts=int(row["experiment_start_ts"]),
            version=int(row["version"]),
            topology_hash=str(row["topology_hash"]),
            updated_at=str(row.get("updated_at", "")),
        )
