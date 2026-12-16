"""git-retcon: browse a repo's commits and edit message, author, committer and dates.

Run it inside (or point it at) a git repository:

    git-retcon                  # current folder
    git-retcon ~/code/app       # another folder
    git-retcon --port 8765 --no-open
    python3 -m git_retcon       # from a source checkout

Editing rewrites the chosen commit and every commit after it on the current
branch. The previous tip is saved as refs/git-retcon/backup-<time> first.
Python 3.8+, standard library only. The page is index.html + style.css in this package.

Layout: repo.py (reading git) -> engine.py (rewriting) -> edit.py / purge.py (features)
-> server.py (HTTP) -> this file (command line).
"""
import argparse, os, sys

from . import __version__, repo, server


def main():
    ap = argparse.ArgumentParser(description="Browse and edit git commits in a local web UI.")
    ap.add_argument("path", nargs="?", default=".", help="folder containing the repo (default: current)")
    ap.add_argument("--port", type=int, default=0, help="port (default: any free port)")
    ap.add_argument("--version", action="version", version=f"git-retcon {__version__}")
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    a = ap.parse_args()
    repo.REPO = os.path.abspath(a.path)
    try:
        repo.REPO = repo.gits("rev-parse", "--show-toplevel")
        repo.gits("rev-parse", "HEAD")
    except (ValueError, FileNotFoundError):
        sys.exit(f"No git repository with commits found in {os.path.abspath(a.path)}")
    server.serve(a.port, not a.no_open)
