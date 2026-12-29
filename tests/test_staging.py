"""The staging service against the real controller API and real Git, with a scripted Bench."""

from __future__ import annotations

import json
import os
import shutil
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from adapters.gitea import GiteaClient
from controller.workspace import Workspace
from staging.config import StagingConfig
from staging.deploy import Begin, Deployment, Failed, Result
from staging.service import Service
from tests.conftest import git, write
from tests.test_releases import STAGING, World

# Keeps the "database" in state.json, writes down each call, and fails where a test asks for it.
BENCH = """#!/usr/bin/env python3
import gzip, json, os, sys
from pathlib import Path

root = Path.cwd()
state = json.loads((root / "state.json").read_text())
args = sys.argv[3:] if sys.argv[1] == "--site" else sys.argv[1:]
code = root / "apps/shop/app.py"
with (root / "calls.jsonl").open("a") as out:
    print(json.dumps({"args": args, "code": code.read_text() if code.exists() else None,
                      "secrets": sorted(k for k in os.environ if "TOKEN" in k)}), file=out)
if args[0] in state["fail"]:
    state["fail"].remove(args[0])
    (root / "state.json").write_text(json.dumps(state))
    sys.exit(f"{args[0]} went wrong")
if args[0] == "backup":
    with gzip.open(Path(args[2], "x-database.sql.gz"), "wb") as out:
        out.write(b"dump" if not state["empty_backup"] else b"")
if args[0] == "set-maintenance-mode":
    state["maintenance"] = args[1] == "on"
if args[0] == "install-app":
    state["installed"] = True
if args[0] in ("install-app", "migrate"):
    state["patches"] += state["pending"]
    state["pending"] = []
(root / "state.json").write_text(json.dumps(state))
"""

# The probe reads the state. "pip install" is written down like a call of the Bench.
PYTHON = """#!/bin/sh
if [ "$1" = -m ]; then exec bench "$2"; fi
cp ../state.json "$4"
"""


class Staging:
    """A staging machine: its Bench, its site and the service."""

    def __init__(self, tmp_path: Path) -> None:
        self.world = World(tmp_path)
        self.bench = tmp_path / "bench"
        for name, text in (("bin/bench", BENCH), ("env/bin/python", PYTHON)):
            write(name, text)(self.bench)
            (self.bench / name).chmod(0o755)
        write("sites/apps.txt", "frappe\n")(self.bench)
        write("sites/staging.test/site_config.json", "{}")(self.bench)
        self.state(
            is_staging=True,
            installed=False,
            patches=[],
            pending=["shop.patches.clean"],
            maintenance=False,
            empty_backup=False,
            fail=[],
        )
        self.config = StagingConfig.model_validate(
            {
                "controller_url": "http://controller.test",
                "gitea": {
                    "url": "http://gitea.test",
                    "repo": "products/pilot",
                    "user": "staging",
                    "reviewers": ["rahul"],
                },
                "data_dir": tmp_path / "staging",
                "bench": self.bench,
                "site": "staging.test",
                "app": "shop",
                "site_url": "http://staging.test",
                "restart": ["bench", "restart"],
            }
        )
        self.config.data_dir.mkdir()
        self.status = 200
        self.steps: list[str] = []
        self.restart()

    def restart(self) -> None:
        """A new process of the service."""
        http = self.world.http
        http.headers["Authorization"] = f"Bearer {STAGING}"
        self.service = Service(self.config.data_dir, http, self.deploy)

    def deployment(self, name: str, begin: Begin) -> Deployment:
        gitea = self.world.factory.gitea
        client = GiteaClient(
            "http://gitea.test", "products/pilot", "t", httpx.MockTransport(gitea.handle)
        )
        remote = str(self.world.factory.remote)
        workspace = Workspace(self.config.data_dir / "mirror.git", remote, "staging", "t")
        site = httpx.MockTransport(lambda _: httpx.Response(self.status))

        def noted(step: str, can_stop: bool) -> None:
            self.steps.append(step)
            begin(step, can_stop)

        return Deployment(self.config, client, workspace, name, noted, site)

    def deploy(self, sha: str, name: str, begin: Begin) -> Result:
        return self.deployment(name, begin).run(sha)

    def state(self, **changes: Any) -> dict[str, Any]:
        path = self.bench / "state.json"
        now = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps(now | changes))
        return now | changes

    def calls(self) -> list[dict[str, Any]]:
        path = self.bench / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def commands(self) -> list[str]:
        return [" ".join(call["args"][:1]) for call in self.calls()]

    def code(self) -> str | None:
        path = self.bench / "apps/shop/app.py"
        return path.read_text() if path.exists() else None

    def merge(self, text: str) -> str:
        """Merge code that reads ``text``, pass CI, and leave it ready for staging."""
        sha = self.world.factory.gitea.merge(f"FZ-001: {text}", "rahul", {"app.py": text})
        self.world.tick()
        self.world.ci(sha)
        return sha

    def go(self, text: str) -> dict[str, Any]:
        self.merge(text)
        assert self.service.look()
        return self.world.newest()


