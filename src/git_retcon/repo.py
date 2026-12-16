"""Reading the repo: running git, the commit list, repo info, the people list, safety checks, backup refs."""
import os, re, shlex, subprocess, time
from collections import Counter

REPO = "."                       # set once by cli.main(); git() reads it on every call
RS, US = "\x1e", "\x1f"
BACKUP_PREFIX = "refs/git-retcon/backup-"


def git(*args, input=None, check=True):
    p = subprocess.run(["git", "-C", REPO, *args], input=input, capture_output=True)
    if check and p.returncode:
        raise ValueError(p.stderr.decode("utf-8", "replace").strip() or "git failed")
    return p.stdout


def gits(*args, **kw):
    return git(*args, **kw).decode("utf-8", "replace").strip()


def split_date(s):
    d, t, tz = s.split(" ")
    return f"{d}T{t}", tz


def list_commits(skip, limit):
    fmt = US.join(["%H", "%P", "%an", "%ae", "%ai", "%cn", "%ce", "%ci", "%B"]) + RS
    out = git("log", f"--skip={skip}", f"-n{limit}", f"--format={fmt}").decode("utf-8", "replace")
    commits = []
    for rec in out.split(RS):
        rec = rec.strip("\n")
        if not rec:
            continue
        h, p, an, ae, ad, cn, ce, cd, msg = rec.split(US, 8)
        ad, atz = split_date(ad)
        cd, ctz = split_date(cd)
        commits.append({
            "sha": h, "parents": p.split(), "message": msg.strip("\n"),
            "author": {"name": an, "email": ae, "date": ad, "tz": atz},
            "committer": {"name": cn, "email": ce, "date": cd, "tz": ctz},
        })
    return commits


SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


def commit_sha(x):
    """Client-supplied commit id -> full sha. Only hex ids are accepted, so nothing
    from the browser can ever be read by git as an option or a revision expression."""
    x = str(x).strip().lower()
    if not SHA.match(x):
        raise ValueError("Invalid commit id")
    return gits("rev-parse", "--verify", x + "^{commit}")


def upstream_info():
    up = gits("rev-parse", "--abbrev-ref", "@{upstream}", check=False)
    if up and "/" in up:
        remote, branch = up.split("/", 1)
    else:
        remote, branch = "origin", gits("rev-parse", "--abbrev-ref", "HEAD")
    return up, f"git push --force-with-lease {shlex.quote(remote)} {shlex.quote(branch)}"


def in_progress():
    """Name of a git operation that is mid-way (moving HEAD then would confuse it), or None."""
    gd = gits("rev-parse", "--absolute-git-dir")
    for name, label in (("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge"),
                        ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"), ("BISECT_LOG", "bisect")):
        if os.path.exists(os.path.join(gd, name)):
            return label
    return None


def is_dirty():
    return bool(gits("--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain", "-uno", check=False))


def make_backup(head):
    """Create refs/git-retcon/backup-<time>[-n] pointing at head. Never overwrites an
    existing backup, and confirms the ref really exists before the caller moves anything."""
    base = BACKUP_PREFIX + time.strftime("%Y%m%d-%H%M%S")
    for n in range(100):
        ref = base if n == 0 else f"{base}-{n}"
        try:
            git("update-ref", ref, head, "") 
        except ValueError:
            continue
        if gits("rev-parse", "--verify", ref) != head:
            raise ValueError("Could not confirm the backup; nothing was changed.")
        return ref
    raise ValueError("Could not create a backup ref; nothing was changed.")


def list_backups():
    refs = gits("for-each-ref", "--format=%(refname)", "refs/git-retcon/").splitlines()
    return [r for r in refs if r.startswith(BACKUP_PREFIX)]


def people():
    c = Counter()
    for fmt in ("%an%x1f%ae", "%cn%x1f%ce"):
        for l in gits("log", f"--format={fmt}").splitlines():
            n, _, e = l.partition(US)
            c[(n, e)] += 1
    return [{"name": n, "email": e, "count": k} for (n, e), k in c.most_common()]


def repo_info():
    root = gits("rev-parse", "--show-toplevel")
    try:
        branch = gits("symbolic-ref", "--short", "HEAD")
    except ValueError:
        branch = "detached HEAD"
    ident = {"name": gits("config", "user.name", check=False), "email": gits("config", "user.email", check=False)}
    return {"root": root, "name": os.path.basename(root), "branch": branch,
            "total": int(gits("rev-list", "--count", "HEAD")), "identity": ident,
            "busy": in_progress(), "dirty": is_dirty(), "backups": len(list_backups())}
