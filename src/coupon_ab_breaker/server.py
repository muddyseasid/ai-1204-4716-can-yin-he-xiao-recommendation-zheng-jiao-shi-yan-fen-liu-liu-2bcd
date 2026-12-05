"""Pure-stdlib ThreadingHTTPServer API for orthogonal A/B routing and breaker control."""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from coupon_ab_breaker.breaker_controller import BreakerControllerService
from coupon_ab_breaker.core.exp_store import (
    ExperimentStore,
    OptimisticLockError,
    load_policy,
)
from coupon_ab_breaker.cuped_estimator import CupedEstimatorService
from coupon_ab_breaker.exp_verdict import ExpVerdictService
from coupon_ab_breaker.layer_topology import LayerTopologyService
from coupon_ab_breaker.mutex_arbiter import MutexArbiterService, TrafficContext
from coupon_ab_breaker.ortho_hasher import OrthoHasherService
from coupon_ab_breaker.ramp_rollout import RampRolloutService
from coupon_ab_breaker.srm_watchdog import SRMWatchdogService

API_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL status"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP endpoints"},
    {"method": "GET", "path": "/api/layers", "summary": "List orthogonal layers and topology audit"},
    {"method": "POST", "path": "/api/layers", "summary": "Register or update layer with optimistic lock"},
    {"method": "POST", "path": "/api/rules", "summary": "Register targeting/mutex override rules"},
    {"method": "POST", "path": "/api/assign", "summary": "Assign dining traffic request to variant with cohort/switch receipts"},
    {"method": "POST", "path": "/api/events", "summary": "Ingest timestamped redemption/exposure logs"},
    {"method": "POST", "path": "/api/evaluate", "summary": "Evaluate SRM chi-square and PIT CUPED/IPS"},
    {"method": "GET", "path": "/api/breaker/<layer_id>", "summary": "Inspect circuit breaker snapshot"},
    {"method": "POST", "path": "/api/breaker/transition", "summary": "Transition breaker state with lock"},
    {"method": "POST", "path": "/api/verdict", "summary": "Enforce breaker and issue reconciled verdict"},
    {"method": "GET", "path": "/api/verdicts", "summary": "List persisted auditable verdict ledgers"},
    {"method": "POST", "path": "/api/ramp/publish", "summary": "Publish a versioned ramp ratio round, invalidate old verdicts"},
    {"method": "POST", "path": "/api/ramp/assign", "summary": "Cohort-aware assignment with group-switch receipt"},
    {"method": "GET", "path": "/api/ramp/versions", "summary": "List immutable ratio-version snapshots"},
    {"method": "GET", "path": "/api/ramp/cohorts", "summary": "List enrollment cohorts pinned to ratio versions"},
    {"method": "GET", "path": "/api/ramp/switches", "summary": "List ratio-driven group-switch receipts with timestamps"},
    {"method": "POST", "path": "/api/ramp/srm", "summary": "Cohort/version-stratified SRM against enrollment ratios"},
    {"method": "GET", "path": "/api/ramp/reconcile", "summary": "Reconcile versions, receipts, switches, segments, verdicts"},
    {"method": "POST", "path": "/api/ramp/attribute", "summary": "Project events onto half-open arm segments"},
)


class AppContainer:
    """Wires all seven domain services onto a shared SQLite WAL ExperimentStore."""

    def __init__(self, db_path: str = ":memory:", policy: dict[str, Any] | None = None) -> None:
        self.policy = policy if policy is not None else load_policy()
        self.store = ExperimentStore(db_path)
        self.topology = LayerTopologyService(self.store, self.policy)
        self.hasher = OrthoHasherService(self.store, self.topology)
        self.arbiter = MutexArbiterService(self.store, self.hasher, self.policy)
        self.srm = SRMWatchdogService(self.store, self.policy)
        self.cuped = CupedEstimatorService(self.store, self.policy)
        self.breaker = BreakerControllerService(self.store, self.policy)
        self.ramp = RampRolloutService(
            self.store,
            self.policy,
            topology_service=self.topology,
            hasher_service=self.hasher,
            arbiter_service=self.arbiter,
            srm_service=self.srm,
        )
        self.verdict = ExpVerdictService(
            self.store,
            self.policy,
            self.topology,
            self.hasher,
            self.arbiter,
            self.srm,
            self.cuped,
            self.breaker,
            self.ramp,
        )

    def close(self) -> None:
        self.store.close()


