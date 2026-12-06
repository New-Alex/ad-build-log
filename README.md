# AD Build Log

A local task panel for Windows. Each card holds a task and its acceptance criteria. From the card you can start a coding agent (Codex CLI) in a separate Git worktree, watch its events, read the diff and run the tests. The card closes only when the tests confirm every criterion or the owner signs off a manual review.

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

To run an agent from a card, add an `executors` section:

```json
{
  "executors": {
    "codex": {
      "argv": ["C:/path/to/codex.exe", "exec", "--json", "--sandbox", "workspace-write", "-C", "{workdir}", "-"],
      "version_args": ["--version"],
      "timeout": 600
    }
  }
}
```

`{workdir}` becomes the card worktree. The brief and the rules go to the agent on standard input. On Windows point to the native `codex.exe`, not the npm wrapper.

Run statuses: `running`, `completed`, `failed`, `quota`, `auth`, `incomplete`, `timeout`, `stopped`, `stop_unconfirmed`, `launch_error`, `internal_error`, `interrupted`.

## Command line

The core also works without the browser. Here the brief needs one more field, `"config": "./checks.json"`, a path relative to the brief file (the panel fills it in from `--config`).

```powershell
ad-build-log --db C:\ad-build-log-demo\cards.sqlite create C:\ad-build-log-demo\brief.json
ad-build-log --db C:\ad-build-log-demo\cards.sqlite check T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite status T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite close T-12 --who "Owner" --basis "Reviewed the diff and tests"
ad-build-log --db C:\ad-build-log-demo\cards.sqlite summary T-12
```

`ad-build-log --help` lists the commands. `check` exits with 0 when the command passed and no criterion failed, 1 when the check failed, 2 on timeout, changed inputs or a launch error. A run can pass with a changed test, so look at `status` before closing: such criteria are `protected`. `close --manual C1` records that you reviewed the changed test of C1. After an unconfirmed stop, make sure the processes are gone and run `resolve-stop <attempt> --who ... --basis ...`.

## Tests

From a clone:

```powershell
python -B -m unittest discover -s core -v
python -B -m unittest discover -s panel -v
```

The tests build the sample repository from `example/` in a temporary folder and never touch your files. Agent runs are tested with `core/fake_codex.py`, a stand-in that prints the same JSONL events as the real CLI in several modes: fix, weaken, turn_failed, quota, no_final, nonzero, messy, hang, grandchild.

## Limits

- Windows only for process tree control.
- One run or check at a time per working tree.
- Worktrees stay next to the database; cleanup is manual for now.
- A file changed and restored between two snapshots is not detected.
- Submodules and symbolic links are rejected.

## License

MIT, see [LICENSE](LICENSE).
