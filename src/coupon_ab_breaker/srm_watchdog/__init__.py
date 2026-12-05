"""M4: Real-time Sample Ratio Mismatch (SRM) chi-square watchdog and zero-guard metrics."""

from coupon_ab_breaker.srm_watchdog.contracts import (
    ArmTrafficObservation,
    BucketConversionHealth,
    SRMReport,
)
from coupon_ab_breaker.srm_watchdog.service import SRMWatchdogService

__all__ = [
    "ArmTrafficObservation",
    "BucketConversionHealth",
    "SRMReport",
    "SRMWatchdogService",
]
