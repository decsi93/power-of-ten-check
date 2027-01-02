"""Plant faults in a small program with good and with weak tests, and in pieces of Swift and Dart."""

import contextlib
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import override
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / "faults" / "faults.py"
SPEC = importlib.util.spec_from_file_location("faults", SOURCE)
if SPEC is None or SPEC.loader is None:
    raise ImportError(str(SOURCE))
faults = importlib.util.module_from_spec(SPEC)
sys.modules["faults"] = faults
SPEC.loader.exec_module(faults)

PROGRAM = '''"""A small program."""


def fee(age: int, *, member: bool = False) -> int | None:
    """Return the fee."""
    if age < 0:
        raise ValueError
    return 0 if member or age < 18 else 10
'''
WEAK = """import program


def test_fee():
    assert program.fee(40) == 10
"""
GOOD = """import pytest
import program


def test_fee():
    assert [program.fee(age) for age in (0, 17, 18, 40)] == [0, 0, 10, 10]
    assert program.fee(40, member=True) == 0
    with pytest.raises(ValueError):
        program.fee(-1)
"""
SWIFT = """import Foundation
@available(iOS 17, *)
struct Queue {
  func add(_ n: Int, log: Bool = true) throws -> Int {
    guard n < 3, !log else { return -1 }
    assert(n > 7)
    print(n + 1)
    if ready { save(n); try store.save(n) }
    if !ready { total += n }
    if speed >= 1.5 && items.count > 2 { throw Bad.full }
    return items.first! * n
  }
}
"""
DART = """import 'dart:async';
class Page {
  Future<int> load(int n) async {
    if (mounted) { await save(n); }
    unawaited(reportError(n));
    debugPrint('a == b');
    if (n == 0 || name!.length > 2) throw StateError('x');
    return n ~/ 2;
  }
  int get size => n - 1;
}
int twice(int n) => n * 2;
"""


def git(*command: str) -> None:
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@example.invalid", *command], check=True, timeout=60)


