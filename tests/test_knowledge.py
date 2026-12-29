"""What agents can look up: the right version, the right reader, linked, and without secrets."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from controller.api import create_app
from controller.config import Config, load_config
from controller.knowledge import Index, ItemKind
from controller.passages import cut, parse_python, python_uses
from controller.screen import find_secret, secret_file
from tests.conftest import (
    GREEN,
    NOT_MET,
    Factory,
    answer,
    git,
    to_green,
    to_review,
    write,
)

ROLES = ("lead", "test_writer", "developer", "qa")
FAKE_KEY = "sk-" + "a1b2c3d4" * 5


class Project:
    """A factory with knowledge on, a folder of documents and a person's own clone."""

    def __init__(self, tmp_path: Path, **folder: Any) -> None:
        self.factory = Factory(tmp_path)
        self.docs = tmp_path / "docs"
        write("rounding.md", "# Rounding\n\nTax is rounded half even, per line.\n")(self.docs)
        self.configure(folders=[{"name": "accounting", "path": self.docs, **folder}])
        self.clone = tmp_path / "seed"

    def configure(self, **knowledge: Any) -> None:
        data = self.factory.config.model_dump() | {"knowledge": knowledge}
        self.factory.config = Config.model_validate(data)
        self.factory.restart()

    def commit(self, path: str, text: str, message: str = "a person's commit") -> str:
        git(self.clone, "fetch", "-q", str(self.factory.remote), "main")
        git(self.clone, "reset", "-q", "--hard", "FETCH_HEAD")
        write(path, text)(self.clone)
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-qm", message)
        return self.push()

    def push(self) -> str:
        git(self.clone, "push", "-q", str(self.factory.remote), "HEAD:main")
        return git(self.clone, "rev-parse", "HEAD")

    def merge(self, how: str = "merge") -> str:
        """Merge the first task's branch the way Gitea's buttons do."""
        pull = self.factory.gitea.pulls[0]
        git(self.clone, "fetch", "-q", str(self.factory.remote), "main", pull["head"]["ref"])
        git(self.clone, "reset", "-q", "--hard", git(self.clone, "rev-parse", "FETCH_HEAD"))
        branch = git(self.factory.remote, "rev-parse", pull["head"]["ref"])
        if how == "merge":
            git(self.clone, "merge", "-q", "--no-ff", "-m", "Merge", branch)
        elif how == "squash":
            git(self.clone, "merge", "-q", "--squash", branch)
            git(self.clone, "commit", "-qm", "Squashed")
        else:
            git(self.clone, "cherry-pick", f"HEAD..{branch}")
        sha = self.push()
        head = git(self.factory.remote, "rev-parse", pull["head"]["ref"])
        git(self.factory.remote, "branch", "-D", pull["head"]["ref"])
        pull |= {"merged": True, "merged_by": {"login": "rahul"}, "merge_commit_sha": sha}
        pull["head"]["sha"] = head
        assert self.factory.tick()["state"] == "MERGED"
        return sha

    def index(self, commit: str | None = None, role: str = "developer") -> Index:
        workspace = self.factory.workspace
        workspace.fetch()
        commit = commit or workspace.remote_head("main")
        assert commit
        return self.factory.engine.knowledge.for_role(commit, role)


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


# Links and lineage


@pytest.mark.parametrize("how", ["merge", "squash", "rebase"])
def test_a_merged_task_is_linked_to_its_code_and_tests(project: Project, how: str) -> None:
    project.commit("README.txt", "moves main on, so that a rebase makes new commits")
    to_review(project.factory)
    project.commit("other.py", "x = 1\n")
    sha = project.merge(how)
    index = project.index()
    item = index.items["FZ-001"]
    assert item.source.startswith("approved by rahul, merged by rahul on 1970-01-1")
    assert sha[:10] in item.source
    assert index.links["FZ-001"] == {
        "changed": ["repo:app.py"],
        "tested by": ["repo:tests/test_name.py"],
    }
    assert index.links["repo:app.py"]["changed by"] == ["FZ-001"]
    for text in ("Blank is rejected", "start with whitespace", "tried ' '", "- app.py"):
        assert text in item.text


def test_decisions_are_kept_with_their_requirement(project: Project) -> None:
    factory = project.factory
    factory.runner.qa_steps = [NOT_MET, answer({"findings": [_met()]})]
    ruling = answer({"decision": "return_to_qa", "message": "Blank means the empty string"})
    factory.runner.lead_steps = [factory.runner.lead_steps[0], ruling]
    to_green(factory)
    factory.ci("success")
    for _ in range(4):
        factory.tick()
    assert factory.task["state"] == "REVIEW_PENDING"
    project.merge()
    text = project.index().items["FZ-001"].text
    assert "Decision: the lead's rulings" in text and "Blank means the empty string" in text


