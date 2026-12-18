#!/usr/bin/env python3

import os
import platform
import subprocess
import sys

from pathlib import Path

from packaging.version import Version


def install_packages():
    print("Installing packaging tools...", end="", flush=True)
    subprocess.run([sys.executable, "-m", "ensurepip"], check=True, capture_output=True)

    cmd = [sys.executable, "-m", "pip", "install", "hatch"]
    subprocess.run(cmd, check=True, capture_output=True)
    print("Done")


def main():
    print(f"Python {platform.python_version()}")

    install_packages()
    result = subprocess.run(["hatch", "version"], check=True, capture_output=True, text=True)  # noqa: S607
    version = Version(result.stdout)
    pseudo_version = version.public
    base_version = version.base_version

    # Only set "latest" if this is not a prerelease
    latest = "latest" if not version.is_prerelease else "devel"

    print(f"{version=!s}")
    print(f"{pseudo_version=}")
    print(f"{base_version=}")
    print(f"{latest=}")

    # Each of these is an environment variable set in the Tekton task that
    # contains a file path where the output should be written. If the variable
    # isn't set, the value isn't stored and it won't be available to subsequent
    # tasks.
    results = {
        "VERSION_RESULT_PATH": version,
        "PSEUDO_VERSION_RESULT_PATH": pseudo_version,
        "BASE_VERSION_RESULT_PATH": base_version,
        "LATEST_RESULT_PATH": latest,
    }

    for result, value in results.items():
        if result_path := os.getenv(result):
            result_path = Path(result_path)
            result_path.write_text(str(value))
        else:
            print(f"{result} not set. Not saving result.", file=sys.stderr)


if __name__ == "__main__":
    main()
