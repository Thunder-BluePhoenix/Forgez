"""A real Git remote and an HTTP-level stand-in for Gitea.

The stand-in answers with the shapes recorded from Gitea 28.5.0. It keeps the
two behaviours that matter: a cancelled job's commit status says "failure",
and a replayed webhook has a new delivery ID.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from concurrent.futures import Executor, Future
from pathlib import Path
from typing import Any

import httpx
import pytest

from adapters.gitea import GiteaClient
from adapters.omp import RunResult, RunSpec, Status
from controller.config import Config
from controller.engine import Engine
from controller.host import Host
from controller.store import Store
from controller.workspace import Workspace

CHECK = "Bench / test (pull_request)"
SETUP = "Bench / setup (pull_request)"


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def make_config(tmp_path: Path, **limits: Any) -> Config:
    return Config.model_validate(
        {
            "project": "pilot",
            "repo": "products/pilot",
            "data_dir": tmp_path / "var",
            "gitea": {"url": "http://gitea.test", "bot_user": "bot", "reviewers": ["rahul"]},
            "required_checks": [CHECK],
            "test_check": CHECK,
            "infra_checks": [SETUP],
            "test_paths": ["tests/**"],
            "limits": {"max_cost_per_task_usd": 1.0, **limits},
            "models": {
                "gpt": {"model": "openai/test-writer"},
                "coder": {"model": "anthropic/developer"},
            },
            "roles": {"test_writer": "gpt", "developer": "coder"},
            "operators": {"rahul": "TOKEN"},
        }
    )


class Clock:
    now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class Inline(Executor):
    """Runs work at once, so a tick is deterministic."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        future: Future[Any] = Future()
        future.set_result(fn(*args, **kwargs))
        return future


