from pathlib import Path

import pytest

from adapters.omp import RunResult, Status
from controller.check import check_models
from tests.conftest import ScriptedRunner, make_config, write


def test_each_model_in_use_is_checked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = make_config(tmp_path)
    config.data_dir.mkdir()
    runner = ScriptedRunner()
    runner.steps = [write("ready.txt", "ready"), lambda _: RunResult(Status.FAILED, "bad key")]
    assert not check_models(config, runner)
    out = capsys.readouterr().out
    assert "ok      gpt: openai/test-writer" in out
    assert "FAILED  coder: anthropic/developer: bad key" in out
    assert not list(config.data_dir.iterdir())


def test_a_model_that_only_talks_is_not_ready(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.data_dir.mkdir()
    runner = ScriptedRunner()
    runner.steps = [lambda _: None]
    assert not check_models(config, runner)
