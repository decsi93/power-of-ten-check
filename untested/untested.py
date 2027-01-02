"""Compare the lines of code that no test runs with a list, so that they cannot become more.

Usage:  python3 untested.py --code PATTERN [--code PATTERN ...] [--list FILE] [--base COMMIT] REPORT [REPORT ...]

Run it in the folder of the repository. A report is what a coverage tool writes in the format LCOV, or `coverage json`.
--code names the files in git that the tests should run, as git does: 'lib/*.dart' or ':!tests'. The list (untested.txt
if not given) says for each file how many lines may go without a test, and a file that is not in it has to be tested
completely:
    recorder.py: 93
    Sources/Queue.swift: 44-51 -- two processes write at once, and chance decides who waits
    tools/trial.py: any -- it was only needed for one trial

More lines than the list says stop the change, and so do fewer: then the number has to go down, so that it can't rise
again. A number that is higher than in the commit --base (the first parent of HEAD if not given) needs a reason, and so
do a range and "any".

Exit code: 0 the list is right, 1 it is not, 2 the check itself did not work.
"""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rules"))
from p10 import MIN_REASON, CheckError, base_of, git, run

SHOWN = 30  # places in one file
ENTRY = re.compile(r"^(?P<path>.+?): (?:any|(?P<low>\d+)(?:-(?P<high>\d+))?)(?: -- (?P<reason>.+))?$")
HUNK = re.compile(r"^@@ -\S+ \+(?P<start>\d+)(?:,(?P<count>\d+))? @@", re.MULTILINE)


class Entry(NamedTuple):
    """What the list says about one file. Without a limit, `high` is None."""

    low: int
    high: int | None
    reason: str


def read_reports(paths: list[Path]) -> dict[str, dict[int, bool]]:
    """Return for each file in this folder which of its lines ran in at least one of the reports."""
    here = Path.cwd().resolve()
    files: dict[str, dict[int, bool]] = {}
    for path in paths:
        if path.suffix == ".json":
            for name, file in json.loads(path.read_text("utf-8"))["files"].items():
                files[name] = dict.fromkeys(file["missing_lines"], False) | dict.fromkeys(file["executed_lines"], True)
            continue
        lines: dict[int, bool] = {}
        for entry in path.read_text("utf-8").splitlines():
            kind, _, value = entry.partition(":")
            if kind == "SF":
                file = (here / value).resolve()
                name = file.relative_to(here).as_posix() if file.is_relative_to(here) else ""
                lines = files.setdefault(name, {})
            elif kind == "DA":
                number, times = value.split(",")[:2]
                lines[int(number)] = lines.get(int(number), False) or int(times) > 0
    return files


def read_list(text: str) -> dict[str, Entry]:
    """Return what the list says about each file."""
    entries = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        match = ENTRY.match(line)
        if match is None or match["path"] in entries:
            message = f"the list has a line that is wrong or there twice: {line}"
            raise CheckError(message)
        low = int(match["low"] or 0)
        high = None if match["low"] is None else int(match["high"] or low)
        entries[match["path"]] = Entry(low, high, (match["reason"] or "").strip())
    return entries


def changed_lines(base: str, path: str) -> set[int]:
    """Return the lines of a file that the change added or edited."""
    if not base:
        return set()
    hunks = HUNK.finditer(git(Path(), "diff", "-U0", "--no-ext-diff", "--no-renames", base, "--", path))
    return {line for hunk in hunks for line in range(int(hunk["start"]), int(hunk["start"]) + int(hunk["count"] or 1))}


def places(lines: list[int]) -> str:
    """Return lines as short text: 3, 7-9."""
    groups: list[list[int]] = []
    for line in lines:
        if groups and groups[-1][-1] == line - 1:
            groups[-1][1:] = [line]
        else:
            groups.append([line])
    shown = ", ".join("-".join(map(str, group)) for group in groups[:SHOWN])
    return shown + (", ..." if len(groups) > SHOWN else "")


def judge(path: str, lines: dict[int, bool] | None, entry: Entry | None, base: str) -> str:
    """Return what is wrong with the number of untested lines in one file, or ""."""
    if entry is not None and entry.high is None:
        return ""
    if lines is None:
        return "no test loads it. Test it, or write why not: any -- <reason>"
    missed = sorted(line for line, ran in lines.items() if not ran)
    low, high = (0, 0) if entry is None else (entry.low, entry.high or 0)
    if len(missed) > high:
        new = sorted(changed_lines(base, path) & set(missed))
        where = f"{'new ones' if new else 'all of them'}: {places(new or missed)}"
        return f"untested lines: {len(missed)}, allowed: {high}; {where}"
    if len(missed) < low:
        return f"untested lines: {len(missed)}. Write {len(missed)} instead of {low}"
    return ""


def unexplained(entry: Entry, before: Entry | None) -> str:
    """Return why an entry needs a reason that it does not have, or ""."""
    if len(entry.reason) >= MIN_REASON:
        return ""
    if entry.high is None or entry.high != entry.low:
        return 'a range and "any" need a reason'
    allowed = 0 if before is None else before.high
    if allowed is not None and entry.high > allowed:
        return f"{entry.high} is more than the {allowed} before, so it needs a reason"
    return ""


def compare(files: dict[str, dict[int, bool]], code: set[str], chosen: argparse.Namespace) -> list[str]:
    """Return a line for everything that has to be fixed."""
    name = chosen.list.as_posix()
    entries = read_list(chosen.list.read_text("utf-8") if chosen.list.is_file() else "")
    base = base_of(Path(), chosen.base)
    older = run(["git", "show", f"{base}:./{name}"], Path())
    before = read_list(older.stdout) if base and older.returncode == 0 else None
    wrong = [f"{path}: it is in the list, but not in git" for path in sorted(entries.keys() - code)]
    for path in sorted(code):
        entry = entries.get(path)
        found = judge(path, files.get(path), entry, base)
        if found:
            wrong.append(f"{path}: {found}")
        if entry is not None and before is not None and (why := unexplained(entry, before.get(path))):
            wrong.append(f"{path}: {why}: {path}: {entry.high or 'any'} -- <reason>")
    return wrong


def main(arguments: list[str]) -> int:
    """Compare the reports with the list, print what is wrong and return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--code", action="append", required=True)
    parser.add_argument("--list", type=Path, default=Path("untested.txt"))
    parser.add_argument("--base", default="")
    parser.add_argument("reports", nargs="+", type=Path)
    chosen = parser.parse_args(arguments)
    try:
        files = read_reports(chosen.reports)
        code = {name for name in git(Path(), "ls-files", "-z", "--", *chosen.code).split("\0") if name}
        wrong = compare(files, code, chosen)
    except (CheckError, OSError, ValueError) as error:
        print(f"The check did not work: {error}")
        return 2
    ran = [times for path in code & files.keys() for times in files[path].values()]
    if not ran:
        print("The check did not work: the reports are about none of the files.")
        return 2
    print(f"Files: {len(code)}. Lines of code: {len(ran)}. No test runs {ran.count(False)} of them.")
    print("\n".join(["Fix these:", *wrong] if wrong else ["Nothing to fix."]))
    return int(bool(wrong))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
