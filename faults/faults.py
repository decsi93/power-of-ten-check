"""Plant small faults in Python code, one at a time, and see whether the tests notice each of them.

Usage:  python3 faults/faults.py [--exceptions FILE] [--shard 1/4] FILE [FILE ...]

Run it in the folder of the repository. It works on copies, and runs the tests in them with pytest and all warnings on.
A fault that no test notices has to be caught by a new test, or excused in a file (faults.txt if not given):
    temp.py: srt_to_pdf(): 12 -> 13 -- the size of the letters is a matter of taste
Every excuse needs a reason, and one that is no longer needed has to be removed.

Exit code: 0 every fault is noticed or excused, 1 some are not, 2 the tests fail without any fault.
"""

import argparse
import ast
import copy
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from typing import NamedTuple

TIMEOUT = 60  # seconds for one run of the tests; a fault that makes them hang is noticed
MIN_REASON = 15  # characters
STRICT = ["-W", "error", "-X", "warn_default_encoding"]
TESTS = [sys.executable, *STRICT, "-m", "pytest", "-W", "error", "-x", "-q", "-p", "no:cacheprovider", "tests"]
EXCUSE = re.compile(r"^(?P<name>[^:]+: .+?) -- (?P<reason>.+)$")
OTHER: dict[type[ast.AST], tuple[type[ast.AST], ...]] = {
    ast.Eq: (ast.NotEq, ast.LtE, ast.GtE),
    ast.NotEq: (ast.Eq,),
    ast.Lt: (ast.LtE, ast.GtE),
    ast.LtE: (ast.Lt, ast.Gt),
    ast.Gt: (ast.GtE, ast.LtE),
    ast.GtE: (ast.Gt, ast.Lt),
    ast.Is: (ast.IsNot,),
    ast.IsNot: (ast.Is,),
    ast.In: (ast.NotIn,),
    ast.NotIn: (ast.In,),
    ast.Add: (ast.Sub,),
    ast.Sub: (ast.Add,),
    ast.Mult: (ast.FloorDiv,),
    ast.Div: (ast.Mult,),
    ast.FloorDiv: (ast.Mult, ast.Div),
    ast.Mod: (ast.Mult,),
    ast.And: (ast.Or,),
    ast.Or: (ast.And,),
    ast.Break: (ast.Continue,),
    ast.Continue: (ast.Break,),
}


class Fault(NamedTuple):
    """One planted fault: its name for people, and the whole file with the fault in it."""

    name: str
    line: int
    path: str
    code: str


def changed(node: ast.AST) -> Iterator[ast.AST]:
    """Give the faults that can stand in the place of one piece of code."""
    for other in OTHER.get(type(node), ()):
        yield other()
    match node:
        case ast.Constant(value=bool() as value):
            yield ast.Constant(not value)
        case ast.Constant(value=int() | float() as number):
            yield from (ast.Constant(number + 1), ast.Constant(number - 1))
        case ast.UnaryOp(op=ast.Not(), operand=operand):
            yield operand
        case ast.If(test=test, body=body, orelse=orelse):
            yield ast.If(ast.UnaryOp(ast.Not(), test), body, orelse)
        case ast.Return(value=value) if value is not None and not is_none(value):
            yield ast.Return(ast.Constant(None))
        case ast.Expr(value=ast.Call()) | ast.Raise():
            yield ast.Pass()
        case ast.Call(func=function, args=arguments, keywords=keywords):
            for place in range(len(keywords)):
                yield ast.Call(function, arguments, [*keywords[:place], *keywords[place + 1 :]])


def is_none(node: ast.AST) -> bool:
    """Return whether the code is just None."""
    return isinstance(node, ast.Constant) and node.value is None


