"""The OMP adapter against a stub that prints OMP 19.8.14's event shapes."""

import base64
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from adapters.egress import PROXY_PORT, Egress, custom_provider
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
    assert "--unshare-all" in command and "--share-net" not in command
    assert command[command.index("--model") + 1] == MODEL


def token(seconds: float) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + seconds}).encode())
    return f"head.{body.decode().rstrip('=')}.signature"


LOGIN = """
if sys.argv[1] == 'token':
    open('calls', 'a').write(' '.join(sys.argv[2:]) + '\\n')
    print(TOKENS['--force-refresh' in sys.argv])
    sys.exit()
"""


def subscription(tmp_path: Path) -> ModelProfile:
    (tmp_path / "login").mkdir()
    (tmp_path / "login/agent.db").write_text("the login")
    return ModelProfile(model="openai-codex/gpt-test", agent_dir=tmp_path / "login")


def test_an_agent_gets_a_token_and_never_the_login(tmp_path: Path) -> None:
    good = token(9999)
    script = f"TOKENS = [{good!r}, 'unused']\n{LOGIN}" + (
        "inner = os.environ['PI_CODING_AGENT_DIR']\n"
        "open('seen', 'w').write(json.dumps([dict(os.environ), os.listdir(inner)]))\n"
        "print(os.environ['OPENAI_CODEX_OAUTH_TOKEN'])\n"
    )
    result = run(tmp_path, script, profile=subscription(tmp_path))
    env, files = json.loads((tmp_path / "work/seen").read_text())
    assert env["OPENAI_CODEX_OAUTH_TOKEN"] == good and files == []
    assert str(tmp_path / "login") not in env.values()
    assert result.secrets == (good,) and good not in repr(result)
    assert good not in (tmp_path / "run/events.jsonl").read_text()
    assert (tmp_path / "login/calls").read_text() == "openai-codex\n"


def test_a_token_that_would_end_during_the_run_is_renewed_first(tmp_path: Path) -> None:
    old, new = token(100), token(9999)
    result = run(tmp_path, f"TOKENS = [{old!r}, {new!r}]\n{LOGIN}", profile=subscription(tmp_path))
    assert result.secrets == (new,)


def test_a_login_that_is_gone_is_explained(tmp_path: Path) -> None:
    result = run(tmp_path, f"TOKENS = ['', '']\n{LOGIN}", profile=subscription(tmp_path))
    assert result.status is Status.UNAVAILABLE and "log in again" in result.summary


MODELS = """
providers:
  home:
    baseUrl: http://127.0.0.1:{port}/v1
    apiKey: a-key-written-in-the-file
  other:
    baseUrl: https://models.example.com/v1
    apiKey: a-key-of-another-provider
"""


def test_a_models_file_is_cut_down_to_the_provider_of_the_run() -> None:
    text, hosts, ports = custom_provider(MODELS.format(port=80), "home") or ("", set(), {})
    assert "http://127.0.0.1:20080/v1" in text and "another-provider" not in text
    assert (hosts, ports) == (set(), {20080: ("127.0.0.1", 80)})
    _, hosts, ports = custom_provider(MODELS.format(port=80), "other") or ("", set(), {})
    assert (hosts, ports) == ({("models.example.com", 443)}, {})
    assert custom_provider(MODELS, "absent") is None


@pytest.fixture
def server() -> Iterator[int]:
    """Something that listens on this machine and says who it is."""
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def serve() -> None:
            while True:
                try:
                    client, _ = listener.accept()
                except OSError:
                    return
                with client:
                    client.recv(1000)
                    client.sendall(b"hello from outside")

        threading.Thread(target=serve, daemon=True).start()
        yield listener.getsockname()[1]
        listener.shutdown(socket.SHUT_RDWR)


