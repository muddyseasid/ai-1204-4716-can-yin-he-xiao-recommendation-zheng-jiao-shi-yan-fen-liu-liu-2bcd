"""Service facade for SRM watchdog diagnostics backed by SQLite WAL logs."""

from __future__ import annotations

from typing import Any, Iterable

from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.layer_topology.contracts import LayerDefinition
from coupon_ab_breaker.srm_watchdog.chi_square import evaluate_srm_goodness_of_fit
from coupon_ab_breaker.srm_watchdog.contracts import ArmTrafficObservation, SRMReport
from coupon_ab_breaker.srm_watchdog.stratified import combine_stratified_reports


def _find_segment(segments: list[dict[str, Any]], ts: int) -> dict[str, Any] | None:
    """Return the half-open arm segment ``[start_ts, end_ts)`` containing ``ts``."""
    for seg in segments:
        start = int(seg["start_ts"])
        end = seg.get("end_ts")
        if start <= ts and (end is None or ts < int(end)):
            return seg
    return None


def _resolve_version_for_ts(version_rows: list[dict[str, Any]], ts: int) -> int:
    """Resolve the ratio version governing an observation by effective timestamp."""
    candidates = [v for v in version_rows if int(v["effective_ts"]) <= ts]
    if not candidates:
        return max(int(v["version"]) for v in version_rows)
    return max(candidates, key=lambda v: (int(v["effective_ts"]), int(v["version"])))["version"]


