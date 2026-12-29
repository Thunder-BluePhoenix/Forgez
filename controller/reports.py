"""What the lead and QA must answer with. The controller acts only on a valid answer."""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


def _inside(value: str) -> str:
    path = PurePosixPath(value.removesuffix("/**"))
    if path.is_absolute() or ".." in path.parts or "*" in str(path):
        raise ValueError("name a file or directory in the repository, without wildcards")
    return str(path)


RepoPath = Annotated[Text, AfterValidator(_inside)]
FENCED = re.compile(r"```(?:json)?\s*\n(.*?)\n\s*```", re.DOTALL)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Plan(Answer):
    """The lead's answer before any test is written."""

    decision: Literal["ready", "ask"]
    message: Text
    # What the task will change. Tasks that name the same files take turns.
    files: list[RepoPath] = Field([], max_length=50)

    @model_validator(mode="after")
    def _names_files(self) -> Plan:
        if self.decision == "ready" and not self.files:
            raise ValueError("files must name what the task will change")
        return self


class Ruling(Answer):
    """The lead's answer to a defect that QA reported."""

    decision: Literal["fix", "return_to_qa", "ask"]
    message: Text


class Finding(Answer):
    criterion: int
    result: Literal["met", "not_met", "unclear"]
    evidence: Text


class Report(Answer):
    """QA's answer. The verdict is worked out from the findings, not asked for."""

    findings: list[Finding]
    # Something that broke but that no criterion names, such as existing behaviour.
    other_defects: list[Text] = Field([], max_length=20)

    @property
    def defects(self) -> list[str]:
        return [
            f"Criterion {f.criterion} {f.result.replace('_', ' ')}: {f.evidence}"
            for f in self.findings
            if f.result != "met"
        ] + list(self.other_defects)


def parse[A: Answer](model: type[A], text: str) -> A:
    """Read the JSON object in an agent's last message. Raises ValueError if it is not usable."""
    blocks = FENCED.findall(text)
    source = blocks[-1] if blocks else text[text.find("{") : text.rfind("}") + 1]
    try:
        return model.model_validate_json(source)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'answer'}: {e['msg']}" for e in error.errors()[:5]
        )
        raise ValueError(f"the last message was not the required JSON object: {problems}") from None


def parse_report(text: str, criteria: int) -> Report:
    report = parse(Report, text)
    if sorted(f.criterion for f in report.findings) != list(range(1, criteria + 1)):
        raise ValueError(f"findings must cover each criterion from 1 to {criteria} exactly once")
    return report


def evidence_text(report: Report, acceptance: list[str], tests: list[str]) -> str:
    """The report for a person or another agent to read."""
    lines = []
    for finding in sorted(report.findings, key=lambda f: f.criterion):
        lines += [
            f"{finding.criterion}. [{finding.result.replace('_', ' ')}] "
            f"{acceptance[finding.criterion - 1]}",
            f"   {finding.evidence}",
        ]
    lines += [f"Other defect: {defect}" for defect in report.other_defects]
    lines.append("Test files added by QA: " + (", ".join(tests) or "none"))
    return "\n".join(lines)


def dump(report: Report, tests: list[str]) -> str:
    return json.dumps({"report": report.model_dump(), "tests": tests})


def load(stored: str) -> tuple[Report, list[str]]:
    data: dict[str, Any] = json.loads(stored)
    return Report.model_validate(data["report"]), data["tests"]
