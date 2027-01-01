"""Plant one fault for each rule and language, and see that the check stops it."""

import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import override
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rules"))
import p10

GIT = shutil.which("git") or ""
LONG_PY = "def f():\n    x = 0\n" + "    x += 1\n" * 61 + "    return x\n"
LONG_SWIFT = "func f() -> Int {\n    var x = 0\n" + "    x += 1\n" * 61 + "    return x\n}\n"
LONG_DART = "int f() {\n  var x = 0;\n" + "  x += 1;\n" * 61 + "  return x;\n}\n"
LONG_JS = '"use strict";\nfunction f() {\n  let x = 0;\n' + "  x += 1;\n" * 61 + "  return x;\n}\nf();\n"
LONG_SH = "#!/bin/sh\nset -eu\nf() (\n" + "  echo hi\n" * 61 + ")\nf\n"
LONG_BAT = "@echo off\n" + "echo hi\n" * 61
FAULTS = {
    ("py", 1): "def f(x):\n    return f(x - 1)\n",
    ("py", 2): "def f(x):\n    while True:\n        if x():\n            break\n",
    ("py", 3): "from functools import cache\n\n\n@cache\ndef f(x):\n    return x\n",
    ("py", 4): LONG_PY,
    ("py", 6): "def f(items=[]):\n    return items\n",
    ("py", 7): "def f(x):\n    try:\n        x()\n    except Exception:\n        pass\n",
    ("py", 8): "def f(x):\n    return eval(x)\n",
    ("py", 9): "def f(names, name):\n    names[name]()\n",
    ("swift", 1): "func f(x: Int) -> Int { return f(x: x - 1) }\n",
    ("swift", 2): "func f() { while true { if g() { break } } }\n",
    ("swift", 3): "func f() { let p = malloc(10)\n free(p) }\n",
    ("swift", 4): LONG_SWIFT,
    ("swift", 6): "var count = 0\n",
    ("swift", 7): "func f() { try? save() }\n",
    ("swift", 8): 'func f() { let c = NSClassFromString("A")\n print(c as Any) }\n',
    ("swift", 9): "func f(x: Int?) -> Int { return x! }\n",
    ("dart", 1): "int f(int x) { return f(x - 1); }\n",
    ("dart", 2): "void f() { while (true) { if (g()) { break; } } }\n",
    ("dart", 4): LONG_DART,
    ("dart", 6): "int count = 0;\n",
    ("dart", 7): "void f() { try { g(); } catch (e) {} }\n",
    ("dart", 8): "import 'dart:mirrors';\nvoid f() { print(1); }\n",
    ("dart", 9): "int f(int? x) { return x!; }\n",
    ("sh", 1): "#!/bin/sh\nset -eu\nf() (\n  f\n)\nf\n",
    ("sh", 2): "#!/bin/sh\nset -eu\nwhile true; do sleep 1; done\n",
    ("sh", 4): LONG_SH,
    ("sh", 6): '#!/bin/sh\nset -eu\nf() {\n  x=1\n  echo "$x"\n}\ng() {\n  x=2\n  echo "$x"\n}\nf\ng\n',
    ("sh", 7): "#!/bin/sh\ncurl http://localhost/a\n",
    ("sh", 8): '#!/bin/sh\nset -eu\neval "$1"\n',
    ("sh", 9): "#!/bin/sh\nset -eu\nrm -rf $1/a\n",
    ("js", 1): '"use strict";\nfunction f(x) {\n  return f(x - 1);\n}\nf(1);\n',
    ("js", 2): '"use strict";\nfunction f(g) {\n  while (true) {\n    if (g) break;\n  }\n}\nf(1);\n',
    ("js", 4): LONG_JS,
    ("js", 7): '"use strict";\nfunction f(g) {\n  try {\n    g.a();\n  } catch (e) {}\n}\nf(1);\n',
    ("js", 8): '"use strict";\nfunction f(x) {\n  return eval(x);\n}\nf("1");\n',
    ("bat", 1): "@echo off\ngoto end\n:end\necho hi\n",
    ("bat", 2): "@echo off\n:again\necho hi\ngoto again\n",
    ("bat", 4): LONG_BAT,
    ("bat", 6): "@echo off\nset A=1\necho hi\n",
    ("bat", 7): '@echo off\ncopy "a" "b"\necho hi\n',
    ("bat", 8): '@echo off\ncmd /c "echo hi" || exit /b 1\n',
    ("bat", 9): '@echo off\ndel /s "%A%\\*" || exit /b 1\n',
}
SOUND = {
    "py": "LIMIT = 3\n\n\ndef f():\n    return [number for number in range(LIMIT)]\n",
    "swift": "func f(x: Int?) -> Int {\n    guard let x else { return 0 }\n    return x\n}\n",
    "dart": "int f(int? x) {\n  return x ?? 0;\n}\n",
    "sh": '#!/bin/sh\nset -eu\necho "hi"\n',
    "js": '"use strict";\nfunction f(x) {\n  return x + 1;\n}\nconsole.log(f(1));\n',
    "bat": '@echo off\ncd /d "C:\\a" || exit /b 1\npython main.py\n',
}
HIDES_A_WARNING = (
    "noqa",
    "NOQA",
    "NoQA: F401",
    "ruff: noqa",
    "flake8: noqa",
    "ruff: disable[F401]",
    "ruff: ignore[F401]",
    "ruff: file-ignore[F401]",
    "type: ignore[assignment]",
    "pyright: ignore",
    "pylint: disable=eval-used",
    "mypy: ignore-errors",
    "mypy: ignore_errors=True",
    "mypy: IGNORE-ERRORS",
    "mypy: no-ignore-errors=False",
    "mypy: ignore_errors=False, ignore-errors",
    "mypy: disable-error-code=no-any-return",
    "mypy: warn-return-any, disable-error-code=assignment",
    "nosec",
)
HIDES_NOTHING = (
    "ruff: enable[F401]",
    "ruff finds nothing to ignore here",
    "mypy: enable-error-code=ignore-without-code",
    "mypy: ignore_errors=False",
    "mypy: warn-return-any, ignore-errors = off",
    "mypy: no-ignore-errors",
    "type: int",
)
WORKFLOW = """on: push
jobs:
  a:
    steps:
      - uses: actions/github-script@v9
        with:
          script: |
            const x = await github.rest.a();
            {code}
      - run: echo hi
"""


