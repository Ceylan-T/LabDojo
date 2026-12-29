"""Export causal messages from strictly replayed development rollouts."""

import re

from labdojo.evalkit.task import canonical, digest

from .traces import _verified_batch, new_output, write_json


def _row(sample):
    messages = [{"role": "user", "content": canonical(sample["initial"])}]
    for index, turn in enumerate(sample["turns"]):
        if index:
            messages.append({"role": "user", "content": canonical({"receipt": turn["previous"]})})
        messages.append({"role": "assistant", "content": canonical(turn["decision"])})
    return {"messages": messages}


def from_batch(source, out, *, expected):
    """Write only messages from complete, strictly passing dev episodes."""
    if type(expected) is not str or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise ValueError("expected an independently saved batch manifest SHA-256")
    report, samples = _verified_batch(source, expected, demonstrations=True)
    if not samples:
        raise ValueError("no strictly passing demonstrations in training batch")
    rows = [_row(sample) for sample in samples]
    manifest = {"format": "labdojo.train.batch-data.v1", "source_manifest_sha256": report["manifest_sha256"],
                "verified": report["verified"], "selected": len(rows), "data_sha256": digest(rows)}
    checksum = digest(manifest)
    root = new_output(out)
    with (root / "samples.jsonl").open("x", encoding="utf-8") as stream:
        for row in rows:
            stream.write(canonical(row) + "\n")
    write_json(root / "manifest.json", {**manifest, "sha256": checksum})
    return {**manifest, "manifest_sha256": checksum}
