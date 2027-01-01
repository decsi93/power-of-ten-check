"""Stop changes that add a warning to Python code (rule 10 of Holzmann's "The Power of Ten").

Usage:  python3 pedantic.py [--base COMMIT] [--python VERSION]

It reads the commit HEAD of the repository in the current folder, never runs its code, and asks Ruff with every rule
(every-rule.toml) and mypy at its strictest (strict.ini). The repository's own settings don't count, and neither do
comments that hide a warning. Whatever makes mypy skip code is a warning itself.

Warnings that the commit --base (the first parent of HEAD if not given) has too may stay, also when the code has moved.
A line that is edited counts as new. A function that is too long or too complex may shrink but not grow.

--python is the oldest Python that the code has to run on (3.9 if not given).
A package that is not in the repository is unknown to mypy, and that is no warning.
Exit code: 0 nothing new, 1 the change has to be fixed, 2 the check itself did not work.
"""

import argparse
import ast
import json
import os
import re
import sys
import tempfile
import tokenize
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple, TypeGuard

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rules"))
from p10 import MAX_BYTES, CheckError, base_of, export, git, language_of, run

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
DECIDED = frozenset({"MYPY", "PY2", "PY3", "TYPE_CHECKING"})  # names whose value mypy thinks it knows
UNTYPED = "mypy does not read a function with `no_type_check`"
ONE_SIDE = "mypy skips code because of this condition: use `hasattr`, or give the condition a name in a line of its own"
HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")
MAX_OUTPUT = 200_000_000  # characters that a tool may print
Key = tuple[str, str, str]
Lines = set[tuple[str, int]]
Names = set[tuple[str, str]]


class Found(NamedTuple):
    """One warning. `source` is the line of code it is about, and `name` the class or function that starts there."""

    path: str
    line: int
    code: str
    message: str
    source: str
    name: str


class Report(NamedTuple):
    """What is known about one commit: the number of files, the warnings, and each class and function with its file."""

    files: int
    found: list[Found]
    names: Names


def limited(output: str) -> str:
    """Return what a tool has printed, or raise if that is too much to work with."""
    if len(output) > MAX_OUTPUT:
        message = f"a tool printed more than {MAX_OUTPUT} characters"
        raise CheckError(message)
    return output


def ask(command: list[str], folder: Path, files: list[str], fine: set[int], **environment: str) -> str:
    """Return what a tool prints about the files, or raise if it did not read them all.

    mypy ends with 1 when it has found something, but Python does so too when a program crashes.
    """
    result = run([*command, *(f"./{name}" for name in files)], folder, **environment)
    crashed = result.returncode and (not result.stdout or "Traceback (most recent call last)" in result.stderr)
    if crashed or result.returncode not in fine:
        message = f"{command[len(START)]} failed: {(result.stderr or result.stdout).strip()[-1000:]}"
        raise CheckError(message)
    return limited(result.stdout)


def ruff(folder: Path, files: list[str], minor: int) -> list[tuple[str, int, str, str]]:
    """Return Ruff's warnings: file, line, rule and message."""
    return [
        (
            str(Path(one["filename"]).resolve().relative_to(folder)),
            int(one["location"]["row"]),
            str(one["code"]),
            str(one["message"]),
        )
        for one in json.loads(ask([*RUFF, f"--target-version=py3{minor}"], folder, files, {0}))
    ]


def module(name: str, files: set[str]) -> tuple[str, str]:
    """Return the name that mypy gives to a file, and the folder in which that name starts."""
    path = Path(name)
    called = [path.stem if path.suffix in {".py", ".pyi"} else path.name]
    start = "."
    for folder in path.parents:
        start = str(folder)
        if not files & {str(folder / "__init__.py"), str(folder / "__init__.pyi")}:
            break
        called.insert(0, folder.name)
    return ".".join(called).removesuffix(".__init__"), start


def batches(files: list[str]) -> tuple[list[list[str]], str]:
    """Return the files in groups without two modules of one name, which mypy refuses, and the folders to import from.

    Files of one folder stay together, so that each finds its neighbours and not another module of the same name. Of two
    modules of one name in the same folder, an import finds a package before a file, and for mypy .pyi before .py. The
    other one is read separately.
    """
    count: Counter[tuple[str, str]] = Counter()
    parts: dict[tuple[str, int], dict[str, str]] = {}
    known = set(files)
    for name in sorted(files, key=lambda one: (Path(one).stem == "__init__", Path(one).suffix), reverse=True):
        called, folder = module(name, known)
        parts.setdefault((folder, count[folder, called]), {})[called] = name
        count[folder, called] += 1
    groups: list[tuple[int, dict[str, str]]] = []
    for (_, place), part in parts.items():
        free = next((group for other, group in groups if other == place and not group.keys() & part.keys()), None)
        if free is None:
            groups.append((place, part.copy()))
        else:
            free.update(part)
    return [list(group.values()) for _, group in groups], os.pathsep.join(sorted({folder for folder, _ in parts}))


