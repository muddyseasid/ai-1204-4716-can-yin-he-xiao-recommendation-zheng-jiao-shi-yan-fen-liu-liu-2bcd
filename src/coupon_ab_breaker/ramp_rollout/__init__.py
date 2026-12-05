"""M8: Versioned ratio ramp rollout, receipted group switches, and cohort SRM."""

from coupon_ab_breaker.ramp_rollout.contracts import (
    ArmSegment,
    CohortAssignmentOutcome,
    CohortEnrollment,
    CohortSRMReport,
    EventAttributionItem,
    GroupSwitchReceipt,
    RampPublishOutcome,
    RampReconciliationReport,
    RatioVersionSnapshot,
)
from coupon_ab_breaker.ramp_rollout.service import RampRolloutService

__all__ = [
    "ArmSegment",
    "CohortAssignmentOutcome",
    "CohortEnrollment",
    "CohortSRMReport",
    "EventAttributionItem",
    "GroupSwitchReceipt",
    "RampPublishOutcome",
    "RampReconciliationReport",
    "RampRolloutService",
    "RatioVersionSnapshot",
]
