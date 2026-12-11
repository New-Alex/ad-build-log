# AD Build Log

A local acceptance panel for work done by coding agents on Windows. Each card holds a task and its acceptance criteria. You run the agent the way you already do (Codex CLI, Claude Code or a tool built on them). The panel reads the diff, runs your tests, reads the agent's log for token usage and keeps the history. The card closes only when the tests confirm every criterion or the owner signs off a manual review.

I built it because an agent's final message often says "done, all tests pass" while a test was quietly loosened or a file changed after the last run. The panel trusts the test output and the files on disk, and it records who accepted what and on which evidence.

Python 3.14 standard library and SQLite, no dependencies. The UI is a small page served on 127.0.0.1.

## What it does

- Criteria tied to tests or pull requests. A criterion points to one unittest test, to the whole suite, or to a GitHub PR that must be merged with green CI. A failed assertion shows the expected value, the actual value and the line.
- Fingerprint. Every check stores HEAD plus the sha256 of all tracked and new files. If anything changes after the check, the criterion turns stale, the card cannot close, and the reason names the files, for example `Files changed after the check: added notes.txt`.
- Test changes need a person. Files under `tests/` and Python files that define a criterion test are compared with the card base. A green run with a changed test goes to manual review, where you see the test diff and tick the criterion yourself.
- Process tree control for checks. The check command starts inside a Windows Job Object. A timeout ends the whole tree, child processes included, and the panel records whether the stop was confirmed.
- Agent logs. The panel does not start agents. Save the agent's event log to a file and attach it to the card. The panel reads the events, the final message and the token usage, and marks a log without a final event as `incomplete`. What the agent writes has no effect on acceptance: only the check does.
- Proposals. Lines starting with `PROPOSAL:` in the agent's final message are saved on the card, so work outside the task becomes a suggestion for a new card.
- Handoff summary. A Markdown summary of the card (criteria, evidence, changed files, next step) for the next session.
- Cost of an accepted card. Token usage of every attached log of a card is added up, failed attempts included, and `stats` shows the average per accepted card, plus what cards that were never accepted added on top.

## Install

Requires Windows 10 or 11, Python 3.14 and Git. The program has no dependencies outside the standard library.

