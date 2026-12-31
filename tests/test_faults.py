"""Plant faults in a small program with good and with weak tests."""

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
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


class Faults(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(contextlib.chdir(self.enterContext(tempfile.TemporaryDirectory())))
        Path("tests").mkdir()
        Path("conftest.py").touch()
        Path("program.py").write_text(PROGRAM, "utf-8")

    def plant(self, tests: str, *arguments: str) -> tuple[int, str]:
        Path("tests", "test_program.py").write_text(tests, "utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = faults.main([*arguments, "program.py"])
        self.assertEqual(Path("program.py").read_text("utf-8"), PROGRAM)
        return code, output.getvalue()

    def test_good_tests_notice_every_fault(self) -> None:
        code, output = self.plant(GOOD)
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"^Faults planted: 1\d\. Noticed: 1\d\. Excused: 0\n")

    def test_weak_tests_do_not(self) -> None:
        code, output = self.plant(WEAK)
        self.assertEqual(code, 1, output)
        self.assertIn("program.py:7: fee(): raise ValueError -> pass", output)
        self.assertIn("program.py:8: fee(): age < 18 -> age <= 18", output)

    def test_it_finds_every_file_but_the_tests(self) -> None:
        Path("folder").mkdir()
        Path("folder", "new.py").write_text("X = 1\n", "utf-8")
        Path("tests", "test_program.py").write_text(GOOD, "utf-8")
        for command in (["init", "-q"], ["add", "."]):
            subprocess.run(["git", *command], check=True, timeout=60)
        self.assertEqual(faults.program_files(), ["folder/new.py", "program.py"])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(faults.main([]), 1)
        self.assertIn("folder/new.py:1: X = 1 -> X = 2", output.getvalue())
        self.assertNotIn("program.py", output.getvalue())

    def test_no_code_is_no_success(self) -> None:
        Path("program.py").write_text("", "utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(faults.main(["program.py"]), 2)

    def test_the_parts_are_the_whole(self) -> None:
        missed = set()
        for part in ("1/2", "2/2"):
            missed |= {line for line in self.plant(WEAK, "--shard", part)[1].splitlines() if line.startswith("program")}
        whole = {line for line in self.plant(WEAK)[1].splitlines() if line.startswith("program")}
        self.assertEqual(missed, whole)

    def test_excuses_need_a_reason_and_a_fault(self) -> None:
        missed = [line for line in self.plant(WEAK)[1].splitlines() if line.startswith("program")]
        names = [f"program.py: {line.split(': ', 1)[1]}" for line in missed]
        excuses = Path("faults.txt")
        excuses.write_text("# why\n\n" + "".join(f"{name} -- nobody uses this part\n" for name in names), "utf-8")
        self.assertEqual(self.plant(WEAK)[0], 0)
        code, output = self.plant(GOOD)
        self.assertEqual(code, 1, output)
        self.assertIn("These excuses are not needed:", output)
        excuses.write_text(f"{names[0]} -- no\n", "utf-8")
        self.assertRaisesRegex(SystemExit, "not an excuse with a reason", self.plant, WEAK)

    def test_tests_that_fail_prove_nothing(self) -> None:
        code, output = self.plant("def test_it():\n    assert False\n")
        self.assertEqual((code, "prove nothing" in output), (2, True), output)

    def test_a_fault_that_hangs_is_noticed(self) -> None:
        with mock.patch.object(faults, "TIMEOUT", 0.01):
            self.assertFalse(faults.passes(Path()))

    def test_annotations_and_texts_are_left_alone(self) -> None:
        Path("program.py").write_text('X: int | None = 1\nif __name__ == "__main__":\n    print(X)\n', "utf-8")
        found = faults.faults_in("program.py")
        self.assertEqual(len(found), 5, found)
        self.assertTrue(all("X: int | None = " in fault.code and "<=" not in fault.code for fault in found), found)


if __name__ == "__main__":
    unittest.main()
