"""Service facade combining rule arbitration, orthogonal hashing, and breaker fallback."""

from __future__ import annotations

import hashlib
from typing import Any, Iterable

from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.mutex_arbiter.arbiter import (
    DEFAULT_RULE_TYPE_RANK,
    arbitrate_matching_rules,
    assign_to_contiguous_window,
    evaluate_redemption_attribution,
)
from coupon_ab_breaker.mutex_arbiter.contracts import (
    AssignmentReceipt,
    AttributionDecision,
    TargetingRule,
    TrafficContext,
)
from coupon_ab_breaker.ortho_hasher.service import OrthoHasherService


class MutexArbiterService:
    """Evaluates targeting overrides and mutex rules atop orthogonal hash routing."""

    def __init__(
        self,
        store: ExperimentStore,
        hasher_service: OrthoHasherService | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._hasher = hasher_service or OrthoHasherService(store)
        self._policy = policy if policy is not None else load_policy()

    def register_rules(self, rules: Iterable[TargetingRule]) -> int:
        payloads = [rule.to_dict() for rule in rules]
        return self._store.save_targeting_rules(payloads)

    def register_rules_from_dicts(self, raw_rules: Iterable[dict[str, Any]]) -> int:
        rules = [TargetingRule.from_dict(item) for item in raw_rules]
        return self.register_rules(rules)

    def list_rules(self, layer_id: str) -> list[TargetingRule]:
        return [
            TargetingRule.from_dict(row) for row in self._store.list_targeting_rules(layer_id)
        ]

    def assign_traffic(
        self,
        ctx: TrafficContext,
        persist_receipt: bool = True,
        override_rules: Iterable[TargetingRule] | None = None,
    ) -> AssignmentReceipt:
        """Arbitrate targeting rules and hash bucket routing with breaker protection."""
        base_route = self._hasher.route_user(user_id=ctx.user_id, layer_id=ctx.layer_id)
        rules = list(override_rules) if override_rules is not None else self.list_rules(ctx.layer_id)
        rank_map = self._policy.get("rule_priority_order", DEFAULT_RULE_TYPE_RANK)
        winner, candidate_ids = arbitrate_matching_rules(rules, ctx, type_rank_map=rank_map)

        experiment_id = base_route.experiment_id
        variant_id = base_route.variant_id
        matched_rule_id: str | None = None
        matched_rule_type: str | None = None
        forced_fallback = base_route.forced_control_fallback
        reason_code = base_route.reason_code

        if base_route.breaker_state == "OPEN":
            forced_fallback = True
            reason_code = "CIRCUIT_BREAKER_OPEN"
            if winner is not None and winner.rule_type == "BLACKLIST":
                matched_rule_id = winner.rule_id
                matched_rule_type = winner.rule_type
                variant_id = winner.target_variant
                reason_code = "BLACKLIST_WITH_BREAKER_OPEN"
        elif winner is not None:
            matched_rule_id = winner.rule_id
            matched_rule_type = winner.rule_type
            experiment_id = winner.experiment_id
            variant_id = winner.target_variant
            reason_code = f"RULE_OVERRIDE_{winner.rule_type}"

        receipt_seed = f"{ctx.request_id}|{ctx.user_id}|{ctx.layer_id}|{base_route.topology_version}|{base_route.breaker_version}"
        receipt_id = "rcpt_" + hashlib.sha256(receipt_seed.encode("utf-8")).hexdigest()[:16]

        receipt = AssignmentReceipt(
            receipt_id=receipt_id,
            request_id=ctx.request_id,
            user_id=ctx.user_id,
            layer_id=ctx.layer_id,
            experiment_id=experiment_id,
            variant_id=variant_id,
            bucket_id=base_route.bucket_id,
            topology_version=base_route.topology_version,
            topology_hash=base_route.topology_hash,
            breaker_state=base_route.breaker_state,
            breaker_version=base_route.breaker_version,
            forced_control_fallback=forced_fallback,
            matched_rule_id=matched_rule_id,
            matched_rule_type=matched_rule_type,
            candidate_rule_ids=candidate_ids,
            reason_code=reason_code,
            request_ts=int(ctx.request_ts or 0),
        )
        if persist_receipt:
            self._store.record_assignment_receipt(receipt.to_dict())
        return receipt

    def check_attribution(
        self,
        event_id: str,
        impression_ts: int,
        redemption_ts: int,
        window_seconds: int | None = None,
    ) -> AttributionDecision:
        duration = (
            window_seconds
            if window_seconds is not None
            else int(self._policy.get("default_attribution_window_seconds", 86400))
        )
        return evaluate_redemption_attribution(
            event_id=event_id,
            impression_ts=impression_ts,
            redemption_ts=redemption_ts,
            window_seconds=duration,
        )

    def resolve_contiguous_windows(
        self, event_ts: int, windows: Iterable[tuple[str, int, int]]
    ) -> list[str]:
        return assign_to_contiguous_window(event_ts, windows)
