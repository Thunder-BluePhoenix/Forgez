"""What the bridge writes. Task text, CI output and agent summaries are data, so all is escaped."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from itertools import groupby
from typing import Any

import discord

from controller.releases import ReleaseState, release_key
from controller.states import TERMINAL, State

Entry = dict[str, Any]
Release = dict[str, Any]
Task = dict[str, Any]

LIMIT = 2000  # Discord's cap on one message
NEEDS_PERSON = {State.BLOCKED, State.ESCALATED, State.REVIEW_PENDING}
NEXT = {
    State.DRAFT: "Read the scope, then approve it with the button or `/forge_approve`.",
    State.QUEUED: "An agent starts when a worker is free.",
    State.RUNNING: "The agent works in its own checkout.",
    State.RED_PENDING: "CI runs the new tests. They should fail at this point.",
    State.CI_PENDING: "CI runs on this commit.",
    State.REVIEW_PENDING: "Read the code and QA's evidence in the pull request, then merge or"
    " request changes.",
    State.BLOCKED: "Fix the cause or answer the question, then use `/forge_recheck` or"
    " `/forge_retry` with a note.",
    State.ESCALATED: "Decide whether to continue: `/forge_retry` or `/forge_cancel`.",
    State.CANCELLED: "Nothing more runs. An open pull request stays open.",
}

ROLE_NAMES = {
    "lead": "Lead",
    "test_writer": "Test writer",
    "developer": "Developer",
    "qa": "QA",
    "ci": "CI",
    "person": "You",
}


SILENT = (
    "**Alert:** the controller has not answered for 5 minutes. No task moves until it runs again."
    " On its machine, look at `systemctl status forgez-controller`."
)


# The steps of a release that people hear about. The others are in the dashboard.
RELEASE_NEWS = {
    ReleaseState.APPROVAL_PENDING: "is on staging and waits for approval",
    ReleaseState.APPROVED: "is approved for release",
    ReleaseState.REJECTED: "is rejected",
    ReleaseState.FAILED: "did not pass",
}
RELEASE_NEXT = {
    ReleaseState.APPROVAL_PENDING: "Try it on staging. Then approve it with the button or"
    " `/forge_release`, or reject it with a note. Approval deploys nothing to production.",
    ReleaseState.APPROVED: "A person can now take this exact version to production. ForgeZ does"
    " not do that.",
    ReleaseState.REJECTED: "Fix it with a new task, or try it again with `/forge_release`.",
    ReleaseState.FAILED: "Read the reason, then fix it with a new task or try it again with"
    " `/forge_release`.",
}


def safe(text: str, limit: int = 600) -> str:
    text = text.strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return discord.utils.escape_markdown(text, ignore_links=False)


def fit(text: str) -> str:
    return text if len(text) <= LIMIT else text[: LIMIT - 1] + "…"


def parse_task(text: str) -> int | None:
    """``FZ-001``, ``fz-1`` and ``1`` all name task 1."""
    match = re.fullmatch(r"(?:fz-)?0*([1-9]\d{0,8})", text.strip(), re.IGNORECASE)
    return int(match[1]) if match else None


def thread_name(task: Task) -> str:
    return f"{task['key']} {task['title']}"[:100]


def scope(task: Task) -> str:
    criteria = "\n".join(f"- {item}" for item in task["acceptance"])
    return f"{task['requirement']}\n\nAcceptance criteria:\n{criteria}"


def card(task: Task) -> tuple[str, str | None]:
    """The first post in a thread, and the full scope as a file when it does not fit.

    Whoever approves must be able to read all of it, so it is never only cut short.
    """
    head = f"**{task['key']}: {safe(task['title'])}**\nRequested by {safe(task['created_by'])}."
    criteria = "\n".join(f"- {safe(item, LIMIT)}" for item in task["acceptance"])
    tail = f"\n\n**Next:** {NEXT[State.DRAFT]}" if task["state"] == State.DRAFT else ""
    requirement = safe(task["requirement"], 2 * LIMIT)
    full = f"{head}\n\n{requirement}\n\n**Acceptance criteria**\n{criteria}{tail}"
    # Some room is left for the mentions that go in front.
    if len(full) <= LIMIT - 200 and all(len(item) <= LIMIT for item in task["acceptance"]):
        return full, None
    short = f"{head}\n\n{safe(task['requirement'])}"
    return f"{short}\n\n**The full scope is in the attached file.**{tail}", scope(task)


def groups(entries: Iterable[Entry]) -> list[list[Entry]]:
    """Steps that were taken as one change belong in one message."""
    return [
        list(group)
        for _, group in groupby(entries, lambda e: (e["task_id"], e["at"], e["actor"], e["reason"]))
    ]


def update(entries: list[Entry], task: Task) -> str:
    """One message for one change. ``task`` may already be further along than ``entries``."""
    last = entries[-1]
    who = f"**{safe(last['actor'])}**"
    if last["from_state"] == last["to_state"]:
        return fit(f"{who}: {safe(last['reason'])}")
    state = State(last["to_state"])
    path = " → ".join([entries[0]["from_state"], *(e["to_state"] for e in entries)])
    lines = [f"{who} `{path}`", safe(last["reason"])]
    if last["handoff"]:
        passed = json.loads(last["handoff"])
        roles = " → ".join(ROLE_NAMES[passed[end]] for end in ("sender", "recipient"))
        lines.append(f"**{roles}:** {passed['request']}")
    evidence = [f"commit `{last['head_sha'][:10]}`"] if last["head_sha"] else []
    evidence += [task["pr_url"]] if task["pr_url"] else []
    if evidence:
        lines.append(f"**Evidence:** {' · '.join(evidence)}")
    if state in NEXT:
        lines.append(f"**Next:** {NEXT[state]}")
    return fit("\n".join(lines))


def alert(entry: Entry) -> str:
    kind = "Alert" if entry["kind"] == "raised" else "Cleared"
    return f"**{kind}:** {safe(entry['message'])}"


def release(shown: Release) -> str:
    """How a release stands, with what a person needs to decide."""
    state = ReleaseState(shown["state"])
    lines = [f"**{shown['key']}** `{state}`", safe(shown["reason"])]
    if state is ReleaseState.DEPLOYING:
        lines[-1] = safe(shown["step"])
    if shown["tasks"]:
        lines.append(f"Tasks: {safe(', '.join(shown['tasks']))}")
    if shown["checks"]:
        failed = [check["name"] for check in shown["checks"] if not check["ok"]]
        result = f"failed: {safe(', '.join(failed))}" if failed else "all passed"
        lines.append(f"Checks on staging: {result}. Patches that ran: {len(shown['patches'])}")
    lines.append(f"**Evidence:** commit `{shown['sha'][:10]}` · {shown['pr_url']}")
    if shown["staging_url"]:
        lines.append(f"Staging: {shown['staging_url']}")
    if state in RELEASE_NEXT:
        lines.append(f"**Next:** {RELEASE_NEXT[state]}")
    return fit("\n".join(lines))


def release_news(event: Entry, shown: Release) -> str:
    """One step of a release. ``shown`` may already be further along."""
    state = ReleaseState(event["to_state"])
    lines = [f"**{release_key(event['release_id'])}** {RELEASE_NEWS[state]}."]
    if shown["state"] == state:
        return fit(f"{lines[0]}\n{release(shown)}")
    return fit(f"{lines[0]}\n{safe(event['reason'])}")


def parse_release(text: str) -> int | None:
    """``R-001``, ``r-1`` and ``1`` all name release 1."""
    match = re.fullmatch(r"(?:r-)?0*([1-9]\d{0,8})", text.strip(), re.IGNORECASE)
    return int(match[1]) if match else None


def status(task: Task, project_paused: bool) -> str:
    lines = [f"**{task['key']}: {safe(task['title'])}**", f"State: `{task['state']}`"]
    if task["paused"]:
        lines[-1] += ", paused"
    if project_paused:
        lines[-1] += ", and the whole project is paused"
    if task["reason"]:
        lines.append(f"Reason: {safe(task['reason'])}")
    if task["waits_for"]:
        lines.append(f"Waits for {safe(task['waits_for'])}")
    if task["attempts"]:
        attempt = task["attempts"][-1]
        lines.append(
            f"Attempt {attempt['number']}: {attempt['kind'].replace('_', ' ')} with"
            f" {safe(attempt['model'])}, {attempt['outcome'] or 'running'}"
        )
    lines.append(
        f"Repairs used: {task['repair_attempts']}. QA rounds: {task['discussion_rounds']}."
        f" Review rounds: {task['review_rounds']}."
        f" Cost: ${task['cost_usd']:.2f} of ${task['budget_usd']:.2f}."
    )
    if task["head_sha"]:
        lines.append(f"Commit: `{task['head_sha'][:10]}`")
    if task["pr_url"]:
        lines.append(f"Pull request: {task['pr_url']}")
    return fit("\n".join(lines))


def overview(tasks: list[Task], project: dict[str, Any], thread: dict[int, int | None]) -> str:
    lines = [f"**{safe(project['id'])}** is {'paused' if project['paused'] else 'running'}."]
    month = project["month"]
    budget = f" of ${month['budget_usd']:.2f}" if month["budget_usd"] is not None else ""
    lines[0] += f" ${month['spent_usd']:.2f}{budget} spent this month."
    if project["halted"]:
        lines.append(f"No agent runs: {safe(project['halted'])}.")
    active = [task for task in tasks if task["state"] not in TERMINAL]
    if not active:
        lines.append("No open tasks. Start one with `/forge_task`.")
    for task in reversed(active):
        link = f" <#{thread[task['id']]}>" if thread.get(task["id"]) else ""
        paused = " (paused)" if task["paused"] else " (waiting)" if task["waits_for"] else ""
        line = f"- {task['key']} `{task['state']}`{paused} {safe(task['title'], 80)}{link}"
        if len("\n".join([*lines, line])) > LIMIT - 40:
            lines.append("- …and older tasks")
            break
        lines.append(line)
    return "\n".join(lines)
