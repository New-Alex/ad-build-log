# Configuration and review guide

## Review workspace

Open **Workspace** to see agent logs, the diff, review messages and panel checks side by side. Use four panes to compare two checked revisions. A finding links to its diff line. The panel groups recorded costs by role in `stats --by role`.

For local client settings and the list of MCP tools, see [Connect an agent](agents.md). The [review protocol](review-protocol.md) describes fingerprints, roles and messages.

## First card

Start the panel with a database path outside your Git repository:

```powershell
ad-build-log panel --db cards.sqlite
```

Choose **New project**, enter your Git folder and select **Find check command**. Review the arguments and confirm where to save the configuration. Add a card, describe its expected behavior and link a discovered test to each criterion. You can leave a criterion waiting for a test and link it later. The next step appears above the card. **Why can't I accept?** shows the same reasons as `ad-build-log --db cards.sqlite why T-12`.

You can also generate the configuration from the terminal with `ad-build-log init <repo>`. It recognizes unittest, pytest, Node's built-in runner, Vitest, Jest, Go and Rust. Install the project's own test tool first. The Jest and Vitest commands use the installed package through Node. On Windows, the Rust setup suggests the bundled LLD for an unconfigured MSVC project when that linker is present. A JSON brief still works if you start the panel with `--config`.

### Selecting JavaScript tests and comparing Git links

For Vitest, a test named `adds` inside two suites can be selected as `adds`, `outer > inner > adds`, `math.test.js::adds`, or `math.test.js::outer > inner > adds`. For Jest use the literal title or its reported full name, optionally prefixed by the file and `::` (for example `math.test.js::outer inner adds`). Node's built-in runner accepts the test title. Duplicate titles require disambiguation. A missing selector shows up to three suggestions. Suggestions never count as evidence.

Vitest assertion evidence needs a matching assertion type, message and source frame in the named test. Hook failures, custom errors and failures that cannot be attributed safely need manual review.

The base check recreates relative Git links inside the temporary tree. If link creation is denied, it writes the target text as Git does with symlinks disabled and lists the affected files in `base.links_as_text`. Absolute targets, escaping paths, cycles, protected link overlays and submodules block comparison. The working-tree fingerprint includes the link target.

Try a practice repo with `ad-build-log example <new folder> --lang python`, or use `node`, `go` or `rust`. It starts on the buggy `main` branch. Switch to `fix` to check the corrected version. The example creates a database beside the repository.

### Check what a test can catch

The sample cards run extra probes in a temporary copy. The evidence shows which reverted blocks and mutations the test caught and whether repeated runs agreed. Review a result if the test survives the rollbacks, misses the mutation threshold, changes across repeats, or introduces a skip or weaker assertion. An unfinished proof also requires review.

Enable the probes on a JSON brief with `"proof": {"revert": true, "mutations": true, "repeat": 3}`. You can set a `threshold` (default `0.5`) and `timeout` in seconds (default `120`) in the brief or configuration. Brief values override the configuration on a card with proof enabled. The mutation pass tries up to 20 changes per criterion. See [acceptance traps](../traps/README.md) for examples you can reproduce.

## What it does

- Criteria tied to tests or pull requests. A criterion points to a unittest or pytest test, to the whole suite, or to a GitHub PR that must be merged with green CI. Review shows the assertion and location when the test runner reports them.
- Fingerprint. Every check stores HEAD plus the sha256 of all tracked and new files. If anything changes after the check, the criterion turns stale, the card cannot close, and the reason names the files, for example `Files changed after the check: added notes.txt`.
- Test changes need a person. Files under `tests/` and Python files that define a criterion test are compared with the card base. A green run with a changed test goes to manual review, where you see the test diff and tick the criterion yourself.
- Process tree control for checks. The check command starts inside a Windows Job Object or a POSIX process group. A timeout signals that group and the panel records whether the stop was confirmed.
- Agent logs. The panel does not start agents. Save the agent's event log to a file and attach it to the card. The panel reads the events, the final message and the token usage, and marks a log without a final event as `incomplete`. What the agent writes has no effect on acceptance: only the check does.
- Proposals. Lines starting with `PROPOSAL:` in the agent's final message are saved on the card, so work outside the task becomes a suggestion for a new card.
- Handoff summary. A Markdown summary of the card (criteria, evidence, changed files, next step) for the next session.
- Cost of an accepted card. Token usage of every attached log of a card is added up, failed attempts included, and `stats` shows the average per accepted card, plus what cards that were never accepted added on top.

## Configuration

