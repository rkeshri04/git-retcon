"""git-retcon: browse a repo's commits and edit message, author, committer and dates.

Run it inside (or point it at) a git repository:

    git-retcon                  # current folder
    git-retcon ~/code/app       # another folder
    git-retcon --port 8765 --no-open
    python3 -m git_retcon       # from a source checkout

Editing rewrites the chosen commit and every commit after it on the current
branch. The previous tip is saved as refs/git-retcon/backup-<time> first.
Python 3.8+, standard library only. The page is index.html + style.css next to this file.
"""
import argparse, fnmatch, json, os, random, re, secrets, shlex, socketserver, subprocess, sys, threading, time, webbrowser
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__

REPO = "."
TOKEN = secrets.token_urlsafe(32)
PORT = 0
LOCK = threading.Lock()
RS, US = "\x1e", "\x1f"
HERE = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------- git helpers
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


def to_raw(who, label):
    """{'name','email','date','tz'} -> 'Name <email> epoch +tz' for a commit header."""
    name, email = who["name"].strip(), who["email"].strip()
    if not name or not email:
        raise ValueError(f"{label}: name and email are required")
    for bad in "<>\n":
        if bad in name or bad in email:
            raise ValueError(f"{label}: name/email can't contain < > or line breaks")
    tz = who["tz"].strip().replace(":", "")
    if len(tz) != 5 or tz[0] not in "+-" or not tz[1:].isdigit() or int(tz[3:]) > 59:
        raise ValueError(f"{label}: timezone must look like +0530 or -0800")
    try:
        naive = datetime.strptime(who["date"].strip(), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        try:
            naive = datetime.strptime(who["date"].strip(), "%Y-%m-%dT%H:%M")
        except ValueError:
            raise ValueError(f"{label}: invalid date")
    off = timedelta(hours=int(tz[1:3]), minutes=int(tz[3:]))
    if tz[0] == "-":
        off = -off
    epoch = int((naive - off).replace(tzinfo=timezone.utc).timestamp())
    return f"{name} <{email}> {epoch} {tz}"


def check_ident(name, email, label):
    for bad in "<>\n":
        if bad in name or bad in email:
            raise ValueError(f"{label}: name/email can't contain < > or line breaks")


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
    base = "refs/git-retcon/backup-" + time.strftime("%Y%m%d-%H%M%S")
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


def drop_sig(lines):
    """Remove a gpgsig header (it would be invalid after a rewrite)."""
    out, skip = [], False
    for ln in lines:
        if skip:
            if ln.startswith(" "):
                continue
            skip = False
        if ln.startswith("gpgsig"):
            skip = True
            continue
        out.append(ln)
    return out


def tree_of(lines):
    """The tree id in a commit's header lines."""
    return next(ln[5:] for ln in lines if ln.startswith("tree "))


def run_rewrite(selected, transform, dry=False, require=False, prune=False):
    """Apply transform(header_lines, body) -> (lines, body, notes) to the selected commits
    (None = every commit) and replay everything after them. Unchanged commits keep their hash.

    prune=True (only with selected=None) also drops single-parent commits that the transform
    left with the same tree as their parent, when they didn't before: children are reattached to
    the grandparent. Merges and the root commit are never dropped."""
    busy = in_progress()
    if busy:
        raise ValueError(f"A {busy} is in progress in this repo. Finish or abort it first.")
    if prune and selected is not None:
        raise ValueError("prune needs every commit to be selected")
    head = gits("rev-parse", "HEAD")
    rows = [l.split() for l in gits("rev-list", "--reverse", "--topo-order", "--parents", head).splitlines()]
    if selected is not None and require and not selected <= {r[0] for r in rows}:
        raise ValueError("That commit isn't on the current branch.")
    new, changed, dropped = {}, [], []
    old_tree, new_tree = {}, {}                       # by original sha; only filled when pruning
    for c, *ps in rows:
        np_ = [new[p] for p in ps]
        sel = selected is None or c in selected
        if not sel and np_ == ps:
            new[c] = c
            continue
        if dry and not sel:
            new[c] = "~" + c
            continue
        raw = git("cat-file", "commit", c).decode("utf-8", "surrogateescape")
        header, _, body = raw.partition("\n\n")
        lines, notes, item = header.split("\n"), [], None
        if prune:
            old_tree[c] = tree_of(lines)
        if sel:
            lines, body, notes = transform(lines, body, c)
            if notes:
                item = {"sha": c, "subject": body.split("\n", 1)[0], "notes": notes}
                changed.append(item)
        if prune:
            new_tree[c] = tree_of(lines)
            if len(ps) == 1 and new_tree[c] == new_tree[ps[0]] and old_tree[c] != old_tree[ps[0]]:
                if item is None:
                    item = {"sha": c, "subject": body.split("\n", 1)[0], "notes": []}
                    changed.append(item)
                item["notes"].append("dropped, now empty")
                dropped.append(item)
                new[c] = new[ps[0]]
                continue
        if not notes and np_ == ps:
            new[c] = c
            continue
        if dry:
            new[c] = "~" + c
            continue
        out, k, seen = [], 0, set()
        for ln in drop_sig(lines):
            if ln.startswith("parent "):
                parent, k = np_[k], k + 1
                if parent in seen:                  # two parents collapsed into one after a drop
                    continue
                seen.add(parent)
                ln = "parent " + parent
            out.append(ln)
        data = ("\n".join(out) + "\n\n" + body).encode("utf-8", "surrogateescape")
        new[c] = gits("hash-object", "-t", "commit", "-w", "--stdin", input=data)

    up, cmd = upstream_info()
    on_remote = set(gits("rev-list", up).split()) if up and changed else set()
    res = {"changed": len(changed), "total": len(rows), "items": changed[:60],
           "rewritten": sum(1 for c in new if new[c] != c),
           "pushed": any(c["sha"] in on_remote for c in changed), "push_cmd": cmd}
    if prune:
        res["dropped"] = len(dropped)
        res["dropped_items"] = dropped[:60]
    if not dry and changed:
        backup = make_backup(head)
        git("update-ref", "-m", "git-retcon: edit commits", "HEAD", new[head], head)
        res["backup"] = backup
    return res, new


def rewrite(sha, edit):
    sha = commit_sha(sha)
    author = to_raw(edit["author"], "Author")
    committer = to_raw(edit["committer"], "Committer")
    message = edit["message"].replace("\r\n", "\n").strip("\n")
    if not message.strip():
        raise ValueError("Commit message can't be empty")

    def transform(lines, body, _sha=None):
        notes, out = [], []
        for ln in lines:
            for role, val in (("author", author), ("committer", committer)):
                if ln.startswith(role + " "):
                    if ln != f"{role} {val}":
                        notes.append(role)
                    ln = f"{role} {val}"
            out.append(ln)
        if message + "\n" != body:
            notes.append("message")
        return out, message + "\n", notes

    res, new = run_rewrite({sha}, transform, require=True)
    res["new_sha"] = new[sha]
    return res


IDENT = re.compile(r"^(author|committer) (.*) <([^>]*)> (\d+ [+-]\d{4})$")


def line_matcher(text):
    """One pattern per line: plain text = case-insensitive 'line contains'; /regex/ = regex."""
    tests = []
    for p in (x.strip() for x in text.splitlines()):
        if not p:
            continue
        if len(p) > 2 and p[0] == "/" and p[-1] == "/":
            try:
                rx = re.compile(p[1:-1], re.I)
            except re.error as e:
                raise ValueError(f"Bad pattern {p}: {e}")
            tests.append(lambda l, rx=rx: bool(rx.search(l)))
        else:
            tests.append(lambda l, q=p.lower(): q in l.lower())
    return lambda line: any(t(line) for t in tests), bool(tests)


def parse_tz(tz, label):
    tz = (tz or "").strip().replace(":", "")
    if len(tz) != 5 or tz[0] not in "+-" or not tz[1:].isdigit() or int(tz[3:]) > 59:
        raise ValueError(f"{label}: timezone must look like +0530 or -0800")
    off = timedelta(hours=int(tz[1:3]), minutes=int(tz[3:]))
    return tz, (-off if tz[0] == "-" else off)


def parse_dt(v, label):
    for f in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime((v or "").strip(), f)
        except ValueError:
            pass
    raise ValueError(f"{label}: pick a date and time")


def make_schedule(n, d):
    """n increasing timestamps inside [start, end], only in working hours, >= gap apart.
    Random points are drawn in 'working time' (nights/weekends squeezed out), then spread
    by the gap, so the minimum spacing always holds. Same seed -> same result."""
    tz, off = parse_tz(d.get("tz"), "Dates")
    start, end = parse_dt(d.get("start"), "Start"), parse_dt(d.get("end"), "End")
    try:
        hs = datetime.strptime(d.get("from", "09:00"), "%H:%M").time()
        he = datetime.strptime(d.get("to", "18:00"), "%H:%M").time()
    except ValueError:
        raise ValueError("Working hours: pick a start and end time")
    if end <= start:
        raise ValueError("End must be after start")
    if he <= hs:
        raise ValueError("Working hours must end after they start")
    gap = max(1, int(d.get("gap") or 60))
    epoch0 = datetime(1970, 1, 1)
    ts = lambda x: int((x - epoch0).total_seconds())
    wins, day = [], start.date()
    while day <= end.date():
        if not (d.get("weekdays") and day.weekday() >= 5):
            a, b = max(datetime.combine(day, hs), start), min(datetime.combine(day, he), end)
            if b > a:
                wins.append((ts(a), ts(b)))
        day += timedelta(days=1)
    total = sum(b - a for a, b in wins)
    free = total - (n - 1) * gap
    if free < 0:
        need = (n - 1) * gap
        raise ValueError(f"Not enough working time: {n} commits {gap // 60} min apart need about "
                         f"{need // 3600}h {need % 3600 // 60}m, but the range only has {total // 3600}h {total % 3600 // 60}m. "
                         "Widen the range, shorten the gap, or allow weekends.")
    rng = random.Random(d.get("seed"))
    xs = sorted(rng.randint(0, free) for _ in range(n))
    out, k, base = [], 0, 0
    for i, x in enumerate(xs):
        x += i * gap
        while k < len(wins) - 1 and x > base + wins[k][1] - wins[k][0]:
            base += wins[k][1] - wins[k][0]
            k += 1
        a = wins[k][0]
        out.append((a + (x - base)) - int(off.total_seconds()))
    return out, tz


def batch(spec, dry):
    rules = {}
    for role in ("author", "committer"):
        r = spec.get(role) or {}
        name, email = (r.get("name") or "").strip(), (r.get("email") or "").strip()
        check_ident(name, email, role.title())
        if name or email:
            rules[role] = (name, email)
    drop, has_drop = line_matcher(spec.get("remove") or "")
    if not rules and not has_drop and not spec.get("dates"):
        raise ValueError("Nothing to do: set an author, a committer, lines to remove, or spread the dates.")
    only = ((spec.get("match") or {}).get("email") or "").strip().lower()
    selected = None
    if spec.get("scope") == "selected":
        selected = {commit_sha(x) for x in spec.get("shas", [])}

    sched = {}
    dspec = spec.get("dates")
    if dspec:
        head = gits("rev-parse", "HEAD")
        order = [c for c in gits("rev-list", "--reverse", "--topo-order", head).split()
                 if selected is None or c in selected]
        stamps, dtz = make_schedule(len(order), dspec)
        sched = dict(zip(order, stamps))
    also_committer = bool(dspec and dspec.get("committer"))

    def transform(lines, body, sha=None):
        notes, out = [], []
        for ln in lines:
            m = IDENT.match(ln)
            if m:
                role, name, email, tail = m.groups()
                if role in rules and (not only or email.lower() == only):
                    nn, ne = rules[role][0] or name, rules[role][1] or email
                    if (nn, ne) != (name, email):
                        name, email = nn, ne
                        notes.append(role)
                if sha in sched and (role == "author" or also_committer):
                    tail2 = f"{sched[sha]} {dtz}"
                    if tail2 != tail:
                        tail = tail2
                        label = "date → " + (datetime(1970, 1, 1) + timedelta(seconds=sched[sha] + parse_tz(dtz, "")[1].total_seconds())).strftime("%b %d %H:%M:%S")
                        if not any(x.startswith("date") for x in notes):
                            notes.append(label)
                ln = f"{role} {name} <{email}> {tail}"
            out.append(ln)
        if has_drop:
            src = body.split("\n")
            kept = [l for l in src if not drop(l)]
            if len(kept) != len(src):
                res = []
                for l in kept:                 # tidy blank lines left behind
                    if not l.strip() and res and not res[-1].strip():
                        continue
                    res.append(l)
                while res and not res[-1].strip():
                    res.pop()
                if res and res[0].strip():
                    body = "\n".join(res) + "\n"
                    notes.append(f"removed {len(src) - len(kept)} line" + ("s" if len(src) - len(kept) > 1 else ""))
        return out, body, notes

    return run_rewrite(selected, transform, dry=dry)[0]


MAX_PURGE_PATHS = 100


class PurgeTargets:
    """What to remove, parsed from the user's list. One path per entry:
      config/secrets.env   an exact path (a file, or a whole directory)
      build/               a directory (trailing slash)
      *.pem                a file name pattern, matched against names anywhere in the tree
    Matching happens here, on `git ls-tree` output. Nothing from the user is a git pathspec."""

    def __init__(self, raw):
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            raise ValueError("Paths must be a list of text lines")
        items = [x.strip() for x in raw if x.strip()]
        if not items:
            raise ValueError("Enter at least one path to remove")
        if len(items) > MAX_PURGE_PATHS:
            raise ValueError(f"Too many paths ({len(items)}). The limit is {MAX_PURGE_PATHS} per purge.")
        self.items, self.files, self.dirs, self.globs, self.prefixes = items, set(), set(), [], set()
        for it in items:
            self._add(it)

    def _add(self, it):
        if len(it) > 4096 or "\0" in it or "\n" in it or "\\" in it:
            raise ValueError(f"Not a valid path: {it[:60]!r}. Use forward slashes and no control characters.")
        if it.startswith("/"):
            raise ValueError(f"{it}: paths are relative to the repo root, without a leading slash")
        is_dir = it.endswith("/")
        parts = it.rstrip("/").split("/")
        if not it.rstrip("/") or any(p in ("", ".", "..") for p in parts):
            raise ValueError(f"{it}: not a valid path (no '.', '..' or empty parts)")
        if any(ch in it for ch in "*?["):
            if len(parts) > 1 or is_dir:
                raise ValueError(f"{it}: patterns match file names only, so they can't contain '/'. "
                                 "Use a plain path or a folder for anything else.")
            self.globs.append(it)
            return
        (self.dirs if is_dir else self.files).add("/".join(parts))
        for i in range(1, len(parts)):
            self.prefixes.add("/".join(parts[:i]))

    def matches(self, path, name, kind):
        """kind is the ls-tree object type: blob, tree, or commit (a submodule)."""
        if path in self.files or (path in self.dirs and kind != "blob"):
            return True
        return kind != "tree" and any(fnmatch.fnmatchcase(name, g) for g in self.globs)

    def descend(self, path):
        return bool(self.globs) or path in self.prefixes

    def covers(self, path):
        """True if a file at `path` (as listed by `git ls-files`) is one the purge removes."""
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            here = "/".join(parts[:i])
            if here in self.files or (i < len(parts) and here in self.dirs):
                return True
        return any(fnmatch.fnmatchcase(parts[-1], g) for g in self.globs)

    def gitignore_lines(self):
        """The .gitignore lines that keep the purged paths from being added again."""
        out = []
        for it in self.items:
            if any(ch in it for ch in "*?["):
                line = ("\\" + it) if it[0] in "#!" else it
            else:
                line = "/" + it
            if line not in out:
                out.append(line)
        return out

    def untrack_cmd(self):
        return "git rm -r --cached --ignore-unmatch -- " + " ".join(shlex.quote(x) for x in self.pathspecs())

    def pathspecs(self):
        """Pathspecs for `git rev-list`, with magic spelled out so the text is never interpreted."""
        return [":(literal)" + x for x in sorted(self.files | self.dirs)] + [":(glob)**/" + g for g in self.globs]


class Purger:
    """Rewrites trees so they no longer hold the targets. Plumbing only: `ls-tree` to read,
    `hash-object -t tree` to build (written only when not dry, so a preview leaves no objects).
    Each distinct (tree, location) is processed once, however many commits share it."""

    def __init__(self, targets, dry):
        self.t, self.dry, self.memo, self.found = targets, dry, {}, set()

    def entries(self, sha):
        out = git("ls-tree", "-z", sha).split(b"\0")
        for rec in out:
            if rec:
                meta, _, name = rec.partition(b"\t")
                mode, kind, osha = meta.decode().split(" ")
                yield mode, kind, osha, name.decode("utf-8", "surrogateescape")

    def build(self, kept):
        data = b"".join(m.lstrip("0").encode() + b" " + n.encode("utf-8", "surrogateescape") + b"\0" + bytes.fromhex(h)
                        for m, n, h in kept)
        args = ["hash-object", "--literally", "-t", "tree", "--stdin"] + ([] if self.dry else ["-w"])
        return gits(*args, input=data)

    def strip(self, sha, base=""):
        """(new tree id, number of entries removed). The id is None if nothing is left."""
        key = (sha, base)
        if key not in self.memo:
            kept, removed = [], 0
            for mode, kind, osha, name in self.entries(sha):
                path = base + name
                if self.t.matches(path, name, kind):
                    removed += 1
                    self.found.add(path + "/" if kind == "tree" else path)
                    continue
                if kind == "tree" and self.t.descend(path):
                    child, n = self.strip(osha, path + "/")
                    removed += n
                    if n and child is None:
                        continue                    # the directory is empty now: leave it out
                    osha = child or osha
                kept.append((mode, name, osha))
            if not removed:
                self.memo[key] = (sha, 0)
            else:
                self.memo[key] = (self.build(kept) if kept else None, removed)
        return self.memo[key]

    def root(self, sha):
        """Like strip() for a commit's top-level tree: an emptied tree is the empty tree."""
        new, n = self.strip(sha)
        return (new if new else self.build([])), n


def other_refs_with(targets, exclude):
    """Local branches and tags other than `exclude` whose history ever held a target."""
    refs = [r for r in gits("for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags").splitlines() if r != exclude]
    return [r for r in refs if gits("rev-list", "-n1", r, "--", *targets.pathspecs())]


def purge(spec, dry):
    targets = PurgeTargets(spec.get("paths"))
    empty = spec.get("empty", "keep")
    if empty not in ("keep", "drop"):
        raise ValueError("Empty commits: choose keep or drop")
    untrack = spec.get("untrack", False)
    if not isinstance(untrack, bool):
        raise ValueError("Untrack must be true or false")
    purger = Purger(targets, dry)
    if purger.strip(gits("rev-parse", "HEAD^{tree}"))[0] is None:
        raise ValueError("That would remove every file from the latest commit. Narrow the list.")

    def transform(lines, body, _sha=None):
        old = tree_of(lines)
        new, n = purger.root(old)
        if new == old:
            return lines, body, []
        return [("tree " + new) if ln.startswith("tree ") else ln for ln in lines], body, [f"removed {n} path" + ("s" if n != 1 else "")]

    res, _ = run_rewrite(None, transform, dry=dry, prune=empty == "drop")
    if not res["changed"]:
        raise ValueError("Nothing to do: none of those paths exist in this branch's history.")
    found = sorted(purger.found)
    res.update(matched=found[:50], matched_total=len(found),
               other_refs=other_refs_with(targets, gits("symbolic-ref", "-q", "HEAD", check=False))[:50],
               gitignore=targets.gitignore_lines(), untrack_cmd=targets.untrack_cmd())
    if untrack and not dry:
        res["untrack"] = untrack_paths(targets)
    return res


def untrack_paths(targets):
    """Opt-in, after the history was rewritten: drop the purged paths from the index so git stops
    showing them as staged new files. The files on disk are never touched, and no commit is made.
    Needs the index lock, so it can fail (another git command running); that is reported, not raised,
    because the rewrite has already happened."""
    try:
        listed = git("-c", "core.fsmonitor=false", "ls-files", "-z").split(b"\0")
        paths = [p for p in (x.decode("utf-8", "surrogateescape") for x in listed if x) if targets.covers(p)]
        if paths:
            data = b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in paths)
            git("-c", "core.fsmonitor=false", "update-index", "--force-remove", "-z", "--stdin", input=data)
    except ValueError as e:
        return {"done": False, "count": 0, "error": str(e)}
    return {"done": True, "count": len(paths)}


