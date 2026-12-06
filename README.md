# AD Build Log

A local task panel for Windows. Each card holds a task and its acceptance criteria. From the card you can start an executor (Codex CLI or Claude Code) in a separate Git worktree, watch its events, read the diff and run the tests. The card closes only when the tests confirm every criterion or the owner signs off a manual review.

I built it because an agent's final message often says "done, all tests pass" while a test was quietly loosened or a file changed after the last run. The panel trusts the test output and the files on disk, and it records who accepted what and on which evidence.

Python 3.14 standard library and SQLite, no dependencies. The UI is a small page served on 127.0.0.1.

## What it does

- Criteria tied to tests. A criterion points to one unittest test or to the whole suite. A failed assertion shows the expected value, the actual value and the line.
- Fingerprint. Every check stores HEAD plus the sha256 of all tracked and new files. If anything changes after the check, the criterion turns stale, the card cannot close, and the reason names the files, for example `Files changed after the check: added notes.txt`.
- Test changes need a person. Files under `tests/` and Python files that define a criterion test are compared with the card base. A green run with a changed test goes to manual review, where you see the test diff and tick the criterion yourself.
- Process tree control. Checks and agent runs start inside a Windows Job Object. A timeout or the Stop button ends the whole tree, child processes included, and the panel records whether the stop was confirmed.
- Agent runs. The first run creates a worktree on branch `adbl/card-<hash>` so the original clone stays untouched. The panel reads the JSONL event stream line by line and decides the outcome from the protocol (`turn.completed`, `turn.failed`, exit code, a cut-off last line). What the agent writes in its message has no effect on the outcome. After a completed turn the panel runs the check by itself.
- Proposals. Lines starting with `PROPOSAL:` in the agent's final message are saved on the card, so work outside the task becomes a suggestion for a new card.
- Handoff summary. A Markdown summary of the card (criteria, evidence, changed files, next step) for the next session.
- Cost of an accepted card. Token usage of every run of a card is added up, failed and stopped runs included, and `stats` shows the average per accepted card, plus what cards that were never accepted added on top.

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

The config file is trusted: it decides which programs run. Every `argv` starts with an absolute path to an `.exe` or with `{python}` (the Python that runs the panel). The other arguments are passed as is, with no shell.

Add the executors you want to use to the `executors` section:

```json
{
  "executors": {
    "codex": {
      "argv": ["C:/path/to/codex.exe", "exec", "--json", "--sandbox", "workspace-write", "-C", "{workdir}", "-"],
      "version_args": ["--version"],
      "timeout": 600
    },
    "claude": {
      "argv": ["C:/path/to/claude.exe", "-p", "--output-format", "stream-json", "--verbose",
               "--permission-mode", "acceptEdits", "--allowedTools", "Bash(python -B -m unittest -v)"],
      "version_args": ["--version"],
      "timeout": 600
    }
  }
}
```

`{workdir}` expands to the card's worktree path when it appears in an argument. Both executors start in the card worktree and read the brief from standard input. Use the native Windows executable for each. The Run executor dialog lists the configured names. A name other than `claude` uses the Codex protocol by default. Set `"protocol": "claude"` on a Claude Code entry with another name.

In unattended runs, Claude Code needs permission to edit files. The sample also allows the agent to run the exact unittest command shown. The panel runs its own check after a successful result.

Claude Code must send a valid successful `result` and exit with code 0 before the panel checks the work. The input token count includes reported cache reads and writes for the main session. Proposals come from the final result text.

After a command exits, the panel gives its process group a short time to empty. If a child is still running, the panel stops the group and records the result.

Run statuses: `running`, `completed`, `failed`, `quota`, `auth`, `incomplete`, `timeout`, `stopped`, `stop_unconfirmed`, `launch_error`, `internal_error`, `interrupted`, `lingering`.

## Command line

The core also works without the browser. Here the brief needs one more field, `"config": "./checks.json"`, a path relative to the brief file (the panel fills it in from `--config`).

```powershell
ad-build-log --db C:\ad-build-log-demo\cards.sqlite create C:\ad-build-log-demo\brief.json
ad-build-log --db C:\ad-build-log-demo\cards.sqlite check T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite status T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite close T-12 --who "Owner" --basis "Reviewed the diff and tests"
ad-build-log --db C:\ad-build-log-demo\cards.sqlite summary T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite cleanup T-12
```

`ad-build-log --help` lists the commands. `check` exits with 0 when the command passed and no criterion failed, 1 when the check failed, 2 on timeout, changed inputs or a launch error. A run can pass with a changed test, so look at `status` before closing: such criteria are `protected`. `close --manual C1` records that you reviewed the changed test of C1. After an unconfirmed stop, make sure the processes are gone and run `resolve-stop <attempt> --who ... --basis ...`.

## Agent usage and cost

The card header, its History tab, `status` and the handoff summary show the tokens of all runs of the card: input, the cached part of the input, and output. Failed, stopped and quota runs count too, because the work was paid for anyway. A run that reported no usage is counted and named, never taken as zero.

The panel has no prices of its own. To see money, add prices per million tokens to an executor in your config:

```json
"codex": {
  "argv": ["..."],
  "prices": {"input": 1.0, "cached_input": 0.1, "output": 5.0}
}
```

These numbers are placeholders. Take real ones from your provider's price list. `cached_input` falls back to `input` when it is missing. If any run of a card comes from an executor without prices, the card shows tokens and no total cost.

`ad-build-log --db cards.sqlite stats` adds up all cards in the database and gives two averages:

- `per_accepted_card`: all runs of the accepted cards (cards with an owner decision), failed attempts included, divided by their number;
- `per_accepted_card_with_not_accepted`: all runs of all cards divided by the same number, so open and dropped cards are paid for by the accepted ones.

`not_accepted_usage` and `not_accepted_share_percent` show what the cards that were never accepted cost on their own.

## Remove a card worktree

Use **Clean up worktree** on the card or run `ad-build-log --db … cleanup T-12` with the same database and card ID. Commit any changes you want to keep, then check and accept that commit. Cleanup needs a closed card and a clean worktree. It refuses to run while a check or executor is active or a stop needs review. It also refuses to remove uncommitted, untracked or ignored files.

Cleanup removes the worktree and its branch. The accepted commit remains reachable at the ref shown in the handoff summary. The card keeps its history, logs and diff.

## Tests

From a clone:

```powershell
python -B -m unittest discover -s core -v
python -B -m unittest discover -s panel -v
```

The tests build the sample repository from `example/` in a temporary folder and never touch your files. Executor tests use local JSONL fixtures in `core/fake_codex.py` and `core/fake_claude.py`. They cover success, failures, incomplete streams and process cleanup.

## Limits

- Windows only for process tree control.
- One run or check at a time per working tree.
- A file changed and restored between two snapshots is not detected.
- Submodules and symbolic links are rejected.

## License

MIT, see [LICENSE](LICENSE).
