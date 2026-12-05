"""Service facade for versioned ratio ramp rollout and cohort-aware reconciliation (M8)."""

from __future__ import annotations

import threading
import time
from typing import Any, Iterable

from coupon_ab_breaker.core.exp_store import ExperimentStore, utc_now_iso, load_policy
from coupon_ab_breaker.layer_topology.contracts import (
    LayerUpdateRequest,
    VariantWeightSpec,
)
from coupon_ab_breaker.layer_topology.service import LayerTopologyService
from coupon_ab_breaker.mutex_arbiter.contracts import TrafficContext
from coupon_ab_breaker.mutex_arbiter.service import MutexArbiterService
from coupon_ab_breaker.ortho_hasher.hash_router import locate_allocation
from coupon_ab_breaker.ortho_hasher.service import OrthoHasherService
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
from coupon_ab_breaker.ramp_rollout.cohort import (
    aggregate_attributed_counts,
    attribute_events,
    segments_by_user,
    stable_id,
)
from coupon_ab_breaker.srm_watchdog.chi_square import evaluate_srm_goodness_of_fit
from coupon_ab_breaker.srm_watchdog.contracts import ArmTrafficObservation
from coupon_ab_breaker.srm_watchdog.service import SRMWatchdogService
from coupon_ab_breaker.srm_watchdog.stratified import combine_stratified_reports


