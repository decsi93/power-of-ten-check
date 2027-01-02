"""Plant small faults in code, one at a time, and see whether the tests notice each of them.

Usage:  python3 faults.py [--changed] [--base COMMIT] [--tests COMMAND] [--build COMMAND] [other options] [FILE ...]

For Python, Swift and Dart. Run it in the folder of the code and its tests. It works on copies of that folder, and only
plants faults that matter: another comparison, "and" for "or", plus for minus, a condition turned around, a call, a
result or an error left out. Code that only checks what can't happen or writes to a log is left alone.

--changed plants faults only in lines that are new or edited since --base (the first parent of HEAD if not given).
--tests is the command that runs the tests (pytest with the folder tests if not given), and --build the one that builds
them: a fault that doesn't build proves nothing, and isn't counted.
--report is a coverage report in the format LCOV, or the one of `coverage json --show-contexts`. Lines that no test runs
get no faults: untested.py names those. From the contexts it also knows which tests to run first. That needs pytest, and
the last word of the --tests command has to be the folder with the tests.

A fault that no test notices has to be caught by a new test, or excused in a file (faults.txt if not given):
    temp.py: parts(): n < SIZE -> n <= SIZE -- an empty last part is left out later
Every excuse needs a reason, and one that is no longer needed has to be removed.

Exit code: 0 every fault is noticed or excused, 1 some are not, 2 the check itself did not work.
"""

import argparse
import ast
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rules"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "untested"))
from p10 import MIN_REASON, CheckError, base_of, git, run

from untested import changed_lines, read_reports

PATIENCE = 600  # seconds for the tests without a fault
SLACK = 4  # with a fault they may take this many times as long, and a few seconds more
MOST = 300  # faults in one run
SHOWN = 120  # characters of code in a name
TESTS = f"{shlex.quote(sys.executable)} -m pytest -x -q -p no:cacheprovider tests"
LOG = ".planted-faults.log"  # in each copy
PLANT = ["node", str(Path(__file__).resolve().with_name("plant.mjs"))]
EXCUSE = re.compile(r"^(?P<name>[^:]+: .+?) -- (?P<reason>.+)$")
# Lines in a log: a test may look at them, but it need not.
QUIET = re.compile(
    r"(?:^|\.)_?(?:print|log\w*|tlog|warn|warnings|debug|info|exception|report_?error)(?:\.|$)", re.IGNORECASE
)
COMPARISONS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}
LIMITS: dict[type[ast.cmpop], type[ast.cmpop]] = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt}
ARITHMETIC: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.FloorDiv,
    ast.Div: ast.Mult,
    ast.FloorDiv: ast.Mult,
}


class Fault(NamedTuple):
    """One fault that can be planted: where, in bytes, the new text, and a name for people."""

    path: str
    line: int
    start: int
    end: int
    text: str
    name: str


class Report(NamedTuple):
    """What a coverage report says about the lines of each file: whether they ran, and in which tests."""

    ran: dict[str, dict[int, bool]]
    tests: dict[str, dict[int, list[str]]]


class Commands(NamedTuple):
    """How to build and to run the tests, for how many seconds at most, and which tests to run first for a fault."""

    build: list[str]
    tests: list[str]
    limit: float
    first: dict[Fault, list[str]]


def counts(node: ast.Compare) -> bool:
    """Return whether a comparison is about whole numbers, as far as its text shows: then its limit matters too."""
    text = ast.unparse(node)
    return bool(re.search(r"\blen\(|(?<![\w.\[-])\d+(?![\w.\]])", text)) and not re.search(r"\d\.\d|/|time|\*", text)


def swapped(node: ast.AST) -> Iterator[ast.AST]:
    """Give the faults in one operation: another operator in the place of each."""
    match node:
        case ast.Compare(left=left, ops=operators, comparators=values):
            table = {**COMPARISONS, **LIMITS} if counts(node) else COMPARISONS
            for place, operator in enumerate(operators):
                yield ast.Compare(left, [*operators[:place], table[type(operator)](), *operators[place + 1 :]], values)
        case ast.BoolOp(op=operator, values=values):
            yield ast.BoolOp(ast.Or() if isinstance(operator, ast.And) else ast.And(), values)
        case ast.BinOp(left=left, op=operator, right=right) if type(operator) in ARITHMETIC:
            yield ast.BinOp(left, ARITHMETIC[type(operator)](), right)
        case ast.AugAssign(target=target, op=operator, value=value) if type(operator) in ARITHMETIC:
            yield ast.AugAssign(target, ARITHMETIC[type(operator)](), value)


