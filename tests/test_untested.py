"""Compare made-up coverage reports with made-up lists, in a small repository."""

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import override

SOURCE = Path(__file__).resolve().parents[1] / "untested" / "untested.py"
SPEC = importlib.util.spec_from_file_location("untested", SOURCE)
if SPEC is None or SPEC.loader is None:
    raise ImportError(str(SOURCE))
untested = importlib.util.module_from_spec(SPEC)
sys.modules["untested"] = untested
SPEC.loader.exec_module(untested)


def git(*command: str) -> None:
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@example.invalid", *command], check=True, timeout=60)


def report(**files: str) -> str:
    """Return a report: for each file one sign for each line, + if it ran, - if not, and a dot if it holds no code."""
    return "".join(
        f"TN:\nSF:{name}.py\n"
        + "".join(f"DA:{line},{int(sign == '+') * 7}\n" for line, sign in enumerate(signs, 1) if sign != ".")
        + "LF:9\nend_of_record\n"
        for name, signs in files.items()
    )


class Untested(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(contextlib.chdir(self.enterContext(tempfile.TemporaryDirectory())))
        git("init", "-q")
        Path("tests").mkdir()
        Path("tests", "test_a.py").touch()
        self.commit({"a": "1\n2\n3\n4\n", "b": "1\n"}, "a.py: 2\n")

    def commit(self, files: dict[str, str], listed: str | None) -> None:
        for name, text in files.items():
            Path(f"{name}.py").write_text(text, "utf-8")
        if listed is not None:
            Path("untested.txt").write_text(listed, "utf-8")
        git("add", ".")
        git("commit", "-q", "--allow-empty", "-m", "x")

    def check(self, *texts: str, arguments: tuple[str, ...] = ()) -> tuple[int, str]:
        names = [f"{number}.info" for number, _ in enumerate(texts)]
        for name, text in zip(names, texts, strict=True):
            Path(name).write_text(text, "utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = untested.main(["--code=*.py", "--code=:!tests", *arguments, *names])
        return code, output.getvalue()

    def assert_wrong(self, line: str, *texts: str) -> None:
        code, output = self.check(*texts)
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines()[1:], ["Fix these:", line])

    def test_the_list_is_right(self) -> None:
        expected = "Files: 2. Lines of code: 4. No test runs 2 of them.\nNothing to fix.\n"
        self.assertEqual(self.check(report(a="+-.-", b="+")), (0, expected))

    def test_one_line_more(self) -> None:
        text = "a.py: untested lines: 3, allowed: 2; all of them: 2-4"
        self.assert_wrong(text, report(a="+---", b="+"))

    def test_it_names_the_new_lines_first(self) -> None:
        self.commit({"a": "1\n2\n3\nnew\n4\n"}, None)
        text = "a.py: untested lines: 3, allowed: 2; new ones: 4"
        self.assert_wrong(text, report(a="-+--+", b="+"))

    def test_one_line_less(self) -> None:
        text = "a.py: untested lines: 1. Write 1 instead of 2"
        self.assert_wrong(text, report(a="+++-", b="+"))

    def test_a_new_file_has_to_be_tested(self) -> None:
        self.commit({"c": "1\n"}, None)
        self.assert_wrong("c.py: untested lines: 1, allowed: 0; new ones: 1", report(a="+-+-", b="+", c="-"))
        text = "c.py: no test loads it. Test it, or write why not: any -- <reason>"
        self.assert_wrong(text, report(a="+-+-", b="+"))

    def test_any_number(self) -> None:
        self.commit({"c": "1\n"}, "a.py: 2\nc.py: any -- only needed for one trial\n")
        self.assertEqual(self.check(report(a="+-+-", b="+"))[0], 0)
        self.assertEqual(self.check(report(a="+-+-", b="+", c="-"))[0], 0)

    def test_a_range(self) -> None:
        self.commit({}, "a.py: 1-2 -- chance decides who waits\n")
        for signs, code in (("----", 1), ("+---", 1), ("++--", 0), ("+++-", 0), ("++++", 1)):
            self.assertEqual(self.check(report(a=signs, b="+"))[0], code, signs)

    def test_a_higher_number_needs_a_reason(self) -> None:
        self.commit({}, "a.py: 3\n")
        text = "a.py: 3 is more than the 2 before, so it needs a reason: a.py: 3 -- <reason>"
        self.assert_wrong(text, report(a="+---", b="+"))
        Path("untested.txt").write_text(f"a.py: 3 -- {'x' * (untested.MIN_REASON - 1)}\n", "utf-8")
        self.assert_wrong(text, report(a="+---", b="+"))
        Path("untested.txt").write_text(f"a.py: 3 -- {'x' * untested.MIN_REASON}\n", "utf-8")
        self.assertEqual(self.check(report(a="+---", b="+"))[0], 0)

    def test_a_new_entry_needs_a_reason(self) -> None:
        self.commit({}, "a.py: 2\nb.py: 1\n")
        text = "b.py: 1 is more than the 0 before, so it needs a reason: b.py: 1 -- <reason>"
        self.assert_wrong(text, report(a="+-+-", b="-"))

    def test_a_range_and_any_need_a_reason(self) -> None:
        self.commit({}, "a.py: 1-2\n")
        text = 'a.py: a range and "any" need a reason: a.py: 2 -- <reason>'
        self.assert_wrong(text, report(a="+-+-", b="+"))
        self.commit({}, "a.py: any\n")
        text = 'a.py: a range and "any" need a reason: a.py: any -- <reason>'
        self.assert_wrong(text, report(a="+-+-", b="+"))

    def test_a_number_after_any_is_no_rise(self) -> None:
        self.commit({}, "a.py: any -- nobody has looked yet\n")
        self.commit({}, "a.py: 2\n")
        self.assertEqual(self.check(report(a="+-+-", b="+"))[0], 0)

    def test_the_first_list_needs_no_reasons(self) -> None:
        git("rm", "-q", "untested.txt")
        self.commit({}, None)
        self.commit({}, "a.py: 1-2\n")
        self.assertEqual(self.check(report(a="+-+-", b="+"))[0], 0)

    def test_the_first_commit(self) -> None:
        git("checkout", "-q", "--orphan", "new")
        self.commit({}, None)
        self.assertEqual(self.check(report(a="+-+-", b="+"))[0], 0)
        self.assert_wrong("b.py: untested lines: 1, allowed: 0; all of them: 1", report(a="+-+-", b="-"))

    def test_another_commit_to_compare_with(self) -> None:
        self.commit({}, "a.py: 3\n")
        self.commit({}, None)
        self.assertEqual(self.check(report(a="+---", b="+"))[0], 0)
        self.assertEqual(self.check(report(a="+---", b="+"), arguments=("--base=HEAD~2",))[0], 1)

    def test_a_file_that_is_gone(self) -> None:
        git("rm", "-q", "a.py")
        self.commit({}, None)
        self.assert_wrong("a.py: it is in the list, but not in git", report(b="+"))

    def test_reports_add_up(self) -> None:
        here = Path.cwd().as_posix()
        other = report(a="-+--").replace("SF:", f"SF:{here}/") + report(elsewhere="-").replace("SF:", "SF:/usr/")
        self.assertEqual(self.check(report(a="+---", b="+"), other)[0], 0)

    def test_the_report_of_coverage_py(self) -> None:
        Path("0.json").write_text('{"files": {"a.py": {"executed_lines": [1, 3], "missing_lines": [2, 4]}}}', "utf-8")
        Path("1.info").write_text(report(b="+"), "utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(untested.main(["--code=*.py", "--code=:!tests", "0.json", "1.info"]), 0)
        self.assertIn("Lines of code: 5. No test runs 2 of them.", output.getvalue())

    def test_many_places(self) -> None:
        places = ", ".join(str(number) for number in range(1, 2 * untested.SHOWN, 2))
        text = f"b.py: untested lines: 40, allowed: 0; all of them: {places}, ..."
        self.assert_wrong(text, report(a="+-+-", b="-+" * 40))
        text = f"b.py: untested lines: {untested.SHOWN}, allowed: 0; all of them: {places}"
        self.assert_wrong(text, report(a="+-+-", b="-+" * untested.SHOWN))

    def test_it_has_to_know_the_code(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            untested.main(["a.info"])

    def test_what_proves_nothing(self) -> None:
        for name, texts, listed, arguments in (
            ("no report about these files", [report(elsewhere="+")], "a.py: 2\n", ()),
            ("an empty report", [""], "a.py: 2\n", ()),
            ("a broken report", ["SF:a.py\nDA:x,1\n"], "a.py: 2\n", ()),
            ("a broken list", [report(a="+-+-", b="+")], "a.py 2\n", ()),
            ("a file that is listed twice", [report(a="+-+-", b="+")], "a.py: 2\na.py: 3\n", ()),
            ("no such commit", [report(a="+-+-", b="+")], "a.py: 2\n", ("--base=nothing",)),
        ):
            with self.subTest(name):
                Path("untested.txt").write_text(listed, "utf-8")
                code, output = self.check(*texts, arguments=arguments)
                self.assertEqual((code, output[:23]), (2, "The check did not work:"), output)

    def test_remarks_and_empty_lines(self) -> None:
        Path("untested.txt").write_text("# why\n\na.py: 2\n", "utf-8")
        self.assertEqual(self.check(report(a="+-+-", b="+"))[0], 0)


if __name__ == "__main__":
    unittest.main()
