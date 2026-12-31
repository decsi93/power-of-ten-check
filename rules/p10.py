"""Stop changes that break Holzmann's Power of Ten, in every language of a repository.

Usage:  python3 p10.py [--base COMMIT] [--new-only PATTERN ...] [--exceptions FILE]

It reads the commit HEAD of the repository in the current folder, never runs its code, and stops on:
  - any violation of rules 1 to 9, and any loop whose limit cannot be seen, that has no written exception
  - a code file in a language without a checker, a file of an unknown kind, or a file that was only read in part

Files that match a --new-only pattern may keep the violations they had in the commit --base (the first
parent of HEAD if not given), but may not get new ones. A line that is edited counts as new.
For those files, loops whose limit cannot be seen are only counted.

--exceptions names a file in the repository (power-of-ten.txt if not given) with lines such as
    main.py: R2 loops over read(name) -- read() returns a list of at most 1,000 lines
    ios/Header.h: file -- one #import, no code
Every exception needs a reason, and one that is no longer needed has to be removed.

The paper covers only C. The rules for other languages are adaptations, not Holzmann's text.
Exit code: 0 nothing to stop, 1 the change has to be fixed, 2 the check itself did not work.
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatch
from pathlib import Path
from typing import NamedTuple

TIMEOUT = 300  # seconds for each program that is started
MAX_FILES = 20_000
MAX_BYTES = 5_000_000  # for each file
MIN_REASON = 15  # characters
PARTLY_READ = 2  # exit code of a checker
RULE_OF_LOOPS = 2
RULE_OF_LENGTH = 4
HERE = Path(__file__).resolve().parent / "checkers"
CHECKERS = {
    "Python": [sys.executable, "-I", str(HERE / "p10py.py")],
    "Swift, Dart": ["node", str(HERE / "p10sd.mjs")],
    "Shell": ["node", str(HERE / "p10sh.mjs")],
    "JavaScript": ["node", str(HERE / "p10js.mjs")],
    "Batch": [sys.executable, "-I", str(HERE / "p10bat.py")],
}
LANGUAGES = {
    ".py": "Python",
    ".pyi": "Python",
    ".swift": "Swift, Dart",
    ".dart": "Swift, Dart",
    ".sh": "Shell",
    ".bash": "Shell",
    ".ksh": "Shell",
    ".command": "Shell",
    ".js": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".bat": "Batch",
    ".cmd": "Batch",
}
INTERPRETERS = {
    "python": "Python",
    "python3": "Python",
    "sh": "Shell",
    "bash": "Shell",
    "dash": "Shell",
    "ksh": "Shell",
    "zsh": "Shell",
    "node": "JavaScript",
}
DATA = frozenset(
    {
        ".cfg",
        ".conf",
        ".csv",
        ".docx",
        ".entitlements",
        ".example",
        ".gif",
        ".gitattributes",
        ".gitignore",
        ".gitkeep",
        ".gitleaksignore",
        ".icns",
        ".ico",
        ".iml",
        ".ini",
        ".jpeg",
        ".jpg",
        ".json",
        ".jsonl",
        ".lock",
        ".md",
        ".metadata",
        ".mp3",
        ".name",
        ".path",
        ".pbxproj",
        ".pdf",
        ".plist",
        ".png",
        ".properties",
        ".rar",
        ".resolved",
        ".rst",
        ".semgrepignore",
        ".service",
        ".srt",
        ".storyboard",
        ".strings",
        ".svg",
        ".timer",
        ".toml",
        ".trivyignore",
        ".tsv",
        ".ttf",
        ".txt",
        ".wav",
        ".xcassets",
        ".xcconfig",
        ".xcprivacy",
        ".xcscheme",
        ".xcsettings",
        ".xcworkspacedata",
        ".xib",
        ".xml",
        ".yaml",
        ".yml",
        ".zip",
    }
)
DATA_NAMES = frozenset({"LICENSE", "NOTICE", "CODEOWNERS", "Podfile.lock", ".editorconfig", ".python-version"})
FINDING = re.compile(r"^(?P<path>.+?):(?P<line>\d+): R(?P<rule>\d+) (?P<kind>VIOLATION|REVIEW) +(?P<message>.*)$")
EXCEPTION = re.compile(r"^(?P<path>[^:]+): (?:file|R(?P<rule>\d+) (?P<message>.+?)) -- (?P<reason>.+)$")
SCRIPT = re.compile(r"^(?P<indent>\s*)(?:- )?script: *[|>][-+0-9]*\s*$")


class CheckError(Exception):
    """The check could not do its work, so nothing is known about the code."""


class Finding(NamedTuple):
    """One line of a checker's report. `source` is the line of code it is about."""

    path: str
    line: int
    rule: int
    kind: str
    message: str
    source: str


