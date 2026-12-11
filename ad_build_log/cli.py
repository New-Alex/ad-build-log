"""The `ad-build-log` command.

    ad-build-log panel --db cards.sqlite --config checks.json [--port 8765]
    ad-build-log example C:\\ad-build-log-demo\\repo
    ad-build-log --db cards.sqlite create|check|status|close|summary|attach-log|stats|resolve-stop ...
"""

from pathlib import Path
import sys

from . import __version__

HERE = Path(__file__).resolve().parent
# Installed, the folders sit inside the package; in a clone they sit next to it.
ROOT = HERE if (HERE / "core").is_dir() else HERE.parent
USAGE = __doc__.split("\n", 2)[2]


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print("usage:\n" + USAGE)
        return 0 if argv else 2
    if argv[0] == "--version":
        print(__version__)
        return 0
    for folder in ("core", "panel", "example"):
        sys.path.insert(0, str(ROOT / folder))
    if argv[0] == "panel":
        import server
        return server.main(argv[1:], prog="ad-build-log panel") or 0
    if argv[0] == "example":
        if len(argv) != 2 or argv[1].startswith("-"):
            print("usage: ad-build-log example <new folder>", file=sys.stderr)
            return 2
        import make_example
        try:
            print(make_example.build(argv[1]))
        except FileExistsError:
            print(f"Folder already exists: {argv[1]}", file=sys.stderr)
            return 2
        return 0
    import acceptance
    return acceptance.main(argv, prog="ad-build-log")