def _met() -> dict[str, Any]:
    return {"criterion": 1, "result": "met", "evidence": "tried it"}


def test_imports_dotted_names_and_mentions_become_links(project: Project) -> None:
    project.commit("shop/__init__.py", "")
    project.commit("shop/tax.py", "def total(): ...\n")
    project.commit("shop/hooks.py", 'daily = ["shop.tax.total", "no.such.name"]\n')
    project.commit("shop/cart.py", "from . import tax\nimport os\n")
    project.commit("tests/test_tax.py", "from shop.tax import total\n")
    project.commit("docs/tax.md", "See `shop/tax.py` and FZ-999.\n")
    links = project.index().links["repo:shop/tax.py"]
    assert links["tested by"] == ["repo:tests/test_tax.py"]
    assert sorted(links["used by"]) == ["repo:shop/cart.py", "repo:shop/hooks.py"]
    assert links["mentioned in"] == ["repo:docs/tax.md"]


def test_relative_imports_and_src_layouts_resolve() -> None:
    files = {"src/a/b.py", "src/a/c/__init__.py", "src/a/c/d.py", "src/a/e.py"}

    def uses(path: str, code: str) -> set[str]:
        module = parse_python(code)
        assert module
        return python_uses(module, path, files.__contains__)

    assert uses("src/a/c/d.py", "from ..b import x") == {"src/a/b.py"}
    assert uses("src/a/c/d.py", "from .. import b, e") == {"src/a/b.py", "src/a/e.py"}
    assert uses("t.py", "import a.c.d") == {"src/a/c/d.py"}
    assert uses("t.py", "from a.c import missing") == {"src/a/c/__init__.py"}
    assert parse_python("def broken(") is None


# Versions


def test_an_older_commit_does_not_know_later_work(project: Project) -> None:
    before = project.commit("note.md", "old words\n")
    to_review(project.factory)
    project.merge()
    project.commit("note.md", "new words\n")
    old, new = project.index(before), project.index()
    assert "FZ-001" in new.items and "FZ-001" not in old.items
    assert old.items["repo:note.md"].text == "old words\n"
    assert [h.item.id for h in new.search("old words", ItemKind.DOCUMENT)] == ["repo:note.md"]


def test_work_that_is_not_merged_is_not_knowledge(project: Project) -> None:
    to_review(project.factory)
    index = project.index()
    assert "FZ-001" not in index.items
    assert "repo:tests/test_name.py" not in index.items


def test_a_revert_is_shown_until_it_is_itself_reverted(project: Project) -> None:
    to_review(project.factory)
    sha = project.merge("squash")
    git(project.clone, "revert", "--no-edit", sha)
    undo = project.push()
    item = project.index().items["FZ-001"]
    assert f"taken back by {undo[:10]}" in item.source and "The code no longer has it" in item.text
    assert "tests/test_name.py (not in this version)" in item.text
    git(project.clone, "revert", "--no-edit", undo)
    project.push()
    assert "taken back" not in project.index().items["FZ-001"].source


def test_a_task_merged_before_the_update_is_found_by_its_branch(project: Project) -> None:
    to_review(project.factory)
    project.merge()
    with project.factory.store._tx() as db:
        db.execute("UPDATE tasks SET merge_sha=NULL")
    assert project.index().links["FZ-001"]["changed"] == ["repo:app.py"]
    with project.factory.store._tx() as db:
        db.execute("UPDATE tasks SET head_sha=?", ("0" * 40,))
    project.factory.store.note(1, "t", "so that the index is made again")
    index = project.index()
    assert "FZ-001" not in index.items
    assert [one.why for one in index.left_out] == ["its merge commit is unknown"]


# Access


def test_a_folder_reaches_only_its_roles(tmp_path: Path) -> None:
    project = Project(tmp_path, roles=["lead", "developer"])
    seen = {role: "accounting:rounding.md" in project.index(role=role).items for role in ROLES}
    assert seen == {"lead": True, "test_writer": False, "developer": True, "qa": False}