def ask(egress: Egress, port: int, request: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(10)
        client.connect(str(egress.folder / f"{port}.sock"))
        client.sendall(request)
        return b"".join(iter(lambda: client.recv(1000), b""))


def test_the_proxy_leads_only_to_listed_hosts(server: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    with Egress({("127.0.0.1", server)}, {5000: ("127.0.0.1", server)}) as egress:
        connect = "CONNECT {} HTTP/1.1\r\n\r\nhi"
        allowed = ask(egress, PROXY_PORT, connect.format(f"127.0.0.1:{server}").encode())
        assert allowed.startswith(b"HTTP/1.1 200") and allowed.endswith(b"hello from outside")
        for other in ("127.0.0.1:1", "example.com:443", f"localhost:{server}"):
            answer = ask(egress, PROXY_PORT, connect.format(other).encode())
            assert answer.startswith(b"HTTP/1.1 403")
        plain = ask(egress, PROXY_PORT, f"GET http://127.0.0.1:{server}/ HTTP/1.1\r\n\r\n".encode())
        assert plain.startswith(b"HTTP/1.1 405")
        assert ask(egress, 5000, b"hi") == b"hello from outside"
        folder = egress.folder
    assert not folder.exists()


def test_the_machines_own_proxy_is_used(server: int, monkeypatch: pytest.MonkeyPatch) -> None:
    heard: list[bytes] = []
    with socket.create_server(("127.0.0.1", 0)) as proxy:

        def serve() -> None:
            client, _ = proxy.accept()
            with client:
                heard.append(client.recv(1000))
                client.sendall(b"HTTP/1.1 200 OK\r\n\r\nthrough the proxy")

        threading.Thread(target=serve, daemon=True).start()
        monkeypatch.setenv("HTTPS_PROXY", f"http://me:pass@127.0.0.1:{proxy.getsockname()[1]}")
        monkeypatch.setenv("NO_PROXY", "")
        with Egress({("example.com", 443)}) as egress:
            answer = ask(egress, PROXY_PORT, b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
    assert answer.endswith(b"through the proxy")
    assert heard[0].startswith(b"CONNECT example.com:443 ") and b"Basic bWU6cGFzcw==" in heard[0]


def sandbox_starts() -> bool:
    try:
        bwrap = ["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"]
        return subprocess.run(bwrap, capture_output=True).returncode == 0
    except OSError:
        return False


PROBE = """
import json, os, socket
def reach(host, port):
    try:
        with socket.create_connection((host, port), 5) as s:
            s.sendall(b'hi')
            return s.recv(100).decode()
    except OSError:
        return 'blocked'
seen = {
    'model': reach('127.0.0.1', MODEL),
    'service': reach('127.0.0.1', SERVICE),
    'proxy': os.environ['HTTPS_PROXY'],
    'login': os.path.exists(LOGIN),
}
open('seen', 'w').write(json.dumps(seen))
print(json.dumps({'type': 'agent_end', 'messages': [], 'isTerminal': True}))
"""


@pytest.mark.skipif(not sandbox_starts(), reason="bubblewrap cannot run here")
def test_a_real_sandbox_reaches_its_model_and_nothing_else(
    server: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    login = tmp_path / "login"
    login.mkdir()
    (login / "models.yml").write_text(MODELS.format(port=server))
    tool = tmp_path / "tool"
    tool.mkdir()
    with socket.create_server(("127.0.0.1", 0)) as service:
        names = {"MODEL": server, "SERVICE": service.getsockname()[1], "LOGIN": str(login)}
        head = "".join(f"{name} = {value!r}\n" for name, value in names.items())
        (tool / "omp.py").write_text(head + PROBE)
        config = Omp(
            command=[os.path.realpath(sys.executable), str(tool / "omp.py")],
            sandbox=Sandbox(read_only=[tool]),
        )
        (tmp_path / "work").mkdir()
        profile = ModelProfile(model="home/m", agent_dir=login)
        spec = RunSpec("p", tmp_path / "work", tmp_path / "run", profile, 30, 0.5)
        result = OmpRunner(config).run(spec, lambda: True)
    assert json.loads((tmp_path / "work/seen").read_text()) == {
        "model": "hello from outside",
        "service": "blocked",
        "proxy": f"http://127.0.0.1:{PROXY_PORT}",
        "login": False,
    }
    assert result.secrets == ("a-key-written-in-the-file",)
