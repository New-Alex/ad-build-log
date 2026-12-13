# Orchestrator selection and static review, 2026-12-12

**Review required before installation.** Prefer mco for the first adapter.
Named invocation events are enough to link a brief without granting a desktop
control channel. The adapter works on local replay files with no installation.

| Project | Windows and license | Export boundary | Access to consider |
|---|---|---|---|
| [Orca](https://github.com/stablyai/orca) | Windows desktop, MIT | Worktree and worker CLI. A stable external session event feed was not verified. | Git worktrees, workers, optional browser and desktop control, remote SSH |
| [T3 Code](https://github.com/pingdotgg/t3code) | Windows desktop, MIT | Threads and worktrees. No stable read-only thread export verified for this adapter. | Local provider sessions, project files, Git operations including push |
| [mco](https://github.com/mco-org/mco/tree/7ce642193a127f3fac9c68fb10c5d0198d4e837e) | Python 3.10+, MIT, OS-independent classifier. Windows live trial pending. | CLI JSONL start/finish and invocation alias. No provider session ID guarantee. | Agent subprocesses, files, provider credentials and paid requests through provider tools |

## Static audit of mco 0.13.0

GitHub metadata at review showed 571 stars and last push 2026-11-06.
Reviewed selected source at the linked revision without running it. Scope
includes README, LICENSE, pyproject.toml, CLI and CLI test excerpts, runtime
event handling and selected Codex adapter options. This is a preliminary
review. Installer scripts, all provider implementations, hooks, integrations
and distribution artifacts still need full review before a live trial.

| Concern | Evidence and consequence |
|---|---|
| High, execution and credentials | [Runtime dispatch](https://github.com/mco-org/mco/blob/7ce642193a127f3fac9c68fb10c5d0198d4e837e/runtime/invocation_runtime.py#L508-L535) passes prompts and repository paths to providers. Provider tools control network, account access, paid usage and file changes. Local panel restrictions do not sandbox those tools. |
| High, installation and persistence | [README](https://github.com/mco-org/mco/blob/7ce642193a127f3fac9c68fb10c5d0198d4e837e/README.md) promotes an unpinned npm installer with agent skill writes. Avoid this route. [Python metadata](https://github.com/mco-org/mco/blob/7ce642193a127f3fac9c68fb10c5d0198d4e837e/pyproject.toml#L1-L40) declares no required runtime packages but has build dependencies and an optional MCP extra. |
| Medium, disclosure | [Deltas](https://github.com/mco-org/mco/blob/7ce642193a127f3fac9c68fb10c5d0198d4e837e/runtime/invocation_runtime.py#L380-L395) contain raw text. [Finish records](https://github.com/mco-org/mco/blob/7ce642193a127f3fac9c68fb10c5d0198d4e837e/runtime/invocation_runtime.py#L586-L602) can contain errors. [CLI](https://github.com/mco-org/mco/blob/7ce642193a127f3fac9c68fb10c5d0198d4e837e/runtime/cli.py#L2397-L2408) separates stderr. Treat both streams and artifacts as private. |
| Unknown | Browser control, deletion, publishing, outbound destinations, telemetry, updates, changes to agent defaults and enforcement of workspace hooks depend on the installer, provider and configuration. No guarantee of isolation. |

After a complete audit and explicit approval, pin the reviewed version in
a disposable environment, skip skill installation, use two local sample
clones with restricted provider credentials and a spending cap. Monitor
file changes, network destinations and provider billing. Check that disabling
the adapter stops import. Remove trial credentials and dispose of the copies.
The [offline test](../core/test_orchestrator.py) reconstructs the source event
shapes with synthetic identifiers. It is not a recording of a live provider.
