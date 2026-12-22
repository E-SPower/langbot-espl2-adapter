"""Exercise the distribution boundary, including a wheel rebuilt from sdist."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile


def test_sdist_wheel_installs_with_resolvable_resources(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = tmp_path / "source"
    source.mkdir()
    for name in ("pyproject.toml", "setup.py", "MANIFEST.in", "manifest.yaml",
                 "LICENSE", "NOTICE", "README.md"):
        shutil.copy2(root / name, source / name)
    shutil.copytree(root / "src" / "espl_adapter", source / "src" / "espl_adapter",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(root / "assets", source / "assets")
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}

    def run(*args, cwd=tmp_path):
        return subprocess.run([sys.executable, *args], cwd=cwd, env=env,
                              check=True, capture_output=True, text=True)

    # The default build command builds the wheel FROM the sdist. No stale
    # checkout build/ or egg-info can hide missing source-distribution files.
    run("-m", "build", "--no-isolation", cwd=source)
    sdist, = (source / "dist").glob("*.tar.gz")
    with tarfile.open(sdist) as archive:
        names = archive.getnames()
        for resource in ("manifest.yaml", "assets/espl.svg", "setup.py"):
            assert any(name.endswith("/" + resource) for name in names)
    wheel, = (source / "dist").glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        for resource in ("manifest.yaml", "assets/espl.svg"):
            assert "espl_adapter/" + resource in archive.namelist()
    installed = tmp_path / "installed"
    run("-m", "pip", "install", "--no-deps", "--no-index", "--target",
        str(installed), str(wheel))
    # Remove even the disposable source tree before loading the installation.
    shutil.rmtree(source)
    result = run("-I", "-c", r'''
import importlib.util
from importlib.resources import files
from pathlib import Path
import sys
import yaml

target = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(target))
import espl_adapter
assert Path(espl_adapter.__file__).resolve().is_relative_to(target)
resources = files("espl_adapter")
manifest = yaml.safe_load(resources.joinpath("manifest.yaml").read_text())
assert manifest["kind"] == "MessagePlatformAdapter"
assert b"<svg" in resources.joinpath(manifest["metadata"]["icon"]).read_bytes()
execution = manifest["execution"]["python"]
entry = resources.joinpath(execution["path"])
assert entry.is_file()
spec = importlib.util.spec_from_file_location("espl_adapter._wheel_entry", entry)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
cls = getattr(module, execution["attr"])
adapter = cls({"connection_mode": "server", "host": "127.0.0.1", "port": 8080, "key": "k"})
assert manifest["spec"]["supported_events"] == adapter.get_supported_events()
assert sorted(manifest["spec"]["supported_apis"]["required"] + manifest["spec"]["supported_apis"]["optional"]) == sorted(adapter.get_supported_apis())
assert cls.__name__ == espl_adapter.EsplAdapter.__name__
print("installed manifest, icon, entry point and constructor OK")
''', str(installed))
    assert "constructor OK" in result.stdout
