"""Native batch demonstrations and rejection of invalid training evidence."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from labdojo.evalkit.task import canonical, digest, parse
from labdojo.train import batch_data, traces
from labdojo.train.batch import BatchSpec, collect
from labdojo.train.pool import IsolatedResult


def _rewrite(path, document):
    body = {key: value for key, value in document.items() if key != "sha256"}
    checksum = digest(body)
    path.write_text(canonical({**body, "sha256": checksum}) + "\n", encoding="utf-8")
    return checksum


def _local(worker, jobs, **kwargs):
    return [IsolatedResult(True, worker(job), None, 1, .01, 11) for job in jobs]


def _rows(root):
    return [parse(line) for line in (root / "samples.jsonl").read_text(encoding="utf-8").splitlines()]


class BatchDataTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.out = self.root / "messages"

    def _collect(self, **kwargs):
        with patch("labdojo.train.batch.run_isolated", _local):
            return collect(BatchSpec("dispatch", group_size=2, **kwargs), self.source)

    def _assert_rejected(self, pin, reason, *, source=None):
        with self.assertRaisesRegex(ValueError, reason):
            batch_data.from_batch(source or self.source, self.out, expected=pin)
        self.assertFalse(self.out.exists())

    def _assert_messages(self, samples, rows):
        self.assertEqual(len(samples), len(rows))
        for source, row in zip(samples, rows, strict=True):
            self.assertEqual(set(row), {"messages"})
            messages = row["messages"]
            self.assertTrue(all(set(message) == {"role", "content"} for message in messages))
            self.assertEqual([message["role"] for message in messages], ["user", "assistant"] * len(source["turns"]))
            payloads = [parse(message["content"]) for message in messages]
            self.assertEqual(payloads[0], source["initial"])
            self.assertEqual(payloads[1::2], [turn["decision"] for turn in source["turns"]])
            self.assertEqual(payloads[2::2], [{"receipt": turn["previous"]} for turn in source["turns"][1:]])
            for field in ("group_id", "rollout_id", "trial_id", "seed", "reward", "journal", "report", "files"):
                self.assertNotIn(f'"{field}":', canonical(payloads))

    def test_native_tasks_export_causal_messages(self):
        for task in ("balance", "queue", "reader", "colorimeter", "labworld-transfer"):
            with self.subTest(task=task):
                source, out = self.root / f"{task}-batch", self.root / task
                config = BatchSpec(task, [11], group_size=2)
                with patch("labdojo.train.batch.run_isolated", _local):
                    report = collect(config, source)
                summary = batch_data.from_batch(source, out, expected=report["manifest_sha256"])
                rows = _rows(out)
                self._assert_messages(_rows(source), rows)
                self.assertEqual((summary["verified"], summary["selected"]), (2, 2))
                self.assertEqual(summary["data_sha256"], digest(rows))
                self.assertEqual(summary["source_manifest_sha256"], report["manifest_sha256"])
                manifest = traces.read_json(out / "manifest.json")
                self.assertEqual(manifest.pop("sha256"), summary["manifest_sha256"])
                self.assertEqual(digest(manifest), summary["manifest_sha256"])
                self.assertEqual({p.name for p in out.iterdir()}, {"samples.jsonl", "manifest.json", ".gitignore"})

    def test_cli_pin_and_passing_only(self):
        report = self._collect(seeds=[0, 11], policy="fixed")
        pin = report["manifest_sha256"]
        command = [sys.executable, "-B", "-m", "labdojo", "data", "from-batch",
                   str(self.source), "--out", str(self.out)]
        missing = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(missing.returncode, 2)
        self.assertIn("--expected", missing.stderr)
        self.assertFalse(self.out.exists())
        rejected = subprocess.run([*command, "--expected", "0" * 64], capture_output=True, text=True)
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("batch manifest mismatch", rejected.stderr)
        self.assertFalse(self.out.exists())
        accepted = subprocess.run([*command, "--expected", pin], capture_output=True, text=True)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        summary = parse(accepted.stdout)
        self.assertEqual((summary["verified"], summary["selected"]), (4, 2))
        original = (self.out / "samples.jsonl").read_bytes()
        self._assert_messages([row for row in _rows(self.source) if row["reward"] == 1], _rows(self.out))
        with self.assertRaises(FileExistsError):
            batch_data.from_batch(self.source, self.out, expected=pin)
        self.assertEqual((self.out / "samples.jsonl").read_bytes(), original)

    def test_uses_rebuilt_samples_without_reading_source_after_verification(self):
        report = self._collect(seeds=[11])
        original = _rows(self.source)
        verify = traces._verified_batch

        def verify_and_change(*args, **kwargs):
            result = verify(*args, **kwargs)
            (self.source / "samples.jsonl").write_text('{"wrong":true}\n', encoding="utf-8")
            (self.source / "private" / "0.json").unlink()
            return result

        with (patch.object(batch_data, "_verified_batch", side_effect=verify_and_change) as verified,
              patch.object(traces, "training_sample", wraps=traces.training_sample) as rebuild):
            batch_data.from_batch(self.source, self.out, expected=report["manifest_sha256"])
        self.assertEqual(verified.call_count, 1)
        self.assertEqual(rebuild.call_count, 2)
        self._assert_messages(original, _rows(self.out))

    def test_rejects_non_dev_and_relabelled_seeds(self):
        report = self._collect(seeds=[1001], split="public")
        self._assert_rejected(report["manifest_sha256"], "require a dev training batch")
        path = self.source / "manifest.json"
        manifest = traces.read_json(path)
        manifest["config"]["split"] = "dev"
        self._assert_rejected(_rewrite(path, manifest), "belongs to split 'public'")
        manifest["config"]["seeds"] = [10000]
        self._assert_rejected(_rewrite(path, manifest), "training requires a dev or public seed")
        manifest["config"].pop("split")
        self._assert_rejected(_rewrite(path, manifest), "require a dev training batch")

    def test_dispatch_dev_batch_with_validation_conditions_is_not_training_data(self):
        # Both are dev seeds. Seed 11 peaks at 24 s, seed 1 at 27 s (held out).
        report = self._collect(seeds=[11, 1])
        pin = report["manifest_sha256"]
        self.assertEqual(traces.verify_batch(self.source, pin)["passed"], 4)
        self._assert_rejected(pin, "validation scenarios")

    def test_rejects_forged_receipts_even_when_all_local_digests_match(self):
        report = self._collect(seeds=[11])
        for invalid in ("", "a" * 63, "A" * 64, None):
            self._assert_rejected(invalid, "independently saved")
        path = self.source / "private" / "0.json"
        record = traces.read_json(path)
        manifest_path = self.source / "manifest.json"
        manifest = traces.read_json(manifest_path)
        rows = _rows(self.source)
        for receipt in (record["journal"][0]["receipt"], record["training"]["turns"][0]["receipt"],
                        rows[0]["turns"][1]["previous"]):
            receipt["event"]["observation"]["routes"]["A"]["wait_s"] += 1
        (self.source / "samples.jsonl").write_text("".join(canonical(row) + "\n" for row in rows), encoding="utf-8")
        manifest["items"][0]["sha256"] = _rewrite(path, record)
        forged_pin = _rewrite(manifest_path, manifest)
        self._assert_rejected(report["manifest_sha256"], "batch manifest mismatch")
        self._assert_rejected(forged_pin, "replayed trial differs")

    def test_rejects_excluded_rollouts_and_no_strict_pass(self):
        report = self._collect(seeds=[0], policy="fixed")
        self.assertEqual(report["passed"], 0)
        self._assert_rejected(report["manifest_sha256"], "no strictly passing")

        def interrupted(worker, jobs, **kwargs):
            partial = _local(worker, jobs)
            partial[0] = IsolatedResult(False, None, "timeout", 1, .01, 11)
            return partial

        incomplete = self.root / "incomplete"
        with patch("labdojo.train.batch.run_isolated", interrupted):
            report = collect(BatchSpec("dispatch", [11, 12], group_size=2), incomplete)
        self.assertEqual((report["passed"], report["excluded"]), (2, 2))
        self._assert_rejected(report["manifest_sha256"], "incomplete training batch", source=incomplete)

    def test_rejects_missing_and_forged_evidence(self):
        report = self._collect(seeds=[11])
        pin = report["manifest_sha256"]
        for relative, reason in (("manifest.json", "regular file"), ("samples.jsonl", "training file set"),
                                 ("private/0.json", "training file set")):
            with self.subTest(relative=relative):
                path = self.source / relative
                saved = self.root / "saved"
                path.rename(saved)
                self._assert_rejected(pin, reason)
                saved.rename(path)
        samples = self.source / "samples.jsonl"
        content = samples.read_bytes()
        rows = _rows(self.source)
        rows[0]["turns"][1]["previous"]["event"]["observation"]["routes"] = {}
        samples.write_text("".join(canonical(row) + "\n" for row in rows), encoding="utf-8")
        self._assert_rejected(pin, "sequence differs from verified observations")
        samples.write_bytes(content + b"{}\n")
        self._assert_rejected(pin, "extra training sequences")
        samples.write_bytes(content)

        path = self.source / "private" / "0.json"
        record = traces.read_json(path)
        record["files"]["task.py"] += "\n# Replacement task source\n"
        manifest_path = self.source / "manifest.json"
        manifest = traces.read_json(manifest_path)
        manifest["items"][0]["sha256"] = _rewrite(path, record)
        forged_pin = _rewrite(manifest_path, manifest)
        self._assert_rejected(forged_pin, "differs from the selected built-in task")

    def test_rejects_symlinked_archives_and_files(self):
        report = self._collect(seeds=[11])
        pin = report["manifest_sha256"]
        alias = self.root / "alias"
        alias.symlink_to(self.source, target_is_directory=True)
        self._assert_rejected(pin, "local training batch directory", source=alias)
        for relative, reason in (("manifest.json", "regular file"), ("samples.jsonl", "training file set"),
                                 ("private/0.json", "regular file")):
            with self.subTest(relative=relative):
                path = self.source / relative
                saved = self.root / "saved"
                path.rename(saved)
                path.symlink_to(saved)
                self._assert_rejected(pin, reason)
                path.unlink()
                saved.rename(path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