With [pipx](https://pipx.pypa.io/):

```powershell
pipx install git+https://github.com/New-Alex/ad-build-log
```

Or with pip into a virtual environment of your choice:

```powershell
python -m pip install git+https://github.com/New-Alex/ad-build-log
```

Both give you the `ad-build-log` command. To run from a clone without installing, use `python -m ad_build_log` in the repository folder instead of `ad-build-log`.

## Quick start

Build the sample repository first:

```powershell
ad-build-log example C:\ad-build-log-demo\repo
```

Create `C:\ad-build-log-demo\checks.json`:

```json
{
  "checks": {
    "progress": {
      "version": "1",
      "argv": ["{python}", "-B", "-m", "unittest", "-v"],
      "cwd": ".",
      "timeout": 15
    }
  }
}
```

Start the panel:

```powershell
ad-build-log panel --db C:\ad-build-log-demo\cards.sqlite --config C:\ad-build-log-demo\checks.json
```

Open the printed address (`http://127.0.0.1:8765` by default), click **New card** and paste a brief:

```json
{
  "id": "T-12",
  "goal": "Tell zero progress apart from missing data",
  "repo": "./repo",
  "base": "main",
  "check": "progress",
  "criteria": [
    {"id": "C1", "label": "Shows 0%", "test": "test_zero_is_not_missing"},
    {"id": "C2", "label": "Whole suite passes"}
  ]
}
```

A relative `repo` path is resolved from the folder of the config file. Keep the database, logs and config outside the repository you check.

## Configuration

The config file is trusted: it decides which programs run. Every check `argv` starts with an absolute path to an `.exe` or with `{python}` (the Python that runs the panel). The other arguments are passed as is, with no shell.

After the check command exits, the panel gives its process group a short time to empty. If a child is still running, the panel stops the group and records the result.

## Attach an agent log

Run the agent in the card's repository yourself and save its output to a file:

```powershell
codex exec --json "Fix T-12, see the criteria" > C:\ad-build-log-demo\logs\t12-1.jsonl
claude -p --output-format stream-json --verbose "Fix T-12, see the criteria" > C:\ad-build-log-demo\logs\t12-2.jsonl
```

Then use **Attach agent log** on the card, or the command line:

```powershell
ad-build-log --db C:\ad-build-log-demo\cards.sqlite attach-log T-12 C:\ad-build-log-demo\logs\t12-1.jsonl --protocol codex
```

Log statuses: `completed`, `failed`, `quota`, `auth`, `incomplete`. Unreadable lines are skipped and counted in the reason. Lines starting with `PROPOSAL:` in the final message become proposals on the card. Attach every attempt, failed ones too: they are part of what the card cost. After the agent's changes, run **Check**.

## Link a pull request

A criterion can point to a GitHub pull request instead of a test:

```json
{"id": "C3", "label": "Merged with green CI", "pr": "owner/repo#42"}
```

A full URL such as `https://github.com/owner/repo/pull/42` works too. On **Check** the panel runs

```powershell
gh pr view 42 --repo owner/repo --json state,mergedAt,mergeCommit,headRefOid,statusCheckRollup,url
```

with your own [GitHub CLI](https://cli.github.com) and saves the raw answer next to the check logs. The criterion is confirmed only when the PR is merged and every CI check succeeded: `SUCCESS`, `NEUTRAL` or `SKIPPED` for check runs, `SUCCESS` for commit statuses. An open PR, a pending or failed check, or a PR with no checks at all leaves the criterion failed, and the Review tab names the reason and lists the checks. If `gh` is not installed or not signed in (`gh auth login`), the criterion fails with that message.

The panel only reads. It never creates, merges or reruns anything on GitHub. If the PR head or merge commit changes after the check, the criterion needs a new check. Before closing, the panel asks GitHub again. A green PR only makes **Accept and close** available: the card is still closed by your decision.

## Command line

The core also works without the browser. Here the brief needs one more field, `"config": "./checks.json"`, a path relative to the brief file (the panel fills it in from `--config`).

```powershell
ad-build-log --db C:\ad-build-log-demo\cards.sqlite create C:\ad-build-log-demo\brief.json
ad-build-log --db C:\ad-build-log-demo\cards.sqlite check T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite status T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite close T-12 --who "Owner" --basis "Reviewed the diff and tests"
ad-build-log --db C:\ad-build-log-demo\cards.sqlite summary T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite attach-log T-12 run.jsonl --protocol codex
ad-build-log --db C:\ad-build-log-demo\cards.sqlite stats
```

`ad-build-log --help` lists the commands. `check` exits with 0 when the command passed and no criterion failed, 1 when the check failed, 2 on timeout, changed inputs or a launch error. A run can pass with a changed test, so look at `status` before closing: such criteria are `protected`. Every card protects the test a criterion names, files under `tests/`, `conftest.py` and the pytest settings (`pytest.ini`, `pyproject.toml`, `setup.cfg`, `tox.ini`), because a fixture, a `-k` filter or a skip rule can turn a run green without touching a test. Add more paths with `protected` in the brief. `close --manual C1` records that you reviewed the changed test of C1. After an unconfirmed stop, make sure the processes are gone and run `resolve-stop <attempt> --who ... --basis ...`.

## Agent usage and cost

The card header, its History tab, `status` and the handoff summary show the tokens of all attached logs of the card: input, the cached part of the input, and output. Failed and quota attempts count too, because the work was paid for anyway. A log without usage is counted and named, never taken as zero.

The panel has no prices of its own. To see money, add prices per million tokens to your config, under the name the log was attached with (`codex` or `claude` by default, or the name given with `--executor`):

```json
"executors": {
  "codex": {"prices": {"input": 1.0, "cached_input": 0.1, "output": 5.0}}
}
```

These numbers are placeholders. Take real ones from your provider's price list. `cached_input` falls back to `input` when it is missing. If any log of a card has no prices, the card shows tokens and no total cost.

`ad-build-log --db cards.sqlite stats` adds up all cards in the database and gives two averages:

- `per_accepted_card`: all logs of the accepted cards (cards with an owner decision), failed attempts included, divided by their number;
- `per_accepted_card_with_not_accepted`: all logs of all cards divided by the same number, so open and dropped cards are paid for by the accepted ones.

`not_accepted_usage` and `not_accepted_share_percent` show what the cards that were never accepted cost on their own.

## Tests

From a clone:

```powershell
python -B -m unittest discover -s core -v
python -B -m unittest discover -s panel -v
```

The tests build the sample repository from `example/` in a temporary folder and never touch your files. Log tests in `core/test_agent_log.py` write small Codex and Claude Code logs: success, failures, quota, a cut-off last line and unreadable lines.

## Limits

- Windows only for process tree control.
- Test results are read from unittest output. pytest output is not parsed yet.
- One check at a time per working tree.
- The panel does not run agents or manage worktrees. Use the agent's own CLI or a tool built for that.
- A file changed and restored between two snapshots is not detected.
- Submodules and symbolic links are rejected.

## License

MIT, see [LICENSE](LICENSE).
