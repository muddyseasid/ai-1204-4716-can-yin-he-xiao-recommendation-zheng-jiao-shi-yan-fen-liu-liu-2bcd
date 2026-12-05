"""Order-independent rule priority arbitration and half-open attribution engine."""

from __future__ import annotations

from typing import Iterable

from coupon_ab_breaker.mutex_arbiter.contracts import (
    AttributionDecision,
    TargetingRule,
    TrafficContext,
)

DEFAULT_RULE_TYPE_RANK: dict[str, int] = {
    "BLACKLIST": 100,
    "WHITELIST": 80,
    "GRAYLIST": 60,
    "MUTEX_DOMAIN": 40,
    "DEFAULT_TRAFFIC": 10,
}


def in_half_open_window(ts: int, start_ts: int, end_ts: int) -> bool:
    """Check membership in half-open interval [start_ts, end_ts) (TRAP-23)."""
    if end_ts <= start_ts:
        return False
    return start_ts <= ts < end_ts


def rule_matches_context(rule: TargetingRule, ctx: TrafficContext) -> bool:
    """Return True if rule is enabled, active at ctx.request_ts, and matches attributes."""
    if not rule.enabled:
        return False
    if rule.layer_id != ctx.layer_id:
        return False
    if not in_half_open_window(ctx.request_ts, rule.window_start_ts, rule.window_end_ts):
        return False
    values = ctx.field_values(rule.match_field)
    if not values:
        return False
    target_set = set(rule.match_values)
    return any(val in target_set for val in values)


def arbitrate_matching_rules(
    rules: Iterable[TargetingRule],
    ctx: TrafficContext,
    type_rank_map: dict[str, int] | None = None,
) -> tuple[TargetingRule | None, tuple[str, ...]]:
    """Select the single winning rule independent of input ordering (TRAP-19).

    Precedence order:
    1. Rule category rank (BLACKLIST > WHITELIST > GRAYLIST > MUTEX_DOMAIN > DEFAULT_TRAFFIC)
    2. Explicit numeric rule.priority (descending)
    3. Deterministic lexical tie-breaker on rule.rule_id (ascending)
    """
    rank_table = type_rank_map or DEFAULT_RULE_TYPE_RANK
    matched = [rule for rule in rules if rule_matches_context(rule, ctx)]
    if not matched:
        return None, ()

    ordered = sorted(
        matched,
        key=lambda r: (
            -int(rank_table.get(r.rule_type.upper(), 0)),
            -int(r.priority),
            r.rule_id,
        ),
    )
    winner = ordered[0]
    candidate_ids = tuple(r.rule_id for r in ordered)
    return winner, candidate_ids


def evaluate_redemption_attribution(
    *,
    event_id: str,
    impression_ts: int,
    redemption_ts: int,
    window_seconds: int,
) -> AttributionDecision:
    """Attribute a dining coupon redemption within half-open [impression_ts, impression_ts + window) (TRAP-23)."""
    if window_seconds <= 0:
        return AttributionDecision(
            event_id=event_id,
            impression_ts=impression_ts,
            redemption_ts=redemption_ts,
            window_start_ts=impression_ts,
            window_end_ts=impression_ts,
            attributed=False,
            status_code="INVALID_WINDOW_DURATION",
        )
    window_start = int(impression_ts)
    window_end = window_start + int(window_seconds)
    if redemption_ts < window_start:
        return AttributionDecision(
            event_id=event_id,
            impression_ts=window_start,
            redemption_ts=redemption_ts,
            window_start_ts=window_start,
            window_end_ts=window_end,
            attributed=False,
            status_code="PRE_IMPRESSION_EVENT",
        )
    if redemption_ts == window_end:
        return AttributionDecision(
            event_id=event_id,
            impression_ts=window_start,
            redemption_ts=redemption_ts,
            window_start_ts=window_start,
            window_end_ts=window_end,
            attributed=False,
            status_code="BOUNDARY_EXCLUDED_HALF_OPEN",
        )
    if redemption_ts > window_end:
        return AttributionDecision(
            event_id=event_id,
            impression_ts=window_start,
            redemption_ts=redemption_ts,
            window_start_ts=window_start,
            window_end_ts=window_end,
            attributed=False,
            status_code="WINDOW_EXPIRED",
        )
    return AttributionDecision(
        event_id=event_id,
        impression_ts=window_start,
        redemption_ts=redemption_ts,
        window_start_ts=window_start,
        window_end_ts=window_end,
        attributed=True,
        status_code="ATTRIBUTED_IN_WINDOW",
    )


def assign_to_contiguous_window(
    event_ts: int,
    windows: Iterable[tuple[str, int, int]],
) -> list[str]:
    """Return every window_id whose half-open interval [start, end) contains event_ts."""
    hits: list[str] = []
    for window_id, start_ts, end_ts in windows:
        if in_half_open_window(event_ts, start_ts, end_ts):
            hits.append(window_id)
    return hits