class Repository(unittest.TestCase):
    """A repository in a temporary folder, in which each test makes commits."""

    @override
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.old = Path(folder.name), Path.cwd()
        self.git("init", "-q")
        os.chdir(self.folder)
        self.addCleanup(os.chdir, self.old)

    def git(self, *arguments: str) -> None:
        settings = "-c user.name=a -c user.email=a@example.invalid -c commit.gpgsign=false -c core.hooksPath=/dev/null"
        subprocess.run(
            [GIT, *settings.split(), *arguments], cwd=self.folder, check=True, capture_output=True, timeout=60
        )

    def commit(self, **files: str) -> None:
        for name, text in files.items():
            path = self.folder / name.replace("__", "/").replace("_DOT_", ".")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, "utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")

    def start(self, *arguments: str) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = p10.main([*arguments])
        return code, output.getvalue()

    def expect(self, code: int, text: str, *arguments: str) -> None:
        result, output = self.start(*arguments)
        self.assertEqual(result, code, output)
        self.assertIn(text, output)


class EveryLanguage(Repository):
    def test_planted_faults(self) -> None:
        for (ending, rule), code in FAULTS.items():
            with self.subTest(ending=ending, rule=rule):
                self.commit(**{f"code_DOT_{ending}": code})
                self.expect(1, f"code.{ending}:")
                self.expect(1, f": R{rule}: ")
                self.git("rm", "-q", f"code.{ending}")

    def test_sound_code(self) -> None:
        self.commit(**{f"code_DOT_{ending}": code for ending, code in SOUND.items()}, a_DOT_md="hi")
        self.expect(0, "Files read: Batch 1, JavaScript 1, Python 1, Shell 1, Swift, Dart 2")

    def test_python_comments_that_hide_a_warning(self) -> None:
        self.commit(a_DOT_py="".join(f"print(1)  # {text}\n" for text in (*HIDES_A_WARNING, *HIDES_NOTHING)))
        code, output = self.start()
        found = [int(line) for line in re.findall(r"^a\.py:(\d+): R10: ", output, re.MULTILINE)]
        self.assertEqual((code, found), (1, list(range(1, len(HIDES_A_WARNING) + 1))), output)

    def test_a_very_long_comment_takes_no_longer_than_others(self) -> None:
        text = "mypy:#" * 50_000
        self.commit(a_DOT_py=f"print(1)  # {text}\n")
        with mock.patch.object(p10, "TIMEOUT", 20):
            self.expect(0, "Nothing to fix")

    def test_javascript_in_workflows(self) -> None:
        self.commit(_DOT_github__workflows__a_DOT_yml=WORKFLOW.replace("{code}", "return x + 1;"))
        self.expect(0, "JavaScript 1")
        self.commit(_DOT_github__workflows__a_DOT_yml=WORKFLOW.replace("{code}", "eval(x);"))
        self.expect(1, ".github/workflows/a.yml:9: R8: ")


