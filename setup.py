"""Stage checkout resources into wheels without maintaining duplicate sources."""

from pathlib import Path
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def run(self):
        super().run()
        root = Path(__file__).resolve().parent
        package = Path(self.build_lib) / "espl_adapter"
        assets = package / "assets"
        assets.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / "assets" / "espl.svg", assets / "espl.svg")
        manifest = (root / "manifest.yaml").read_text(encoding="utf-8")
        checkout_entry = "    path: ./src/espl_adapter/adapter.py"
        if manifest.count(checkout_entry) != 1:
            raise ValueError("Expected exactly one checkout manifest entry point")
        # Installed resources live beside adapter.py, rather than at repo root.
        (package / "manifest.yaml").write_text(
            manifest.replace(checkout_entry, "    path: ./adapter.py"),
            encoding="utf-8",
        )


setup(cmdclass={"build_py": BuildPy})