The config file is trusted: it decides which programs run. Every check `argv` starts with an absolute path to an `.exe` or with `{python}` (the Python that runs the panel). Arguments are passed without a shell. A JUnit check also substitutes the report path.

After the check command exits, the panel gives its process group a short time to empty. If a child is still running, the panel stops the group and records the result.

## Check with pytest

Install pytest in the Python environment that runs the check. Add an entry such as this under `checks` in the panel config.

```json
"progress-pytest": {
  "version": "1",
  "report": "junit",
  "argv": ["{python}", "-B", "-m", "pytest", "-p", "no:cacheprovider", "--junitxml={report}"],
  "cwd": ".",
  "timeout": 30
}
```

Use `"check": "progress-pytest"` in the card brief. The panel substitutes `{report}` with a fresh XML path next to the attempt logs, outside the repository. For unittest, omit the `report` field.

A criterion can name a test by file and function, by file, class and method, by dotted name, or by its short name when unique. On the sample repository these four names all refer to the same test.

- `tests/test_progress.py::test_zero_is_not_missing`
- `tests/test_progress.py::ProgressLabelTests::test_zero_is_not_missing`
- `tests.test_progress.ProgressLabelTests.test_zero_is_not_missing`
- `test_zero_is_not_missing`

Use `tests/progress_pytest_test.py::test_progress_label_cases` to check every parameter of the sample's pytest function. All parameters must pass. Review lists failed parameters and shows the assertion and its location when the report provides them. A skipped test, missing result, unreadable report or pytest exit code outside 0 and 1 leaves a named test criterion unconfirmed. A whole-suite criterion uses the exit code.

## Check a test on the base revision

A named test must pass in the working tree and fail on the card's base revision by default. Review shows both results. A test that also passes on the base cannot confirm the criterion. For pytest and unittest, a failure to collect or prepare the tests, or an import, attribute or syntax error during a test, requires manual review. Review, `why`, check history and the certificate show the runner's diagnostic. A classified assertion or an exception reached in application code can confirm the criterion. An exception in a test file, in `conftest.py` or in a helper under a `test`, `tests` or `testing` folder requires manual review, and so does a failure the panel cannot classify. A helper stored elsewhere counts as application code. For unittest, every exception in a chained traceback must qualify. If the failure blocks do not match the totals in the unittest footer, no base failure is classified. Tests run as ordinary code, so a test written to print a fake runner report and stop the process can still forge evidence. Read new and changed tests before you accept. Import, syntax, collection and fixture errors always require manual review. If the traceback ends in a dependency, the nearest repository frame decides where the failure occurred. If the base run cannot finish or report a usable result, the criterion needs manual review. A changed protected test can still require review even when it passes in the working tree and fails on the base.

An existing decision stays accepted on the same attempt and fingerprint when an upgrade changes the interpretation of its base evidence. The card records that the evidence would now require manual review. A new check uses the current rules.

The base run uses a temporary copy of the files from the base commit. It overlays the current test files, including protected files and the files that define criterion tests. Deleted test files are removed from the copy. Use paths relative to the configured working directory in the check command so both runs use the files from their own tree. A repeat check reuses the base result while the base revision, check configuration and overlaid files stay the same.

Set `"must_fail_on_base": false` for a named test that is meant to pass on both revisions, for example a regression test for existing behavior.

```json
{"id": "C2", "label": "Missing values still work", "test": "test_missing_value", "must_fail_on_base": false}
```

Review and the handoff summary record the opt-out. Whole-suite and pull-request criteria use their existing rules.

### Check for a new Python API

Give API presence its own criterion and link a test with one assertion such as
`assert hasattr(calc, "triple")` (pytest) or
`self.assertTrue(hasattr(calc, "triple"))` (unittest). If it fails at that assertion
on the base and passes on the current revision, the criterion's evidence shows
`API presence verified · calc.triple`. Use a separate criterion for the return value
or other behavior of the API.

## Compare the test list with the base

For cards with test or whole-suite criteria, the panel runs the check once against the base revision as it was committed and saves its list of test results. Use verbose output (`unittest -v`) or JUnit XML so the panel can identify individual tests. Review and the handoff summary show the base and current counts.

When a test that ran on the base no longer appears, Review lists it as missing. Renaming a test removes its old name. A new skip, xfail, or expected failure is listed as newly skipped. Pytest parameters are compared individually. Added tests and tests already skipped on the base leave the comparison clear.

Missing or newly skipped tests, or an unavailable list, call for the owner's manual review. A failed criterion stays failed. Pull-request criteria use their own checks. The cached base list is tied to the card, the base revision and the check configuration.

## Review recurring reasons