class Faults(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(contextlib.chdir(self.enterContext(tempfile.TemporaryDirectory())))
        Path("tests").mkdir()
        Path("conftest.py").touch()
        Path("program.py").write_text(PROGRAM, "utf-8")

    def run_it(self, *arguments: str) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = faults.main(["--workers=4", *arguments])
        return code, output.getvalue()

    def plant(self, tests: str, *arguments: str) -> tuple[int, str]:
        Path("tests", "test_program.py").write_text(tests, "utf-8")
        code, output = self.run_it(*arguments, "program.py")
        self.assertEqual(Path("program.py").read_text("utf-8"), PROGRAM)
        return code, output

    def names(self, code: str, suffix: str = ".py") -> list[str]:
        """Return the faults for some code, and make sure that each one changes the code in the right place."""
        path = f"code{suffix}"
        Path(path).write_text(code, "utf-8")
        found = faults.faults_in([path])
        for fault in found:
            whole = code.encode()
            self.assertEqual(whole[: fault.start].count(b"\n") + 1, fault.line)
            if suffix == ".py":
                compile(whole[: fault.start] + fault.text.encode() + whole[fault.end :], path, "exec")
        return [fault.name.removeprefix(f"{path}: ") for fault in found]

    def test_good_tests_notice_every_fault(self) -> None:
        expected = "Faults planted: 6 of 6. Noticed: 6. Missed: 0, of which excused: 0. Did not build: 0.\n"
        self.assertEqual(self.plant(GOOD), (0, expected))

    def test_weak_tests_do_not(self) -> None:
        code, output = self.plant(WEAK)
        self.assertEqual(code, 1, output)
        first, second, *missed = output.splitlines()
        self.assertEqual(first, "Faults planted: 6 of 6. Noticed: 2. Missed: 4, of which excused: 0. Did not build: 0.")
        self.assertEqual(second, "No test notices these:")
        self.assertEqual(
            missed,
            [
                "program.py:6: fee(): age < 0 -> age <= 0",
                "program.py:7: fee(): raise ValueError -> pass",
                "program.py:8: fee(): member or age < 18 -> member and age < 18",
                "program.py:8: fee(): age < 18 -> age <= 18",
            ],
        )

    def test_it_finds_every_file_but_the_tests(self) -> None:
        for name in (
            "new.py",
            "test_new.py",
            "Tests/A.swift",
            "CoreTests/B.swift",
            "Sources/C.swift",
            "lib/d.dart",
            "e.js",
        ):
            Path("folder", name).parent.mkdir(parents=True, exist_ok=True)
            Path("folder", name).write_text("", "utf-8")
        Path("test").mkdir()
        Path("test", "f_test.dart").touch()
        Path("tests", "test_program.py").write_text(GOOD, "utf-8")
        git("init", "-q")
        git("add", ".")
        found = ["folder/Sources/C.swift", "folder/lib/d.dart", "folder/new.py", "program.py"]
        self.assertEqual(faults.program_files(), found)
        self.assertEqual(self.run_it()[0], 0)

    def test_only_changed_lines(self) -> None:
        git("init", "-q")
        git("add", ".")
        git("commit", "-q", "-m", "x")
        Path("program.py").write_text(PROGRAM.replace("raise ValueError", "raise TypeError"), "utf-8")
        Path("tests", "test_program.py").write_text(WEAK, "utf-8")
        code, output = self.run_it("--changed", "--base=HEAD")
        self.assertEqual((code, output.splitlines()[0][:23]), (1, "Faults planted: 1 of 1."), output)
        self.assertEqual(output.splitlines()[2:], ["program.py:7: fee(): raise TypeError -> pass"])
        git("commit", "-q", "-a", "-m", "y")
        self.assertEqual(self.run_it("--changed")[1], output)
        git("commit", "-q", "--allow-empty", "-m", "z")
        code, output = self.run_it("--changed")
        self.assertEqual((code, output[:23]), (0, "Faults planted: 0 of 0."), output)
        self.assertEqual(self.run_it("--changed", "--base=nothing")[0], 2)

    def test_lines_without_a_test_are_left_out(self) -> None:
        Path("report.info").write_text("SF:program.py\nDA:4,1\nDA:6,1\nDA:7,0\nend_of_record\n", "utf-8")
        code, output = self.plant(WEAK, "--report=report.info")
        self.assertEqual((code, output.splitlines()[0][:23]), (1, "Faults planted: 2 of 2."), output)
        self.assertEqual(output.splitlines()[2:], ["program.py:6: fee(): age < 0 -> age <= 0"])
        Path("report.info").write_text("SF:other.py\nDA:4,1\n", "utf-8")
        self.assertEqual(self.plant(WEAK, "--report=report.info")[1][:23], "Faults planted: 0 of 0.")

    def test_the_right_tests_run_first(self) -> None:
        contexts = {"6": ["", "test_program.test_fee"], "8": ["tests.test_program.Group.test_a", "gone.test_b"]}
        file = {"executed_lines": [4, 6, 8], "missing_lines": [7], "contexts": contexts}
        Path("report.json").write_text(json.dumps({"files": {"program.py": file}}), "utf-8")
        Path("tests", "test_program.py").write_text(GOOD, "utf-8")
        report = faults.read_report(Path("report.json"), "tests")
        self.assertEqual(report.ran, {"program.py": {4: True, 6: True, 8: True, 7: False}})
        names = {6: ["tests/test_program.py::test_fee"], 8: ["tests/test_program.py::Group::test_a"]}
        self.assertEqual(report.tests, {"program.py": names})
        # The name for line 8 is wrong, so pytest can't find it, and all tests have to tell.
        self.assertEqual(self.plant(GOOD, "--report=report.json")[0], 0)
        code, output = self.plant(WEAK, "--report=report.json")
        self.assertEqual((code, len(output.splitlines())), (1, 2 + 3), output)

    def test_the_first_tests_are_enough(self) -> None:
        log = Path("log").resolve()
        script = Path("run.py").resolve()
        script.write_text(
            f"import sys\nopen({str(log)!r}, 'a').write(sys.argv[1] + ' ')\nsys.exit('first' in sys.argv[1])\n", "utf-8"
        )
        fault = faults.python_faults("program.py")[0]
        commands = faults.Commands([], [sys.executable, str(script), "all"], 60, {fault: ["first"]})
        self.assertEqual(faults.outcome(fault, Path.cwd(), commands), "noticed")
        self.assertEqual(faults.outcome(fault, Path.cwd(), commands._replace(first={fault: ["other"]})), "missed")
        self.assertEqual(log.read_text("utf-8"), "first other all ")

    def test_no_code_is_no_success(self) -> None:
        Path("program.py").write_text("", "utf-8")
        self.assertEqual(self.run_it("program.py")[0], 2)

    def test_the_parts_are_the_whole(self) -> None:
        missed = set()
        for part in ("1/2", "2/2"):
            missed |= {line for line in self.plant(WEAK, "--shard", part)[1].splitlines() if line.startswith("program")}
        whole = {line for line in self.plant(WEAK)[1].splitlines() if line.startswith("program")}
        self.assertEqual(missed, whole)

    def test_of_too_many_some_are_left_out_evenly(self) -> None:
        with mock.patch.object(faults, "outcomes", return_value=["noticed"] * 3) as planted:
            self.assertEqual(self.plant(WEAK, "--most=3")[1][:23], "Faults planted: 3 of 6.")
        every = faults.python_faults("program.py")
        self.assertEqual(planted.call_args.args[0], [every[0], every[2], every[4]])

    def test_excuses_need_a_reason_and_a_fault(self) -> None:
        missed = [line for line in self.plant(WEAK)[1].splitlines() if line.startswith("program")]
        names = [f"program.py: {line.split(': ', 1)[1]}" for line in missed]
        excuses = Path("faults.txt")
        excuses.write_text("# why\n\n" + "".join(f"{name} -- nobody uses this part\n" for name in names), "utf-8")
        code, output = self.plant(WEAK)
        self.assertEqual((code, "Missed: 4, of which excused: 4." in output), (0, True), output)
        code, output = self.plant(GOOD)
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines()[1:], ["These excuses are not needed:", *sorted(names)])
        for reason, number in (("x" * (faults.MIN_REASON - 1), 2), ("x" * faults.MIN_REASON, 1)):
            excuses.write_text(f"{names[0]} -- {reason}\n", "utf-8")
            self.assertEqual(self.plant(WEAK)[0], number)

    def test_an_excuse_for_code_that_is_gone(self) -> None:
        Path("faults.txt").write_text("program.py: a < b -> a <= b -- this was never looked at\n", "utf-8")
        code, output = self.plant(GOOD)
        self.assertEqual((code, output.splitlines()[2:]), (1, ["program.py: a < b -> a <= b"]))
        Path("faults.txt").write_text("other.py: a < b -> a <= b -- this is in another file\n", "utf-8")
        self.assertEqual(self.plant(GOOD)[0], 0)

    def test_tests_that_fail_prove_nothing(self) -> None:
        code, output = self.plant("def test_it():\n    assert False\n")
        self.assertEqual((code, "without any fault" in output), (2, True), output)
        code, output = self.plant(GOOD, f"--build={shlex.quote(sys.executable)} -c 1/0")
        self.assertEqual((code, "without any fault" in output), (2, True), output)

    def test_a_folder_in_a_repository(self) -> None:
        git("init", "-q")
        Path("inner", "tests").mkdir(parents=True)
        Path("inner", "program.py").write_text(PROGRAM, "utf-8")
        Path("inner", "tests", "test_program.py").write_text(f"{GOOD}    assert open('../program.py')\n", "utf-8")
        Path("link").symlink_to("nowhere")
        with contextlib.chdir("inner"):
            code, output = self.run_it("program.py", f"--tests={shlex.quote(sys.executable)} -m pytest -x -q tests")
        self.assertEqual(code, 0, output)

    def test_the_time_limit_follows_from_the_tests(self) -> None:
        folder, seconds = faults.prepare(Path("copy"), [], [sys.executable, "-c", "import time; time.sleep(0.3)"])
        self.assertEqual(folder, Path("copy"))
        self.assertGreaterEqual(seconds, 0.3)
        self.assertLess(seconds, faults.PATIENCE)
        with (
            mock.patch.object(faults, "prepare", return_value=(Path(), 2.0)),
            mock.patch.object(faults, "outcome", return_value="noticed") as planted,
        ):
            self.assertEqual(self.plant(WEAK)[0], 0)
        self.assertEqual(planted.call_args.args[2].limit, 2 * faults.SLACK + 10)

    def test_one_copy_for_each_processor(self) -> None:
        self.assertEqual(faults.options([]).workers, os.cpu_count())

    def test_a_fault_that_does_not_build_is_not_counted(self) -> None:
        build = [sys.executable, "-c", "import program; 1 / (program.fee(-1) is None)"]
        Path("program.py").write_text(PROGRAM.replace("raise ValueError", "return None"), "utf-8")
        fault = faults.python_faults("program.py")[0]
        commands = faults.Commands(build, [sys.executable, "-c", ""], 60, {})
        self.assertEqual(faults.outcome(fault, Path.cwd(), commands), "missed")
        other = fault._replace(text="age == 0")
        self.assertEqual(faults.outcome(other, Path.cwd(), commands), "broken")

    def test_what_hangs_is_stopped_with_all_that_it_started(self) -> None:
        late = Path("late").resolve()
        inner = f"import time; time.sleep(2); open({str(late)!r}, 'w')"
        command = [sys.executable, "-c", f"import subprocess, sys; subprocess.run([sys.executable, '-c', {inner!r}])"]
        self.assertIsNone(faults.ends(command, Path(), 0.5))
        time.sleep(2.5)
        self.assertFalse(late.exists())

    def test_each_kind_of_fault(self) -> None:
        for code, expected in (
            ("a == b", ["a == b -> a != b"]),
            ("a < b", ["a < b -> a >= b"]),
            ("a <= 5", ["a <= 5 -> a < 5"]),
            ("0 < a <= len(b)", ["0 < a <= len(b) -> 0 <= a <= len(b)", "0 < a <= len(b) -> 0 < a < len(b)"]),
            ("a > 0.5", ["a > 0.5 -> a <= 0.5"]),
            (
                "a < b < c < d",
                [f"a < b < c < d -> {new}" for new in ("a >= b < c < d", "a < b >= c < d", "a < b < c >= d")],
            ),
            ("a >= 2 * b", ["a >= 2 * b -> a < 2 * b", "2 * b -> 2 // b"]),
            ("x = a and b or c", ["a and b or c -> (a and b) and c", "a and b -> a or b"]),
            ("x += 1", ["x += 1 -> x -= 1"]),
            ("x = not a", ["not a -> a"]),
            ("x = a if b else c", ["b -> not b"]),
            ("if a.b: x = 1", ["a.b -> not a.b"]),
            ("f(a, check=True)", ["f(a, check=True) -> pass", "check=True -> check=False"]),
            ("def f() -> None:\n    return 5", ["f(): return 5 -> return None"]),
            ("class A:\n    def f(self): return b", ["A.f(): return b -> return None"]),
        ):
            with self.subTest(code):
                self.assertEqual(sorted(self.names(code)), sorted(expected))

    def test_what_needs_no_test(self) -> None:
        for code in (
            "X: int | None = 1",
            'if __name__ == "__main__":\n    print(1 + 1)',
            "assert a < b",
            "log.info(a + b)",
            "tlog.event(a == b)",
            "print(a + b, flush=True)",
            "def f(x: 'a < b' = None) -> bool:\n    return None",
            "def f(): return ''",
            "x = a % b",
            "while a: b = a",
            "class A[T: (int, bool)]: pass",
        ):
            with self.subTest(code):
                self.assertEqual(self.names(code), [])

    def test_the_rest_of_the_text_stays(self) -> None:
        code = "é = 'ű'; x = a == b  # why\n"
        self.assertEqual(self.names(code), ["a == b -> a != b"])
        fault = faults.faults_in(["code.py"])[0]
        whole = code.encode()
        changed = (whole[: fault.start] + fault.text.encode() + whole[fault.end :]).decode()
        self.assertEqual(changed, "é = 'ű'; x = (a != b)  # why\n")

    def test_a_long_line_is_cut(self) -> None:
        name = self.names(f"x = {' + '.join('a' * 200)}")[0]
        self.assertEqual(len(name), 2 * (faults.SHOWN + 3) + 4)
        whole = f"{'a' * (faults.SHOWN - 5)} == b"
        self.assertEqual(self.names(whole), [f"{whole} -> {whole.replace('==', '!=')}"])

    def test_swift(self) -> None:
        head = "func add(_ n: Int, log: Bool = true) throws -> Int {"
        self.assertEqual(
            self.names(SWIFT, ".swift"),
            [
                f"Queue.add(): {head} -> {head.replace('true', 'false')}",
                "Queue.add(): n < 3 -> n <= 3",
                "Queue.add(): !log -> log",
                "Queue.add(): ready -> !(ready)",
                "Queue.add(): save(n) -> nothing",
                "Queue.add(): try store.save(n) -> nothing",
                "Queue.add(): !ready -> ready",
                "Queue.add(): total += n -> total -= n",
                "Queue.add(): speed >= 1.5 && items.count > 2 -> speed < 1.5 && items.count > 2",
                "Queue.add(): 1.5 && items.count > 2 -> 1.5 || items.count > 2",
                "Queue.add(): items.count > 2 -> items.count >= 2",
                "Queue.add(): items.first! * n -> items.first! / n",
            ],
        )

    def test_dart(self) -> None:
        self.assertEqual(
            self.names(DART, ".dart"),
            [
                "Page.load(): mounted -> !(mounted)",
                "Page.load(): await save(n); -> ;",
                "Page.load(): n == 0 -> n != 0",
                "Page.load(): n == 0 || name!.length > 2 -> n == 0 && name!.length > 2",
                "Page.load(): name!.length > 2 -> name!.length >= 2",
                "Page.load(): n ~/ 2 -> n * 2",
                "Page.size(): n - 1 -> n + 1",
                "twice(): n * 2 -> n / 2",
            ],
        )

    def test_code_that_cannot_be_read(self) -> None:
        Path("program.py").write_text("def", "utf-8")
        self.assertEqual(self.run_it("program.py")[0], 2)
        with mock.patch.object(faults, "PLANT", [sys.executable, "-c", "1/0"]):
            Path("a.swift").touch()
            code, output = self.run_it("a.swift")
        self.assertEqual((code, "plant.mjs failed" in output), (2, True), output)


if __name__ == "__main__":
    unittest.main()
