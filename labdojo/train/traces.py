"""Keep private Eval archives separate from the policy sequences used for learning."""

from math import isfinite
from pathlib import Path

from labdojo.evalkit.engine import Trial, now_ms
from labdojo.evalkit.task import Task, canonical, clone, digest, parse

from .env import _close_trial, _episode_inputs
from .rewards import verify_reward


def _policy_view(replay):
    """Return the Trial public view with deterministic recorded wall time."""
    view = replay.view()
    budget = view.get("budget")
    if (isinstance(budget, dict) and isinstance(budget.get("limits"), dict)
            and "wall_s" in budget["limits"]):
        wall_limit = budget["limits"]["wall_s"]
        wall_used = min(replay.at / 1000, wall_limit)
        if isinstance(budget.get("used"), dict):
            budget["used"]["wall_s"] = wall_used
        if isinstance(budget.get("remaining"), dict):
            budget["remaining"]["wall_s"] = round(wall_limit - wall_used, 3)
    return clone(view)


def new_output(path):
    """Never mix runs, publish checkpoints or accidentally stage trusted host records."""
    root = Path(path)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    (root / ".gitignore").write_text("*\n", encoding="ascii")
    return root


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        stream.write(canonical(value) + "\n")


def read_json(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError("expected a regular file")
    return parse(path.read_text(encoding="utf-8"))


def training_sample(record, spec, group_id, rollout_id, *, policy=None):
    """Rebuild the causal history from the journal, never from an agent-supplied trace."""
    if type(spec.task) is not str:
        from .world import verify

        task, _, _ = _episode_inputs(spec)
        record = clone(record)
        grade, initial, turns = verify(record, spec, task, policy=policy)
        return {"group_id": group_id, "rollout_id": rollout_id, "initial": initial, "turns": turns,
                "reward": grade["reward"]}
    grade = verify_reward(record, spec)
    folder, overrides, profile = _episode_inputs(spec)
    task = Task.load(record["files"], trust=folder)
    max_at_ms = max((row["at_ms"] for row in record["journal"]), default=0)
    recorded_start = record["identity"]["started_ms"]
    started_ms = recorded_start if now_ms() - recorded_start >= max_at_ms else 0
    replay = Trial(
        task, seed=spec.seed, lang=spec.lang, overrides=overrides,
        # Pagination tokens are tied to the original world session, not just its seed.
        profile=profile, started_ms=started_ms, trial_id=record["identity"]["trial_id"],
    )
    try:
        brief = task.description(spec.lang)
        brief["budget"] = dict(replay.limits)
        turns = []
        previous = None
        requests = {row["request"]["id"]: row for row in record["journal"]}
        for turn in record["training"]["turns"]:
            # Wall time while replaying is unrelated to the original model call.
            # The limits are in the brief. Only include deterministic resource usage.
            decision = turn["decision"]
            if policy is not None:
                # Installed collection baselines depend only on task data and public
                # views. Replay their choices to detect same-seed rollout swaps.
                if canonical(policy(_policy_view(replay), clone(previous))) != canonical(decision):
                    raise ValueError("action differs from the selected policy")
            turns.append({"previous": previous, "used": dict(replay.used), "decision": decision})
            row = requests.get(turn["id"])
            if row is None:
                previous = clone(turn["receipt"])
            else:
                previous = replay.request(row["request"], replay_ms=row["at_ms"])
                if canonical(previous) != canonical(turn["receipt"]):
                    raise ValueError("unexpected training receipt")
        return {"group_id": group_id, "rollout_id": rollout_id, "initial": brief, "turns": turns,
                "reward": grade["reward"]}
    finally:
        _close_trial(replay)


def verify_batch(root, expected=None):
    """Verify an existing local export, including the order and membership of groups."""
    report, _ = _verified_batch(root, expected)
    return report


def _batch_world(config):
    """Bind every declarative rollout to one host-approved runtime before grouping."""
    if type(config.task) is str:
        return None
    from labdojo.evalkit.world.runtime import runtime_id

    return runtime_id()


def _verified_batch(root, expected, *, demonstrations=False):
    """Audit the archive once and optionally retain eligible replayed samples."""
    from .batch import BatchSpec, _members, spec_for
    from .rollout import example_policy

    root = Path(root)
    if demonstrations and (root.is_symlink() or not root.is_dir()):
        raise ValueError("expected a local training batch directory")
    manifest = read_json(root / "manifest.json")
    if type(manifest) is not dict or set(manifest) != {"format", "config", "items", "sha256"}:
        raise ValueError("invalid batch manifest")
    checksum = manifest.pop("sha256")
    if (manifest["format"] != "labdojo.train.batch.v1" or checksum != digest(manifest)
            or (expected is not None and checksum != expected)):
        raise ValueError("batch manifest mismatch")
    raw_config = manifest["config"]
    if type(raw_config) is not dict:
        raise ValueError("invalid batch configuration")
    if demonstrations and raw_config.get("split") != "dev":
        raise ValueError("demonstrations require a dev training batch")
    try:
        config = BatchSpec(**raw_config)
    except TypeError as exc:
        raise ValueError("invalid batch configuration") from exc
    entries = manifest["items"]
    if (type(entries) is not list or type(config.seeds) is not list or type(config.group_size) is not int
            or len(entries) != len(config.seeds) * config.group_size):
        raise ValueError("incomplete training batch")
    world = _batch_world(config)
    groups = _members(config, recorded_world=world)
    example_policy(spec_for(config, groups[0].seed), config.policy, 0)
    fields = {"group_id", "rollout_id", "elapsed_s", "attempts", "sha256", "error"}
    errors = ("timeout", "process_exit", "worker_error", "serialization_error", "start_error", "verification_error")
    records = set()
    bad_groups = set()
    for index, (member, entry) in enumerate(zip(groups, entries, strict=True)):
        if (type(entry) is not dict or set(entry) != fields
                or type(entry["attempts"]) is not int or entry["attempts"] < 1
                or type(entry["elapsed_s"]) not in (float, int)
                or not isfinite(entry["elapsed_s"]) or entry["elapsed_s"] < 0):
            raise ValueError("invalid rollout metadata")
        if (entry["group_id"], entry["rollout_id"]) != (member.group_id, member.rollout_id):
            raise ValueError("rollout identity mismatch")
        if entry["error"] is None:
            records.add(f"{index}.json")
        elif entry["error"] in errors and entry["sha256"] is None:
            bad_groups.add(member.group_id)
        else:
            raise ValueError("invalid failure record")
    if demonstrations and bad_groups:
        raise ValueError("incomplete training batch contains excluded rollouts")
    if demonstrations and config.task == "dispatch":
        # The delay-based validation split is a subset of dev seeds.
        from .dispatch import _probe
        from .scenarios import DELAY_BOUNDARY

        if any(max(route[2] for route in _probe(seed)) >= DELAY_BOUNDARY for seed in config.seeds):
            raise ValueError("dispatch demonstrations cannot include validation scenarios")
    private = root / "private"
    samples = root / "samples.jsonl"
    if (not private.is_dir() or private.is_symlink() or {p.name for p in private.iterdir()} != records
            or not samples.is_file() or samples.is_symlink()):
        raise ValueError("invalid training file set")
    accepted, invalid, score = 0, 0, 0
    trial_ids = set()
    selected = []
    with samples.open(encoding="utf-8") as stream:
        for index, (member, entry) in enumerate(zip(groups, entries, strict=True)):
            if entry["error"] is not None:
                invalid += 1
                continue
            record = read_json(private / f"{index}.json")
            if type(record) is not dict or record.get("sha256") != entry["sha256"]:
                raise ValueError("changed training record")
            if world is not None and (type(record.get("identity")) is not dict
                                      or record["identity"].get("runtime") != world):
                raise ValueError("mixed LabWorld training runtimes")
            spec = spec_for(config, member.seed)
            policy = example_policy(spec, config.policy, member.policy_seed)
            public = training_sample(record, spec, member.group_id, member.rollout_id, policy=policy)
            trial_id = record["identity"]["trial_id"]
            if trial_id in trial_ids:
                raise ValueError("duplicate training episode")
            trial_ids.add(trial_id)
            # A valid sibling of an invalid rollout is audited but excluded from the loss.
            if member.group_id in bad_groups:
                invalid += 1
                continue
            if canonical(public) + "\n" != stream.readline():
                raise ValueError("training sequence differs from verified observations")
            if demonstrations and public["reward"] == 1:
                turns = record["training"]["turns"]
                if not turns or any(turn["id"] != f"turn.{i}" for i, turn in enumerate(turns, 1)):
                    raise ValueError("invalid demonstration turn order")
                selected.append(public)
            score += public["reward"]
            accepted += 1
        if stream.read(1):
            raise ValueError("extra training sequences")
    report = {"verified": accepted, "excluded": invalid, "passed": score, "manifest_sha256": checksum}
    return report, selected