class RampRolloutService:
    """Versioned ramp publishing plus receipted group switches and cohort checks."""

    def __init__(
        self,
        store: ExperimentStore,
        policy: dict[str, Any] | None = None,
        *,
        topology_service: LayerTopologyService | None = None,
        hasher_service: OrthoHasherService | None = None,
        arbiter_service: MutexArbiterService | None = None,
        srm_service: SRMWatchdogService | None = None,
    ) -> None:
        self._store = store
        self._policy = policy if policy is not None else load_policy()
        self._topology = topology_service or LayerTopologyService(store, self._policy)
        self._hasher = hasher_service or OrthoHasherService(store, self._topology)
        self._arbiter = arbiter_service or MutexArbiterService(
            store, self._hasher, self._policy
        )
        self._srm = srm_service or SRMWatchdogService(store, self._policy)
        # The read-modify-write cohort/switch state machine is serialized per process.
        self._track_lock = threading.RLock()

    # ------------------------------------------------------------------ publishing

    def publish_ratio_version(
        self,
        payload: dict[str, Any] | None = None,
        *,
        request: LayerUpdateRequest | None = None,
        expected_version: int | None = None,
        ramp_round: int | None = None,
        reason: str = "RAMP_SCALE_PUBLISH",
        change_kind: str | None = None,
        effective_ts: int | None = None,
        now_ts: int | None = None,
        note: str = "",
    ) -> RampPublishOutcome:
        """Allocate the new ratio, persist the immutable version, and invalidate old verdicts.

        The new ratio is routing-effective immediately (the topology hash changes and
        the versioned route cache invalidates), so ramp traffic gets the new share
        without any extra gate. ``effective_ts`` pins the time used for historical
        version stratification; defaults to the current clock.
        """
        if request is None:
            if payload is None:
                raise ValueError("publish_ratio_version requires a payload or LayerUpdateRequest")
            request = self._build_request_from_payload(payload, expected_version)

        clock_ts = int(now_ts if now_ts is not None else time.time())
        eff_ts = int(effective_ts if effective_ts is not None else clock_ts)

        layer = self._topology.register_or_update_layer(request)
        version = int(layer.version)
        primary_exp = request.variants[0].experiment_id if request.variants else layer.layer_id
        kind = change_kind or ("INITIAL" if version == 1 else "RAMP_UP" if ramp_round else "RATIO_UPDATE")
        snapshot = RatioVersionSnapshot(
            layer_id=layer.layer_id,
            version=version,
            experiment_id=primary_exp,
            salt=layer.salt,
            topology_hash=layer.topology_hash,
            total_buckets=layer.total_buckets,
            allocations=layer.allocations,
            weights=tuple(spec.to_dict() for spec in request.variants),
            ramp_round=ramp_round,
            change_kind=kind,
            reason=reason,
            effective_ts=eff_ts,
            published_at=utc_now_iso(),
            parent_version=None if version <= 1 else version - 1,
            note=note,
        )
        self._store.save_ratio_version_snapshot(snapshot.to_row_dict())
        superseded = self._store.mark_verdicts_superseded(layer.layer_id, version)
        return RampPublishOutcome(
            snapshot=snapshot,
            layer=layer.to_dict(),
            superseded_verdicts=superseded,
        )

    def publish_from_dict(self, payload: dict[str, Any]) -> RampPublishOutcome:
        return self.publish_ratio_version(payload)

    @staticmethod
    def _build_request_from_payload(
        payload: dict[str, Any], expected_version: int | None
    ) -> LayerUpdateRequest:
        variants = tuple(
            VariantWeightSpec(
                experiment_id=str(item["experiment_id"]),
                variant_id=str(item["variant_id"]),
                weight=float(item["weight"]),
                is_control=bool(item.get("is_control", False)),
            )
            for item in payload["variants"]
        )
        exp_version = expected_version
        if exp_version is None and payload.get("expected_version") is not None:
            exp_version = int(payload["expected_version"])
        return LayerUpdateRequest(
            layer_id=str(payload["layer_id"]),
            layer_name=str(payload.get("layer_name", payload["layer_id"])),
            domain_id=str(payload.get("domain_id", "dining_coupon_default")),
            salt=str(payload["salt"]),
            variants=variants,
            experiment_start_ts=int(payload["experiment_start_ts"]),
            total_buckets=int(payload.get("total_buckets", 10000)),
            expected_version=exp_version,
        )

    def list_ratio_versions(self, layer_id: str) -> list[RatioVersionSnapshot]:
        return [RatioVersionSnapshot.from_row(row) for row in self._store.list_ratio_versions(layer_id)]

    def get_ratio_version(self, layer_id: str, version: int) -> RatioVersionSnapshot | None:
        row = self._store.get_ratio_version(layer_id, version)
        return RatioVersionSnapshot.from_row(row) if row is not None else None

    # ------------------------------------------------------- cohort-aware assignment

    def assign_cohort(
        self,
        ctx: TrafficContext,
        *,
        persist_receipt: bool = True,
    ) -> CohortAssignmentOutcome:
        """Route via the arbiters, then record enrollment and any ratio-driven switch.

        The tracked arm is the **hash/ratio arm** located from the receipt bucket and
        the current version's bucket intervals — rule overrides and breaker fallback
        change the served variant on the receipt but are never mistaken for a ratio
        group switch.
        """
        with self._track_lock:
            receipt = self._arbiter.assign_traffic(ctx, persist_receipt=persist_receipt)
            layer = self._topology.get_layer(ctx.layer_id)
            if layer is None:
                raise KeyError(f"unknown layer_id: {ctx.layer_id}")
            alloc = locate_allocation(layer, int(receipt.bucket_id))
            hash_variant = str(alloc.variant_id)
            experiment_id = str(alloc.experiment_id)
            now_ts = int(ctx.request_ts or time.time())
            iso_now = utc_now_iso()

            cohort_row = self._store.get_cohort(ctx.layer_id, ctx.user_id)
            if cohort_row is None:
                cohort = CohortEnrollment(
                    cohort_id=stable_id("coh_", ctx.layer_id, ctx.user_id),
                    layer_id=ctx.layer_id,
                    experiment_id=experiment_id,
                    user_id=ctx.user_id,
                    enrolled_at=now_ts,
                    enrollment_ratio_version=int(layer.version),
                    enrollment_variant=hash_variant,
                    bucket_id=int(receipt.bucket_id),
                    first_request_id=ctx.request_id,
                    created_at=iso_now,
                )
                self._store.save_cohort(cohort.to_dict())
            else:
                cohort = CohortEnrollment(
                    cohort_id=cohort_row["cohort_id"],
                    layer_id=cohort_row["layer_id"],
                    experiment_id=cohort_row["experiment_id"],
                    user_id=cohort_row["user_id"],
                    enrolled_at=int(cohort_row["enrolled_at"]),
                    enrollment_ratio_version=int(cohort_row["enrollment_ratio_version"]),
                    enrollment_variant=cohort_row["enrollment_variant"],
                    bucket_id=int(cohort_row["bucket_id"]),
                    first_request_id=cohort_row["first_request_id"],
                    created_at=cohort_row.get("created_at", ""),
                )

            state = self._store.get_user_arm_state(ctx.layer_id, ctx.user_id)
            version_row = self._store.get_ratio_version(ctx.layer_id, int(layer.version))
            ratio_effective_ts = (
                int(version_row["effective_ts"]) if version_row is not None else None
            )
            switch: GroupSwitchReceipt | None = None

            if state is None:
                segment = ArmSegment(
                    segment_id=stable_id(
                        "seg_", ctx.layer_id, ctx.user_id, now_ts, hash_variant, layer.version
                    ),
                    layer_id=ctx.layer_id,
                    experiment_id=experiment_id,
                    user_id=ctx.user_id,
                    variant_id=hash_variant,
                    ratio_version=int(layer.version),
                    start_ts=now_ts,
                    end_ts=None,
                    source_switch_id=None,
                    created_at=iso_now,
                )
                self._store.insert_arm_segment(segment.to_dict())
                self._store.upsert_user_arm_state(
                    {
                        "layer_id": ctx.layer_id,
                        "user_id": ctx.user_id,
                        "current_variant": hash_variant,
                        "current_ratio_version": int(layer.version),
                        "segment_start_ts": now_ts,
                        "last_switch_id": None,
                        "last_receipt_id": receipt.receipt_id,
                        "updated_at": iso_now,
                    }
                )
            elif str(state["current_variant"]) != hash_variant:
                switch_id = stable_id(
                    "swt_",
                    ctx.layer_id,
                    ctx.user_id,
                    int(state["current_ratio_version"]),
                    int(layer.version),
                    state["current_variant"],
                    hash_variant,
                )
                switch = GroupSwitchReceipt(
                    switch_id=switch_id,
                    receipt_id=receipt.receipt_id,
                    request_id=ctx.request_id,
                    layer_id=ctx.layer_id,
                    experiment_id=experiment_id,
                    user_id=ctx.user_id,
                    from_variant=str(state["current_variant"]),
                    to_variant=hash_variant,
                    from_ratio_version=int(state["current_ratio_version"]),
                    to_ratio_version=int(layer.version),
                    bucket_id=int(receipt.bucket_id),
                    switch_ts=now_ts,
                    switch_at=iso_now,
                    ratio_effective_ts=ratio_effective_ts,
                    served_variant=str(receipt.variant_id),
                    breaker_state=str(receipt.breaker_state),
                    breaker_version=int(receipt.breaker_version),
                    forced_control_fallback=bool(receipt.forced_control_fallback),
                    matched_rule_id=receipt.matched_rule_id,
                    reason_code="RATIO_BOUNDARY_MOVE",
                    created_at=iso_now,
                )
                self._store.insert_group_switch(switch.to_dict())
                self._store.close_open_arm_segments(ctx.layer_id, ctx.user_id, now_ts)
                segment = ArmSegment(
                    segment_id=stable_id("seg_", switch_id),
                    layer_id=ctx.layer_id,
                    experiment_id=experiment_id,
                    user_id=ctx.user_id,
                    variant_id=hash_variant,
                    ratio_version=int(layer.version),
                    start_ts=now_ts,
                    end_ts=None,
                    source_switch_id=switch_id,
                    created_at=iso_now,
                )
                self._store.insert_arm_segment(segment.to_dict())
                self._store.upsert_user_arm_state(
                    {
                        "layer_id": ctx.layer_id,
                        "user_id": ctx.user_id,
                        "current_variant": hash_variant,
                        "current_ratio_version": int(layer.version),
                        "segment_start_ts": now_ts,
                        "last_switch_id": switch_id,
                        "last_receipt_id": receipt.receipt_id,
                        "updated_at": iso_now,
                    }
                )
            else:
                self._store.upsert_user_arm_state(
                    {
                        "layer_id": ctx.layer_id,
                        "user_id": ctx.user_id,
                        "current_variant": hash_variant,
                        "current_ratio_version": int(layer.version),
                        "segment_start_ts": int(state["segment_start_ts"]),
                        "last_switch_id": state.get("last_switch_id"),
                        "last_receipt_id": receipt.receipt_id,
                        "updated_at": iso_now,
                    }
                )

            arm_state = self._store.get_user_arm_state(ctx.layer_id, ctx.user_id) or {}
            return CohortAssignmentOutcome(
                receipt=receipt,
                cohort=cohort,
                switch=switch,
                arm_state=arm_state,
            )

    def list_switches(self, layer_id: str, user_id: str | None = None) -> list[dict[str, Any]]:
        return self._store.list_group_switches(layer_id, user_id=user_id)

    def list_cohorts(self, layer_id: str) -> list[dict[str, Any]]:
        return self._store.list_cohorts(layer_id)

    def list_segments(self, layer_id: str, user_id: str | None = None) -> list[dict[str, Any]]:
        return self._store.list_arm_segments(layer_id, user_id=user_id)

    # ------------------------------------------------------------- cohort SRM

    def evaluate_cohort_srm(
        self,
        layer_id: str,
        experiment_id: str | None = None,
        alpha: float | None = None,
        min_sample: int | None = None,
    ) -> CohortSRMReport:
        """Check each enrollment cohort against the ratio of its enrollment version."""
        layer = self._topology.get_layer(layer_id)
        if layer is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        target_exp = experiment_id or (
            layer.allocations[0].experiment_id if layer.allocations else "unknown"
        )
        eff_alpha = (
            float(self._policy.get("srm_alpha", 0.001)) if alpha is None else float(alpha)
        )
        eff_min = (
            int(self._policy.get("min_sample_for_srm", 100))
            if min_sample is None
            else int(min_sample)
        )

        cohorts = self._store.list_cohorts(layer_id)
        version_rows = {v["version"]: v for v in self._store.list_ratio_versions(layer_id)}
        groups: dict[int, list[dict[str, Any]]] = {}
        for cohort in cohorts:
            groups.setdefault(int(cohort["enrollment_ratio_version"]), []).append(cohort)

        reports: list[Any] = []
        for version in sorted(groups):
            row = version_rows.get(version)
            ratios = (
                RatioVersionSnapshot.from_row(row).expected_ratios(target_exp)
                if row is not None
                else layer.expected_ratios(target_exp)
            )
            counts: dict[str, int] = {}
            for cohort in groups[version]:
                arm = str(cohort["enrollment_variant"])
                counts[arm] = counts.get(arm, 0) + 1
            variant_ids = sorted(set(ratios) | set(counts))
            observations = [
                ArmTrafficObservation(
                    variant_id=variant,
                    expected_ratio=float(ratios.get(variant, 0.0)),
                    observed_exposures=int(counts.get(variant, 0)),
                )
                for variant in variant_ids
            ]
            reports.append(
                evaluate_srm_goodness_of_fit(
                    layer_id=f"{layer_id}#enrollment_cohort_v{version}",
                    experiment_id=target_exp,
                    observations=observations,
                    alpha=eff_alpha,
                    min_sample=eff_min,
                )
            )

        combined = combine_stratified_reports(
            layer_id=layer_id,
            experiment_id=target_exp,
            reports=reports,
            alpha=eff_alpha,
            min_sample=eff_min,
            ok_status="COHORT_SRM_OK",
            detected_status="COHORT_SRM_DETECTED",
            zero_conversion_status="COHORT_SRM_OK_ZERO_CONVERSION",
        )
        switch_count = len(self._store.list_group_switches(layer_id))
        notes = (
            "Each enrollment cohort is checked against the ratio version active at "
            "its first assignment; the newest ratio is never applied to older cohorts (TRAP-55).",
        )
        return CohortSRMReport(
            layer_id=layer_id,
            experiment_id=target_exp,
            mode="ENROLLMENT_COHORT",
            sample_unit="users",
            total_samples=len(cohorts),
            cohort_count=len(groups),
            switch_count=switch_count,
            chi_square_stat=combined.chi_square_stat,
            degrees_of_freedom=combined.degrees_of_freedom,
            p_value=combined.p_value,
            alpha=eff_alpha,
            srm_detected=combined.srm_detected,
            status_code=combined.status_code,
            strata=tuple(reports),
            notes=notes,
        )

    def evaluate_version_aware_event_srm(
        self,
        layer_id: str,
        experiment_id: str | None = None,
        alpha: float | None = None,
        min_sample: int | None = None,
    ) -> Any:
        """Event-level SRM stratified by the ratio version governing each event."""
        return self._srm.evaluate_layer_from_store(
            layer_id=layer_id,
            experiment_id=experiment_id,
            alpha=alpha,
            min_sample=min_sample,
        )

    # ------------------------------------------------------- event attribution

    def attribute_event_ledger(
        self,
        layer_id: str,
        experiment_id: str | None = None,
    ) -> dict[str, Any]:
        """Project persisted events onto half-open arm segments and aggregate arm counts."""
        layer = self._topology.get_layer(layer_id)
        if layer is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        target_exp = experiment_id or (
            layer.allocations[0].experiment_id if layer.allocations else "unknown"
        )
        events = self._store.list_redemption_events(
            layer_id=layer_id,
            experiment_id=target_exp,
            since_ts=layer.experiment_start_ts,
        )
        seg_map = segments_by_user(self._store.list_arm_segments(layer_id))
        items: list[EventAttributionItem] = attribute_events(events, seg_map)
        counts = aggregate_attributed_counts(events, items)
        return {
            "layer_id": layer_id,
            "experiment_id": target_exp,
            "event_count": len(events),
            "attributed_count": sum(
                1 for item in items if item.status_code == "ATTRIBUTED_TO_ARM_SEGMENT"
            ),
            "unattributed_count": sum(
                1 for item in items if item.status_code == "NO_SEGMENT_FALLBACK_STAMPED"
            ),
            "reattributed_count": sum(1 for item in items if item.reattributed),
            "arm_counts": counts,
            "events": [item.to_dict() for item in items],
        }

    # ------------------------------------------------------------- reconciliation

    def reconcile_ramp(
        self, layer_id: str, experiment_id: str | None = None
    ) -> RampReconciliationReport:
        """Reconcile ratio versions, receipts, switch receipts, segments, and verdicts."""
        layer = self._topology.get_layer(layer_id)
        if layer is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        target_exp = experiment_id or (
            layer.allocations[0].experiment_id if layer.allocations else "unknown"
        )
        findings: list[str] = []

        version_rows = self._store.list_ratio_versions(layer_id)
        version_map = {int(v["version"]): v for v in version_rows}
        current_version = int(layer.version)
        current_hash = str(layer.topology_hash)
        if not version_rows or int(version_rows[-1]["version"]) != current_version:
            findings.append(
                f"current layer version {current_version} has no immutable ratio snapshot"
            )
        else:
            latest_row = version_rows[-1]
            if str(latest_row["topology_hash"]) != current_hash:
                findings.append(
                    f"ratio snapshot hash for v{current_version} does not match layer topology"
                )

        receipts = self._store.list_assignment_receipts(layer_id)
        receipt_ids = {str(r["receipt_id"]) for r in receipts}
        known_versions = set(version_map)
        unknown_receipts = [
            r for r in receipts if int(r["topology_version"]) not in known_versions
        ]
        for rcpt in unknown_receipts[:10]:
            findings.append(
                f"receipt {rcpt['receipt_id']} references unknown ratio version "
                f"v{rcpt['topology_version']}"
            )

        switches = self._store.list_group_switches(layer_id)
        switch_keys = {
            (str(s["user_id"]), str(s["to_variant"]), int(s["to_ratio_version"]))
            for s in switches
        }
        orphan_switches = [s for s in switches if str(s["receipt_id"]) not in receipt_ids]
        for sw in orphan_switches[:10]:
            findings.append(
                f"switch receipt {sw['switch_id']} has no backing assignment receipt "
                f"{sw['receipt_id']}"
            )

        segments = self._store.list_arm_segments(layer_id)
        seg_map = segments_by_user(segments)
        chain_ok = True
        for uid, user_segs in seg_map.items():
            for prev, cur in zip(user_segs, user_segs[1:]):
                if prev.get("end_ts") is None or int(prev["end_ts"]) != int(cur["start_ts"]):
                    chain_ok = False
                    findings.append(
                        f"arm segment chain broken for user {uid}: segment {prev['segment_id']} "
                        f"end={prev.get('end_ts')} does not meet {cur['segment_id']} start="
                        f"{cur['start_ts']}"
                    )

        missing_moves = 0
        receipts_by_user: dict[str, list[dict[str, Any]]] = {}
        for rcpt in receipts:
            receipts_by_user.setdefault(str(rcpt["user_id"]), []).append(rcpt)
        for uid, user_receipts in receipts_by_user.items():
            ordered = sorted(
                user_receipts,
                key=lambda r: (
                    int(r["assigned_ts"]) if r.get("assigned_ts") is not None else 0,
                    str(r["receipt_id"]),
                ),
            )
            prev_arm: str | None = None
            prev_version: int | None = None
            for rcpt in ordered:
                vrow = version_map.get(int(rcpt["topology_version"]))
                arm: str | None = None
                if vrow is not None:
                    arm = self._hash_arm_from_version_row(vrow, int(rcpt["bucket_id"]))
                if arm is None:
                    continue
                if prev_arm is not None and arm != prev_arm and prev_version is not None:
                    key = (uid, arm, int(rcpt["topology_version"]))
                    if key not in switch_keys:
                        missing_moves += 1
                        findings.append(
                            f"boundary move for user {uid} {prev_arm}@v{prev_version} -> "
                            f"{arm}@v{rcpt['topology_version']} on receipt {rcpt['receipt_id']} "
                            f"has no group-switch receipt"
                        )
                prev_arm = arm
                prev_version = int(rcpt["topology_version"])

        ledgers = self._store.list_verdict_ledgers(layer_id)
        valid_verdicts = sum(1 for v in ledgers if str(v.get("validity", "VALID")) == "VALID")
        superseded_verdicts = sum(
            1 for v in ledgers if str(v.get("validity", "VALID")) == "SUPERSEDED"
        )

        reconciliation_ok = (
            not unknown_receipts
            and not orphan_switches
            and chain_ok
            and missing_moves == 0
            and not any("ratio snapshot" in f for f in findings)
        )
        return RampReconciliationReport(
            layer_id=layer_id,
            experiment_id=target_exp,
            ratio_version_count=len(version_rows),
            current_version=current_version,
            current_hash=current_hash,
            receipts_total=len(receipts),
            receipts_known_version=len(receipts) - len(unknown_receipts),
            receipts_unknown_version=len(unknown_receipts),
            cohort_count=len(self._store.list_cohorts(layer_id)),
            switch_count=len(switches),
            orphan_switch_count=len(orphan_switches),
            segment_chain_ok=chain_ok,
            missing_switch_for_boundary_move=missing_moves,
            valid_verdict_count=valid_verdicts,
            superseded_verdict_count=superseded_verdicts,
            reconciliation_ok=reconciliation_ok,
            findings=tuple(findings),
        )

    @staticmethod
    def _hash_arm_from_version_row(version_row: dict[str, Any], bucket_id: int) -> str | None:
        for alloc in version_row.get("allocations", []):
            start = int(alloc["start_bucket"])
            end = int(alloc["end_bucket"])
            if start <= bucket_id < end:
                return str(alloc["variant_id"])
        return None

    def backfill_cohorts_from_receipts(self, layer_id: str) -> int:
        """Create enrollment cohorts from the earliest persisted receipt per user.

        Useful when traffic was routed by the legacy arbiter before the ramp service
        was enabled; switch detection still runs on subsequent ``assign_cohort`` calls.
        """
        layer = self._topology.get_layer(layer_id)
        if layer is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        version_map = {
            int(v["version"]): v for v in self._store.list_ratio_versions(layer_id)
        }
        receipts = self._store.list_assignment_receipts(layer_id)
        earliest: dict[str, dict[str, Any]] = {}
        for rcpt in receipts:
            uid = str(rcpt["user_id"])
            if uid not in earliest or (
                rcpt.get("assigned_ts") or 0
            ) < (earliest[uid].get("assigned_ts") or 0):
                earliest[uid] = rcpt
        count = 0
        for uid, rcpt in earliest.items():
            if self._store.get_cohort(layer_id, uid) is not None:
                continue
            vrow = version_map.get(int(rcpt["topology_version"]))
            arm = (
                self._hash_arm_from_version_row(vrow, int(rcpt["bucket_id"]))
                if vrow is not None
                else str(rcpt["variant_id"])
            )
            cohort = CohortEnrollment(
                cohort_id=stable_id("coh_", layer_id, uid),
                layer_id=layer_id,
                experiment_id=str(rcpt.get("experiment_id", layer_id)),
                user_id=uid,
                enrolled_at=int(rcpt.get("assigned_ts") or 0),
                enrollment_ratio_version=int(rcpt["topology_version"]),
                enrollment_variant=str(arm or rcpt["variant_id"]),
                bucket_id=int(rcpt["bucket_id"]),
                first_request_id=str(rcpt["request_id"]),
            )
            self._store.save_cohort(cohort.to_dict())
            count += 1
        return count


# Convenience aliases for alternate call styles (same implementation, same contracts).
RampRolloutService.publish_ramp = RampRolloutService.publish_ratio_version  # type: ignore[attr-defined]
RampRolloutService.publish_ramp_step = RampRolloutService.publish_ratio_version  # type: ignore[attr-defined]
RampRolloutService.scale_ratio = RampRolloutService.publish_ratio_version  # type: ignore[attr-defined]
RampRolloutService.assign = RampRolloutService.assign_cohort  # type: ignore[attr-defined]
RampRolloutService.assign_traffic = RampRolloutService.assign_cohort  # type: ignore[attr-defined]
RampRolloutService.cohort_srm = RampRolloutService.evaluate_cohort_srm  # type: ignore[attr-defined]
RampRolloutService.reconcile = RampRolloutService.reconcile_ramp  # type: ignore[attr-defined]
RampRolloutService.list_switch_receipts = RampRolloutService.list_switches  # type: ignore[attr-defined]
RampRolloutService.get_versions = RampRolloutService.list_ratio_versions  # type: ignore[attr-defined]
