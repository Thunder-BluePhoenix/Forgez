"""Adding a project: its files, and the services that use them."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

from controller.config import load_config
from controller.new_project import read_env

ROOT = Path(__file__).parent.parent
UNITS = ROOT / "infra/host"


def add(folder: Path, name: str, *more: str) -> subprocess.CompletedProcess[str]:
    source = folder / "project.yaml"
    if not source.exists():
        text = (ROOT / "project.yaml").read_text()
        text, found = re.subn(r"^knowledge:\n(?:[ #].*\n)*", "", text, flags=re.MULTILINE)
        assert found
        text += "\nknowledge: {folders: [{name: private, path: /srv/first}]}"
        source.write_text(f"{text}\nagent_slots: slots\nrelease: {{checks: [CI]}}\n")
        (folder / "controller.env").write_text(
            "GITEA_BOT_TOKEN=its-own\nGITEA_WEBHOOK_SECRET=its-own\n"
            "FORGEZ_TOKEN_RAHUL=mine\nANTHROPIC_API_KEY=key\n"
        )
    return subprocess.run(
        [sys.executable, "-m", "controller.new_project", name, "--repo", f"products/{name}"]
        + ["--from", str(source), "--into", str(folder / "projects"), *more],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def test_a_project_gets_a_place_and_secrets_of_its_own(tmp_path: Path) -> None:
    done = add(tmp_path, "yms-wms", "--monthly-budget", "40")
    assert done.returncode == 0, done.stderr
    folder = tmp_path / "projects/yms-wms"
    config = load_config(folder / "project.yaml")
    first = load_config(tmp_path / "project.yaml")
    assert (config.project, config.repo) == ("yms-wms", "products/yms-wms")
    assert config.data_dir == Path("/var/lib/forgez-yms-wms/data")
    assert config.backups and config.backups.dir == Path("/var/backups/forgez-yms-wms")
    assert config.gitea.bot_user == "yms-wms-bot"
    assert config.limits.max_cost_per_month_usd == 40
    assert config.agent_slots == first.agent_slots == tmp_path / "slots"
    assert first.release and config.release is None
    assert first.knowledge and first.knowledge.folders
    assert config.knowledge and not config.knowledge.folders
    assert config.models == first.models and config.required_checks == first.required_checks

    env = read_env(folder / "controller.env")
    assert (folder / "controller.env").stat().st_mode & 0o777 == 0o600
    assert env["GITEA_BOT_TOKEN"] == "" and len(env["GITEA_WEBHOOK_SECRET"]) == 64
    assert (env["FORGEZ_TOKEN_RAHUL"], env["ANTHROPIC_API_KEY"]) == ("mine", "key")
    assert "fill in: GITEA_BOT_TOKEN, OPENAI_API_KEY" in done.stdout
    assert env["GITEA_WEBHOOK_SECRET"] not in done.stdout and "mine" not in done.stdout

    assert add(tmp_path, "adhyayan").returncode == 0
    ports = [
        read_env(tmp_path / f"projects/{name}/controller.env")["FORGEZ_PORT"]
        for name in ("yms-wms", "adhyayan")
    ]
    assert ports == ["8081", "8082"]


def test_nothing_that_exists_is_replaced(tmp_path: Path) -> None:
    assert add(tmp_path, "adhyayan").returncode == 0
    before = (tmp_path / "projects/adhyayan/controller.env").read_text()
    assert "exists already" in add(tmp_path, "adhyayan").stderr
    assert (tmp_path / "projects/adhyayan/controller.env").read_text() == before
    (tmp_path / "app").mkdir()
    assert "exists already" in add(tmp_path, "other", "--app", str(tmp_path / "app")).stderr
    assert not (tmp_path / "projects/other").exists()


@pytest.mark.parametrize("name", ["Adhyayan", "../up", "a--b", "-a", "a" * 25, "runner"])
def test_unusable_names_are_refused(tmp_path: Path, name: str) -> None:
    assert add(tmp_path, f"./{name}" if name.startswith("-") else name).returncode == 2
    assert not (tmp_path / "projects").exists()


def test_the_new_app_is_a_renamed_template(tmp_path: Path) -> None:
    app = tmp_path / "app"
    done = add(tmp_path, "yms-wms", "--app", str(app))
    assert done.returncode == 0, done.stderr
    files = [path for path in app.rglob("*") if path.is_file()]
    everything = "\n".join(f"{path}\n{path.read_text()}" for path in files).lower()
    assert "pilot" not in everything and "synthetic" not in everything
    assert (app / "yms_wms/yms_wms/__init__.py").exists()
    assert (app / "yms_wms/modules.txt").read_text().strip() == "Yms Wms"
    assert "FORGEZ_APP: yms_wms" in (app / ".gitea/workflows/bench.yml").read_text()


@pytest.mark.parametrize("unit", ["controller.service", "discord.service", "backup.service"])
def test_services_of_a_project_differ_only_in_their_place(unit: str) -> None:
    name, _, kind = unit.partition(".")
    one = (UNITS / f"forgez-{unit}").read_text()
    many = (UNITS / f"forgez-{name}@.{kind}").read_text()
    for new, old in (
        (" for %i\n", "\n"),
        (" --port ${FORGEZ_PORT}", ""),
        ("/projects/%i/", "/"),
        ("-%i", ""),
        ("@%i", ""),
    ):
        many = many.replace(new, old)
    assert many == one
