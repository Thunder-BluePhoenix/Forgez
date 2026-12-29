"""What the project knows: its files, its merged work orders and approved documents.

An index is made for one commit and one reader. It holds only what is part of that commit's
history and what that reader may see. It lives in memory and is made again when something
changes, so there is no second copy to protect, back up or bring up to date.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any

from controller import passages, reports
from controller.config import Access, Config, KnowledgeFolder
from controller.policy import matches
from controller.screen import find_secret, known_secrets, secret_file
from controller.states import State
from controller.store import Store, Task, task_key
from controller.workspace import Workspace

MAX_FILE_BYTES = 400_000
MAX_TOTAL_BYTES = 60_000_000
KEPT_INDEXES = 2
MAX_QUERY_WORDS = 64
MAX_NAMES = 20
BRIEF_ITEMS = 8
# How much of an item's score its neighbours get, shared between them.
NEIGHBOUR_SHARE = 0.4
DOCUMENTS = {".md", ".rst", ".txt", ".adoc"}
# Written by tools, so they would only crowd out the rest.
GENERATED = (
    "**/package-lock.json",
    "**/yarn.lock",
    "**/pnpm-lock.yaml",
    "**/*.lock",
    "**/*.min.js",
    "**/*.min.css",
    "**/*.map",
    "**/*.po",
    "**/*.pot",
    "**/*.svg",
    "**/node_modules/**",
)
WORD = re.compile(r"\w+")
CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
# Each relation, and how it reads from the other end.
INVERSE = {
    "changed": "changed by",
    "tests": "tested by",
    "uses": "used by",
    "mentions": "mentioned in",
}


class KnowledgeError(Exception):
    pass


class ItemKind(StrEnum):
    REQUIREMENT = "requirement"
    CODE = "code"
    TEST = "test"
    DOCUMENT = "document"


@dataclass(frozen=True)
class Item:
    id: str
    kind: ItemKind
    title: str
    source: str  # where it came from: the commit, the people or the digest behind it
    text: str
    passages: list[passages.Passage]
    path: str = ""  # in the repository, or in its folder
    folder: str = ""


@dataclass(frozen=True)
class Hit:
    item: Item
    heading: str
    lines: tuple[int, int] | None
    snippet: str
    score: float
    because: str = ""  # set if only a link to a better match led here


@dataclass(frozen=True)
class LeftOut:
    item: str
    why: str


@dataclass
class Index:
    commit: str
    items: dict[str, Item] = field(default_factory=dict)
    left_out: list[LeftOut] = field(default_factory=list)
    # item -> relation -> other items, in both directions
    links: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.execute(
            "CREATE VIRTUAL TABLE passages USING fts5(item UNINDEXED, kind UNINDEXED,"
            " number UNINDEXED, title, heading, body, parts, tokenize='porter unicode61')"
        )

    def add(self, item: Item) -> None:
        self.items[item.id] = item
        rows = [
            (item.id, item.kind, number, f"{item.id} {item.title}", p.heading, p.text, _parts(p))
            for number, p in enumerate(item.passages)
        ]
        self._db.executemany("INSERT INTO passages VALUES (?,?,?,?,?,?,?)", rows)

    def link(self, item: str, relation: str, other: str) -> None:
        if item == other or item not in self.items or other not in self.items:
            return
        for one, name, two in ((item, relation, other), (other, INVERSE[relation], item)):
            known = self.links.setdefault(one, {}).setdefault(name, [])
            if two not in known:
                known.append(two)

    def search(self, query: str, kind: ItemKind | None = None, limit: int = 10) -> list[Hit]:
        """The best passage of each item that matches, and items linked to the best ones."""
        words = dict.fromkeys(w.lower() for w in WORD.findall(query) if len(w) > 1)
        if not words:
            return []
        terms = " OR ".join(f'"{word}"' for word in list(words)[:MAX_QUERY_WORDS])
        with self._lock:
            rows = self._db.execute(
                "SELECT item, number, -bm25(passages, 0, 0, 0, 4, 3, 1, 1),"
                " snippet(passages, 5, '', '', ' ... ', 24)"
                " FROM passages WHERE passages MATCH ? ORDER BY 3 DESC LIMIT 200",
                (terms,),
            ).fetchall()
        hits: dict[str, Hit] = {}
        for name, number, score, snippet in rows:
            if name not in hits:
                item = self.items[name]
                passage = item.passages[number]
                lines = None if item.kind is ItemKind.REQUIREMENT else (passage.first, passage.last)
                hits[name] = Hit(item, passage.heading, lines, " ".join(snippet.split()), score)
        for hit in list(hits.values())[:5]:
            around = [
                (r, o) for r, others in self.links.get(hit.item.id, {}).items() for o in others
            ]
            for relation, other in around:
                share = NEIGHBOUR_SHARE * hit.score / len(around)
                if other in hits:
                    old = hits[other]
                    hits[other] = Hit(
                        old.item,
                        old.heading,
                        old.lines,
                        old.snippet,
                        old.score + share,
                        old.because,
                    )
                else:
                    because = f"{hit.item.id} {relation} it"
                    if relation.endswith((" by", " in")):
                        because = f"{hit.item.id} is {relation} it"
                    hits[other] = Hit(self.items[other], "", None, "", share, because)
        ranked = sorted(hits.values(), key=lambda h: -h.score)
        return [h for h in ranked if kind is None or h.item.kind is kind][:limit]

    # What an agent gets: files, because its read-only tools can search those

    def file_of(self, item: Item) -> str | None:
        """Where ``write`` puts an item. Files of the repository are in the checkout instead."""
        if item.kind is ItemKind.REQUIREMENT:
            return f"requirements/{item.id}.md"
        return f"documents/{item.folder}/{item.path}" if item.folder else None

    def write(self, folder: Path) -> None:
        for item in self.items.values():
            if name := self.file_of(item):
                target = folder / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(item.text)
        lines = [
            " | ".join([_short(name), *_relations(self.links[name])]) for name in sorted(self.links)
        ]
        (folder / "links.md").write_text("\n".join(lines) + "\n")

    def brief(self, query: str, folder: Path) -> str:
        """The part of a prompt that says what there is and where to look first."""
        found = []
        for hit in self.search(query, limit=BRIEF_ITEMS):
            name = self.file_of(hit.item)
            where = str(folder / name) if name else hit.item.path
            about = [hit.item.kind, hit.item.title if hit.item.title != hit.item.path else ""]
            if hit.heading and hit.heading != hit.item.title:
                about.append(f'"{hit.heading}"')
            if hit.lines and hit.item.kind is not ItemKind.REQUIREMENT:
                about.append(f"lines {hit.lines[0]}-{hit.lines[1]}")
            about += [hit.because, *_relations(self.links.get(hit.item.id, {}), most=3)]
            found.append(f"- {where}: {'; '.join(x for x in about if x)}"[:500])
        parts = [
            f"Project knowledge for commit {self.commit[:10]} is in {folder}. Search it with your "
            "tools before you decide how something should work:",
            "- requirements/: the merged work orders in this commit, with decisions and files.\n"
            "- documents/: other documents a person approved for this project.\n"
            "- links.md: one line per file with its requirements, tests, users and documents.",
        ]
        if found:
            parts.append("Closest to this work order:\n" + "\n".join(found))
        return "\n".join(parts)


def query_for(task: Task) -> str:
    """The words of a work order, to find what is closest to it."""
    return "\n".join([task["title"], *json.loads(task["acceptance"]), task["requirement"]])


def _parts(passage: passages.Passage) -> str:
    """The words inside camelCase names. The tokenizer already cuts at underscores."""
    names = {w for w in WORD.findall(f"{passage.heading} {passage.text}") if not w.islower()}
    split = (CAMEL.findall(name) for name in sorted(names))
    return " ".join(" ".join(words) for words in split if len(words) > 1)


def _short(name: str) -> str:
    return name.removeprefix("repo:")


def _relations(links: dict[str, list[str]], most: int = MAX_NAMES) -> list[str]:
    found = []
    for relation, others in links.items():
        names = [_short(name) for name in others[:most]]
        if len(others) > most:
            names.append(f"and {len(others) - most} more")
        found.append(f"{relation} {', '.join(names)}")
    return found


def _day(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d")


def _text(data: bytes) -> str | None:
    if b"\0" in data:
        return None
    try:
        return data.decode()
    except UnicodeDecodeError:
        return None


class Knowledge:
    def __init__(self, config: Config, store: Store, workspace: Workspace) -> None:
        self.config = config
        self.store = store
        self.workspace = workspace
        self._lock = threading.Lock()
        self._made: dict[Any, Index] = {}

    def for_role(self, commit: str, role: str) -> Index:
        return self._index(commit, [f for f in self._folders() if role in f.roles])

    def for_person(self, access: Access) -> Index:
        """The base branch as it is now, for a person with this access."""
        base = self.config.base_branch
        commit = self.workspace.remote_head(base)
        if commit is None:
            raise KnowledgeError(f"{base} does not exist")
        if not self.workspace.has(commit):
            self.workspace.fetch()
        return self._index(commit, [f for f in self._folders() if access.allows(f.access)])

    def _folders(self) -> list[KnowledgeFolder]:
        return self.config.knowledge.folders if self.config.knowledge else []

    def _index(self, commit: str, folders: list[KnowledgeFolder]) -> Index:
        with self._lock:
            files = {folder.name: list(_walk(folder)) for folder in folders}
            stamp = [
                (name, rel, stat.st_mtime_ns, stat.st_size)
                for name, found in files.items()
                for _, rel, stat in found
            ]
            key = (commit, self.store.last_audit_id(), tuple(files), tuple(stamp))
            index = self._made.pop(key, None) or self._make(commit, files)
            self._made[key] = index
            while len(self._made) > KEPT_INDEXES:
                del self._made[next(iter(self._made))]
            return index

    def _make(self, commit: str, folders: dict[str, list[Found]]) -> Index:
        index = Index(commit)
        self._known = known_secrets(self.config)
        paths = self._add_repository(index)
        self._add_requirements(index, paths)
        self._add_folders(index, folders)
        for item in list(index.items.values()):
            if item.kind is ItemKind.DOCUMENT:
                for name in passages.mentions(item.text):
                    index.link(item.id, "mentions", name if name in index.items else f"repo:{name}")
        return index

    def _screened(self, index: Index, item: Item) -> bool:
        """Add the item, unless it may hold a secret."""
        if why := find_secret(item.text, self._known) or find_secret(item.title, self._known):
            index.left_out.append(LeftOut(item.id, f"it may hold {why}"))
            return False
        index.add(item)
        return True

    def _add_repository(self, index: Index) -> set[str]:
        """Add the commit's own files. Returns every path in it."""
        exclude = self.config.knowledge.exclude if self.config.knowledge else []
        sizes = self.workspace.sizes(index.commit)
        wanted: dict[str, str] = {}
        total = 0
        for path, (blob, size) in sorted(sizes.items()):
            if matches(path, (*GENERATED, *exclude)) or size > MAX_FILE_BYTES:
                continue
            if secret_file(path):
                index.left_out.append(LeftOut(f"repo:{path}", "files with this name hold secrets"))
                continue
            total += size
            if total > MAX_TOTAL_BYTES:
                index.left_out.append(
                    LeftOut(f"repo:{path}", "the repository is too large; use knowledge.exclude")
                )
                break
            wanted[path] = blob
        uses = {}
        for path, data in zip(wanted, self.workspace.contents(list(wanted.values())), strict=True):
            text = _text(data)
            if text is None:
                continue
            suffix = PurePosixPath(path).suffix.lower()
            module = passages.parse_python(text) if suffix == ".py" else None
            if matches(path, self.config.test_paths):
                kind = ItemKind.TEST
            else:
                kind = ItemKind.DOCUMENT if suffix in DOCUMENTS else ItemKind.CODE
            item = Item(
                id=f"repo:{path}",
                kind=kind,
                title=path,
                source=f"{self.config.repo} at {index.commit[:10]}",
                text=text,
                passages=passages.cut(text, suffix, module),
                path=path,
            )
            if self._screened(index, item) and module:
                uses[path] = passages.python_uses(module, path, sizes.__contains__)
        for path, others in uses.items():
            test = index.items[f"repo:{path}"].kind is ItemKind.TEST
            for used in sorted(others):
                tests = test and not matches(used, self.config.test_paths)
                index.link(f"repo:{path}", "tests" if tests else "uses", f"repo:{used}")
        return set(sizes)

    def _add_requirements(self, index: Index, paths: set[str]) -> None:
        """Add the merged work orders that are part of this commit's history."""
        tasks = [t for t in self.store.tasks() if t["state"] == State.MERGED]
        if not tasks:
            return
        history = self.workspace.ancestors(index.commit)
        reverted = self.workspace.reverted(index.commit)
        merged = []
        for task in tasks:
            # A database from before merge_sha still knows the branch's last commit.
            sha = task["merge_sha"] or task["head_sha"]
            if sha in history:
                audit = self.store.audit(task["id"])
                merge = next(row for row in reversed(audit) if row["to_state"] == State.MERGED)
                merged.append((merge["at"], sha, merge["actor"], task, audit))
            elif task["merge_sha"] is None:
                index.left_out.append(LeftOut(task_key(task["id"]), "its merge commit is unknown"))
        merged.sort(key=lambda entry: entry[0])

        changed = {task["id"]: self._changed(task) for _, _, _, task, _ in merged}
        changers = defaultdict(list)
        for _, _, _, task, _ in merged:
            for path in changed[task["id"]]:
                changers[path].append(task_key(task["id"]))
        for at, sha, who, task, audit in merged:
            key = task_key(task["id"])
            approved = self.store.approvals(task["id"])
            source = f"merged by {who} on {_day(at)} as {sha[:10]}"
            if approved:
                source = f"approved by {approved[-1]['approver']}, {source}"
            by = reverted.get(sha) or reverted.get(task["head_sha"])
            if by:
                source += f"; taken back by {by[:10]}"
            files = []
            for path in sorted(changed[task["id"]]):
                notes = []
                if path not in paths:
                    notes.append("not in this version")
                elif f"repo:{path}" not in index.items:
                    continue  # left out, for example because of a secret
                later = changers[path][changers[path].index(key) + 1 :]
                if later:
                    notes.append(f"changed again by {', '.join(later)}")
                files.append(f"- {path}" + (f" ({'; '.join(notes)})" if notes else ""))
            text = _requirement(task, audit, source, by, files)
            item = Item(
                id=key,
                kind=ItemKind.REQUIREMENT,
                title=task["title"],
                source=source,
                text=text,
                passages=passages.cut(text, ".md"),
            )
            if not self._screened(index, item):
                continue
            for path in sorted(changed[task["id"]]):
                if matches(path, self.config.test_paths):
                    index.link(f"repo:{path}", "tests", key)
                else:
                    index.link(key, "changed", f"repo:{path}")

    def _changed(self, task: Task) -> set[str]:
        """The files a merged task changed, however it was merged."""
        merge, head = task["merge_sha"], task["head_sha"]
        if merge is None:
            return self.workspace.changed_paths(f"{task['base_sha']}...{head}")
        # The second span is there for a rebase, which puts several commits on the base branch.
        spans = (f"{merge}^1..{merge}", f"{merge}^1...{head}")
        return set().union(*(self.workspace.changed_paths(span) for span in spans))

    def _add_folders(self, index: Index, folders: dict[str, list[Found]]) -> None:
        for name, files in folders.items():
            for path, rel, stat in files:
                item_id = f"{name}:{rel}"
                if secret_file(rel):
                    index.left_out.append(LeftOut(item_id, "files with this name hold secrets"))
                    continue
                if stat.st_size > MAX_FILE_BYTES:
                    index.left_out.append(LeftOut(item_id, "it is too large"))
                    continue
                data = path.read_bytes()
                text = _text(data)
                if text is None:
                    index.left_out.append(LeftOut(item_id, "it is not a text file"))
                    continue
                digest = hashlib.sha256(data).hexdigest()[:12]
                self._screened(
                    index,
                    Item(
                        id=item_id,
                        kind=ItemKind.DOCUMENT,
                        title=rel,
                        source=f"folder {name}, sha256 {digest}, changed {_day(stat.st_mtime)}",
                        text=text,
                        passages=passages.cut(text, path.suffix.lower()),
                        path=rel,
                        folder=name,
                    ),
                )


