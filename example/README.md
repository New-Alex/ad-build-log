# Sample repository

A small project with one known bug, used to run the panel end to end. The data is made up.

## Task
The card progress label mixes up "0% done" and "no value".

- **C1.** `progress_label(0.0)` returns `0%`. Checked by `test_zero_is_not_missing`.
- **C2.** The other tests keep passing. Checked by the whole suite.

## Check command
From the repository root:

```
python -m unittest -v
```

On `main`: 5 tests, 1 failure (`test_zero_is_not_missing`: `'no data' != '0%'`).
On `fix`: 5 tests, all pass.

Run `python -m pytest -q` from the repository root to include the two parameters in `tests/progress_pytest_test.py`. The `zero` parameter fails on `main` and passes on `fix`. Unittest discovers the original five tests.


## Finding for a proposal
`done_fraction(5, 4)` returns `1.25`, so `progress_label` prints `125%`. That is outside the task. The executor records it as a proposal for a new card instead of fixing it quietly.

## Building the repository
`make_example.py` turns these files into a Git repository with two branches, `main` (the bug) and `fix` (the one-line fix):

```
python make_example.py <target folder>
```