def _parse_json_body(body_bytes: bytes) -> dict[str, Any]:
    if not body_bytes:
        return {}
    decoded = json.loads(body_bytes.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("request body must be a JSON object")
    return decoded


def dispatch_request(
    container: AppContainer,
    method: str,
    raw_path: str,
    body_bytes: bytes = b"",
) -> tuple[int, dict[str, Any]]:
    """Pure request dispatcher used by both ThreadingHTTPServer and unit tests."""
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query)
    verb = method.upper()

    try:
        if verb == "GET" and path == "/healthz":
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "coupon_ab_breaker",
                "journal_mode": container.store.journal_mode(),
                "layers": len(container.topology.list_layers()),
            }

        if verb == "GET" and path == "/routes":
            return HTTPStatus.OK, {"routes": list(API_ROUTES)}

        if verb == "GET" and path == "/api/layers":
            return HTTPStatus.OK, {
                "layers": [layer.to_dict() for layer in container.topology.list_layers()],
                "audit": container.topology.audit_topology(),
            }

        if verb == "POST" and path == "/api/layers":
            payload = _parse_json_body(body_bytes)
            layer = container.topology.register_from_dict(payload)
            return HTTPStatus.OK, {"layer": layer.to_dict()}

        if verb == "POST" and path == "/api/rules":
            payload = _parse_json_body(body_bytes)
            count = container.arbiter.register_rules_from_dicts(payload.get("rules", []))
            return HTTPStatus.OK, {"registered": count}

        if verb == "POST" and path == "/api/assign":
            payload = _parse_json_body(body_bytes)
            ctx = TrafficContext(
                request_id=str(payload.get("request_id", "api_req")),
                user_id=str(payload["user_id"]),
                layer_id=str(payload["layer_id"]),
                request_ts=int(payload.get("request_ts", 1735693200)),
                city_id=str(payload.get("city_id", "")),
                merchant_tier=str(payload.get("merchant_tier", "")),
                crowd_tags=tuple(str(t) for t in payload.get("crowd_tags", [])),
            )
            outcome = container.ramp.assign_cohort(
                ctx, persist_receipt=bool(payload.get("persist_receipt", True))
            )
            return HTTPStatus.OK, {
                "receipt": outcome.receipt.to_dict(),
                "cohort": outcome.cohort.to_dict(),
                "switch": outcome.switch.to_dict() if outcome.switch is not None else None,
                "cache_stats": container.hasher.cache_stats().to_dict(),
            }

        if verb == "POST" and path == "/api/ramp/assign":
            payload = _parse_json_body(body_bytes)
            ctx = TrafficContext(
                request_id=str(payload.get("request_id", "ramp_api_req")),
                user_id=str(payload["user_id"]),
                layer_id=str(payload["layer_id"]),
                request_ts=int(payload.get("request_ts", 1735693200)),
                city_id=str(payload.get("city_id", "")),
                merchant_tier=str(payload.get("merchant_tier", "")),
                crowd_tags=tuple(str(t) for t in payload.get("crowd_tags", [])),
            )
            outcome = container.ramp.assign_cohort(ctx)
            return HTTPStatus.OK, {
                "receipt": outcome.receipt.to_dict(),
                "cohort": outcome.cohort.to_dict(),
                "switch": outcome.switch.to_dict() if outcome.switch is not None else None,
                "arm_state": outcome.arm_state,
            }

        if verb == "POST" and path == "/api/ramp/publish":
            payload = _parse_json_body(body_bytes)
            outcome = container.ramp.publish_ratio_version(
                payload,
                ramp_round=payload.get("ramp_round"),
                reason=str(payload.get("reason", "RAMP_SCALE_PUBLISH")),
                change_kind=payload.get("change_kind"),
                effective_ts=(
                    int(payload["effective_ts"]) if payload.get("effective_ts") is not None else None
                ),
                now_ts=int(payload["now_ts"]) if payload.get("now_ts") is not None else None,
                note=str(payload.get("note", "")),
            )
            return HTTPStatus.OK, outcome.to_dict()

        if verb == "GET" and path == "/api/ramp/versions":
            layer_id = query.get("layer_id", [None])[0]
            if not layer_id:
                raise ValueError("missing required query parameter: layer_id")
            return HTTPStatus.OK, {
                "layer_id": layer_id,
                "versions": [snap.to_dict() for snap in container.ramp.list_ratio_versions(layer_id)],
            }

        if verb == "GET" and path == "/api/ramp/cohorts":
            layer_id = query.get("layer_id", [None])[0]
            if not layer_id:
                raise ValueError("missing required query parameter: layer_id")
            return HTTPStatus.OK, {
                "layer_id": layer_id,
                "cohorts": container.ramp.list_cohorts(layer_id),
            }

        if verb == "GET" and path == "/api/ramp/switches":
            layer_id = query.get("layer_id", [None])[0]
            if not layer_id:
                raise ValueError("missing required query parameter: layer_id")
            user_id = query.get("user_id", [None])[0]
            return HTTPStatus.OK, {
                "layer_id": layer_id,
                "switches": container.ramp.list_switches(layer_id, user_id=user_id),
            }

        if verb == "POST" and path == "/api/ramp/srm":
            payload = _parse_json_body(body_bytes)
            layer_id = str(payload["layer_id"])
            experiment_id = payload.get("experiment_id")
            alpha = payload.get("alpha")
            min_sample = payload.get("min_sample")
            source = str(payload.get("source", "cohort")).lower()
            if source == "events":
                report = container.srm.evaluate_layer_from_store(
                    layer_id,
                    experiment_id,
                    alpha=(float(alpha) if alpha is not None else None),
                    min_sample=(int(min_sample) if min_sample is not None else None),
                )
                return HTTPStatus.OK, {"srm": report.to_dict()}
            cohort_report = container.ramp.evaluate_cohort_srm(
                layer_id,
                experiment_id,
                alpha=(float(alpha) if alpha is not None else None),
                min_sample=(int(min_sample) if min_sample is not None else None),
            )
            return HTTPStatus.OK, {"cohort_srm": cohort_report.to_dict()}

        if verb == "GET" and path == "/api/ramp/reconcile":
            layer_id = query.get("layer_id", [None])[0]
            if not layer_id:
                raise ValueError("missing required query parameter: layer_id")
            experiment_id = query.get("experiment_id", [None])[0]
            audit = container.ramp.reconcile_ramp(layer_id, experiment_id)
            return HTTPStatus.OK, {"ramp_reconciliation": audit.to_dict()}

        if verb == "POST" and path == "/api/ramp/attribute":
            payload = _parse_json_body(body_bytes)
            attribution = container.ramp.attribute_event_ledger(
                str(payload["layer_id"]), payload.get("experiment_id")
            )
            return HTTPStatus.OK, attribution

        if verb == "POST" and path == "/api/events":
            payload = _parse_json_body(body_bytes)
            ingested = container.cuped.ingest_events(payload.get("events", []))
            return HTTPStatus.OK, {"ingested": ingested}

        if verb == "POST" and path == "/api/evaluate":
            payload = _parse_json_body(body_bytes)
            layer_id = str(payload["layer_id"])
            exp_id = payload.get("experiment_id")
            srm_report = container.srm.evaluate_layer_from_store(layer_id, exp_id)
            cuped_report = container.cuped.evaluate_layer_from_store(layer_id, exp_id)
            return HTTPStatus.OK, {
                "srm": srm_report.to_dict(),
                "cuped": cuped_report.to_dict(),
            }

        if verb == "GET" and path.startswith("/api/breaker/"):
            layer_id = path.split("/api/breaker/", 1)[1]
            snap = container.breaker.get_snapshot(layer_id)
            return HTTPStatus.OK, {"breaker": snap.to_dict()}

        if verb == "POST" and path == "/api/breaker/transition":
            payload = _parse_json_body(body_bytes)
            decision = container.breaker.manual_transition(
                layer_id=str(payload["layer_id"]),
                target_state=str(payload["target_state"]),
                reason_code=str(payload.get("reason_code", "API_TRANSITION")),
                reason_detail=str(payload.get("reason_detail", "triggered via HTTP API")),
                expected_version=int(payload["expected_version"]),
                fallback_variant=payload.get("fallback_variant"),
            )
            return HTTPStatus.OK, {"transition": decision.to_dict()}

        if verb == "POST" and path == "/api/verdict":
            payload = _parse_json_body(body_bytes)
            verdict = container.verdict.evaluate_and_issue_verdict(
                layer_id=str(payload["layer_id"]),
                experiment_id=payload.get("experiment_id"),
                auto_enforce_breaker=bool(payload.get("auto_enforce_breaker", True)),
                probe_user_ids=payload.get("probe_user_ids"),
                probe_ts=payload.get("probe_ts"),
                persist_verdict=bool(payload.get("persist_verdict", True)),
            )
            return HTTPStatus.OK, {"verdict": verdict.to_dict()}

        if verb == "GET" and path == "/api/verdicts":
            layer_filter = query.get("layer_id", [None])[0]
            return HTTPStatus.OK, {"verdicts": container.verdict.list_verdicts(layer_filter)}

        return HTTPStatus.NOT_FOUND, {"error": f"route not found: {verb} {path}"}
    except OptimisticLockError as exc:
        return HTTPStatus.CONFLICT, {
            "error": str(exc),
            "code": "OPTIMISTIC_LOCK_CONFLICT",
            "expected_version": exc.expected,
            "actual_version": exc.actual,
        }
    except (KeyError, ValueError, json.JSONDecodeError) as exc:
        return HTTPStatus.BAD_REQUEST, {"error": str(exc), "code": "INVALID_REQUEST"}


def create_server(host: str, port: int, db_path: str) -> ThreadingHTTPServer:
    container = AppContainer(db_path=db_path)

    class CouponABRequestHandler(BaseHTTPRequestHandler):
        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            status, payload = dispatch_request(container, method, self.path, body)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer((host, port), CouponABRequestHandler)
    server.app_container = container  # type: ignore[attr-defined]
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="Start Coupon A/B Breaker HTTP API server")
    parser.add_argument("--host", default=os.environ.get("COUPON_AB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("COUPON_AB_PORT", "8000")))
    parser.add_argument(
        "--db",
        default=os.environ.get("COUPON_AB_DB_PATH", "./data/coupon_ab_breaker.sqlite3"),
    )
    args = parser.parse_args()
    httpd = create_server(args.host, args.port, args.db)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        httpd.app_container.close()  # type: ignore[attr-defined]
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
