"""Run Oh My Pi (OMP) once, without a terminal, in one checkout.

Checked against OMP 19.8.14. The result reports what OMP said happened. It is
not evidence that the code is right; only CI on the pushed commit is.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import IO, Any, Protocol

from controller.config import ModelProfile, Omp

MAX_OUTPUT_BYTES = 100_000_000
KILL_GRACE_SECONDS = 30
ACTIVITY_BYTES = 500_000
ACTIVITY_CALLS = 20
EXIT_COST_CAP = 3
# What a provider answers when the fault is in the request. Any other error means that this
# model cannot be used now: a refused key, a spent quota, an outage.
REQUEST_FAULTS = {400, 413, 422}
SPENT = re.compile(r"spent \$(\d+(?:\.\d+)?)")
CHARS_PER_TOKEN = 4
EXTRA_CA = "NODE_EXTRA_CA_CERTS"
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
    # The highest price of one token so far, to price what OMP does not itemize.
    prompt_price: float = 0.0
    output_price: float = 0.0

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
        if event.get("type") == "auto_compaction_end":
            self._compacted(event.get("result"))
        if event.get("type") == "notice" and event.get("source") == "cost-gate":
            # OMP's own total for the session. It is higher if we missed something.
            found = SPENT.search(str(event.get("message")))
            self.cost = max(self.cost, float(found[1]) if found else 0)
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
        self._learn_prices(usage)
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

    def _learn_prices(self, usage: dict[str, Any]) -> None:
        cost = usage.get("cost") or {}

        def price(kind: str) -> float:
            return (cost.get(kind) or 0) / (usage.get(kind) or 1)

        prompt = max(price(kind) for kind in ("input", "cacheRead", "cacheWrite"))
        self.prompt_price = max(self.prompt_price, prompt)
        self.output_price = max(self.output_price, price("output"))

    def _compacted(self, result: Any) -> None:
        """Estimate what a summary of a long session cost. OMP pays for it but does not say."""
        if not isinstance(result, dict):
            return  # nothing was summarized
        written = len(str(result.get("summary") or "")) / CHARS_PER_TOKEN
        self.cost += (result.get("tokensBefore") or 0) * self.prompt_price
        self.cost += written * self.output_price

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


class OmpRunner:
    def __init__(self, config: Omp) -> None:
        self.config = config

    def command(self, spec: RunSpec) -> list[str]:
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
            "--unshare-all",
            "--share-net",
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
        if spec.profile.agent_dir:
            wrap += ["--bind", str(spec.profile.agent_dir), str(spec.profile.agent_dir)]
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
            *omp,
        ]

    @staticmethod
    def _home(spec: RunSpec) -> Path:
        return spec.run_dir / "home"

    def environment(self, spec: RunSpec) -> dict[str, str]:
        """An allowlist. Controller and Gitea secrets must never be added here."""
        home = self._home(spec)
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "PI_CODING_AGENT_DIR": str(spec.profile.agent_dir or home / "agent"),
            # The desktop keyring is out of reach in the sandbox, so a login sealed
            # with it could not be opened there.
            "OMP_AUTH_ENCRYPT": "false",
        }
        for name in (
            "HTTPS_PROXY",
            "NO_PROXY",
            EXTRA_CA,
            *spec.profile.credential_env,
        ):
            if name in os.environ:
                env[name] = os.environ[name]
        return env

    def run(self, spec: RunSpec, still_wanted: Callable[[], bool]) -> RunResult:
        home = self._home(spec)
        home.mkdir(parents=True, exist_ok=True)
        env = self.environment(spec)
        missing = [name for name in spec.profile.credential_env if not env.get(name)]
        if missing:
            return RunResult(Status.UNAVAILABLE, f"credential not set: {', '.join(missing)}")
        agent_dir = spec.profile.agent_dir
        if agent_dir and not agent_dir.is_dir():
            return RunResult(Status.UNAVAILABLE, f"no OMP login: {agent_dir} does not exist")
        hidden = [env[name] for name in spec.profile.credential_env]
        try:
            process = subprocess.Popen(
                self.command(spec),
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
        shutil.rmtree(home, ignore_errors=True)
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
