# Power of Ten check

Four GitHub actions that make a change hard to merge:

- **Power of Ten** stops changes that break rules 1 to 9 of Gerard J. Holzmann's "The Power of Ten: Rules for
  Developing Safety Critical Code". It reads the code and never runs it.
- **No new warnings** stops changes that add a warning to Python code (rule 10), and lets old warnings stay.
- **Untested lines** stops changes that add code which no test runs.
- **Planted faults** changes Python, Swift and Dart code in small ways, one at a time, and fails if the tests miss one.

The paper covers only C. For every other language the rules are an adaptation, not Holzmann's text. Passing this check
certifies nothing, and it is no security review.

## Power of Ten

```yaml
- uses: actions/checkout@<commit>
  with:
    persist-credentials: false
    fetch-depth: 2 # the commit before is needed to tell what is new
- uses: decsi93/power-of-ten-check/rules@<commit>
  with:
    new-only: tests/* # these files may keep the violations they already have
```

| Language | Files | Checker |
|---|---|---|
| Python | `.py`, `.pyi` | `rules/checkers/p10py.py` |
| Swift, Dart | `.swift`, `.dart` | `rules/checkers/p10sd.mjs` |
| Shell (`sh`, bash, ksh) | `.sh`, `.bash`, `.ksh`, `.command` | `rules/checkers/p10sh.mjs` |
| JavaScript | `.js`, `.mjs`, `.cjs`, and `script: \|` blocks in GitHub workflows | `rules/checkers/p10js.mjs` |
| Windows batch | `.bat`, `.cmd` | `rules/checkers/p10bat.py` |

It stops the change for:

- a violation of rules 1 to 9, or a comment that silences a warning (rule 10);
- a loop whose limit cannot be seen (rule 2: "not provable" means violated);
- a code file in any other language, zsh included, a file of an unknown kind, and a file that was only read in part.

Files that match `new-only` may keep the violations they had in the commit before, but may not get new ones. A line that
is edited counts as new, and a function that is too long may shrink but not grow. In these files, loops whose limit
cannot be seen are only counted.

It only reports: checks per function (rule 5), because a rule that demands them gets useless ones; conditional code in the
whole repository (rule 8); and everything that a person has to judge.

**Exceptions** go into `power-of-ten.txt`, each with a reason. One that is no longer needed has to be removed:

```
main.py: R2 loops over read(name) -- read() returns a list of at most 1,000 lines
ios/Header.h: file -- one #import, no code
```

**What it does not see:** shell commands in workflow files (actionlint and ShellCheck read those), in Xcode projects and in
services of systemd; code inside archives; types, and values that only exist at run time. In a file whose name ends in
`_test.dart`, `main` may be long, because it is the list of tests.

## No new warnings

```yaml
- uses: actions/checkout@<commit>
  with:
    persist-credentials: false
    fetch-depth: 2 # the commit before is needed to tell what is new
- uses: decsi93/power-of-ten-check/pedantic@<commit>
  with:
    python: '3.9' # the oldest Python that the code has to run on; this is the default, and the one of macOS
```

It asks Ruff with every rule and mypy at its strictest about every Python file in git, before and after the change. The
repository's own settings and comments for these tools don't count, and there are no exceptions: a warning is solved in
the code.

- A warning that was there before may stay, also when the code moves. A line that is edited counts as new.
- A function that is too long or too complex may shrink but not grow.
- Whatever makes mypy skip code is a warning itself: `no_type_check`, and a condition with `sys.platform`,
  `sys.version_info` or `TYPE_CHECKING`. Only `if TYPE_CHECKING:` without `else` may stay. Instead, use `hasattr`, or give
  the condition a name first (`LINUX = sys.platform == "linux"`): then mypy reads both sides.
- If the code cannot be read or a tool crashes, the check fails.

The few rules that are off stand in `pedantic/every-rule.toml` and `pedantic/strict.ini`, each with the reason. Most of
them contradict another rule. The other ones: new code may call an old function without types (`disallow_untyped_calls`),
nothing asks for `@override`, which needs Python 3.12, and a package from elsewhere is unknown to mypy, because the check
doesn't install it. That is also why a class may be based on one from such a package (`disallow_subclassing_any`), and a
function may have a decorator from one (`disallow_untyped_decorators`).

**What it does not see:** whether the code has the layout of Ruff's formatter, because that cannot be asked of new lines
only; and a mistake that is added to code that mypy already skipped before the change.

## Untested lines

```yaml
- uses: decsi93/power-of-ten-check/untested@<commit>
  with:
    code: '*.py :!tests' # the files in git that the tests should run
    reports: coverage.json # from `coverage json`, or any report in the format LCOV
```

`untested.txt` says for each file how many lines may go without a test. A file that is not in it has to be tested
completely, also if no test even loads it:

```
recorder.py: 93
Sources/Queue.swift: 44-51 -- two processes write at once, and chance decides who waits
tools/trial.py: any -- it was only needed for one trial
```

More lines than that stop the change, and the check names the new ones. Fewer lines stop it too: then the number has to
go down, so that it can't rise again. A number that is higher than in the commit before needs a reason after ` -- `, and
so do a range and `any`. That a line runs doesn't say that a test looks at what it does. That is for planted faults.

## Planted faults

```yaml
- uses: actions/checkout@<commit>
  with:
    persist-credentials: false
    fetch-depth: 2 # the commit before is needed to tell what is new
- uses: decsi93/power-of-ten-check/faults@<commit>
  with:
    report: coverage.json # from `coverage json --show-contexts`; then the right tests run first
```

It works on copies of the repository. In the lines that the change adds or edits, it plants one fault after the other and
runs the tests each time, which have to fail:

- another comparison: `!=` for `==`, `>=` for `<`, and for whole numbers `<=` for `<`;
- "and" for "or", plus for minus, times for divided by, true for false;
- a condition turned around; and a call, a result or an error left out.

Lines that no test runs get no faults if there is a report, because the check before names them. Code that only checks
what can't happen (`assert`) or writes to a log is left alone. Without a fault the tests have to pass in all copies at the
same time, or the check says so and fails. A fault that doesn't build isn't counted.

| Language | `tests` | `build` |
|---|---|---|
| Python | pytest with the folder `tests`, if nothing is given | |
| Swift | `swift test --skip-build` | `swift build --build-tests` |
| Dart | `flutter test` | `dart analyze --no-fatal-warnings lib` |

Each fault costs a run of the tests, so for Swift and Dart a computer of your own is the better place. A fault that no
test has to notice goes into `faults.txt`, with a reason:

```
temp.py: parts(): n < len(parts) -> n <= len(parts) -- an empty last part is left out later
```

**What it does not see:** tests that a change makes weaker without touching the code. `everywhere: true` plants faults in
all code.

## On your own computer

Python 3.12 or newer, and Node 18 or newer for all languages but Python and batch. The first two checks read the last
commit, and nothing that isn't committed yet. The others read the files as they are now.

```
python3 -m pip install --require-hashes -r pedantic/tools.txt
python3 rules/p10.py --base origin/main --new-only '*'
python3 pedantic/pedantic.py --base origin/main --python 3.12
python3 untested/untested.py --base origin/main --code '*.py' --code ':!tests' coverage.json
python3 faults/faults.py --changed --base origin/main
python3 -m pytest tests
```