def test_people_need_work_access_and_the_folders_own(tmp_path: Path) -> None:
    project = Project(tmp_path, access="approve")
    factory = project.factory
    operators = {
        "rahul": "A",
        "worker": {"token_env": "B", "access": "work"},
        "guest": {"token_env": "C", "access": "read"},
    }
    config = Config.model_validate(factory.config.model_dump() | {"operators": operators})
    tokens = {name: name for name in operators}
    http = TestClient(create_app(config, factory.store, factory.engine, "s", tokens))

    def get(who: str, path: str) -> Any:
        return http.get(path, headers={"Authorization": f"Bearer {who}"})

    assert get("guest", "/knowledge").status_code == 403
    assert get("rahul", "/knowledge").json()["items"]["document"] == 1
    assert "document" not in get("worker", "/knowledge").json()["items"]
    path = "/knowledge/items/accounting:rounding.md"
    assert get("worker", path).status_code == 404
    found = get("rahul", path).json()
    assert "half even" in found["text"] and found["source"].startswith("folder accounting, sha256")
    hits = get("rahul", "/knowledge/search?q=round+tax").json()["hits"]
    assert hits[0]["id"] == "accounting:rounding.md" and hits[0]["heading"] == "Rounding"
    assert get("worker", "/knowledge/search?q=round+tax").json()["hits"] == []
    assert get("rahul", "/knowledge/search?q=%22%20OR%20(*").status_code == 200
    factory.config = config.model_copy(update={"knowledge": None})
    http = TestClient(create_app(factory.config, factory.store, factory.engine, "s", tokens))
    assert get("rahul", "/knowledge").status_code == 404


def test_links_in_a_folder_do_not_lead_out_of_it(project: Project, tmp_path: Path) -> None:
    write("private.md", "elsewhere\n")(tmp_path)
    (project.docs / "link.md").symlink_to(tmp_path / "private.md")
    (project.docs / "dir").symlink_to(tmp_path)
    ids = [name for name in project.index().items if name.startswith("accounting:")]
    assert ids == ["accounting:rounding.md"]


def test_a_changed_document_is_read_again(project: Project) -> None:
    project.index()
    write("rounding.md", "Tax is rounded up now.\n")(project.docs)
    assert "rounded up" in project.index().items["accounting:rounding.md"].text


# Secrets


