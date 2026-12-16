<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://github.com/user-attachments/assets/987e815a-e0be-4492-b741-ec38bc30740e">
  <img src="https://github.com/user-attachments/assets/f12984c5-4183-47f9-a3f0-87b1d85a0505" alt="git-retcon" width="420">
</picture>

**Fix your git history from a clean web page instead of `rebase -i` one-liners.**

[![PyPI](https://img.shields.io/pypi/v/git-retcon?style=for-the-badge&label=PyPI&color=ff6b35)](https://pypi.org/project/git-retcon/)
[![License: MIT](https://img.shields.io/badge/license-MIT-3b82f6?style=for-the-badge)](LICENSE)

<img width="1280" height="720" alt="git-retcon demo: fix authors, spread dates, preview and apply" src="https://github.com/user-attachments/assets/5f6d52dc-826e-4fad-9fad-36e4209f90b7" />

</div>

Run one command inside any repo. It opens a page in your browser where you can browse your commits and rewrite them, one at a time or the whole branch at once. Most people reach for it for one of three jobs:

1. **Fix a wrong name or email.** Old commits made with a work laptop's address, `root@localhost`, or a typo? Change the author and committer on all of them, or only on one person's commits. Once the email matches one on your GitHub account, those commits count on your contribution graph again.
2. **Strip AI-agent trailers and other noise.** Remove every `Co-Authored-By:`, `Claude-Session:` or "Generated with…" line from your commit messages in one go. There are one-click presets, and you can use plain text or a regular expression for anything else.
3. **Purge a leaked file.** Committed a secret, a `.env` or a big binary? Remove it from every commit on the branch, or from every branch and tag at once, with a preview first.

> **Signed commits lose their signature.** Rewriting a commit changes its hash, so its GPG or SSH signature would no longer be valid. git-retcon drops the signature on every commit it rewrites (and on annotated tag signatures when it re-creates tags). It can't re-sign for you, and it can't sign as somebody else, so in a repo where several people sign their commits, their rewritten commits will show as unsigned. Commits it doesn't touch keep their signatures. If you need rewritten commits to stay signed, see [How is this different?](#how-is-this-different).

## Quick start

You need **Python 3.8+** and **git**. Pick one:

```bash
cd your-repo
uvx git-retcon               # run without installing (uv)
pipx run git-retcon          # run without installing (pipx)
pipx install git-retcon      # or install it once, then run: git-retcon
```

Once installed, `git retcon` works too, because git treats any `git-retcon` program on your `PATH` as a subcommand.

Your browser opens automatically. To point it at another folder, or pick a port:

```bash
git-retcon ~/code/my-app
git-retcon --port 8765 --no-open
```

Press `Ctrl+C` in the terminal to stop it. It only listens on your own computer (`127.0.0.1`).

### Updating

Neither `uvx` nor an installed copy updates itself:

```bash
uv tool upgrade git-retcon       # installed with uv tool install
pipx upgrade git-retcon          # installed with pipx
uvx git-retcon@latest            # uvx can reuse an older cached version; this forces the newest
```

To hear about new versions, use **Watch → Custom → Releases** on the GitHub repo.

## How is this different?

| Tool | Interface | What it rewrites | Remove files from history | Signed commits |
|---|---|---|---|---|
| `git rebase -i` | Built into git, in a text editor | One commit at a time; author and dates need `--amend` flags on each | Possible, by hand | Only if you ask (`-S`) |
| [git-filter-repo](https://github.com/newren/git-filter-repo) | Command line and Python callbacks | Anything, scripted (mailmap, message callbacks) | Yes, its strength | Not re-signed |
| [BFG Repo-Cleaner](https://rtyley.github.io/bfg-repo-cleaner/) | Command line (Java) | Not authors, messages or dates | Yes: big files, secrets | Not re-signed |
| [git-knife](https://github.com/TheRealYT/git-knife) | Desktop app (Tauri) | Message, author, committer, dates; bulk find and replace | Not stated | **Can re-sign** with your key |
| [commit-rewriter](https://simonwillison.net/2026/Sep/14/commit-rewriter/) | Local web page (`uvx`) | Commit messages | Not stated | Not stated |
| **git-retcon** | Local web page (`uvx`) | Message, author, committer, dates; bulk edits and line removal | Yes, with preview, across all branches and tags | **Dropped, not re-signed** |

Where git-retcon fits: you want a page you can click through, a preview before anything changes, and one tool for identities, message noise and leaked files. Where it doesn't: if you need rewritten commits to stay signed, look at git-knife; for scripted or very large rewrites, `git-filter-repo` is the better tool. This table comes from each project's own README or announcement as of December 2026, so check them for what they do today.

## What you can do

### Browse

Commits are listed newest first, 10 at a time. Press **Show more** to load the next 10.

![All commits, newest first](https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/list-dark.png)

### Edit one commit

Click a commit. A panel opens where you can change:

- the commit message
- the author's name, email, date and time
- the committer's name, email, date and time

Handy shortcuts: **Use my identity** fills in your `git config` name and email, and **Same as author** copies the author to the committer.

![Editing a commit](https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/edit-dark.png)

### Edit many commits at once

Click **Batch edit**, pick the commits you want (or choose the whole branch), and then use any of these (dates have [their own section](#spread-commit-dates) below):

- **Change the author and/or committer.** Leave a field empty to keep it as it is. Use **Only where the person is** to change just one person's commits, for example your old email.
- **Remove lines from messages.** Type some text and every message line containing it is removed. Wrap it in `/slashes/` to use a regular expression. There are one-click presets for Claude's `Co-Authored-By` and `Claude-Session` lines.

Always press **Preview** first. It tells you how many commits will change and shows what happens to each one. **Apply** only turns on after a preview.

![Batch edit with a preview](https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/batch-dark.png)

### Remove files from the whole history

Committed a secret, a build folder or a big binary by mistake? Click **Purge files**, list what to remove (one per line) and press **Preview**:

- `config/secrets.env` removes that file (or a folder at that exact path) from every commit.
- `build/` removes a folder (note the trailing slash).
- `*.pem` removes every file with that kind of name, wherever it is.

Commits that only added those files end up empty. Choose to **keep** them or **drop** them (commits that were already empty, merges and the first commit are never dropped). The preview lists every commit that changes, the commits that would be dropped, and any other branches or tags that still contain the files. **Apply** only turns on after a preview.

![Purging files with a preview](https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/purge-dark.png)

**Every branch and tag.** By default only the branch you have checked out is rewritten. Choose **Every local branch and tag** to rewrite them all in one go, so they stay consistent with each other. Annotated tags are re-created on the new commits (their signatures are dropped) and the preview shows what happens to each ref. Every ref that moves gets its own backup, and the refs are updated in a single step: if one of them can't be updated, none is. The result lists one undo command per ref. Remote-tracking branches and stashes are not rewritten, and a tag that points straight at a file or folder is skipped (the preview says so).

**Renamed or copied files.** Tick **Also remove copies of the same content** and any other path that holds the same content as a file you listed (a rename, a copy, an older version moved elsewhere) is removed too. The preview lists those extra paths. Empty files are never matched this way. It reads every folder of every commit, so it is slower on big repos.

**Find what to purge.** The **Search history** box lists every file the branch ever held, largest first, with how many commits changed it. Type to filter and click a result to add it to the list.

**Stop tracking it locally.** Tick **Also untrack in my working copy** and, after the rewrite, the purged paths are removed from git's index. Your files stay on disk. It is off by default and is skipped with a message if another git command is using the index. Nothing is written to `.gitignore`; the result shows the exact lines to add and the `git rm --cached` command in case you want to run it yourself.

**Finish purge.** A purge keeps the old history in a backup so you can undo it. When you are sure, **Finish purge** (type `finish purge` to confirm) deletes all git-retcon backups, expires the reflogs and runs `git gc --prune=now`. After that, undo is gone. Objects still reachable from other branches, tags, stashes, remote-tracking branches or your staged changes are kept, so untrack first.

What a purge does not do: unless you choose every branch and tag, the other branches and tags are not rewritten; renamed files are only followed with the content option; remote-tracking branches and stashes are left alone; and the file contents in your working copy are untouched. Anyone who already cloned the repo keeps the old history, you need to force-push, and a leaked secret must be rotated, not just removed.

### Spread commit dates

A batch option for when a pile of commits all carry nearly the same timestamp, for example after an import, a squashed branch or a bulk fix, and you want times that look like a normal spread. Pick a start and end date (with the built-in date and time picker), your working hours and a minimum gap between commits, then press **Randomize & preview**. Commits get increasing, random-looking times (random seconds too) that stay inside working hours, skip weekends if you like, and are never closer together than the gap. Working hours can run past midnight, for example 21:30 to 13:30. It rewrites timestamps in your own copy of the history, so use it for tidying, not for claiming work happened when it didn't.

## After you save

Editing a commit gives it, and every commit after it, a new hash. That is how git works, and it has one consequence:

**If the commits were already pushed, you must force-push.**

When that applies, the page shows the exact command with a **Copy** button:

![Force-push warning](https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/done-dark.png)

```bash
git push --force-with-lease origin main
```

Don't use **Sync** or **Pull** in your editor afterwards. Git will say the branches have diverged, and pulling will bring the old commits back next to the new ones. `--force-with-lease` is the safe kind of force-push: it refuses if someone else pushed in the meantime.

If you only edited commits that were never pushed, a normal `git push` works.

## Safety

**The local server.** A page that can rewrite your repos has to be careful about who can talk to it:

- It listens on `127.0.0.1` only. There is deliberately no `--host` option, so it is never reachable from another machine.
- Every run makes a new random token. The page sends it with every request, and anything without it is refused. Another website open in your browser can't call the server, even though it runs on localhost.
- It checks the `Host` header and only answers `127.0.0.1:<port>` or `localhost:<port>`. That blocks DNS-rebinding attacks.
- Git is always run with an argument list, never through a shell. Commit ids from the browser must be hex, file paths are matched in Python instead of being handed to git, and messages go to git on stdin.
- Request bodies are capped at 1 MB, and responses carry a strict `Content-Security-Policy`, `X-Frame-Options: DENY` and `nosniff`.
- The irreversible **Finish purge** step needs a typed phrase that the server checks itself.
- It makes no network calls of its own. The only thing it launches is your browser, pointed at the local address.

**Your history.**

- Before every change, the old tip of your branch is saved as `refs/git-retcon/backup-<time>`. To undo, run `git reset --hard refs/git-retcon/backup-<time>`. (After a purge of every branch and tag, the other refs are saved as `refs/git-retcon/backup-<time>-all/heads/<name>` and `.../tags/<name>`; the result lists the exact command for each.) List them with `git for-each-ref refs/git-retcon`.
- Editing never touches file contents: only the commit's message, people and dates change. **Purge files** is the one feature that changes what commits contain, and it removes only the paths you list.
- Merge commits and branching history are kept.
- GPG and SSH signatures on rewritten commits are dropped, because they would no longer be valid (see the note at the top). Commits that aren't rewritten keep theirs.
- Only the branch you have checked out is rewritten, except when you choose **Every local branch and tag** in Purge files. Otherwise other branches and tags that point at old commits are not moved, and Purge tells you which of them still hold the files. Backups stay until you use **Finish purge**.
- Rewriting shared history affects everyone who has it. Tell your team first.

## Good to know

- The "authored by X, committed by Y" line on GitHub appears only when the author and committer differ. A leftover `Co-Authored-By:` line in a message also shows a second person. Remove it with the batch tool.
- Dates are saved with the timezone offset you choose. GitHub shows them in each viewer's own timezone.
- It has no dependencies: Python's standard library and your own `git` are all it uses.

## Light theme

The page follows your system setting, so it also comes in light.

<p>
  <img src="https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/list-light.png" width="49%" alt="Commit list, light theme">
  <img src="https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/edit-light.png" width="49%" alt="Edit panel, light theme">
</p>

## Contributing

Issues and pull requests are welcome. Please keep it free of dependencies. To run from a checkout: `python3 -m git_retcon` with `src/` on `PYTHONPATH` (or `uv run git-retcon`).

## License

[MIT](LICENSE)
