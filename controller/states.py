"""The task lifecycle and the only transitions it allows."""

from __future__ import annotations

from enum import StrEnum


class State(StrEnum):
    DRAFT = "DRAFT"
    APPROVED = "APPROVED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    PR_OPEN = "PR_OPEN"
    # The failing-test commit is in CI. A failure here is the wanted result.
    RED_PENDING = "RED_PENDING"
    CI_PENDING = "CI_PENDING"
    FIX_REQUIRED = "FIX_REQUIRED"
    REVIEW_PENDING = "REVIEW_PENDING"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    MERGED = "MERGED"
    BLOCKED = "BLOCKED"
    ESCALATED = "ESCALATED"
    CANCELLED = "CANCELLED"


class Phase(StrEnum):
    RED = "red"
    GREEN = "green"


class Kind(StrEnum):
    """Why an attempt runs."""

    PLAN = "plan"
    WRITE_TESTS = "write_tests"
    IMPLEMENT = "implement"
    REPAIR = "repair"
    REVIEW_FIX = "review_fix"
    QA = "qa"
    TRIAGE = "triage"


# The key under ``roles`` in the config that does each kind of work.
ROLES = {
    Kind.PLAN: "lead",
    Kind.WRITE_TESTS: "test_writer",
    Kind.IMPLEMENT: "developer",
    Kind.REPAIR: "developer",
    Kind.REVIEW_FIX: "developer",
    Kind.QA: "qa",
    Kind.TRIAGE: "lead",
}


S = State
TERMINAL = frozenset({S.MERGED, S.CANCELLED})
_STOPS = {S.BLOCKED, S.ESCALATED, S.CANCELLED}

TRANSITIONS: dict[State, set[State]] = {
    S.DRAFT: {S.APPROVED, S.CANCELLED},
    S.APPROVED: {S.QUEUED} | _STOPS,
    S.QUEUED: {S.RUNNING, S.MERGED} | _STOPS,
    S.RUNNING: {S.PR_OPEN, S.RED_PENDING, S.CI_PENDING, S.FIX_REQUIRED, S.QUEUED} | _STOPS,
    S.PR_OPEN: {S.RED_PENDING, S.CI_PENDING} | _STOPS,
    S.RED_PENDING: {S.QUEUED, S.MERGED} | _STOPS,
    S.CI_PENDING: {S.QUEUED, S.FIX_REQUIRED, S.REVIEW_PENDING, S.MERGED} | _STOPS,
    S.FIX_REQUIRED: {S.QUEUED} | _STOPS,
    S.REVIEW_PENDING: {S.CHANGES_REQUESTED, S.MERGED} | _STOPS,
    S.CHANGES_REQUESTED: {S.QUEUED} | _STOPS,
    # Only a person moves a task out of these two, except that a merge is a fact.
    S.BLOCKED: {S.QUEUED, S.RED_PENDING, S.CI_PENDING, S.MERGED, S.CANCELLED},
    S.ESCALATED: {S.QUEUED, S.MERGED, S.CANCELLED},
    S.MERGED: set(),
    S.CANCELLED: set(),
}
