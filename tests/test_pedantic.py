"""Add warnings to a small repository, and see that the check stops the new ones only."""

import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
import unittest
from pathlib import Path
from typing import override
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pedantic"))
import pedantic

GIT = shutil.which("git") or ""
FINE = '"""Say what it does."""\n\n\ndef f(x: int) -> int:\n    """Add one."""\n    return x + 1\n'
HIDE = "no" + "qa"  # in two parts, because this repository refuses the real comment
OLD = "def old(x):\n    return x\n"
OLD_TYPE = '"""Say."""\n\n\ndef f(x: list) -> None:\n    """Do."""\n    print(x)\n'
LONG = '"""Say what it does."""\n\n\ndef f(x: int) -> int:\n    """Add."""\n' + "    x += 1\n" * 51 + "    return x\n"


class Repository(unittest.TestCase):
    """A repository in a temporary folder, in which each test makes commits."""

    @override
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(folder.name)
        self.git("init", "-q")

    def git(self, *arguments: str) -> None:
        settings = "-c user.name=a -c user.email=a@example.invalid -c commit.gpgsign=false -c core.hooksPath=/dev/null"
        subprocess.run([GIT, *settings.split(), *arguments], check=True, capture_output=True, timeout=60)

    def commit(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_text(text, "utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")

    def start(self, *arguments: str) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = pedantic.main([*arguments])
        return code, output.getvalue()

    def expect(self, code: int, *texts: str) -> None:
        result, output = self.start()
        self.assertEqual(result, code, output)
        for text in texts:
            self.assertIn(text, output)


class OnlyNew(Repository):
    def test_old_warnings_may_stay_and_move(self) -> None:
        self.commit({"a.py": OLD})
        self.expect(1, "a.py:1: ANN001 ", "a.py:1: no-untyped-def ")
        self.commit({"b.md": "hi"})
        self.expect(0, "Python files read: 1. Older warnings that may stay: 5\n", "Nothing to fix.")
        self.git("mv", "a.py", "b.py")
        self.commit({"b.py": "\n\n" + OLD})
        self.expect(0, "Nothing to fix.")
        self.commit({"c.py": "X = 1\n"})
        self.expect(1, "To fix:\nc.py:1: D100 Missing docstring in public module\n")

    def test_new_ones_are_stopped_in_the_line_that_was_added(self) -> None:
        method = "    def setUp(self):\n        print(1)\n"
        old = "import unittest\n\n\n" + "".join(f"class {name}(unittest.TestCase):\n{method}\n\n" for name in "AB")
        new = old.replace("class A", f"class C(unittest.TestCase):\n{method}\n\nclass A")
        for name in ("tests/a.py", "tests/a b.py", "tests/é.py"):
            with self.subTest(name=name):
                self.commit({name: old})
                self.commit({name: new})
                code, output = self.start()
                found = set(re.findall(r"^(tests/.+?):(\d+): ", output, re.MULTILINE))
                self.assertEqual((code, found), (1, {(name, "5")}), output)
                self.assertIn(f"{name}:5: no-untyped-def ", output)

    def test_a_renamed_file_keeps_its_old_lines(self) -> None:
        self.git("config", "diff.renames", "false")
        old = '"""Say."""\n\nX = {}\n\n\n' + "\n\n".join(f"class {name}:\n    def f(self): ...\n" for name in "AB")
        self.commit({"a.py": old.format(1)})
        self.git("mv", "a.py", "b.py")
        self.commit({"b.py": old.format('eval("1")')})
        code, output = self.start()
        self.assertEqual((code, re.findall(r"^(\S+:\d+: \S+)", output, re.MULTILINE)), (1, ["b.py:3: S307"]), output)
        self.commit({"b.py": old.format(1)})
        self.git("mv", "b.py", "c.py")
        self.commit({"c.py": old.format(1).replace("class A", "class C:\n    def f(self): ...\n\n\nclass A")})
        code, output = self.start()
        self.assertEqual(
            (code, set(re.findall(r"^(\S+:\d+): ", output, re.MULTILINE))), (1, {"c.py:6", "c.py:7"}), output
        )

    def test_an_edited_line_counts_as_new(self) -> None:
        self.commit({"a.py": OLD})
        self.commit({"a.py": OLD.replace("(x)", "(x, y=1)")})
        self.expect(1, "a.py:1: ANN001 ", "parameter `x`")
        self.commit({"a.py": FINE.replace("int:", "int:  # " + "x" * 140)})
        self.commit({"a.py": FINE.replace("int:", "int:  # " + "x" * 120)})
        self.expect(1, "a.py:4: E501 Line too long (145 > 120)")

    def test_a_file_without_docstring_may_get_another_first_line(self) -> None:
        self.commit({"a.py": "X = 1\n"})
        self.commit({"a.py": "Y = 1\nX = 1\n"})
        self.expect(0, "Nothing to fix.")

    def test_any_warning_about_a_file_allows_another_first_line(self) -> None:
        names = {"colorsys.py": "A005", "a.py": "D100", "e/__init__.py": "D104", "b.py": "EXE002", "e/aB.py": "N999"}
        self.commit({"b.py": "X = 1\n"})
        Path("b.py").chmod(0o755)
        self.commit(dict.fromkeys(names, "X = 1\n"))
        code, output = self.start()
        self.assertEqual((code, [name for name in names if f"{name}:1: {names[name]} " not in output]), (1, []), output)
        self.commit(dict.fromkeys(names, "Y = 1\nX = 1\n"))
        self.expect(0, "Nothing to fix.")

    def test_any_commit_can_be_the_older_one(self) -> None:
        self.commit({"a.py": FINE})
        self.git("tag", "start")
        self.commit({"a.py": FINE + OLD})
        self.commit({"b.md": "hi"})
        self.expect(0, "Nothing to fix.")
        code, output = self.start("--base", "start")
        self.assertEqual((code, "a.py:7: no-untyped-def " in output), (1, True), output)
        code, output = self.start("--base", "no-such-commit")
        self.assertEqual((code, "nothing is known about the code: git rev-parse failed" in output), (2, True), output)

    def test_what_is_too_long_may_shrink_but_not_grow(self) -> None:
        self.commit({"a.py": LONG})
        self.commit({"a.py": LONG.replace("    return", "    x += 1\n    return").replace("f(x: int)", "f(x: int, /)")})
        self.expect(1, "a.py:4: PLR0915 Too many statements (53 > 50)")
        self.commit({"a.py": LONG})
        self.expect(0, "Nothing to fix.")

    def test_functions_of_the_same_name_are_compared_one_by_one(self) -> None:
        more = "    x += 1\n"
        longest = LONG.replace("    return", more * 20 + "    return")
        self.commit({"a.py": LONG, "b.py": longest})
        self.commit({"a.py": LONG.replace("    return", more + "    return")})
        code, output = self.start()
        self.assertEqual((code, output.count("PLR0915")), (1, 1), output)
        self.assertIn("a.py:4: PLR0915 Too many statements (53 > 50)", output)
        self.git("mv", "b.py", "c.py")
        self.commit({"a.py": LONG})
        self.expect(0, "Nothing to fix.")
        self.commit({"a.py": longest, "c.py": LONG})
        self.expect(1, "To fix:\na.py:4: PLR0915 Too many statements (72 > 50)\n")

    def test_functions_of_the_same_name_in_one_file(self) -> None:
        longest = LONG.replace("    return", "    x += 1\n" * 20 + "    return")
        start, short, long = LONG[: LONG.index("def")], LONG[LONG.index("def") :], longest[longest.index("def") :]
        self.commit({"a.py": start + long + "\n\n" + short})
        self.commit({"a.py": start + short + "\n\n" + long})
        self.expect(0, "Nothing to fix.")

    def test_methods_are_compared_with_themselves(self) -> None:
        def write(name: str, **sizes: int) -> None:
            parts = (
                (f'class {one}:\n    """Do."""\n\n    def f(self, x):\n', "        x += 1\n" * size)
                for one, size in sizes.items()
            )
            self.commit({name: "\n\n".join(f"{head}{body}        return x\n" for head, body in parts)})

        write("a.py", A=60, B=80)
        write("a.py", A=51, B=61)
        self.expect(0, "Nothing to fix.")
        write("a.py", A=40, B=40, C=60)
        self.expect(1, "Too many statements (60 > 50)")
        write("a.py", A=40, B=51, C=40)
        self.expect(1, "Too many statements (51 > 50)")
        write("a.py", A=40, D=51, C=40)
        self.expect(0, "Nothing to fix.")
        write("a.py", A=60, B=80)
        self.git("mv", "a.py", "c.py")
        write("c.py", A=51, B=61)
        self.expect(0, "Nothing to fix.")
        self.git("rm", "-q", "c.py")
        write("b.py", E=62)
        self.expect(1, "To fix:\nb.py:4: PLR0915 Too many statements (62 > 50)\n")
        write("a.py", A=80)
        self.git("rm", "-q", "a.py")
        write("b.py", F=75)
        self.expect(1, "To fix:\nb.py:4: PLR0915 Too many statements (75 > 50)\n")

    def test_a_function_after_a_class_is_not_part_of_it(self) -> None:
        text = LONG[LONG.index("def") :].replace("\n", "\n    ").rstrip()
        late = f"if print:\n    {text}\n"
        for first in ('class A:\n    """Do."""\n\n    def f(self) -> None:\n        """Do."""\n', "class A: f = 1\n"):
            with self.subTest(first=first):
                start = f'"""Say."""\n\n\n{first}\n\n'
                self.commit({"a.py": start + late})
                self.commit({"a.py": f"{start}{FINE[FINE.index('def') :].replace('f(', 'helper(')}\n\n{late}"})
                self.expect(0, "Nothing to fix.")

    def test_the_full_name_of_a_function(self) -> None:
        text = "class A: x = 1\nif x:\n    # no\n    class B:\n        async def f(): pass\n\n"
        text += "    def g():\n        def h(): pass\ndef i(): pass\n"
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
        self.assertEqual(pedantic.names(tokens), {1: "A", 4: "B", 5: "B.f", 7: "g", 8: "g.h", 9: "i"})

    def test_new_code_may_call_old_functions_without_types(self) -> None:
        self.commit({"a.py": OLD})
        self.commit({"b.py": '"""Say what it does."""\n\nfrom a import old\n\nvalue: int = old(1)\n'})
        self.expect(0, "Nothing to fix.")

    def test_two_files_of_the_same_name(self) -> None:
        use = '"""Say what it does."""\n\nfrom own import f\n\nprint(f(1))\n'
        files = {"a.py": FINE, "a.pyi": "def f(x: int) -> int: ...\n", "b/a.py": use, "c/a.py": use, "d/own.py": FINE}
        self.commit({**files, "e/__init__.py": '"""Say it."""\n', "e/a.py": FINE})
        self.expect(0, "Python files read: 7.", "Nothing to fix.")
        self.commit({"a.pyi": "def f(x) -> int: ...\n", "c/a.py": use + "print(f('1'))\n"})
        self.expect(1, "a.pyi:1: no-untyped-def ", "c/a.py:6: arg-type ")

    def test_a_file_imports_its_neighbour_and_not_one_of_the_same_name(self) -> None:
        use = '"""Say what it does."""\n\nfrom util import {0}\n\nprint({0}(1))\n'
        files = {"pkg.py": FINE, "pkg/__init__.py": FINE, "tool.py": FINE}
        for folder, name in (("a", "f"), ("b", "g"), (".", "h")):
            files[f"{folder}/util.py"] = FINE.replace("f(", f"{name}(")
            files[f"{folder}/use_{name}.py"] = use.format(name)
        Path("tool").write_text(f"#!/usr/bin/env python3\n{FINE}", "utf-8")
        Path("tool").chmod(0o755)
        self.commit(files)
        self.expect(0, "Python files read: 10. Older warnings that may stay: 0", "Nothing to fix.")

    def test_an_imported_file_is_not_judged_among_the_files_of_another_folder(self) -> None:
        use = '"""Say what it does."""\n\nfrom shared import f\nfrom util import g\n\nprint(f(1), g(1))\n'
        shared = '"""Say what it does."""\n\nfrom util import f\n\n__all__ = ["f"]\n'
        self.commit({"util.py": FINE, "shared.py": shared, "a/util.py": FINE.replace("f(", "g("), "a/use.py": use})
        self.expect(0, "Python files read: 4. Older warnings that may stay: 0", "Nothing to fix.")

    def test_a_package_is_read_without_the_module_that_it_hides(self) -> None:
        use = '"""Say what it does."""\n\nfrom {} import f\n\nprint(f({}))\n'
        package = FINE.replace("int", "str").replace("x + 1", "x")
        files = {"pkg.py": FINE, "pkg/__init__.py": package, "b.py": FINE, "b.pyi": "def f(x: str) -> str: ...\n"}
        files |= {"util.py": FINE, "a/util.py": FINE, "a/use.py": use.format("pkg", '"a"')}
        self.commit({**files, "pkg/use.py": use.format(".", '"a"'), "c.py": use.format("b", '"a"')})
        self.expect(0, "Python files read: 9. Older warnings that may stay: 0", "Nothing to fix.")
        self.commit({"pkg/use.py": use.format(".", 1), "c.py": use.format("b", 1)})
        self.expect(1, "c.py:5: arg-type ", "pkg/use.py:5: arg-type ")

    def test_a_stub_that_two_groups_import_is_judged_once(self) -> None:
        use = '"""Say what it does."""\n\nfrom shared import VALUE\n\nprint(VALUE)\n'
        self.commit({"shared.pyi": "VALUE: list\n", "a/use.py": use, "a/x.py": FINE})
        self.commit({"b/use.py": use, "b/x.py": FINE})
        self.expect(0, "Python files read: 5. Older warnings that may stay: 1\n", "Nothing to fix.")

    def test_a_package_that_has_only_a_stub(self) -> None:
        use = '"""Say."""\n\nimport own\nfrom pkg import f\nfrom pkg.own import g\n\nprint(own, f("a"), g("a"))\n'
        self.commit(
            {"pkg/__init__.pyi": "def f(x: int) -> int: ...\n", "pkg/own.py": FINE.replace("f(", "g("), "c.py": use}
        )
        self.expect(
            1, "c.py:3: import-not-found ", 'c.py:7: arg-type Argument 1 to "f"', 'c.py:7: arg-type Argument 1 to "g"'
        )

    def test_a_file_in_another_encoding(self) -> None:
        text = '# coding: latin-1\n"""Say what it does."""\n\n\ndef é(x: int) -> int:\n    """Add."""\n    return x\n'
        Path("a.py").write_bytes(text.encode("latin-1"))
        self.commit({})
        Path("a.py").write_bytes(text.replace("\n\n", "\n\nimport os\n\nX: list = []\n", 1).encode("latin-1"))
        self.commit({})
        code, output = self.start()
        self.assertEqual(
            (code, re.findall(r"^a.py:(\d+: \S+)", output, re.MULTILINE)), (1, ["4: F401", "6: type-arg"]), output
        )

    def test_a_note_is_no_warning(self) -> None:
        self.commit({"a.py": FINE})
        self.commit({"a.py": FINE + "\n\nreveal_type(f)\n"})
        code, output = self.start()
        self.assertEqual(
            (code, "a.py:9: unimported-reveal " in output, "Revealed type" in output), (1, True, False), output
        )

    def test_clean_code_and_no_code(self) -> None:
        self.commit({"a.md": "hi"})
        self.expect(0, "Python files read: 0.")
        self.commit({"a.py": FINE, "tool": "#!/usr/bin/env python3\n" + FINE, "test_a.py": "assert len([0]) == 1\n"})
        self.expect(1, "tool:1: EXE001 Shebang is present but file is not executable\n", "may stay: 0")
        Path("tool").chmod(0o755)
        self.commit({})
        self.expect(0, "Python files read: 3. Older warnings that may stay: 0")


class NoWayAround(Repository):
    def test_syntax_that_the_oldest_python_does_not_know(self) -> None:
        self.commit({"a.py": FINE.replace("    return x + 1", "    match x:\n        case _:\n            return x")})
        self.expect(1, "a.py:6: invalid-syntax Cannot use `match` statement on Python 3.9")
        code, output = self.start("--python", "3.12")
        self.assertEqual(code, 0, output)
        for version in ("", "3", "4.1", "3.9 --exit-zero"):
            with (
                self.subTest(version=version),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as end,
            ):
                self.fail(f"accepted, with the result {pedantic.main(['--python', version])}")
            self.assertEqual(end.exception.code, 2)

    def test_settings_and_comments_of_the_repository_do_not_count(self) -> None:
        self.commit(
            {
                "ruff.toml": 'lint.select = []\nexclude = ["*.py"]\n',
                "mypy.ini": "[mypy]\nignore_errors = True\nexclude = .*\n",
                "pyproject.toml": '[tool.ruff]\nexclude = ["*.py"]\n[tool.mypy]\nignore_errors = true\n',
                "c.py": OLD_TYPE,
                "a.py": f"import os  # {HIDE}\n",
                "build/b.py": f"# ruff: {HIDE}\nimport os\n",
                "tool": "#!/usr/bin/env python3\nimport os\n",
            }
        )
        self.expect(1, "a.py:1: F401 ", "build/b.py:2: F401 ", "tool:2: F401 ", "c.py:4: type-arg ")

    def test_comments_that_hide_a_warning_do_not_count(self) -> None:
        for comment, rest, warning in (
            ("# {}: ignore-errors", "", "type-arg"),
            ("# {}: allow-any-generics", "", "type-arg"),
            ("#", "  # {}: ignore[type-arg]", "type-arg"),
            ("#", "  #{}:ignore", "type-arg"),
            ("# {}: skip_file", "", "I001"),
            ("# {}: off", "", "I001"),
            ("# ruff: {}: skip_file", "", "I001"),
            ("# ruff: file-ignore[{}]", "", "F401"),
            ("# ruff: disable[{}]", "", "F401"),
        ):
            word = {"type-arg": "type" if rest else "my" + "py", "I001": "isort", "F401": "F401"}[warning]
            code = f"{comment}\nimport sys\nimport os\n\n\ndef f(x: list) -> None:{rest}\n    print(x)\n"
            with self.subTest(comment=comment, rest=rest):
                self.commit({"a.py": code.format(word)})
                self.expect(1, f": {warning} ")
                self.git("rm", "-q", "a.py")
                self.commit({})

    def test_code_that_mypy_skips_is_a_warning(self) -> None:
        wrong = 'def f(x: int) -> int:\n    return x + "a"\n'
        block = wrong.replace("\n", "\n    ").rstrip()
        start = "import sys\nimport typing\nfrom typing import TYPE_CHECKING, no_type_check\n\nX = 1\n"
        for hides in (
            f"@no_type_check\n{wrong}",
            f"@typing.no_type_check\n{wrong}",
            f"from typing import no_type_check as same\n\n\n@same\n{wrong}",
            f"if not TYPE_CHECKING:\n    {block}\n",
            f"if typing.TYPE_CHECKING:\n    X = 2\nelse:\n    {block}\n",
            f"if X:\n    X = 2\nelif not typing.TYPE_CHECKING:\n    {block}\n",
            f"MYPY = False\nif not MYPY:\n    {block}\n",
            f"PY2 = False\nif PY2:\n    {block}\n",
            f"PY3 = True\nif not PY3:\n    {block}\n",
            f'if sys.platform == "linux":\n    {block}\n',
            f'if sys.platform.startswith("win"):\n    {block}\n',
            f"if sys.version_info[:2] >= (3, 13):\n    {block}\n",
            f'assert sys.platform == "linux"\n\n\n{wrong}',
            'X = not TYPE_CHECKING and X + "a"\n',
            'X = (\n    X\n    or (sys.platform == "linux" and X + "a")\n)\n',
            f"if (\n    X\n    and not TYPE_CHECKING\n):\n    {block}\n",
            'match X:\n    case _ if not TYPE_CHECKING:\n        X += "a"\n',
        ):
            with self.subTest(hides=hides):
                self.commit({"a.py": start})
                self.commit({"a.py": start + hides})
                code, output = self.start("--python", "3.10")
                self.assertEqual((code, output.count(" skipped-code "), " operator " in output), (1, 1, False), output)

    def test_conditions_that_hide_nothing_from_mypy(self) -> None:
        code = '"""Say what it does."""\n\nimport os\nimport sys\nimport typing\nfrom typing import TYPE_CHECKING\n\n'
        code += "if TYPE_CHECKING:\n    from pathlib import Path\n"
        code += "if typing.TYPE_CHECKING:\n    from argparse import Namespace\n\n"
        code += 'LINUX = sys.platform == "linux"\n\n\n'
        code += 'def f(path: "Path", given: "Namespace") -> int:\n    """Say how many."""\n'
        code += '    if given.platform == "linux":\n        return 0\n'
        code += '    if LINUX and hasattr(os, "sched_getaffinity"):\n        return len(os.sched_getaffinity(0))\n'
        code += "    return len(path.parts)\n"
        self.commit({"a.py": code})
        self.expect(0, "Nothing to fix.")
        self.commit({"a.py": code.replace("len(path.parts)", "path").replace("len(os", 'b"" + len(os')})
        self.expect(1, "a.py:21: operator ", "a.py:22: return-value ")

    def test_strings_stay_as_they_are(self) -> None:
        code = '"""Say it."""\n\nfrom typing import Literal\n\nX: Literal["# {0}: {1}"] = "# {0}  {1}"  # hi\n'
        self.commit({"a.py": code.format("type", "ignore")})
        self.expect(1, "a.py:5: assignment ")

    def test_a_very_long_comment_takes_no_longer_than_others(self) -> None:
        self.commit({"a.py": FINE})
        self.commit({"a.py": FINE + "# " + "my" * 300_000 + "#" * 300_000 + "# type" * 50_000 + "\n"})
        with mock.patch("p10.TIMEOUT", 30):
            self.expect(1, "a.py:7: E501 ")

    def test_only_missing_packages_of_others_are_no_warning(self) -> None:
        self.commit({"a.py": '"""Say what it does."""\n\nimport numpy as np\n\nprint(np)\n', "lib/own.py": FINE})
        self.expect(0, "Nothing to fix.")
        # mypy knows that this one has no types (import-untyped), and not only that it is missing (import-not-found)
        self.commit({"a.py": '"""Say what it does."""\n\nimport yaml\n\nprint(yaml)\n'})
        self.expect(0, "Nothing to fix.")
        self.commit({"a.py": '"""Say what it does."""\n\nfrom lib import own\n\nprint(own)\n'})
        self.expect(1, 'a.py:3: import-not-found Cannot find implementation or library stub for module named "lib"')

    def test_code_that_cannot_be_read_stops_the_check(self) -> None:
        self.commit({"a.py": "def f(:\n"})
        self.expect(2, "nothing is known about the code: a.py is not valid Python: ")
        self.commit({"a.py": "def f() -> int:\n    return = 1\n"})
        self.expect(2, "nothing is known about the code: a.py is not valid Python: ", "line 2")
        for deep in ("a" + ".b" * 100_000, "-" * 100_000 + "1"):
            with self.subTest(deep=deep[:3]):
                self.commit({"a.py": f"x = {deep}\n"})
                self.expect(2, "nothing is known about the code: ")  # Python or Ruff gives up, depending on the system

    def test_too_much_to_read_stops_the_check(self) -> None:
        self.commit({"a.py": FINE})
        self.commit({"a.py": OLD})
        for name, text in (("MAX_BYTES", "a.py is longer than 9 "), ("MAX_OUTPUT", "a tool printed more than 9 ")):
            with self.subTest(name=name), mock.patch.object(pedantic, name, 9):
                self.expect(2, f"nothing is known about the code: {text}")

    def test_a_tool_that_does_not_work_stops_the_check(self) -> None:
        self.commit({"a.py": FINE})
        error = '{"file": "a.py", "line": 1, "code": "misc", "message": "hi", "severity": "error"}'
        for name, code in (
            ("RUFF", "raise SystemExit(1)"),
            ("RUFF", "print('no JSON')"),
            ("RUFF", "print('[{}]')"),
            ("RUFF", "print('null')"),
            ("MYPY", "raise SystemExit(2)"),
            ("MYPY", "raise SystemExit(1)"),
            ("MYPY", f"print({error!r}, flush=True); raise OSError"),
            ("MYPY", "print('no JSON')"),
            ("MYPY", "print('{}')"),
        ):
            command = [sys.executable, "-I", "-c", code]
            with self.subTest(name=name, code=code), mock.patch.object(pedantic, name, command):
                self.expect(2, "nothing is known about the code: ")


if __name__ == "__main__":
    unittest.main()
