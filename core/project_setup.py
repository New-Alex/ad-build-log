"""Detect a local project and write its user-approved check configuration."""
import argparse
import ast
import json
import os
from pathlib import Path
import re
import shutil
import sys
import subprocess
import tomllib

from check_evidence import git, outside_repo, worktree_paths


SPECS = {
    "unittest": (["{python}", "-m", "unittest", "-v"], None),
    "pytest": (["{python}", "-m", "pytest", "--junitxml={report}"], "junit"),
    "node": (["node", "--test", "--test-reporter=junit", "--test-reporter-destination={report}"], "junit"),
    "vitest": (["node", "node_modules/vitest/vitest.mjs", "run", "--reporter=junit",
                "--outputFile={report}"], "junit"),
    "jest": (["node", "node_modules/jest/bin/jest.js", "--json", "--outputFile={report}"], "jest"),
    "go": (["go", "test", "-json", "./..."], None),
    "rust": (["cargo", "test"], None),
}


def git_root(directory):
    folder = Path(directory).expanduser().resolve(strict=True)
    return Path(os.fsdecode(git(folder, "rev-parse", "--show-toplevel").strip())).resolve()


def project_type(repo, files):
    package = repo / "package.json"
    if package.is_file():
        data = json.loads(package.read_text(encoding="utf-8-sig"))
        libs = set().union(*(data.get(section, {}) for section in ("dependencies", "devDependencies", "peerDependencies")))
        return next((name for name in ("vitest", "jest") if name in libs), "node")
    if (repo / "go.mod").is_file():
        return "go"
    if (repo / "Cargo.toml").is_file():
        return "rust"
    project = repo / "pyproject.toml"
    pytest_config = (tomllib.loads(project.read_text(encoding="utf-8")).get("tool", {})
                     if project.is_file() else {})
    if ("pytest" in pytest_config or (repo / "pytest.ini").is_file()
            or any(Path(name).name == "conftest.py" for name in files)):
        return "pytest"
    return "unittest"


def discover_tests(repo, files, runner, query=""):
    repo = repo.resolve()
    result = []
    words = set(re.findall(r"[^\W_]+", query.casefold()))
    for name in files:
        path = repo / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            continue
        suffix = path.suffix
        if runner in {"unittest", "pytest"} and suffix == ".py" and (
            path.name.startswith("test") or path.stem.endswith("_test")
        ):
            try:
                tree = ast.parse(path.read_bytes())
            except (SyntaxError, UnicodeError):
                continue
            for parent, prefix in [(tree, ""), *((child, child.name) for child in tree.body
                                                  if isinstance(child, ast.ClassDef))]:
                for child in parent.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test"):
                        if runner == "unittest":
                            if prefix:
                                result.append(".".join([path.relative_to(repo).with_suffix("").as_posix().replace("/", "."),
                                                        prefix, child.name]))
                        else:
                            result.append("::".join(part for part in (name, prefix, child.name) if part))
        elif runner == "go" and name.endswith("_test.go"):
            result.extend(re.findall(r"(?m)^func\s+(Test\w+)\s*\(", path.read_text(encoding="utf-8", errors="replace")))
        elif runner == "rust" and suffix == ".rs":
            result.extend(re.findall(r"#\[test\]\s*(?:#\[[^\]]+\]\s*)*fn\s+(\w+)", path.read_text(encoding="utf-8", errors="replace")))
        elif runner in {"node", "vitest", "jest"} and suffix in {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"} and (
            ".test." in name or ".spec." in name or "/test/" in "/" + name or "__tests__/" in name
        ):
            for test in re.findall(r"""\b(?:it|test)\s*\(\s*['"]([^'"\n]+)['"]""",
                                   path.read_text(encoding="utf-8", errors="replace")):
                result.append(f"{name}::{test}" if runner == "jest" else test)
    def rank(name):
        test_words = set(re.findall(r"[^\W_]+", name.casefold()))
        return -len(words & test_words), name
    return sorted(set(result), key=rank)[:300]


def resolve_executable(runner, name, repo):
    executable = shutil.which(name) or name
    if runner == "rust" and (rustup := shutil.which("rustup")):
        # Use the selected toolchain directly. Including the shim in a Windows
        # Job Object can leave a rustup helper running after the tests exit.
        try:
            result = subprocess.run([rustup, "which", "cargo"], cwd=repo, capture_output=True,
                                    check=True, timeout=5)
            selected = Path(os.fsdecode(result.stdout.strip()))
            if selected.is_absolute() and selected.is_file():
                return str(selected)
        except (OSError, subprocess.SubprocessError):
            pass
    return executable


def inspect(directory, query=""):
    repo = git_root(directory)
    files = worktree_paths(repo)[0]
    runner = project_type(repo, files)
    argv, report = SPECS[runner]
    executable = resolve_executable(runner, argv[0], repo)
    args = argv[1:]
    if runner == "rust" and os.name == "nt":
        # Prefer Rust's bundled linker for an unconfigured MSVC project. MSVC's
        # linker can leave its telemetry process in a check's Job Object.
        cargo_path = Path(executable)
        libs = cargo_path.parent.parent / "lib" / "rustlib"
        toolchain = cargo_path.parent.parent.name
        target = re.search(r"(?:x86_64|i686|aarch64)-pc-windows-msvc$", toolchain)
        if (target and (libs / target[0] / "bin" / "rust-lld.exe").is_file()
                and not any((repo / ".cargo" / name).exists() for name in ("config", "config.toml"))):
            args = [*args, "--config", f'target.{target[0]}.linker="rust-lld"']
    check = {"version": "1", "argv": [executable, *args], "cwd": ".", "timeout": 120}
    if report:
        check["report"] = report
    if runner not in {"unittest", "pytest"}:
        check["runner"] = runner
    return {"repo": str(repo), "runner": runner, "check": check,
            "tests": discover_tests(repo, files, runner, query)}


def save(directory, config, check):
    repo, config = git_root(directory), Path(config).resolve()
    outside_repo(config, repo)
    # Validate before creating the file that later grants permission to run this command.
    from check_evidence import validate_check
    validate_check(check, repo)
    with config.open("x", encoding="utf-8") as stream:
        json.dump({"checks": {"default": check}}, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
    return config


def main(argv, prog="ad-build-log init"):
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument("directory", nargs="?", default=".")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--yes", action="store_true", help="Confirm the displayed command as generated")
    parser.add_argument("--detect", action="store_true", help="Show the proposed settings without writing")
    args = parser.parse_args(argv)
    try:
        project = inspect(args.directory)
        if args.detect:
            print(json.dumps(project, ensure_ascii=False, indent=2))
            return 0
        repo = Path(project["repo"])
        config = args.config or repo.with_name(repo.name + ".checks.json")
        check = project["check"]
        print(f"{project['runner']}: " + json.dumps(check["argv"], ensure_ascii=False))
        if not args.yes:
            choice = input("Save this command? [y/N, e to edit] ").strip().lower()
            if choice == "e":
                import shlex
                check["argv"] = [part.strip('"') for part in shlex.split(input("Command: "), posix=os.name != "nt")]
                choice = input("Save the edited command? [y/N] ").strip().lower()
            if choice not in {"y", "yes"}:
                return 1
        print(save(repo, config, check))
        return 0
    except (OSError, ValueError, TypeError, EOFError, KeyError, subprocess.CalledProcessError) as exc:
        print(f"{exc}\nFor a practice project: ad-build-log example <new folder>", file=sys.stderr)
        return 2
