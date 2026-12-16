# Changelog

## [0.2.0] - 2026-12-16

### Added
- **Purge files**: remove a file, a folder or a name pattern (`*.pem`) from every commit on the checked-out branch, with a preview before anything changes. Commits left empty can be kept or dropped.
- **Search history** box in the purge pane: lists every file the branch ever held, largest first, with how many commits changed it.
- **Every local branch and tag** option: rewrite all refs in one step so they stay consistent. Annotated tags are re-created on the new commits. Each moved ref gets its own backup, and the refs are updated all-or-nothing.
- **Also remove copies of the same content**: also removes renamed or copied files that hold the same content as a listed file.
- **Also untrack in my working copy**: removes the purged paths from git's index and leaves your files on disk. The result shows the `.gitignore` line and the `git rm --cached` command.
- **Finish purge** (confirmed by typing `finish purge`): deletes the git-retcon backups, expires reflogs and runs `git gc --prune=now`, so the old data is really gone.
- Preview lists other branches and tags that still contain the purged files.

### Changed
- Working hours in **Spread commit dates** can now cross midnight (for example 21:30 to 13:30), and the date error message is clearer.
- Batch edit uses a built-in date and time picker.
- Internal: `cli.py` is split into `repo`, `engine`, `edit`, `purge` and `server` modules.

### Fixed
- Slow server startup.

## [0.1.0] - 2026-12-15

### Added
- First release: browse a repo's commits in a local web page and edit message, author, committer and dates.
- **Batch edit**: change author and committer across many commits (optionally only for one person), remove message lines by text or regular expression, with presets for `Co-Authored-By` and `Claude-Session`.
- **Spread commit dates** within working hours with a minimum gap.
- Backup ref before every rewrite (`refs/git-retcon/backup-<time>`) for easy undo, and a ready-to-copy force-push command.
- Local-only server: binds to `127.0.0.1`, random per-run token, `Host` header check.
- Runs with `uvx git-retcon`, `pipx run git-retcon` or as `git retcon`. No dependencies.

[0.2.0]: https://github.com/rkeshri04/git-retcon/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/rkeshri04/git-retcon/releases/tag/v0.1.0
