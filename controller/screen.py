"""Keep secrets out of the project knowledge.

A file or text with something that looks like a secret is left out as a whole, because it may
hold more that no pattern knows. What was found is described, never repeated.
"""

from __future__ import annotations

import os
import re

from controller.config import Config
from controller.policy import matches

# Compared in lower case.
SECRET_FILES = (
    "**/.env",
    "**/.env.*",
    "**/*.env",
    "**/.netrc",
    "**/.npmrc",
    "**/.pypirc",
    "**/.git-credentials",
    "**/.htpasswd",
    "**/*.pem",
    "**/*.key",
    "**/*.p12",
    "**/*.pfx",
    "**/*.jks",
    "**/*.keystore",
    "**/*.kdbx",
    "**/id_rsa*",
    "**/id_dsa*",
    "**/id_ecdsa*",
    "**/id_ed25519*",
    "**/.ssh/**",
    "**/.aws/**",
    "**/credentials",
    "**/credentials.*",
    "**/secrets",
    "**/secrets.*",
    # Frappe keeps its database password and encryption key in these.
    "**/site_config*.json",
    "**/common_site_config*.json",
)

PATTERNS = {
    "a private key": r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY",
    "an AWS key": r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    "a GitHub token": r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})",
    "a GitLab token": r"\bglpat-[\w-]{20,}",
    "a Slack token": r"\bxox[abeoprs]-[\w-]{10,}",
    "a model provider's key": r"\bsk-[A-Za-z0-9_-]{20,}",
    "a Google key": r"\bAIza[\w-]{35}",
    "a payment key": r"\b[rs]k_live_[A-Za-z0-9]{16,}",
    "a Discord bot token": r"\b[MNO][\w-]{23,27}\.[\w-]{6}\.[\w-]{27,}",
    "a signed web token": r"\beyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{10,}",
    "a password in a URL": r"\b[a-z][a-z0-9+.-]*://[^\s/:@<>{}$]*:(?![\s<{$*])[^\s/@<>{}$*]{3,}@",
    # A long literal with letters and digits, given to a name that says what it is.
    "a password or key": (
        r"(?i)(?:password|passwd|secret|token|api_?key|access_?key|encryption_?key)"
        r"['\"]?\s*(?:=>|:=|[:=])\s*"
        r"(?:(['\"])(?=[^'\"\n]*\d)(?=[^'\"\n]*[a-z])[^\s'\"]{12,}\1"
        r"|(?=[^\s'\"]*\d)(?=[^\s'\"]*[a-z])[A-Za-z0-9+/_=-]{20,}\s*$)"
    ),
}
FINDERS = {what: re.compile(pattern, re.MULTILINE) for what, pattern in PATTERNS.items()}
SHORTEST_KNOWN = 6


def known_secrets(config: Config) -> list[str]:
    """The secrets this process holds, so that they are found whatever they look like."""
    names = [config.gitea.token_env, config.gitea.webhook_secret_env]
    names += [operator.token_env for operator in config.operators.values()]
    names += [name for profile in config.models.values() for name in profile.credential_env]
    if config.discord:
        names.append(config.discord.token_env)
    if config.release:
        names.append(config.release.token_env)
    values = (os.environ.get(name, "") for name in names)
    return [value for value in values if len(value) >= SHORTEST_KNOWN]


def secret_file(path: str) -> bool:
    return matches(path.lower(), SECRET_FILES)


def find_secret(text: str, known: list[str]) -> str | None:
    """What the first secret in the text looks like and its line, or None."""
    for value in known:
        if (at := text.find(value)) >= 0:
            return f"one of ForgeZ's own secrets on line {text.count('\n', 0, at) + 1}"
    for what, finder in FINDERS.items():
        if match := finder.search(text):
            return f"{what} on line {text.count('\n', 0, match.start()) + 1}"
    return None
