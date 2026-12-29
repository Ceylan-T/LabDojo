"""Build from the explicit Research Preview inventory in pyproject.toml."""

from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def find_package_modules(self, package, package_dir):
        # A local checkout can also contain unpublished Python modules.
        # Ship source modules via the same exact list as other package files.
        return []

    def find_data_files(self, package, src_dir):
        # Setuptools adds implicit patterns for typing files in some versions.
        allowed = set(self.package_data[package])
        return [
            name for name in super().find_data_files(package, src_dir)
            if Path(name).relative_to(src_dir).as_posix() in allowed
        ]


setup(cmdclass={"build_py": BuildPy})
