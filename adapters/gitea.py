"""Gitea: webhook intake and the few API calls the controller needs.

Checked against Gitea 28.5.0.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urljoin

import httpx

MAX_LOG_CHARS = 12_000
QA_SECTION = re.compile(r"<!-- forgez:qa -->.*<!-- /forgez:qa -->", re.DOTALL)
JOB_URL = re.compile(r"/actions/runs/\d+/jobs/(\d+)$")

PULL_EVENTS = {
    "pull_request",
    "pull_request_sync",
    "pull_request_review_approved",
    "pull_request_review_rejected",
    "pull_request_review_comment",
}


def signature_ok(secret: str, body: bytes, signature: str) -> bool:
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())


@dataclass(frozen=True)
class Event:
    type: str
    dedupe_key: str
    payload: dict[str, Any]


def normalize(event_type: str, repo: str, body: dict[str, Any], digest: str) -> Event | None:
    """Reduce a webhook to the fields the controller uses, or None if it is not relevant."""
    if event_type == "workflow_run":
        run = body["workflow_run"]
        if body["action"] != "completed":
            return None
        return Event(
            type="ci.completed",
            # A replayed delivery has a new delivery ID but the same run, attempt and commit.
            dedupe_key=f"ci:{repo}:{run['id']}:{run['run_attempt']}:{run['head_sha']}",
            payload={
                "repo": repo,
                "prs": [pr["number"] for pr in run.get("pull_requests") or []],
                "head_sha": run["head_sha"],
                "run_id": run["id"],
                "run_attempt": run["run_attempt"],
                "result": run.get("conclusion"),
                "evidence_ref": run["html_url"],
            },
        )
    if event_type in PULL_EVENTS:
        return Event(
            type=f"{event_type}.{body['action']}",
            dedupe_key=f"body:{digest}",
            payload={
                "repo": repo,
                "prs": [body["number"]],
                "head_sha": body["pull_request"]["head"]["sha"],
                "sender": body["sender"]["login"],
            },
        )
    return None


class Verdict(StrEnum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILURE = "failure"
    # Cancelled, skipped or broken setup: no evidence about the code either way.
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class CheckResult:
    verdict: Verdict
    detail: str
    job_ids: list[int] = field(default_factory=list)


class GiteaClient:
    def __init__(
        self, url: str, repo: str, token: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.repo = repo
        self._web = f"{url.rstrip('/')}/"
        self.clone_url = f"{url.rstrip('/')}/{repo}.git"
        self._http = httpx.Client(
            base_url=f"{url.rstrip('/')}/api/v1/repos/{repo}",
            headers={"Authorization": f"token {token}"},
            timeout=20,
            transport=transport,
        )

    def _get(self, path: str, **params: Any) -> Any:
        response = self._http.get(path, params=params)
        response.raise_for_status()
        return response.json()

    def _pages(self, path: str, key: str | None = None, **params: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for page in range(1, 101):
            data = self._get(path, page=page, limit=50, **params)
            batch = (data[key] if key else data) or []
            found += batch
            if not batch:
                return found
        raise RuntimeError(f"{path} has too many pages")

    def pull(self, number: int) -> dict[str, Any]:
        return self._get(f"/pulls/{number}")

    def branch(self, name: str) -> dict[str, Any]:
        return self._get(f"/branches/{name}")

    def merged_pull(self, sha: str) -> dict[str, Any] | None:
        """The pull request whose merge made this commit, if one did."""
        response = self._http.get(f"/commits/{sha}/pull")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        pull = response.json()
        return pull if pull["merged"] and pull["merge_commit_sha"] == sha else None

    def pulls(self) -> list[dict[str, Any]]:
        """Every pull request, open or not, newest first."""
        return self._pages("/pulls", state="all")

    def ensure_pull(self, branch: str, base: str, title: str, body: str) -> dict[str, Any]:
        """Open the pull request, or return the open one a crashed attempt already made."""
        for pull in self._pages("/pulls", state="open"):
            if pull["head"]["ref"] == branch and pull["base"]["ref"] == base:
                return pull
        response = self._http.post(
            "/pulls", json={"head": branch, "base": base, "title": title, "body": body}
        )
        response.raise_for_status()
        return response.json()

    def request_review(self, number: int, reviewers: list[str]) -> None:
        response = self._http.post(
            f"/pulls/{number}/requested_reviewers", json={"reviewers": reviewers}
        )
        response.raise_for_status()

    def publish_qa(self, number: int, sha: str, context: str, summary: str, details: str) -> None:
        """Show QA's verdict on a commit. Safe to repeat: it replaces what is there."""
        pull = self.pull(number)
        # A code block, longer than any inside it, keeps agent text from becoming markup.
        longest = max((len(run) for run in re.findall(r"`+", details)), default=0)
        fence = "`" * max(3, longest + 1)
        section = (
            f"<!-- forgez:qa -->\n**QA on {sha}:** {summary}\n\n"
            f"{fence}text\n{details}\n{fence}\n<!-- /forgez:qa -->"
        )
        body, found = QA_SECTION.subn(lambda _: section, pull["body"] or "")
        if not found:
            body = f"{body}\n\n{section}".strip()
        response = self._http.patch(f"/pulls/{number}", json={"body": body})
        response.raise_for_status()
        # Last, because branch protection may let a person merge once this is here.
        response = self._http.post(
            f"/statuses/{sha}",
            json={
                "context": context,
                "state": "success",
                "description": summary,
                "target_url": pull["html_url"],
            },
        )
        response.raise_for_status()

    def change_requests(self, number: int, after_id: int) -> list[dict[str, Any]]:
        """Undismissed "request changes" reviews newer than ``after_id``, with inline comments."""
        found = []
        for review in self._pages(f"/pulls/{number}/reviews"):
            if (
                review["id"] > after_id
                and review["state"] == "REQUEST_CHANGES"
                and not review["dismissed"]
                and review["user"]
            ):
                login = review["user"]["login"]
                # Gitea also puts other people's replies here. They are not the reviewer's word.
                comments = [
                    comment
                    for comment in self._get(f"/pulls/{number}/reviews/{review['id']}/comments")
                    or []
                    if (comment.get("user") or {}).get("login") == login
                ]
                found.append(
                    {
                        "id": review["id"],
                        "login": login,
                        "commit_id": review["commit_id"],
                        "body": review["body"],
                        "comments": [f"{c['path']}: {c['body']}" for c in comments],
                    }
                )
        return found

    def checks(self, sha: str, required: list[str], infra: list[str]) -> CheckResult:
        """Judge the required checks for one exact commit."""
        latest = {s["context"]: s for s in self._pages(f"/commits/{sha}/status", "statuses")}
        failed: list[str] = []
        jobs: list[int] = []
        waiting: list[str] = []
        unclear: list[str] = []
        for context in dict.fromkeys([*infra, *required]):
            status = latest.get(context)
            state = status["status"] if status else "pending"
            if status is None or state == "pending":
                waiting.append(context)
            elif state == "failure":
                job_id = self._job_id(status)
                # Gitea reports a cancelled job as "failure" here; only the job says which.
                conclusion = self._get(f"/actions/jobs/{job_id}")["conclusion"] if job_id else None
                if conclusion in ("cancelled", "skipped"):
                    unclear.append(f"{context} was {conclusion}")
                elif context in infra:
                    unclear.append(f"setup check {context} failed")
                else:
                    failed.append(context)
                    jobs += [job_id] if job_id else []
            elif state != "success":
                unclear.append(f"{context} reported {state}")
        if unclear:
            return CheckResult(Verdict.INCONCLUSIVE, "; ".join(unclear))
        if waiting:
            return CheckResult(Verdict.PENDING, "waiting for " + ", ".join(waiting))
        if failed:
            return CheckResult(Verdict.FAILURE, "failed: " + ", ".join(failed), jobs)
        return CheckResult(Verdict.SUCCESS, "all required checks passed")

    def evidence(self, number: int, sha: str) -> dict[str, Any]:
        """What a person needs to judge a pull request, with the checks of one exact commit."""
        pull = self.pull(number)
        statuses = {s["context"]: s for s in self._pages(f"/commits/{sha}/status", "statuses")}
        return {
            "state": "merged" if pull["merged"] else pull["state"],
            "head_sha": pull["head"]["sha"],
            "checks": [self._check(status) for status in statuses.values()],
            "files": [
                {
                    "path": file["filename"],
                    "status": file["status"],
                    "additions": file["additions"],
                    "deletions": file["deletions"],
                }
                for file in self._pages(f"/pulls/{number}/files")
            ],
            "reviews": [
                {
                    "login": review["user"]["login"],
                    "state": review["state"],
                    "commit_id": review["commit_id"],
                    "body": review["body"],
                }
                for review in self._pages(f"/pulls/{number}/reviews")
                if review["user"] and not review["dismissed"]
            ],
        }

    def _check(self, status: dict[str, Any]) -> dict[str, Any]:
        state, job_id = status["status"], self._job_id(status)
        if state == "failure" and job_id:
            # Gitea reports a cancelled job as "failure" here; only the job says which.
            state = self._get(f"/actions/jobs/{job_id}")["conclusion"] or state
        # Any program with a token can set this address, so accept only a web page.
        url = urljoin(self._web, status.get("target_url") or "")
        return {
            "context": status["context"],
            "state": state,
            "description": status.get("description") or "",
            "url": url if url.startswith(("https://", "http://")) else self._web,
        }

    @staticmethod
    def _job_id(status: dict[str, Any]) -> int | None:
        match = JOB_URL.search(status.get("target_url") or "")
        return int(match[1]) if match else None

    def logs(self, job_ids: list[int]) -> str:
        """The end of each failed job's log, which is where the failure is."""
        parts = []
        for job_id in job_ids:
            response = self._http.get(f"/actions/jobs/{job_id}/logs")
            text = response.text[-MAX_LOG_CHARS:] if response.is_success else "(log not available)"
            parts.append(f"--- job {job_id} ---\n{text}")
        return "\n".join(parts)