def pieces(tree: ast.Module) -> Iterator[tuple[ast.AST, str, int | None, ast.AST, str]]:
    """Give every piece of code that runs, with its place in the tree and the function it is in. No annotations."""
    waiting: list[tuple[ast.AST, str]] = [(tree, "")]
    while waiting:
        parent, function = waiting.pop()
        if isinstance(parent, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            function = f"{function}.{parent.name}".lstrip(".")
        for field, value in ast.iter_fields(parent):
            if field in {"annotation", "returns", "type_params"}:
                continue
            for place, node in enumerate(value) if isinstance(value, list) else [(None, value)]:
                if isinstance(node, ast.AST):
                    yield parent, field, place, node, function
                    waiting.append((node, function))


def put(parent: ast.AST, field: str, place: int | None, node: ast.AST) -> None:
    """Put a piece of code in a place of the tree."""
    if place is None:
        setattr(parent, field, node)
    else:
        getattr(parent, field)[place] = node


def shown(node: ast.AST) -> str:
    """Return a piece of code as one short line."""
    if isinstance(node, ast.If):
        return f"if {ast.unparse(node.test)}"
    return " ".join(ast.unparse(node).split())


def compares_text(node: ast.AST) -> bool:
    """Return whether the code compares something with a text."""
    sides = [node.left, *node.comparators] if isinstance(node, ast.Compare) else []
    return any(isinstance(side, ast.Constant) and isinstance(side.value, str) for side in sides)


def faults_in(path: str) -> list[Fault]:
    """Return every fault that can be planted in a file."""
    tree, found, line = ast.parse(Path(path).read_text("utf-8")), [], 0
    for parent, field, place, node, function in pieces(tree):
        line = getattr(node, "lineno", getattr(parent, "lineno", line))
        for other in changed(node):
            if isinstance(other, ast.LtE | ast.GtE) and compares_text(parent):
                continue  # texts are only equal or not
            # An operator or a value says little without what stands around it.
            whole = isinstance(node, ast.expr | ast.stmt) and not isinstance(node, ast.Constant)
            before = shown(node if whole else parent)
            put(parent, field, place, other)
            after = shown(other if whole else parent)
            code = ast.unparse(ast.fix_missing_locations(copy.deepcopy(tree)))
            put(parent, field, place, node)
            found.append(Fault(f"{path}: {function + '(): ' if function else ''}{before} -> {after}", line, path, code))
    return found


def program_files() -> list[str]:
    """Return the Python files in git, without the tests."""
    command = ["git", "ls-files", "-z", "--", "*.py", ":!tests", ":!conftest.py"]
    listed = subprocess.run(command, check=True, timeout=TIMEOUT, capture_output=True, text=True, encoding="utf-8")
    return [name for name in listed.stdout.split("\0") if name]


def passes(folder: Path) -> bool:
    """Return whether the tests pass in a folder."""
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        result = subprocess.run(TESTS, cwd=folder, env=environment, check=False, timeout=TIMEOUT, capture_output=True)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def unnoticed(faults: list[Fault], folders: Queue[Path]) -> list[Fault]:
    """Return the faults that the tests do not notice. Each worker has a copy of the repository."""

    def survives(fault: Fault) -> bool:
        folder = folders.get(timeout=TIMEOUT)
        file = folder / fault.path
        sound = file.read_text("utf-8")
        try:
            file.write_text(fault.code, "utf-8")
            return passes(folder)
        finally:
            file.write_text(sound, "utf-8")
            folders.put(folder)

    with ThreadPoolExecutor(folders.qsize()) as workers:
        return [fault for fault, alive in zip(faults, workers.map(survives, faults), strict=True) if alive]


def read_excuses(path: Path) -> set[str]:
    """Return the names of the faults that nobody has to notice. Raise if one has no reason."""
    names = set()
    for line in path.read_text("utf-8").splitlines() if path.is_file() else []:
        if line.strip() and not line.startswith("#"):
            match = EXCUSE.match(line)
            if match is None or len(match["reason"].strip()) < MIN_REASON:
                message = f"{path.name}: not an excuse with a reason: {line}"
                raise SystemExit(message)
            names.add(match["name"])
    return names


def main(arguments: list[str]) -> int:
    """Plant the faults, print the ones that nobody noticed and return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--exceptions", type=Path, default=Path("faults.txt"))
    parser.add_argument("--shard", default="1/1")
    parser.add_argument("files", nargs="*", help="all but the tests if none is given")
    chosen = parser.parse_args(arguments)
    excused = read_excuses(chosen.exceptions)
    every = [fault for path in chosen.files or program_files() for fault in faults_in(path)]
    if not every:
        print("There is no Python code to plant a fault in.")
        return 2
    part, parts = map(int, chosen.shard.split("/"))
    mine = every[part - 1 :: parts]
    with tempfile.TemporaryDirectory() as temporary:
        folders: Queue[Path] = Queue(os.cpu_count() or 1)
        for number in range(min(folders.maxsize, len(mine) or 1)):
            folders.put(Path(shutil.copytree(".", Path(temporary, str(number)), ignore=shutil.ignore_patterns(".git"))))
        if not passes(Path(temporary, "0")):
            print("The tests fail without any fault, so they prove nothing.")
            return 2
        alive = unnoticed(mine, folders)
    missed = [
        f"{fault.path}:{fault.line}: {fault.name.partition(': ')[2]}" for fault in alive if fault.name not in excused
    ]
    stale = sorted(excused - {fault.name for fault in every}) + sorted(
        {fault.name for fault in mine} & excused - {fault.name for fault in alive}
    )
    print(f"Faults planted: {len(mine)}. Noticed: {len(mine) - len(alive)}. Excused: {len(alive) - len(missed)}")
    print("\n".join(["No test notices these:", *missed] if missed else []))
    print("\n".join(["These excuses are not needed:", *stale] if stale else []))
    return int(bool(missed or stale))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
