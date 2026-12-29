"""Prepare one more project for this machine: its config, its secrets and, if wanted, its app.

``python -m controller.new_project NAME --repo ORG/NAME --from /etc/forgez/project.yaml``

It only writes new files. It prints the steps that need root or a sign-in to Gitea.
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import shutil
from pathlib import Path
from typing import Any

import yaml

from controller.config import Config
from controller.service import configuring

TEMPLATE = Path(__file__).parent.parent / "templates/forge-pilot"
CONFIG_NAME, ENV_NAME = "project.yaml", "controller.env"
FIRST_PORT = 8080
# It becomes part of a user name, which Linux limits to 32 characters.
NAME = re.compile(r"[a-z][a-z0-9]*(-[a-z0-9]+)*")
MAX_NAME = 24
RESERVED = {"gitea", "runner", "staging"}  # ForgeZ has users and services with these names

HEADER = """\
# Made from {source}. The project.yaml in the ForgeZ repository explains each setting.
"""

STEPS = """
Wrote {folder}

Still to do. infra/host/README.md, "Several projects", explains each step.

1. As root, make the project's own user and directories:

   useradd --system --home-dir /var/lib/forgez-{name} --shell /usr/sbin/nologin forgez-{name}
   install -d -o forgez-{name} -g forgez-{name} -m 700 \\
     /var/lib/forgez-{name} /var/backups/forgez-{name}

2. In Gitea, create the account {bot} and give it write access to {repo} only. Protect
   {branch}, and add a webhook to http://127.0.0.1:{port}/webhooks/gitea. Its secret is
   GITEA_WEBHOOK_SECRET in {env}.

3. In {env}, fill in: {missing}
{logins}
4. As root, start it:

   systemctl enable --now forgez-controller@{name} forgez-backup@{name}.timer

5. Add {name}=http://127.0.0.1:{port} to FORGEZ_CONTROLLERS of the dashboard.
"""


def read_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    lines = (line.partition("=") for line in path.read_text().splitlines())
    return {name: value for name, sep, value in lines if sep and not name.startswith("#")}


def next_port(projects: Path) -> int:
    used = [read_env(path).get("FORGEZ_PORT", "") for path in projects.glob(f"*/{ENV_NAME}")]
    return max([FIRST_PORT, *(int(port) for port in used if port.isdigit())]) + 1


def new_config(
    base: dict[str, Any], source: Path, name: str, repo: str, branch: str, monthly: float | None
) -> dict[str, Any]:
    """The other project's rules and models, with a place, an account and a budget of its own."""
    limits = {k: v for k, v in base["limits"].items() if k != "max_cost_per_month_usd"}
    if monthly is not None:
        limits["max_cost_per_month_usd"] = monthly
    made = base | {
        "project": name,
        "repo": repo,
        "base_branch": branch,
        "data_dir": f"/var/lib/forgez-{name}/data",
        "backups": (base.get("backups") or {}) | {"dir": f"/var/backups/forgez-{name}"},
        "gitea": base["gitea"] | {"bot_user": f"{name}-bot"},
        "limits": limits,
    }
    if base.get("agent_slots"):
        made["agent_slots"] = str(source.resolve().parent / base["agent_slots"])
    # A project has a channel, a bot and a staging site of its own.
    for own in ("discord", "release"):
        made.pop(own, None)
    # The other project's documents are not for this one's agents.
    if base.get("knowledge") is not None:
        made["knowledge"] = {"exclude": [], "folders": []}
    return made


def new_secrets(config: Config, known: dict[str, str], port: int) -> dict[str, str]:
    """People keep their token, so that one sign-in opens all their projects."""
    keys = [key for profile in config.models.values() for key in profile.credential_env]
    return {
        "FORGEZ_PORT": str(port),
        config.gitea.token_env: "",
        config.gitea.webhook_secret_env: secrets.token_hex(32),
        **{
            who.token_env: known.get(who.token_env) or secrets.token_urlsafe(32)
            for who in config.operators.values()
        },
        **{key: known.get(key, "") for key in keys},
    }


def name_ok(name: str) -> bool:
    return bool(NAME.fullmatch(name)) and len(name) <= MAX_NAME and name not in RESERVED


