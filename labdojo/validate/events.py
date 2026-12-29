"""Append-only structured validation event recorder, redaction, and deterministic digest."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
import json
import re
import threading
import time
from typing import Any

from .contract import (
    LifecycleFlags,
    TransportKind,
    ValidationEvent,
    canonical_json,
    canonical_sha256,
)

REDACTED_VALUE = "[REDACTED]"

_SENSITIVE_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "authorization",
        "credential",
        "credentials",
        "apikey",
        "privatekey",
        "cookie",
        "cookies",
        "bearer",
    }
)

_SENSITIVE_KEY_PHRASES: tuple[str, ...] = (
    "api_key",
    "apikey",
    "access_key",
    "secret_key",
    "private_key",
    "client_secret",
    "session_key",
    "signing_key",
    "auth_header",
    "auth_token",
    "proxy_authorization",
    "set_cookie",
    "x_api_key",
    "x_auth_token",
)

_VOLATILE_DIGEST_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "wall_time_s",
        "wall_time_ms",
        "run_id",
        "session_id",
        "created_utc",
        "recorded_at_utc",
    }
)

_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_URL_USERINFO_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api_key|apikey|token|access_token|secret|password|passwd|auth_token)=)([^&\s#]+)"
)


def _is_sensitive_key(key: str) -> bool:
    """Return True when a payload key refers to credentials or secrets."""
    raw = str(key).strip()
    if not raw:
        return False
    snake = _CAMEL_SPLIT_RE.sub(r"\1_\2", raw).lower()
    normalized = _TOKEN_SPLIT_RE.sub("_", snake).strip("_")
    if not normalized:
        return False
    for phrase in _SENSITIVE_KEY_PHRASES:
        if phrase in normalized:
            return True
    tokens = [tok for tok in normalized.split("_") if tok]
    if any(tok in _SENSITIVE_KEY_TOKENS for tok in tokens):
        return True
    if normalized == "auth":
        return True
    return False


def _redact_string(value: str) -> str:
    """Scrub inline bearer/basic tokens, URL credentials, and secret query params."""
    out = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} {REDACTED_VALUE}", value)
    out = _URL_USERINFO_RE.sub(lambda m: f"{m.group(1)}{REDACTED_VALUE}:{REDACTED_VALUE}@", out)
    out = _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}{REDACTED_VALUE}", out)
    return out


def redact_payload(payload: Any) -> Any:
    """Recursively redact sensitive keys and inline credentials without mutating input."""
    if isinstance(payload, Mapping):
        cleaned: dict[str, Any] = {}
        for key, value in payload.items():
            key_str = str(key)
            if _is_sensitive_key(key_str):
                cleaned[key_str] = REDACTED_VALUE
            else:
                cleaned[key_str] = redact_payload(value)
        return cleaned
    if isinstance(payload, list):
        return [redact_payload(item) for item in payload]
    if isinstance(payload, tuple):
        return tuple(redact_payload(item) for item in payload)
    if isinstance(payload, str):
        return _redact_string(payload)
    return payload


def _normalize_lifecycle_payload(
    *,
    payload_dict: dict[str, Any],
    accepted: bool | None,
    effective: bool | None,
    delivered: bool | None,
    client_confirmed: bool | None,
    lifecycle: LifecycleFlags | Mapping[str, Any] | None,
) -> tuple[dict[str, Any], bool | None, bool | None, bool | None, bool | None]:
    """Attach explicit 6-stage lifecycle flags to payload when provided or derivable."""
    raw_lc: LifecycleFlags | Mapping[str, Any] | None = lifecycle
    if raw_lc is None and isinstance(payload_dict.get("lifecycle"), (LifecycleFlags, Mapping)):
        raw_lc = payload_dict["lifecycle"]

    if isinstance(raw_lc, LifecycleFlags):
        lc_dict = raw_lc.to_dict()
        payload_dict["lifecycle"] = lc_dict
        if accepted is None:
            accepted = lc_dict["request_received"]
        if effective is None:
            effective = lc_dict["action_effective"]
        if delivered is None:
            delivered = lc_dict["receipt_sent"]
        if client_confirmed is None:
            client_confirmed = lc_dict["client_confirmed"]
        return payload_dict, accepted, effective, delivered, client_confirmed

    if isinstance(raw_lc, Mapping):
        lc_flags = LifecycleFlags.from_dict(dict(raw_lc))
        lc_dict = lc_flags.to_dict()
        if accepted is not None:
            lc_dict["request_received"] = bool(accepted)
        else:
            accepted = lc_dict["request_received"]
        if effective is not None:
            lc_dict["action_effective"] = bool(effective)
        else:
            effective = lc_dict["action_effective"]
        if delivered is not None:
            lc_dict["receipt_sent"] = bool(delivered)
        else:
            delivered = lc_dict["receipt_sent"]
        if client_confirmed is not None:
            lc_dict["client_confirmed"] = bool(client_confirmed)
        else:
            client_confirmed = lc_dict["client_confirmed"]
        payload_dict["lifecycle"] = lc_dict
        return payload_dict, accepted, effective, delivered, client_confirmed

    if any(flag is not None for flag in (accepted, effective, delivered, client_confirmed)):
        lc_dict = {
            "request_received": bool(accepted) if accepted is not None else False,
            "action_started": bool(effective) if effective is not None else False,
            "action_effective": bool(effective) if effective is not None else False,
            "action_completed": bool(effective) if effective is not None else False,
            "receipt_sent": bool(delivered) if delivered is not None else False,
            "client_confirmed": bool(client_confirmed) if client_confirmed is not None else False,
        }
        payload_dict["lifecycle"] = lc_dict

    return payload_dict, accepted, effective, delivered, client_confirmed


def _strip_volatile_for_digest(value: Any) -> Any:
    """Remove volatile timestamps and run/session IDs from nested payload dicts."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str in _VOLATILE_DIGEST_PAYLOAD_KEYS:
                continue
            out[key_str] = _strip_volatile_for_digest(item)
        return out
    if isinstance(value, list):
        return [_strip_volatile_for_digest(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_volatile_for_digest(item) for item in value]
    if isinstance(value, float):
        return round(value, 6)
    return value


def compute_events_digest(events: Sequence[ValidationEvent]) -> str:
    """Compute a deterministic SHA-256 digest over semantic event sequence and payload.

    Volatile ``wall_time_s`` and random ``run_id`` / ``session_id`` fields are
    excluded so identical replays produce identical digests.
    """
    canonical_items: list[dict[str, Any]] = []
    for ev in events:
        redacted = redact_payload(ev.payload)
        canonical_items.append(
            {
                "schema_version": int(ev.schema_version),
                "case_id": str(ev.case_id),
                "event_seq": int(ev.event_seq),
                "sim_time_s": round(float(ev.sim_time_s), 6),
                "caller": str(ev.caller),
                "transport": str(ev.transport),
                "event_type": str(ev.event_type),
                "operation": ev.operation,
                "operation_id": ev.operation_id,
                "attempt_id": ev.attempt_id,
                "client_request_id": ev.client_request_id,
                "job_id": ev.job_id,
                "device_id": ev.device_id,
                "carrier_id": ev.carrier_id,
                "accepted": ev.accepted,
                "effective": ev.effective,
                "delivered": ev.delivered,
                "client_confirmed": ev.client_confirmed,
                "fault_id": ev.fault_id,
                "fault_type": ev.fault_type,
                "error_code": ev.error_code,
                "payload": _strip_volatile_for_digest(redacted),
            }
        )
    return canonical_sha256(canonical_items)


def read_events_jsonl(path: Path | str) -> tuple[ValidationEvent, ...]:
    """Read and validate append-only ValidationEvent records from a JSONL file."""
    file_path = Path(path)
    loaded: list[ValidationEvent] = []
    last_seq = 0
    with file_path.open("r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on line {line_no} of {file_path}: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object on line {line_no} of {file_path}")
            event = ValidationEvent.from_dict(parsed)
            if event.event_seq <= last_seq:
                raise ValueError(
                    f"Non-monotonic event_seq {event.event_seq} after {last_seq} on line {line_no} of {file_path}"
                )
            last_seq = event.event_seq
            loaded.append(event)
    return tuple(loaded)


class EventRecorder:
    """Thread-safe, append-only structured event recorder with automatic redaction."""

    def __init__(
        self,
        *,
        run_id: str,
        case_id: str,
        jsonl_path: Path | str | None = None,
        wall_clock: Callable[[], float] | None = None,
    ) -> None:
        self._run_id = str(run_id)
        self._case_id = str(case_id)
        self._wall_clock = wall_clock or time.monotonic
        self._start_wall_s = float(self._wall_clock())
        self._last_wall_s = 0.0
        self._events: list[ValidationEvent] = []
        self._next_seq = 1
        self._lock = threading.RLock()
        self._jsonl_path: Path | None = Path(jsonl_path) if jsonl_path is not None else None
        self._flushed_count = 0
        if self._jsonl_path is not None:
            self._jsonl_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def case_id(self) -> str:
        return self._case_id

    def _sample_wall_time_s(self, explicit_wall_time_s: float | None = None) -> float:
        if explicit_wall_time_s is not None:
            val = float(explicit_wall_time_s)
        else:
            val = max(0.0, float(self._wall_clock()) - self._start_wall_s)
        if val < self._last_wall_s:
            val = self._last_wall_s
        self._last_wall_s = val
        return round(val, 6)

    def _append_line(self, path: Path, event: ValidationEvent) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = canonical_json(event.to_dict()) + "\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)

    def record(
        self,
        *,
        session_id: str,
        sim_time_s: float,
        caller: str,
        transport: TransportKind,
        event_type: str,
        operation: str | None = None,
        operation_id: str | None = None,
        attempt_id: str | None = None,
        client_request_id: str | None = None,
        job_id: str | None = None,
        device_id: str | None = None,
        carrier_id: str | None = None,
        accepted: bool | None = None,
        effective: bool | None = None,
        delivered: bool | None = None,
        client_confirmed: bool | None = None,
        fault_id: str | None = None,
        fault_type: str | None = None,
        error_code: str | None = None,
        payload: Mapping[str, Any] | None = None,
        lifecycle: LifecycleFlags | Mapping[str, Any] | None = None,
        wall_time_s: float | None = None,
    ) -> ValidationEvent:
        """Append one redacted ValidationEvent with strictly monotonic event_seq."""
        with self._lock:
            seq = self._next_seq
            self._next_seq += 1

            raw_payload = dict(payload) if payload is not None else {}
            redacted = redact_payload(raw_payload)
            if not isinstance(redacted, dict):
                redacted = {}

            (
                normalized_payload,
                norm_accepted,
                norm_effective,
                norm_delivered,
                norm_confirmed,
            ) = _normalize_lifecycle_payload(
                payload_dict=redacted,
                accepted=accepted,
                effective=effective,
                delivered=delivered,
                client_confirmed=client_confirmed,
                lifecycle=lifecycle,
            )

            event = ValidationEvent(
                run_id=self._run_id,
                case_id=self._case_id,
                session_id=str(session_id),
                event_seq=seq,
                sim_time_s=float(sim_time_s),
                wall_time_s=self._sample_wall_time_s(wall_time_s),
                caller=str(caller),
                transport=transport,
                event_type=str(event_type),
                operation=str(operation) if operation is not None else None,
                operation_id=str(operation_id) if operation_id is not None else None,
                attempt_id=str(attempt_id) if attempt_id is not None else None,
                client_request_id=str(client_request_id) if client_request_id is not None else None,
                job_id=str(job_id) if job_id is not None else None,
                device_id=str(device_id) if device_id is not None else None,
                carrier_id=str(carrier_id) if carrier_id is not None else None,
                accepted=norm_accepted,
                effective=norm_effective,
                delivered=norm_delivered,
                client_confirmed=norm_confirmed,
                fault_id=str(fault_id) if fault_id is not None else None,
                fault_type=str(fault_type) if fault_type is not None else None,
                error_code=str(error_code) if error_code is not None else None,
                payload=normalized_payload,
            )
            self._events.append(event)

            if self._jsonl_path is not None:
                self._append_line(self._jsonl_path, event)
                self._flushed_count = len(self._events)

            return event

    def events(self) -> tuple[ValidationEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def digest(self) -> str:
        with self._lock:
            return compute_events_digest(self._events)

    def write_jsonl(self, path: Path) -> Path:
        """Write all recorded events to a JSONL file and return the target path."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if (
                self._jsonl_path is not None
                and self._jsonl_path.resolve() == target.resolve()
                and target.exists()
            ):
                if self._flushed_count < len(self._events):
                    with target.open("a", encoding="utf-8") as handle:
                        for ev in self._events[self._flushed_count :]:
                            handle.write(canonical_json(ev.to_dict()) + "\n")
                    self._flushed_count = len(self._events)
                return target

            with target.open("w", encoding="utf-8") as handle:
                for ev in self._events:
                    handle.write(canonical_json(ev.to_dict()) + "\n")
            return target


__all__ = [
    "EventRecorder",
    "REDACTED_VALUE",
    "compute_events_digest",
    "read_events_jsonl",
    "redact_payload",
]
