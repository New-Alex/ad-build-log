# Connect an agent

You can attach a log in the panel, give an agent access through MCP, or connect an external orchestrator. Choose the smallest setup you need.

```text
Your agent or orchestrator
        |  log file or MCP
        v
Card brief and diff -> check evidence -> your decision
        |
        +-- review messages and usage
```

## First run

1. Use a fresh folder outside your own project. Run `ad-build-log booking demo` and `ad-build-log panel --db demo.cards.sqlite`. Open the local URL printed by the panel. No provider login is needed for the sample.
2. Select **Connect agent** in the header. Pick your existing client and a role. Executor implements the task, reviewer checks it and arbiter weighs disagreements. Role labels do not restrict operating system access.
3. Copy the settings. The illustration uses example paths. Use the actual text from your panel. This does not launch an agent, install a client, sign in or write files for you.

![Step 1. Choose client and role. Copy the settings.](wizard1.png)

| Client | Destination | Verify in the client |
|---|---|---|
| Claude Code | `.mcp.json` in the project | `/mcp` |
| Codex | `~/.codex/config.toml` for the user, across projects | `codex mcp list` |
| Gemini CLI | `.gemini/settings.json` in the project | `/mcp` |
| Cursor | `.cursor/mcp.json` in the project | MCP settings |

4. For the sample, the project root is the demo folder. Create the file if absent. In existing JSON, merge just the build-log entry under mcpServers. In TOML keep a single build-log section. Preserve all other servers. Keep paths private and out of commits. Project settings may change a Git fingerprint. Use a dedicated database for each trust boundary. A client can see all cards in its database.
5. Start or reload the external client and approve the server only if you trust the configured checks. In the panel choose **Next · verify connection**. Choose **Check connection** after the client contacts the server.

![Step 2. Verify the connection in this database.](wizard2.png)

An active test connection looks like this. Match the name and role to your session.

![A local test client connected as reviewer.](wizard3.png)

6. Check the reported name and role. An active server process does not verify model identity. If only previous sessions appear, check the destination, client approval and interpreter path. Regenerate settings after moving the environment. As an optional end-to-end check, ask the client to list open Build Log cards. Expect BOOK. This can consume model credits. You can also run the check directly in the panel without a model.
7. To disconnect, remove only the build-log entry you added and restart the client. Check again. No credentials belong in the wizard. To try the complete sample from scratch use `ad-build-log booking other --walkthrough` and open its own database.

## Claude Code

1. From the environment where you installed AD Build Log, run the command below. Use the same database as the panel.
2. Merge the JSON into `.mcp.json` at the repository root. Keep any existing servers. Standard output contains only the settings in UTF-8. The destination hint goes to standard error. If both appear in your terminal, copy only the JSON object or use **Copy JSON** in the panel.
3. Start Claude Code in the repository and approve the Build Log server when prompted. In the session, open `/mcp` or ask for the open Build Log cards.
4. Run `ad-build-log mcp-check --db cards.sqlite` to see the client and when it last contacted the server.

```powershell
ad-build-log mcp-config --db cards.sqlite --agent claude-code --role reviewer --model "your review model"
```

For a second client choose `--agent codex`, `gemini` or `cursor`. The command prints the connection settings and the file where they belong. Use `executor` for an implementation session and `arbiter` for a session that weighs conflicting review findings. Role and model labels are declared by the person configuring the client. For other session locations, use `--session-root` for each specific folder containing logs.

In interactive Codex, review the prompt before a tool writes to the card. If you run Codex headlessly, configure approval only for the specific Build Log tools you intend to allow in that session.

The server provides eight tools. An agent can read cards and check reasons, run the card's configured check, submit a log or a review, propose a card, and ask the owner a question. Prompt it to use the fingerprint returned by `get_card` when submitting a review. An old fingerprint leaves a record in the history.

## What the panel does not do

You start each agent yourself or through an external orchestrator. The panel runs only the check configured for the card. MCP has no action to accept a card. An agent with shell access under your user account can use the CLI or call the local panel HTTP API. History records the supplied `who` field. `verify-history` checks for inconsistent database edits. Someone who controls the database can recompute the chain, so use an independently stored certificate to compare against it. MCP also provides no action to edit criteria, risk, budget, protected files or policy. Keep the database and logs in a location you control. The connection settings limit the folders from which an agent can attach a log.

The MCP service uses newline-delimited JSON-RPC over stdio. It supports the [2026-07-28 revision](https://modelcontextprotocol.io/specification/2026-07-28) and the [initialization handshake](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) used by earlier clients. Client setup references: [Claude Code](https://code.claude.com/docs/en/mcp), [Codex](https://learn.chatgpt.com/docs/extend/mcp), [Gemini CLI](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md), and [Cursor](https://cursor.com/docs/context/mcp).

## Using an orchestrator

The optional mco adapter reads a local invocation stream. Build Log never starts
mco. See [scope and review](orchestrators.md) before considering a trial.

```text
mco A -> A.jsonl -> route A + approved brief -> card A -> owner
mco B -> B.jsonl -> route B + approved brief -> card B -> owner
                              ^                     |
                     separate Git roots          MCP why
```

1. Prepare a trusted brief and check configuration per task, outside the Git
   roots. Use separate working copies, card IDs and fresh log paths. Keep all
   routing files outside agent write access. Confirm the check commands first.
2. Save a local `routes.json`. Paths are relative to that file. Brief paths to
   repositories and configurations remain relative to each brief. For example,

```json
[
  {"brief":"a.json","log":"A.jsonl","invocation_id":"worker","provider":"codex","model":"example-model","role":"executor"},
  {"brief":"b.json","log":"B.jsonl","invocation_id":"review","provider":"claude","model":"example-model","role":"reviewer"}
]
```

3. Run `ad-build-log --db cards.sqlite adapter enable mco --manifest routes.json`.
   In the panel, read the paths and identities, then confirm. A changed brief
   or configuration requires another enable and confirmation.
4. With an already approved mco installation, use a named invocation per log.
   For example, in the first working copy use
   `mco run --agent worker=codex:example-model --prompt "Check zero" --stream jsonl`.
   Replace the model in both places. Redirect stdout only to A.jsonl in
   UTF-8, one object per line. Use a separate command and file for B. Keep
   these raw logs private. Windows PowerShell 5's default redirection uses
   UTF-16, so use a UTF-8 writer instead.
5. Use `ad-build-log --db cards.sqlite adapter poll` or poll through the panel.
   Check `ad-build-log --db cards.sqlite adapter status`. A matching start
   imports the brief or links an existing card in the same working copy using
   the same check. A finished invocation never signs off a criterion. Check
   the card and decide separately. Agents can request card status through the
   existing MCP tools. The adapter sends nothing back.
6. Run `ad-build-log --db cards.sqlite adapter disable` to forget the routes
   and stop reading. Existing cards and their evidence remain.

Only the configured invocation ID, provider, model and lifecycle state cross
from JSONL. Other fields, including deltas, prompts, errors and keys, are
discarded in memory. The role comes from the manifest. Git supplies branch
and revision at import. The session identifier here is scoped to the log and
invocation alias. Provider conversation IDs are unavailable in these events.
Use one run per file, up to 32 routes, with lines up to 1 MiB. No automatic
discovery, provider login, network requests or execution of log commands.
Use trusted local files and Git roots. The adapter cannot authenticate who
wrote a matching event.
