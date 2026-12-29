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
            "test_checks": [CHECK],
            "infra_checks": [SETUP],
            "test_paths": ["tests/**"],
            "limits": {"max_cost_per_task_usd": 1.0, **limits},
            "models": {
                "gpt": {"model": "openai/test-writer"},
                "coder": {"model": "anthropic/developer"},
                "lead": {"model": "openai/lead"},
                "qa": {"model": "openai/qa"},
            },
            "roles": {"lead": "lead", "test_writer": "gpt", "developer": "coder", "qa": "qa"},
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
        self.review_comments: list[dict[str, Any]] = [
            {"path": "app.py", "body": "rename this", "user": {"login": "rahul"}}
        ]
        self.verdicts: list[tuple[str, dict[str, Any]]] = []
        self.review_requests: list[list[str]] = []
        self.down = False
        self.log = "AssertionError: blank name accepted"
        self.lagging_head: str | None = None
        # The pull request that made a commit of main.
        self.merges: dict[str, dict[str, Any]] = {}

    def head(self, branch: str) -> str:
        return git(self.remote, "rev-parse", f"refs/heads/{branch}")

    def report(self, sha: str, conclusion: str, context: str = CHECK) -> None:
        """Finish a check the way Gitea does: a cancelled job's status is "failure"."""
        state = "failure" if conclusion == "cancelled" else conclusion
        self.checks.setdefault(sha, {})[context] = (state, conclusion)

    def merge(self, title: str, by: str | None, files: dict[str, str] | None = None) -> str:
        """Add a commit to main: the merge of some pull request, or a push if ``by`` is None."""
        for path, text in (files or {}).items():
            blob = self.remote / "new-blob"
            blob.write_text(text)
            made = git(self.remote, "hash-object", "-w", str(blob))
            git(self.remote, "read-tree", "main")
            git(self.remote, "update-index", "--add", "--cacheinfo", f"100644,{made},{path}")
        tree = git(
            self.remote, "write-tree" if files else "rev-parse", *([] if files else ["main^{tree}"])
        )
        sha = git(self.remote, "commit-tree", tree, "-p", "main", "-m", title)
        git(self.remote, "update-ref", "refs/heads/main", sha)
        if by:
            self._merged(sha, 100 + len(self.merges), by)
        return sha

    def merge_task(self, number: int) -> str:
        """Merge a task's pull request, as a person does in Gitea."""
        pull = self.pulls[number - 1]
        branch = pull["head"]["ref"]
        title = f"Merge pull request '{pull['title']}' (#{number}) from {branch} into main"
        tree = git(self.remote, "rev-parse", f"{branch}^{{tree}}")
        parents = ["-p", "main", "-p", branch]
        sha = git(self.remote, "commit-tree", tree, *parents, "-m", title)
        git(self.remote, "update-ref", "refs/heads/main", sha)
        pull |= {"merged": True, "state": "closed", "merged_by": {"login": "rahul"}}
        self._merged(sha, number, "rahul")
        return sha

    def _merged(self, sha: str, number: int, by: str) -> None:
        self.merges[sha] = {
            "number": number,
            "html_url": f"http://gitea.test/products/pilot/pulls/{number}",
            "merged": True,
            "merged_by": {"login": by},
            "merge_commit_sha": sha,
        }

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
                "title": body["title"],
                "body": body["body"],
                "state": "open",
                "merged": False,
                "merged_by": None,
                "head": {"ref": body["head"], "sha": ""},
                "base": {"ref": body["base"]},
            }
            self.pulls.append(pull)
            return httpx.Response(201, json=self._pull(pull))
        if path == "/branches/main":
            commit = {"id": self.head("main")}
            return httpx.Response(200, json={"name": "main", "commit": commit})
        if match := re.fullmatch(r"/commits/(\w+)/pull", path):
            pull = self.merges.get(match[1])
            return httpx.Response(200, json=pull) if pull else httpx.Response(404)
        if path == "/pulls":
            return httpx.Response(
                200, json=self._pulls(request.url.params["state"]) if first else []
            )
        if re.fullmatch(r"/pulls/\d+/requested_reviewers", path):
            self.review_requests.append(json.loads(request.content)["reviewers"])
            return httpx.Response(201, json=[])
        if match := re.fullmatch(r"/statuses/(\w+)", path):
            self.verdicts.append((match[1], json.loads(request.content)))
            return httpx.Response(201, json={})
        if match := re.fullmatch(r"/pulls/(\d+)", path):
            if request.method == "PATCH":
                self.pulls[int(match[1]) - 1] |= json.loads(request.content)
                return httpx.Response(201, json=self._pull(self.pulls[int(match[1]) - 1]))
            return httpx.Response(200, json=self._pull(self.pulls[int(match[1]) - 1]))
        if match := re.fullmatch(r"/pulls/(\d+)/files", path):
            return httpx.Response(200, json=self._files(int(match[1])) if first else [])
        if re.fullmatch(r"/pulls/\d+/reviews", path):
            return httpx.Response(200, json=self.reviews if first else [])
        if re.fullmatch(r"/pulls/\d+/reviews/\d+/comments", path):
            return httpx.Response(200, json=self.review_comments)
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

    def _files(self, number: int) -> list[dict[str, Any]]:
        branch = self.pulls[number - 1]["head"]["ref"]
        lines = git(self.remote, "diff", "--numstat", f"main...{branch}").splitlines()
        return [
            {"filename": path, "status": "changed", "additions": int(more), "deletions": int(less)}
            for more, less, path in (line.split("\t") for line in lines)
        ]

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