Open **Manual review reasons** in the panel or use `ad-build-log --db cards.sqlite stats --since 2026-12-01 --until 2026-12-07`. Both date bounds are inclusive UTC dates for completed checks. Leave them blank for all recorded checks. The period filters review reasons and leaves the usage totals for all time. If the same reason keeps appearing, adjust the brief or the tests. Checks from before this version are counted separately because no reasons were recorded for them.

## Attach an agent log

Run these commands in the card's repository from PowerShell 7 or later. Create the log folder before redirecting the output.

```powershell
New-Item -ItemType Directory -Force C:\ad-build-log-demo\logs
```

```powershell
codex exec --json "Fix T-12, see the criteria" > C:\ad-build-log-demo\logs\t12-1.jsonl
claude -p --output-format stream-json --verbose "Fix T-12, see the criteria" > C:\ad-build-log-demo\logs\t12-2.jsonl
```

Then use **Attach agent log** on the card, or the command line:

```powershell
ad-build-log --db C:\ad-build-log-demo\cards.sqlite attach-log T-12 C:\ad-build-log-demo\logs\t12-1.jsonl --protocol codex
```

Log statuses: `completed`, `failed`, `quota`, `auth`, `incomplete`. Unreadable lines are skipped and counted in the reason. Lines starting with `PROPOSAL:` in the final message become proposals on the card. Attach every attempt, failed ones too: they are part of what the card cost. After the agent's changes, run **Check**.

For a run in progress, start the command above in a terminal and keep writing its UTF-8 JSONL output to the same file. Choose **Follow log** in the attach dialog, or add `--follow` to the `attach-log` command. The card shows the latest tokens and the cost if prices are configured. History shows each turn. Claude Code's final usage replaces the provisional total.

**Stop following** or Ctrl+C saves the usage already received. After a panel restart, choose **Follow log** again with the same path. The default idle timeout is 600 seconds. Set `"idle_timeout": 600` at the top level of the panel config to change it. Following stops if the file is replaced or truncated, or if the saved start or trailing bytes change.

For live usage during a turn, the panel can read the local session JSONL. It matches the Codex thread ID or Claude Code session ID and checks the session's folder against the card. Codex session logs are under the sessions directory of the Codex home folder. Claude Code logs are under the projects directory of the Claude config folder. The defaults are ~/.codex and ~/.claude. Set CODEX_HOME or CLAUDE_CONFIG_DIR before starting the panel if you use another directory.

If you run the CLI that ships with the Codex desktop app, use the folder under `%LOCALAPPDATA%\OpenAI\Codex\bin` that contains `codex.exe`. After an app update the newest folder may not have it. This command finds the newest `codex.exe`:

```powershell
Get-ChildItem "$env:LOCALAPPDATA\OpenAI\Codex\bin\*\codex.exe" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
```

For an interactive session, choose **Codex session (rollout)** or **Claude Code session** in the attach dialog, or use one of these formats on the command line.

- `ad-build-log --db cards.sqlite attach-log T-12 rollout.jsonl --protocol codex-session --follow`
- `ad-build-log --db cards.sqlite attach-log T-12 session.jsonl --protocol claude-session --follow`

If you follow the rollout from a single `codex exec` run, the panel keeps following after the turn finishes in case another turn arrives. It finishes after `idle_timeout`. To finish sooner and keep the observed usage, choose **Stop following**.

Choose the session file for this card. Attaching a session includes its recorded history. Following an interactive session tracks later turns until you stop following or it goes idle. It keeps usage and turn boundaries from session files locally. A linked CLI output file still supplies the final total. History reports differences when the files disagree. When a provider leaves live usage blank or fills it with placeholder zeros, the card says the provider has yet to report live usage.

## Attach OpenRouter charges

Keep the generation receipts from OpenRouter's generation metadata endpoint as JSON, a JSON array, or JSONL. Each receipt needs the generation ID, model and total cost. Attach the matching Claude Code stream log first, then use **Attach OpenRouter receipts** on the History tab or run `ad-build-log --db cards.sqlite attach-receipts T-12 receipts.json`. The panel reads the file locally and matches the generation IDs already on the card. History shows the provider's reported amounts per model. The card shows a partial total when some runs have missing charges. Attaching a receipt again leaves the total unchanged. Cost estimates based on prices in the config remain separate.

## Read usage from other agents and APIs

Choose the matching format in the attach dialog, or pass it to `attach-log --protocol`. The panel reads local data. Agents and API calls still run in their own tools.

