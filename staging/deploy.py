"""One deployment to the staging site.

Before the migration starts, a failure puts the old code back. After that it does not: old code
on a migrated database is worse, and nothing can undo what a patch did to the data. The site then
stays in maintenance mode, and the report names the backup.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import zlib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from adapters.gitea import GiteaClient
from controller.workspace import Workspace
from staging.config import StagingConfig

log = logging.getLogger("forgez.staging")

PROBE = Path(__file__).with_name("site_probe.py")
WARM_UP_SECONDS = 60
TAIL_CHARS = 1200
# All that a command of the Bench gets to see. The service's tokens are not in it.
PASSED_ENV = (
    *("PATH", "HOME", "USER", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"),
    *("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS"),
)


# Called with the name of a step, and whether the deployment can still stop without harm.
Begin = Callable[[str, bool], None]


class Failed(Exception):
    """The deployment ends here. The text is for a person."""


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Result:
    ok: bool = False
    reason: str = ""
    artifact_sha256: str = ""
    backup: str = ""
    checks: list[Check] = field(default_factory=list)
    patches: list[str] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        return asdict(self) | {"reason": self.reason[:2000], "patches": self.patches[:1000]}


class Deployment:
    def __init__(
        self,
        config: StagingConfig,
        gitea: GiteaClient,
        workspace: Workspace,
        name: str,
        begin: Begin,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """``begin`` is called before each step, and may raise ``Failed`` to stop."""
        self.config = config
        self.gitea = gitea
        self.workspace = workspace
        self.name = name
        self.begin = begin
        self.result = Result()
        self.data = config.data_dir
        self.python = config.bench / "env/bin/python"
        self.code = config.bench / "apps" / config.app
        self.record = self.data / "deployed.json"
        self.log = self.data / "logs" / f"{name}.log"
        self._http = httpx.Client(
            base_url=config.site_url,
            timeout=30,
            follow_redirects=True,
            trust_env=False,
            transport=transport,
        )

    def run(self, sha: str) -> Result:
        """Deploy one commit. It does not raise: whatever goes wrong is in the result."""
        for folder in ("artifacts", "backups", "logs", "replaced"):
            (self.data / folder).mkdir(parents=True, exist_ok=True)
        stands = "Staging was not changed"
        try:
            self.begin("checking the commit", True)
            self._check_source(sha)
            self.begin("making the artifact", True)
            artifact = self._make_artifact(sha)
            self.begin("checking the site", True)
            before = self.check_site()
            self.begin("backing up the site", True)
            self._back_up()

            self.begin("installing the code", True)
            self._maintenance("on")
            stands = "The site stays in maintenance mode, and its code may be half replaced"
            try:
                old = self._install(artifact)
            except _PutBack:
                stands = "The code from before is back, and the database was not changed"
                raise
            stands = (
                "The site stays in maintenance mode, with the new code and a database that may be"
                f" half migrated. The backup from before is {self.result.backup}"
            )
            self.begin("migrating the site", False)
            self._migrate(sha, bool(before["installed"]))
            self.begin("restarting the site", False)
            self._command(self.config.restart)
            self._maintenance("off")
            stands = "The new version is on staging"
            self.begin("checking the new version", False)
            self._check_result(before)
            self._tidy(old)
        except Failed as error:
            self.result.reason = f"{error}. {stands}"
        except Exception as error:
            log.exception("the deployment failed")
            self.result.reason = f"{type(error).__name__}: {error}. {stands}"
        else:
            self.result.ok = True
            self.result.reason = f"{sha[:10]} is on staging and passed every check there"
        return self.result

    def rebuild(self) -> None:
        """Put the deployed code into a new Bench, which may have a newer Frappe, and migrate."""
        self.log.parent.mkdir(exist_ok=True)
        site = self.config.bench / "sites" / self.config.site / "site_config.json"
        closed = json.loads(site.read_text()).get("maintenance_mode")
        try:
            if self.record.exists():
                sha = json.loads(self.record.read_text())["sha"]
                self._unpack(self._artifact(sha), self.code)
                self._list_app()
                self._prepare()
            self._bench("--site", self.config.site, "migrate")
        except BaseException:
            self._maintenance("on")
            raise
        if not closed:  # it was closed after a failed deployment, which a person has to look at
            self._maintenance("off")

    # Before anything changes

    def _check_source(self, sha: str) -> None:
        """Do not take the controller's word for it that a person merged this."""
        source = self.config.gitea
        self.workspace.fetch()
        if not self.workspace.contains(f"refs/remotes/origin/{source.base_branch}", sha):
            raise Failed(f"{sha[:10]} is not on {source.base_branch}")
        pull = self.gitea.merged_pull(sha)
        who = ((pull or {}).get("merged_by") or {}).get("login")
        if who not in source.reviewers:
            raise Failed(f"no listed reviewer merged {sha[:10]}")
        if self.record.exists():
            now = json.loads(self.record.read_text())["sha"]
            if not self.workspace.contains(sha, now):
                raise Failed(
                    f"staging is at {now[:10]}, which is not part of {sha[:10]},"
                    " and a database cannot migrate backwards"
                )

    def _artifact(self, sha: str) -> Path:
        return self.data / "artifacts" / f"{self.config.app}-{sha}.tar"

    def _make_artifact(self, sha: str) -> Path:
        """The commit as one file. The same commit always gives the same bytes."""
        final = self._artifact(sha)
        fresh = final.with_suffix(".partial")
        self.workspace.archive(sha, fresh)
        digest = _digest(fresh)
        if final.exists() and _digest(final) != digest:
            raise Failed(f"{final} was changed after it was made")
        fresh.chmod(0o444)
        fresh.replace(final)
        self.result.artifact_sha256 = digest
        return final

    def check_site(self) -> dict[str, Any]:
        """Refuse every site that a person did not mark as a staging site."""
        bench, site = self.config.bench, self.config.site
        others = [
            path.parent.name
            for path in bench.glob("sites/*/site_config.json")
            if path.parent.name != site
        ]
        if others:
            raise Failed(f"this Bench also has the site {others[0]}, which would get the new code")
        if not (bench / "sites" / site / "site_config.json").exists():
            raise Failed(f"{bench} has no site {site}")
        found = self._probe()
        if not found["is_staging"]:
            raise Failed(f"{site} is not marked as a staging site, see infra/staging/README.md")
        return found

    def _back_up(self) -> None:
        folder = self.data / "backups" / self.name
        folder.mkdir(mode=0o700)
        self._bench("--site", self.config.site, "backup", "--backup-path", str(folder))
        dumps = list(folder.glob("*-database.sql.gz"))
        if len(dumps) != 1 or not _readable(dumps[0]):
            raise Failed("the backup of the database is missing or damaged")
        self.result.backup = str(dumps[0])

    # The change itself

    def _install(self, artifact: Path) -> Path | None:
        """Swap the app's code for the artifact's. Returns where the old code is."""
        old = self.data / "replaced" / self.name if self.code.exists() else None
        listed = self.config.bench / "sites" / "apps.txt"
        apps = listed.read_text()
        with tempfile.TemporaryDirectory(dir=self.data, prefix=".new-") as scratch:
            fresh = Path(scratch, self.config.app)
            self._unpack(artifact, fresh)
            if old:
                shutil.move(self.code, old)
            try:
                shutil.move(fresh, self.code)
                self._list_app()
                self._prepare()
            except Failed as error:
                shutil.rmtree(self.code)
                listed.write_text(apps)
                try:
                    if old:
                        shutil.move(old, self.code)
                        self._prepare()
                    self._maintenance("off")
                except Failed as again:
                    raise Failed(f"{error}. Then the old version failed too: {again}") from again
                raise _PutBack(str(error)) from error
        return old

    @staticmethod
    def _unpack(artifact: Path, target: Path) -> None:
        with tarfile.open(artifact) as tar:
            tar.extractall(target, filter="data")

    def _list_app(self) -> None:
        listed = self.config.bench / "sites/apps.txt"
        apps = listed.read_text()
        if self.config.app not in apps.split():
            listed.write_text(f"{apps.rstrip()}\n{self.config.app}\n")

    def _prepare(self) -> None:
        # "bench setup requirements" does the same, but only for code that is a Git clone.
        self._command([str(self.python), "-m", "pip", "install", "--editable", str(self.code)])
        if (self.code / "package.json").exists():
            self._command(["yarn", "install", "--frozen-lockfile"], self.code)
        self._bench("build", "--production", "--app", self.config.app)

    def _maintenance(self, mode: str) -> None:
        self._bench("--site", self.config.site, "set-maintenance-mode", mode)

    def _migrate(self, sha: str, installed: bool) -> None:
        ours = self.record.exists()
        # From here on the database may be ahead of every older version.
        partial = self.record.with_suffix(".partial")
        partial.write_text(json.dumps({"sha": sha, "ours": ours}))
        partial.replace(self.record)
        if installed:
            self._bench("--site", self.config.site, "migrate")
        else:
            self._bench("--site", self.config.site, "install-app", self.config.app)

    # Afterwards

    def _check_result(self, before: dict[str, Any]) -> None:
        after = self._probe()
        self.result.patches = sorted(set(after["patches"]) - set(before["patches"]))
        pending = after["pending"]
        checks = [
            Check("App installed", bool(after["installed"]), self.config.app),
            Check("Migration complete", not pending, ", ".join(pending)[:500]),
            self._answers("/api/method/ping", WARM_UP_SECONDS),
        ]
        checks += [self._answers(path) for path in self.config.smoke_paths]
        self.result.checks = checks
        bad = [check.name for check in checks if not check.ok]
        if bad:
            raise Failed(f"these checks failed on staging: {', '.join(bad)}")

    def _answers(self, path: str, patience: float = 0) -> Check:
        until = time.monotonic() + patience
        while True:
            try:
                status = self._http.get(path).status_code
                ok, detail = status < 400, f"HTTP {status}"
            except httpx.HTTPError as error:
                ok, detail = False, str(error) or type(error).__name__
            if ok or time.monotonic() >= until:
                return Check(f"Opens {path}", ok, detail[:500])
            time.sleep(1)

    def _tidy(self, old: Path | None) -> None:
        """Delete code that came from an artifact, and old backups. Keep what a person put there."""
        if old and json.loads(self.record.read_text())["ours"]:
            shutil.rmtree(old)
        backups = sorted((self.data / "backups").iterdir(), key=lambda path: path.stat().st_mtime)
        for folder in backups[: -self.config.keep_backups]:
            shutil.rmtree(folder)

    # Commands

    def _probe(self) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as scratch:
            output = Path(scratch, "probe.json")
            self._command(
                [str(self.python), str(PROBE), self.config.site, self.config.app, str(output)],
                self.config.bench / "sites",
            )
            return json.loads(output.read_text())

    def _bench(self, *args: str) -> None:
        self._command(["bench", *args])

    def _command(self, command: list[str], folder: Path | None = None) -> None:
        limit = self.config.step_minutes * 60
        with self.log.open("a+", errors="replace") as out:
            print(f"$ {' '.join(command)}", file=out, flush=True)
            start = out.tell()
            process = subprocess.Popen(
                command,
                cwd=folder or self.config.bench,
                env={name: os.environ[name] for name in PASSED_ENV if name in os.environ},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                status = process.wait(limit)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise Failed(
                    f"`{' '.join(command[:5])}` ran longer than {limit // 60} minutes"
                ) from None
            if status:
                out.seek(start)
                said = out.read()[-TAIL_CHARS:].strip()
                raise Failed(f"`{' '.join(command[:5])}` failed: {said or f'status {status}'}")


class _PutBack(Failed):
    """The installation failed, and the code from before is in place again."""


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _readable(dump: Path) -> bool:
    """The archive is whole, and there is something in it."""
    size = 0
    try:
        with gzip.open(dump) as file:
            while chunk := file.read(1 << 20):
                size += len(chunk)
    except (OSError, EOFError, zlib.error):
        return False
    return size > 0
