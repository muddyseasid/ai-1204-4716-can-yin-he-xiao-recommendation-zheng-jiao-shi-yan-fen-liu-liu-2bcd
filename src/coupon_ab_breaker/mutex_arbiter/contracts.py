"""Contracts for rule-priority traffic arbitration and half-open attribution windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TargetingRule:
    """Audience override or mutual-exclusion rule scoped to a half-open time window."""

    rule_id: str
    layer_id: str
    experiment_id: str
    rule_type: str  # BLACKLIST | WHITELIST | GRAYLIST | MUTEX_DOMAIN | DEFAULT_TRAFFIC
    priority: int
    target_variant: str
    match_field: str  # user_id | city_id | merchant_tier | crowd_tag
    match_values: tuple[str, ...]
    window_start_ts: int
    window_end_ts: int
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "rule_type": self.rule_type,
            "priority": self.priority,
            "target_variant": self.target_variant,
            "match_field": self.match_field,
            "match_values": list(self.match_values),
            "window_start_ts": self.window_start_ts,
            "window_end_ts": self.window_end_ts,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> TargetingRule:
        return cls(
            rule_id=str(payload["rule_id"]),
            layer_id=str(payload["layer_id"]),
            experiment_id=str(payload["experiment_id"]),
            rule_type=str(payload["rule_type"]).upper(),
            priority=int(payload.get("priority", 0)),
            target_variant=str(payload["target_variant"]),
            match_field=str(payload["match_field"]),
            match_values=tuple(str(v) for v in payload.get("match_values", ())),
            window_start_ts=int(payload["window_start_ts"]),
            window_end_ts=int(payload["window_end_ts"]),
            enabled=bool(payload.get("enabled", True)),
        )


@dataclass(frozen=True)
class TrafficContext:
    """Incoming dining coupon recommendation traffic request."""

    request_id: str
    user_id: str
    layer_id: str
    request_ts: int
    city_id: str = ""
    merchant_tier: str = ""
    crowd_tags: tuple[str, ...] = ()
    extra_attrs: dict[str, str] = field(default_factory=dict)

    def field_values(self, field_name: str) -> tuple[str, ...]:
        if field_name == "user_id":
            return (self.user_id,)
        if field_name == "city_id":
            return (self.city_id,) if self.city_id else ()
        if field_name == "merchant_tier":
            return (self.merchant_tier,) if self.merchant_tier else ()
        if field_name == "crowd_tag":
            return self.crowd_tags
        val = self.extra_attrs.get(field_name)
        return (val,) if val else ()


@dataclass(frozen=True)
class AssignmentReceipt:
    """Final arbitrated routing receipt persisted for downstream reconciliation."""

    receipt_id: str
    request_id: str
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
    matched_rule_id: str | None
    matched_rule_type: str | None
    candidate_rule_ids: tuple[str, ...]
    reason_code: str
    request_ts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "request_id": self.request_id,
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
            "matched_rule_id": self.matched_rule_id,
            "matched_rule_type": self.matched_rule_type,
            "candidate_rule_ids": list(self.candidate_rule_ids),
            "reason_code": self.reason_code,
            "request_ts": self.request_ts,
        }


@dataclass(frozen=True)
class AttributionDecision:
    """Result of checking whether a coupon redemption falls in [start_ts, end_ts)."""

    event_id: str
    impression_ts: int
    redemption_ts: int
    window_start_ts: int
    window_end_ts: int
    attributed: bool
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "impression_ts": self.impression_ts,
            "redemption_ts": self.redemption_ts,
            "window_start_ts": self.window_start_ts,
            "window_end_ts": self.window_end_ts,
            "attributed": self.attributed,
            "status_code": self.status_code,
        }
