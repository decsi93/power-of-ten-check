"""Check Windows batch files against an adaptation of Holzmann's Power of Ten.

Usage:  python3 p10bat.py FILE [FILE ...]

The paper covers only C. What each rule means in a batch file:
  R1  no goto except "goto :eof"; no section and no script that starts itself
  R2  no loop without an end; every wait has a time limit
  R4  at most 60 lines per section, which is the code between two labels
  R6  "setlocal" before the first "set"; no "setx", which changes the settings of the computer
  R7  the result of every program is checked: "||", "&&", or errorlevel on the next line
  R8  no command taken from a variable, no code inside text (cmd /c "...", powershell -Command)
  R9  every value used as an argument is in quotes; nothing is deleted below a path that may be empty
Rule 3 has no counterpart. Rule 5 is only counted. For Rule 10 no strict analyser is known.

Each finding is one line:  file:line: R<rule> VIOLATION|REVIEW  message
Exit code: 0 no violations, 1 violations found, 2 bad usage or a file that was not read.
"""

import re
import sys
from pathlib import Path
from typing import NamedTuple

MAX_LINES = 60  # Rule 4
MAX_BYTES = 1_000_000
BUILT_IN = frozenset(
    {
        "assoc",
        "break",
        "call",
        "chcp",
        "cls",
        "color",
        "date",
        "echo",
        "else",
        "endlocal",
        "exit",
        "for",
        "ftype",
        "goto",
        "if",
        "path",
        "pause",
        "popd",
        "prompt",
        "rem",
        "set",
        "setlocal",
        "shift",
        "time",
        "title",
        "ver",
        "verify",
        "vol",
    }
)
DELETES = frozenset({"del", "erase", "rd", "rmdir"})
MOVES = frozenset({"cd", "chdir", "pushd"})
VALUE = re.compile(r"%~?[a-z]*[0-9*]|%[^%\s\"]+%|![^!\s\"]+!|%%~?[a-z]+", re.IGNORECASE)
LOOP = re.compile(r'\bfor\s+(/[a-z]\s+("[^"]*"\s+|[^\s%"]+\s+)?)*%%~?\S\s+in\s*\([^)]*\)\s*do\b', re.IGNORECASE)
CONDITION = re.compile(
    r'\s*@?\s*(else\s+)?if\s+(/i\s+)?(not\s+)?(exist\s+("[^"]*"|[^\s"]+)|defined\s+\S+|errorlevel\s+\d+|'
    r'("[^"]*"|[^\s"=]+)\s*(==|\b(equ|neq|lss|leq|gtr|geq)\b)\s*("[^"]*"|[^\s"]+))\s*',
    re.IGNORECASE,
)


class Finding(NamedTuple):
    """One place where the code breaks a rule, or where somebody has to look."""

    line: int
    rule: int
    kind: str
    message: str


class Line(NamedTuple):
    """One line of code, with what stands in quotes hidden in `masked`."""

    number: int
    text: str
    masked: str
    checked: bool
    last: bool


def broken(line: int, rule: int, message: str) -> Finding:
    """Return a violation."""
    return Finding(line, rule, "VIOLATION", message)


def unsure(line: int, rule: int, message: str) -> Finding:
    """Return something that a person has to judge."""
    return Finding(line, rule, "REVIEW", message)


def mask(text: str) -> str:
    """Return the text with everything in quotes replaced, at the same length."""
    return re.sub(r'"[^"]*"', lambda found: '"' + "_" * (len(found[0]) - 2) + '"', text)


def code_lines(lines: list[str]) -> list[Line]:
    """Return the lines that hold code, and whether the next one looks at the result."""
    code = [(number, raw.strip()) for number, raw in enumerate(lines, 1)]
    code = [(n, text) for n, text in code if text and not re.match(r"(::|@?rem(\s|$))", text, re.IGNORECASE)]
    found = []
    for place, (number, text) in enumerate(code):
        after = code[place + 1][1].lower() if place + 1 < len(code) else ""
        masked = mask(text)
        looked = "||" in masked or "&&" in masked or "errorlevel" in after
        found.append(Line(number, text, masked, looked, place + 1 == len(code)))
    return found


