"""Make one small real call with each model in use, before trusting it with a task."""

from __future__ import annotations

import tempfile
from pathlib import Path

from adapters.omp import AgentRunner, RunSpec, Status
from controller.config import Config, Roles

PROMPT = "Create a file named ready.txt that contains the word ready. Change nothing else.\n"
MAX_SECONDS = 120
MAX_COST_USD = 0.25


def check_models(config: Config, runner: AgentRunner) -> bool:
    """Run each model a role may use in the real sandbox and print the outcome."""
    good = True
    for name in dict.fromkeys(p for role in Roles.model_fields for p in config.profiles(role)):
        profile = config.models[name]
        with tempfile.TemporaryDirectory(dir=config.data_dir, prefix="check-") as scratch:
            workdir = Path(scratch, "work").resolve()
            workdir.mkdir()
            spec = RunSpec(
                prompt=PROMPT,
                workdir=workdir,
                run_dir=Path(scratch, "run").resolve(),
                profile=profile,
                max_seconds=MAX_SECONDS,
                max_cost_usd=MAX_COST_USD,
            )
            result = runner.run(spec, lambda: True)
            wrote = (workdir / "ready.txt").is_file()
        if result.status is Status.SUCCESS and wrote:
            print(f"ok      {name}: {profile.model}, ${result.cost_usd:.4f}")
        else:
            good = False
            why = result.summary if result.status is not Status.SUCCESS else "it wrote no file"
            print(f"FAILED  {name}: {profile.model}: {why}")
    return good