def test_files_with_secrets_are_left_out_and_reported(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITEA_BOT_TOKEN", "plain-words-only")
    project.commit("settings.py", f'x = 1\nkey = "{FAKE_KEY}"\n')
    project.commit("notes.md", "the bot uses plain-words-only\n")
    project.commit("sites/site_config.json", "{}")
    write("vpn.pem", "x")(project.docs)
    write("scan.bin", "a\0b")(project.docs)
    index = project.index()
    left_out = {one.item: one.why for one in index.left_out}
    assert left_out == {
        "repo:settings.py": "it may hold a model provider's key on line 2",
        "repo:notes.md": "it may hold one of ForgeZ's own secrets on line 1",
        "repo:sites/site_config.json": "files with this name hold secrets",
        "accounting:vpn.pem": "files with this name hold secrets",
        "accounting:scan.bin": "it is not a text file",
    }
    assert not left_out.keys() & index.items.keys()
    assert not index.search("plain words") and FAKE_KEY not in json.dumps(list(left_out.values()))


def test_a_secret_in_a_task_keeps_the_whole_task_out(project: Project) -> None:
    project.factory.runner.lead_steps = [
        answer(
            {
                "decision": "ready",
                "message": f"use {FAKE_KEY} to call the service",
                "files": ["app.py"],
            }
        )
    ]
    to_review(project.factory)
    project.merge()
    index = project.index()
    assert "FZ-001" not in index.items and index.left_out[0].item == "FZ-001"


@pytest.mark.parametrize(
    "text",
    [
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "id: AKIA" + "ABCDEFGH12345678",
        "ghp_" + "a1" * 18,
        "xoxb-" + "1234567890-abc",
        "postgres://app:hunter22@db/app",
        "DB_PASSWORD=" + "a1b2c3d4e5f6a7b8c9d0",
        '"encryption_key": "' + "kQ3vT9xW2mZ7" + '"',
        "eyJhbGciOiJI" + ".eyJzdWIiOiIx" + ".SflKxwRJSMeKKF2QT4",
    ],
)
def test_secrets_are_recognised(text: str) -> None:
    assert find_secret(f"first\n{text}\n", []) is not None


@pytest.mark.parametrize(
    "text",
    [
        "token = get_token(request)",
        'password = "admin"',
        "api_key: ${API_KEY}",
        "postgres://user:<password>@host/db",
        "https://example.com:8080/a@b",
        "token_env: GITEA_BOT_TOKEN",
        "secret = frappe.get_doc('Token', name).insert()",
        "commit 0123456789abcdef0123456789abcdef01234567",
    ],
)
def test_ordinary_code_is_not_taken_for_a_secret(text: str) -> None:
    assert find_secret(text, []) is None


def test_names_of_secret_files() -> None:
    assert all(map(secret_file, (".env", "a/.env.local", "x/ID_RSA", "certs/site.pem")))
    assert not any(map(secret_file, ("environment.py", "a/keys.py", "credentials_test.py")))


# Search


def test_passages_follow_headings_and_definitions() -> None:
    found = cut("intro\n# One\na\n```\n# not one\n```\n## Two\nb", ".md")
    assert [(p.heading, p.first, p.last) for p in found] == [
        ("", 1, 1),
        ("One", 2, 6),
        ("Two", 7, 8),
    ]
    code = "import os\n\n@cache\ndef first():\n    pass\n\nclass Second:\n    pass\n"
    found = cut(code, ".py", parse_python(code))
    assert [(p.heading, p.first) for p in found] == [("", 1), ("first", 3), ("Second", 7)]
    assert [(p.first, p.last) for p in cut("x\n" * 100, ".js")] == [(1, 80), (81, 101)]


def test_search_finds_parts_of_names_and_what_is_linked(project: Project) -> None:
    project.commit("ledger.py", "class LedgerEntry:\n    def postAll(self): ...\n")
    project.commit("tests/test_books.py", "import ledger\n")
    hits = project.index().search("entries")
    assert [hit.item.id for hit in hits] == ["repo:ledger.py", "repo:tests/test_books.py"]
    assert hits[0].lines == (1, 3)
    assert hits[1].because == "repo:ledger.py is tested by it"
    assert project.index().search("!!") == []


# What an agent gets


def test_an_agent_gets_files_beside_its_checkout(project: Project) -> None:
    factory = project.factory
    to_review(factory)
    project.merge()
    seen: dict[str, str] = {}

    def look(role: str) -> Callable[[Path], None]:
        def step(workdir: Path) -> None:
            shelf = workdir.with_name(workdir.name + ".knowledge")
            files = (p for p in shelf.rglob("*") if p.is_file())
            seen.update({f"{role}/{p.relative_to(shelf)}": p.read_text() for p in files})

        return step

    ready = answer({"decision": "ready", "message": "go", "files": ["app.py"]}, look("lead"))
    factory.runner.lead_steps = [ready]
    factory.runner.steps = [lambda w: (look("writer")(w), write("tests/test_b.py", "1")(w))[1]]
    task = factory.store.create_task(
        "pilot", "Normalize names again", "Trim tabs in names", ["Tabs go"], 1.0, "rahul"
    )
    factory.store.approve(task["id"], task["revision"], "rahul")
    factory.tick()
    assert "Blank is rejected" in seen["lead/requirements/FZ-001.md"]
    assert "half even" in seen["writer/documents/accounting/rounding.md"]
    assert "app.py | changed by FZ-001" in seen["lead/links.md"]
    spec = factory.runner.lead_specs[-1]
    shelf = factory.config.data_dir / "work" / "FZ-002-1.knowledge"
    assert spec.read_only == (shelf,) and not shelf.exists()
    assert f"- {shelf}/requirements/FZ-001.md: requirement; Normalize names" in spec.prompt
    kept = (factory.config.data_dir / "runs" / "FZ-002-1" / "knowledge.md").read_text()
    assert kept in spec.prompt
    head = factory.store.task(2)["head_sha"]
    assert not [c for c in factory.workspace.changes(f"{head}^", head) if "knowledge" in c.path]


def test_a_run_goes_on_without_knowledge_and_people_are_told(project: Project) -> None:
    factory = project.factory
    (project.docs / "rounding.md").unlink()
    project.docs.rmdir()
    to_green(factory, GREEN)
    assert factory.runner.lead_specs[0].read_only == ()
    assert "<knowledge>" not in factory.runner.lead_specs[0].prompt
    assert "not at" in factory.engine.troubles["knowledge"].error


def test_it_is_off_unless_the_config_has_it(factory: Factory) -> None:
    to_green(factory)
    assert all("<knowledge>" not in spec.prompt for spec in factory.runner.specs)


def test_folders_are_checked_when_the_config_is_read(project: Project, tmp_path: Path) -> None:
    data = json.loads(project.factory.config.model_dump_json(exclude={"discord", "backups"}))
    data["data_dir"] = "var"
    path = tmp_path / "project.yaml"

    def load(*folders: dict[str, Any]) -> Config:
        path.write_text(yaml.safe_dump(data | {"knowledge": {"folders": list(folders)}}))
        return load_config(path)

    config = load({"name": "rules", "path": "docs"})
    assert config.knowledge and config.knowledge.folders[0].path == tmp_path / "docs"
    for bad in ("var/runs", "."):
        with pytest.raises(ValueError, match="overlaps data_dir"):
            load({"name": "rules", "path": bad})
    with pytest.raises(ValueError, match="same name"):
        load({"name": "rules", "path": "docs"}, {"name": "rules", "path": "docs"})
    with pytest.raises(ValueError, match="stands for the repository"):
        load({"name": "repo", "path": "docs"})
    assert os.path.exists(path)
