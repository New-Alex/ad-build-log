# AD Build Log

A passing test can miss the bug. AD Build Log checks a change against the goal you wrote, shows whether the same test failed on the old code and records which revision you accepted. If the files change, the card asks for another check.

![One minute walkthrough of a local acceptance decision](https://raw.githubusercontent.com/New-Alex/ad-build-log/v1.0.0/docs/walkthrough.gif)

## Install the beta

Use **Python 3.12 or newer and Git**. Check `python --version` and `git --version` first. On Windows, use [Python from python.org](https://www.python.org/downloads/windows/). The panel refuses checks in virtual environments created with Microsoft Store Python because a child process can survive a timeout.

Activate a fresh [virtual environment](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/platform.md) and run

```sh
python -m pip install ad-build-log==1.2.0b5
ad-build-log --version
```

Expect `1.2.0b5`. Keep this environment active for the rest of the guide.

Got stuck? [Tell us where you stopped](https://github.com/New-Alex/ad-build-log/issues/new?template=where-did-you-stop.yml). Leave out personal paths, credentials and source code.

## Connect your first agent

Choose **Connect agent** in the header. Select Claude Code, Codex, Gemini CLI or Cursor and a role. Copy the local settings and check the connection. [Follow the illustrated first run](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/agents.md#first-run).

## Review changes in 1.2 beta 4

- [Compare responses, screenshots and timings](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/pairs.md) and export a local HTML draft.
- [Repeat a client issue](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/client-cases.md) using recorded events before and after an update.
- [Track returns, discarded hypotheses and repair costs](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/repairs.md) across cards.
- [Review pilot results, limitations and upgrade instructions](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/pilot.md).

These tools describe evidence. They never accept a card or send a report.

## Try the booking investigation · 1.2 beta

A customer cancels a booking. The status test passes. Can a second customer reserve the same slot?

From an empty folder, run

```sh
ad-build-log booking demo --walkthrough
ad-build-log panel --db demo.cards.sqlite
```

Open the printed URL and choose BOOK. The default addresses are http://127.0.0.1:8765 and http://localhost:8765. If the port is unavailable, add `--port 0` and open the new URL. Compare the three attempts in Investigate. The second customer's test fails on the partial fix and passes on the corrected version. Review the added test before accepting.

[Investigation guide](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/investigate.md) covers setup, local snapshots, repeat checks, chat claims, GitHub, Ruff, feedback and removal. The local demo needs no account or paid service. Back up your database before upgrading.

## Try the zero bug

Stop the previous server with Ctrl+C. With the same installation, run the following in a fresh demo directory. See [installation and platform limits](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/platform.md).

```sh
ad-build-log --version
ad-build-log example repo
ad-build-log --db repo.cards.sqlite check T-12
```

Keep the same environment active for the CLI and the browser server. Changing the Python executable changes the check fingerprint and requires another check.

The first check should exit with code 1. The label for zero is missing. Compare it with the fix.

```sh
git -C repo switch fix
ad-build-log --db repo.cards.sqlite check T-12
ad-build-log --db repo.cards.sqlite why T-12
ad-build-log panel --db repo.cards.sqlite
```

Open http://127.0.0.1:8765 and review the changed line under Changes. Check C1 against the failing base. C2 preserves a behavior that already worked. The demo flags the changed file as high risk. Mark both criteria after reviewing them, give your reason and accept. Stop the server with Ctrl+C when finished.

## Keep a receipt

Use **Certificate** to download a standalone HTML file. For a file you can compare with the current database, export JSON. Use a new output filename each time.

```sh
ad-build-log --db repo.cards.sqlite verify-history T-12
ad-build-log --db repo.cards.sqlite certificate T-12 --format json --output card.json
ad-build-log certificate --verify card.json --db repo.cards.sqlite
```

Markdown and HTML are available with the same format option. Review files before sharing. They can include review text, evidence, the owner’s name and costs. [History verification and optional GitHub delivery](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/certificates.md) explain how to check a certificate and limit what leaves the machine.

## Who is working on the card?

* **One developer or agent.** Set up a trusted checkout with New project. Link each criterion to a test. Use History to see the last result and spending. [Configuration guide](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/guide.md).
* **Two agents.** Connect an executor and a reviewer over [MCP](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/agents.md). Compare the diff and independent verdict side by side. [Review protocol](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/review-protocol.md).
* **External orchestrator.** The optional mco adapter reads selected local events after confirmation. The panel never starts the orchestrator. [Routes and permissions](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/docs/orchestrators.md).

The criteria and evidence form a certificate. The rules about what still needs a human decision are the promotion policy.

## Changes in acceptance

Accept by policy requires a clean latest run with exit code 0 and no failed tests. An exceeded budget or an incomplete agent log also blocks this action. The owner can still review the card and accept it manually.

## What the checks catch

These are deliberately adverse fixtures. They measure those cases only. They do not estimate the success rate on production projects.

| Signal | Fixtures |
| --- | --- |
| The test stopped protecting the behavior | Weakened, deleted, skipped, hard-coded value, insensitive, always true |
| Evidence no longer applies | Different branch, later edit, old PR checks, changed configuration, stale review, ignored input read by the check |
| Test run incomplete or inconsistent | Partial suite, flaky result, failed neighbor, order dependence |
| Owner attention | Cost over budget, interrupted session, agreement without a check, high-risk change |

Run the suite with `ad-build-log traps run`. See the [reproducible comparison](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/traps/METHOD.md) for controls and raw results. The two comparison baselines, Claim only and Claim + suite, use synthetic agent reports. Their counts come from these fixtures. In the 20 scenarios, Build Log blocked acceptance by policy in all 20, with zero false approvals.

## Limits

Two false approvals in 1.1.0 are fixed when the traceback preserves the cause. A pytest test could catch an import error and report an assertion failure. An application could also raise a subclass of ImportError. Either could make a broken test look like evidence of a fix.

An unrecognized exception defined by the project, such as `class Oops(Exception)`, now requires manual review even when it comes from application code. Version 1.1.0 could count it as evidence. The panel cannot safely infer its inheritance from the report.

**Known limitation.** A test can hide the original exception with `raise AssertionError("failed") from None`. The resulting report can look like a genuine assertion and falsely support acceptance. Inspect exception handlers in unfamiliar tests and verify the behavior with an independent example before accepting.

* Run checks only in repositories you trust. A separate process group does not sandbox code. A POSIX descendant that creates its own session can escape the group.
* The panel binds to IPv4 loopback. One working tree can run one check at a time. Independent checkouts can run concurrently.
* MCP has no action to accept a card. An agent with shell access under your user account can use the CLI or call the local panel HTTP API. History records the supplied `who` field. `verify-history` checks for inconsistent database edits. Someone who controls the database can recompute the chain, so use an independently stored certificate to compare against it.
* Budget figures depend on reported usage and configured prices. The panel does not stop an agent.
* Windows was exercised locally. Linux and macOS require confirmation by the CI matrix before release.

## Local session locations

Here `~` means your home folder. Use the actual log path when a tool has a custom home.

| Source | Windows | macOS | Linux |
|---|---|---|---|
| Codex | `~/.codex/sessions/` | `~/.codex/sessions/` | `~/.codex/sessions/` |
| Claude Code | `~/.claude/projects/` | `~/.claude/projects/` | `~/.claude/projects/` |
| Gemini CLI | `~/.gemini/tmp/<project>/chats/` | `~/.gemini/tmp/<project>/chats/` | `~/.gemini/tmp/<project>/chats/` |
| Cursor profile | `%APPDATA%/Cursor/` | `~/Library/Application Support/Cursor/` | `~/.config/Cursor/` |

## Reusable workflows

[Draft criteria](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/skills/acceptance-brief/SKILL.md) · [Review independently](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/skills/criterion-review/SKILL.md) · [Hand off a revision](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/skills/version-handoff/SKILL.md) · [Collect browser evidence](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/skills/browser-evidence/SKILL.md)

[MIT license](https://github.com/New-Alex/ad-build-log/blob/v1.2.0b5/LICENSE)
