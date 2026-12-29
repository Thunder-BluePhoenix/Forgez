"""Run Oh My Pi (OMP) once, without a terminal, in one checkout.

Checked against OMP 19.8.14. The result reports what OMP said happened. It is
not evidence that the code is right; only CI on the pushed commit is.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import IO, Any, Protocol

from adapters import relay
from adapters.egress import (
    PROVIDER_HOSTS,
    PROXY_PORT,
    Address,
    Egress,
    EgressError,
    custom_provider,
    parse_host,
)
from controller.config import ModelProfile, Omp

MAX_OUTPUT_BYTES = 100_000_000
KILL_GRACE_SECONDS = 30
ACTIVITY_BYTES = 500_000
ACTIVITY_CALLS = 20
EXIT_COST_CAP = 3
# What a provider answers when the fault is in the request. Any other error means that this
# model cannot be used now: a refused key, a spent quota, an outage.
REQUEST_FAULTS = {400, 413, 422}
EXTRA_CA = "NODE_EXTRA_CA_CERTS"
# For a login made with "omp login": the variable in which OMP takes its short-lived token alone.
LOGIN_TOKENS = {"openai-codex": "OPENAI_CODEX_OAUTH_TOKEN"}
LOGIN_SECONDS = 60
SPARE_SECONDS = 300
RELAY = "/run/forgez/relay.py"
SOCKETS = "/run/forgez/net"
ETC_FILES = (
    "/etc/alternatives",
    "/etc/ca-certificates",
    "/etc/group",
    "/etc/hosts",
    "/etc/ld.so.cache",
    "/etc/nsswitch.conf",
    "/etc/passwd",
    "/etc/resolv.conf",
    "/etc/ssl",
)


class Status(StrEnum):
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"
    OVER_BUDGET = "over_budget"
    # The provider did not serve the model, so this says nothing about the agent's work.
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class RunSpec:
    prompt: str
    workdir: Path
    run_dir: Path  # kept after the run: output for diagnosis
    profile: ModelProfile
    max_seconds: int
    max_cost_usd: float
    tools: tuple[str, ...] | None = None  # None: the tools in the config
    read_only: tuple[Path, ...] = ()  # what the agent may read besides its checkout
    # OMP retries a failing provider for many minutes. Stop it after this many seconds.
    provider_patience: int | None = None


@dataclass
class RunResult:
    status: Status
    summary: str = ""
    cost_usd: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)
    text: str = ""  # the agent's whole last message
    # The credentials that the agent could read. They must not be in anything it hands over.
    secrets: tuple[str, ...] = field(default=(), repr=False)


class AgentRunner(Protocol):
    def run(self, spec: RunSpec, still_wanted: Callable[[], bool]) -> RunResult: ...


@dataclass
class _Transcript:
    """What we keep from the JSON event stream."""

    cost: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    requests: int = 0
    text: str = ""
    stop_reason: str = ""
    ended: bool = False
    wrong_model: str = ""
    error: str = ""
    # Set while the provider's errors are the last thing seen, although OMP may still retry.
    provider_error: str = ""
    failing_since: float = 0.0

    def usage(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "input_tokens": self.tokens_in,
            "output_tokens": self.tokens_out,
        }

    def read(self, line: str, model: str) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        if event.get("type") == "agent_end":
            self.ended = event.get("isTerminal", True)
        if event.get("type") == "message_update":
            self.provider_error = ""  # it answers again
        message = event.get("message")
        if event.get("type") != "message_end" or not isinstance(message, dict):
            return
        if message.get("role") != "assistant":
            return
        usage = message.get("usage") or {}
        self.requests += 1
        self.cost += (usage.get("cost") or {}).get("total") or 0
        self.tokens_in += sum(usage.get(k) or 0 for k in ("input", "cacheRead", "cacheWrite"))
        self.tokens_out += usage.get("output") or 0
        self.stop_reason = message.get("stopReason") or ""
        self.error = message.get("errorMessage") or ""
        self._provider(message)
        self.text = "".join(
            part.get("text", "")
            for part in message.get("content") or []
            if part.get("type") == "text"
        )
        used = f"{message.get('provider')}/{message.get('model')}"
        if used != model:
            self.wrong_model = used

    def _provider(self, message: dict[str, Any]) -> None:
        if self.stop_reason == "aborted":
            return  # a time limit during a retry; the error before it is the cause
        ours = message.get("errorFromAgentLoop") or message.get("errorInternal")
        if self.stop_reason != "error" or ours or message.get("errorStatus") in REQUEST_FAULTS:
            self.provider_error = ""
            return
        if not self.provider_error:
            self.failing_since = time.monotonic()
        self.provider_error = self.error or "the provider gave no reason"


class NotReady(Exception):
    """This model cannot be used now. The text is for a person."""


@dataclass
class _Setup:
    """What one run gets for its model."""

    env: dict[str, str]
    secrets: list[str]
    hosts: set[Address]
    ports: dict[int, Address]


class OmpRunner:
    def __init__(self, config: Omp) -> None:
        self.config = config
        self._login_lock = threading.Lock()

    def command(self, spec: RunSpec, sockets: Path | None = None) -> list[str]:
        """``sockets`` is the directory of the run's ``Egress``."""
        omp = [
            *self.config.command,
            "--mode",
            "json",
            "--model",
            spec.profile.model,
            "--no-session",
            "--no-title",
            "--no-extensions",
            "--no-skills",
            "--no-rules",
            # With --no-tools, only the built-in tools named in --tools exist.
            "--no-tools",
            "--tools",
            ",".join(self.config.tools if spec.tools is None else spec.tools),
            # Nobody is there to answer a prompt; the sandbox is the boundary.
            "--approval-mode",
            "yolo",
            "--max-time",
            str(spec.max_seconds),
            "--max-cost",
            f"{spec.max_cost_usd:.4f}",
        ]
        if spec.profile.thinking:
            omp += ["--thinking", spec.profile.thinking]
        if self.config.sandbox.mode == "none":
            return omp
        wrap = [
            "bwrap",
            "--unshare-all",  # also the network; the relay below is the way out
            "--die-with-parent",
            "--new-session",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--ro-bind",
            "/usr",
            "/usr",
        ]
        for name in ("bin", "sbin", "lib", "lib64"):
            root = Path("/", name)
            if root.is_symlink():
                wrap += ["--symlink", os.readlink(root), str(root)]
            elif root.exists():
                wrap += ["--ro-bind", str(root), str(root)]
        extra_ca = [os.environ[EXTRA_CA]] if os.environ.get(EXTRA_CA) else []
        for path in (*ETC_FILES, *extra_ca, *map(str, self.config.sandbox.read_only)):
            wrap += ["--ro-bind-try", path, path]
        wrap += ["--bind", str(self._home(spec)), str(self._home(spec))]
        if not Path(sys.base_prefix).is_relative_to("/usr"):
            wrap += ["--ro-bind", sys.base_prefix, sys.base_prefix]
        wrap += ["--ro-bind", relay.__file__, RELAY]
        if sockets:
            wrap += ["--ro-bind", str(sockets), SOCKETS]
        for extra in spec.read_only:
            wrap += ["--ro-bind", str(extra), str(extra)]
        return [
            *wrap,
            "--bind",
            str(spec.workdir),
            str(spec.workdir),
            "--chdir",
            str(spec.workdir),
            "--",
            *(os.path.realpath(sys.executable), "-I", RELAY, SOCKETS),
            *omp,
        ]

    @staticmethod
    def _home(spec: RunSpec) -> Path:
        return spec.run_dir / "home"

    def _agent_dir(self, spec: RunSpec) -> Path:
        return self._home(spec) / "agent"

    def environment(self, spec: RunSpec) -> dict[str, str]:
        """An allowlist. Controller and Gitea secrets must never be added here."""
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self._home(spec)),
            "LANG": "C.UTF-8",
            "PI_CODING_AGENT_DIR": str(self._agent_dir(spec)),
            # The desktop keyring is out of reach in the sandbox, so a login sealed
            # with it could not be opened there.
            "OMP_AUTH_ENCRYPT": "false",
        }
        names = [EXTRA_CA, *spec.profile.credential_env]
        if self.config.sandbox.mode == "none":
            names += ["HTTPS_PROXY", "NO_PROXY"]
        else:
            # Not this machine's proxy settings, which may hold a password.
            env["HTTPS_PROXY"] = env["https_proxy"] = f"http://127.0.0.1:{PROXY_PORT}"
            env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
        return env | {name: os.environ[name] for name in names if name in os.environ}

    def _set_up(self, spec: RunSpec) -> _Setup:
        """Give the run what its model needs, and never the login directory itself.

        An agent that could write there could change what every later agent is told, in any role,
        and one that could read it could keep the login.
        """
        profile = spec.profile
        env = self.environment(spec)
        missing = [name for name in profile.credential_env if not env.get(name)]
        if missing:
            raise NotReady(f"credential not set: {', '.join(missing)}")
        inner = self._agent_dir(spec)
        inner.mkdir(parents=True, exist_ok=True)
        provider = profile.model.partition("/")[0]
        made = _Setup(env, [env[name] for name in profile.credential_env], set(), {})
        sandboxed = self.config.sandbox.mode != "none"
        custom = None
        if profile.agent_dir:
            if not profile.agent_dir.is_dir():
                raise NotReady(f"no OMP login: {profile.agent_dir} does not exist")
            models = profile.agent_dir / "models.yml"
            custom = (
                custom_provider(models.read_text(), provider, sandboxed)
                if models.exists()
                else None
            )
            if custom:
                text, made.hosts, made.ports = custom
                (inner / "models.yml").write_text(text)
                made.secrets += _keys(text)
            elif provider in LOGIN_TOKENS:
                token = self._login(profile.agent_dir, provider, spec.max_seconds)
                env[LOGIN_TOKENS[provider]] = token
                made.secrets.append(token)
            else:
                raise NotReady(f"{profile.agent_dir}/models.yml does not define {provider}")
        if sandboxed:
            made.hosts |= {parse_host(entry) for entry in self.config.sandbox.hosts}
            if not custom:
                known = PROVIDER_HOSTS.get(provider, ())
                made.hosts |= {parse_host(host) for host in known}
                if not made.hosts:
                    raise NotReady(f"add the host of {provider} to omp.sandbox.hosts")
        return made

    def _login(self, agent_dir: Path, provider: str, seconds: int) -> str:
        """A token from the login that outlives the run. OMP renews it here, outside the sandbox."""
        with self._login_lock:
            token = self._token(agent_dir, provider)
            ends = _expiry(token)
            if ends is not None and ends < time.time() + seconds + SPARE_SECONDS:
                try:
                    token = self._token(agent_dir, provider, "--force-refresh")
                except NotReady:
                    if ends < time.time() + SPARE_SECONDS:
                        raise
        return token

    def _token(self, agent_dir: Path, provider: str, *options: str) -> str:
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(agent_dir),
            "LANG": "C.UTF-8",
            "PI_CODING_AGENT_DIR": str(agent_dir),
            "OMP_AUTH_ENCRYPT": "false",
        }
        env |= {k: os.environ[k] for k in ("HTTPS_PROXY", "NO_PROXY", EXTRA_CA) if k in os.environ}
        try:
            done = subprocess.run(
                [*self.config.command, "token", provider, *options],
                cwd=agent_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=LOGIN_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise NotReady(f"the OMP login cannot be read: {error}") from None
        token = done.stdout.strip()
        # The output is not repeated, because it may hold part of a token.
        if done.returncode or not token or len(token.split()) != 1:
            raise NotReady(f"no OMP login for {provider} in {agent_dir}; log in again")
        return token

    def run(self, spec: RunSpec, still_wanted: Callable[[], bool]) -> RunResult:
        home = self._home(spec)
        home.mkdir(parents=True, exist_ok=True)
        try:
            made = self._set_up(spec)
            sandboxed = self.config.sandbox.mode != "none"
            with Egress(made.hosts, made.ports) if sandboxed else nullcontext() as net:
                result = self._run(spec, still_wanted, made, net.folder if net else None)
        except (NotReady, EgressError) as error:
            return RunResult(Status.UNAVAILABLE, str(error))
        finally:
            shutil.rmtree(home, ignore_errors=True)
        result.secrets = tuple(made.secrets)
        return result

    def _run(
        self, spec: RunSpec, still_wanted: Callable[[], bool], made: _Setup, sockets: Path | None
    ) -> RunResult:
        env, hidden = made.env, made.secrets
        try:
            process = subprocess.Popen(
                self.command(spec, sockets),
                cwd=spec.workdir,
                env=env,
                text=True,
                errors="replace",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            return RunResult(Status.FAILED, f"could not start OMP: {error}")

        transcript = _Transcript()
        overflow = threading.Event()
        assert process.stdin and process.stdout and process.stderr
        readers = [
            threading.Thread(
                target=_copy,
                args=(
                    process.stdout,
                    spec.run_dir / "events.jsonl",
                    hidden,
                    overflow,
                    lambda line: transcript.read(line, spec.profile.model),
                ),
            ),
            threading.Thread(
                target=_copy,
                args=(process.stderr, spec.run_dir / "stderr.log", hidden, overflow, None),
            ),
        ]
        for reader in readers:
            reader.start()
        try:
            process.stdin.write(spec.prompt)
            process.stdin.close()
        except BrokenPipeError:
            pass

        stopped = self._wait(process, spec, still_wanted, overflow, transcript)
        # The whole group, so that nothing the agent started outlives the attempt.
        _kill(process)
        for reader in readers:
            reader.join()
        return self._result(process.returncode, transcript, stopped, spec)

    @staticmethod
    def _wait(
        process: subprocess.Popen[str],
        spec: RunSpec,
        still_wanted: Callable[[], bool],
        overflow: threading.Event,
        seen: _Transcript,
    ) -> str:
        deadline = time.monotonic() + spec.max_seconds + KILL_GRACE_SECONDS
        while True:
            try:
                process.wait(timeout=1)
                return ""
            except subprocess.TimeoutExpired:
                pass
            if not still_wanted():
                return "cancelled"
            if overflow.is_set():
                return "too much output"
            if (
                spec.provider_patience is not None
                and seen.provider_error
                and time.monotonic() - seen.failing_since > spec.provider_patience
            ):
                return "the provider keeps failing"
            if time.monotonic() > deadline:
                return "time limit reached"

    @staticmethod
    def _result(code: int, seen: _Transcript, stopped: str, spec: RunSpec) -> RunResult:
        def result(status: Status, summary: str) -> RunResult:
            return RunResult(status, summary[:4000], seen.cost, seen.usage(), seen.text)

        if stopped == "cancelled":
            return result(Status.CANCELLED, stopped)
        if seen.provider_error and (stopped or code != 0) and code != EXIT_COST_CAP:
            return result(
                Status.UNAVAILABLE, f"{spec.profile.model} cannot be used: {seen.provider_error}"
            )
        if stopped:
            return result(Status.FAILED, stopped)
        if seen.wrong_model:
            return result(
                Status.FAILED, f"OMP used {seen.wrong_model}, not the approved {spec.profile.model}"
            )
        if code == EXIT_COST_CAP:
            return result(Status.OVER_BUDGET, "the cost limit stopped the run")
        if code != 0:
            why = seen.error or f"see {spec.run_dir}"
            return result(Status.FAILED, f"OMP exited with status {code}: {why}")
        if not seen.ended or seen.stop_reason != "stop":
            return result(
                Status.FAILED,
                f"OMP did not finish its turn (last stop: {seen.stop_reason or 'none'})",
            )
        return result(Status.SUCCESS, seen.text)


def spent(run_dir: Path, model: str) -> RunResult | None:
    """What a run had used by the time its controller died, from the output it saved."""
    seen = _Transcript()
    try:
        with (run_dir / "events.jsonl").open(errors="replace") as lines:
            for line in lines:
                seen.read(line, model)
    except FileNotFoundError:
        return None
    return RunResult(Status.FAILED, "the controller stopped", seen.cost, seen.usage())


def activity(run_dir: Path) -> list[dict[str, Any]] | None:
    """The agent's latest tool calls, oldest first, from the end of the output it saved.

    None means that there is no output, because the run has not started or it was deleted.
    """
    calls: dict[str, dict[str, Any]] = {}
    try:
        with (run_dir / "events.jsonl").open("rb") as file:
            size = file.seek(0, os.SEEK_END)
            file.seek(max(0, size - ACTIVITY_BYTES))
            lines = file.read().decode(errors="replace").splitlines()
    except FileNotFoundError:
        return None
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:  # the first line may be cut, and the last may be half written
            continue
        if not isinstance(event, dict):
            continue
        name, key = event.get("type"), str(event.get("toolCallId"))
        if name == "tool_execution_start":
            given = event.get("args")
            args = given if isinstance(given, dict) else {}
            about = next((args[k] for k in ("path", "command", "pattern") if args.get(k)), "")
            calls[key] = {
                "tool": str(event.get("toolName")),
                "about": str(about)[:300],
                "state": "running",
            }
        elif name == "tool_execution_end" and key in calls:
            calls[key]["state"] = "failed" if event.get("isError") else "done"
    return list(calls.values())[-ACTIVITY_CALLS:]


def _keys(models: str) -> list[str]:
    """The keys written in a models.yml itself. It can also name a variable or a command."""
    found = re.findall(r"^\s*apiKey:\s*(\S+)\s*$", models, re.MULTILINE)
    return [key for key in found if len(key) >= 16 and not re.fullmatch(r"[A-Z0-9_]+|!.*", key)]


def _expiry(token: str) -> float | None:
    """When a signed web token ends, or None if it does not say."""
    try:
        body = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return float(claims["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _copy(
    source: IO[str],
    target: Path,
    hidden: list[str],
    overflow: threading.Event,
    each: Callable[[str], None] | None,
) -> None:
    """Save a stream with credentials removed. Keep draining it after the limit."""
    written = 0
    # Line by line, so that what a killed controller had read can still be counted.
    with target.open("w", buffering=1) as out:
        for line in source:
            for value in hidden:
                line = line.replace(value, "[redacted]")
            if each:
                each(line)
            written += len(line)
            if written > MAX_OUTPUT_BYTES:
                overflow.set()
            else:
                out.write(line)


def _kill(process: subprocess.Popen[str]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()
