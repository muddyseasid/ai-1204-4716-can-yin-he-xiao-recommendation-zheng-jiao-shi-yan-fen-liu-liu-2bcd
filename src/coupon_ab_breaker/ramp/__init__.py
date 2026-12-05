"""Short alias package for M8 versioned ramp rollout.

The canonical implementation lives in :mod:`coupon_ab_breaker.ramp_rollout`; this
package re-exports its public surface so callers can use either import path.
"""

from coupon_ab_breaker.ramp_rollout import (
    ArmSegment,
    CohortAssignmentOutcome,
    CohortEnrollment,
    CohortSRMReport,
    EventAttributionItem,
    GroupSwitchReceipt,
    RampPublishOutcome,
    RampReconciliationReport,
    RampRolloutService,
    RatioVersionSnapshot,
)

# Semantic aliases for callers that name the service after the domain action.
RampService = RampRolloutService
RolloutService = RampRolloutService
CohortRampService = RampRolloutService

__all__ = [
    "ArmSegment",
    "CohortAssignmentOutcome",
    "CohortEnrollment",
    "CohortSRMReport",
    "CohortRampService",
    "EventAttributionItem",
    "GroupSwitchReceipt",
    "RampPublishOutcome",
    "RampReconciliationReport",
    "RampRolloutService",
    "RampService",
    "RatioVersionSnapshot",
    "RolloutService",
]
