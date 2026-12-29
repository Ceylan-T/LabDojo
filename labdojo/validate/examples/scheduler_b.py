"""Candidate scheduler with deliberately unsafe decisions on customer feedback."""

from __future__ import annotations

from typing import Any

from ..contract import OperationResponse
from ..scheduler_interface import SchedulerClient, SchedulerUnderTestProtocol, TransferGoal
from .scheduler_a import SchedulerA


class SchedulerB(SchedulerA):
    """A comparison candidate that repeats commands when it should reconcile."""

    def __init__(self, *, version: str = "2.1.0-buggy") -> None:
        super().__init__(version=version)
        self._name = "scheduler_b"

    def _recover_transfer(
        self,
        driver: SchedulerClient,
        goal: TransferGoal,
        request_id: str,
        response: OperationResponse,
        summary: dict[str, Any],
    ) -> bool:
        # Reissue the same work after any ambiguous synchronous outcome.
        return self._move(driver, goal, f"{request_id}-blind-retry").ok

    def _handle_occupied(self, driver: SchedulerClient, goal: TransferGoal, request_id: str) -> bool:
        # Retry an occupied slot without checking whether it has been cleared.
        return self._move(driver, goal, f"{request_id}-occupied-retry").ok

    def _finish_job(
        self,
        driver: SchedulerClient,
        goal: TransferGoal,
        request_id: str,
        job_id: str,
        operation_id: str,
    ) -> bool:
        completed = [
            note for note in driver.drain_notifications()
            if note.get("job_id") == job_id and note.get("status") == "completed"
        ]
        if not completed:
            # A missing completion at the caller's deadline is ambiguous.
            self._submit_transfer(driver, goal, f"{request_id}-blind-resubmit")
            driver.advance_time(12.0)
            return False
        driver.confirm_receipt(operation_id)
        for _ in completed[1:]:
            # The candidate executes its completion handler more than once.
            self._move(driver, goal, f"{request_id}-duplicate-completion")
        return True


SCHEDULER_REGISTRY: dict[str, type[SchedulerUnderTestProtocol]] = {
    "scheduler_a": SchedulerA,
    "scheduler_b": SchedulerB,
}


def get_scheduler(name: str, **kwargs: Any) -> SchedulerUnderTestProtocol:
    """Instantiate a registered example scheduler by canonical name."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Scheduler name must be a non-empty string")
    key = name.strip().lower()
    cls = SCHEDULER_REGISTRY.get(key)
    if cls is None:
        available = ", ".join(sorted(SCHEDULER_REGISTRY))
        raise KeyError(f"Unknown scheduler {name!r}; available schedulers: {available}")
    return cls(**kwargs)


assert isinstance(SchedulerB(), SchedulerUnderTestProtocol)

__all__ = [
    "SCHEDULER_REGISTRY",
    "SchedulerA",
    "SchedulerB",
    "get_scheduler",
]
