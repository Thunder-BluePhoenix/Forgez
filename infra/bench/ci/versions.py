"""Record what this image contains. Run once, while the image is built."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path


def output(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def main(bench: Path) -> None:
    frappe = bench / "apps/frappe"
    packages = output("uv", "pip", "freeze", "--python", str(bench / "env/bin/python"))
    git = ["git", "-c", f"safe.directory={frappe}", "-C", str(frappe)]
    versions = {
        "frappe": output(*git, "describe", "--tags", "--always"),
        "frappe_commit": output(*git, "rev-parse", "HEAD"),
        "bench": output("bench", "--version").splitlines()[-1],
        "python": output(str(bench / "env/bin/python"), "--version"),
        "node": output("node", "--version"),
        "mariadb": output("mariadbd", "--version"),
        "redis": output("redis-server", "--version"),
        "packages_sha256": hashlib.sha256(packages.encode()).hexdigest(),
    }
    json.dump(versions, sys.stdout, indent=2)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