@pytest.fixture
def staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Staging:
    monkeypatch.setenv("PATH", f"{tmp_path}/bench/bin:{os.environ['PATH']}")
    monkeypatch.setenv("FORGEZ_STAGING_TOKEN", STAGING)
    monkeypatch.setattr("staging.deploy.WARM_UP_SECONDS", 0)
    return Staging(tmp_path)


def test_first_deployment_then_an_update(staging: Staging) -> None:
    release = staging.go("one")
    assert release["state"] == "APPROVAL_PENDING", release["reason"]
    assert staging.commands() == [
        "backup",
        "set-maintenance-mode",
        "pip",
        "build",
        "install-app",
        "restart",
        "set-maintenance-mode",
    ]
    assert staging.code() == "one"
    assert release["patches"] == ["shop.patches.clean"]
    assert [check["ok"] for check in release["checks"]] == [True] * 4
    assert (staging.bench / "sites/apps.txt").read_text() == "frappe\nshop\n"
    assert Path(release["backup"]).exists()
    assert not any(call["secrets"] for call in staging.calls())
    assert not staging.service.look()

    # The artifact has the merged files, and is what the report says it is.
    artifact = staging.config.data_dir / f"artifacts/shop-{release['sha']}.tar"
    with tarfile.open(artifact) as tar:
        assert tar.extractfile("app.py").read() == b"one"  # type: ignore[union-attr]
    assert release["artifact_sha256"]

    release = staging.go("two")
    assert release["state"] == "APPROVAL_PENDING"
    assert (staging.code(), "migrate" in staging.commands()) == ("two", True)
    assert not list((staging.config.data_dir / "replaced").iterdir())


def test_code_that_a_person_put_there_is_kept(staging: Staging) -> None:
    write("apps/shop/app.py", "by hand")(staging.bench)
    staging.go("one")
    staging.go("two")
    kept = list((staging.config.data_dir / "replaced").iterdir())
    assert [(folder / "app.py").read_text() for folder in kept] == ["by hand"]


@pytest.mark.parametrize("step", ["pip", "build"])
def test_a_failed_installation_puts_the_old_code_back(staging: Staging, step: str) -> None:
    staging.go("one")
    staging.state(fail=[step])
    release = staging.go("two")
    assert release["state"] == "FAILED"
    assert f"{step} went wrong" in release["reason"]
    assert "code from before is back" in release["reason"]
    assert staging.code() == "one"
    assert staging.state()["maintenance"] is False
    assert staging.commands().count("migrate") == 0


def test_a_failed_first_installation_leaves_no_trace(staging: Staging) -> None:
    staging.state(fail=["build"])
    assert staging.go("one")["state"] == "FAILED"
    assert staging.code() is None
    assert (staging.bench / "sites/apps.txt").read_text() == "frappe\n"


def test_a_failed_migration_keeps_the_site_closed_and_names_the_backup(staging: Staging) -> None:
    staging.go("one")
    staging.state(fail=["migrate"])
    release = staging.go("two")
    assert release["state"] == "FAILED"
    assert staging.state()["maintenance"] is True and staging.code() == "two"
    assert release["backup"] and release["backup"] in release["reason"]
    # Another try goes on from there.
    staging.world.call("rahul", "POST", f"/releases/{release['id']}/retry")
    staging.world.tick()
    assert staging.service.look()
    assert staging.world.newest()["state"] == "APPROVAL_PENDING"
    assert staging.state()["maintenance"] is False


def test_a_site_that_does_not_answer_fails_the_release(staging: Staging) -> None:
    staging.status = 502
    release = staging.go("one")
    assert release["state"] == "FAILED"
    assert "Opens /login" in release["reason"]
    assert {c["name"]: c["ok"] for c in release["checks"]}["Opens /login"] is False


def test_a_patch_that_did_not_run_fails_the_release(staging: Staging) -> None:
    staging.go("one")
    bench = staging.bench / "bin/bench"
    bench.write_text(BENCH.replace('state["pending"] = []', 'state["pending"] = ["shop.skipped"]'))
    release = staging.go("two")
    assert release["state"] == "FAILED" and "Migration complete" in release["reason"]


@pytest.mark.parametrize(
    ("trouble", "says"),
    [
        ("unmarked", "not marked as a staging site"),
        ("second site", "also has the site live.test"),
        ("empty backup", "backup of the database is missing or damaged"),
        ("not merged", "no listed reviewer merged"),
        ("changed artifact", "was changed after it was made"),
    ],
)
def test_it_refuses_before_it_changes_anything(staging: Staging, trouble: str, says: str) -> None:
    sha = staging.merge("one")
    if trouble == "unmarked":
        staging.state(is_staging=False)
    elif trouble == "second site":
        write("sites/live.test/site_config.json", "{}")(staging.bench)
    elif trouble == "empty backup":
        staging.state(empty_backup=True)
    elif trouble == "not merged":
        # As if the controller had been taken over and offered something nobody merged.
        staging.world.factory.gitea.merges[sha]["merged_by"] = {"login": "bot"}
    else:
        write(f"artifacts/shop-{sha}.tar", "something else")(staging.config.data_dir)
    assert staging.service.look()
    release = staging.world.newest()
    assert release["state"] == "FAILED"
    assert says in release["reason"] and "Staging was not changed" in release["reason"]
    assert set(staging.commands()) <= {"backup"}


