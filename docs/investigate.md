# Investigate a change · 1.2 beta

## A local experiment with two customers

Use **Python 3.12 or newer and Git**. Check `python --version` and `git --version` first. On Windows, use [Python from python.org](https://www.python.org/downloads/windows/). The panel refuses checks in virtual environments created with Microsoft Store Python because a child process can survive a timeout.

Activate a fresh [virtual environment](platform.md) and run

```sh
pip install git+https://github.com/New-Alex/ad-build-log.git@v1.2.0b4
ad-build-log --version
```

Expect `1.2.0b4`. Keep this environment active for the rest of the guide. Back up the closed database and its logs before an upgrade. Opening it migrates the schema. Restore the backup to return to an earlier release.

In an empty directory, run

```sh
ad-build-log booking demo --walkthrough
ad-build-log panel --db demo.cards.sqlite
```

Open http://127.0.0.1:8765 and choose BOOK. No account, token, network service or model is needed. The example builds three revisions in a new local Git repository. No remote is configured. It leaves your projects alone.

1. A cancels a booking. The status test passes on the partial fix. B has no test. Can B reserve the same slot?
2. The added test tries to reserve the slot immediately, using the same calendar. It fails on the partial fix. Open the failed attempt in History. B got no booking.
3. The same test passes on the fixed revision. Repeating the earlier cancellation must preserve B's booking and leave another occupied slot alone. The changed test file still needs human review. Review it in Changes, record a reason and accept only if satisfied.

To take each step yourself instead, use another new folder. The first two checks intentionally exit 1. The first suite exits 0 but the second criterion lacks evidence. The second suite fails.

```sh
ad-build-log booking manual
ad-build-log --db manual.cards.sqlite check BOOK
ad-build-log --db manual.cards.sqlite why BOOK
ad-build-log booking manual --add-test
ad-build-log --db manual.cards.sqlite check BOOK
ad-build-log investigate --db manual.cards.sqlite BOOK snapshot --label Partial
git -C manual switch fixed
ad-build-log investigate --db manual.cards.sqlite BOOK replay --trusted --attempt 2
ad-build-log --db manual.cards.sqlite why BOOK
```

Replay returns 1 while a manual check remains. The process exit shown by the card can still be 0. A clean result does not accept the card. The sample keeps the second test as a local change across the branch switch.

## Your project

Use a trusted local checkout and the existing [setup guide](guide.md). Write one expected outcome per line in New card. Split the lines before opening the suggested tests. Keep an outcome pending if you cannot name a test for it. The panel cannot infer omissions in arbitrary prose.

Expand **Investigate** on a card. Saving a snapshot records the local diff from the card base, including untracked changes. This may contain private code. The saved diff is limited to 100 files and 600,000 bytes. Truncation is marked. A snapshot is a review record, not a backup or a patch to apply. Mark hunks as read and jump to the next unread one. Marks survive reloads in that tab and never change acceptance.

Optional turn capture runs while this panel is open and the card is selected. It records the observed working tree when the attached run or turn count changes. Polls can span several turns. Concurrent work may be included. No source attribution can be inferred from such an interval. For precise boundaries save named snapshots before and after a single change.

The timeline shows the card base, working fingerprints, per-test input hashes and outcomes. Repeat a numbered check only in a trusted repository. The panel runs the current configured suite under the normal check lock. A numbered repeat rejects changes to the command, protected files or recognised test inputs. Include project-specific fixtures, datasets and unusual test paths in the brief's protected list. A matching signature cannot prove identical installed libraries or external data. Pin those separately. If a test changes, start a new check and inspect its base evidence. Custom exception classes with unresolved ancestry go to manual review.

## Input formats

Use the import form or save a JSON object and run

```sh
ad-build-log investigate --db cards.sqlite TASK import --file review.json
ad-build-log investigate --db cards.sqlite TASK show
ad-build-log investigate --db cards.sqlite TASK detail --id 1
```

The browser accepts 256,000 bytes per request. The CLI accepts local JSON up to 2 MB. Imported text is advisory. No prompt is executed. For a chat answer, paste the claim, choose a source and link an existing test. A test link is a suggestion. Assign it to an outcome to make it required.

```json
{"source":"ChatGPT","findings":[{"rule":"booking","message":"Try the same slot with a second account","file":"calendar_app.py","line":13,"test":"test_rebook"}]}
```

Paste Ruff JSON directly or wrap it as `{"baseline":[...],"ruff":[...]}`. Run Ruff separately on both revisions using the same relative filenames and configuration. Exact file, line, code and message identify an existing finding. A moved line can look new. Without baseline the result stays uncompared.

For a recorded client investigation, import the complete event sequence with the same source and session each time. A later final event supersedes an incomplete record. Use anonymised labels or hashes of stable data. These are normalized examples, not native client transcripts.

```json
{"source":"Codex","session":"example-1","events":[{"kind":"diff","expected":"patch-A","displayed":"patch-B"}]}
```
```json
{"source":"Claude Code","session":"example-2","events":[{"kind":"process","actual":0,"reported":1,"environment":"one","reference_environment":"one"}]}
```
```json
{"source":"Gemini CLI","session":"example-3","events":[{"kind":"operation","operation":"read","arguments":"x","result":"ok","files":"tree1"},{"kind":"timeout"}]}
```
```json
{"source":"Grok Build","session":"example-4","events":[{"kind":"operation","operation":"read","arguments":"x","result":"ok","files":"tree1"},{"kind":"operation","operation":"read","arguments":"x","result":"ok","files":"tree1"},{"kind":"operation","operation":"read","arguments":"x","result":"ok","files":"tree1"},{"kind":"final"}]}
```

Set `"poll":true` on expected polling operations. Repeated work is a prompt to inspect, not proof of a model fault. Existing live log attachments can indicate missing final events or reported command errors. A discrepancy requires a separate observation. Do not assume the panel can inspect a provider's internal state.

## GitHub

```sh
ad-build-log investigate --db cards.sqlite TASK github --url https://github.com/openai/codex/issues/40830
ad-build-log investigate --db cards.sqlite TASK github --url https://github.com/openai/codex/pull/1
```

Use a configured GitHub CLI. This command only reads. A linked PR can be opened separately. Reimport to refresh. A saved entry remains available offline. The panel checks both revision IDs again at the end of a PR read. Newer imports supersede earlier observations. A different local HEAD is labelled. No merge, patch application, checkout, comment or test execution follows from an import. Required PR criteria keep their existing merge and CI rules. A missing check, inaccessible repository or truncated diff does not establish success.

The latest 100 observations appear in the overview. The original details remain accessible by ID. Review the full data locally before sharing a handoff or certificate. **Preview feedback** produces a separate minimal template with version, OS and step. It sends nothing. Please report the first step where you stopped, or “finished”. Keep code, paths and credentials out of feedback.

Stop the server with Ctrl+C. Remove only the disposable example directory, its sibling .cards.sqlite database, .cards.sqlite.logs and .checks.json file after you have finished. Remove the package with `python -m pip uninstall ad-build-log` or discard the isolated environment.
