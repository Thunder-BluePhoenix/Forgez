"""This machine: commands, packages, users, files and systemd."""

from __future__ import annotations

import hashlib
import os
import platform
import pwd
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

HOME = Path("/opt/forgez")
ETC = Path("/etc/forgez")
STATE = Path("/var/lib/forgez")
BACKUPS = Path("/var/backups/forgez")
UNITS = Path("/etc/systemd/system")
LOG = Path("/var/log/forgez-setup.log")
PYTHON = HOME / ".venv/bin/python"
PROJECT = ETC / "project.yaml"

PACKAGES = ["bubblewrap", "git", "nodejs", "npm"]
OMP = Path("/usr/local/bin/omp")
OMP_VERSION = "19.8.14"
OMP_BUILDS = {
    "x86_64": ("x64", "91383cac9bee60ff5c4c8434a4121766828c4b1e2639c5ef4e0a85637c6a725a"),
    "aarch64": ("arm64", "443d295404a20375635343310c8d74aa1edb95f807e10b70ff26416da48a2432"),
}
MIN_DISK_GB = 25
MIN_MEMORY_GB = 6
PORTS = {
    3000: "forgez-dashboard",
    3001: "forgez-gitea.socket",
    8080: "forgez-controller",
}
# What a person types. The installers for macOS and Windows set it, because it needs no sudo there.
COMMAND = os.environ.get("FORGEZ_COMMAND", "sudo forgez")


class SetupError(Exception):
    """Something a person has to fix. The text says what."""


def say(text: str = "") -> None:
    print(text, flush=True)


@contextmanager
def step(name: str) -> Iterator[None]:
    start = time.monotonic()
    say(f"  ... {name}")
    yield
    say(f"   ok {name} ({time.monotonic() - start:.0f} s)")


