# Running checks on Windows, macOS and Linux

Use Python 3.12 or newer and Git. On Windows, choose a regular [python.org installation](https://www.python.org/downloads/windows/).
Virtual environments created by the Microsoft Store distribution can leave a check running after its launcher stops.
If you see a process cleanup warning, recreate the environment with the python.org interpreter and reinstall the panel there.
Your cards and repositories can stay in place.

From a source checkout, create a virtual environment with
`python -m venv .venv` (use `python3.12` where needed). Activate it with
`.\.venv\Scripts\Activate.ps1` on Windows or `. .venv/bin/activate` on macOS and
Linux. Run `python -m pip install .` and `ad-build-log --version`.
Install your project's test tools separately. The panel listens on 127.0.0.1.

## Session locations

Here `~` means your home folder. Use the actual log path when a tool has a custom home.

| Source | Windows | macOS | Linux |
|---|---|---|---|
| Codex | `~/.codex/sessions/` | `~/.codex/sessions/` | `~/.codex/sessions/` |
| Claude Code | `~/.claude/projects/` | `~/.claude/projects/` | `~/.claude/projects/` |
| Gemini CLI | `~/.gemini/tmp/<project>/chats/` | `~/.gemini/tmp/<project>/chats/` | `~/.gemini/tmp/<project>/chats/` |
| Cursor profile | `%APPDATA%/Cursor/` | `~/Library/Application Support/Cursor/` | `~/.config/Cursor/` |

Codex and Claude Code can match a session ID to a unique file. Their home overrides
are `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. Pick the Gemini file explicitly. Cursor
usage comes from a user-supplied export filtered to one conversation. Its profile
is listed for orientation only. The panel never scans its private databases.
Linux profiles can use `$XDG_CONFIG_HOME/Cursor`.

## Limits

* Run trusted checks only. Windows uses a Job Object. On Linux and macOS the
  check starts a new session. After a timeout or when a command leaves children
  behind, the panel sends SIGTERM to its process group and allows five seconds
  before SIGKILL. A descendant that creates a separate session or moves to another
  group can survive. Group cleanup cannot guarantee cleanup after a panel crash.
* Every check gets its own temporary directory through `TMPDIR`, `TMP` and
  `TEMP`. For local test servers, read `ADBL_PORT` and bind to 127.0.0.1.
  The panel releases the probe socket before launch. Another process can take
  the port before your server binds. Abort on a bind failure. If your server
  supports port zero and can tell its clients which port it chose, prefer that.
* The fingerprint includes file bytes, HEAD and the resolved check settings.
  Identical inputs yield the same hash. Changes to checkout line endings, local
  folder or executable paths can each require another check. Pin line endings
  with `.gitattributes` when sharing a project.
