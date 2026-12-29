"""Run the Frappe app's own tests on a new site: FORGE_BENCH_IMAGE=... pytest tests/bench."""

from pathlib import Path

import pytest

from tests.bench.test_image import IMAGE, Pilot, git

APP = Path(__file__).parents[2] / "apps/software_factory"
pytestmark = pytest.mark.skipif(not IMAGE, reason="set FORGE_BENCH_IMAGE to a built image")


@pytest.mark.parametrize("gate", ["bench", "browser"])
def test_the_app_passes(tmp_path: Path, gate: str) -> None:
    app = Pilot(tmp_path, APP)
    run = app.run(git(app.repo, "rev-parse", "HEAD"), gate, FORGEZ_APP="software_factory")
    assert (run.exit_code, run.environment) == (0, "environment=ok")
    assert run.report["tests"]["skipped"] == 0
