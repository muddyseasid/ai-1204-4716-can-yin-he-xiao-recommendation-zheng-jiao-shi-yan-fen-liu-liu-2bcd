"""End-to-end integration tests: CLI, HTTP dispatch, WAL propagation, and anti-naive checks."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from coupon_ab_breaker.cli import main as cli_main
from coupon_ab_breaker.core.exp_store import ExperimentStore
from coupon_ab_breaker.server import AppContainer, dispatch_request


class TestEndToEnd(unittest.TestCase):
    def test_cli_demo_runs_all_scenarios_and_trips_srm_and_ips_breakers(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "demo")
        self.assertTrue(payload["topology_audit"]["conservation_ok"])
        self.assertEqual(payload["topology_audit"]["salt_conflicts"], [])
        self.assertTrue(payload["orthogonality_audit"]["is_orthogonal"])

        verdicts = payload["verdicts"]
        self.assertEqual(verdicts["baseline_rank"]["decision"], "RELEASE_APPROVED")
        self.assertEqual(verdicts["baseline_rank"]["breaker_state"], "CLOSED")
        self.assertEqual(verdicts["srm_breaker_trip"]["decision"], "CIRCUIT_TRIPPED_FALLBACK")
        self.assertEqual(verdicts["srm_breaker_trip"]["breaker_state"], "OPEN")
        self.assertTrue(verdicts["srm_breaker_trip"]["reconciliation_ok"])

        # Anti-naive IPS check: naive lift > 0 but IPS lift < 0 -> circuit trips!
        ips_v = verdicts["ips_position_bias"]
        self.assertEqual(ips_v["decision"], "CIRCUIT_TRIPPED_FALLBACK")
        self.assertEqual(ips_v["breaker_state"], "OPEN")
        self.assertLess(ips_v["ips_uplift"], 0.0)
        self.assertGreater(ips_v["position_bias_delta"], 0.05)

    def test_cli_degraded_handles_zero_conversion_empty_shard_and_conflicts(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "degraded")
        self.assertEqual(payload["conflict_arbitration"]["matched_rule_id"], "conflict_black")
        self.assertEqual(payload["conflict_arbitration"]["variant_id"], "control")
        self.assertFalse(payload["boundary_attribution"]["attributed"])
        self.assertEqual(
            payload["boundary_attribution"]["status_code"],
            "BOUNDARY_EXCLUDED_HALF_OPEN",
        )
        cold_v = payload["verdicts"]["coldstart_zero_conversion"]
        self.assertEqual(cold_v["cuped_status"], "ZERO_VARIANCE_FALLBACK")
        self.assertEqual(cold_v["srm_status"], "SRM_OK_ZERO_CONVERSION")
        self.assertEqual(cold_v["decision"], "HOLD_FOR_REVIEW")
        empty_v = payload["verdicts"]["empty_traffic_shard"]
        self.assertEqual(empty_v["decision"], "DEGRADED_EMPTY_STATE")
        self.assertEqual(empty_v["srm_status"], "EMPTY_TRAFFIC")

    def test_sqlite_wal_file_persistence_and_cross_module_breaker_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "state.sqlite3"
            store = ExperimentStore(db_file)
            self.assertEqual(store.journal_mode(), "wal")
            store.close()

            container = AppContainer(db_path=str(db_file))
            try:
                status, body = dispatch_request(
                    container,
                    "POST",
                    "/api/layers",
                    json.dumps(
                        {
                            "layer_id": "layer_wal_e2e",
                            "layer_name": "wal_e2e",
                            "domain_id": "dining_home",
                            "salt": "salt_wal_01",
                            "experiment_start_ts": 1735689600,
                            "variants": [
                                {"experiment_id": "exp_wal", "variant_id": "control", "weight": 0.5, "is_control": True},
                                {"experiment_id": "exp_wal", "variant_id": "treat_wal", "weight": 0.5},
                            ],
                        }
                    ).encode("utf-8"),
                )
                self.assertEqual(status, 200)
                self.assertEqual(body["layer"]["version"], 1)

                # Find a user assigned to treat_wal before trip
                treat_user = None
                for i in range(100):
                    uid = f"wal_diner_{i}"
                    st, res = dispatch_request(
                        container,
                        "POST",
                        "/api/assign",
                        json.dumps({"request_id": f"r_{i}", "user_id": uid, "layer_id": "layer_wal_e2e"}).encode("utf-8"),
                    )
                    self.assertEqual(st, 200)
                    if res["receipt"]["variant_id"] == "treat_wal":
                        treat_user = uid
                        break
                self.assertIsNotNone(treat_user)

                # Trip breaker via HTTP API
                st_trip, trip_body = dispatch_request(
                    container,
                    "POST",
                    "/api/breaker/transition",
                    json.dumps(
                        {
                            "layer_id": "layer_wal_e2e",
                            "target_state": "OPEN",
                            "expected_version": 1,
                            "reason_code": "E2E_TRIP",
                        }
                    ).encode("utf-8"),
                )
                self.assertEqual(st_trip, 200)
                self.assertEqual(trip_body["transition"]["new_state"], "OPEN")

                # Subsequent assignment for the same user MUST fall back to control immediately
                st_after, after_body = dispatch_request(
                    container,
                    "POST",
                    "/api/assign",
                    json.dumps(
                        {"request_id": "r_after", "user_id": treat_user, "layer_id": "layer_wal_e2e"}
                    ).encode("utf-8"),
                )
                self.assertEqual(st_after, 200)
                self.assertEqual(after_body["receipt"]["variant_id"], "control")
                self.assertTrue(after_body["receipt"]["forced_control_fallback"])
                self.assertGreater(after_body["cache_stats"]["invalidations"], 0)
            finally:
                container.close()

    def test_http_dispatch_healthz_routes_and_optimistic_lock_409(self) -> None:
        container = AppContainer(":memory:")
        try:
            st_h, health = dispatch_request(container, "GET", "/healthz")
            self.assertEqual(st_h, 200)
            self.assertEqual(health["status"], "ok")

            st_r, routes = dispatch_request(container, "GET", "/routes")
            self.assertEqual(st_r, 200)
            self.assertGreaterEqual(len(routes["routes"]), 10)

            layer_payload = {
                "layer_id": "layer_http_lock",
                "layer_name": "http_lock",
                "domain_id": "dining_home",
                "salt": "salt_http_1",
                "experiment_start_ts": 1735689600,
                "variants": [
                    {"experiment_id": "exp_hl", "variant_id": "control", "weight": 0.5, "is_control": True},
                    {"experiment_id": "exp_hl", "variant_id": "treat_hl", "weight": 0.5},
                ],
            }
            st1, _ = dispatch_request(
                container, "POST", "/api/layers", json.dumps(layer_payload).encode("utf-8")
            )
            self.assertEqual(st1, 200)

            # Updating with stale expected_version=0 must return HTTP 409 Conflict
            layer_payload["expected_version"] = 0
            st_conflict, err = dispatch_request(
                container, "POST", "/api/layers", json.dumps(layer_payload).encode("utf-8")
            )
            self.assertEqual(st_conflict, 409)
            self.assertEqual(err["code"], "OPTIMISTIC_LOCK_CONFLICT")
        finally:
            container.close()

    def test_http_full_pipeline_events_evaluate_verdict_and_list_verdicts(self) -> None:
        container = AppContainer(":memory:")
        try:
            start = 1735689600
            dispatch_request(
                container,
                "POST",
                "/api/layers",
                json.dumps(
                    {
                        "layer_id": "layer_api_pipe",
                        "layer_name": "api_pipe",
                        "domain_id": "dining_home",
                        "salt": "salt_api_pipe",
                        "experiment_start_ts": start,
                        "variants": [
                            {"experiment_id": "exp_ap", "variant_id": "control", "weight": 0.5, "is_control": True},
                            {"experiment_id": "exp_ap", "variant_id": "treat_ap", "weight": 0.5},
                        ],
                    }
                ).encode("utf-8"),
            )
            # Ingest imbalanced events (130 control vs 20 treatment) to trigger SRM trip
            events = [
                {
                    "event_id": f"ap_{i}",
                    "layer_id": "layer_api_pipe",
                    "experiment_id": "exp_ap",
                    "user_id": f"ap_u_{i}",
                    "variant_id": "control" if i < 130 else "treat_ap",
                    "event_ts": start + 600 + i,
                    "redeemed": (i % 3 == 0),
                    "gmv_cents": 1200.0 if (i % 3 == 0) else 0.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                }
                for i in range(150)
            ]
            st_ev, ev_res = dispatch_request(
                container, "POST", "/api/events", json.dumps({"events": events}).encode("utf-8")
            )
            self.assertEqual(st_ev, 200)
            self.assertEqual(ev_res["ingested"], 150)

            st_eval, eval_res = dispatch_request(
                container,
                "POST",
                "/api/evaluate",
                json.dumps({"layer_id": "layer_api_pipe"}).encode("utf-8"),
            )
            self.assertEqual(st_eval, 200)
            self.assertTrue(eval_res["srm"]["srm_detected"])

            st_v, v_res = dispatch_request(
                container,
                "POST",
                "/api/verdict",
                json.dumps(
                    {"layer_id": "layer_api_pipe", "probe_user_ids": ["p1", "p2", "p3"]}
                ).encode("utf-8"),
            )
            self.assertEqual(st_v, 200)
            self.assertEqual(v_res["verdict"]["decision"], "CIRCUIT_TRIPPED_FALLBACK")
            self.assertEqual(v_res["verdict"]["breaker_state"], "OPEN")

            st_list, list_res = dispatch_request(
                container, "GET", "/api/verdicts?layer_id=layer_api_pipe"
            )
            self.assertEqual(st_list, 200)
            self.assertEqual(len(list_res["verdicts"]), 1)

            st_brk, brk_res = dispatch_request(container, "GET", "/api/breaker/layer_api_pipe")
            self.assertEqual(st_brk, 200)
            self.assertEqual(brk_res["breaker"]["state"], "OPEN")
        finally:
            container.close()

    def test_cli_stateful_assign_trip_and_verdict_roundtrip(self) -> None:
        sample_path = Path(__file__).resolve().parents[1] / "sample_data" / "baseline_ortho_exp.json"
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli_roundtrip.sqlite3")

            out1 = io.StringIO()
            with redirect_stdout(out1):
                c1 = cli_main(
                    [
                        "--db", db_path, "assign",
                        "--layer", "layer_rank_coupon",
                        "--user", "qa_auditor_01",
                        "--seed-scenario", str(sample_path),
                    ]
                )
            self.assertEqual(c1, 0)
            r1 = json.loads(out1.getvalue())
            self.assertEqual(r1["variant_id"], "treatment_rerank")
            self.assertEqual(r1["matched_rule_id"], "rule_qa_whitelist")

            out2 = io.StringIO()
            with redirect_stdout(out2):
                c2 = cli_main(
                    [
                        "--db", db_path, "trip-breaker",
                        "--layer", "layer_rank_coupon",
                        "--state", "OPEN",
                        "--expected-version", "1",
                    ]
                )
            self.assertEqual(c2, 0)
            r2 = json.loads(out2.getvalue())
            self.assertEqual(r2["new_state"], "OPEN")

            out3 = io.StringIO()
            with redirect_stdout(out3):
                c3 = cli_main(
                    [
                        "--db", db_path, "assign",
                        "--layer", "layer_rank_coupon",
                        "--user", "qa_auditor_01",
                    ]
                )
            self.assertEqual(c3, 0)
            r3 = json.loads(out3.getvalue())
            self.assertEqual(r3["variant_id"], "control")
            self.assertTrue(r3["forced_control_fallback"])


if __name__ == "__main__":
    unittest.main()
