"""Stop changes that add a warning to Python code (rule 10 of Holzmann's "The Power of Ten").

Usage:  python3 pedantic.py [--base COMMIT] [--python VERSION]

It reads the commit HEAD of the repository in the current folder, never runs its code, and asks Ruff with every rule
(every-rule.toml) and mypy at its strictest (strict.ini). The repository's own settings don't count, and neither do
comments that hide a warning.

Warnings that the commit --base (the first parent of HEAD if not given) has too may stay, also when the code has moved.
A line that is edited counts as new. A function that is too long or too complex may shrink but not grow.

--python is the oldest Python that the code has to run on (3.9 if not given).
A package that is not in the repository is unknown to mypy, and that is no warning.
Exit code: 0 nothing new, 1 the change has to be fixed, 2 the check itself did not work.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import tokenize
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rules"))
from p10 import CheckError, base_of, export, git, language_of, run

HERE = Path(__file__).resolve().parent
START = [sys.executable, "-I", "-m"]
RUFF = [*START, "ruff", "check", "--config", str(HERE / "every-rule.toml")]
RUFF += ["--ignore-noqa", "--no-cache", "--exit-zero", "--output-format", "json"]
MYPY = [*START, "mypy", "--config-file", str(HERE / "strict.ini")]
MYPY += ["--cache-dir", os.devnull, "--scripts-are-modules", "--no-error-summary", "--output", "json"]
WHOLE_FILE = frozenset({"A005", "D100", "D104", "EXE002", "N999"})  # about the file, and not about its first line
OLDEST_FOR_MYPY = 10  # it knows nothing older than Python 3.10
LINE_TOO_LONG = "E501"  # says "(130 > 120)" too, but a line that is edited has to fit
SIZE = re.compile(r"\((\d+) > \d+\)")  # as in "Too many branches (13 > 12)"
# Comments for mypy and isort. Ruff itself has an option that turns off all the others.
HIDES = re.compile(r"(#[ \t]*(?:(?:ruff[ \t]*:[ \t]*)?isort|mypy|type(?=[ \t]*:[ \t]*ignore))[ \t]*):")
HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")
NAME = re.compile(r"\b(?:def|class) (\w+)")
Key = tuple[str, str, str]
Lines = set[tuple[str, int]]


class Found(NamedTuple):
    """One warning. `source` is the line of code it is about."""

    path: str
    line: int
    code: str
    message: str
    source: str


def ask(command: list[str], folder: Path, files: list[str], fine: set[int], **environment: str) -> str:
    """Return what a tool prints about the files, or raise if it did not read them all."""
    result = run([*command, *(f"./{name}" for name in files)], folder, **environment)
    if result.returncode not in fine:
        message = f"{command[len(START)]} failed: {(result.stderr or result.stdout).strip()[-1000:]}"
        raise CheckError(message)
    return result.stdout


def ruff(folder: Path, files: list[str], minor: int) -> list[tuple[str, int, str, str]]:
    """Return Ruff's warnings: file, line, rule and message."""
    return [
        (
            str(Path(one["filename"]).resolve().relative_to(folder)),
            int(one["location"]["row"]),
            str(one["code"] or "syntax"),
            str(one["message"]),
        )
        for one in json.loads(ask([*RUFF, f"--target-version=py3{minor}"], folder, files, {0}))
    ]


def module(name: str, files: set[str]) -> tuple[str, str]:
    """Return the name that mypy gives to a file, and the folder in which that name starts."""
    path = Path(name)
    packages: list[str] = []
    for folder in path.parents:
        if not files & {str(folder / "__init__.py"), str(folder / "__init__.pyi")}:
            return ".".join([*packages, path.stem]), str(folder)
        packages.insert(0, folder.name)
    return ".".join([*packages, path.stem]), "."


def batches(files: list[str]) -> tuple[list[list[str]], str]:
    """Return the files in groups without two of the same name, which mypy refuses, and the folders to import from."""
    count: Counter[str] = Counter()
    groups: dict[int, list[str]] = {}
    folders = set()
    for name in files:
        called, folder = module(name, set(files))
        groups.setdefault(count[called], []).append(name)
        count[called] += 1
        folders.add(folder)
    return list(groups.values()), os.pathsep.join(sorted(folders))


def mypy(folder: Path, files: list[str], minor: int) -> list[tuple[str, int, str, str]]:
    """Return mypy's errors, but not that a package of somebody else is missing."""
    own = {part for name in files for part in Path(name).with_suffix("").parts}
    version = f"--python-version=3.{max(minor, OLDEST_FOR_MYPY)}"
    groups, path = batches(files)
    output = [ask([*MYPY, version], folder, group, {0, 1}, MYPYPATH=path) for group in groups]
    found = set()  # a file that another one imports is read with both
    for line in "".join(output).splitlines():
        one = json.loads(line)
        module = re.search(r'"([^".]+)', one["message"])
        missing = one["code"] in {"import-not-found", "import-untyped"} and module and module[1] not in own
        if one["severity"] == "error" and not missing:
            found.add((str(Path(one["file"])), int(one["line"]), str(one["code"]), str(one["message"])))
    return sorted(found)