def changed(node: ast.AST) -> Iterator[tuple[ast.AST, ast.AST]]:
    """Give the faults in one piece of code: what to replace, and what to put there."""
    yield from ((node, other) for other in swapped(node))
    match node:
        case ast.keyword(arg=name, value=ast.Constant(value=bool() as value)):
            yield node, ast.keyword(name, ast.Constant(not value))
        case ast.Constant(value=bool() as value):
            yield node, ast.Constant(not value)
        case ast.UnaryOp(op=ast.Not(), operand=operand):
            yield node, operand
        case ast.If(test=test) | ast.IfExp(test=test) if isinstance(test, ast.Name | ast.Attribute | ast.Call):
            yield test, ast.UnaryOp(ast.Not(), test)
        case ast.Return(value=value) if value is not None and not (isinstance(value, ast.Constant) and not value.value):
            yield node, ast.Return(ast.Constant(None))
        case ast.Expr(value=ast.Call()) | ast.Raise():
            yield node, ast.Pass()


def skipped(node: ast.AST) -> bool:
    """Return whether no test needs to notice a fault here: a check for what can't happen, a log, and the start."""
    match node:
        case ast.Expr(value=ast.Call(func=function)):
            return bool(QUIET.search(ast.unparse(function)))
        case ast.If(test=test):
            return ast.unparse(test).startswith("__name__ ==")
        case _:
            return isinstance(node, ast.Assert)


def inner(node: ast.AST) -> Iterator[ast.AST]:
    """Give the pieces of code right inside another one, without annotations."""
    if isinstance(node, ast.keyword) and isinstance(node.value, ast.Constant):
        return  # the fault is shown with the name of the argument
    for field, value in ast.iter_fields(node):
        if field not in {"annotation", "returns", "type_params"}:
            yield from (one for one in (value if isinstance(value, list) else [value]) if isinstance(one, ast.AST))


def pieces(tree: ast.Module) -> Iterator[tuple[ast.AST, str]]:
    """Give every piece of code that runs, and the function it is in."""
    waiting: list[tuple[ast.AST, str]] = [(tree, "")]
    while waiting:
        node, function = waiting.pop()
        yield node, function
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            function = f"{function}.{node.name}".lstrip(".")
        waiting += [(one, function) for one in inner(node) if not skipped(one)]


def shown(node: ast.AST) -> str:
    """Return a piece of code as one short line."""
    line = " ".join(ast.unparse(node).split())
    return line if len(line) <= SHOWN else f"{line[:SHOWN]}..."


def python_faults(path: str) -> list[Fault]:
    """Return every fault for one Python file. The rest of its text stays as it is."""
    source, found = Path(path).read_bytes(), []
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    for piece, function in pieces(ast.parse(source)):
        for node, other in changed(piece):
            place = [getattr(node, name) for name in ("lineno", "col_offset", "end_lineno", "end_col_offset")]
            text = f"({ast.unparse(other)})" if isinstance(other, ast.expr) else ast.unparse(other)
            name = f"{path}: {function + '(): ' if function else ''}{shown(node)} -> {shown(other)}"
            start, end = starts[place[0] - 1] + place[1], starts[place[2] - 1] + place[3]
            found.append(Fault(path, place[0], start, end, text, name))
    return sorted(found, key=lambda fault: fault.start)


def faults_in(paths: list[str]) -> list[Fault]:
    """Return every fault that can be planted in these files."""
    found = [fault for path in paths if path.endswith(".py") for fault in python_faults(path)]
    others = [path for path in paths if path.endswith((".swift", ".dart"))]
    if others:
        result = run([*PLANT, *others], Path())
        if result.returncode != 0:
            message = f"plant.mjs failed: {result.stderr.strip()[-1000:]}"
            raise CheckError(message)
        found += [Fault(*one) for one in json.loads(result.stdout)]
    return found


