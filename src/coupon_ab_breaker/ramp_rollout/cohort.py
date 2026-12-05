"""Pure cohort/segment attribution logic for versioned ramp rollout (TRAP-56).

Arm membership for a user is a chain of half-open intervals ``[start_ts, end_ts)``.
A group switch at time ``t`` closes the previous segment at ``t`` and opens the
new segment at ``t`` itself, so an event exactly at the switch instant belongs to
the NEW arm (the boundary is inclusive on the new side, matching the
``[start, end)`` convention used throughout the engine).
"""

from __future__ import annotations

import hashlib
from typing import Any, Iterable, Sequence

from coupon_ab_breaker.ramp_rollout.contracts import EventAttributionItem


def stable_id(prefix: str, *parts: Any) -> str:
    """Deterministic opaque identifier derived from stable business keys."""
    material = "|".join(str(part) for part in parts).encode("utf-8")
    return prefix + hashlib.sha256(material).hexdigest()[:16]


def find_segment(
    segments: Sequence[dict[str, Any]], ts: int
) -> dict[str, Any] | None:
    """Return the segment whose half-open interval contains ``ts``."""
    for seg in segments:
        start = int(seg["start_ts"])
        end = seg.get("end_ts")
        if start <= ts and (end is None or ts < int(end)):
            return seg
    return None


def segments_by_user(segments: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for seg in segments:
        grouped.setdefault(str(seg["user_id"]), []).append(seg)
    for uid in grouped:
        grouped[uid].sort(key=lambda s: (int(s["start_ts"]), str(s["segment_id"])))
    return grouped


def attribute_event(
    event: dict[str, Any],
    user_segments: Sequence[dict[str, Any]] | None,
) -> EventAttributionItem:
    """Project one event onto the arm segment active at ``event_ts``.

    When no segment covers the timestamp the event keeps its stamped variant and
    is reported as ``NO_SEGMENT_FALLBACK_STAMPED``; callers that only persist
    ramp flows always have enrollment/switch segments.
    """
    event_ts = int(event["event_ts"])
    stamped = str(event["variant_id"])
    seg = find_segment(list(user_segments or []), event_ts)
    if seg is None:
        return EventAttributionItem(
            event_id=str(event["event_id"]),
            user_id=str(event["user_id"]),
            event_ts=event_ts,
            stamped_variant=stamped,
            attributed_variant=stamped,
            ratio_version=None,
            status_code="NO_SEGMENT_FALLBACK_STAMPED",
            reattributed=False,
        )
    attributed = str(seg["variant_id"])
    return EventAttributionItem(
        event_id=str(event["event_id"]),
        user_id=str(event["user_id"]),
        event_ts=event_ts,
        stamped_variant=stamped,
        attributed_variant=attributed,
        ratio_version=int(seg["ratio_version"]),
        status_code="ATTRIBUTED_TO_ARM_SEGMENT",
        reattributed=attributed != stamped,
    )


def attribute_events(
    events: Iterable[dict[str, Any]],
    segments_by_user_map: dict[str, list[dict[str, Any]]],
) -> list[EventAttributionItem]:
    return [
        attribute_event(ev, segments_by_user_map.get(str(ev["user_id"])))
        for ev in events
    ]


def aggregate_attributed_counts(
    events: Iterable[dict[str, Any]],
    attributions: Iterable[EventAttributionItem],
) -> dict[str, dict[str, dict[str, float]]]:
    """Aggregate exposures/redemptions/gmv by ``(ratio_version, attributed_variant)``.

    This is the enforcement point of "pre-switch exposure and redemption must not
    be counted into the new arm": counts follow the segment-active arm rather than
    the event's stamped (possibly restamped) variant.
    """
    event_by_id = {str(ev["event_id"]): ev for ev in events}
    counts: dict[str, dict[str, dict[str, float]]] = {}
    for item in attributions:
        version_key = f"v{item.ratio_version}" if item.ratio_version is not None else "vunknown"
        bucket = counts.setdefault(version_key, {}).setdefault(
            item.attributed_variant,
            {"exposures": 0, "redemptions": 0, "gmv_cents": 0.0},
        )
        bucket["exposures"] += 1
        ev = event_by_id.get(item.event_id, {})
        if bool(ev.get("redeemed")):
            bucket["redemptions"] += 1
        bucket["gmv_cents"] += float(ev.get("gmv_cents", 0.0) or 0.0)
    return counts


def resolve_ratio_version_for_ts(
    version_rows: Sequence[dict[str, Any]], ts: int
) -> int:
    """Resolve the ratio version governing an observation at ``ts`` by effective time."""
    candidates = [v for v in version_rows if int(v["effective_ts"]) <= ts]
    if not candidates:
        return max(int(v["version"]) for v in version_rows)
    return max(
        candidates,
        key=lambda v: (int(v["effective_ts"]), int(v["version"])),
    )["version"]
