"""GCI/CTest bridge: build real wheels, install in isolation, run both suites.

This is development tooling. Pip installation and runtime use need no CMake.
"""

import json
import os
import platform
import subprocess
import sys
import venv
from pathlib import Path


def run(*args, cwd=None):
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    subprocess.run([str(x) for x in args], cwd=cwd, env=env, check=True)


def main():
    project = Path(__file__).resolve().parents[1]
    core = project.parent / "gyldan-core-py"
    validator = project.parent / "gyldan-validator"
    build = Path(sys.argv[1]).resolve()
    build.mkdir(parents=True, exist_ok=True)
    environment = build / "python-env"
    if not (environment / "pyvenv.cfg").exists():
        venv.EnvBuilder(with_pip=True).create(environment)
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    wheels = build / "wheels"
    wheels.mkdir(exist_ok=True)
    # --no-deps avoids resolving unpublished sibling versions from an index.
    run(
        python,
        "-m",
        "pip",
        "wheel",
        "--no-deps",
        "--wheel-dir",
        wheels,
        validator,
        core,
        project,
    )
    packages = sorted(wheels.glob("gyldan_*.whl"))
    run(python, "-m", "pip", "install", "--force-reinstall", "--no-deps", *packages)
    run(python, "-m", "pip", "install", "pytest>=8")
    run(python, "-m", "pip", "check")
    run(
        python,
        "-I",
        "-c",
        "import gyldan_core, gyldan_testing, sys; "
        "assert 'pytest' not in sys.modules; "
        "assert gyldan_testing.MemoryStorage().get_handle('consumer').get_version()",
    )
    print(
        "PYTHON_ENVIRONMENT "
        + json.dumps(
            {
                "version": platform.python_version(),
                "system": platform.system(),
                "machine": platform.machine(),
            }
        ),
        flush=True,
    )
    run(
        python,
        "-m",
        "pytest",
        "-q",
        "--import-mode=importlib",
        "-p",
        "no:cacheprovider",
        "--junitxml=" + str(build / "pytest.xml"),
        core / "tests",
        project / "tests",
        cwd=build,
    )


if __name__ == "__main__":
    main()
