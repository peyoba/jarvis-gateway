"""The launcher must not shadow the package in an editable installation."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("source_already_listed", [False, True])
def test_app_entrypoint_prioritizes_source_package(source_already_listed):
    source = str(ROOT / "src")
    app = str(ROOT / "app")
    entry = str(ROOT / "app" / "jarvis_gateway.py")
    code = f"""
import runpy, sys
source, app = {source!r}, {app!r}
sys.path[:] = [path for path in sys.path if path != source]
sys.path.insert(0, app)
if {source_already_listed!r}:
    sys.path.append(source)
runpy.run_path({entry!r}, run_name='entrypoint_import_test')
import jarvis_gateway
assert sys.path[0] == source
assert jarvis_gateway.__file__.startswith(source)
"""
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                            text=True, timeout=20)
    assert result.returncode == 0, result.stderr
