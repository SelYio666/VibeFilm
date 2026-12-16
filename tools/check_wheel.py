"""Install a built wheel and run the recovery suite outside the source tree."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUITES = (
    "commit_boundary",
    "fault_recovery",
    "handoff_recovery",
    "owner_guard",
    "publish_consistency",
    "rc2_adversarial",
)


def main():
    (wheel,) = (ROOT / "dist").glob("*.whl")
    with tempfile.TemporaryDirectory(prefix="vf-wheel-") as folder:
        dest = Path(folder)
        env = dict(os.environ, PYTHONPATH=str(dest / "examples"))

        def run(*args):
            subprocess.run([sys.executable, *args], cwd=dest, env=env, check=True)

        run("-m", "pip", "install", "--force-reinstall", "--no-deps", str(wheel))
        run(
            "-I",
            "-c",
            "from pathlib import Path; import vibefilm, sys; "
            "print(vibefilm.__version__, vibefilm.__file__); "
            "assert not Path(vibefilm.__file__).resolve().is_relative_to(Path(sys.argv[1])); "
            "assert vibefilm.__version__ == sys.argv[2]",
            str(ROOT),
            wheel.name.split("-")[1],
        )
        shutil.copytree(
            ROOT / "examples", dest / "examples", ignore=shutil.ignore_patterns("__pycache__")
        )
        tests = dest / "tests"
        tests.mkdir()
        for name in SUITES:
            shutil.copy2(ROOT / "tests" / f"test_{name}.py", tests)
        run("-m", "pytest", "-q", "tests")
        run(
            "-m",
            "vibefilm",
            "-p",
            str(ROOT / "demo/vibefilm.json"),
            "batch",
            str(dest / "examples/review.batch.json"),
        )


if __name__ == "__main__":
    main()