class UnreadableCode(Repository):
    def test_code_that_no_checker_reads(self) -> None:
        for name, code in {
            "a.rb": "puts 1",
            "a.c": "int x;",
            "tool": "#!/usr/bin/perl\n",
            "a.unknown": "hi",
            "a.html": "<script>",
            "a.py": "def f(:",
            "a.swift": "func f( {{{ let",
            "a.dart": "void f( {{{ = ;",
            "a.js": "function ( {{",
            "a.sh": "#!/bin/zsh\necho hi\n",
            "b.sh": "#!/bin/sh\nif [ 1 ; do ((\n",
            "b.py": "x = 1\n#" + "x" * 5_000_000,
        }.items():
            with self.subTest(name=name):
                (self.folder / name).write_text(code, "utf-8")
                self.commit()
                self.expect(1, f"{name}:1: not checked: ")
                self.expect(0, "Nothing to fix", "--new-only", "*", "--base", "HEAD")
                self.git("rm", "-q", name)

    def test_scripts_without_an_ending_are_read(self) -> None:
        self.commit(tool="#!/usr/bin/env -S python3.14\ndef f(x):\n    return eval(x)\n")
        self.expect(1, "tool:3: R8: ")

    def test_attributes_cannot_hide_a_file(self) -> None:
        self.commit(_DOT_gitattributes="*.py export-ignore\n", a_DOT_py="def f(x):\n    return eval(x)\n")
        self.expect(1, "a.py:2: R8: ")

    def test_a_checker_that_crashes_stops_the_check(self) -> None:
        self.commit(a_DOT_py="x = 1\n")
        for command in (
            [sys.executable, "-c", "raise SystemExit(1)"],
            ["/no/such/program"],
            [sys.executable, "-c", "print('Files 0, functions 0')"],
            [sys.executable, "-c", "print('Files 1'); raise SystemExit(2)"],
        ):
            with self.subTest(command=command), mock.patch.dict(p10.CHECKERS, {"Python": command}):
                self.expect(2, "nothing is known")

    def test_a_checker_that_hangs_stops_the_check(self) -> None:
        self.commit(a_DOT_py="x = 1\n")
        slow = {"Python": [sys.executable, "-c", "import time; time.sleep(60)"]}
        with mock.patch.dict(p10.CHECKERS, slow), mock.patch.object(p10, "TIMEOUT", 1):
            self.expect(2, "did not work")

    def test_missing_history_stops_the_check(self) -> None:
        self.commit(a_DOT_py="x = 1\n")
        self.expect(0, "Nothing to fix", "--new-only", "*")
        self.commit(a_DOT_py="x = 2\n")
        with tempfile.TemporaryDirectory() as copy:
            subprocess.run([GIT, "clone", "-q", "--depth=1", f"file://{self.folder}", copy], check=True, timeout=60)
            os.chdir(copy)
            self.expect(2, "fetch-depth 2", "--new-only", "*")
            os.chdir(self.folder)
        self.expect(2, "rev-parse failed", "--new-only", "*", "--base", "no-such-commit")


