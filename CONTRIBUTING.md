# Contributing to git-retcon

Thanks for helping. Bug reports, ideas and pull requests are all welcome.

## Reporting a bug or asking for a feature

Open an [issue](https://github.com/rkeshri04/git-retcon/issues/new/choose) and fill in the form. For a bug, the most useful things are your OS, git version, how you ran the tool (`uvx`, `pipx`, ...) and the steps to reproduce.

Found a security problem? Please don't open a public issue. See [SECURITY.md](SECURITY.md).

## Running it from a checkout

You need Python 3.8+ and git. There is nothing to install.

```bash
git clone https://github.com/rkeshri04/git-retcon
cd git-retcon
PYTHONPATH=src python3 -m git_retcon /path/to/a/test-repo
```

`uv run git-retcon /path/to/a/test-repo` works too.

**Always try changes on a throwaway repo.** This tool rewrites git history.

```bash
mkdir /tmp/retcon-test && cd /tmp/retcon-test && git init -b main
for i in 1 2 3 4 5; do git commit --allow-empty -m "commit $i"; done
```

## Where things are

| File | What it is |
|---|---|
| `src/git_retcon/repo.py` | Reading the repo: git calls, commit list, repo info, backup refs |
| `src/git_retcon/engine.py` | The rewrite engine (`run_rewrite`) |
| `src/git_retcon/edit.py` | Single edit, batch edit, date spread |
| `src/git_retcon/purge.py` | Purge, history search, untrack, finish |
| `src/git_retcon/server.py` | The local HTTP server and its security checks |
| `src/git_retcon/cli.py` | The command line (`main()`) |
| `src/git_retcon/index.html` | The page: markup and all JavaScript |
| `src/git_retcon/style.css` | All styling, light and dark |

## Ground rules

- **No dependencies.** Python's standard library and plain JavaScript only. No build step.
- **All history changes go through `run_rewrite`** in `engine.py`. It saves a backup ref first. Please don't add another way to write commits.
- **Keep the safety checks.** The server binds to `127.0.0.1` only, checks the `Host` header, and requires a per-run token. Git is always called with an argument list, never through a shell. Anything shown in the page goes through `esc()` or `textContent`.
- **Run the tests:** `pip install pytest && pytest` (or `uv run --with pytest pytest`). They build temporary repos and start the real server, so they never touch your own repos. CI runs them on Linux, macOS and Windows for every pull request.
- **Security fixes come with a test.** Add a failing test to `tests/test_security.py` first, then fix it.
- **Check your change by hand** on a scratch repo: browse, edit one commit, run a batch preview and apply, and confirm the backup ref (`git for-each-ref refs/git-retcon`) restores the old history.
- **Update the README** when something a user sees changes.

## Pull requests

1. Fork the repo and make a branch.
2. Keep the change focused: one fix or feature per PR.
3. In the description, say what changed and why, and how you tried it.

By contributing, you agree your work is released under the project's [MIT license](LICENSE).