BACKUP_PREFIX = "refs/git-retcon/backup-"
FINISH_PHRASE = "finish purge"


def list_backups():
    refs = gits("for-each-ref", "--format=%(refname)", "refs/git-retcon/").splitlines()
    return [r for r in refs if r.startswith(BACKUP_PREFIX)]


def finish_purge(spec):
    """Make a purge permanent: delete every backup ref, expire all reflogs, prune unreachable objects.
    Irreversible, so the caller must send the typed phrase. Objects still reachable from anything else
    (other branches, tags, stashes, remote-tracking refs, the index) are kept; `staged` reports how many
    index entries differ from HEAD, because those keep their content alive."""
    if str(spec.get("confirm") or "").strip() != FINISH_PHRASE:
        raise ValueError(f'Type "{FINISH_PHRASE}" to confirm. This cannot be undone.')
    busy = in_progress()
    if busy:
        raise ValueError(f"A {busy} is in progress in this repo. Finish or abort it first.")
    backups = list_backups()
    staged = len([x for x in git("-c", "core.fsmonitor=false", "--no-optional-locks", "diff", "--cached", "--name-only", "-z", check=False).split(b"\0") if x])
    if backups:
        git("update-ref", "--stdin", input="".join(f"delete {r}\n" for r in backups).encode())   # all or none
    git("reflog", "expire", "--expire=now", "--all")
    git("gc", "--prune=now", "-q")
    return {"deleted": len(backups), "staged": staged}


