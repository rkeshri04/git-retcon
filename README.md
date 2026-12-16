# git-retcon

Fix your git history from a clean web page instead of the command line.

Run one command inside any repo. It opens a page in your browser where you can browse your commits and change the **message**, **author**, **committer** and **date** of any of them. You can also change many commits at once.

![All commits, newest first](https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/list-dark.png)

## Why

Maybe you committed with the wrong email. Maybe 10 commits landed within 30 minutes and you'd like them spread across a normal working week. Maybe you want to strip a `Co-Authored-By:` line out of every message. Git can do all of this, but it means `rebase`, `filter-branch` or long one-liners. This tool lets you click instead.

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

## What you can do

### Browse

Commits are listed newest first, 10 at a time. Press **Show more** to load the next 10.

### Edit one commit

Click a commit. A panel opens where you can change:

- the commit message
- the author's name, email, date and time
- the committer's name, email, date and time

Handy shortcuts: **Use my identity** fills in your `git config` name and email, and **Same as author** copies the author to the committer.

![Editing a commit](https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/edit-dark.png)

### Edit many commits at once

Click **Batch edit**, pick the commits you want (or choose the whole branch), and then use any of these:

- **Change the author and/or committer.** Leave a field empty to keep it as it is. Use **Only where the person is** to change just one person's commits, for example your old email.
- **Remove lines from messages.** Type some text and every message line containing it is removed. Wrap it in `/slashes/` to use a regular expression. There are one-click presets for Claude's `Co-Authored-By` and `Claude-Session` lines.
- **Spread commit dates.** Choose a start and end date, your working hours and a minimum gap between commits, then press **Randomize & preview**. Commits get increasing, random-looking times (random seconds too) that stay inside working hours, skip weekends if you like, and are never closer together than the gap.

Always press **Preview** first. It tells you how many commits will change and shows what happens to each one. **Apply** only turns on after a preview.

![Batch edit with a preview](https://raw.githubusercontent.com/rkeshri04/git-retcon/main/screenshots/batch-dark.png)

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

- Before every change, the old tip of your branch is saved as `refs/git-retcon/backup-<time>`. To undo, run `git reset --hard refs/git-retcon/backup-<time>`. List them with `git for-each-ref refs/git-retcon`.
- File contents are never touched. Only the commit's message, people and dates change.
- Merge commits and branching history are kept.
- GPG signatures on rewritten commits are dropped, because they would no longer be valid.
- Only the branch you have checked out is rewritten. Other branches and tags that point at old commits are not moved.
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
