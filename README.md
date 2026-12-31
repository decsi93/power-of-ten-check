# Power of Ten check

Two GitHub actions that make a change hard to merge:

- **Power of Ten** stops changes that break rules 1 to 9 of Gerard J. Holzmann's "The Power of Ten: Rules for
  Developing Safety Critical Code". It reads the code and never runs it.
- **Planted faults** changes Python code in small ways, one at a time, and fails if the tests miss one.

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

## Planted faults

```yaml
- uses: decsi93/power-of-ten-check/faults@<commit>
```

It takes every Python file in git but the tests, and runs the tests in `tests` with pytest, once for each fault: another comparison, a number one higher, a call or an
argument left out, and so on. Faults that no test has to notice go into `faults.txt`, each with a reason:

```
main.py: CHUNK = 65536 -> CHUNK = 65537 -- the size of the pieces doesn't change the text
```

## On your own computer

Python 3.12 or newer, and Node 18 or newer for all languages but Python and batch:

```
python3 rules/p10.py --base origin/main --new-only '*'
python3 faults/faults.py
python3 -m pytest tests
```
