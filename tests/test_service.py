"""The controller as a service manager sees it: a real process and real signals."""

import os
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from controller.service import EXIT_CONFIG

ROOT = Path(__file__).parent.parent
SECRETS = {
    "GITEA_BOT_TOKEN": "a",
    "GITEA_WEBHOOK_SECRET": "b" * 16,
    "FORGEZ_TOKEN_RAHUL": "c" * 16,
}


class Service:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        config = yaml.safe_load((ROOT / "project.yaml").read_text())
        config["gitea"]["url"] = "http://127.0.0.1:1"
        (folder / "project.yaml").write_text(yaml.safe_dump(config))
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.manager = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.manager.bind(str(folder / "notify"))
        self.manager.settimeout(20)
        self.started: list[subprocess.Popen[str]] = []

    def start(self, secrets: dict[str, str] = SECRETS) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [sys.executable, "-m", "controller", "--port", str(self.port)]
            + ["--config", str(self.folder / "project.yaml")],
            cwd=ROOT,
            env={
                "PATH": os.environ["PATH"],
                "NOTIFY_SOCKET": str(self.folder / "notify"),
                **secrets,
            },
            stderr=subprocess.PIPE,
            text=True,
        )
        self.started.append(process)
        return process

    def wait_for(self, message: str) -> None:
        while self.manager.recv(100).decode() != message:
            pass


@pytest.fixture
def service(tmp_path: Path) -> Iterator[Service]:
    service = Service(tmp_path)
    yield service
    for process in service.started:
        process.kill()
        process.communicate()
    service.manager.close()


def test_ready_heartbeat_and_clean_stop(service: Service) -> None:
    process = service.start()
    service.wait_for("READY=1")
    assert httpx.get(f"http://127.0.0.1:{service.port}/healthz", trust_env=False).is_success
    service.wait_for("WATCHDOG=1")

    second = service.start()
    assert "is running and uses" in second.communicate(timeout=20)[1]
    assert second.returncode == 1  # worth another try, unlike a wrong config

    process.send_signal(signal.SIGTERM)
    log = process.communicate(timeout=20)[1]
    assert process.returncode == 0 and "forgez stopping" in log


def test_a_killed_controller_starts_again(service: Service) -> None:
    process = service.start()
    service.wait_for("READY=1")
    process.kill()
    process.wait()
    service.start()
    service.wait_for("READY=1")


def test_a_wrong_setup_is_explained_and_not_retried(service: Service) -> None:
    process = service.start(secrets={})
    assert "GITEA_BOT_TOKEN is not set" in process.communicate(timeout=20)[1]
    assert process.returncode == EXIT_CONFIG
    (service.folder / "project.yaml").write_text("project: [")
    process = service.start()
    assert "not set up correctly" in process.communicate(timeout=20)[1]
    assert process.returncode == EXIT_CONFIG


@pytest.mark.skipif(sys.platform != "linux" or os.getuid() == 0, reason="root can read everything")
def test_other_programs_of_the_same_user_cannot_read_the_secrets(service: Service) -> None:
    process = service.start()
    service.wait_for("READY=1")
    with pytest.raises(PermissionError):
        Path(f"/proc/{process.pid}/environ").read_bytes()
