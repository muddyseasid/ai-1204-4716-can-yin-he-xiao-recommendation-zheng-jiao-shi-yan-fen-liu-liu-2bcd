"""SQLite WAL state store for orthogonal layers, breaker states, logs, and verdicts."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_POLICY: dict[str, Any] = {
    "total_buckets": 10000,
    "srm_alpha": 0.001,
    "min_sample_for_srm": 100,
    "max_redemption_drop_relative": 0.05,
    "min_ips_propensity": 0.05,
    "max_ips_weight": 20.0,
    "default_attribution_window_seconds": 86400,
    "breaker_cooldown_seconds": 1800,
    "default_control_variant": "control",
    "rule_priority_order": {
        "BLACKLIST": 100,
        "WHITELIST": 80,
        "GRAYLIST": 60,
        "MUTEX_DOMAIN": 40,
        "DEFAULT_TRAFFIC": 10,
    },
    "orthogonal_independence_alpha": 0.01,
}


class OptimisticLockError(ValueError):
    """Raised when a stale version attempts to overwrite newer state."""

    def __init__(self, entity: str, entity_id: str, expected: int, actual: int) -> None:
        self.entity = entity
        self.entity_id = entity_id
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Optimistic lock conflict on {entity}:{entity_id} "
            f"(expected version={expected}, actual version={actual})"
        )


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    merged = dict(DEFAULT_POLICY)
    candidate = policy_path or os.environ.get("COUPON_AB_POLICY_PATH")
    if candidate is None:
        repo_policy = Path(__file__).resolve().parents[3] / "configs" / "ab_policy.json"
        if repo_policy.is_file():
            candidate = repo_policy
    if candidate is not None:
        path = Path(candidate)
        if path.is_file():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                merged.update(loaded)
    return merged


def compute_topology_digest(
    layer_id: str,
    salt: str,
    total_buckets: int,
    allocations: list[dict[str, Any]],
    version: int,
) -> str:
    canonical = json.dumps(
        {
            "layer_id": layer_id,
            "salt": salt,
            "total_buckets": total_buckets,
            "allocations": allocations,
            "version": version,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class ExperimentStore:
    """Thread-safe SQLite WAL persistence backend for all experiment modules."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure_connection()
        self._init_schema()

    def _configure_connection(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA foreign_keys = ON")
            cur.execute("PRAGMA busy_timeout = 5000")
            if self._db_path != ":memory:":
                cur.execute("PRAGMA journal_mode = WAL")
                cur.execute("PRAGMA synchronous = NORMAL")
            self._conn.commit()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS layers (
                    layer_id TEXT PRIMARY KEY,
                    layer_name TEXT NOT NULL,
                    domain_id TEXT NOT NULL,
                    salt TEXT NOT NULL,
                    total_buckets INTEGER NOT NULL,
                    allocations_json TEXT NOT NULL,
                    experiment_start_ts INTEGER NOT NULL,
                    version INTEGER NOT NULL,
                    topology_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS breaker_states (
                    layer_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    fallback_variant TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    reason_detail TEXT NOT NULL,
                    srm_p_value REAL,
                    uplift_delta REAL,
                    version INTEGER NOT NULL,
                    tripped_at TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS targeting_rules (
                    rule_id TEXT PRIMARY KEY,
                    layer_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    rule_type TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    target_variant TEXT NOT NULL,
                    match_field TEXT NOT NULL,
                    match_values_json TEXT NOT NULL,
                    window_start_ts INTEGER NOT NULL,
                    window_end_ts INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS redemption_events (
                    event_id TEXT PRIMARY KEY,
                    layer_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    variant_id TEXT NOT NULL,
                    event_ts INTEGER NOT NULL,
                    impression_ts INTEGER NOT NULL,
                    redeemed INTEGER NOT NULL,
                    gmv_cents REAL NOT NULL,
                    slot_position INTEGER NOT NULL,
                    propensity REAL NOT NULL,
                    phase TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_redemption_layer_ts
                    ON redemption_events(layer_id, experiment_id, event_ts);

                CREATE TABLE IF NOT EXISTS assignment_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    layer_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    variant_id TEXT NOT NULL,
                    bucket_id INTEGER NOT NULL,
                    topology_version INTEGER NOT NULL,
                    topology_hash TEXT NOT NULL,
                    breaker_state TEXT NOT NULL,
                    breaker_version INTEGER NOT NULL,
                    forced_control_fallback INTEGER NOT NULL,
                    matched_rule_id TEXT,
                    reason_code TEXT NOT NULL,
                    assigned_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_receipts_layer
                    ON assignment_receipts(layer_id, experiment_id);

                CREATE TABLE IF NOT EXISTS verdict_ledgers (
                    verdict_id TEXT PRIMARY KEY,
                    layer_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    topology_version INTEGER NOT NULL,
                    breaker_version INTEGER NOT NULL,
                    breaker_state TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    srm_status TEXT NOT NULL,
                    cuped_uplift REAL,
                    ips_uplift REAL,
                    reconciliation_ok INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    @property
    def db_path(self) -> str:
        return self._db_path

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def save_layer(
        self,
        *,
        layer_id: str,
        layer_name: str,
        domain_id: str,
        salt: str,
        total_buckets: int,
        allocations: list[dict[str, Any]],
        experiment_start_ts: int,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT version FROM layers WHERE layer_id = ?", (layer_id,)
            ).fetchone()
            if existing is None:
                if expected_version is not None and expected_version != 0:
                    raise OptimisticLockError("layer", layer_id, expected_version, 0)
                new_version = 1
            else:
                current_version = int(existing["version"])
                if expected_version is None or expected_version != current_version:
                    raise OptimisticLockError(
                        "layer",
                        layer_id,
                        -1 if expected_version is None else expected_version,
                        current_version,
                    )
                new_version = current_version + 1

            topology_hash = compute_topology_digest(
                layer_id=layer_id,
                salt=salt,
                total_buckets=total_buckets,
                allocations=allocations,
                version=new_version,
            )
            self._conn.execute(
                """
                INSERT INTO layers (
                    layer_id, layer_name, domain_id, salt, total_buckets,
                    allocations_json, experiment_start_ts, version, topology_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(layer_id) DO UPDATE SET
                    layer_name = excluded.layer_name,
                    domain_id = excluded.domain_id,
                    salt = excluded.salt,
                    total_buckets = excluded.total_buckets,
                    allocations_json = excluded.allocations_json,
                    experiment_start_ts = excluded.experiment_start_ts,
                    version = excluded.version,
                    topology_hash = excluded.topology_hash,
                    updated_at = excluded.updated_at
                """,
                (
                    layer_id,
                    layer_name,
                    domain_id,
                    salt,
                    total_buckets,
                    json.dumps(allocations, ensure_ascii=False),
                    int(experiment_start_ts),
                    new_version,
                    topology_hash,
                    now,
                ),
            )
            self._conn.execute(
                """
                INSERT OR IGNORE INTO breaker_states (
                    layer_id, state, fallback_variant, reason_code, reason_detail,
                    srm_p_value, uplift_delta, version, tripped_at, updated_at
                ) VALUES (?, 'CLOSED', 'control', 'HEALTHY', 'initial closed state', NULL, NULL, 1, NULL, ?)
                """,
                (layer_id, now),
            )
            self._conn.commit()
            return self.get_layer(layer_id)  # type: ignore[return-value]

    def get_layer(self, layer_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM layers WHERE layer_id = ?", (layer_id,)
            ).fetchone()
            if row is None:
                return None
            return {
                "layer_id": row["layer_id"],
                "layer_name": row["layer_name"],
                "domain_id": row["domain_id"],
                "salt": row["salt"],
                "total_buckets": int(row["total_buckets"]),
                "allocations": json.loads(row["allocations_json"]),
                "experiment_start_ts": int(row["experiment_start_ts"]),
                "version": int(row["version"]),
                "topology_hash": row["topology_hash"],
                "updated_at": row["updated_at"],
            }

    def list_layers(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT layer_id FROM layers ORDER BY layer_id ASC"
            ).fetchall()
            return [self.get_layer(str(r["layer_id"])) for r in rows]  # type: ignore[misc]

    def get_breaker_state(self, layer_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM breaker_states WHERE layer_id = ?", (layer_id,)
            ).fetchone()
            if row is None:
                return {
                    "layer_id": layer_id,
                    "state": "CLOSED",
                    "fallback_variant": "control",
                    "reason_code": "UNINITIALIZED",
                    "reason_detail": "no breaker record yet",
                    "srm_p_value": None,
                    "uplift_delta": None,
                    "version": 0,
                    "tripped_at": None,
                    "updated_at": utc_now_iso(),
                }
            return {
                "layer_id": row["layer_id"],
                "state": row["state"],
                "fallback_variant": row["fallback_variant"],
                "reason_code": row["reason_code"],
                "reason_detail": row["reason_detail"],
                "srm_p_value": row["srm_p_value"],
                "uplift_delta": row["uplift_delta"],
                "version": int(row["version"]),
                "tripped_at": row["tripped_at"],
                "updated_at": row["updated_at"],
            }

    def save_breaker_state(
        self,
        *,
        layer_id: str,
        state: str,
        fallback_variant: str,
        reason_code: str,
        reason_detail: str,
        srm_p_value: float | None,
        uplift_delta: float | None,
        expected_version: int,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT version, tripped_at FROM breaker_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            if existing is None:
                if expected_version != 0:
                    raise OptimisticLockError("breaker", layer_id, expected_version, 0)
                new_version = 1
                prev_tripped_at = None
            else:
                current_version = int(existing["version"])
                if expected_version != current_version:
                    raise OptimisticLockError("breaker", layer_id, expected_version, current_version)
                new_version = current_version + 1
                prev_tripped_at = existing["tripped_at"]

            tripped_at = now if state == "OPEN" else prev_tripped_at
            self._conn.execute(
                """
                INSERT INTO breaker_states (
                    layer_id, state, fallback_variant, reason_code, reason_detail,
                    srm_p_value, uplift_delta, version, tripped_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(layer_id) DO UPDATE SET
                    state = excluded.state,
                    fallback_variant = excluded.fallback_variant,
                    reason_code = excluded.reason_code,
                    reason_detail = excluded.reason_detail,
                    srm_p_value = excluded.srm_p_value,
                    uplift_delta = excluded.uplift_delta,
                    version = excluded.version,
                    tripped_at = excluded.tripped_at,
                    updated_at = excluded.updated_at
                """,
                (
                    layer_id,
                    state,
                    fallback_variant,
                    reason_code,
                    reason_detail,
                    srm_p_value,
                    uplift_delta,
                    new_version,
                    tripped_at,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_breaker_state(layer_id)

    def save_targeting_rules(self, rules: list[dict[str, Any]]) -> int:
        with self._lock:
            count = 0
            for rule in rules:
                self._conn.execute(
                    """
                    INSERT INTO targeting_rules (
                        rule_id, layer_id, experiment_id, rule_type, priority,
                        target_variant, match_field, match_values_json,
                        window_start_ts, window_end_ts, enabled
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rule_id) DO UPDATE SET
                        layer_id = excluded.layer_id,
                        experiment_id = excluded.experiment_id,
                        rule_type = excluded.rule_type,
                        priority = excluded.priority,
                        target_variant = excluded.target_variant,
                        match_field = excluded.match_field,
                        match_values_json = excluded.match_values_json,
                        window_start_ts = excluded.window_start_ts,
                        window_end_ts = excluded.window_end_ts,
                        enabled = excluded.enabled
                    """,
                    (
                        str(rule["rule_id"]),
                        str(rule["layer_id"]),
                        str(rule["experiment_id"]),
                        str(rule["rule_type"]),
                        int(rule["priority"]),
                        str(rule["target_variant"]),
                        str(rule["match_field"]),
                        json.dumps(list(rule.get("match_values", [])), ensure_ascii=False),
                        int(rule["window_start_ts"]),
                        int(rule["window_end_ts"]),
                        1 if rule.get("enabled", True) else 0,
                    ),
                )
                count += 1
            self._conn.commit()
            return count

    def list_targeting_rules(self, layer_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM targeting_rules WHERE layer_id = ? AND enabled = 1 ORDER BY rule_id ASC",
                (layer_id,),
            ).fetchall()
            return [
                {
                    "rule_id": r["rule_id"],
                    "layer_id": r["layer_id"],
                    "experiment_id": r["experiment_id"],
                    "rule_type": r["rule_type"],
                    "priority": int(r["priority"]),
                    "target_variant": r["target_variant"],
                    "match_field": r["match_field"],
                    "match_values": json.loads(r["match_values_json"]),
                    "window_start_ts": int(r["window_start_ts"]),
                    "window_end_ts": int(r["window_end_ts"]),
                    "enabled": bool(r["enabled"]),
                }
                for r in rows
            ]

    def append_redemption_events(self, events: list[dict[str, Any]]) -> int:
        with self._lock:
            count = 0
            for ev in events:
                self._conn.execute(
                    """
                    INSERT INTO redemption_events (
                        event_id, layer_id, experiment_id, user_id, variant_id,
                        event_ts, impression_ts, redeemed, gmv_cents,
                        slot_position, propensity, phase
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        variant_id = excluded.variant_id,
                        event_ts = excluded.event_ts,
                        impression_ts = excluded.impression_ts,
                        redeemed = excluded.redeemed,
                        gmv_cents = excluded.gmv_cents,
                        slot_position = excluded.slot_position,
                        propensity = excluded.propensity,
                        phase = excluded.phase
                    """,
                    (
                        str(ev["event_id"]),
                        str(ev["layer_id"]),
                        str(ev["experiment_id"]),
                        str(ev["user_id"]),
                        str(ev["variant_id"]),
                        int(ev["event_ts"]),
                        int(ev.get("impression_ts", ev["event_ts"])),
                        1 if ev.get("redeemed") else 0,
                        float(ev.get("gmv_cents", 0.0)),
                        int(ev.get("slot_position", 1)),
                        float(ev.get("propensity", 1.0)),
                        str(ev.get("phase", "exp")),
                    ),
                )
                count += 1
            self._conn.commit()
            return count

    def list_redemption_events(
        self,
        layer_id: str,
        experiment_id: str | None = None,
        before_ts: int | None = None,
        since_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM redemption_events WHERE layer_id = ?"
        params: list[Any] = [layer_id]
        if experiment_id is not None:
            query += " AND experiment_id = ?"
            params.append(experiment_id)
        if before_ts is not None:
            query += " AND event_ts < ?"
            params.append(int(before_ts))
        if since_ts is not None:
            query += " AND event_ts >= ?"
            params.append(int(since_ts))
        query += " ORDER BY event_ts ASC, event_id ASC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
            return [
                {
                    "event_id": r["event_id"],
                    "layer_id": r["layer_id"],
                    "experiment_id": r["experiment_id"],
                    "user_id": r["user_id"],
                    "variant_id": r["variant_id"],
                    "event_ts": int(r["event_ts"]),
                    "impression_ts": int(r["impression_ts"]),
                    "redeemed": bool(r["redeemed"]),
                    "gmv_cents": float(r["gmv_cents"]),
                    "slot_position": int(r["slot_position"]),
                    "propensity": float(r["propensity"]),
                    "phase": r["phase"],
                }
                for r in rows
            ]

    def record_assignment_receipt(self, receipt: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO assignment_receipts (
                    receipt_id, request_id, user_id, layer_id, experiment_id,
                    variant_id, bucket_id, topology_version, topology_hash,
                    breaker_state, breaker_version, forced_control_fallback,
                    matched_rule_id, reason_code, assigned_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(receipt["receipt_id"]),
                    str(receipt["request_id"]),
                    str(receipt["user_id"]),
                    str(receipt["layer_id"]),
                    str(receipt["experiment_id"]),
                    str(receipt["variant_id"]),
                    int(receipt["bucket_id"]),
                    int(receipt["topology_version"]),
                    str(receipt["topology_hash"]),
                    str(receipt["breaker_state"]),
                    int(receipt["breaker_version"]),
                    1 if receipt.get("forced_control_fallback") else 0,
                    receipt.get("matched_rule_id"),
                    str(receipt["reason_code"]),
                    str(receipt.get("assigned_at", utc_now_iso())),
                ),
            )
            self._conn.commit()

    def list_assignment_receipts(
        self, layer_id: str, experiment_id: str | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM assignment_receipts WHERE layer_id = ?"
        params: list[Any] = [layer_id]
        if experiment_id is not None:
            query += " AND experiment_id = ?"
            params.append(experiment_id)
        query += " ORDER BY assigned_at ASC, receipt_id ASC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
            return [
                {
                    "receipt_id": r["receipt_id"],
                    "request_id": r["request_id"],
                    "user_id": r["user_id"],
                    "layer_id": r["layer_id"],
                    "experiment_id": r["experiment_id"],
                    "variant_id": r["variant_id"],
                    "bucket_id": int(r["bucket_id"]),
                    "topology_version": int(r["topology_version"]),
                    "topology_hash": r["topology_hash"],
                    "breaker_state": r["breaker_state"],
                    "breaker_version": int(r["breaker_version"]),
                    "forced_control_fallback": bool(r["forced_control_fallback"]),
                    "matched_rule_id": r["matched_rule_id"],
                    "reason_code": r["reason_code"],
                    "assigned_at": r["assigned_at"],
                }
                for r in rows
            ]

    def save_verdict_ledger(self, ledger: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO verdict_ledgers (
                    verdict_id, layer_id, experiment_id, topology_version,
                    breaker_version, breaker_state, decision, srm_status,
                    cuped_uplift, ips_uplift, reconciliation_ok, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(ledger["verdict_id"]),
                    str(ledger["layer_id"]),
                    str(ledger["experiment_id"]),
                    int(ledger["topology_version"]),
                    int(ledger["breaker_version"]),
                    str(ledger["breaker_state"]),
                    str(ledger["decision"]),
                    str(ledger["srm_status"]),
                    ledger.get("cuped_uplift"),
                    ledger.get("ips_uplift"),
                    1 if ledger.get("reconciliation_ok") else 0,
                    json.dumps(ledger, ensure_ascii=False),
                    str(ledger.get("created_at", utc_now_iso())),
                ),
            )
            self._conn.commit()

    def list_verdict_ledgers(self, layer_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT payload_json FROM verdict_ledgers"
        params: list[Any] = []
        if layer_id is not None:
            query += " WHERE layer_id = ?"
            params.append(layer_id)
        query += " ORDER BY created_at ASC, verdict_id ASC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]
