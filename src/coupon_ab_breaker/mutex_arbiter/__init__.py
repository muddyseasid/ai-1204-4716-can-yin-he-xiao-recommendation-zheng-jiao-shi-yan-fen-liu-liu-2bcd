"""M3: Mutex experiment arbitration, priority rule evaluation, and half-open windows."""

from coupon_ab_breaker.mutex_arbiter.contracts import (
    AssignmentReceipt,
    AttributionDecision,
    TargetingRule,
    TrafficContext,
)
from coupon_ab_breaker.mutex_arbiter.service import MutexArbiterService

__all__ = [
    "AssignmentReceipt",
    "AttributionDecision",
    "MutexArbiterService",
    "TargetingRule",
    "TrafficContext",
]