MAX_FILES = 200


def history_files(query):
    """Paths that ever existed on the current branch, for the purge pane's search: each with the number
    of commits that changed it and the largest size it ever had. Read-only. The text only filters the
    result in Python; it never reaches git."""
    q = str(query or "").strip().lower()
    if len(q) > 200:
        raise ValueError("Search text is too long")
    out = git("-c", "log.showRoot=true", "log", "-z", "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff",
              "--format=%x01", "HEAD", "--").decode("utf-8", "surrogateescape")
    seen = {}                                     # path -> [commits that touched it, blob ids it had]
    for chunk in out.split("\x01")[1:]:
        toks, i = chunk.split("\0"), 0
        while i + 1 < len(toks):
            meta = toks[i].lstrip("\n")
            if not meta.startswith(":"):
                i += 1
                continue
            src_mode, dst_mode, _, blob, status = meta[1:].split(" ")[:5]
            path, i = toks[i + 1], i + 2
            if "160000" in (src_mode, dst_mode) or (q and q not in path.lower()):
                continue                          # submodules have no size; the rest doesn't match
            entry = seen.setdefault(path, [0, set()])
            entry[0] += 1
            if status != "D":
                entry[1].add(blob)
    blobs = sorted(set().union(*(e[1] for e in seen.values())))
    sizes = {}
    if blobs:
        lines = git("cat-file", "--batch-check=%(objectsize)", input=("\n".join(blobs) + "\n").encode()).decode().splitlines()
        sizes = {b: int(n) for b, n in zip(blobs, lines) if n.isdigit()}
    rows = [{"path": p, "commits": e[0], "size": max((sizes.get(b, 0) for b in e[1]), default=0)} for p, e in seen.items()]
    rows.sort(key=lambda r: (-r["size"], r["path"]))
    return {"files": rows[:MAX_FILES], "total": len(rows)}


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


