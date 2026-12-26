"""Record what this image contains. Run once, while the image is built."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

BROWSERS = Path("/opt/ms-playwright")


def output(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def version_of(app: Path) -> dict[str, str]:
    git = ["git", "-c", f"safe.directory={app}", "-C", str(app)]
    return {
        "version": output(*git, "describe", "--tags", "--always"),
        "commit": output(*git, "rev-parse", "HEAD"),
    }


def main(bench: Path) -> None:
    packages = output("uv", "pip", "freeze", "--python", str(bench / "env/bin/python"))
    versions = {
        "apps": {app.name: version_of(app) for app in sorted((bench / "apps").iterdir())},
        "bench": output("bench", "--version").splitlines()[-1],
        "python": output(str(bench / "env/bin/python"), "--version"),
        "node": output("node", "--version"),
        "mariadb": output("mariadbd", "--version"),
        "redis": output("redis-server", "--version"),
        "browser": output(str(next(BROWSERS.glob("*/*/chrome-headless-shell"))), "--version"),
        "packages_sha256": hashlib.sha256(packages.encode()).hexdigest(),
    }
    json.dump(versions, sys.stdout, indent=2)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
