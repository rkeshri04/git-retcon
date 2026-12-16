# Security policy

git-retcon runs a small web server on your own computer and rewrites git history, so security reports are taken seriously.

## Reporting a vulnerability

Please **don't open a public issue**. Report it privately instead:

1. Go to the [Security tab](https://github.com/rkeshri04/git-retcon/security) of this repository.
2. Click **Report a vulnerability** and describe the problem and how to reproduce it.

You can expect a first reply within a few days. Once a fix is released, you will be credited unless you prefer not to be.

## What is in scope

- Anything that lets a web page, another user or another machine read or change a repo through the tool
- Command injection, XSS, or path problems triggered by commit data, branch names or requests
- Ways to lose history without a backup ref being written

## How the tool protects you

- It listens on `127.0.0.1` only.
- Every API request needs a random per-run token, and the `Host` header must match the local address and port.
- Git is called without a shell. Commit text never reaches a command line.
- Before every rewrite, the old branch tip is saved as `refs/git-retcon/backup-<time>`.

## Supported versions

Only the latest release gets fixes.