# --------------------------------------------------------------------- server
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def read_asset(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(data)

    def json(self, code, obj):
        self.send(code, json.dumps(obj))

    def local_ok(self):  # blocks DNS-rebinding and cross-site requests
        return (self.headers.get("Host") or "").lower() in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def authed(self):
        return secrets.compare_digest((self.headers.get("X-Token") or "").encode(), TOKEN.encode())

    def do_GET(self):
        if not self.local_ok():
            return self.json(403, {"error": "forbidden"})
        u = urlparse(self.path)
        try:
            if u.path == "/":
                return self.send(200, read_asset("index.html").replace("__TOKEN__", TOKEN), "text/html")
            if u.path == "/style.css":
                return self.send(200, read_asset("style.css"), "text/css")
            if not self.authed():
                return self.json(403, {"error": "forbidden"})
            if u.path == "/api/info":
                return self.json(200, repo_info())
            if u.path == "/api/people":
                return self.json(200, {"people": people()})
            if u.path == "/api/files":
                return self.json(200, history_files(parse_qs(u.query).get("q", [""])[0]))
            if u.path == "/api/commits":
                q = parse_qs(u.query)
                skip = max(0, int(q.get("skip", ["0"])[0]))
                limit = min(500, max(1, int(q.get("limit", ["10"])[0])))
                return self.json(200, {"commits": list_commits(skip, limit)})
            self.json(404, {"error": "not found"})
        except Exception as e:
            self.json(400, {"error": str(e)})

    def do_POST(self):
        if not self.local_ok() or not self.authed():
            return self.json(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            if not 0 <= n <= 1_000_000:
                return self.json(413, {"error": "request too large"})
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path not in ("/api/edit", "/api/batch", "/api/purge", "/api/finish"):
                return self.json(404, {"error": "not found"})
            with LOCK:
                if self.path == "/api/batch":
                    return self.json(200, batch(body, bool(body.get("dry"))))
                if self.path == "/api/purge":
                    return self.json(200, purge(body, bool(body.get("dry"))))
                if self.path == "/api/finish":
                    return self.json(200, finish_purge(body))
                return self.json(200, rewrite(body["sha"], body))
        except Exception as e:
            self.json(400, {"error": str(e)})


class LocalServer(ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def main():
    global REPO, PORT
    ap = argparse.ArgumentParser(description="Browse and edit git commits in a local web UI.")
    ap.add_argument("path", nargs="?", default=".", help="folder containing the repo (default: current)")
    ap.add_argument("--port", type=int, default=0, help="port (default: any free port)")
    ap.add_argument("--version", action="version", version=f"git-retcon {__version__}")
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    a = ap.parse_args()
    REPO = os.path.abspath(a.path)
    try:
        REPO = gits("rev-parse", "--show-toplevel")
        gits("rev-parse", "HEAD")
    except (ValueError, FileNotFoundError):
        sys.exit(f"No git repository with commits found in {os.path.abspath(a.path)}")
    srv = LocalServer(("127.0.0.1", a.port), Handler)
    PORT = srv.server_port
    url = f"http://127.0.0.1:{PORT}/"
    print(f"git-retcon  {REPO}\n  {url}   (Ctrl+C to quit)")
    if not a.no_open:
        threading.Timer(0.4, webbrowser.open, [url]).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()