def run(
    *command: str | Path,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    private: bool = False,
) -> str:
    """Run a command, keep its output in the log and return it. ``private`` keeps it out."""
    name = " ".join(map(str, command[:3]))
    done = subprocess.run(
        list(map(str, command)),
        env={**os.environ, **(env or {})},
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    with LOG.open("a") as log:
        log.write(f"$ {name}\n{'(output left out)' if private else done.stdout}\n")
    if done.returncode:
        tail = "\n".join(done.stdout.splitlines()[-15:])
        raise SetupError(f"`{name}` failed:\n{tail}\n\nThe whole output is in {LOG}.")
    return done.stdout


def works(*command: str | Path) -> bool:
    try:
        return not subprocess.run(
            list(map(str, command)), capture_output=True, stdin=subprocess.DEVNULL
        ).returncode
    except FileNotFoundError:
        return False


def eventually(check: Callable[[], bool], seconds: int = 30) -> bool:
    """Services need a moment after a start."""
    end = time.monotonic() + seconds
    while not (fine := check()) and time.monotonic() < end:
        time.sleep(1)
    return fine


def active(unit: str) -> bool:
    return works("systemctl", "is-active", "--quiet", unit)


def write(path: Path, text: str, mode: int = 0o644) -> None:
    """Replace a file in one move, so that nobody can read half of it or a loose mode."""
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(handle, "w") as out:
        os.fchmod(out.fileno(), mode)
        out.write(text)
    os.replace(name, path)


def busy(address: str, port: int) -> bool:
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((address, port))
        except OSError:
            return True
    return False


def memory_gb() -> float:
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9


def preflight(first: bool) -> None:
    """Refuse a machine that cannot work before anything on it is changed."""
    if os.geteuid():
        raise SetupError(f"run it as root: {COMMAND} setup")
    if platform.machine() not in OMP_BUILDS:
        raise SetupError(f"there is no build of the agent runner for {platform.machine()}")
    version = run("systemctl", "--version").split()[1]
    if not version.isdigit() or int(version) < 254:
        raise SetupError(f"systemd {version} is too old, and ForgeZ needs 254 or newer")
    if not first:
        return
    free = shutil.disk_usage("/var").free / 1e9
    if free < MIN_DISK_GB:
        raise SetupError(f"/var has {free:.0f} GB free, and ForgeZ needs {MIN_DISK_GB} GB")
    memory = memory_gb()
    if memory < MIN_MEMORY_GB:
        say(f"Warning: {memory:.0f} GB of memory. One test job alone may use 4 GB.")
    if platform.machine() != "x86_64":
        say("Note: on ARM, the browser check in CI has not been proven yet.")
    for port, unit in PORTS.items():
        if not active(unit) and busy("127.0.0.1", port):
            raise SetupError(f"another program uses port {port}, which {unit} needs")


def install_packages() -> None:
    packages = list(PACKAGES)
    if not shutil.which("docker"):  # never replace a Docker that came from elsewhere
        packages += ["docker.io", "docker-buildx"]
    env = {"DEBIAN_FRONTEND": "noninteractive"}
    # A new machine may still be installing its first updates.
    options = ["-y", "--no-install-recommends", "-o", "DPkg::Lock::Timeout=600"]
    run("apt-get", "install", *options, *packages, env=env)
    run("systemctl", "enable", "--now", "docker")
    node = run("node", "--version").strip()
    if int(node.lstrip("v").split(".")[0]) < 22:
        raise SetupError(f"Node.js {node} is too old, and the dashboard needs 22 or newer")


def install_omp() -> None:
    """Install the exact build of Oh My Pi that ForgeZ was tested with."""
    name, digest = OMP_BUILDS[platform.machine()]
    if OMP.exists():
        with OMP.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() == digest:
                return
    url = f"https://github.com/can1357/oh-my-pi/releases/download/v{OMP_VERSION}/omp-linux-{name}"
    part = OMP.with_name(".omp.part")
    try:
        with urllib.request.urlopen(url, timeout=60) as source, part.open("wb") as out:
            shutil.copyfileobj(source, out)
        with part.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != digest:
                raise SetupError(f"the download of OMP {OMP_VERSION} is not the expected file")
        part.chmod(0o755)
        part.replace(OMP)
    except OSError as error:
        raise SetupError(f"could not download OMP: {error}") from None
    finally:
        part.unlink(missing_ok=True)


def create_user(name: str, home: Path, *groups: str) -> None:
    try:
        pwd.getpwnam(name)
    except KeyError:
        shell = "/usr/sbin/nologin"
        run("useradd", "--system", "--user-group", "--home-dir", home, "--shell", shell, name)
    for group in groups:
        run("usermod", "--append", "--groups", group, name)
    own(home, name)


def own(path: Path, user: str) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.chown(path, user, user)
    path.chmod(0o700)


def as_user(user: str, home: Path, *command: str | Path, **env: str) -> list[str]:
    pairs = [f"{key}={value}" for key, value in {"HOME": str(home), **env}.items()]
    return ["runuser", "-u", user, "--", "env", "-C", str(home), *pairs, *map(str, command)]


def sandbox_works() -> bool:
    """Start the agents' sandbox the way the controller's service would."""
    bwrap = "bwrap --unshare-all --share-net --ro-bind / / --proc /proc --dev /dev true"
    limits = ["NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes"]
    options = [part for limit in limits for part in ("-p", limit)]
    service = ["systemd-run", "--quiet", "--pipe", "--wait", "--uid=forgez", *options]
    return works(*service, *bwrap.split())


def tree(path: str) -> str:
    """What Git calls the present content of a directory. It changes when a file in it does."""
    return run("git", "-C", HOME, "rev-parse", f"HEAD:{path}").strip()


def build_dashboard() -> None:
    folder = HOME / "dashboard"
    built = folder / ".next/forgez-built-from"
    if built.exists() and built.read_text() == tree("dashboard"):
        return
    env = {"NEXT_TELEMETRY_DISABLED": "1"}
    run("npm", "ci", "--no-audit", "--no-fund", cwd=folder, env=env)
    run("npm", "run", "build", cwd=folder, env=env)
    built.write_text(tree("dashboard"))


def install_units() -> None:
    kinds = ("service", "socket", "timer")
    for unit in (unit for kind in kinds for unit in HOME.glob(f"infra/host/*.{kind}")):
        write(UNITS / unit.name, unit.read_text())
    run("systemctl", "daemon-reload")


def restart_running(names: list[str]) -> None:
    """Give projects that were set up by hand the new code too, if they are running."""
    if not names:
        return
    kinds = [
        f"forgez-{kind}@{name}.service" for kind in ("controller", "discord") for name in names
    ]
    listed = run("systemctl", "list-units", "--state=active", "--plain", "--no-legend", *kinds)
    for line in listed.splitlines():
        run("systemctl", "restart", line.split()[0])


def start(unit: str) -> None:
    run("systemctl", "enable", unit)
    try:
        run("systemctl", "restart", unit)
    except SetupError:
        lines = subprocess.run(
            ["journalctl", "-u", unit, "-n", "15", "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
        ).stdout
        raise SetupError(f"{unit} did not start:\n{lines}") from None