def test_it_never_goes_back_to_an_older_commit(staging: Staging) -> None:
    first = staging.go("one")["sha"]
    staging.go("two")
    result = staging.deploy(first, "again", lambda *_: None)
    assert not result.ok and "cannot migrate backwards" in result.reason


def test_a_commit_that_is_not_on_the_base_branch_is_refused(staging: Staging) -> None:
    remote = staging.world.factory.remote
    tree = git(remote, "rev-parse", "main^{tree}")
    stray = git(remote, "commit-tree", tree, "-p", "main", "-m", "stray")
    git(remote, "update-ref", "refs/heads/feature", stray)
    result = staging.deploy(stray, "stray", lambda *_: None)
    assert f"{stray[:10]} is not on main" in result.reason


def test_a_crash_is_reported_and_not_repeated(
    staging: Staging, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging.merge("one")

    def crash(sha: str, name: str, begin: Begin) -> Result:
        begin("migrating the site", False)
        raise KeyboardInterrupt

    staging.service.deploy = crash
    with pytest.raises(KeyboardInterrupt):
        staging.service.look()
    staging.restart()
    assert staging.service.look()
    release = staging.world.newest()
    assert release["state"] == "FAILED" and "migrating the site" in release["reason"]
    assert not staging.service.look() and staging.calls() == []


def test_a_report_waits_for_the_controller(staging: Staging) -> None:
    staging.merge("one")
    real = staging.service._post

    def away(path: str, body: dict[str, Any]) -> httpx.Response:
        if path.endswith("/finish"):
            raise httpx.ConnectError("away")
        return real(path, body)

    staging.service._post = away  # type: ignore[method-assign]
    with pytest.raises(httpx.ConnectError):
        staging.service.look()
    assert staging.world.newest()["state"] == "DEPLOYING"
    staging.restart()
    deployed = len(staging.calls())
    assert staging.service.look()
    assert staging.world.newest()["state"] == "APPROVAL_PENDING"
    assert len(staging.calls()) == deployed


def test_a_deployment_that_the_controller_gave_up_stops_in_time(staging: Staging) -> None:
    staging.merge("one")
    real = staging.deploy

    def slow(sha: str, name: str, begin: Begin) -> Result:
        staging.world.tick(601)  # no sign of life for too long
        return real(sha, name, begin)

    staging.service.deploy = slow
    assert staging.service.look()
    assert staging.world.newest()["state"] == "FAILED"
    assert staging.calls() == [] and not staging.service._job.exists()


def test_a_stop_waits_only_for_a_change_that_has_begun(staging: Staging) -> None:
    staging.merge("one")
    staging.service.stop.set()
    staging.service.look()
    assert "was stopped before this step" in staging.world.newest()["reason"]
    assert staging.calls() == []


def test_a_step_that_hangs_is_ended(staging: Staging, tmp_path: Path) -> None:
    staging.config = staging.config.model_copy(
        update={"restart": ["sleep", "60"], "step_minutes": 0.01}
    )
    release = staging.go("one")
    assert release["state"] == "FAILED" and "ran longer than" in release["reason"]


def new_bench(staging: Staging) -> None:
    """The site and the service's files stay. The code in the Bench is gone."""
    shutil.rmtree(staging.bench / "apps")
    (staging.bench / "apps").mkdir()
    (staging.bench / "sites/apps.txt").write_text("frappe\n")
    (staging.bench / "calls.jsonl").unlink()


def test_a_new_bench_gets_the_deployed_version_again(staging: Staging) -> None:
    staging.go("one")
    new_bench(staging)
    staging.deployment("rebuild", lambda *_: None).rebuild()
    assert staging.code() == "one"
    assert staging.commands() == ["pip", "build", "migrate", "set-maintenance-mode"]
    assert staging.state()["maintenance"] is False
    assert (staging.bench / "sites/apps.txt").read_text() == "frappe\nshop\n"
    assert staging.go("two")["state"] == "APPROVAL_PENDING"


def test_a_site_that_cannot_move_to_a_new_bench_stays_closed(staging: Staging) -> None:
    staging.go("one")
    new_bench(staging)
    staging.state(fail=["migrate"])
    with pytest.raises(Failed, match="migrate went wrong"):
        staging.deployment("rebuild", lambda *_: None).rebuild()
    assert staging.state()["maintenance"] is True
    # The next merge can still mend it.
    assert staging.go("two")["state"] == "APPROVAL_PENDING"
    assert staging.state()["maintenance"] is False


def test_a_new_bench_does_not_open_a_site_that_a_failure_closed(staging: Staging) -> None:
    config = staging.bench / "sites/staging.test/site_config.json"
    config.write_text('{"maintenance_mode": 1}')
    staging.deployment("rebuild", lambda *_: None).rebuild()
    assert staging.commands() == ["migrate"]