def write_project(
    name: str,
    repo: str,
    source: Path,
    into: Path,
    port: int,
    branch: str = "main",
    monthly: float | None = None,
) -> tuple[Config, dict[str, str]]:
    """Write the config and the secrets of a project to a new directory in ``into``."""
    base = yaml.safe_load(source.read_text())
    Config.model_validate(base)
    made = new_config(base, source, name, repo, branch, monthly)
    config = Config.model_validate(made)
    values = new_secrets(config, read_env(source.parent / ENV_NAME), port)
    folder = into / name
    folder.mkdir(parents=True)
    text = HEADER.format(source=source) + yaml.safe_dump(made, sort_keys=False)
    (folder / CONFIG_NAME).write_text(text)
    env = folder / ENV_NAME
    with os.fdopen(os.open(env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.writelines(f"{key}={value}\n" for key, value in values.items())
    return config, values


def new_app(
    package: str,
    target: Path,
    branch: str = "main",
    erpnext: bool = False,
    template: Path = TEMPLATE,
) -> None:
    """The Frappe template, renamed. It has the CI workflow and the rules for agents."""
    if not template.is_dir():
        raise SystemExit("run this from a clone of ForgeZ, which has the templates")
    title = package.replace("_", " ").title()
    words = (
        ("ForgeZ uses it to prove its test-first workflow.", "ForgeZ works on it."),
        ("A small Frappe 16 app with synthetic data only.", "A Frappe 16 app."),
        ("ForgeZ pilot engineering rules", "Engineering rules"),
        ("Synthetic pilot app for ForgeZ", title),
        ("Synthetic pilot app", title),
        ("Forge Pilot", title),
        ("forge_pilot", package),
    )
    shutil.copytree(template, target, ignore=shutil.ignore_patterns("__pycache__"))
    for path in sorted(target.rglob("*"), reverse=True):  # what is inside a directory comes first
        if path.is_file():
            text = path.read_text()
            for old, new in words:
                text = text.replace(old, new)
            path.write_text(text)
        if path.name == "forge_pilot":
            path.rename(path.with_name(package))
    workflow = target / ".gitea/workflows/bench.yml"
    workflow.write_text(workflow.read_text().replace("branches: [main]", f"branches: [{branch}]"))
    if erpnext:
        with (target / package / "hooks.py").open("a") as hooks:
            hooks.write('required_apps = ["erpnext"]\n')


def main() -> None:
    parser = argparse.ArgumentParser(prog="controller.new_project", description=__doc__)
    parser.add_argument("name", help="small letters, digits and hyphens")
    parser.add_argument("--repo", required=True, help="organization/repository in Gitea")
    parser.add_argument("--base-branch", default="main")
    parser.add_argument("--from", dest="source", type=Path, default=Path(CONFIG_NAME))
    parser.add_argument("--into", type=Path, default=Path("/etc/forgez/projects"))
    parser.add_argument("--port", type=int, help="the next free one, if you leave it out")
    parser.add_argument("--monthly-budget", type=float, metavar="USD")
    parser.add_argument("--app", type=Path, help="also write a new Frappe app to this directory")
    args = parser.parse_args()
    if not name_ok(args.name):
        parser.error(
            f"a name has up to {MAX_NAME} small letters, digits and single hyphens,"
            f" and is none of: {', '.join(sorted(RESERVED))}"
        )
    folder: Path = args.into / args.name
    for path in (folder, args.app):
        if path and path.exists():
            parser.error(f"{path} exists already, and nothing was changed")

    with configuring():
        port = args.port or next_port(args.into)
        config, values = write_project(
            args.name,
            args.repo,
            args.source,
            args.into,
            port,
            args.base_branch,
            args.monthly_budget,
        )
        if args.app:
            new_app(args.name.replace("-", "_"), args.app, args.base_branch)

    logins = any(profile.agent_dir for profile in config.used_models.values())
    print(
        STEPS.format(
            folder=folder,
            name=args.name,
            bot=config.gitea.bot_user,
            repo=config.repo,
            branch=config.base_branch,
            port=port,
            env=folder / ENV_NAME,
            missing=", ".join(key for key, value in values.items() if not value),
            logins="   Sign in to the models that use a subscription, as this user.\n"
            if logins
            else "",
        )
    )
    if args.app:
        print(f"The new app is in {args.app}. Push it to {config.repo}.")


if __name__ == "__main__":
    main()