class Report(NamedTuple):
    """What is known about one commit."""

    findings: list[Finding]
    counts: dict[str, int]
    notes: list[str]


def run(command: list[str], folder: Path, **environment: str) -> subprocess.CompletedProcess[str]:
    """Run a program with a time limit, and return what it printed and its result."""
    try:
        return subprocess.run(
            command,
            cwd=folder,
            env={**os.environ, **environment},
            check=False,
            timeout=TIMEOUT,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        message = f"{Path(command[0]).name} did not work: {error}"
        raise CheckError(message) from error


def git(folder: Path, *arguments: str, **environment: str) -> str:
    """Return what a git command prints, or raise if it fails."""
    result = run(["git", *arguments], folder, **environment)
    if result.returncode != 0:
        message = f"git {arguments[0]} failed: {result.stderr.strip()}"
        raise CheckError(message)
    return result.stdout


def base_of(repository: Path, wanted: str) -> str:
    """Return the commit to compare with, or "" for a repository's very first commit."""
    if wanted:
        return git(repository, "rev-parse", "--verify", "--end-of-options", f"{wanted}^{{commit}}").strip()
    if "\nparent " not in git(repository, "cat-file", "-p", "HEAD^{commit}").split("\n\n", 1)[0]:
        return ""
    if run(["git", "rev-parse", "--verify", "--quiet", "HEAD^1"], repository).returncode != 0:
        message = "the commit before HEAD is missing: check out with fetch-depth 2"
        raise CheckError(message)
    return git(repository, "rev-parse", "HEAD^1").strip()


def export(repository: Path, commit: str, folder: Path) -> list[str]:
    """Write the files of a commit to a folder, and return the names of those that are not links."""
    listing = git(repository, "ls-tree", "-r", "-z", commit).split("\0")
    if len(listing) > MAX_FILES:
        message = f"more than {MAX_FILES} files"
        raise CheckError(message)
    index = str(folder.with_suffix(".index"))
    git(repository, "read-tree", commit, GIT_INDEX_FILE=index)
    git(repository, "checkout-index", "--all", f"--prefix={folder}/", GIT_INDEX_FILE=index)
    return [name for mode, _, name in (entry.partition("\t") for entry in listing if entry) if mode[:6] != "120000"]


def language_of(path: Path) -> str:
    """Return the checker for a file, "data" if it holds no code, or "" if nobody knows."""
    if path.is_dir():
        return ""
    with path.open("rb") as file:
        first = file.readline(200).decode("utf-8", "replace")
    if first.startswith("#!"):
        words = [word.rsplit("/", 1)[-1] for word in first[2:].split() if not word.startswith("-")]
        name = next((word for word in words if word != "env"), "")
        return INTERPRETERS.get(re.sub(r"[\d.]+$", "", name), INTERPRETERS.get(name, ""))
    suffix = path.suffix.lower() or path.name.lower()
    if suffix in LANGUAGES:
        return LANGUAGES[suffix]
    return "data" if suffix in DATA or path.name in DATA_NAMES else ""


def workflow_script(path: Path) -> str:
    """Return the JavaScript in a workflow's `script:` blocks, each line at its own line number."""
    lines, inside, found = path.read_text("utf-8", "replace").splitlines(), -1, False
    for place, line in enumerate(lines):
        start = SCRIPT.match(line)
        if inside >= 0 and line.strip() and len(line) - len(line.lstrip()) <= inside:
            lines[place - 1] += " }"
            inside = -1
        if inside >= 0:
            continue
        lines[place] = ""
        if start:
            inside, found = len(start["indent"]), True
            lines[place] = f"async function script{place}() {{"
    return "\n".join(lines) + (" }" if inside >= 0 else "") + "\n" if found else ""


def sort_files(folder: Path, names: list[str]) -> tuple[dict[str, list[str]], list[Finding]]:
    """Return the files for each checker, and a finding for each file that none can read."""
    files: dict[str, list[str]] = {}
    unknown = []
    for name in names:
        path = folder / name
        language = language_of(path)
        if language != "data" and path.is_file() and path.stat().st_size > MAX_BYTES:
            unknown.append(Finding(name, 1, 0, "VIOLATION", "too long to be checked", ""))
        elif not language:
            unknown.append(Finding(name, 1, 0, "VIOLATION", "no checker for this kind of file", ""))
        elif language != "data":
            files.setdefault(language, []).append(f"./{name}")
        elif name.startswith(".github/") and path.suffix in {".yml", ".yaml"} and (code := workflow_script(path)):
            path.with_name(path.name + ".js").write_text(code, "utf-8")
            files.setdefault("JavaScript", []).append(f"./{name}.js")
    return files, unknown


def read_output(folder: Path, output: str) -> tuple[list[Finding], list[str]]:
    """Return the findings in a checker's output, and its remarks."""
    findings, notes, texts = [], [], {}
    for line in output.splitlines():
        match = FINDING.match(line)
        if match:
            name = match["path"].removeprefix("./")
            if name not in texts:
                texts[name] = (folder / name).read_text("utf-8", "replace").splitlines()
            number = int(match["line"])
            source = texts[name][number - 1].strip() if 0 < number <= len(texts[name]) else ""
            if (
                name.endswith("_test.dart")
                and int(match["rule"]) == RULE_OF_LENGTH
                and match["message"].startswith("main is ")
            ):
                continue  # main() is the list of tests in this file, and has to be free to grow
            shown = re.sub(r"(\.ya?ml)\.js$", r"\1", name)
            findings.append(Finding(shown, number, int(match["rule"]), match["kind"], match["message"], source))
        elif part := re.match(r"NOTE (?:\./)?(.+?): (.*(?:not checked|only in part|cannot be|not read).*)", line):
            findings.append(Finding(part[1], 1, 0, "VIOLATION", re.sub(r" at line .*", "", part[2]), ""))
            notes.append(line)
        elif line.startswith(("R5 ", "R8 ", "NOTE ")):
            notes.append(line)
    return findings, notes


def ask(folder: Path, language: str, files: list[str]) -> tuple[list[Finding], list[str]]:
    """Run one checker, and make sure that it has read every file or says which ones it has not."""
    result = run([*CHECKERS[language], *files], folder)
    findings, notes = read_output(folder, result.stdout)
    skipped = sum(found.rule == 0 and "not checked" in found.message for found in findings)
    total = re.search(r"^Files (\d+)", result.stdout, re.MULTILINE)
    unread = any(found.rule == 0 for found in findings)
    if result.returncode not in {0, 1, 2} or total is None or (result.returncode == PARTLY_READ and not unread):
        message = f"the {language} checker failed: {(result.stderr or result.stdout).strip()[-500:]}"
        raise CheckError(message)
    if int(total[1]) not in {len(files), len(files) - skipped}:
        message = f"the {language} checker read {total[1]} of {len(files)} files"
        raise CheckError(message)
    return findings, notes


def examine(repository: Path, commit: str, folder: Path) -> Report:
    """Return what the checkers find in one commit."""
    if not commit:
        return Report([], {}, [])
    files, findings = sort_files(folder, export(repository, commit, folder))
    notes: list[str] = []
    for language in sorted(files):
        found, remarks = ask(folder, language, files[language])
        findings += found
        notes += [f"{language}: {remark}" for remark in remarks]
    return Report(findings, {language: len(names) for language, names in files.items()}, notes)


def read_exceptions(path: Path) -> dict[tuple[str, int, str], str]:
    """Return the written exceptions: file, rule and message, with the reason."""
    found: dict[tuple[str, int, str], str] = {}
    if not path.is_file():
        return found
    for number, line in enumerate(path.read_text("utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        match = EXCEPTION.match(line)
        if match is None or len(match["reason"].strip()) < MIN_REASON:
            message = f"{path.name}:{number}: not an exception with a reason: {line}"
            raise CheckError(message)
        found[match["path"], int(match["rule"] or 0), (match["message"] or "").strip()] = match["reason"]
    return found


def key(found: Finding) -> tuple[int, str, str]:
    """Return what makes two findings the same one, also after the code has moved."""
    message = re.sub(r"\d+", "#", found.message)
    if found.rule in {0, RULE_OF_LENGTH}:
        return found.rule, Path(found.path).name, message
    return found.rule, message, "" if found.rule == 1 else found.source


def added(now: list[Finding], before: list[Finding]) -> list[Finding]:
    """Return the findings that the older commit does not have, and functions that have grown."""
    known = Counter(key(found) for found in before)
    sizes: dict[tuple[int, str, str], int] = {}
    for found in before:
        if found.rule == RULE_OF_LENGTH:
            sizes[key(found)] = max(sizes.get(key(found), 0), length(found))
    new = []
    for found in now:
        same = key(found)
        known[same] -= 1
        if known[same] < 0 or (found.rule == RULE_OF_LENGTH and length(found) > sizes[same]):
            new.append(found)
    return new


def length(found: Finding) -> int:
    """Return the number of lines that a finding for rule 4 names."""
    size = re.search(r"\bis (\d+) lines", found.message)
    if size is None:
        message = f"no length in: {found.message}"
        raise CheckError(message)
    return int(size[1])


def judge(now: Report, before: Report, patterns: list[str], excused: dict[tuple[str, int, str], str]) -> list[str]:
    """Return a line for everything that has to be fixed."""
    old = {found for found in now.findings if any(fnmatch(found.path, pattern) for pattern in patterns)}
    strict = [
        found
        for found in now.findings
        if found not in old and (found.kind == "VIOLATION" or found.rule == RULE_OF_LOOPS)
    ]
    kept = [found for found in now.findings if found in old and found.kind == "VIOLATION"]
    wrong = strict + added(kept, [found for found in before.findings if found.kind == "VIOLATION"])
    used, lines = set(), []
    for found in sorted(set(wrong)):
        names = [(found.path, 0, ""), (found.path, found.rule, found.message.split(": confirm")[0].strip())]
        reasons = [name for name in names if name in excused]
        used.update(reasons)
        if not reasons:
            rule = f"R{found.rule}" if found.rule else "not checked"
            lines.append(f"{found.path}:{found.line}: {rule}: {found.message}")
    return lines + [
        f"{path}: R{rule} {message}: this exception is not needed"
        for path, rule, message in excused
        if (path, rule, message) not in used
    ]


def options(arguments: list[str]) -> argparse.Namespace:
    """Return the settings from the command line."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="")
    parser.add_argument("--new-only", nargs="*", default=[])
    parser.add_argument("--exceptions", default="power-of-ten.txt")
    return parser.parse_args(arguments)


def main(arguments: list[str]) -> int:
    """Compare two commits, print the report and return the exit code."""
    chosen, repository = options(arguments), Path.cwd()
    with tempfile.TemporaryDirectory() as temporary, ThreadPoolExecutor(2) as workers:
        head, base = Path(temporary, "head"), Path(temporary, "base")
        try:
            older = base_of(repository, chosen.base) if chosen.new_only else ""
            jobs = workers.submit(examine, repository, "HEAD", head), workers.submit(examine, repository, older, base)
            now, before = (job.result() for job in jobs)
            wrong = judge(now, before, chosen.new_only, read_exceptions(head / chosen.exceptions))
        except (CheckError, OSError, UnicodeDecodeError) as error:
            print(f"The check did not work, so nothing is known about the code: {error}")
            return 2
    print("Files read: " + (", ".join(f"{name} {count}" for name, count in sorted(now.counts.items())) or "none"))
    print("\n".join(["", "Only reported:", *now.notes, ""]))
    old = sum(found.kind == "VIOLATION" for found in now.findings) - len(wrong)
    print(
        f"To judge by reading: {sum(found.kind == 'REVIEW' for found in now.findings)}. Older or excused: {max(old, 0)}"
    )
    print("\n".join(["", "To fix:", *wrong]) if wrong else "\nNothing to fix.")
    return int(bool(wrong))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
