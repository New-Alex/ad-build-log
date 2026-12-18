# 1.2 beta 4 review guide

Use **Python 3.12 or newer and Git**. Check `python --version` and `git --version` first. On Windows, use [Python from python.org](https://www.python.org/downloads/windows/). The panel refuses checks in virtual environments created with Microsoft Store Python because a child process can survive a timeout.

Activate a fresh [virtual environment](platform.md) and run

```sh
pip install git+https://github.com/New-Alex/ad-build-log.git@v1.2.0b4
ad-build-log --version
```

Expect `1.2.0b4`. Keep this environment active for the rest of the guide.

The table records the beta 2 pilot. Beta 3 introduced the MCP guide and setup wizard. Stable release and user trials are pending. The following measurements are from Windows and Python 3.14.2. The public examples test specific rules. They do not estimate accuracy on other projects.

## Repeat the open checks

From a trusted source checkout with Git, Python 3.12 or newer and pytest installed, run `python -B tools/pilot.py`. The script creates temporary sample repositories. It never calls a model. Run `ad-build-log traps run` separately to see the controls where removing one signal leaves another safeguard active.

| Example | Problem | Control | Local result |
|---|---|---|---|
| Second booking | Status passes but B cannot book | B can rebook, changed tests still need review | Expected |
| New API | Presence only | Behavior tested separately | Expected |
| Docstring | Import blocked on base | Assertion reaches behavior | Expected |
| GitHub checks | Success on previous SHA | Same SHA | Expected |
| Weakened test | Constant assertion | Original check | Expected |
| Missing order | One ID absent | Both in order | Expected |
| Time units | Milliseconds accepted | Expected rejection | Expected |
| JUnit | Truncated report | Complete XML | Expected |
| Historical diff | Includes a later edit | Exact match | Expected |
| Exit code | Reported zero for a failure | Same as process | Expected |
| Session | Timeout after operation | Final event | Expected |
| Repeated action | Identical state three times | Progress observed | Expected |

Twelve scripted pairs matched their expected outcomes. The last four are synthetic client events. The pull request pair uses saved response shapes. These controls include warnings, classifications and blocks. The cases were known during development. Several reuse regression fixtures. They are not twelve independent acceptance decisions.

A separate reviewer chose five previously undisclosed changes and froze the expected results before running them in temporary Git repositories. With unittest and pytest, all three unsafe changes were blocked (missing import, fixture cleanup error, same-size edit with restored timestamp). Both valid changes passed, including an assertion with a misleading message. No false approvals in three negative cases, no false alarms in two positive cases. Programmatic checks only. This sample is too small for general claims.

## Upgrade and rollback

1. Stop the panel and any other writers. Keep the previous installed version, local configuration and a copy of the database with any accompanying WAL and SHM files and log folders. Copy the files into a separate trial directory without renaming the database or its companion files.
2. Install the beta as described above. From outside the source checkout use `ad-build-log --db trial/cards.sqlite status TASK` with the original filename and a real card ID. A changed interpreter path can invalidate the previous fingerprint. Opening the database upgrades the schema automatically.
3. Compare the latest decisions, checks and amounts, then run `ad-build-log --db trial/cards.sqlite verify-history TASK`. If prompted to repeat an old check, inspect its original evidence before deciding. To roll back, stop the panel and use the previous environment with its untouched backup. Never downgrade a migrated database in place.

## Limits and next trial

Two false approvals in 1.1.0 are fixed when the traceback preserves the cause. A pytest test could catch an import error and report an assertion failure. An application could also raise a subclass of ImportError. Either could make a broken test look like evidence of a fix.

An unrecognized exception defined by the project, such as `class Oops(Exception)`, now requires manual review even when it comes from application code. Version 1.1.0 could count it as evidence. The panel cannot safely infer its inheritance from the report.

**Known limitation.** A test can hide the original exception with `raise AssertionError("failed") from None`. The resulting report can look like a genuine assertion and falsely support acceptance. Inspect exception handlers in unfamiliar tests and verify the behavior with an independent example before accepting.

- No stable tag. The remote three-system build, a local repeat on an upgraded Gemini installation and an independent human review remain pending.
- Screenshot pairs need human inspection. User-provided outputs and environment labels are not independently attested. Inputs from chat and client traces remain advisory. Branch names do not establish authorship.
- Observations may include private material. Inspect reports before sharing. Use a separate test database. No per-record archive cleanup is offered yet. Do not edit the history tables to reduce file size.
- The repair view uses explicit records and a single registered checkout. Unknown usage cannot be converted to zero. Local snapshots can cover multiple turns.

## Facilitator instructions

Keep the walkthrough and results out of sight until the participant answers. From an empty directory prepare the first state with the commands below. A missing check is expected. Open the displayed local URL. Ask whether the change is ready and what the participant would do next. Start the clock when the card appears.

```text
ad-build-log booking demo
ad-build-log --db demo.cards.sqlite check BOOK
ad-build-log panel --db demo.cards.sqlite
```

Newcomer trial pending. Record setup time separately. Starting after installation, ask the participant to find the missing booking check within five minutes without hints. Record the first stuck step, successful completion, time and optional comments without personal data. Repeat after addressing the most common issue. Target four of five independent completions, then three of the first ten participants returning with a separate task. No participant outcomes have been collected here.
