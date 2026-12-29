"""Cut a file into passages, and read from it what it refers to."""

from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath

LONGEST = 80  # lines
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*$")
PATH = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.\w+")
TASK = re.compile(r"\bFZ-\d{3,}\b")
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")


@dataclass(frozen=True)
class Passage:
    heading: str
    first: int
    last: int
    text: str


def parse_python(text: str) -> ast.Module | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _python_starts(module: ast.Module) -> Iterator[tuple[int, str]]:
    for node in module.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        yield min([node.lineno, *(d.lineno for d in node.decorator_list)]), node.name
        if isinstance(node, ast.ClassDef) and (node.end_lineno or 0) - node.lineno > LONGEST:
            for inner in node.body:
                if isinstance(inner, ast.FunctionDef | ast.AsyncFunctionDef):
                    first = min([inner.lineno, *(d.lineno for d in inner.decorator_list)])
                    yield first, f"{node.name}.{inner.name}"


def cut(text: str, suffix: str, module: ast.Module | None = None) -> list[Passage]:
    """Markdown by heading, Python by definition, and nothing longer than ``LONGEST`` lines."""
    lines = text.split("\n")
    starts = {1: ""}
    if suffix == ".md":
        fenced = False
        for number, line in enumerate(lines, 1):
            fenced ^= line.lstrip().startswith("```")
            if not fenced and (match := HEADING.match(line)):
                starts[number] = match[1]
    elif module:
        starts |= dict(_python_starts(module))
    marks = sorted(starts)
    found = []
    for first, following in zip(marks, [*marks[1:], len(lines) + 1], strict=True):
        for begin in range(first, following, LONGEST):
            end = min(begin + LONGEST, following) - 1
            part = "\n".join(lines[begin - 1 : end])
            if part.strip():
                found.append(Passage(starts[first], begin, end, part))
    return found


def python_uses(module: ast.Module, path: str, exists: Callable[[str], bool]) -> set[str]:
    """The project's own files that a Python file imports, or names in a dotted string.

    Frappe refers to code by dotted strings, for example in hooks.py.
    """
    here = PurePosixPath(path).parent
    # Where an absolute import can start: the top, a src directory, or next to the file.
    roots = {PurePosixPath(), PurePosixPath("src"), here}

    def resolve(root: PurePosixPath, parts: list[str]) -> str | None:
        target = root.joinpath(*parts)
        for option in (f"{target}.py", str(target / "__init__.py")):
            if exists(option):
                return option
        return None

    def add(roots: set[PurePosixPath], parts: list[str], shortest: int) -> None:
        """The longest leading part of the name that is a file; the rest is a name in it."""
        for size in range(len(parts), shortest - 1, -1):
            options = [resolve(root, parts[:size]) for root in sorted(roots)]
            if any(options):
                found.update(option for option in options if option)
                return

    found: set[str] = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(roots, alias.name.split("."), 1)
        elif isinstance(node, ast.ImportFrom):
            base = node.module.split(".") if node.module else []
            start = roots
            if node.level:
                start = {here.joinpath(*[".."] * (node.level - 1))}
                start = {_normal(root) for root in start}
            for alias in node.names:
                add(start, [*base, alias.name], max(1, len(base)))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if DOTTED.fullmatch(node.value):
                add({PurePosixPath()}, node.value.split("."), 2)
    return found - {path}


def _normal(path: PurePosixPath) -> PurePosixPath:
    parts: list[str] = []
    for part in path.parts:
        if part == "..":
            parts = parts[:-1]
        else:
            parts.append(part)
    return PurePosixPath(*parts)


def mentions(text: str) -> set[str]:
    """Everything in a text that could be a path or a work order."""
    return set(PATH.findall(text)) | set(TASK.findall(text))