Step = Callable[[Path], RunResult | None]


def answer(data: Any, *edits: Step) -> Step:
    """A run that makes the edits, then ends with this answer."""

    def step(workdir: Path) -> RunResult:
        for edit in edits:
            edit(workdir)
        text = data if isinstance(data, str) else json.dumps(data)
        return RunResult(Status.SUCCESS, text[:4000], text=text)

    return step


def finding(result: str, evidence: str = "tried ' '") -> dict[str, Any]:
    return {"findings": [{"criterion": 1, "result": result, "evidence": evidence}]}


def ready(*files: str) -> Step:
    """The lead confirms the criteria and names the files."""
    plan = {"decision": "ready", "message": "start with whitespace", "files": files}
    return answer(plan)


READY = ready("app.py", "tests/test_name.py")
MET = answer(finding("met"))
NOT_MET = answer(finding("not_met", "blank name accepted"))


class ScriptedRunner:
    """Each step edits the checkout as an agent would. The last step repeats.

    ``steps`` and ``specs`` are for the test writer and the developer. The lead and QA
    have their own, and approve everything unless a test says otherwise.
    """

    def __init__(self) -> None:
        self.steps: list[Step] = []
        self.specs: list[RunSpec] = []
        self.lead_steps: list[Step] = [READY]
        self.lead_specs: list[RunSpec] = []
        self.qa_steps: list[Step] = [MET]
        self.qa_specs: list[RunSpec] = []

    def run(self, spec: RunSpec, still_wanted: Callable[[], bool]) -> RunResult:
        steps, specs = {
            "openai/lead": (self.lead_steps, self.lead_specs),
            "openai/qa": (self.qa_steps, self.qa_specs),
        }.get(spec.profile.model, (self.steps, self.specs))
        specs.append(spec)
        step = steps.pop(0) if len(steps) > 1 else steps[0]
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
        """Report a CI result and let QA, if it runs now, have its say on the same commit."""
        head = self.task["head_sha"]
        self.gitea.report(head, conclusion, context)
        task = self.tick()
        if task["state"] == "CI_PENDING" and task["qa_sha"] == task["head_sha"] == head:
            task = self.tick()
        return task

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
