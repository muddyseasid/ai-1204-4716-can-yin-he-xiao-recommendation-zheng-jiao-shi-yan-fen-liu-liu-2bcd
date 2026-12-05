"""Command-line interface for the dining coupon A/B routing and circuit breaker engine."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from coupon_ab_breaker.breaker_controller import BreakerControllerService
from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.cuped_estimator import CupedEstimatorService
from coupon_ab_breaker.exp_verdict import ExpVerdictService
from coupon_ab_breaker.layer_topology import LayerTopologyService
from coupon_ab_breaker.mutex_arbiter import MutexArbiterService, TrafficContext
from coupon_ab_breaker.ortho_hasher import OrthoHasherService
from coupon_ab_breaker.ramp_rollout import RampRolloutService
from coupon_ab_breaker.ramp_rollout.demo import run_ramp_demo
from coupon_ab_breaker.srm_watchdog import SRMWatchdogService


def _default_sample_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def _load_scenario_into_store(
    store: ExperimentStore,
    scenario_path: Path,
    policy: dict[str, Any],
) -> dict[str, Any]:
    data = json.loads(scenario_path.read_text(encoding="utf-8"))
    topology = LayerTopologyService(store, policy)
    arbiter = MutexArbiterService(store, OrthoHasherService(store, topology), policy)
    cuped = CupedEstimatorService(store, policy)

    registered_layers = [topology.register_from_dict(item) for item in data.get("layers", [])]
    rule_count = arbiter.register_rules_from_dicts(data.get("targeting_rules", []))
    event_count = cuped.ingest_events(data.get("events", []))
    return {
        "scenario": data.get("scenario", scenario_path.stem),
        "layers": [layer.layer_id for layer in registered_layers],
        "rule_count": rule_count,
        "event_count": event_count,
        "probe_users": list(data.get("probe_users", [])),
        "experiment_start_ts": int(data.get("experiment_start_ts", 1735689600)),
    }


def run_demo(db_path: str = ":memory:") -> dict[str, Any]:
    """Run full healthy orthogonal split + SRM trip + IPS position-bias scenarios."""
    policy = load_policy()
    store = ExperimentStore(db_path)
    sample_dir = _default_sample_dir()
    try:
        base_meta = _load_scenario_into_store(store, sample_dir / "baseline_ortho_exp.json", policy)
        srm_meta = _load_scenario_into_store(store, sample_dir / "srm_breaker_trip.json", policy)
        ips_meta = _load_scenario_into_store(store, sample_dir / "ips_position_bias_case.json", policy)

        topology = LayerTopologyService(store, policy)
        hasher = OrthoHasherService(store, topology)
        arbiter = MutexArbiterService(store, hasher, policy)
        srm_svc = SRMWatchdogService(store, policy)
        cuped_svc = CupedEstimatorService(store, policy)
        breaker_svc = BreakerControllerService(store, policy)
        verdict_svc = ExpVerdictService(
            store, policy, topology, hasher, arbiter, srm_svc, cuped_svc, breaker_svc
        )

        ortho_audit = hasher.audit_orthogonality(
            "layer_recall_coupon",
            "layer_rank_coupon",
            [f"ortho_diner_{i:04d}" for i in range(600)],
        )
        base_verdict = verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_rank_coupon",
            auto_enforce_breaker=True,
            probe_user_ids=base_meta["probe_users"],
            probe_ts=base_meta["experiment_start_ts"] + 3600,
        )
        srm_verdict = verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_flash_subsidy",
            auto_enforce_breaker=True,
            probe_user_ids=srm_meta["probe_users"],
            probe_ts=srm_meta["experiment_start_ts"] + 3600,
        )
        ips_verdict = verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_feed_slot_bias",
            auto_enforce_breaker=True,
            probe_user_ids=ips_meta["probe_users"],
            probe_ts=ips_meta["experiment_start_ts"] + 3600,
        )

        return {
            "mode": "demo",
            "topology_audit": topology.audit_topology(),
            "orthogonality_audit": ortho_audit.to_dict(),
            "verdicts": {
                "baseline_rank": base_verdict.to_dict(),
                "srm_breaker_trip": srm_verdict.to_dict(),
                "ips_position_bias": ips_verdict.to_dict(),
            },
            "cache_stats": hasher.cache_stats().to_dict(),
        }
    finally:
        store.close()


def run_degraded(db_path: str = ":memory:") -> dict[str, Any]:
    """Run dirty/degraded scenario with zero conversions, empty shard, and rule conflicts."""
    policy = load_policy()
    store = ExperimentStore(db_path)
    sample_dir = _default_sample_dir()
    try:
        meta = _load_scenario_into_store(store, sample_dir / "dirty_degraded_events.json", policy)
        topology = LayerTopologyService(store, policy)
        hasher = OrthoHasherService(store, topology)
        arbiter = MutexArbiterService(store, hasher, policy)
        verdict_svc = ExpVerdictService(store, policy, topology, hasher, arbiter)

        conflict_receipt = arbiter.assign_traffic(
            TrafficContext(
                request_id="req_conflict_01",
                user_id="conflict_diner_01",
                layer_id="layer_coldstart_zero",
                request_ts=meta["experiment_start_ts"] + 100,
            )
        )
        boundary_attr = arbiter.check_attribution(
            event_id="ev_boundary_test",
            impression_ts=meta["experiment_start_ts"],
            redemption_ts=meta["experiment_start_ts"] + 86400,
            window_seconds=86400,
        )
        cold_verdict = verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_coldstart_zero",
            auto_enforce_breaker=True,
            probe_user_ids=meta["probe_users"],
            probe_ts=meta["experiment_start_ts"] + 1200,
        )
        empty_verdict = verdict_svc.evaluate_and_issue_verdict(
            layer_id="layer_empty_traffic",
            auto_enforce_breaker=True,
            probe_user_ids=["empty_probe_01"],
            probe_ts=meta["experiment_start_ts"] + 1200,
        )
        return {
            "mode": "degraded",
            "conflict_arbitration": conflict_receipt.to_dict(),
            "boundary_attribution": boundary_attr.to_dict(),
            "verdicts": {
                "coldstart_zero_conversion": cold_verdict.to_dict(),
                "empty_traffic_shard": empty_verdict.to_dict(),
            },
        }
    finally:
        store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coupon-ab-breaker",
        description="Dining coupon orthogonal A/B routing and circuit breaker CLI",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite WAL database path (default: :memory: for demo/degraded, or COUPON_AB_DB_PATH)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run baseline orthogonal split, SRM trip, and IPS debiasing demo")
    sub.add_parser("degraded", help="Run dirty/degraded zero-conversion and rule-conflict checks")
    sub.add_parser(
        "ramp-demo",
        help="Run versioned 10%%->50%%->80%% ramp with switch receipts and cohort SRM",
    )

    ramp_versions_p = sub.add_parser("ramp-versions", help="List immutable ratio versions for a layer")
    ramp_versions_p.add_argument("--layer", required=True, help="Target layer_id")
    ramp_versions_p.add_argument("--db", default=argparse.SUPPRESS, help="SQLite DB path (overrides top-level --db)")

    ramp_srm_p = sub.add_parser("ramp-srm", help="Run cohort/version-stratified SRM for a layer")
    ramp_srm_p.add_argument("--layer", required=True, help="Target layer_id")
    ramp_srm_p.add_argument("--source", choices=["cohort", "events"], default="cohort")
    ramp_srm_p.add_argument("--db", default=argparse.SUPPRESS, help="SQLite DB path (overrides top-level --db)")

    ramp_recon_p = sub.add_parser("ramp-reconcile", help="Reconcile ramp versions, receipts, switches, verdicts")
    ramp_recon_p.add_argument("--layer", required=True, help="Target layer_id")
    ramp_recon_p.add_argument("--db", default=argparse.SUPPRESS, help="SQLite DB path (overrides top-level --db)")

    assign_p = sub.add_parser("assign", help="Assign a user to an orthogonal layer")
    assign_p.add_argument("--layer", required=True, help="Target layer_id")
    assign_p.add_argument("--user", required=True, help="Target user_id")
    assign_p.add_argument("--request-id", default="cli_assign_req")
    assign_p.add_argument("--ts", type=int, default=1735693200)
    assign_p.add_argument("--city", default="")
    assign_p.add_argument("--crowd", action="append", default=[])
    assign_p.add_argument("--seed-scenario", default="", help="Optional scenario JSON to preload")

    eval_p = sub.add_parser("evaluate", help="Evaluate SRM and PIT CUPED/IPS for a layer")
    eval_p.add_argument("--layer", required=True, help="Target layer_id")
    eval_p.add_argument("--seed-scenario", default="", help="Optional scenario JSON to preload")

    trip_p = sub.add_parser("trip-breaker", help="Manually trip or transition a layer breaker")
    trip_p.add_argument("--layer", required=True, help="Target layer_id")
    trip_p.add_argument("--state", choices=["OPEN", "HALF_OPEN", "CLOSED"], default="OPEN")
    trip_p.add_argument("--expected-version", type=int, required=True)
    trip_p.add_argument("--reason", default="MANUAL_OPS_TRIP")
    trip_p.add_argument("--detail", default="manual circuit breaker state change")

    verdict_p = sub.add_parser("verdict", help="Run end-to-end evaluation and issue verdict ledger")
    verdict_p.add_argument("--layer", required=True, help="Target layer_id")
    verdict_p.add_argument("--seed-scenario", default="", help="Optional scenario JSON to preload")
    verdict_p.add_argument("--no-enforce", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        print(json.dumps(run_demo(args.db or ":memory:"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "degraded":
        print(json.dumps(run_degraded(args.db or ":memory:"), ensure_ascii=False, indent=2))
        return 0
    if args.command == "ramp-demo":
        print(json.dumps(run_ramp_demo(args.db or ":memory:"), ensure_ascii=False, indent=2))
        return 0

    policy = load_policy()
    store = ExperimentStore(args.db or os.environ.get("COUPON_AB_DB_PATH", ":memory:"))
    try:
        seed_path = getattr(args, "seed_scenario", "")
        if seed_path:
            _load_scenario_into_store(store, Path(seed_path), policy)

        if args.command == "assign":
            ramp = RampRolloutService(store, policy=policy)
            outcome = ramp.assign_cohort(
                TrafficContext(
                    request_id=args.request_id,
                    user_id=args.user,
                    layer_id=args.layer,
                    request_ts=args.ts,
                    city_id=args.city,
                    crowd_tags=tuple(args.crowd),
                )
            )
            # Keep the historical flat receipt output contract for CLI consumers.
            print(json.dumps(outcome.receipt.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.command == "ramp-versions":
            ramp = RampRolloutService(store, policy=policy)
            print(
                json.dumps(
                    {
                        "layer_id": args.layer,
                        "versions": [snap.to_dict() for snap in ramp.list_ratio_versions(args.layer)],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.command == "ramp-srm":
            ramp = RampRolloutService(store, policy=policy)
            if args.source == "events":
                report = ramp.evaluate_version_aware_event_srm(args.layer)
                payload: dict[str, Any] = {"srm": report.to_dict()}
            else:
                report = ramp.evaluate_cohort_srm(args.layer)
                payload = {"cohort_srm": report.to_dict()}
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if args.command == "ramp-reconcile":
            ramp = RampRolloutService(store, policy=policy)
            audit = ramp.reconcile_ramp(args.layer)
            print(json.dumps({"ramp_reconciliation": audit.to_dict()}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "evaluate":
            srm_svc = SRMWatchdogService(store, policy)
            cuped_svc = CupedEstimatorService(store, policy)
            result = {
                "srm": srm_svc.evaluate_layer_from_store(args.layer).to_dict(),
                "cuped": cuped_svc.evaluate_layer_from_store(args.layer).to_dict(),
            }
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "trip-breaker":
            breaker_svc = BreakerControllerService(store, policy)
            decision = breaker_svc.manual_transition(
                layer_id=args.layer,
                target_state=args.state,
                reason_code=args.reason,
                reason_detail=args.detail,
                expected_version=args.expected_version,
            )
            print(json.dumps(decision.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.command == "verdict":
            verdict_svc = ExpVerdictService(store, policy)
            verdict = verdict_svc.evaluate_and_issue_verdict(
                layer_id=args.layer,
                auto_enforce_breaker=not args.no_enforce,
            )
            print(json.dumps(verdict.to_dict(), ensure_ascii=False, indent=2))
            return 0

        return 1
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