class OnlyNew(Repository):
    OLD = "def f(x):\n    return eval(x)\n"

    def test_old_violations_may_stay_and_move(self) -> None:
        self.commit(a_DOT_py=self.OLD, c_DOT_py="x = 1\n")
        self.commit(b_DOT_md="hi")
        self.expect(1, "a.py:2: R8: ")
        self.expect(0, "Older or excused: 1", "--new-only", "*")
        self.git("mv", "a.py", "b.py")
        self.commit(b_DOT_py="Y = 1\n\n\n" + self.OLD)
        self.expect(0, "Older or excused: 1", "--new-only", "*")

    def test_new_and_edited_ones_are_stopped(self) -> None:
        self.commit(a_DOT_py=self.OLD)
        self.commit(a_DOT_py=self.OLD + "\n\n" + self.OLD.replace("f(", "g("))
        self.expect(1, "a.py:6: R8: ", "--new-only", "*")
        self.commit(a_DOT_py="def f(x):\n    return eval(x + '1')\n")
        self.expect(1, "a.py:2: R8: ", "--new-only", "*")

    def test_long_functions_may_shrink_but_not_grow(self) -> None:
        self.commit(a_DOT_py=LONG_PY)
        self.commit(a_DOT_py=LONG_PY.replace("    return x", "    x += 1\n    return x"))
        self.expect(1, "a.py:1: R4: f is 65 lines", "--new-only", "*")
        self.commit(a_DOT_py=LONG_PY)
        self.expect(0, "Nothing to fix", "--new-only", "*")

    def test_only_files_that_match_may_keep_theirs(self) -> None:
        self.commit(a_DOT_py=self.OLD, tests__a_DOT_py=self.OLD)
        self.commit()
        code, output = self.start("--new-only", "tests/*")
        self.assertEqual((code, "\na.py:2: R8" in output, "tests/a.py" in output), (1, True, False), output)

    def test_a_list_of_dart_tests_may_grow(self) -> None:
        self.commit(a_DOT_dart=LONG_DART.replace("int f()", "int main()"))
        self.expect(1, ": R4: main is ")
        self.git("mv", "a.dart", "a_test.dart")
        self.commit()
        self.expect(0, "Nothing to fix")


class Exceptions(Repository):
    LOOP = "def f(x):\n    for y in x():\n        print(y)\n"

    def test_only_with_a_reason_and_only_while_needed(self) -> None:
        self.commit(a_DOT_py=self.LOOP)
        self.expect(1, "a.py:2: R2: loops over x(): confirm")
        self.commit(power_DOT_txt="# why\n\na.py: R2 loops over x() -- x() returns at most ten values\n")
        self.expect(0, "Nothing to fix", "--exceptions", "power.txt")
        self.commit(power_DOT_txt="a.py: R2 loops over x() -- fine\n")
        self.expect(2, "power.txt:1: not an exception with a reason", "--exceptions", "power.txt")
        self.commit(power_DOT_txt="a.py: R2 loops over x() -- x() returns at most ten values\n", a_DOT_py="x = 1\n")
        self.expect(1, "this exception is not needed", "--exceptions", "power.txt")

    def test_a_file_that_no_checker_reads(self) -> None:
        self.commit(a_DOT_h="#import <a.h>\n", power_DOT_txt="a.h: file -- one #import and no code\n")
        self.expect(0, "Nothing to fix", "--exceptions", "power.txt")


if __name__ == "__main__":
    unittest.main()