def program_files() -> list[str]:
    """Return the files in git that are written in one of the languages, without the tests."""
    tests = [":!tests", ":!test", ":!*Tests/*", ":!conftest.py", ":!test_*.py", ":!*/test_*.py"]
    listed = git(Path(), "ls-files", "-z", "--", "*.py", "*.swift", "*.dart", *tests)
    return [name for name in listed.split("\0") if name]


def read_report(path: Path | None, tests: str) -> Report:
    """Return what a report says, in the format LCOV or the one of coverage.py with the names of the tests."""
    ran = read_reports([path] if path else [])
    files = json.loads(path.read_text("utf-8"))["files"] if path and path.suffix == ".json" else {}
    contexts = {name: file.get("contexts", {}).items() for name, file in files.items()}
    return Report(
        ran, {name: {int(line): node_ids(names, tests) for line, names in lines} for name, lines in contexts.items()}
    )


def node_ids(contexts: list[str], tests: str) -> list[str]:
    """Return the names that pytest has for tests, from those of coverage.py: test_a.Group.test_one."""
    names = [context.removeprefix(f"{tests}.").split(".") for context in contexts if context]
    return ["::".join([f"{tests}/{file}.py", *inner]) for file, *inner in names if Path(tests, f"{file}.py").is_file()]


def line_before(line: int, lines: Iterable[int]) -> int:
    """Return the line on which a piece of code starts for the report, which only names the first line of each."""
    return max((one for one in lines if one <= line), default=0)


def ends(command: list[str], folder: Path, limit: float) -> int | None:
    """Return the exit code of a command, or None if it took too long. Then all that it has started is stopped too."""
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    with (folder / LOG).open("wb") as log:
        process = subprocess.Popen(
            command, cwd=folder, env=environment, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
        )
        try:
            return process.wait(limit)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(limit)
            return None


def outcome(fault: Fault, folder: Path, commands: Commands) -> str:
    """Plant one fault in a copy of the code, and return whether it is noticed or missed, or doesn't even build."""
    file = folder / fault.path
    sound = file.read_bytes()
    try:
        file.write_bytes(sound[: fault.start] + fault.text.encode() + sound[fault.end :])
        if commands.build and ends(commands.build, folder, PATIENCE) != 0:
            return "broken"
        first = commands.first.get(fault, [])
        # Pytest says 1 if a test fails. Any other trouble is left to the run of all tests.
        if first and ends([*commands.tests[:-1], *first], folder, commands.limit) in {1, None}:
            return "noticed"
        return "missed" if ends(commands.tests, folder, commands.limit) == 0 else "noticed"
    finally:
        file.write_bytes(sound)


def prepare(copy: Path, build: list[str], tests: list[str]) -> tuple[Path, float]:
    """Copy the repository and build it. Return this folder in the copy, and how many seconds the tests take there."""
    top = run(["git", "rev-parse", "--show-toplevel"], Path())
    root = Path(top.stdout.strip() if top.returncode == 0 else ".").resolve()
    shutil.copytree(root, copy, symlinks=True, ignore=shutil.ignore_patterns(".build"))  # Swift can't use it elsewhere
    folder, start = copy / Path.cwd().resolve().relative_to(root), 0.0
    for command in (build, tests):
        start = time.monotonic()
        if command and ends(command, folder, PATIENCE) != 0:
            output = (folder / LOG).read_text("utf-8", "replace").strip()[-1000:]
            message = f"without any fault, and next to copies of itself, `{shlex.join(command)}` fails:\n{output}"
            raise CheckError(message)
    return folder, time.monotonic() - start


def outcomes(faults: list[Fault], chosen: argparse.Namespace, first: dict[Fault, list[str]]) -> list[str]:
    """Return what becomes of each fault. Each worker has a copy of the folder."""
    build, tests = shlex.split(chosen.build), shlex.split(chosen.tests)
    with tempfile.TemporaryDirectory() as temporary, ThreadPoolExecutor(chosen.workers) as workers:
        copies = [Path(temporary, str(number)) for number in range(min(chosen.workers, len(faults)))]
        # Each copy runs the tests without a fault, all at the same time, as they do later.
        prepared = list(workers.map(lambda copy: prepare(copy, build, tests), copies))
        commands = Commands(build, tests, SLACK * max(seconds for _, seconds in prepared) + 10, first)
        folders: Queue[Path] = Queue()
        for folder, _ in prepared:
            folders.put(folder)

        def try_out(fault: Fault) -> str:
            folder = folders.get(timeout=PATIENCE)
            try:
                return outcome(fault, folder, commands)
            finally:
                folders.put(folder)

        return list(workers.map(try_out, faults))


