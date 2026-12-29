"""In-process training episodes backed by the Eval trial protocol."""

from dataclasses import dataclass
from pathlib import Path
import re
from typing import TYPE_CHECKING

from labdojo.evalkit import driver, task as eval_task
from labdojo.evalkit.engine import Trial
from labdojo.evalkit.task import Task, canonical, clone, digest, read_files
from labdojo.simulator import theta

if TYPE_CHECKING:
    from labdojo.evalkit.world.spec import Task as WorldTask


def _close_trial(trial):
    if trial is None:
        return
    close = getattr(trial, "close", None)
    if callable(close):
        close()
    else:
        trial.finish()


@dataclass(frozen=True)
class EpisodeSpec:
    task: "str | WorldTask"
    seed: int
    lang: str = "en"
    limits: dict | None = None
    profile: dict | None = None
    max_turns: int = 32


@dataclass(frozen=True)
class StepResult:
    view: dict
    receipt: dict
    terminated: bool
    truncated: bool


def _episode_inputs(spec):
    """Resolve trusted local inputs shared by episode setup and host verification."""
    if not isinstance(spec, EpisodeSpec):
        raise ValueError("expected an EpisodeSpec")
    if type(spec.seed) is not int or theta.split_of(spec.seed) not in ("dev", "public"):
        raise ValueError("training requires a dev or public seed")
    if spec.lang not in ("en", "zh"):
        raise ValueError("unsupported language")
    if type(spec.max_turns) is not int or spec.max_turns < 1:
        raise ValueError("max_turns must be a positive integer")
    if type(spec.task) is not str:
        from .world import validated_task

        if spec.profile is not None or spec.limits is not None:
            raise ValueError("LabWorld uses only the budget and devices in the task package")
        return validated_task(spec.task), {}, None
    overrides = {} if spec.limits is None else clone(spec.limits)
    if type(overrides) is not dict or "model_calls" in overrides:
        raise ValueError("limits must be a budget object without model_calls")
    if spec.task == "dispatch":
        folder = Path(__file__).resolve().parent / "tasks" / "dispatch"
    elif spec.task in eval_task.EXAMPLES:
        folder = eval_task.ROOT / "examples" / spec.task
    else:
        raise ValueError("training requires a built-in task")
    if not folder.is_dir() or folder.resolve() != folder:
        raise ValueError(f"built-in task directory unavailable: {spec.task}")
    profile = None
    if spec.profile is not None:
        from labdojo.calibration.reader_profile import ReaderProfile

        profile = ReaderProfile.parse(clone(spec.profile)).as_dict()
    return folder, overrides, profile


def _decision_request(decision, key):
    try:
        req = driver.request(decision, key)
    except ValueError:
        return None
    if req["op"] == "stage":
        name = req["name"]
        return req if isinstance(name, str) and 1 <= len(name) <= 128 else None
    field = "action" if req["op"] == "act" else "answer"
    return req if isinstance(req[field], dict) else None


def _copy_step(result):
    return StepResult(clone(result.view), clone(result.receipt), result.terminated, result.truncated)


class TrainEnv:
    """Give a trusted host a single episode with a public-only policy interface."""

    def __init__(self):
        self._trial = None
        self._steps = {}
        self._turns = []

    def reset(self, spec):
        folder, overrides, profile = _episode_inputs(spec)
        if isinstance(folder, Path):
            task = Task.load(read_files(folder), trust=folder)
            self.close()
            trial = Trial(task, seed=spec.seed, lang=spec.lang, overrides=overrides, profile=profile)
        else:
            from labdojo.evalkit.world.trial import Trial as WorldTrial

            self.close()
            trial = WorldTrial(folder, seed=spec.seed, lang=spec.lang)
        self._world = not isinstance(folder, Path)
        try:
            view = trial.view()
        except BaseException:
            _close_trial(trial)
            raise
        self._trial = trial
        self._max_turns = spec.max_turns
        self._steps = {}
        self._turns = []
        self._next_turn_id = 1
        return view

    def _active_trial(self):
        if self._trial is None:
            raise ValueError("reset the environment before use")
        return self._trial

    def _new_id(self, *, skip=None):
        while True:
            key = f"turn.{self._next_turn_id}"
            self._next_turn_id += 1
            if key != skip and key not in self._steps:
                return key

    def step(self, decision, *, request_id=None):
        trial = self._active_trial()
        if self._world:
            from .world import REQUEST_ID, command

            pattern = REQUEST_ID
        else:
            pattern = r"[a-zA-Z0-9_.-]{1,128}"
        if request_id is not None and (
            not isinstance(request_id, str) or not re.fullmatch(pattern, request_id)
        ):
            raise ValueError("invalid request id")
        decision = clone(decision)
        decision_key = canonical(decision)
        if request_id in self._steps:
            previous, snapshot = self._steps[request_id]
            if decision_key != previous:
                raise ValueError("request id already used for a different payload")
            return _copy_step(snapshot)
        if trial.status != "open":
            raise ValueError("episode already sealed")

        key = self._new_id() if request_id is None else request_id
        if self._world:
            receipt, at_ms = command(trial, decision, key)
        else:
            req = _decision_request(decision, key)
            at_ms = trial.elapsed()
            if at_ms >= trial.limits["wall_s"] * 1000:
                receipt = trial.request({"op": "finish", "id": key})
            elif req is None:
                receipt = {"ok": False, "error": "invalid_decision", "id": key, "status": trial.status}
            else:
                receipt = trial.request(req)
            if key in trial.seen:
                at_ms = trial.seen[key]["at_ms"]
        # Eval journals admitted requests. Train also needs all rejected decisions.
        self._turns.append({"decision": decision, "receipt": receipt, "id": key, "at_ms": at_ms})
        if trial.status == "open" and len(self._steps) + 1 == self._max_turns:
            self._seal(trial, skip=key)

        result = StepResult(
            trial.view(), receipt, trial.status == "submitted", trial.status not in ("open", "submitted"),
        )
        self._steps[key] = (decision_key, result)
        return _copy_step(result)

    def _seal(self, trial, *, skip=None):
        if self._world:
            trial.finish()
        else:
            trial.request({"op": "finish", "id": self._new_id(skip=skip)})

    def finish(self):
        trial = self._active_trial()
        if trial.status == "open":
            self._seal(trial)
        data = trial.record()
        del data["sha256"]
        data["training"] = {"max_turns": self._max_turns, "turns": self._turns}
        return clone({**data, "sha256": digest(data)})

    def close(self):
        trial = self._trial
        self._trial = None
        self._steps = {}
        self._turns = []
        _close_trial(trial)