def commands(line: Line) -> list[str]:
    """Return the commands of a line, without the loops and conditions around them."""
    text, masked = line.text, line.masked
    for loop in LOOP.finditer(masked):
        blank = " " * (loop.end() - loop.start())
        text = text[: loop.start()] + blank + text[loop.end() :]
        masked = masked[: loop.start()] + blank + masked[loop.end() :]
    found, start = [], 0
    for place in range(len(masked) + 1):
        if place < len(masked) and (masked[place] not in "&|()" or masked[max(place - 1, 0)] == "^"):
            continue
        condition = CONDITION.match(masked[start:place])
        part = text[start + (condition.end() if condition else 0) : place]
        found.append(re.sub(r"^else\b", "", part.strip().lstrip("@").strip(), flags=re.IGNORECASE).strip())
        start = place + 1
    return [part for part in found if part]


def tool_of(command: str) -> str:
    """Return the name of the program that a command starts."""
    match = re.match(r'"([^"]+)"|([^\s/]+)', command)
    name = (match[1] or match[2]) if match else ""
    return name.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def jumps(line: Line, labels: dict[str, int]) -> list[Finding]:
    """Rules 1 and 2: every goto, and loops that cannot end."""
    found = []
    for target in re.findall(r"\bgoto\s+:?([^\s&|)]+)", line.masked, re.IGNORECASE):
        if target.lower() == "eof":
            continue
        if labels.get(target.lower(), line.number) < line.number:
            found.append(broken(line.number, 2, f"goto {target} jumps back: a loop without a limit"))
        else:
            found.append(broken(line.number, 1, f"goto {target}: use call, or exit /b"))
    if re.search(r"\bfor\s+/l\s+\S+\s+in\s*\(\s*[^,\s]+[,\s]+0[,\s]", line.masked, re.IGNORECASE):
        found.append(broken(line.number, 2, "for /l with step 0 never ends"))
    if re.search(r"\bfor\s+/[fr]\b", line.masked, re.IGNORECASE):
        found.append(unsure(line.number, 2, "loops over a file, a command or a folder tree: confirm it is limited"))
    return found


def starts_itself(line: Line, command: str, section: str, own: str) -> list[Finding]:
    """Rule 1: recursion."""
    words = command.lower().replace('"', " ").split()
    if words[:2] == ["call", f":{section}"]:
        return [broken(line.number, 1, f"section '{section}' calls itself")]
    if {own, "%0", "%~0", "%~f0", "%~nx0"} & set(words) and words[0] not in {"echo", "rem"}:
        return [broken(line.number, 1, "the script starts itself")]
    return []


def waits(line: Line, command: str) -> list[Finding]:
    """Rule 2: waiting without a time limit."""
    tool, low = tool_of(command), command.lower()
    if (tool == "ping" and re.search(r"\s[-/]t\b", low)) or (tool == "timeout" and re.search(r"\s-1\b", low)):
        return [broken(line.number, 2, f"{tool} waits for ever")]
    if tool == "curl" and "--max-time" not in low and " -m " not in low:
        return [broken(line.number, 2, "curl without --max-time can wait for ever")]
    if tool == "start" and "/wait" in low:
        return [unsure(line.number, 2, "start /wait has no time limit: confirm that the program ends by itself")]
    return []


def variables(line: Line, command: str, *, isolated: bool) -> list[Finding]:
    """Rule 6: variables that outlive the script."""
    tool = tool_of(command)
    if tool == "set" and not isolated:
        return [broken(line.number, 6, "set before setlocal: the variable stays after the script")]
    if tool == "setx":
        return [broken(line.number, 6, "setx changes the settings of the user or the computer")]
    return []


def results(line: Line, command: str) -> list[Finding]:
    """Rule 7: programs whose result nobody looks at. The last one gives the script its result."""
    tool = tool_of(command)
    if line.checked or tool in BUILT_IN or tool.startswith(("%", "!", ":", ">", "<")):
        return []
    if line.last and tool not in MOVES:
        return []
    return [broken(line.number, 7, f"nobody checks whether '{tool}' worked")]


