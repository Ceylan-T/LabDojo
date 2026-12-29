"""声明式 LabWorld 训练必须沿用原生试次、公开回执和封存记录。"""

from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from labdojo.evalkit.task import canonical, clone, digest, parse
from labdojo.evalkit.world.spec import Task, init
from labdojo.evalkit.world.trial import Trial
from labdojo.train import EpisodeSpec, TrainEnv, verify_reward
from labdojo.train.batch import BatchSpec, members
from labdojo.train.rollout import example_policy
from labdojo.train.traces import read_json, training_sample, verify_batch


def _resign(record):
    record["sha256"] = digest({k: v for k, v in record.items() if k != "sha256"})
    return record


def _change(task, old, new):
    text = task.files["task.toml"]
    if old not in text:
        raise AssertionError(old)
    return Task.load({**task.files, "task.toml": text.replace(old, new)})


class WorldTrainingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "beads"
        init(self.folder, layout="dual-reader-v1")
        self.task = Task.read(self.folder)
        self.spec = EpisodeSpec(self.task, 11, lang="zh", max_turns=4)
        self.env = TrainEnv()
        self.addCleanup(self.env.close)

    def test_worker_timeout_does_not_change_the_task_budget(self):
        from labdojo.train import cli

        original = self.task.files.copy()
        for extra, seconds in (([], 300), (["--timeout-s", "4.5"], 4.5), (["--timeout-s", "0"], 0)):
            args = cli._parser().parse_args(["collect", "--world-task", str(self.folder),
                                             "--out", str(self.root / "batch"), *extra])
            with patch("labdojo.train.batch.collect") as collect:
                cli._run(args)
            self.assertEqual(collect.call_args.kwargs["timeout_s"], seconds)
            self.assertEqual(collect.call_args.args[0].manifest_config()["task"]["files"], original)
        default = cli._parser().parse_args(["collect", "--out", str(self.root / "batch")])
        with patch("labdojo.train.batch.collect") as collect:
            cli._run(default)
        self.assertEqual(collect.call_args.kwargs["timeout_s"], 30)

    def test_only_validated_bytes_and_declared_budget(self):
        config = BatchSpec(self.task, [11], group_size=2)
        group = members(config)[0].group_id
        changed = Task.load({**self.task.files, "instruction.md": self.task.files["instruction.md"] + "\n"})
        for other in (replace(config, task=changed), replace(config, max_turns=4), replace(config, lang="zh")):
            self.assertNotEqual(members(other)[0].group_id, group)
        for invalid in (replace(self.spec, task=str(self.folder)), replace(self.spec, task=self.folder),
                        replace(self.spec, seed=10000), replace(self.spec, limits={"time_s": 500}),
                        replace(self.spec, profile={}), replace(self.spec, max_turns=True)):
            with self.assertRaises(ValueError):
                self.env.reset(invalid)
        with self.assertRaisesRegex(ValueError, "dispatch"):
            example_policy(self.spec, "fixed", 0)
        bad = {**self.task.files, "task.py": 'raise AssertionError("unexpected Python execution")'}
        (self.folder / "task.py").write_text(bad["task.py"])
        out = self.root / "invalid"
        proc = self._collect(self.folder, out)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("task.py", proc.stderr)
        self.assertFalse(out.exists())
        partial = {k: v for k, v in self.task.files.items() if k != "instruction.md"}
        layout = self.task.files["task.toml"].replace("dual-reader-v1", "../../alternate")
        with patch.object(Task, "read", side_effect=AssertionError("opened an archive path")):
            for files in (bad, partial, {**self.task.files, "task.toml": layout}, str(self.folder)):
                with self.assertRaises(ValueError):
                    BatchSpec({"files": files, "task_sha256": digest(files)}, [11])

    def test_optional_prompt_is_shared_by_eval_and_train_without_changing_digests(self):
        files = {k: v for k, v in self.task.files.items() if k != "instruction.zh.md"}
        (self.folder / "instruction.zh.md").unlink()
        task = Task.read(self.folder)
        self.assertEqual(task.files, files)
        self.assertNotEqual(digest(task.files), digest(self.task.files))
        descriptor = BatchSpec(task, [11], group_size=2).manifest_config()
        self.assertEqual(descriptor["task"], {"files": files, "task_sha256": digest(files)})
        restored = BatchSpec(**descriptor)
        self.assertEqual(restored.task.files, files)
        self.assertEqual(self.env.reset(EpisodeSpec(restored.task, 11, lang="en"))["instructions"],
                         task.brief("en"))
        with self.assertRaisesRegex(ValueError, "digest"):
            BatchSpec({"files": files, "task_sha256": digest(self.task.files)}, [11])
        with self.assertRaises(ValueError):
            Task.load({**files, "instruction.zh.md": ""})

    def test_rejections_retries_submission_and_replay(self):
        initial = self.env.reset(self.spec)
        malformed = {"argv": ["time"], "extra": True}
        first = self.env.step(malformed)
        self.assertEqual(first.receipt["error"], "invalid_decision")
        self.assertEqual(self.env.step(malformed, request_id="turn.1"), first)
        self.assertEqual(first.view["budget"]["remaining"]["requests"], 60)
        second = self.env.step({"argv": ["--dry-run", "time"]})
        self.assertEqual(second.receipt["error"]["error_id"], "CommandNotAvailable")
        self.assertEqual(second.view["budget"]["remaining"]["requests"], 59)
        third = self.env.step({"argv": ["time"]})
        self.assertTrue(third.receipt["ok"])
        with self.assertRaisesRegex(ValueError, "different payload"):
            self.env.step({"argv": ["help"]}, request_id="turn.3")
        submit = {"argv": ["submit", "--answer", "{}"]}
        final = self.env.step(submit)
        self.assertTrue(final.terminated)
        self.assertFalse(final.truncated)
        self.assertEqual(self.env.step(submit, request_id="turn.4"), final)
        with self.assertRaisesRegex(ValueError, "sealed"):
            self.env.step(None)
        record = self.env.finish()
        self.assertEqual(record, self.env.finish())
        self.assertEqual([r["id"] for r in record["journal"]], ["turn.2", "turn.3", "turn.4"])
        sample = training_sample(record, self.spec, "g", "r")
        self.assertEqual(sample["initial"], initial)
        self.assertEqual(sample["reward"], 0)
        self.assertEqual([t["used"]["requests"] for t in sample["turns"]], [0, 0, 1, 2])
        self.assertEqual([t["previous"] for t in sample["turns"]],
                         [None, first.receipt, second.receipt, third.receipt])
        with self.assertRaisesRegex(ValueError, "turn limit"):
            verify_reward(record, replace(self.spec, max_turns=3))
        with self.assertRaisesRegex(ValueError, "specification"):
            verify_reward(record, replace(self.spec, seed=12))
        for mutate in (lambda t: t[0]["receipt"].update(ok=True),
                       lambda t: t[2].update(id=t[0]["id"]),
                       lambda t: t[2].update(decision={"argv": ["help"]}),
                       lambda t: t[-1].update(at_ms=True),
                       lambda t: t.pop(),
                       lambda t: t.append(t.pop(0))):
            bad = clone(record)
            mutate(bad["training"]["turns"])
            with self.assertRaises(ValueError):
                verify_reward(_resign(bad), self.spec)

    def test_sealing_limits_and_invalid_timeout(self):
        spec = replace(self.spec, max_turns=2)
        self.env.reset(spec)
        for bad in ({"argv": [1]}, {"argv": "time"}):
            step = self.env.step(bad)
        self.assertTrue(step.truncated)
        record = self.env.finish()
        self.assertEqual(record["journal"], [])
        self.assertEqual(verify_reward(record, spec)["status"], "unfinished")
        limited = replace(spec, task=_change(self.task, "requests = 60", "requests = 1"))
        self.env.reset(limited)
        self.assertTrue(self.env.step({"argv": ["help"]}).truncated)
        self.assertEqual(verify_reward(self.env.finish(), limited)["status"], "request_limit")
        with patch("labdojo.evalkit.world.trial.now_ms", return_value=1000) as clock:
            self.env.reset(spec)
            clock.return_value = 901_000
            self.assertTrue(self.env.step(None).truncated)
            self.assertEqual(verify_reward(self.env.finish(), spec)["status"], "timeout")

    def _collect(self, folder, out):
        return subprocess.run([sys.executable, "-B", "-m", "labdojo", "train", "collect",
                               "--world-task", str(folder), "--seeds", "11", "--group-size", "2",
                               "--workers", "1", "--timeout-s", "120", "--out", str(out)],
                              capture_output=True, text=True)

    def test_full_lab_cli_collect_and_offline_verify(self):
        full, out = self.root / "full", self.root / "batch"
        init(full, layout="full-v1", goal="screen")
        task = Task.read(full)
        proc = self._collect(full, out)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = parse(proc.stdout)
        self.assertEqual((result["verified"], result["passed"], result["excluded"]), (2, 2, 0))
        full.rename(self.root / "moved")
        with patch.object(Task, "read", side_effect=AssertionError("opened an archive path")):
            self.assertEqual(verify_batch(out, result["manifest_sha256"])["passed"], 2)
        manifest = read_json(out / "manifest.json")
        self.assertEqual(manifest["config"]["task"], {"files": task.files, "task_sha256": digest(task.files)})
        record = read_json(out / "private/0.json")
        sample = parse((out / "samples.jsonl").read_text().splitlines()[0])
        self.assertEqual(sample["initial"]["world"]["layout"], "full-v1")
        self.assertEqual(sample["turns"][-1]["decision"]["argv"][:2], ["submit", "--answer"])
        self.assertIn("measurements", sample["turns"][-1]["previous"]["result"])
        for private in ("seed", "trial_id", "native_jsonl", "files", "journal", "report", "hidden"):
            self.assertNotIn(f'"{private}":', canonical(sample))
        self.assertNotIn(record["identity"]["trial_id"], canonical(sample))
        native = clone(record)
        del native["training"]
        self.assertTrue(Trial.replay(_resign(native), task=task).grade()["strict_pass"])
        record["native_jsonl"] = "{}\n"
        with self.assertRaisesRegex(ValueError, "native transcript"):
            verify_reward(_resign(record), EpisodeSpec(task, 11))
        manifest["config"]["task"] = str(self.root / "moved")
        (out / "manifest.json").write_text(canonical(_resign(manifest)))
        with patch.object(Task, "read", side_effect=AssertionError("opened an archive path")):
            with self.assertRaisesRegex(ValueError, "built-in task"):
                verify_batch(out)


if __name__ == "__main__":
    unittest.main()