def unhide(folder: Path, name: str) -> list[str]:
    """Take the effect from every comment in a file that hides a warning, and return the lines as they were."""
    try:
        with tokenize.open(folder / name) as file:
            lines, encoding = file.readlines(), file.encoding
        comments = [token for token in tokenize.generate_tokens(iter(lines).__next__) if token.type == tokenize.COMMENT]
    except (SyntaxError, tokenize.TokenError) as error:
        message = f"{name} is not valid Python: {error}"
        raise CheckError(message) from error
    changed = lines.copy()
    for comment in comments:
        row, column = comment.start
        changed[row - 1] = lines[row - 1][:column] + HIDES.sub(r"\1 ", lines[row - 1][column:])
    (folder / name).write_text("".join(changed), encoding)
    return lines


def examine(repository: Path, commit: str, folder: Path, minor: int) -> tuple[int, list[Found]]:
    """Return the number of Python files in a commit, and all warnings about them."""
    if not commit:
        return 0, []
    files = [name for name in export(repository, commit, folder) if language_of(folder / name) == "Python"]
    if not files:
        return 0, []
    texts = {name: unhide(folder, name) for name in files}
    found = []
    for path, line, code, message in ruff(folder, files, minor) + mypy(folder, files, minor):
        source = texts[path][line - 1].strip() if 0 < line <= len(texts[path]) else ""
        found.append(Found(path, line, code, message, source))
    return len(files), found


def size(found: Found) -> int:
    """Return the number that a warning about the size of a function names, or 0."""
    number = SIZE.search(found.message) if found.code != LINE_TOO_LONG else None
    return int(number[1]) if number else 0


def key(found: Found) -> Key:
    """Return what makes two warnings the same one, also after the code has moved."""
    name = NAME.search(found.source) if size(found) else None
    place = "" if found.code in WHOLE_FILE else name[1] if name else found.source
    return found.code, re.sub(r"\d+", "#", found.message), place


def touched(repository: Path, older: str) -> Lines:
    """Return the lines that are new or edited since a commit: file and line number."""
    if not older:
        return set()
    how = ["--unified=0", "--find-renames", "--no-prefix", "--no-color", "--no-ext-diff", "--no-textconv"]
    lines, path = set(), ""
    for line in git(repository, "-c", "core.quotePath=false", "diff", *how, older, "HEAD").splitlines():
        if line.startswith("+++ "):
            path = line[4:].rstrip("\t")
        elif part := HUNK.match(line):
            first = int(part[1])
            lines |= {(path, number) for number in range(first, first + int(part[2] or 1))}
    return lines


def grown(now: list[Found], before: list[Found]) -> list[Found]:
    """Return the warnings about the size of a function that are new, or name a higher number than before.

    Of functions with the same name, one in the same file is compared first, and then the one of the nearest size.
    """
    older: dict[Key, list[Found]] = {}
    for found in before:
        older.setdefault(key(found), []).append(found)
    pairs = [
        (found.path != old.path, abs(size(found) - size(old)), found, old)
        for found in now
        for old in older.get(key(found), [])
    ]
    match: dict[Found, Found] = {}
    for _, _, found, old in sorted(pairs):
        if found not in match and old not in match.values():
            match[found] = old
    return [found for found in now if found not in match or size(found) > size(match[found])]


def added(now: list[Found], before: list[Found], edited: Lines) -> list[Found]:
    """Return the warnings that the older commit does not have.

    If there is one more of the same warning than before, the one in an edited line is the new one.
    """
    known = Counter(key(found) for found in before)
    new = grown([found for found in now if size(found)], [found for found in before if size(found)])
    for found in sorted(now, key=lambda one: ((one.path, one.line) in edited, one)):
        known[key(found)] -= 1
        if not size(found) and known[key(found)] < 0:
            new.append(found)
    return sorted(new)


def options(arguments: list[str]) -> tuple[str, int]:
    """Return the commit to compare with, and the second number of the oldest Python."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="")
    parser.add_argument("--python", default="3.9")
    chosen = parser.parse_args(arguments)
    version = re.fullmatch(r"3\.(\d{1,2})", chosen.python)
    if version is None:
        parser.error("--python needs a version such as 3.9")
    return chosen.base, int(version[1])


def main(arguments: list[str]) -> int:
    """Compare two commits, print the new warnings and return the exit code."""
    (wanted, minor), repository = options(arguments), Path.cwd()
    with tempfile.TemporaryDirectory() as temporary, ThreadPoolExecutor(2) as workers:
        folder = Path(temporary).resolve()
        try:
            older = base_of(repository, wanted)
            jobs = [
                workers.submit(examine, repository, commit, folder / name, minor)
                for commit, name in (("HEAD", "head"), (older, "base"))
            ]
            (files, now), (_, before) = (job.result() for job in jobs)
            new = added(now, before, touched(repository, older))
        except (CheckError, OSError, ValueError, KeyError, TypeError) as error:
            print(f"The check did not work, so nothing is known about the code: {error}")
            return 2
    print(f"Python files read: {files}. Older warnings that may stay: {len(now) - len(new)}")
    lines = [f"{one.path}:{one.line}: {one.code} {one.message}" for one in new]
    print("\n".join(["", "To fix:", *lines]) if new else "\nNothing to fix.")
    return int(bool(new))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