Found = tuple[Path, str, os.stat_result]


def _walk(folder: KnowledgeFolder) -> Iterator[Found]:
    """The regular files in a folder. Links are not followed, so nothing outside it gets in."""
    if not folder.path.is_dir():
        raise KnowledgeError(f"knowledge folder {folder.name!r} is not at {folder.path}")
    for parent, inner, names in os.walk(folder.path):
        inner[:] = sorted(name for name in inner if name != ".git")
        for name in sorted(names):
            path = Path(parent, name)
            if not path.is_symlink() and path.is_file():
                yield path, path.relative_to(folder.path).as_posix(), path.stat()


def _requirement(
    task: Task,
    audit: Iterable[dict[str, Any]],
    source: str,
    reverted_by: str | None,
    files: list[str],
) -> str:
    """One merged work order: what was asked, what was decided and what changed."""
    acceptance = json.loads(task["acceptance"])
    parts = [f"# {task_key(task['id'])}: {task['title']}", source[0].upper() + source[1:] + "."]
    if reverted_by:
        parts.append(f"Commit {reverted_by[:10]} took this change back. The code no longer has it.")
    criteria = "\n".join(f"{number}. {item}" for number, item in enumerate(acceptance, 1))
    parts += [f"## Requirement\n\n{task['requirement']}", f"## Acceptance criteria\n\n{criteria}"]
    if task["brief"]:
        parts.append(f"## Decision: the lead's brief\n\n{task['brief']}")
    rulings = [
        f"- {_day(row['at'])}: {row['reason']}"
        for row in audit
        if row["handoff"]
        and (passed := json.loads(row["handoff"]))["sender"] == "lead"
        and passed["recipient"] != "test_writer"  # that one is the brief
    ]
    if rulings:
        parts.append("## Decision: the lead's rulings\n\n" + "\n".join(rulings))
    if task["guidance"]:
        parts.append(f"## Decision: from people\n\n{task['guidance']}")
    if task["qa_report"]:
        report, tests = reports.load(task["qa_report"])
        found = reports.evidence_text(report, acceptance, tests)
        parts.append(f"## What QA checked\n\n{found}")
    parts.append("## Files\n\n" + ("\n".join(files) or "None are known."))
    return "\n\n".join(parts) + "\n"
