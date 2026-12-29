"""Identity of the installed Research Preview used by both host and simulator."""

from hashlib import sha256
from pathlib import Path

from labdojo.cli.fingerprint import cli_fingerprint_files
from labdojo.paths import ROOT

from ..task import digest


def runtime_files():
    for name in cli_fingerprint_files():
        path = ROOT / name
        if (".." in Path(name).parts or not path.is_relative_to(ROOT)
                or path.resolve() != path or not path.is_file()):
            raise ValueError(f"invalid LabWorld dependency {name}")
        yield name, path.read_bytes()


def runtime_id():
    return digest({name: sha256(data).hexdigest() for name, data in runtime_files()})
