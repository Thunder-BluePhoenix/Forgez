"""Which approved model does a run, and what each model's work cost and was worth.

The config decides which models a role may use. This only picks among those, and the audit trail
says why whenever the pick is not the one listed under ``roles``.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

from controller.config import Config, Roles
from controller.states import ROLES, Kind
from controller.store import Attempt, Choice, Store, Task


@dataclass
class Record:
    """What one model did in one role."""

    runs: int = 0
    good: int = 0
    bad: int = 0
    unavailable: int = 0
    seconds: float = 0
    input_tokens: int = 0
    output_tokens: int = 0
    # What OMP says the runs would cost by use, and the part of it that somebody is billed.
    cost_usd: float = 0
    billed_usd: float = 0

    def add(self, attempt: Attempt) -> None:
        self.runs += 1
        self.good += attempt["verdict"] == "good"
        self.bad += attempt["verdict"] == "bad"
        self.unavailable += attempt["outcome"] == "unavailable"
        if attempt["finished_at"]:
            self.seconds += attempt["finished_at"] - attempt["started_at"]
        usage = json.loads(attempt["usage"])
        self.input_tokens += usage.get("input_tokens", 0)
        self.output_tokens += usage.get("output_tokens", 0)
        self.cost_usd += attempt["cost_usd"]
        if attempt["billing"] == "api":
            self.billed_usd += attempt["cost_usd"]

    @property
    def judged(self) -> int:
        return self.good + self.bad

    @property
    def good_rate(self) -> float | None:
        return self.good / self.judged if self.judged else None

    @property
    def billed_per_good(self) -> float | None:
        """Bad runs are paid for too, so they make each good one dearer."""
        return self.billed_usd / self.good if self.good else None


class Router:
    def __init__(self, config: Config, store: Store) -> None:
        self.config = config
        self.rules = config.routing
        self.store = store

    def pick(self, task: Task) -> Choice:
        role = ROLES[Kind(task["next_kind"])]
        name, why = self._pick(role, self.store.attempts(task["id"]))
        profile = self.config.models[name]
        return Choice(role, profile.model, name, profile.billing, why)

    def _pick(self, role: str, earlier: list[Attempt]) -> tuple[str, str]:
        names = self.config.profiles(role)
        if len(names) == 1:
            return names[0], ""
        ranked, why = self._ranked(role)
        skipped = {name: "its provider failed" for name in self.resting() if name in names}
        for name in names:
            if name not in skipped and (bad := self._bad_in_a_row(role, name, earlier)):
                skipped[name] = f"its last {bad} results in this task were bad"
        # With nothing better left, a model that rests or did badly is still tried again.
        pool = (
            [name for name in ranked if name not in skipped]
            or [name for name in ranked if name not in self.resting()]
            or ranked
        )
        used = [a["profile"] for a in earlier if a["role"] == role and a["profile"] in names]
        if used and used[-1] in pool:
            return used[-1], ""  # one model stays with a task, so that its results compare
        first = used[-1] if used else ranked[0]
        if pool[0] != first and first in skipped:
            return pool[0], f"instead of {first}: {skipped[first]}"
        return pool[0], why

    def _bad_in_a_row(self, role: str, name: str, earlier: list[Attempt]) -> int:
        """How many, if that is enough to switch, else 0."""
        limit, bad = self.config.policy(role).switch_after, 0
        for attempt in reversed(earlier):
            if (attempt["role"], attempt["profile"]) != (role, name) or not attempt["verdict"]:
                continue
            if attempt["verdict"] == "good":
                break
            bad += 1
        return bad if limit and bad >= limit else 0

    def _ranked(self, role: str) -> tuple[list[str], str]:
        """The role's models, best first, and what put the first one there."""
        names = self.config.profiles(role)
        if self.config.policy(role).choose == "order":
            return names, ""
        records, rules = self._records(role), self.rules

        def rank(name: str) -> tuple[float, ...]:
            record = records[name]
            if record.judged < rules.min_results:
                return 0, record.judged
            rate, price = record.good_rate or 0, record.billed_per_good
            if price is not None and rate >= rules.min_good_rate:
                return 1, price, -rate
            return 2, -rate

        ranked = sorted(names, key=rank)
        best = records[ranked[0]]
        if best.judged < rules.min_results:
            why = f"on trial, with {best.judged} of {rules.min_results} results"
        elif best.billed_per_good is not None and (best.good_rate or 0) >= rules.min_good_rate:
            why = f"cheapest good results, ${best.billed_per_good:.2f} each"
        else:
            why = "most good results, although too few are good"
        return ranked, why

    def _records(self, role: str) -> dict[str, Record]:
        """For each profile's present model only: another model's results say nothing about it."""
        found = self._all_records()
        return {
            name: found.get((role, name, self.config.models[name].model), Record())
            for name in self.config.profiles(role)
        }

    def _all_records(self) -> dict[tuple[str, str, str], Record]:
        since = self.store.clock() - self.rules.window_days * 86400
        records: dict[tuple[str, str, str], Record] = {}
        for attempt in self.store.attempts_since(since):
            key = attempt["role"], attempt["profile"], attempt["model"]
            records.setdefault(key, Record()).add(attempt)
        return records

    def failures(self) -> dict[str, Attempt]:
        """Models in use whose provider failed at their last run."""
        in_use = {name for role in Roles.model_fields for name in self.config.profiles(role)}
        return {k: v for k, v in self.store.provider_failures().items() if k in in_use}

    def resting(self) -> set[str]:
        since = self.store.clock() - self.rules.rest_minutes * 60
        return {k for k, v in self.failures().items() if v["finished_at"] > since}

    def has_other(self, role: str, name: str) -> bool:
        """Whether another model could take over from this one now."""
        return bool(set(self.config.profiles(role)) - self.resting() - {name})

    def table(self) -> dict[str, Any]:
        """Every role, the models it may use or has used, and the next new task's model."""
        records, resting = self._all_records(), self.resting()
        roles = []
        for role in Roles.model_fields:
            following, why = self._pick(role, [])
            allowed = {
                (name, self.config.models[name].model) for name in self.config.profiles(role)
            }
            rows = [(n, self.config.models[n].model) for n in self.config.profiles(role)]
            rows += [(p, m) for r, p, m in records if r == role and (p, m) not in allowed]
            models = []
            for name, model in rows:
                record = records.get((role, name, model), Record())
                approved = (name, model) in allowed
                models.append(
                    {
                        "profile": name,
                        "model": model,
                        "approved": approved,
                        "billing": self.config.models[name].billing if approved else None,
                        "resting": approved and name in resting,
                        **asdict(record),
                        "good_rate": record.good_rate,
                        "billed_per_good_usd": record.billed_per_good,
                    }
                )
            roles.append(
                {
                    "role": role,
                    "choose": self.config.policy(role).choose,
                    "next": following,
                    "why": why,
                    "models": models,
                }
            )
        return {
            "window_days": self.rules.window_days,
            "min_results": self.rules.min_results,
            "min_good_rate": self.rules.min_good_rate,
            "roles": roles,
        }
