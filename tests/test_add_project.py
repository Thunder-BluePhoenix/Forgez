"""What "forgez project add" and the staging site decide. The machine itself is not touched."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from controller.config import Config
from controller.new_project import new_app, read_env
from forgez_setup import forge, projects, settings, staging
from forgez_setup.host import SetupError
from forgez_setup.projects import Project, Wanted
from staging.config import StagingConfig

ROOT = Path(__file__).parent.parent


@pytest.fixture
def first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    """A machine that the setup command finished, without its services."""
    monkeypatch.setattr(projects, "ETC", tmp_path)
    monkeypatch.setattr(projects, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(staging, "FOLDER", tmp_path / "staging")
    monkeypatch.setattr("forgez_setup.host.busy", lambda *_: False)
    text = settings.new_project((ROOT / "project.yaml").read_text(), "asha")
    text = text.replace("# agent_slots:", "agent_slots:")
    (tmp_path / "project.yaml").write_text(text)
    settings.save_env(
        tmp_path / "controller.env",
        GITEA_BOT_TOKEN="its-own",
        FORGEZ_TOKEN_ASHA="mine",
        ANTHROPIC_API_KEY="key",
    )
    return Project("forge-pilot", first=True)


def test_a_product_needs_only_a_name(first: Project) -> None:
    made = projects.create(Wanted("yms-wms"), first)
    config = made.config()
    assert (config.project, config.repo) == ("yms-wms", "products/yms-wms")
    assert (made.app, made.port, made.user) == ("yms_wms", 8081, "forgez-yms-wms")
    assert not made.erpnext and made.by_setup
    assert [p.name for p in projects.others()] == ["yms-wms"]
    # The project's own user reads the config, and nobody but root the secrets.
    assert made.folder.stat().st_mode & 0o555 == 0o555
    assert made.env.stat().st_mode & 0o777 == 0o600
    assert not list(first.folder.glob(".new-project-*"))


def test_the_same_command_again_goes_on(first: Project) -> None:
    wanted = Wanted("shop", repo="team/shop", erpnext=True, monthly=40)
    made = projects.create(wanted, first)
    before = made.env.read_text()
    assert projects.create(wanted, first) == made == projects.create(Wanted("shop"), first)
    assert made.env.read_text() == before and made.erpnext
    for other in (
        replace(wanted, repo="team/other"),
        replace(wanted, monthly=50),
        replace(wanted, app="other"),
        replace(wanted, branch="develop"),
    ):
        with pytest.raises(SetupError, match="Nothing was changed"):
            projects.create(other, first)


@pytest.mark.parametrize(
    ("wanted", "why"),
    [
        (Wanted("Shop"), "cannot be"),
        (Wanted("staging"), "cannot be"),
        (Wanted("forge-pilot"), "cannot be"),
        (Wanted("shop", repo="products/Forge-Pilot"), "belongs to forge-pilot"),
        (Wanted("shop", repo="no-organization"), "valid project"),
        (Wanted("shop", app="../shop"), "Frappe app"),
        (Wanted("shop", monthly=1), "no task could start"),
    ],
)
def test_what_cannot_work_is_refused_and_leaves_nothing(
    first: Project, wanted: Wanted, why: str
) -> None:
    with pytest.raises(SetupError, match=why):
        projects.create(wanted, first)
    assert not list(projects.others())


def test_a_project_made_by_hand_is_left_alone(first: Project) -> None:
    (first.folder / "projects/shop").mkdir(parents=True)
    with pytest.raises(SetupError, match="by hand"):
        projects.create(Wanted("shop"), first)


def test_a_project_takes_only_the_keys_it_lacks(first: Project) -> None:
    made = projects.create(Wanted("shop"), first)
    settings.save_env(made.env, ANTHROPIC_API_KEY="its-own-key")
    settings.save_env(first.env, OPENAI_API_KEY="new", ANTHROPIC_API_KEY="changed")
    projects.fill_keys(made, first)
    env = read_env(made.env)
    assert (env["OPENAI_API_KEY"], env["ANTHROPIC_API_KEY"]) == ("new", "its-own-key")


def test_an_erpnext_app_asks_for_erpnext(tmp_path: Path) -> None:
    new_app("shop", tmp_path / "app", "develop", erpnext=True)
    assert 'required_apps = ["erpnext"]' in (tmp_path / "app/shop/hooks.py").read_text()
    workflow = yaml.safe_load((tmp_path / "app" / forge.WORKFLOW).read_text())
    assert workflow[True]["push"]["branches"] == ["develop"]  # YAML reads "on" as true


def with_release(project: Project) -> Config:
    block = staging.release_block(project.config(), staging.url(project))
    text = settings.set_section(project.config_file.read_text(), "release", block)
    again = settings.set_section(text, "release", block)
    assert again == text and text.count("\nrelease:") == 1 and "# release:" not in text
    return settings.check_project(text)


def test_a_release_waits_for_the_checks_that_the_workflow_runs(first: Project) -> None:
    made = projects.create(Wanted("shop"), first)
    workflow = yaml.safe_load((ROOT / "templates/forge-pilot" / forge.WORKFLOW).read_text())
    for project, port in ((first, 3100), (made, 3101)):
        release = with_release(project).release
        assert release and release.staging_url == f"http://localhost:{port}"
        checks = {f"{workflow['name']} / {job} (push)" for job in workflow["jobs"]}
        assert {*release.checks, *release.infra_checks} == checks


def test_the_staging_config_keeps_a_persons_changes(first: Project) -> None:
    text = staging.service_config(first, "http://172.17.0.1:3001")
    config = StagingConfig.model_validate(yaml.safe_load(text))
    assert config.gitea.user == "forge-pilot-staging" and config.gitea.reviewers == ["asha"]
    assert config.app == "forge_pilot" and config.site_url == "http://localhost:3100"

    edited = yaml.safe_load(text) | {"smoke_paths": ["/login", "/shop"], "keep_backups": 3}
    text = staging.service_config(first, "http://172.18.0.1:3001", yaml.safe_dump(edited))
    config = StagingConfig.model_validate(yaml.safe_load(text))
    assert config.smoke_paths == ["/login", "/shop"] and config.keep_backups == 3
    assert config.gitea.url == "http://172.18.0.1:3001"


def test_a_staging_site_set_up_by_hand_is_left_alone(first: Project) -> None:
    block = staging.release_block(first.config(), "https://staging.example.com")
    first.config_file.write_text(f"{first.config_file.read_text()}\n{block}")
    with pytest.raises(SetupError, match="written by hand"):
        staging.prepare(first)


@pytest.mark.parametrize("named", [lambda p: p.unit("runner"), lambda p: p.unit("controller")])
def test_each_service_has_a_unit(first: Project, named: Callable[[Project], str]) -> None:
    for project in (first, Project("shop")):
        name = named(project).replace("@shop", "@")
        assert (ROOT / f"infra/host/{name}.service").exists()


def test_the_runner_of_a_project_differs_only_in_its_place() -> None:
    one = (ROOT / "infra/host/forgez-runner.service").read_text().splitlines()
    many = (ROOT / "infra/host/forgez-runner@.service").read_text().splitlines()
    differ = {line.split("=")[0] for line in set(one) ^ set(many) if not line.startswith("#")}
    assert differ == {
        *("Description", "WorkingDirectory", "Environment"),
        *("EnvironmentFile", "ExecStart", "StateDirectory"),
    }


def test_the_staging_container_is_built_from_what_its_label_covers() -> None:
    text = (ROOT / "infra/staging/site/Containerfile").read_text()
    copied = [line.split()[1].rstrip("/") for line in text.splitlines() if line.startswith("COPY")]
    assert set(copied) <= set(staging.SOURCES)
