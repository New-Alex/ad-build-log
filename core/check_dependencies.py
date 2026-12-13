"""Supply installed Node test tools to an isolated check directory."""
from pathlib import Path
import shutil


def installed_dependencies(check, repo, directory):
    if check.get("runner") not in {"jest", "vitest"}:
        return
    cwd = Path(check["cwd"]).relative_to(repo)
    source = repo / cwd / "node_modules"
    destination = directory / cwd / "node_modules"
    if source.is_dir():
        # A junction back into the user's checkout would let tests write into it.
        shutil.copytree(source, destination, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".cache", ".vite", ".vitest"))