def mypy(folder: Path, files: list[str], minor: int) -> list[tuple[str, int, str, str]]:
    """Return mypy's errors, but not that a package of somebody else is missing."""
    own = {part for name in files for part in Path(name).with_suffix("").parts}
    version = f"--python-version=3.{max(minor, OLDEST_FOR_MYPY)}"
    groups, path = batches(files)
    output = [ask([*MYPY, version], folder, group, {0, 1}, MYPYPATH=path) for group in groups]
    found = []
    for line in "".join(output).splitlines():
        one = json.loads(line)
        module = re.search(r'"([^".]+)', one["message"])
        missing = one["code"] in {"import-not-found", "import-untyped"} and module and module[1] not in own
        if one["severity"] == "error" and not missing:
            found.append((str(Path(one["file"])), int(one["line"]), str(one["code"]), str(one["message"])))
    return found


def names(tokens: list[tokenize.TokenInfo]) -> dict[int, str]:
    """Return the full name of each class and function, such as "Class.method", by its line."""
    found: dict[int, str] = {}
    blocks: list[str] = []  # the open ones, each with the name of its class or function, or "" for any other
    this = last = ""  # the same for the statement that is being read, and for the one before it
    for place, word in enumerate(tokens):
        if word.type == tokenize.NAME and word.string in {"class", "def"}:
            this = tokens[place + 1].string
            found[word.start[0]] = ".".join(name for name in [*blocks, this] if name)
        elif word.type == tokenize.NEWLINE:
            this, last = "", this
        elif word.type == tokenize.INDENT:
            blocks.append(last)
        elif word.type == tokenize.DEDENT:
            blocks.pop()
    return found


def decided(word: ast.AST) -> TypeGuard[ast.expr]:
    """Tell whether mypy thinks it knows the value of this part of a condition."""
    match word:
        case ast.Name(id=name) | ast.Attribute(attr=name) if name in DECIDED:
            return True
        case ast.Attribute(value=ast.Name(id="sys"), attr="platform" | "version_info"):
            return True
        case _:
            return False


def skips(tree: ast.Module) -> dict[int, str]:
    """Return a message for each line that can make mypy skip code, because mypy itself says nothing about that.

    `if TYPE_CHECKING:` without `else` is no such line: mypy reads all of it.
    """
    found: dict[int, str] = {}
    for node in ast.walk(tree):
        tests: list[ast.expr] = []
        match node:
            case ast.Name(id="no_type_check") | ast.Attribute(attr="no_type_check") | ast.alias(name="no_type_check"):
                found[node.lineno] = UNTYPED
            case ast.If(test=ast.Name(id="TYPE_CHECKING") | ast.Attribute(attr="TYPE_CHECKING"), orelse=[]):
                continue
            case ast.If(test=test) | ast.Assert(test=test) | ast.match_case(guard=ast.expr() as test):
                tests = [test]
            case ast.BoolOp(values=tests):
                pass
        found |= {word.lineno: ONE_SIDE for test in tests for word in ast.walk(test) if decided(word)}
    return found


def prepare(folder: Path, name: str) -> tuple[list[str], dict[int, str], dict[int, str]]:
    """Take the effect from every comment that hides a warning.

    Return the lines as they were, the names in them, and what makes mypy skip code.

    A file in another encoding becomes UTF-8: Ruff reads nothing else, and mypy reads that whatever the file says.
    """
    if (folder / name).stat().st_size > MAX_BYTES:
        message = f"{name} is longer than {MAX_BYTES} bytes"
        raise CheckError(message)
    try:
        with tokenize.open(folder / name) as file:
            lines = file.readlines()
        tokens = list(tokenize.generate_tokens(iter(lines).__next__))
        tree = ast.parse("".join(lines), name)
    except (SyntaxError, tokenize.TokenError, RecursionError, MemoryError) as error:
        message = f"{name} is not valid Python: {error}"
        raise CheckError(message) from error
    changed = lines.copy()
    for token in tokens:
        if token.type == tokenize.COMMENT:
            row, column = token.start
            changed[row - 1] = lines[row - 1][:column] + HIDES.sub(r"\1 ", lines[row - 1][column:])
    (folder / name).write_text("".join(changed), "utf-8")
    return lines, names(tokens), skips(tree)


