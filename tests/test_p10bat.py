"""Batch code that is easily misread, each with the rules it breaks."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rules" / "checkers"))
import p10bat

CASES = {
    'for %%F in ("%~dp0*.pdf") do (\necho %%F\n)\necho end': "",
    'for %%F in (*.pdf) do copy "%%F" "x"\necho end': "R7",
    'for %%F in (*.pdf) do copy "%%F" "x" || exit /b 1\necho end': "",
    'for /f "tokens=1" %%a in (list.txt) do echo %%a': "R2?",
    "for /l %%i in (1,1,5) do echo %%i": "",
    "for /l %%i in (1,0,5) do echo %%i": "R2",
    'if exist "a & b" (echo yes) else (echo no)': "",
    'if /i not "%A%"=="x y" copy "a" "b"\necho end': "R7",
    "if %A% equ 1 echo yes": "",
    'copy "a" "b"\nif errorlevel 1 exit /b 1\necho end': "",
    'copy "a & b" "c" && echo done\necho end': "",
    'copy "a" "b"': "",
    'cd "a"': "R7",
    'copy %1 "b"': "R9",
    'copy "%~1" "b"': "",
    'copy "%A%" "b"': "",
    "copy !A! b": "R9",
    'rd /s /q "%A%"': "R9",
    'rd /s /q "C:\\a"': "",
    "set A=1": "R6",
    "setlocal\nset A=1": "",
    "setlocal enabledelayedexpansion\necho a": "R8?",
    "setx A 1": "R6",
    "%A% go": "R8 R9",
    '"%A%\\b.exe" go': "R8",
    '"C:\\Program Files\\a.exe" go': "",
    'powershell -NoProfile -Command "Get-Date"': "R8",
    "powershell -NoProfile -File a.ps1": "",
    "ping -t host": "R2",
    "ping -n 1 host": "",
    "timeout /t -1": "R2",
    "timeout /t 5": "",
    "curl http://a": "R2",
    "curl --max-time 5 http://a": "",
    'start "" /wait a.exe': "R2?",
    ":a\ncall :a": "R1",
    ":a\ncall :b\n:b\necho hi": "",
    "goto :eof": "",
    "goto end\n:end": "R1",
    ":again\ngoto again": "R2",
    "call test.bat": "R1",
    'echo "%~f0"': "",
    "rem goto end\n:: goto end\n@rem goto end\necho end": "",
}


class Cases(unittest.TestCase):
    def test_each_case_breaks_these_rules(self) -> None:
        for code, expected in CASES.items():
            with self.subTest(code=code):
                found = p10bat.findings("test.bat", ["@echo off", *code.split("\n")])
                rules = {f"R{one.rule}{'?' if one.kind == 'REVIEW' else ''}" for one in found}
                self.assertEqual(" ".join(sorted(rules)), expected, found)


if __name__ == "__main__":
    unittest.main()
