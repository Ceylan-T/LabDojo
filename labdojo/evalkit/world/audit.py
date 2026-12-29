"""宿主侧复核 Harbor 试次。只解析记录和参数，不重跑模型或执行日志里的 shell。"""

from hashlib import sha256
from pathlib import Path
import re
import shlex

from ..task import canonical, digest, parse
from .harbor import TERMINAL, instruction
from .reference import matches_control
from .server import rejected
from .trial import Trial, render


def paired(trial, control):
    """验明同题、同初态和同预算。不同策略无需选择同一设备或得到同一读数。"""
    keys = ("task_sha256", "runtime", "protocol", "lang", "seed", "backend", "overrides")
    if (trial.identity["mode"] != "harbor" or trial.identity["model"] == "oracle"
            or control.identity["mode"] != "harbor" or control.identity["model"] != "oracle"
            or trial.identity["trial_id"] == control.identity["trial_id"]
            or any(trial.identity[k] != control.identity[k] for k in keys)
            or trial.limits != control.limits):
        raise ValueError("expected distinct paired trials of the same task, runtime, language, seed and budget")
    if not control.grade()["strict_pass"]:
        raise ValueError("fixed reference failed, do not report an agent comparison")
    return {"seed": trial.identity["seed"], "oracle_requests": len(control.journal),
            "oracle_time_us": control.world.time_us, "oracle_sha256": control.record()["sha256"],
            "terminal_errors": sum(row["code"] != 0 for row in trial.journal)}


def _hash(text):
    return sha256(text.encode()).hexdigest()


def _adapter_identity(value):
    """Bind terminal evidence to a caller-provided identity, never to a class loaded from a log."""
    if value is None:
        return TERMINAL, "labdojo-world-terminal", "1.0.0"
    if (type(value) not in (list, tuple) or len(value) != 3
            or not all(type(s) is str and 0 < len(s) <= 256 and s.isprintable()
                       and s == s.strip() for s in value)):
        raise ValueError("expected terminal adapter MODULE:CLASS NAME VERSION")
    path, name, version = value
    module, _, cls = path.partition(":")
    if (not cls.isidentifier() or not all(part.isidentifier() for part in module.split("."))
            or name.casefold() in ("oracle", "reference", "interactive", "nop")):
        raise ValueError("invalid terminal adapter identity")
    return path, name, version


def _terminal(folder, trial, result, model, post_seal, adapter):
    path, name, version = _adapter_identity(adapter)
    cfg = result["config"]["agent"]
    agent = result["agent_info"]
    meta = result["agent_result"]["metadata"]
    # A pinned external adapter hashes the exact UTF-8 output, including CRLF.
    # Legacy terminal receipts used universal newline translation.
    def evidence(filename):
        file = folder / "agent" / filename
        if adapter is None:
            return file.read_text(encoding="utf-8")
        return file.read_bytes().decode("utf-8")

    answer = evidence("answer.txt")
    text = evidence("terminal.jsonl")
    if (not model or model in ("oracle", "reference", "interactive") or trial.identity["model"] != model
            or agent["name"] != name or agent["version"] != version
            or (cfg.get("name"), cfg.get("import_path")) not in ((path, None), (None, path))
            or cfg.get("mcp_servers")
            or cfg["model_name"] not in (model, "openai/" + model)
            or agent["model_info"]["name"] != model or meta["model"] != model
            or meta["completed"] is not True or not answer.strip() or not trial.journal
            or not re.fullmatch("[0-9a-f]{64}", meta["thread_sha"])
            or meta["instruction_sha"] != _hash(instruction(trial.task, trial.identity["lang"]).strip())
            or meta["transcript_sha"] != _hash(text) or meta["answer_sha"] != _hash(answer)):
        raise ValueError("missing or mismatched terminal evidence")
    calls = [parse(line) for line in text.splitlines()]
    ids = [call["id"] for call in calls]
    if (any(type(key) is not str or not key for key in ids) or len(set(ids)) != len(ids)
            or len(ids) != len(trial.journal) + len(post_seal) or len(ids) > 512
            or type(meta["commands"]) is not int or meta["commands"] != len(ids)
            or meta["completed_ids_sha"] != digest(ids)):
        raise ValueError("incomplete terminal events")
    for seq, call in enumerate(calls, 1):
        args = shlex.split(call["command"])
        if not args or args[0] != "labdojo" or args[1:2] == ["--id"]:
            raise ValueError("unexpected terminal command")
        if seq <= len(trial.journal):
            row = trial.journal[seq-1]
            expected, matches = render(row), args[1:] == row["argv"]
        else:
            # 只接受私有服务逐条确认过的封存后拒绝，不能把中途缺失的回执补到末尾。
            expected = rejected()
            matches = digest(args[1:]) == post_seal[seq-1-len(trial.journal)]
        if (type(call["seq"]) is not int or call["seq"] != seq or not matches
                or canonical({k: call[k] for k in expected}) != canonical(expected)):
            raise ValueError(f"terminal command or output mismatch at {seq}")


def verify_harbor(folder, task, agent, model=None, expected=None, *, terminal_adapter=None):
    if agent != "terminal" and terminal_adapter is not None:
        raise ValueError("terminal adapter requires a terminal trial")
    folder = Path(folder)
    if task is None or agent not in ("oracle", "terminal"):
        raise ValueError("expected reviewed task and trial type")
    result = parse((folder / "result.json").read_bytes())
    cfg = parse((folder / "config.json").read_bytes())
    if (result["exception_info"] is not None or result["reward_valid"] is not True
            or result["task_name"] != "labdojo/" + task.info["id"]
            or canonical(cfg) != canonical(result["config"])
            or cfg["environment"]["type"] != "docker" or cfg["verifier"]["disable"]
            or cfg.get("extra_instructions") or cfg.get("extra_instruction_paths") or cfg.get("install_only")
            or any(not result[k]["started_at"] or not result[k]["finished_at"]
                   for k in ("environment_setup", "agent_setup", "agent_execution", "verifier"))):
        raise ValueError("incomplete Harbor execution")
    folder_v = folder / "verifier"
    record = parse((folder_v / "record.json").read_bytes())
    trial = Trial.replay(record, task=task, expected=expected)
    if trial.identity["mode"] != "harbor" or trial.status == "open":
        raise ValueError("not a sealed Harbor trial")
    delivery = parse((folder_v / "delivery.json").read_bytes())
    post_seal = delivery["post_seal"]
    if (delivery["record_sha256"] != record["sha256"] or type(post_seal) is not list
            or (post_seal and (agent != "terminal" or trial.status == "unfinished"))):
        raise ValueError("unexpected terminal delivery evidence")
    report = trial.grade()
    reward = {"strict_pass": int(report["strict_pass"]), "score": report["score"]}
    for source in (parse((folder_v / "reward.json").read_bytes()), result["verifier_result"]["rewards"]):
        # Harbor 可能把数值 1.0 读回整数 1。
        if source != reward or any(type(value) not in (int, float) for value in source.values()):
            raise ValueError("Harbor reward does not match replay")
    if agent == "terminal":
        _terminal(folder, trial, result, model, post_seal, terminal_adapter)
    elif (model is not None or trial.identity["model"] != "oracle" or cfg["agent"]["name"] != "oracle"
          or cfg["agent"].get("import_path") is not None
          or result["agent_info"]["name"] != "oracle" or not (folder / "agent/oracle.txt").is_file()):
        raise ValueError("not a Harbor oracle control")
    elif not matches_control(trial):
        raise ValueError("incomplete fixed reference")
    return trial
