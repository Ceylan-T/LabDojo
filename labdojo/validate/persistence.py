"""SQLite persistence store for LabDojo Validate async tasks and restart recovery.

Uses pure standard-library ``sqlite3`` in WAL mode with atomic transactions,
storing durable state at ``<state_dir>/validate_state.sqlite3``.

Persists five tables:
- ``sessions``: scenario/workcell config, seed, parameter snapshot digest,
  fault injector state, disconnect flag, and restart count.
- ``operations``: full 6-stage lifecycle flags, execution params, result,
  error, and strictly ordered ``seq``.
- ``jobs``: complete ``JobRecord`` snapshots including restart-recovery metadata.
- ``callbacks``: notification delivery attempts, late-receipt/duplicate markers,
  and reconnect pending queue.
- ``idempotency``: read and written ONLY when the caller explicitly enables an
  idempotency policy (``IdempotencyPolicy.mode != "none"``).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from .contract import (
    IdempotencyPolicy,
    JobRecord,
    LifecycleFlags,
    OperationError,
    ScenarioSpec,
    TransportKind,
    WorkcellSpec,
    canonical_json,
)


STORE_FILENAME = "validate_state.sqlite3"
STORE_SCHEMA_VERSION = 1


def _now_wall_ms() -> float:
    return time.time() * 1000.0


def _encode_json(value: Any) -> str:
    return canonical_json(value)


def _decode_json(raw: str | None, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    return json.loads(raw)


@dataclass(frozen=True)
class PersistedSessionRecord:
    """Durable session record persisted across service restarts."""

    session_id: str
    case_id: str = ""
    scenario: dict[str, Any] = field(default_factory=dict)
    workcell: dict[str, Any] = field(default_factory=dict)
    seed: int = 0
    parameter_snapshot_digest: str = ""
    parameter_snapshot: dict[str, Any] = field(default_factory=dict)
    fault_state: dict[str, Any] = field(default_factory=dict)
    sim_time_s: float = 0.0
    restart_count: int = 0
    disconnected: bool = False
    status: str = "active"
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at_wall_ms: float = 0.0
    updated_at_wall_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PersistedOperationRecord:
    """Durable operation record with full 6-stage lifecycle flags and monotonic seq."""

    seq: int
    session_id: str
    operation_id: str
    attempt_id: str
    operation: str
    lifecycle: LifecycleFlags
    effective_seq: int | None = None
    client_request_id: str | None = None
    job_id: str | None = None
    target_device: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    ok: bool | None = None
    result: dict[str, Any] = field(default_factory=dict)
    error: OperationError | None = None
    sim_time_s: float = 0.0
    wall_time_ms: float = 0.0
    transport: TransportKind = "python"
    caller: str = "scheduler"
    transport_delivered: bool = True
    duplicate_of: str | None = None
    created_at_wall_ms: float = 0.0
    updated_at_wall_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "effective_seq": self.effective_seq,
            "session_id": self.session_id,
            "operation_id": self.operation_id,
            "attempt_id": self.attempt_id,
            "client_request_id": self.client_request_id,
            "job_id": self.job_id,
            "operation": self.operation,
            "target_device": self.target_device,
            "params": dict(self.params),
            "lifecycle": self.lifecycle.to_dict(),
            "lifecycle_stage": self.lifecycle.highest_stage(),
            "ok": self.ok,
            "result": dict(self.result),
            "error": self.error.to_dict() if self.error is not None else None,
            "sim_time_s": self.sim_time_s,
            "wall_time_ms": self.wall_time_ms,
            "transport": self.transport,
            "caller": self.caller,
            "transport_delivered": self.transport_delivered,
            "duplicate_of": self.duplicate_of,
            "created_at_wall_ms": self.created_at_wall_ms,
            "updated_at_wall_ms": self.updated_at_wall_ms,
        }


@dataclass(frozen=True)
class PersistedCallbackRecord:
    """Durable record of a notification / webhook attempt."""

    callback_id: int
    session_id: str
    notification_kind: str
    job_id: str | None = None
    operation_id: str | None = None
    target_url: str | None = None
    attempt_number: int = 1
    is_late: bool = False
    is_duplicate: bool = False
    delivered: bool = False
    pending_for_reconnect: bool = False
    payload: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None
    sim_time_s: float = 0.0
    wall_time_ms: float = 0.0
    created_at_wall_ms: float = 0.0
    delivered_at_wall_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PersistedIdempotencyRecord:
    """Durable deduplication cache entry (used only when policy.mode != 'none')."""

    session_id: str
    idempotency_key: str
    policy_mode: str
    operation: str
    operation_id: str
    request_digest: str
    response_payload: dict[str, Any]
    job_id: str | None = None
    created_sim_time_s: float = 0.0
    created_at_wall_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _merge_lifecycle(existing: LifecycleFlags, incoming: LifecycleFlags) -> LifecycleFlags:
    """Monotonically advance lifecycle flags without silently clearing achieved stages."""
    return LifecycleFlags(
        request_received=existing.request_received or incoming.request_received,
        action_started=existing.action_started or incoming.action_started,
        action_effective=existing.action_effective or incoming.action_effective,
        action_completed=existing.action_completed or incoming.action_completed,
        receipt_sent=existing.receipt_sent or incoming.receipt_sent,
        client_confirmed=existing.client_confirmed or incoming.client_confirmed,
    )


class SQLiteValidateStore:
    """WAL-mode SQLite store with atomic transactions for Validate runtime state."""

    def __init__(self, state_dir: Path | str, *, busy_timeout_ms: int = 5000) -> None:
        self._state_dir = Path(state_dir)
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = self._state_dir / STORE_FILENAME
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._closed = False
        self._conn = sqlite3.connect(
            str(self._db_path),
            timeout=max(1.0, busy_timeout_ms / 1000.0),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_connection(busy_timeout_ms=busy_timeout_ms)
        self._init_schema()

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def __enter__(self) -> SQLiteValidateStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def _require_open(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError(f"SQLiteValidateStore at {self._db_path} is closed")
        return self._conn

    def _configure_connection(self, *, busy_timeout_ms: int) -> None:
        with self._lock:
            conn = self._require_open()
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")

    def journal_mode(self) -> str:
        with self._lock:
            conn = self._require_open()
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute statements atomically; supports nested calls via savepoints."""
        with self._lock:
            conn = self._require_open()
            depth = self._tx_depth
            savepoint_name = f"sp_validate_{depth}"
            if depth == 0:
                conn.execute("BEGIN IMMEDIATE;")
            else:
                conn.execute(f"SAVEPOINT {savepoint_name};")
            self._tx_depth += 1
            try:
                yield conn
            except BaseException:
                self._tx_depth -= 1
                if depth == 0:
                    conn.execute("ROLLBACK;")
                else:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name};")
                    conn.execute(f"RELEASE SAVEPOINT {savepoint_name};")
                raise
            else:
                self._tx_depth -= 1
                if depth == 0:
                    conn.execute("COMMIT;")
                else:
                    conn.execute(f"RELEASE SAVEPOINT {savepoint_name};")

    def _init_schema(self) -> None:
        ddl_statements = (
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL DEFAULT '',
                scenario_json TEXT NOT NULL DEFAULT '{}',
                workcell_json TEXT NOT NULL DEFAULT '{}',
                seed INTEGER NOT NULL DEFAULT 0,
                parameter_snapshot_digest TEXT NOT NULL DEFAULT '',
                parameter_snapshot_json TEXT NOT NULL DEFAULT '{}',
                fault_state_json TEXT NOT NULL DEFAULT '{}',
                sim_time_s REAL NOT NULL DEFAULT 0.0,
                restart_count INTEGER NOT NULL DEFAULT 0,
                disconnected INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at_wall_ms REAL NOT NULL DEFAULT 0.0,
                updated_at_wall_ms REAL NOT NULL DEFAULT 0.0
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS operations (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                effective_seq INTEGER,
                session_id TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                client_request_id TEXT,
                job_id TEXT,
                operation TEXT NOT NULL,
                target_device TEXT,
                params_json TEXT NOT NULL DEFAULT '{}',
                request_received INTEGER NOT NULL DEFAULT 0,
                action_started INTEGER NOT NULL DEFAULT 0,
                action_effective INTEGER NOT NULL DEFAULT 0,
                action_completed INTEGER NOT NULL DEFAULT 0,
                receipt_sent INTEGER NOT NULL DEFAULT 0,
                client_confirmed INTEGER NOT NULL DEFAULT 0,
                ok INTEGER,
                result_json TEXT NOT NULL DEFAULT '{}',
                error_json TEXT,
                sim_time_s REAL NOT NULL DEFAULT 0.0,
                wall_time_ms REAL NOT NULL DEFAULT 0.0,
                transport TEXT NOT NULL DEFAULT 'python',
                caller TEXT NOT NULL DEFAULT 'scheduler',
                transport_delivered INTEGER NOT NULL DEFAULT 1,
                duplicate_of TEXT,
                created_at_wall_ms REAL NOT NULL DEFAULT 0.0,
                updated_at_wall_ms REAL NOT NULL DEFAULT 0.0,
                UNIQUE (session_id, operation_id)
            );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_operations_session_seq
                ON operations (session_id, seq);
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_operations_session_effective
                ON operations (session_id, action_effective, seq);
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_operations_session_job
                ON operations (session_id, job_id);
            """,
            """
            CREATE TABLE IF NOT EXISTS jobs (
                session_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                operation TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                client_request_id TEXT,
                target_device TEXT,
                params_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL,
                request_received INTEGER NOT NULL DEFAULT 0,
                action_started INTEGER NOT NULL DEFAULT 0,
                action_effective INTEGER NOT NULL DEFAULT 0,
                action_completed INTEGER NOT NULL DEFAULT 0,
                receipt_sent INTEGER NOT NULL DEFAULT 0,
                client_confirmed INTEGER NOT NULL DEFAULT 0,
                created_sim_time_s REAL NOT NULL DEFAULT 0.0,
                started_sim_time_s REAL,
                deadline_sim_time_s REAL,
                completed_sim_time_s REAL,
                timeout_s REAL,
                callback_url TEXT,
                callback_attempts INTEGER NOT NULL DEFAULT 0,
                callback_delivered INTEGER NOT NULL DEFAULT 0,
                result_json TEXT NOT NULL DEFAULT '{}',
                error_json TEXT,
                recovered_from_restart INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (session_id, job_id)
            );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_jobs_session_op
                ON jobs (session_id, operation_id);
            """,
            """
            CREATE TABLE IF NOT EXISTS callbacks (
                callback_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                job_id TEXT,
                operation_id TEXT,
                notification_kind TEXT NOT NULL,
                target_url TEXT,
                attempt_number INTEGER NOT NULL DEFAULT 1,
                is_late INTEGER NOT NULL DEFAULT 0,
                is_duplicate INTEGER NOT NULL DEFAULT 0,
                delivered INTEGER NOT NULL DEFAULT 0,
                pending_for_reconnect INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL DEFAULT '{}',
                error_message TEXT,
                sim_time_s REAL NOT NULL DEFAULT 0.0,
                wall_time_ms REAL NOT NULL DEFAULT 0.0,
                created_at_wall_ms REAL NOT NULL DEFAULT 0.0,
                delivered_at_wall_ms REAL
            );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_callbacks_session_job
                ON callbacks (session_id, job_id, callback_id);
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_callbacks_session_pending
                ON callbacks (session_id, pending_for_reconnect, callback_id);
            """,
            """
            CREATE TABLE IF NOT EXISTS idempotency (
                session_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                policy_mode TEXT NOT NULL,
                operation TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                job_id TEXT,
                request_digest TEXT NOT NULL,
                response_json TEXT NOT NULL,
                created_sim_time_s REAL NOT NULL DEFAULT 0.0,
                created_at_wall_ms REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (session_id, idempotency_key)
            );
            """,
        )
        with self.transaction() as conn:
            for stmt in ddl_statements:
                conn.execute(stmt)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> PersistedSessionRecord:
        return PersistedSessionRecord(
            session_id=str(row["session_id"]),
            case_id=str(row["case_id"]),
            scenario=dict(_decode_json(row["scenario_json"], {})),
            workcell=dict(_decode_json(row["workcell_json"], {})),
            seed=int(row["seed"]),
            parameter_snapshot_digest=str(row["parameter_snapshot_digest"]),
            parameter_snapshot=dict(_decode_json(row["parameter_snapshot_json"], {})),
            fault_state=dict(_decode_json(row["fault_state_json"], {})),
            sim_time_s=float(row["sim_time_s"]),
            restart_count=int(row["restart_count"]),
            disconnected=bool(row["disconnected"]),
            status=str(row["status"]),
            metadata=dict(_decode_json(row["metadata_json"], {})),
            created_at_wall_ms=float(row["created_at_wall_ms"]),
            updated_at_wall_ms=float(row["updated_at_wall_ms"]),
        )

    def upsert_session(
        self,
        session_id: str,
        *,
        scenario: ScenarioSpec | Mapping[str, Any] | None = None,
        workcell: WorkcellSpec | Mapping[str, Any] | None = None,
        case_id: str | None = None,
        seed: int | None = None,
        parameter_snapshot_digest: str | None = None,
        parameter_snapshot: Mapping[str, Any] | None = None,
        fault_state: Mapping[str, Any] | None = None,
        sim_time_s: float | None = None,
        restart_count: int | None = None,
        disconnected: bool | None = None,
        status: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> PersistedSessionRecord:
        now_ms = _now_wall_ms()
        scenario_dict: dict[str, Any] | None = None
        if isinstance(scenario, ScenarioSpec):
            scenario_dict = scenario.to_dict()
            if case_id is None:
                case_id = scenario.case_id
            if seed is None:
                seed = scenario.seed
        elif isinstance(scenario, Mapping):
            scenario_dict = dict(scenario)
            if case_id is None and "case_id" in scenario_dict:
                case_id = str(scenario_dict["case_id"])
            if seed is None and "seed" in scenario_dict:
                seed = int(scenario_dict["seed"])

        workcell_dict: dict[str, Any] | None = None
        if isinstance(workcell, WorkcellSpec):
            workcell_dict = workcell.to_dict()
        elif isinstance(workcell, Mapping):
            workcell_dict = dict(workcell)

        with self.transaction() as conn:
            existing_row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?;",
                (session_id,),
            ).fetchone()
            existing = self._row_to_session(existing_row) if existing_row is not None else None

            final_case_id = case_id if case_id is not None else (existing.case_id if existing else "")
            final_scenario = scenario_dict if scenario_dict is not None else (existing.scenario if existing else {})
            final_workcell = workcell_dict if workcell_dict is not None else (existing.workcell if existing else {})
            final_seed = int(seed) if seed is not None else (existing.seed if existing else 0)
            final_digest = (
                parameter_snapshot_digest
                if parameter_snapshot_digest is not None
                else (existing.parameter_snapshot_digest if existing else "")
            )
            final_snapshot = (
                dict(parameter_snapshot)
                if parameter_snapshot is not None
                else (existing.parameter_snapshot if existing else {})
            )
            final_fault_state = (
                dict(fault_state)
                if fault_state is not None
                else (existing.fault_state if existing else {})
            )
            final_sim_time = (
                float(sim_time_s)
                if sim_time_s is not None
                else (existing.sim_time_s if existing else 0.0)
            )
            final_restarts = (
                int(restart_count)
                if restart_count is not None
                else (existing.restart_count if existing else 0)
            )
            final_disconnected = (
                bool(disconnected)
                if disconnected is not None
                else (existing.disconnected if existing else False)
            )
            final_status = status if status is not None else (existing.status if existing else "active")
            final_metadata = (
                dict(metadata)
                if metadata is not None
                else (existing.metadata if existing else {})
            )
            created_ms = existing.created_at_wall_ms if existing else now_ms

            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, case_id, scenario_json, workcell_json, seed,
                    parameter_snapshot_digest, parameter_snapshot_json, fault_state_json,
                    sim_time_s, restart_count, disconnected, status, metadata_json,
                    created_at_wall_ms, updated_at_wall_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    case_id = excluded.case_id,
                    scenario_json = excluded.scenario_json,
                    workcell_json = excluded.workcell_json,
                    seed = excluded.seed,
                    parameter_snapshot_digest = excluded.parameter_snapshot_digest,
                    parameter_snapshot_json = excluded.parameter_snapshot_json,
                    fault_state_json = excluded.fault_state_json,
                    sim_time_s = excluded.sim_time_s,
                    restart_count = excluded.restart_count,
                    disconnected = excluded.disconnected,
                    status = excluded.status,
                    metadata_json = excluded.metadata_json,
                    updated_at_wall_ms = excluded.updated_at_wall_ms;
                """,
                (
                    session_id,
                    final_case_id,
                    _encode_json(final_scenario),
                    _encode_json(final_workcell),
                    final_seed,
                    final_digest,
                    _encode_json(final_snapshot),
                    _encode_json(final_fault_state),
                    final_sim_time,
                    final_restarts,
                    int(final_disconnected),
                    final_status,
                    _encode_json(final_metadata),
                    created_ms,
                    now_ms,
                ),
            )
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?;",
                (session_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_session(row)

    def get_session(self, session_id: str) -> PersistedSessionRecord | None:
        with self._lock:
            conn = self._require_open()
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?;",
                (session_id,),
            ).fetchone()
            return self._row_to_session(row) if row is not None else None

    def list_sessions(self) -> tuple[PersistedSessionRecord, ...]:
        with self._lock:
            conn = self._require_open()
            rows = conn.execute("SELECT * FROM sessions ORDER BY created_at_wall_ms ASC, session_id ASC;").fetchall()
            return tuple(self._row_to_session(row) for row in rows)

    def update_session_fault_state(self, session_id: str, fault_state: Mapping[str, Any]) -> PersistedSessionRecord:
        return self.upsert_session(session_id, fault_state=fault_state)

    def update_session_sim_time(self, session_id: str, sim_time_s: float) -> PersistedSessionRecord:
        return self.upsert_session(session_id, sim_time_s=sim_time_s)

    def set_session_disconnected(self, session_id: str, disconnected: bool) -> PersistedSessionRecord:
        return self.upsert_session(session_id, disconnected=disconnected)

    def increment_restart_count(self, session_id: str) -> int:
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT restart_count FROM sessions WHERE session_id = ?;",
                (session_id,),
            ).fetchone()
            if row is None:
                self.upsert_session(session_id, restart_count=1)
                return 1
            new_count = int(row["restart_count"]) + 1
            conn.execute(
                "UPDATE sessions SET restart_count = ?, updated_at_wall_ms = ? WHERE session_id = ?;",
                (new_count, _now_wall_ms(), session_id),
            )
            return new_count

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_operation(row: sqlite3.Row) -> PersistedOperationRecord:
        err_raw = _decode_json(row["error_json"], None)
        ok_val = row["ok"]
        return PersistedOperationRecord(
            seq=int(row["seq"]),
            effective_seq=(int(row["effective_seq"]) if row["effective_seq"] is not None else None),
            session_id=str(row["session_id"]),
            operation_id=str(row["operation_id"]),
            attempt_id=str(row["attempt_id"]),
            client_request_id=row["client_request_id"],
            job_id=row["job_id"],
            operation=str(row["operation"]),
            target_device=row["target_device"],
            params=dict(_decode_json(row["params_json"], {})),
            lifecycle=LifecycleFlags(
                request_received=bool(row["request_received"]),
                action_started=bool(row["action_started"]),
                action_effective=bool(row["action_effective"]),
                action_completed=bool(row["action_completed"]),
                receipt_sent=bool(row["receipt_sent"]),
                client_confirmed=bool(row["client_confirmed"]),
            ),
            ok=(bool(ok_val) if ok_val is not None else None),
            result=dict(_decode_json(row["result_json"], {})),
            error=OperationError.from_dict(err_raw) if isinstance(err_raw, dict) else None,
            sim_time_s=float(row["sim_time_s"]),
            wall_time_ms=float(row["wall_time_ms"]),
            transport=row["transport"],
            caller=str(row["caller"]),
            transport_delivered=bool(row["transport_delivered"]),
            duplicate_of=row["duplicate_of"],
            created_at_wall_ms=float(row["created_at_wall_ms"]),
            updated_at_wall_ms=float(row["updated_at_wall_ms"]),
        )

    def upsert_operation(
        self,
        *,
        session_id: str,
        operation_id: str,
        attempt_id: str,
        operation: str,
        lifecycle: LifecycleFlags,
        client_request_id: str | None = None,
        job_id: str | None = None,
        target_device: str | None = None,
        params: Mapping[str, Any] | None = None,
        ok: bool | None = None,
        result: Mapping[str, Any] | None = None,
        error: OperationError | None = None,
        sim_time_s: float = 0.0,
        wall_time_ms: float = 0.0,
        transport: TransportKind = "python",
        caller: str = "scheduler",
        transport_delivered: bool = True,
        duplicate_of: str | None = None,
        monotonic_lifecycle: bool = True,
    ) -> PersistedOperationRecord:
        """Insert or update an operation while preserving original ``seq`` ordering."""
        now_ms = _now_wall_ms()
        with self.transaction() as conn:
            existing_row = conn.execute(
                "SELECT * FROM operations WHERE session_id = ? AND operation_id = ?;",
                (session_id, operation_id),
            ).fetchone()
            if existing_row is None:
                eff_seq: int | None = None
                if lifecycle.action_effective:
                    max_row = conn.execute(
                        "SELECT COALESCE(MAX(effective_seq), 0) AS m FROM operations WHERE session_id = ?;",
                        (session_id,),
                    ).fetchone()
                    eff_seq = int(max_row["m"]) + 1
                conn.execute(
                    """
                    INSERT INTO operations (
                        effective_seq, session_id, operation_id, attempt_id, client_request_id, job_id,
                        operation, target_device, params_json,
                        request_received, action_started, action_effective,
                        action_completed, receipt_sent, client_confirmed,
                        ok, result_json, error_json, sim_time_s, wall_time_ms,
                        transport, caller, transport_delivered, duplicate_of,
                        created_at_wall_ms, updated_at_wall_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        eff_seq,
                        session_id,
                        operation_id,
                        attempt_id,
                        client_request_id,
                        job_id,
                        operation,
                        target_device,
                        _encode_json(dict(params or {})),
                        int(lifecycle.request_received),
                        int(lifecycle.action_started),
                        int(lifecycle.action_effective),
                        int(lifecycle.action_completed),
                        int(lifecycle.receipt_sent),
                        int(lifecycle.client_confirmed),
                        (int(ok) if ok is not None else None),
                        _encode_json(dict(result or {})),
                        (_encode_json(error.to_dict()) if error is not None else None),
                        float(sim_time_s),
                        float(wall_time_ms),
                        str(transport),
                        str(caller),
                        int(transport_delivered),
                        duplicate_of,
                        now_ms,
                        now_ms,
                    ),
                )
            else:
                existing = self._row_to_operation(existing_row)
                merged_flags = _merge_lifecycle(existing.lifecycle, lifecycle) if monotonic_lifecycle else lifecycle
                eff_seq = existing.effective_seq
                if merged_flags.action_effective and eff_seq is None:
                    max_row = conn.execute(
                        "SELECT COALESCE(MAX(effective_seq), 0) AS m FROM operations WHERE session_id = ?;",
                        (session_id,),
                    ).fetchone()
                    eff_seq = int(max_row["m"]) + 1
                final_params = dict(params) if params is not None else existing.params
                final_result = dict(result) if result is not None else existing.result
                final_error = error if error is not None else existing.error
                final_ok = ok if ok is not None else existing.ok
                final_job_id = job_id if job_id is not None else existing.job_id
                final_client_req = client_request_id if client_request_id is not None else existing.client_request_id
                final_device = target_device if target_device is not None else existing.target_device
                final_dup = duplicate_of if duplicate_of is not None else existing.duplicate_of
                conn.execute(
                    """
                    UPDATE operations SET
                        effective_seq = ?,
                        attempt_id = ?,
                        client_request_id = ?,
                        job_id = ?,
                        operation = ?,
                        target_device = ?,
                        params_json = ?,
                        request_received = ?,
                        action_started = ?,
                        action_effective = ?,
                        action_completed = ?,
                        receipt_sent = ?,
                        client_confirmed = ?,
                        ok = ?,
                        result_json = ?,
                        error_json = ?,
                        sim_time_s = ?,
                        wall_time_ms = ?,
                        transport = ?,
                        caller = ?,
                        transport_delivered = ?,
                        duplicate_of = ?,
                        updated_at_wall_ms = ?
                    WHERE session_id = ? AND operation_id = ?;
                    """,
                    (
                        eff_seq,
                        attempt_id,
                        final_client_req,
                        final_job_id,
                        operation,
                        final_device,
                        _encode_json(final_params),
                        int(merged_flags.request_received),
                        int(merged_flags.action_started),
                        int(merged_flags.action_effective),
                        int(merged_flags.action_completed),
                        int(merged_flags.receipt_sent),
                        int(merged_flags.client_confirmed),
                        (int(final_ok) if final_ok is not None else None),
                        _encode_json(final_result),
                        (_encode_json(final_error.to_dict()) if final_error is not None else None),
                        float(sim_time_s),
                        float(wall_time_ms),
                        str(transport),
                        str(caller),
                        int(transport_delivered),
                        final_dup,
                        now_ms,
                        session_id,
                        operation_id,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM operations WHERE session_id = ? AND operation_id = ?;",
                (session_id, operation_id),
            ).fetchone()
            assert row is not None
            return self._row_to_operation(row)

    def update_operation_lifecycle(
        self,
        session_id: str,
        operation_id: str,
        *,
        request_received: bool | None = None,
        action_started: bool | None = None,
        action_effective: bool | None = None,
        action_completed: bool | None = None,
        receipt_sent: bool | None = None,
        client_confirmed: bool | None = None,
    ) -> PersistedOperationRecord | None:
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM operations WHERE session_id = ? AND operation_id = ?;",
                (session_id, operation_id),
            ).fetchone()
            if row is None:
                return None
            existing = self._row_to_operation(row)
            flags = LifecycleFlags(
                request_received=existing.lifecycle.request_received or bool(request_received),
                action_started=existing.lifecycle.action_started or bool(action_started),
                action_effective=existing.lifecycle.action_effective or bool(action_effective),
                action_completed=existing.lifecycle.action_completed or bool(action_completed),
                receipt_sent=existing.lifecycle.receipt_sent or bool(receipt_sent),
                client_confirmed=existing.lifecycle.client_confirmed or bool(client_confirmed),
            )
            eff_seq = existing.effective_seq
            if flags.action_effective and eff_seq is None:
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(effective_seq), 0) AS m FROM operations WHERE session_id = ?;",
                    (session_id,),
                ).fetchone()
                eff_seq = int(max_row["m"]) + 1
            conn.execute(
                """
                UPDATE operations SET
                    effective_seq = ?,
                    request_received = ?,
                    action_started = ?,
                    action_effective = ?,
                    action_completed = ?,
                    receipt_sent = ?,
                    client_confirmed = ?,
                    updated_at_wall_ms = ?
                WHERE session_id = ? AND operation_id = ?;
                """,
                (
                    eff_seq,
                    int(flags.request_received),
                    int(flags.action_started),
                    int(flags.action_effective),
                    int(flags.action_completed),
                    int(flags.receipt_sent),
                    int(flags.client_confirmed),
                    _now_wall_ms(),
                    session_id,
                    operation_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM operations WHERE session_id = ? AND operation_id = ?;",
                (session_id, operation_id),
            ).fetchone()
            assert updated is not None
            return self._row_to_operation(updated)

    def get_operation(self, session_id: str, operation_id: str) -> PersistedOperationRecord | None:
        with self._lock:
            conn = self._require_open()
            row = conn.execute(
                "SELECT * FROM operations WHERE session_id = ? AND operation_id = ?;",
                (session_id, operation_id),
            ).fetchone()
            return self._row_to_operation(row) if row is not None else None

    def get_operation_by_job_id(self, session_id: str, job_id: str) -> PersistedOperationRecord | None:
        with self._lock:
            conn = self._require_open()
            row = conn.execute(
                "SELECT * FROM operations WHERE session_id = ? AND job_id = ? ORDER BY seq ASC LIMIT 1;",
                (session_id, job_id),
            ).fetchone()
            return self._row_to_operation(row) if row is not None else None

    def list_operations(
        self,
        session_id: str,
        *,
        effective_only: bool = False,
    ) -> tuple[PersistedOperationRecord, ...]:
        with self._lock:
            conn = self._require_open()
            if effective_only:
                rows = conn.execute(
                    """
                    SELECT * FROM operations
                    WHERE session_id = ? AND action_effective = 1
                    ORDER BY COALESCE(effective_seq, seq) ASC, seq ASC;
                    """,
                    (session_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM operations WHERE session_id = ? ORDER BY seq ASC;",
                    (session_id,),
                ).fetchall()
            return tuple(self._row_to_operation(row) for row in rows)

    def has_effective_operation(
        self,
        session_id: str,
        *,
        operation_id: str | None = None,
        job_id: str | None = None,
    ) -> bool:
        if operation_id is None and job_id is None:
            raise ValueError("Provide at least one of operation_id or job_id")
        with self._lock:
            conn = self._require_open()
            if operation_id is not None and job_id is not None:
                row = conn.execute(
                    """
                    SELECT 1 FROM operations
                    WHERE session_id = ? AND action_effective = 1
                      AND (operation_id = ? OR job_id = ?)
                    LIMIT 1;
                    """,
                    (session_id, operation_id, job_id),
                ).fetchone()
            elif operation_id is not None:
                row = conn.execute(
                    """
                    SELECT 1 FROM operations
                    WHERE session_id = ? AND operation_id = ? AND action_effective = 1
                    LIMIT 1;
                    """,
                    (session_id, operation_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT 1 FROM operations
                    WHERE session_id = ? AND job_id = ? AND action_effective = 1
                    LIMIT 1;
                    """,
                    (session_id, job_id),
                ).fetchone()
            if row is not None:
                return True

            # Fallback check against jobs table in case only job record was persisted.
            if job_id is not None:
                jrow = conn.execute(
                    """
                    SELECT 1 FROM jobs
                    WHERE session_id = ? AND job_id = ? AND action_effective = 1
                    LIMIT 1;
                    """,
                    (session_id, job_id),
                ).fetchone()
                if jrow is not None:
                    return True
            if operation_id is not None:
                jrow = conn.execute(
                    """
                    SELECT 1 FROM jobs
                    WHERE session_id = ? AND operation_id = ? AND action_effective = 1
                    LIMIT 1;
                    """,
                    (session_id, operation_id),
                ).fetchone()
                if jrow is not None:
                    return True
            return False

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> JobRecord:
        err_raw = _decode_json(row["error_json"], None)
        return JobRecord(
            job_id=str(row["job_id"]),
            session_id=str(row["session_id"]),
            operation=str(row["operation"]),
            operation_id=str(row["operation_id"]),
            attempt_id=str(row["attempt_id"]),
            client_request_id=row["client_request_id"],
            target_device=row["target_device"],
            params=dict(_decode_json(row["params_json"], {})),
            status=row["status"],
            lifecycle=LifecycleFlags(
                request_received=bool(row["request_received"]),
                action_started=bool(row["action_started"]),
                action_effective=bool(row["action_effective"]),
                action_completed=bool(row["action_completed"]),
                receipt_sent=bool(row["receipt_sent"]),
                client_confirmed=bool(row["client_confirmed"]),
            ),
            created_sim_time_s=float(row["created_sim_time_s"]),
            started_sim_time_s=(float(row["started_sim_time_s"]) if row["started_sim_time_s"] is not None else None),
            deadline_sim_time_s=(
                float(row["deadline_sim_time_s"]) if row["deadline_sim_time_s"] is not None else None
            ),
            completed_sim_time_s=(
                float(row["completed_sim_time_s"]) if row["completed_sim_time_s"] is not None else None
            ),
            timeout_s=(float(row["timeout_s"]) if row["timeout_s"] is not None else None),
            callback_url=row["callback_url"],
            callback_attempts=int(row["callback_attempts"]),
            callback_delivered=bool(row["callback_delivered"]),
            result=dict(_decode_json(row["result_json"], {})),
            error=OperationError.from_dict(err_raw) if isinstance(err_raw, dict) else None,
            recovered_from_restart=bool(row["recovered_from_restart"]),
        )

    def save_job(self, job: JobRecord) -> JobRecord:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    session_id, job_id, operation, operation_id, attempt_id,
                    client_request_id, target_device, params_json, status,
                    request_received, action_started, action_effective,
                    action_completed, receipt_sent, client_confirmed,
                    created_sim_time_s, started_sim_time_s, deadline_sim_time_s,
                    completed_sim_time_s, timeout_s, callback_url,
                    callback_attempts, callback_delivered,
                    result_json, error_json, recovered_from_restart
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, job_id) DO UPDATE SET
                    operation = excluded.operation,
                    operation_id = excluded.operation_id,
                    attempt_id = excluded.attempt_id,
                    client_request_id = excluded.client_request_id,
                    target_device = excluded.target_device,
                    params_json = excluded.params_json,
                    status = excluded.status,
                    request_received = excluded.request_received,
                    action_started = excluded.action_started,
                    action_effective = excluded.action_effective,
                    action_completed = excluded.action_completed,
                    receipt_sent = excluded.receipt_sent,
                    client_confirmed = excluded.client_confirmed,
                    created_sim_time_s = excluded.created_sim_time_s,
                    started_sim_time_s = excluded.started_sim_time_s,
                    deadline_sim_time_s = excluded.deadline_sim_time_s,
                    completed_sim_time_s = excluded.completed_sim_time_s,
                    timeout_s = excluded.timeout_s,
                    callback_url = excluded.callback_url,
                    callback_attempts = excluded.callback_attempts,
                    callback_delivered = excluded.callback_delivered,
                    result_json = excluded.result_json,
                    error_json = excluded.error_json,
                    recovered_from_restart = excluded.recovered_from_restart;
                """,
                (
                    job.session_id,
                    job.job_id,
                    job.operation,
                    job.operation_id,
                    job.attempt_id,
                    job.client_request_id,
                    job.target_device,
                    _encode_json(job.params),
                    job.status,
                    int(job.lifecycle.request_received),
                    int(job.lifecycle.action_started),
                    int(job.lifecycle.action_effective),
                    int(job.lifecycle.action_completed),
                    int(job.lifecycle.receipt_sent),
                    int(job.lifecycle.client_confirmed),
                    float(job.created_sim_time_s),
                    (float(job.started_sim_time_s) if job.started_sim_time_s is not None else None),
                    (float(job.deadline_sim_time_s) if job.deadline_sim_time_s is not None else None),
                    (float(job.completed_sim_time_s) if job.completed_sim_time_s is not None else None),
                    (float(job.timeout_s) if job.timeout_s is not None else None),
                    job.callback_url,
                    int(job.callback_attempts),
                    int(job.callback_delivered),
                    _encode_json(job.result),
                    (_encode_json(job.error.to_dict()) if job.error is not None else None),
                    int(job.recovered_from_restart),
                ),
            )
        return job

    def get_job(self, session_id: str, job_id: str) -> JobRecord | None:
        with self._lock:
            conn = self._require_open()
            row = conn.execute(
                "SELECT * FROM jobs WHERE session_id = ? AND job_id = ?;",
                (session_id, job_id),
            ).fetchone()
            return self._row_to_job(row) if row is not None else None

    def get_job_by_operation_id(self, session_id: str, operation_id: str) -> JobRecord | None:
        with self._lock:
            conn = self._require_open()
            row = conn.execute(
                "SELECT * FROM jobs WHERE session_id = ? AND operation_id = ? LIMIT 1;",
                (session_id, operation_id),
            ).fetchone()
            return self._row_to_job(row) if row is not None else None

    def list_jobs(self, session_id: str) -> tuple[JobRecord, ...]:
        with self._lock:
            conn = self._require_open()
            rows = conn.execute(
                "SELECT * FROM jobs WHERE session_id = ? ORDER BY created_sim_time_s ASC, job_id ASC;",
                (session_id,),
            ).fetchall()
            return tuple(self._row_to_job(row) for row in rows)

    # ------------------------------------------------------------------
    # Callbacks / Notifications
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_callback(row: sqlite3.Row) -> PersistedCallbackRecord:
        return PersistedCallbackRecord(
            callback_id=int(row["callback_id"]),
            session_id=str(row["session_id"]),
            job_id=row["job_id"],
            operation_id=row["operation_id"],
            notification_kind=str(row["notification_kind"]),
            target_url=row["target_url"],
            attempt_number=int(row["attempt_number"]),
            is_late=bool(row["is_late"]),
            is_duplicate=bool(row["is_duplicate"]),
            delivered=bool(row["delivered"]),
            pending_for_reconnect=bool(row["pending_for_reconnect"]),
            payload=dict(_decode_json(row["payload_json"], {})),
            error_message=row["error_message"],
            sim_time_s=float(row["sim_time_s"]),
            wall_time_ms=float(row["wall_time_ms"]),
            created_at_wall_ms=float(row["created_at_wall_ms"]),
            delivered_at_wall_ms=(
                float(row["delivered_at_wall_ms"]) if row["delivered_at_wall_ms"] is not None else None
            ),
        )

    def record_callback(
        self,
        *,
        session_id: str,
        notification_kind: str,
        payload: Mapping[str, Any],
        job_id: str | None = None,
        operation_id: str | None = None,
        target_url: str | None = None,
        attempt_number: int = 1,
        is_late: bool = False,
        is_duplicate: bool = False,
        delivered: bool = False,
        pending_for_reconnect: bool = False,
        error_message: str | None = None,
        sim_time_s: float = 0.0,
        wall_time_ms: float = 0.0,
    ) -> PersistedCallbackRecord:
        now_ms = _now_wall_ms()
        delivered_ms = now_ms if delivered else None
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO callbacks (
                    session_id, job_id, operation_id, notification_kind, target_url,
                    attempt_number, is_late, is_duplicate, delivered,
                    pending_for_reconnect, payload_json, error_message,
                    sim_time_s, wall_time_ms, created_at_wall_ms, delivered_at_wall_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    session_id,
                    job_id,
                    operation_id,
                    notification_kind,
                    target_url,
                    int(attempt_number),
                    int(is_late),
                    int(is_duplicate),
                    int(delivered),
                    int(pending_for_reconnect),
                    _encode_json(dict(payload)),
                    error_message,
                    float(sim_time_s),
                    float(wall_time_ms),
                    now_ms,
                    delivered_ms,
                ),
            )
            cb_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT * FROM callbacks WHERE callback_id = ?;",
                (cb_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_callback(row)

    def mark_callback_delivered(
        self,
        callback_id: int,
        *,
        delivered: bool = True,
        pending_for_reconnect: bool = False,
        error_message: str | None = None,
    ) -> PersistedCallbackRecord | None:
        now_ms = _now_wall_ms() if delivered else None
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE callbacks SET
                    delivered = ?,
                    pending_for_reconnect = ?,
                    error_message = ?,
                    delivered_at_wall_ms = COALESCE(?, delivered_at_wall_ms)
                WHERE callback_id = ?;
                """,
                (int(delivered), int(pending_for_reconnect), error_message, now_ms, int(callback_id)),
            )
            row = conn.execute(
                "SELECT * FROM callbacks WHERE callback_id = ?;",
                (int(callback_id),),
            ).fetchone()
            return self._row_to_callback(row) if row is not None else None

    def list_callbacks(
        self,
        session_id: str,
        *,
        job_id: str | None = None,
        pending_only: bool = False,
    ) -> tuple[PersistedCallbackRecord, ...]:
        with self._lock:
            conn = self._require_open()
            clauses = ["session_id = ?"]
            args: list[Any] = [session_id]
            if job_id is not None:
                clauses.append("job_id = ?")
                args.append(job_id)
            if pending_only:
                clauses.append("pending_for_reconnect = 1")
            where_sql = " AND ".join(clauses)
            rows = conn.execute(
                f"SELECT * FROM callbacks WHERE {where_sql} ORDER BY callback_id ASC;",
                tuple(args),
            ).fetchall()
            return tuple(self._row_to_callback(row) for row in rows)

    # ------------------------------------------------------------------
    # Idempotency (STRICTLY gated by explicit IdempotencyPolicy.mode != "none")
    # ------------------------------------------------------------------

    @staticmethod
    def _is_idempotency_enabled(policy: IdempotencyPolicy | None) -> bool:
        return policy is not None and policy.mode != "none"

    @staticmethod
    def _row_to_idempotency(row: sqlite3.Row) -> PersistedIdempotencyRecord:
        return PersistedIdempotencyRecord(
            session_id=str(row["session_id"]),
            idempotency_key=str(row["idempotency_key"]),
            policy_mode=str(row["policy_mode"]),
            operation=str(row["operation"]),
            operation_id=str(row["operation_id"]),
            job_id=row["job_id"],
            request_digest=str(row["request_digest"]),
            response_payload=dict(_decode_json(row["response_json"], {})),
            created_sim_time_s=float(row["created_sim_time_s"]),
            created_at_wall_ms=float(row["created_at_wall_ms"]),
        )

    def get_idempotency_record(
        self,
        session_id: str,
        idempotency_key: str | None,
        *,
        policy: IdempotencyPolicy | None,
    ) -> PersistedIdempotencyRecord | None:
        """Read idempotency cache ONLY when policy explicitly enables deduplication."""
        if not self._is_idempotency_enabled(policy) or not idempotency_key:
            return None
        with self._lock:
            conn = self._require_open()
            row = conn.execute(
                "SELECT * FROM idempotency WHERE session_id = ? AND idempotency_key = ?;",
                (session_id, idempotency_key),
            ).fetchone()
            return self._row_to_idempotency(row) if row is not None else None

    def put_idempotency_record(
        self,
        session_id: str,
        idempotency_key: str | None,
        *,
        policy: IdempotencyPolicy | None,
        operation: str,
        operation_id: str,
        request_digest: str,
        response_payload: Mapping[str, Any],
        job_id: str | None = None,
        sim_time_s: float = 0.0,
    ) -> bool:
        """Write idempotency cache ONLY when policy explicitly enables deduplication."""
        if not self._is_idempotency_enabled(policy) or not idempotency_key:
            return False
        assert policy is not None
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO idempotency (
                    session_id, idempotency_key, policy_mode, operation,
                    operation_id, job_id, request_digest, response_json,
                    created_sim_time_s, created_at_wall_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, idempotency_key) DO NOTHING;
                """,
                (
                    session_id,
                    idempotency_key,
                    policy.mode,
                    operation,
                    operation_id,
                    job_id,
                    request_digest,
                    _encode_json(dict(response_payload)),
                    float(sim_time_s),
                    _now_wall_ms(),
                ),
            )
        return True

    def count_idempotency_records(self, session_id: str | None = None) -> int:
        with self._lock:
            conn = self._require_open()
            if session_id is None:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM idempotency;").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM idempotency WHERE session_id = ?;",
                    (session_id,),
                ).fetchone()
            return int(row["cnt"]) if row is not None else 0


__all__ = [
    "PersistedCallbackRecord",
    "PersistedIdempotencyRecord",
    "PersistedOperationRecord",
    "PersistedSessionRecord",
    "SQLiteValidateStore",
    "STORE_FILENAME",
    "STORE_SCHEMA_VERSION",
]
