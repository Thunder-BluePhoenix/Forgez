"""Git plumbing that never trusts the agent's checkout.

The agent gets a throwaway repository with no remote and no credentials. The
controller reads only the files back out of it, and builds and pushes the
commit from its own mirror. Hooks, config or commits the agent leaves in its
``.git`` directory therefore have no effect.
"""

from __future__ import annotations

import base64
import os
import subprocess
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path

from controller.policy import Change, matches

BOT_NAME = "ForgeZ"


class GitError(Exception):
    pass


class Workspace:
    def __init__(self, mirror: Path, clone_url: str, user: str, token: str) -> None:
        self.mirror = mirror
        self.clone_url = clone_url
        self._lock = threading.RLock()
        basic = base64.b64encode(f"{user}:{token}".encode()).decode()
        # Passed in the environment, because arguments show up in process lists.
        self._auth = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        }
        self._email = f"{user}@forgez.invalid"

    def _git(
        self,
        *args: str,
        auth: bool = False,
        git_dir: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        full_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.mirror),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_DIR": str(git_dir or self.mirror),
            "GIT_AUTHOR_NAME": BOT_NAME,
            "GIT_AUTHOR_EMAIL": self._email,
            "GIT_COMMITTER_NAME": BOT_NAME,
            "GIT_COMMITTER_EMAIL": self._email,
            **(self._auth if auth else {}),
            **(env or {}),
        }
        for name in ("SSL_CERT_FILE", "GIT_SSL_CAINFO"):
            if name in os.environ:
                full_env[name] = os.environ[name]
        done = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
            env=full_env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if done.returncode:
            raise GitError(f"git {args[0]} failed: {done.stderr.strip()[-2000:]}")
        return done.stdout

    def fetch(self) -> None:
        with self._lock:
            if not (self.mirror / "HEAD").exists():
                self.mirror.mkdir(parents=True, exist_ok=True)
                self._git("init", "-q", "--bare")
                self._git("config", "gc.auto", "0")
                self._git("config", "uploadpack.allowAnySHA1InWant", "true")
            self._git(
                "fetch",
                "-q",
                "--prune",
                "--no-tags",
                self.clone_url,
                "+refs/heads/*:refs/remotes/origin/*",
                auth=True,
            )

    def remote_head(self, branch: str) -> str | None:
        return self.remote_heads(branch).get(branch)

    def remote_heads(self, pattern: str) -> dict[str, str]:
        """Branches that match a Git ref pattern, with their commits."""
        found = {}
        refs = f"refs/heads/{pattern}"
        for line in self._git("ls-remote", self.clone_url, refs, auth=True).splitlines():
            sha, _, name = line.partition("\t")
            found[name.removeprefix("refs/heads/")] = sha
        return found

    def subjects(self, base: str, head: str) -> list[tuple[str, str]]:
        """The first line of each commit after ``base``, oldest first."""
        log = self._git("log", "--reverse", "--format=%H%x09%s", f"{base}..{head}")
        return [(sha, text) for sha, _, text in (x.partition("\t") for x in log.splitlines())]

    def log(self, base: str | None, head: str, limit: int) -> list[tuple[str, str]]:
        """The first lines of the newest commits up to ``head`` that ``base`` lacks."""
        span = f"{base}..{head}" if base else head
        log = self._git("log", f"--max-count={limit}", "--format=%H%x09%s", span)
        return [(sha, text) for sha, _, text in (x.partition("\t") for x in log.splitlines())]

    def contains(self, newer: str, older: str) -> bool:
        """Whether ``older`` is ``newer`` or one of the commits before it."""
        try:
            self._git("merge-base", "--is-ancestor", older, newer)
        except GitError:  # also when the history was rewritten and one of them is gone
            return False
        return True

    def archive(self, sha: str, target: Path) -> None:
        """The files of a commit as one tar file."""
        self._git("archive", "--format=tar", f"--output={target}", sha)

    def checkout(self, sha: str, branch: str, dest: Path) -> None:
        dest.mkdir(parents=True)
        inner, tree = dest / ".git", {"GIT_WORK_TREE": str(dest)}
        self._git("init", "-q", git_dir=inner, env=tree)
        self._git("fetch", "-q", "--no-tags", str(self.mirror), sha, git_dir=inner, env=tree)
        self._git("checkout", "-q", "-B", branch, "FETCH_HEAD", git_dir=inner, env=tree)

    def snapshot(self, workdir: Path, parent: str) -> str:
        """Write the working files as a tree in the mirror and return its ID."""
        if workdir.is_symlink() or not workdir.is_dir():
            raise GitError("the checkout directory was replaced")
        with tempfile.TemporaryDirectory() as scratch:
            env = {"GIT_INDEX_FILE": f"{scratch}/index", "GIT_WORK_TREE": str(workdir)}
            self._git("read-tree", parent, env=env)
            self._git("-C", str(workdir), "add", "-A", ".", env=env)
            return self._git("write-tree", env=env).strip()

    def changes(self, parent: str, tree: str) -> list[Change]:
        raw = self._git("diff-tree", "-r", "-z", "--raw", "--no-renames", parent, tree)
        fields = raw.split("\0")[:-1]
        found = []
        for meta, path in zip(fields[::2], fields[1::2], strict=True):
            _, mode, _, _, status = meta.split()
            found.append(Change(mode=mode, status=status, path=path))
        return found

    def locked_files(self, treeish: str, patterns: Iterable[str]) -> dict[str, str]:
        """Map each test file in a commit or tree to its mode and content ID."""
        patterns = tuple(patterns)
        found = {}
        for entry in self._git("ls-tree", "-r", "-z", treeish).split("\0")[:-1]:
            meta, _, path = entry.partition("\t")
            if matches(path, patterns):
                found[path] = meta
        return found

    def commit(self, tree: str, parent: str, message: str) -> str:
        return self._git("commit-tree", tree, "-p", parent, "-m", message).strip()

    def push(self, sha: str, branch: str, expected: str | None) -> None:
        """Push only if the remote branch is still where we last saw it."""
        ref = f"refs/heads/{branch}"
        self._git(
            "push",
            "-q",
            f"--force-with-lease={ref}:{expected or ''}",
            self.clone_url,
            f"{sha}:{ref}",
            auth=True,
        )