def read_excuses(path: Path) -> set[str]:
    """Return the names of the faults that nobody has to notice. Raise if one has no reason."""
    names = set()
    for line in path.read_text("utf-8").splitlines() if path.is_file() else []:
        if line.strip() and not line.startswith("#"):
            match = EXCUSE.match(line)
            if match is None or len(match["reason"].strip()) < MIN_REASON:
                message = f"{path.name}: not an excuse with a reason: {line}"
                raise CheckError(message)
            names.add(match["name"])
    return names


def selected(every: list[Fault], chosen: argparse.Namespace, report: Report) -> list[Fault]:
    """Return the faults to plant: in the changed lines if that is asked, and not where no test comes."""
    found = every
    if chosen.changed:
        base = base_of(Path(), chosen.base)
        lines = {path: changed_lines(base, path) for path in {fault.path for fault in every}}
        found = [fault for fault in every if fault.line in lines[fault.path]]
    if chosen.report:
        ran = report.ran
        found = [
            fault
            for fault in found
            if ran.get(fault.path, {}).get(line_before(fault.line, ran.get(fault.path, {})), False)
        ]
    part, parts = map(int, chosen.shard.split("/"))
    return found[part - 1 :: parts]


def options(arguments: list[str]) -> argparse.Namespace:
    """Return the settings from the command line."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--changed", action="store_true")
    parser.add_argument("--base", default="")
    parser.add_argument("--tests", default=TESTS)
    parser.add_argument("--build", default="")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--exceptions", type=Path, default=Path("faults.txt"))
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--most", type=int, default=MOST, help="faults to plant; of more, some are left out evenly")
    parser.add_argument("--shard", default="1/1", help="2/7 plants the second of seven parts")
    parser.add_argument("files", nargs="*", help="all in git but the tests if none is given")
    return parser.parse_args(arguments)


def summary(possible: int, faults: list[Fault], results: list[str], excused: set[str], gone: set[str]) -> list[str]:
    """Return the lines to print: the numbers, and then what has to be fixed."""
    count = Counter(results)
    missed = [fault for fault, result in zip(faults, results, strict=True) if result == "missed"]
    names = {fault.name for fault in missed}
    lines = [
        f"{fault.path}:{fault.line}: {fault.name.partition(': ')[2]}" for fault in missed if fault.name not in excused
    ]
    stale = sorted(gone | ({fault.name for fault in faults} & excused) - names)
    numbers = f"Noticed: {count['noticed']}. Missed: {count['missed']}, of which excused: {len(missed) - len(lines)}."
    return [
        f"Faults planted: {len(faults)} of {possible}. {numbers} Did not build: {count['broken']}.",
        *(["No test notices these:", *lines] if lines else []),
        *(["These excuses are not needed:", *stale] if stale else []),
    ]


def main(arguments: list[str]) -> int:
    """Plant the faults, print the ones that nobody noticed and return the exit code."""
    chosen = options(arguments)
    try:
        files = chosen.files or program_files()
        excused = {name for name in read_excuses(chosen.exceptions) if not chosen.files or name.split(": ")[0] in files}
        every = faults_in(files)
        report = read_report(chosen.report, shlex.split(chosen.tests)[-1])
        possible = selected(every, chosen, report)
        step = max(len(possible) / chosen.most, 1)
        faults = [possible[int(place * step)] for place in range(int(len(possible) / step))]
        first = {
            fault: report.tests[fault.path].get(line_before(fault.line, report.tests[fault.path]), [])
            for fault in faults
            if fault.path in report.tests
        }
        results = outcomes(faults, chosen, first) if faults else []
    except (CheckError, OSError, ValueError, SyntaxError) as error:
        print(f"The check did not work: {error}")
        return 2
    if not every:
        print("The check did not work: there is no code to plant a fault in")
        return 2
    lines = summary(len(possible), faults, results, excused, excused - {fault.name for fault in every})
    print("\n".join(lines))
    return int(len(lines) > 1)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