class FakeGitea:
    def __init__(self, remote: Path) -> None:
        self.remote = remote
        self.pulls: list[dict[str, Any]] = []
        self.checks: dict[str, dict[str, tuple[str, str]]] = {}
        self.reviews: list[dict[str, Any]] = []
        self.review_requests: list[list[str]] = []
        self.down = False
        self.log = "AssertionError: blank name accepted"
        self.lagging_head: str | None = None

    def head(self, branch: str) -> str:
        return git(self.remote, "rev-parse", f"refs/heads/{branch}")

    def report(self, sha: str, conclusion: str, context: str = CHECK) -> None:
        """Finish a check the way Gitea does: a cancelled job's status is "failure"."""
        state = "failure" if conclusion == "cancelled" else conclusion
        self.checks.setdefault(sha, {})[context] = (state, conclusion)

    def review(self, login: str, body: str, state: str = "REQUEST_CHANGES") -> None:
        self.reviews.append(
            {
                "id": len(self.reviews) + 1,
                "user": {"login": login},
                "state": state,
                "body": body,
                "dismissed": False,
                "commit_id": self.head(self.pulls[0]["head"]["ref"]),
            }
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(502)
        path = request.url.path.removeprefix("/api/v1/repos/products/pilot")
        first = request.url.params.get("page", "1") == "1"
        if request.method == "POST" and path == "/pulls":
            body = json.loads(request.content)
            number = len(self.pulls) + 1
            pull = {
                "number": number,
                "html_url": f"http://gitea.test/products/pilot/pulls/{number}",
                "state": "open",
                "merged": False,
                "merged_by": None,
                "head": {"ref": body["head"], "sha": ""},
                "base": {"ref": body["base"]},
            }
            self.pulls.append(pull)
            return httpx.Response(201, json=self._pull(pull))
        if path == "/branches/main":
            return httpx.Response(200, json={"name": "main"})
        if path == "/pulls":
            return httpx.Response(
                200, json=self._pulls(request.url.params["state"]) if first else []
            )
        if re.fullmatch(r"/pulls/\d+/requested_reviewers", path):
            self.review_requests.append(json.loads(request.content)["reviewers"])
            return httpx.Response(201, json=[])
        if match := re.fullmatch(r"/pulls/(\d+)", path):
            return httpx.Response(200, json=self._pull(self.pulls[int(match[1]) - 1]))
        if re.fullmatch(r"/pulls/\d+/reviews", path):
            return httpx.Response(200, json=self.reviews if first else [])
        if re.fullmatch(r"/pulls/\d+/reviews/\d+/comments", path):
            return httpx.Response(200, json=[{"path": "app.py", "body": "rename this"}])
        if match := re.fullmatch(r"/commits/(\w+)/status", path):
            statuses = [
                {
                    "context": context,
                    "status": state,
                    "target_url": f"/products/pilot/actions/runs/7/jobs/{self._job(conclusion)}",
                }
                for context, (state, conclusion) in self.checks.get(match[1], {}).items()
            ]
            return httpx.Response(200, json={"statuses": statuses if first else []})
        if match := re.fullmatch(r"/actions/jobs/(\d+)", path):
            conclusion = "cancelled" if match[1] == "2" else "failure"
            return httpx.Response(200, json={"conclusion": conclusion})
        if re.fullmatch(r"/actions/jobs/\d+/logs", path):
            return httpx.Response(200, text=self.log)
        raise AssertionError(f"unexpected request {request.method} {path}")

    def _pulls(self, state: str) -> list[dict[str, Any]]:
        return [self._pull(p) for p in reversed(self.pulls) if state in ("all", p["state"])]

    @staticmethod
    def _job(conclusion: str) -> int:
        return 2 if conclusion == "cancelled" else 1

    def _pull(self, pull: dict[str, Any]) -> dict[str, Any]:
        branch = pull["head"]["ref"]
        if pull["merged"]:
            sha = pull["head"]["sha"] or self.head(branch)
        else:
            sha = self.lagging_head or self.head(branch)
        return {**pull, "head": {**pull["head"], "sha": sha, "label": branch}}


class ScriptedRunner:
    """Each step edits the checkout as an agent would. The last step repeats."""

    def __init__(self) -> None:
        self.steps: list[Callable[[Path], RunResult | None]] = []
        self.specs: list[RunSpec] = []

    def run(self, spec: RunSpec, still_wanted: Callable[[], bool]) -> RunResult:
        self.specs.append(spec)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        return step(spec.workdir) or RunResult(Status.SUCCESS, "done", cost_usd=0.1)


def write(path: str, text: str) -> Callable[[Path], None]:
    def step(workdir: Path) -> None:
        target = workdir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    return step


class Notes:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.failing = False

    def send(self, message: dict[str, Any]) -> None:
        if self.failing:
            raise ConnectionError("no chat")
        self.sent.append(message)


class Factory:
    def __init__(self, tmp_path: Path, **limits: Any) -> None:
        remote = tmp_path / "remote.git"
        seed = tmp_path / "seed"
        seed.mkdir()
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
        git(seed, "init", "-q", "-b", "main")
        write("app.py", "")(seed)
        write("tests/test_old.py", "old = True\n")(seed)
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "seed")
        git(seed, "push", "-q", str(remote), "main")
        self.remote = remote
        self.config = make_config(tmp_path, **limits)
        self.clock = Clock()
        self.host = Host(free_disk_gb=100, free_memory_mb=8000, load_per_cpu=0.1)
        self.gitea = FakeGitea(remote)
        self.runner = ScriptedRunner()
        self.notes = Notes()
        self.restart()

    def restart(self) -> None:
        """Build everything again from disk, as a new process would."""
        self.store = Store(self.config.data_dir / "forgez.db", self.clock)
        client = GiteaClient(
            "http://gitea.test", "products/pilot", "t", httpx.MockTransport(self.gitea.handle)
        )
        self.workspace = Workspace(
            self.config.data_dir / "mirror.git", str(self.remote), "bot", "t"
        )
        self.engine = Engine(
            self.config, self.store, client, self.workspace, self.runner, self.notes, Inline()
        )
        self.engine.measure = lambda: self.host

    def submit(self, *steps: Callable[[Path], RunResult | None]) -> int:
        self.runner.steps = list(steps)
        task = self.store.create_task(
            "pilot", "Normalize names", "Trim names", ["Blank is rejected"], 1.0, "rahul"
        )
        self.store.approve(task["id"], task["revision"], "rahul")
        return task["id"]

    def tick(self, seconds: float = 31) -> dict[str, Any]:
        self.clock.now += seconds
        self.engine.tick()
        return self.task

    def ci(self, conclusion: str, context: str = CHECK) -> dict[str, Any]:
        self.gitea.report(self.task["head_sha"], conclusion, context)
        return self.tick()

    def setup_ok(self) -> None:
        self.gitea.report(self.task["head_sha"], "success", SETUP)

    @property
    def task(self) -> dict[str, Any]:
        return self.store.task(1)

    def states(self) -> list[str]:
        return [
            row["to_state"] for row in self.store.audit(1) if row["from_state"] != row["to_state"]
        ]


RED = write("tests/test_name.py", "assert normalize(' a ') == 'a'\n")
GREEN = write("app.py", "def normalize(v): return v.strip()\n")
FIX = write("app.py", "def normalize(v): return ' '.join(v.split())\n")


@pytest.fixture
def factory(tmp_path: Path) -> Factory:
    return Factory(tmp_path)


def to_green(factory: Factory, *later: Callable[[Path], RunResult | None]) -> None:
    """Bring a task to its first implementation commit, waiting for CI."""
    factory.submit(RED, *(later or (GREEN,)))
    factory.tick()
    factory.setup_ok()
    factory.ci("failure")
    assert factory.task["state"] == "CI_PENDING", factory.task
    factory.setup_ok()


def to_review(factory: Factory, *later: Callable[[Path], RunResult | None]) -> None:
    to_green(factory, GREEN, *later)
    assert factory.ci("success")["state"] == "REVIEW_PENDING"
