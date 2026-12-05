"""Run the unit tests against an installed, compiled Sniffdog instead of the source tree.

    <installed python> release/test_installed.py

The tests are copied to a temporary directory so that only the compiled modules can be imported.
Tests for code that isn't part of the product build (the legacy backend, model training, the release
tooling itself, live clusters, Postgres) are left out; the rest must pass.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NOT_IN_BUILD = [
    "test_release_wheel.py",  # the release tooling, not shipped
    "test_autonomous_sre.py", "test_sandbox_honesty.py", "test_mcp_server.py",  # legacy backend modules
    "test_bloodhound_data.py", "test_bloodhound_flywheel.py", "test_decider.py",  # model training tooling
    "test_postgres_parity.py", "test_live_autoheal.py", "test_live_kubernetes_events.py",  # need services
]


def main() -> int:
    import sniffdog

    where = Path(sniffdog.__file__).parent
    if (where / "cli.py").exists():
        print(f"sniffdog at {where} is a source install, not the compiled build", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        tests = Path(tmp) / "tests"
        shutil.copytree(ROOT / "tests", tests, ignore=shutil.ignore_patterns("__pycache__"))
        cmd = [sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider",
               *[f"--ignore=tests/{name}" for name in NOT_IN_BUILD]]
        return subprocess.run(cmd, cwd=tmp).returncode


if __name__ == "__main__":
    raise SystemExit(main())