def hidden_code(line: Line, command: str) -> list[Finding]:
    """Rule 8: code that cannot be read where it runs."""
    tool, low = tool_of(command), command.lower()
    if re.match(r'"?[%!]', command):
        return [broken(line.number, 8, "the command comes from a variable")]
    if tool in {"powershell", "pwsh"} and re.search(r"\s[-/](c|command|e|ec|enc|encodedcommand)\b", low):
        return [broken(line.number, 8, "code inside text: put it in a .ps1 file, where it can be checked")]
    if tool == "cmd" and re.search(r"\s?/[ck]\b", low):
        return [broken(line.number, 8, "cmd /c with a command as text: start the program directly")]
    if tool == "setlocal" and "enabledelayedexpansion" in low:
        return [unsure(line.number, 8, "delayed expansion: a file name with ! in it is changed")]
    return []


def values(line: Line, command: str) -> list[Finding]:
    """Rule 9: values that can be empty, or that hold spaces and signs."""
    tool = tool_of(command)
    if tool in DELETES and re.search(r"\s?/s\b", command, re.IGNORECASE) and re.search(r'\s"?[%!]', command):
        return [broken(line.number, 9, f"{tool} /s below a variable: if it is empty, this deletes elsewhere")]
    if tool not in {"echo", "set", "title", "rem"} and VALUE.search(mask(command)):
        return [broken(line.number, 9, "a value without quotes: it splits at spaces, and & in it starts a command")]
    return []


def sizes(code: list[Line], end: int) -> list[Finding]:
    """Rule 4: sections that are too long."""
    found, name, first, size = [], "top", 1, 0
    for line in [*code, Line(end, ":", ":", checked=True, last=True)]:
        if not line.text.startswith(":"):
            size += 1
            continue
        if size > MAX_LINES:
            found.append(broken(first, 4, f"section '{name}' is {size} lines (limit {MAX_LINES})"))
        name, first, size = line.text[1:].strip() or "top", line.number, 0
    return found


def findings(name: str, lines: list[str]) -> list[Finding]:
    """Return what breaks the rules in one file."""
    code = code_lines(lines)
    labels = {line.text[1:].split()[0].lower(): line.number for line in code if re.match(r":[^\s:]", line.text)}
    found, section, isolated = sizes(code, len(lines)), "", False
    for line in code:
        if line.text.startswith(":"):
            section = line.text[1:].strip().lower()
            continue
        found += jumps(line, labels)
        for command in commands(line):
            found += starts_itself(line, command, section, Path(name).name.lower())
            found += waits(line, command) + results(line, command) + hidden_code(line, command)
            found += variables(line, command, isolated=isolated) + values(line, command)
            isolated = isolated or tool_of(command) == "setlocal"
    return sorted(set(found))


def read(name: str) -> list[str]:
    """Return the lines of a file. Raises OSError if it can't be read, or is too long."""
    with Path(name).open("rb") as file:
        data = file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        message = f"more than {MAX_BYTES} bytes"
        raise OSError(message)
    return data.decode("utf-8", "replace").splitlines()


def main(names: list[str]) -> int:
    """Check the files and print what was found."""
    if not names or names[0] in {"-h", "--help"}:
        print(__doc__)
        return 2
    result = checks = 0
    for name in names:
        try:
            lines = read(name)
        except OSError as error:
            print(f"NOTE {name}: not checked: {error}")
            result = 2
            continue
        for found in findings(name, lines):
            print(f"{name}:{found.line}: R{found.rule} {found.kind}  {found.message}")
            result = max(result, int(found.kind == "VIOLATION"))
        checks += sum(len(re.findall(r"\bif\b|\|\|", line.masked, re.IGNORECASE)) for line in code_lines(lines))
    print(f"\nFiles {len(names)}, checks {checks}")
    print("Not checked here: R3, R5, R10, and values that arrive at run time.")
    return result


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