def examine(repository: Path, commit: str, folder: Path, minor: int) -> Report:
    """Return all warnings about the Python files of a commit."""
    if not commit:
        return Report(0, [], set())
    files = [name for name in export(repository, commit, folder) if language_of(folder / name) == "Python"]
    if not files:
        return Report(0, [], set())
    known = {name: prepare(folder, name) for name in files}
    skipped = [(name, line, "skipped-code", message) for name in files for line, message in known[name][2].items()]
    found = []
    for path, line, code, message in ruff(folder, files, minor) + mypy(folder, files, minor) + skipped:
        lines, called, _ = known[path]
        source = lines[line - 1].strip() if 0 < line <= len(lines) else ""
        found.append(Found(path, line, code, message, source, called.get(line, "")))
    return Report(len(files), found, {(path, name) for path in files for name in known[path][1].values()})


def size(found: Found) -> int:
    """Return the number that a warning about the size of a function names, or 0."""
    number = SIZE.search(found.message) if found.code != LINE_TOO_LONG else None
    return int(number[1]) if number else 0


def key(found: Found) -> Key:
    """Return what makes two warnings the same one, also after the code has moved."""
    name = found.name.rsplit(".", 1)[-1] if size(found) else ""
    place = "" if found.code in WHOLE_FILE else name or found.source
    return found.code, re.sub(r"\d+", "#", found.message), place


def touched(repository: Path, older: str) -> Lines:
    """Return the lines that are new or edited since a commit: file and line number."""
    if not older:
        return set()
    how = ["--unified=0", "--find-renames", "--no-prefix", "--no-color", "--no-ext-diff", "--no-textconv"]
    lines, path = set(), ""
    for line in limited(git(repository, "-c", "core.quotePath=false", "diff", *how, older, "HEAD")).splitlines():
        if line.startswith("+++ "):
            path = line[4:].rstrip("\t")
        elif part := HUNK.match(line):
            first = int(part[1])
            lines |= {(path, number) for number in range(first, first + int(part[2] or 1))}
    return lines


def grown(now: list[Found], before: list[Found], stayed: Names) -> list[Found]:
    """Return the warnings about the size of a function that are new, or name a higher number than before.

    Each function is compared with itself. One that is not in both commits may have moved to another class or file, and
    is compared with one of the same name that is gone: if possible from the same file, or else from a class of the same
    name, or else of the nearest size.
    """
    older: dict[Key, list[Found]] = {}
    for found in before:
        older.setdefault(key(found), []).append(found)
    pairs = [
        (one.path != old.path, one.name != old.name, abs(size(one) - size(old)), one, old)
        for one in now
        for old in older.get(key(one), [])
        if (one.path, one.name) == (old.path, old.name) or not stayed & {(one.path, one.name), (old.path, old.name)}
    ]
    match: dict[Found, Found] = {}
    for *_, found, old in sorted(pairs):
        if found not in match and old not in match.values():
            match[found] = old
    return [found for found in now if found not in match or size(found) > size(match[found])]


def added(now: Report, before: Report, edited: Lines) -> list[Found]:
    """Return the warnings that the older commit does not have.

    If there is one more of the same warning than before, the one in an edited line is the new one.
    """
    known = Counter(key(found) for found in before.found)
    sizes = [[found for found in report.found if size(found)] for report in (now, before)]
    new = grown(sizes[0], sizes[1], now.names & before.names)
    for found in sorted(now.found, key=lambda one: ((one.path, one.line) in edited, one)):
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
            now, before = (job.result() for job in jobs)
            new = added(now, before, touched(repository, older))
        except (CheckError, OSError, ValueError, KeyError, TypeError) as error:
            print(f"The check did not work, so nothing is known about the code: {error}")
            return 2
    print(f"Python files read: {now.files}. Older warnings that may stay: {len(now.found) - len(new)}")
    lines = [f"{one.path}:{one.line}: {one.code} {one.message}" for one in new]
    print("\n".join(["", "To fix:", *lines]) if new else "\nNothing to fix.")
    return int(bool(new))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
