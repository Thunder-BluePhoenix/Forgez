"""The OMP adapter against a stub that prints OMP 19.8.14's event shapes."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from adapters.omp import OmpRunner, RunSpec, Status
from controller.config import ModelProfile, Omp, Sandbox

MODEL = "openai/gpt-test"
END = {"type": "agent_end", "messages": [], "isTerminal": True, "yielded": True}


def message(
    stop: str = "stop",
    model: str = "gpt-test",
    cost: float = 0.01,
    error: str = "",
    code: int | None = None,
    **more: object,
) -> dict:
    return {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "all done"}],
            "provider": "openai",
            "model": model,
            "usage": {
                "input": 100,
                "output": 5,
                "cacheRead": 10,
                "cacheWrite": 0,
                "cost": {"total": cost},
            },
            "stopReason": stop,
            "errorMessage": error,
            **({"errorStatus": code} if code else {}),
            **more,
        },
    }


def run(  # noqa: ANN201
    tmp_path: Path,
    script: str,
    seconds: int = 20,
    wanted=lambda: True,  # noqa: ANN001
    profile: ModelProfile | None = None,
    patience: int | None = None,
):
    stub = tmp_path / "omp"
    stub.write_text(f"#!{sys.executable}\nimport json, os, sys, time, subprocess\n{script}")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    config = Omp(command=[str(stub)], sandbox=Sandbox(mode="none", i_accept_no_isolation=True))
    (tmp_path / "work").mkdir()
    spec = RunSpec(
        prompt="do it",
        workdir=tmp_path / "work",
        run_dir=tmp_path / "run",
        profile=profile or ModelProfile(model=MODEL, credential_env=["MODEL_KEY"]),
        max_seconds=seconds,
        max_cost_usd=0.5,
        provider_patience=patience,
    )
    return OmpRunner(config).run(spec, wanted)


@pytest.fixture(autouse=True)
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_KEY", "sk-model")
    monkeypatch.setenv("GITEA_BOT_TOKEN", "gitea-secret")


def emit(*events: dict) -> str:
    return "".join(f"print({json.dumps(json.dumps(event))})\n" for event in events)


def test_success_adds_up_usage(tmp_path: Path) -> None:
    result = run(tmp_path, emit(message("toolUse"), message(), END))
    assert (result.status, result.summary) == (Status.SUCCESS, "all done")
    assert result.cost_usd == pytest.approx(0.02)
    assert result.usage == {"requests": 2, "input_tokens": 220, "output_tokens": 10}


PRICED = {
    "input": 1000,
    "output": 100,
    "cacheRead": 0,
    "cacheWrite": 0,
    "cost": {"input": 0.01, "output": 0.004, "total": 0.014},
}


def compacted(tokens: int, summary: str) -> dict:
    """OMP summarized a long session. That is a paid call, but the event has no cost."""
    result = {"summary": summary, "tokensBefore": tokens}
    return {"type": "auto_compaction_end", "action": "context-full", "result": result}


def test_the_summary_of_a_long_session_counts_as_spent(tmp_path: Path) -> None:
    skipped = {"type": "auto_compaction_end", "action": "shake", "skipped": True}
    events = [message("toolUse", usage=PRICED), skipped, compacted(50_000, "x" * 4000)]
    result = run(tmp_path, emit(*events, message(usage=PRICED), END))
    assert result.status is Status.SUCCESS
    # Two messages, then 50,000 tokens at $0.00001 and about 1,000 at $0.00004.
    assert result.cost_usd == pytest.approx(0.028 + 0.5 + 0.04)


def test_at_the_cost_limit_omps_own_total_counts(tmp_path: Path) -> None:
    text = "Cost cap reached: this session spent $0.51 of its $0.50 cap (--max-cost), so ..."
    notice = {"type": "notice", "level": "error", "source": "cost-gate", "message": text}
    other = notice | {"source": "agent", "message": "spent $99"}
    result = run(tmp_path, emit(message("toolUse"), other, notice, END) + "sys.exit(3)")
    assert (result.status, result.cost_usd) == (Status.OVER_BUDGET, 0.51)


def test_agent_gets_the_prompt_and_only_allowed_environment(tmp_path: Path) -> None:
    run(tmp_path, "open('seen', 'w').write(json.dumps([sys.stdin.read(), dict(os.environ)]))")
    prompt, env = json.loads((tmp_path / "work/seen").read_text())
    assert prompt == "do it"
    assert env["MODEL_KEY"] == "sk-model"
    assert "GITEA_BOT_TOKEN" not in env


def test_credentials_are_removed_from_saved_output(tmp_path: Path) -> None:
    run(tmp_path, "print(os.environ['MODEL_KEY']); print('k sk-model', file=sys.stderr)")
    saved = (tmp_path / "run/events.jsonl").read_text() + (tmp_path / "run/stderr.log").read_text()
    assert "sk-model" not in saved and saved.count("[redacted]") == 2


@pytest.mark.parametrize(
    ("script", "status", "text"),
    [
        (emit(message(), END) + "sys.exit(3)", Status.OVER_BUDGET, "cost limit"),
        (emit(message()) + "sys.exit(1)", Status.FAILED, "status 1"),
        (
            emit(message("error", error="bad key", code=401)) + "sys.exit(1)",
            Status.UNAVAILABLE,
            "bad key",
        ),
        # No status: OMP could not connect. It then retried until its time was up.
        (
            emit(message("error", error="refused"), message("aborted", error="Deadline"), END)
            + "sys.exit(1)",
            Status.UNAVAILABLE,
            "refused",
        ),
        (
            emit(message("error", error="too long", code=400)) + "sys.exit(1)",
            Status.FAILED,
            "too long",
        ),
        (
            emit(message("error", error="loop", errorFromAgentLoop=True)) + "sys.exit(1)",
            Status.FAILED,
            "loop",
        ),
        (
            emit(message("error", error="busy", code=529), message("toolUse")) + "sys.exit(1)",
            Status.FAILED,
            "status 1",
        ),
        (emit(message()), Status.FAILED, "did not finish"),
        (emit(message("length"), END), Status.FAILED, "length"),
        (emit(message(model="other"), END), Status.FAILED, "openai/other"),
    ],
)
def test_anything_unclear_is_not_success(
    tmp_path: Path, script: str, status: Status, text: str
) -> None:
    result = run(tmp_path, script)
    assert result.status is status
    assert text in result.summary


def test_a_provider_that_keeps_failing_is_given_up_early(tmp_path: Path) -> None:
    script = emit(message("error", error="busy", code=529)) + ("sys.stdout.flush()\ntime.sleep(60)")
    result = run(tmp_path, script, patience=1)
    assert (result.status, "busy" in result.summary) == (Status.UNAVAILABLE, True)


def test_missing_credential_does_not_start_omp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MODEL_KEY")
    result = run(tmp_path, "open('ran', 'w')")
    assert result.status is Status.UNAVAILABLE
    assert "MODEL_KEY" in result.summary and not (tmp_path / "work/ran").exists()


def test_missing_login_directory_is_explained(tmp_path: Path) -> None:
    profile = ModelProfile(model=MODEL, agent_dir=tmp_path / "absent")
    result = run(tmp_path, "open('ran', 'w')", profile=profile)
    assert "no OMP login" in result.summary and not (tmp_path / "work/ran").exists()


def test_cancel_kills_the_whole_process_group(tmp_path: Path) -> None:
    script = (
        "child = subprocess.Popen(['sleep', '60'])\n"
        "open('pid', 'w').write(str(child.pid))\ntime.sleep(60)"
    )
    pid = tmp_path / "work/pid"
    result = run(tmp_path, script, wanted=lambda: not pid.exists())
    assert result.status is Status.CANCELLED
    state = Path(f"/proc/{pid.read_text()}/stat")
    assert not state.exists() or state.read_text().split()[2] == "Z"


def test_sandbox_command_exposes_only_what_is_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/srv/ca.pem")
    runner = OmpRunner(Omp(sandbox=Sandbox(read_only=[Path("/opt/omp")])))
    spec = RunSpec("p", tmp_path / "work", tmp_path / "run", ModelProfile(model=MODEL), 60, 0.5)
    command = runner.command(spec)
    split = command.index("--")
    binds = {command[i + 1] for i, arg in enumerate(command[:split]) if arg == "--bind"}
    assert command[0] == "bwrap" and "--die-with-parent" in command
    assert binds == {str(tmp_path / "work"), str(tmp_path / "run/home")}
    assert {"/opt/omp", "/srv/ca.pem"} <= set(command[:split])
    assert os.environ["HOME"] not in command[:split]
    assert command[command.index("--model") + 1] == MODEL