- `gemini-session` reads Gemini CLI session files from `~/.gemini/tmp/<project>/chats/`. It follows old JSON snapshots and newer append-only JSONL. The saved model label and reported tokens are shown independently of billing.
- `kimi-api` and `deepseek-api` read native request or response logs from Moonshot and DeepSeek, including Chat Completions, Responses and Messages usage records. After each request, append the final response or final usage event to UTF-8 JSONL. The panel also accepts recorded SSE for these two direct formats.
- `provider-api` reads a file of records with `provider`, optional `account`, and a native `response` object. The provider is the route that served the request, such as a gateway or the model vendor. Use the actual response model. For Gemini API responses without an ID, include `request_id` from your client. Optional `charge` has `amount` and a three-letter `currency` from the provider's billing record. OpenRouter generations can use the existing receipts importer.
- `cursor-usage` reads a Cursor team usage export for a single `conversationId` with model usage and billing fields when present. Filter the export to the card's conversation. Team totals and rows without a conversation ID cannot be assigned automatically.

Attach a JSON object, array, or JSONL file. Use **Follow log** for append-only JSONL or a Gemini CLI JSON snapshot. To keep credentials and conversation text out of the panel, record only the provider, request or conversation IDs, response model, token usage and any reported charge. Missing charges are shown as missing. Currencies are totaled separately.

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

PR checks only read GitHub. Optional [delivery after acceptance](certificates.md) can publish a comment and a check run. If the PR head or merge commit changes after the check, the criterion needs a new check. Before closing, the panel asks GitHub again. A green PR only makes **Accept and close** available: the card is still closed by your decision.

## Command line

For the CLI example, save the quick-start brief as `C:\ad-build-log-demo\brief.json` and add `"config": "./checks.json"`. Use a fresh database if you already created this card in the browser. The sequence switches the sample to `fix` before checking. Save a log as shown above before running the attach command.

```powershell
ad-build-log --db C:\ad-build-log-demo\cards.sqlite create C:\ad-build-log-demo\brief.json
git -C C:\ad-build-log-demo\repo switch fix
ad-build-log --db C:\ad-build-log-demo\cards.sqlite check T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite status T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite close T-12 --who "Owner" --basis "Reviewed the diff and tests"
ad-build-log --db C:\ad-build-log-demo\cards.sqlite summary T-12
ad-build-log --db C:\ad-build-log-demo\cards.sqlite attach-log T-12 C:\ad-build-log-demo\logs\t12-1.jsonl --protocol codex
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

## Review levels by risk

Set risk on a criterion or set the default and glob patterns for the whole card. You can set the same defaults at the top level of the panel config.

```json
{
  "risk": {"default": "normal", "high_paths": ["migrations/**"], "low_paths": ["docs/**", "*.md"]},
  "criteria": [{"id": "C1", "label": "Schema is reversible", "risk": "high"}]
}
```

A confirmed high-risk criterion still requires your mark. A changed high-risk file requires a mark for every criterion and appears on the card. When every criterion is low risk and confirmed and all changed files match a low path, choose **Accept by policy**. v0.2.1: policy acceptance requires a clean last run. The card records your decision and the rule it used. This is the promotion policy applied to the certificate shown on Review.

Run the first command from the demo folder after checking T-12 on `fix`. The sample marks `progress.py` as a high-risk path, so both criteria require a review mark. Use the second command on a separately created and checked T-19 card with low-risk criteria and changes limited to paths allowed by its brief, such as `README.md`.

```powershell
ad-build-log --db repo.cards.sqlite close T-12 --who "Owner" --basis "Reviewed progress.py" --manual C1 --manual C2
ad-build-log --db cards.sqlite close T-19 --who "Owner" --by-policy
```

## Card budget

Add either limit or both. The panel warns at 80% by default and records the first warning and first overrun in History.

```json
{"budget": {"usd": "2.00", "tokens": 500000, "warn_at": 0.8}}
```

The token limit uses input (including cached input) plus output. The dollar limit uses reported USD charges and estimates from configured USD prices where a charge is missing. Other currencies and tokens without a USD price are shown separately. The panel warns while you work. It does not stop the agent.

## Cost of verified results

Open **Cost of verified results** to choose inclusive UTC dates and a grouping. Download CSV in the panel or run the same report from the command line.

```powershell
ad-build-log --db cards.sqlite stats --since 2026-12-01 --until 2026-12-31 --by model --format csv
```

The observation column uses request dates. The acceptance column uses the owner's decision date and includes all runs on those cards, even failed runs. A card worked on by several models appears once in each model group it used. For that group, the sum of its matching runs and requests is divided by the number of accepted cards that used the group. Provider and executor groupings use the same rule. Per-card costs and observed spend keep each currency separate. The report counts requests with incomplete token or price data and shows spend on cards that still have no decision.