class SRMWatchdogService:
    """Monitors traffic split health against expected 10,000-bucket quotas."""

    def __init__(
        self,
        store: ExperimentStore,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._policy = policy if policy is not None else load_policy()

    def evaluate_observations(
        self,
        layer_id: str,
        experiment_id: str,
        observations: Iterable[ArmTrafficObservation],
        alpha: float | None = None,
        min_sample: int | None = None,
    ) -> SRMReport:
        eff_alpha = float(self._policy.get("srm_alpha", 0.001)) if alpha is None else alpha
        eff_min = int(self._policy.get("min_sample_for_srm", 100)) if min_sample is None else min_sample
        return evaluate_srm_goodness_of_fit(
            layer_id=layer_id,
            experiment_id=experiment_id,
            observations=observations,
            alpha=eff_alpha,
            min_sample=eff_min,
        )

    def evaluate_layer_from_store(
        self,
        layer_id: str,
        experiment_id: str | None = None,
        alpha: float | None = None,
        min_sample: int | None = None,
    ) -> SRMReport:
        """Compute SRM from persisted experiment-phase events.

        With a single ratio version this is the historical latest-ratio path. Once
        a layer has multiple versioned ratio rounds (or group-switch receipts), the
        check becomes version/cohort-stratified: each historical sample is matched
        against the ratio version governing its enrollment/segment/era instead of
        the newest ratio (TRAP-55), so a legal ramp no longer false-trips.
        """
        row = self._store.get_layer(layer_id)
        if row is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        layer = LayerDefinition.from_store_row(row)
        target_exp = experiment_id or (
            layer.allocations[0].experiment_id if layer.allocations else "unknown"
        )
        ratio_versions = self._store.list_ratio_versions(layer_id)
        switches = self._store.list_group_switches(layer_id)
        if len(ratio_versions) > 1 or switches:
            return self._evaluate_version_aware(
                layer=layer,
                target_exp=target_exp,
                alpha=alpha,
                min_sample=min_sample,
            )
        return self._evaluate_latest_ratio(
            layer=layer,
            target_exp=target_exp,
            alpha=alpha,
            min_sample=min_sample,
        )

    def _effective_alpha(self, alpha: float | None) -> float:
        return float(self._policy.get("srm_alpha", 0.001)) if alpha is None else float(alpha)

    def _effective_min_sample(self, min_sample: int | None) -> int:
        return int(self._policy.get("min_sample_for_srm", 100)) if min_sample is None else int(min_sample)

    def _evaluate_latest_ratio(
        self,
        *,
        layer: LayerDefinition,
        target_exp: str,
        alpha: float | None,
        min_sample: int | None,
    ) -> SRMReport:
        """Legacy SRM path: all experiment-phase events vs the current layer ratio."""
        layer_id = layer.layer_id
        eff_alpha = self._effective_alpha(alpha)
        eff_min = self._effective_min_sample(min_sample)
        expected_ratios = layer.expected_ratios(target_exp)
        events = self._store.list_redemption_events(
            layer_id=layer_id,
            experiment_id=target_exp,
            since_ts=layer.experiment_start_ts,
        )

        exposures_by_variant: dict[str, int] = {v: 0 for v in expected_ratios}
        redemptions_by_variant: dict[str, int] = {v: 0 for v in expected_ratios}
        for ev in events:
            variant = str(ev["variant_id"])
            exposures_by_variant[variant] = exposures_by_variant.get(variant, 0) + 1
            if ev["redeemed"]:
                redemptions_by_variant[variant] = redemptions_by_variant.get(variant, 0) + 1
            if variant not in expected_ratios:
                expected_ratios[variant] = 0.0

        observations = [
            ArmTrafficObservation(
                variant_id=variant,
                expected_ratio=ratio,
                observed_exposures=exposures_by_variant.get(variant, 0),
                observed_redemptions=redemptions_by_variant.get(variant, 0),
            )
            for variant, ratio in sorted(expected_ratios.items())
        ]
        return self.evaluate_observations(
            layer_id=layer_id,
            experiment_id=target_exp,
            observations=observations,
            alpha=eff_alpha,
            min_sample=eff_min,
        )

    def _version_ratios(
        self, version_row: dict[str, Any], target_exp: str
    ) -> dict[str, float]:
        allocations = version_row.get("allocations", [])
        scoped = [
            a for a in allocations if str(a.get("experiment_id", target_exp)) == target_exp
        ] or list(allocations)
        total_buckets = int(version_row.get("total_buckets", 0)) or 10000
        return {
            str(a["variant_id"]): int(a["bucket_count"]) / total_buckets
            for a in scoped
        }

    def _evaluate_version_aware(
        self,
        *,
        layer: LayerDefinition,
        target_exp: str,
        alpha: float | None,
        min_sample: int | None,
    ) -> SRMReport:
        """Stratified SRM keyed by the ratio version governing each observation."""
        layer_id = layer.layer_id
        eff_alpha = self._effective_alpha(alpha)
        eff_min = self._effective_min_sample(min_sample)

        version_rows = self._store.list_ratio_versions(layer_id)
        ratios_by_version: dict[int, dict[str, float]] = {
            int(v["version"]): self._version_ratios(v, target_exp) for v in version_rows
        }
        segments_by_user: dict[str, list[dict[str, Any]]] = {}
        for seg in self._store.list_arm_segments(layer_id):
            segments_by_user.setdefault(str(seg["user_id"]), []).append(seg)
        for uid in segments_by_user:
            segments_by_user[uid].sort(key=lambda s: (int(s["start_ts"]), str(s["segment_id"])))

        events = self._store.list_redemption_events(
            layer_id=layer_id,
            experiment_id=target_exp,
            since_ts=layer.experiment_start_ts,
        )
        # strata_counts[version][variant] = [exposures, redemptions]
        strata_counts: dict[int, dict[str, list[int]]] = {}
        for ev in events:
            ev_ts = int(ev["event_ts"])
            user_segments = segments_by_user.get(str(ev["user_id"]))
            seg = _find_segment(user_segments or [], ev_ts) if user_segments else None
            if seg is not None:
                version = int(seg["ratio_version"])
                arm = str(seg["variant_id"])
            else:
                version = _resolve_version_for_ts(version_rows, ev_ts)
                arm = str(ev["variant_id"])
            bucket = strata_counts.setdefault(version, {}).setdefault(arm, [0, 0])
            bucket[0] += 1
            if ev["redeemed"]:
                bucket[1] += 1

        if not strata_counts:
            return self._evaluate_latest_ratio(
                layer=layer,
                target_exp=target_exp,
                alpha=alpha,
                min_sample=min_sample,
            )

        reports: list[SRMReport] = []
        for version in sorted(strata_counts):
            ratios = ratios_by_version.get(version, layer.expected_ratios(target_exp))
            counts = strata_counts[version]
            variant_ids = sorted(set(ratios) | set(counts))
            observations = [
                ArmTrafficObservation(
                    variant_id=variant,
                    expected_ratio=float(ratios.get(variant, 0.0)),
                    observed_exposures=int(counts.get(variant, [0, 0])[0]),
                    observed_redemptions=int(counts.get(variant, [0, 0])[1]),
                )
                for variant in variant_ids
            ]
            reports.append(
                evaluate_srm_goodness_of_fit(
                    layer_id=f"{layer_id}#ratio_v{version}",
                    experiment_id=target_exp,
                    observations=observations,
                    alpha=eff_alpha,
                    min_sample=eff_min,
                )
            )
        return combine_stratified_reports(
            layer_id=layer_id,
            experiment_id=target_exp,
            reports=reports,
            alpha=eff_alpha,
            min_sample=eff_min,
        )

    def evaluate_cohort_observations(
        self,
        *,
        layer_id: str,
        experiment_id: str,
        cohort_groups: Iterable[tuple[int, Iterable[ArmTrafficObservation]]],
        alpha: float | None = None,
        min_sample: int | None = None,
    ) -> SRMReport:
        """Run one chi-square per enrollment-cohort ratio version and combine them."""
        eff_alpha = self._effective_alpha(alpha)
        eff_min = self._effective_min_sample(min_sample)
        reports = [
            evaluate_srm_goodness_of_fit(
                layer_id=f"{layer_id}#cohort_v{version}",
                experiment_id=experiment_id,
                observations=list(observations),
                alpha=eff_alpha,
                min_sample=eff_min,
            )
            for version, observations in cohort_groups
        ]
        return combine_stratified_reports(
            layer_id=layer_id,
            experiment_id=experiment_id,
            reports=reports,
            alpha=eff_alpha,
            min_sample=eff_min,
            ok_status="COHORT_SRM_OK",
            detected_status="COHORT_SRM_DETECTED",
        )
