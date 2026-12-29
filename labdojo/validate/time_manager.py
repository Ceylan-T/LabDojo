"""Simulation time vs wall-clock time manager for LabDojo Validate.

Separates deterministic simulation time (``sim_time_s``) from real wall-clock
elapsed time (``wall_time_ms``). Supports two execution modes:

- ``fast_sim``: fast deterministic virtual advancement with zero wall sleep.
- ``scaled_wall``: deterministic virtual advancement paired with a bounded
  real wall-clock delay for latency and timeout realism.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
import math
import threading
import time
from typing import Any, Literal


TimeMode = Literal["fast_sim", "scaled_wall"]
ALL_TIME_MODES: tuple[str, ...] = ("fast_sim", "scaled_wall")

_EPSILON_S = 1e-12


@dataclass(frozen=True)
class TimeSnapshot:
    """Point-in-time snapshot of simulation time and wall-clock metrics."""

    mode: TimeMode
    sim_time_s: float
    wall_time_ms: float
    sim_delta_s: float = 0.0
    wall_delay_applied_ms: float = 0.0
    total_wall_delay_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _validate_non_negative_finite(name: str, value: float) -> float:
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return numeric


class TimeManager:
    """Thread-safe manager distinguishing simulation time from wall-clock time."""

    def __init__(
        self,
        *,
        mode: TimeMode = "fast_sim",
        initial_sim_time_s: float = 0.0,
        wall_scale: float = 0.01,
        max_wall_delay_ms: float = 50.0,
        monotonic_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        if mode not in ALL_TIME_MODES:
            raise ValueError(f"Unsupported time mode {mode!r}; expected one of {ALL_TIME_MODES}")
        self._mode: TimeMode = mode
        self._sim_time_s: float = _validate_non_negative_finite("initial_sim_time_s", initial_sim_time_s)
        self._wall_scale: float = _validate_non_negative_finite("wall_scale", wall_scale)
        self._max_wall_delay_ms: float = _validate_non_negative_finite("max_wall_delay_ms", max_wall_delay_ms)
        self._monotonic = monotonic_fn or time.monotonic
        self._sleep = sleep_fn or time.sleep
        self._start_monotonic_s: float = float(self._monotonic())
        self._total_wall_delay_ms: float = 0.0
        self._lock = threading.RLock()

    @property
    def mode(self) -> TimeMode:
        return self._mode

    @property
    def wall_scale(self) -> float:
        return self._wall_scale

    @property
    def max_wall_delay_ms(self) -> float:
        return self._max_wall_delay_ms

    @property
    def sim_time_s(self) -> float:
        with self._lock:
            return self._sim_time_s

    @property
    def wall_time_ms(self) -> float:
        elapsed_s = max(0.0, float(self._monotonic()) - self._start_monotonic_s)
        return elapsed_s * 1000.0

    @property
    def wall_time_s(self) -> float:
        return self.wall_time_ms / 1000.0

    @property
    def total_wall_delay_ms(self) -> float:
        with self._lock:
            return self._total_wall_delay_ms

    def compute_scaled_wall_delay_ms(self, duration_s: float) -> float:
        """Compute bounded wall-clock delay in milliseconds for a simulation duration."""
        dur = _validate_non_negative_finite("duration_s", duration_s)
        if self._mode != "scaled_wall" or dur == 0.0 or self._wall_scale == 0.0:
            return 0.0
        raw_ms = dur * 1000.0 * self._wall_scale
        return min(raw_ms, self._max_wall_delay_ms)

    def advance(self, duration_s: float, *, apply_wall_delay: bool = True) -> float:
        """Advance simulation time by ``duration_s`` and return the updated ``sim_time_s``."""
        snap = self.advance_with_metrics(duration_s, apply_wall_delay=apply_wall_delay)
        return snap.sim_time_s

    def advance_with_metrics(self, duration_s: float, *, apply_wall_delay: bool = True) -> TimeSnapshot:
        """Advance simulation time and optionally apply bounded scaled wall delay."""
        dur = _validate_non_negative_finite("duration_s", duration_s)
        planned_delay_ms = self.compute_scaled_wall_delay_ms(dur) if apply_wall_delay else 0.0
        if planned_delay_ms > 0.0:
            self._sleep(planned_delay_ms / 1000.0)
        with self._lock:
            self._sim_time_s += dur
            self._total_wall_delay_ms += planned_delay_ms
            return TimeSnapshot(
                mode=self._mode,
                sim_time_s=self._sim_time_s,
                wall_time_ms=self.wall_time_ms,
                sim_delta_s=dur,
                wall_delay_applied_ms=planned_delay_ms,
                total_wall_delay_ms=self._total_wall_delay_ms,
            )

    def apply_delay(self, delay_s: float, *, advance_sim: bool = True) -> TimeSnapshot:
        """Apply a response/transport delay under the configured time mode."""
        dur = _validate_non_negative_finite("delay_s", delay_s)
        planned_delay_ms = self.compute_scaled_wall_delay_ms(dur)
        if planned_delay_ms > 0.0:
            self._sleep(planned_delay_ms / 1000.0)
        with self._lock:
            sim_delta = dur if advance_sim else 0.0
            self._sim_time_s += sim_delta
            self._total_wall_delay_ms += planned_delay_ms
            return TimeSnapshot(
                mode=self._mode,
                sim_time_s=self._sim_time_s,
                wall_time_ms=self.wall_time_ms,
                sim_delta_s=sim_delta,
                wall_delay_applied_ms=planned_delay_ms,
                total_wall_delay_ms=self._total_wall_delay_ms,
            )

    def sync_sim_time(self, sim_time_s: float, *, allow_rewind: bool = False) -> float:
        """Synchronize local simulation clock with an authoritative session clock."""
        target = _validate_non_negative_finite("sim_time_s", sim_time_s)
        with self._lock:
            if target < self._sim_time_s - _EPSILON_S and not allow_rewind:
                return self._sim_time_s
            self._sim_time_s = target
            return self._sim_time_s

    def compute_deadline_sim_time(
        self,
        timeout_s: float | None,
        *,
        from_sim_time_s: float | None = None,
    ) -> float | None:
        """Compute simulation-time deadline from a start time and optional timeout."""
        if timeout_s is None:
            return None
        validated_timeout = _validate_non_negative_finite("timeout_s", timeout_s)
        base_time = (
            self.sim_time_s
            if from_sim_time_s is None
            else _validate_non_negative_finite("from_sim_time_s", from_sim_time_s)
        )
        return base_time + validated_timeout

    def remaining_timeout_s(
        self,
        *,
        started_sim_time_s: float,
        timeout_s: float | None,
        current_sim_time_s: float | None = None,
    ) -> float | None:
        """Return remaining client timeout in simulation seconds, or None if unbounded."""
        if timeout_s is None:
            return None
        start = _validate_non_negative_finite("started_sim_time_s", started_sim_time_s)
        limit = _validate_non_negative_finite("timeout_s", timeout_s)
        now_sim = (
            self.sim_time_s
            if current_sim_time_s is None
            else _validate_non_negative_finite("current_sim_time_s", current_sim_time_s)
        )
        return max(0.0, (start + limit) - now_sim)

    def is_client_timed_out(
        self,
        *,
        started_sim_time_s: float,
        timeout_s: float | None,
        current_sim_time_s: float | None = None,
        started_wall_time_ms: float | None = None,
        wall_timeout_ms: float | None = None,
    ) -> bool:
        """Determine whether a client request/wait has timed out.

        Checks simulation-time timeout first (deterministic across both modes)
        and optionally checks a wall-clock timeout bound when explicitly supplied.
        """
        if timeout_s is not None:
            start = _validate_non_negative_finite("started_sim_time_s", started_sim_time_s)
            limit = _validate_non_negative_finite("timeout_s", timeout_s)
            now_sim = (
                self.sim_time_s
                if current_sim_time_s is None
                else _validate_non_negative_finite("current_sim_time_s", current_sim_time_s)
            )
            if (now_sim - start) >= (limit - _EPSILON_S):
                return True

        if started_wall_time_ms is not None and wall_timeout_ms is not None:
            start_wall = _validate_non_negative_finite("started_wall_time_ms", started_wall_time_ms)
            limit_wall = _validate_non_negative_finite("wall_timeout_ms", wall_timeout_ms)
            if (self.wall_time_ms - start_wall) >= (limit_wall - _EPSILON_S):
                return True

        return False

    def snapshot(self) -> TimeSnapshot:
        """Return current simulation and wall-clock snapshot."""
        with self._lock:
            return TimeSnapshot(
                mode=self._mode,
                sim_time_s=self._sim_time_s,
                wall_time_ms=self.wall_time_ms,
                sim_delta_s=0.0,
                wall_delay_applied_ms=0.0,
                total_wall_delay_ms=self._total_wall_delay_ms,
            )

    def to_dict(self) -> dict[str, Any]:
        snap = self.snapshot()
        return {
            "mode": snap.mode,
            "sim_time_s": snap.sim_time_s,
            "wall_time_ms": snap.wall_time_ms,
            "wall_scale": self._wall_scale,
            "max_wall_delay_ms": self._max_wall_delay_ms,
            "total_wall_delay_ms": snap.total_wall_delay_ms,
        }


__all__ = [
    "ALL_TIME_MODES",
    "TimeManager",
    "TimeMode",
    "TimeSnapshot",
]
