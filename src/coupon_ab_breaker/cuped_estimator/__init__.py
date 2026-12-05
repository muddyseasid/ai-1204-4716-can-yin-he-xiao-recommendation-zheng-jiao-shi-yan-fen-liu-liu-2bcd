"""M5: Point-in-Time CUPED variance reduction (Welford) and IPS position debiasing."""

from coupon_ab_breaker.cuped_estimator.contracts import (
    CupedEstimateReport,
    IPSDebiasedReport,
    RedemptionEventRecord,
    WelfordStats,
)
from coupon_ab_breaker.cuped_estimator.service import CupedEstimatorService

__all__ = [
    "CupedEstimateReport",
    "CupedEstimatorService",
    "IPSDebiasedReport",
    "RedemptionEventRecord",
    "WelfordStats",
]
