"""Back up, restore, and compare tasks with Gitea.

``python -m controller.recovery backup|restore|reconcile --config project.yaml``
"""

from __future__ import annotations

import argparse
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from adapters.gitea import GiteaClient
from adapters.notify import LogNotifier
from adapters.omp import OmpRunner
from controller import backup
from controller.config import Config, load_config, secret
from controller.engine import VERBS, Engine
from controller.service import claim, configuring
from controller.states import TERMINAL, Kind, Phase, State
from controller.store import Store, Task, task_key
from controller.workspace import GitError, Workspace

BRANCH = re.compile(r"forgez/fz-(\d+)")
STOPPED = {State.BLOCKED, State.ESCALATED}


def reconcile(engine: Engine) -> list[str]:
    """Bring each open task in line with Gitea, after either side was restored.

    Whatever does not match stops and waits for a person. Nothing is pushed.
    """
    store, workspace = engine.store, engine.workspace
    workspace.fetch()
    engine.recover()
    heads = workspace.remote_heads("forgez/*")
    pulls: dict[str, dict[str, Any]] = {}
    for pull in engine.gitea.pulls():  # newest first
        # The label keeps the branch name after the branch is deleted; "ref" does not.
        if pull["base"]["ref"] == engine.config.base_branch:
            pulls.setdefault(pull["head"]["label"], pull)

    lines = []
    tasks = store.tasks()
    for task in tasks:
        if task["state"] not in TERMINAL:
            branch = task["branch"]
            found = _match(engine, task, heads.get(branch), pulls.get(branch))
            lines.append(f"{task_key(task['id'])}: {found}")

    known = {task["branch"] for task in tasks}
    highest = 0
    for branch in sorted(heads.keys() | pulls.keys()):
        if (match := BRANCH.fullmatch(branch)) and branch not in known:
            highest = max(highest, int(match[1]))
            where = pulls[branch]["html_url"] if branch in pulls else f"branch {branch}"
            lines.append(
                f"{task_key(int(match[1]))}: not in this database, but Gitea has {where}."
                " Its number is not used again"
            )
    if highest:
        store.reserve_ids(highest)
    return lines


def _match(engine: Engine, task: Task, head: str | None, pull: dict[str, Any] | None) -> str:
    store, state = engine.store, State(task["state"])
    if pull and pull["merged"]:
        link = {"pr_number": pull["number"], "pr_url": pull["html_url"]}
        who = (pull["merged_by"] or {}).get("login", "unknown")
        if state is State.DRAFT:
            why = f"pull request #{pull['number']} for it was merged by {who} after the backup"
            store.move(task, State.CANCELLED, reason=why, **link)
            return f"cancelled this draft, because {why}"
        link["merge_sha"] = pull.get("merge_commit_sha")
        store.move(task, State.MERGED, actor=who, reason=f"merged by {who}, found in Gitea", **link)
        return f"already merged by {who}; now MERGED"
    if state is State.DRAFT:
        if head is None:
            return "draft, matches"
        return "draft here, but Gitea has its branch. Approve it, then retry to build on it"

    number = pull["number"] if pull and pull["state"] == "open" else None
    if head == task["head_sha"] and (number == task["pr_number"] or head is None):
        return f"{state}, matches"

    if head is None:
        # Its commits are gone, so nothing is left to continue from.
        updates: dict[str, Any] = {
            "base_sha": None,
            "head_sha": None,
            "spec_sha": None,
            "locked_sha": None,
            "qa_sha": None,
            "external_sha": None,
            "phase": Phase.RED,
            "next_kind": Kind.WRITE_TESTS,
        }
        why = f"Gitea does not have {task['branch']}; retry to start over"
    elif head == task["head_sha"]:
        updates = {}
        why = "its pull request is not open in Gitea; retry to continue on its branch"
    else:
        updates = _progress(engine, task, head)
        why = f"{task['branch']} is at {head[:10]} in Gitea, not at the commit in this database"
        why += "; recheck or retry to accept that commit" if number else "; retry to accept it"
    updates |= {"pr_number": number, "pr_url": pull["html_url"] if pull and number else None}
    if state in STOPPED:
        store.correct(task, why, **updates)
    else:
        store.move(task, State.BLOCKED, reason=why, **updates)
    return f"{'still ' if state in STOPPED else ''}stopped: {why}"


def _progress(engine: Engine, task: Task, head: str) -> dict[str, Any]:
    """Which step the branch had reached, from the commits ForgeZ itself made on it."""
    updates: dict[str, Any] = {"external_sha": head}
    base = task["base_sha"] or engine.workspace.remote_head(engine.config.base_branch)
    commits = engine.workspace.subjects(str(base), head)
    red = [sha for sha, subject in commits if subject.endswith(f": {VERBS[Kind.WRITE_TESTS]}")]
    if red and red[-1] != head:
        # The tests are already written, so a retry continues with the code.
        updates |= {"phase": Phase.GREEN, "next_kind": Kind.IMPLEMENT, "qa_sha": None}
        updates |= {"spec_sha": red[-1], "locked_sha": red[-1]}
    return updates


def build_engine(config: Config) -> Engine:
    token = secret(config.gitea.token_env)
    gitea = GiteaClient(config.gitea.url, config.repo, token)
    mirror = config.data_dir / "mirror.git"
    return Engine(
        config,
        Store(config.data_dir / "forgez.db"),
        gitea,
        Workspace(mirror, gitea.clone_url, config.gitea.bot_user, token),
        OmpRunner(config.omp),
        LogNotifier(),
        ThreadPoolExecutor(1),
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="controller.recovery", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("backup", "save the databases; ForgeZ may keep running"),
        ("restore", "put a backup back; stop ForgeZ first"),
        ("reconcile", "compare tasks with Gitea after a restore; stop ForgeZ first"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--config", type=Path, default=Path("project.yaml"))
        if name == "restore":
            command.add_argument("archive", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")

    with configuring():
        config = load_config(args.config)
        config.data_dir.mkdir(parents=True, exist_ok=True)
        config.data_dir.chmod(0o700)
    try:
        if args.command == "backup":
            print(backup.create(config, args.config, time.time()))
            return
        with claim(config.data_dir, "controller"), claim(config.data_dir, "discord"):
            if args.command == "restore":
                print(*backup.restore(config, args.config, args.archive, time.time()), sep="\n")
                return
            with configuring():
                engine = build_engine(config)
            try:
                lines = reconcile(engine)
            except (httpx.HTTPError, GitError) as error:
                raise SystemExit(
                    f"Gitea could not be read, so run this again when it answers: {error}"
                ) from None
            print(*(lines or ["no open tasks"]), sep="\n")
    except backup.BadBackup as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
