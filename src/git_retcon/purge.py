"""Purge: remove files from the whole branch history, find what to remove, untrack, finish."""
import fnmatch, shlex

from .engine import run_rewrite, tree_of
from .repo import git, gits, in_progress, list_backups, rewrite_refs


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
        self.blobs, self.by_content = set(), set()    # content ids to remove wherever they sit; paths removed only for that

    def entries(self, sha, recursive=False):
        out = git("ls-tree", "-z", *(["-r"] if recursive else []), sha).split(b"\0")
        for rec in out:
            if rec:
                meta, _, name = rec.partition(b"\t")
                mode, kind, osha = meta.decode().split(" ")
                yield mode, kind, osha, name.decode("utf-8", "surrogateescape")

    def collect(self, roots):
        """Blob ids the path rules remove anywhere in these root trees, minus the empty file (it is the same
        content in every empty file, so matching on it would take far too much). Sets `self.blobs`, which
        makes strip() also remove any other path that holds one of them (renamed or copied files)."""
        empty = gits("hash-object", "--stdin", input=b"")
        blobs, seen = set(), set()

        def whole(tree):                              # every file under a removed folder
            if (tree, "*") not in seen:
                seen.add((tree, "*"))
                for _, kind, osha, _ in self.entries(tree, recursive=True):
                    if kind == "blob":
                        blobs.add(osha)

        def walk(tree, base):
            if (tree, base) in seen:
                return
            seen.add((tree, base))
            for _, kind, osha, name in self.entries(tree):
                path = base + name
                if self.t.matches(path, name, kind):
                    whole(osha) if kind == "tree" else blobs.add(osha) if kind == "blob" else None
                elif kind == "tree" and self.t.descend(path):
                    walk(osha, path + "/")

        for root in roots:
            walk(root, "")
        self.blobs = blobs - {empty}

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
                if kind == "blob" and osha in self.blobs:
                    removed += 1
                    self.found.add(path)
                    self.by_content.add(path)
                    continue
                if kind == "tree" and (self.blobs or self.t.descend(path)):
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
    """spec: paths, empty ("keep"/"drop"), scope ("branch"/"all"), blobs (also remove copies of the same
    content), untrack. Dry and real runs take the same path through run_rewrite."""
    targets = PurgeTargets(spec.get("paths"))
    empty = spec.get("empty", "keep")
    if empty not in ("keep", "drop"):
        raise ValueError("Empty commits: choose keep or drop")
    scope = spec.get("scope", "branch")
    if scope not in ("branch", "all"):
        raise ValueError("Scope: choose branch or all")
    for flag in ("untrack", "blobs"):
        if not isinstance(spec.get(flag, False), bool):
            raise ValueError(f"{flag.capitalize()} must be true or false")
    everywhere = scope == "all"
    listed = rewrite_refs(everywhere)
    refs = [r for r in listed if r["commit"]]
    tips = "".join(r["commit"] + "\n" for r in refs).encode()
    purger = Purger(targets, dry)
    if spec.get("blobs", False):
        purger.collect(set(gits("log", "--format=%T", "--stdin", input=tips).split()))
    tip_tree = dict(l.split(" ") for l in gits("log", "--no-walk=unsorted", "--format=%H %T", "--stdin", input=tips).splitlines())
    for r in refs:
        if purger.strip(tip_tree[r["commit"]])[0] is None:
            where = "the latest commit" if not everywhere else f"the latest commit of {shortname(r['name'])}"
            raise ValueError(f"That would remove every file from {where}. Narrow the list.")

    def transform(lines, body, _sha=None):
        old = tree_of(lines)
        new, n = purger.root(old)
        if new == old:
            return lines, body, []
        return [("tree " + new) if ln.startswith("tree ") else ln for ln in lines], body, [f"removed {n} path" + ("s" if n != 1 else "")]

    res, _ = run_rewrite(None, transform, dry=dry, prune=empty == "drop", all_refs=everywhere)
    if not res["changed"]:
        raise ValueError("Nothing to do: none of those paths exist in the history" + (" of any branch or tag." if everywhere else " of this branch."))
    found = sorted(purger.found)
    res.update(scope=scope, matched=found[:50], matched_total=len(found),
               by_content=sorted(purger.by_content)[:50], by_content_total=len(purger.by_content),
               other_refs=[] if everywhere else other_refs_with(targets, gits("symbolic-ref", "-q", "HEAD", check=False))[:50],
               gitignore=targets.gitignore_lines(), untrack_cmd=targets.untrack_cmd())
    if everywhere:
        res["skipped_refs"] = [r["name"] for r in listed if not r["commit"]][:50]
    if spec.get("untrack", False) and not dry:
        res["untrack"] = untrack_paths(targets, purger.blobs)
    return res


def shortname(ref):
    return ref[5:].split("/", 1)[-1] if ref.startswith("refs/") else ref


def untrack_paths(targets, blobs=frozenset()):
    """Opt-in, after the history was rewritten: drop the purged paths from the index so git stops
    showing them as staged new files. The files on disk are never touched, and no commit is made.
    Needs the index lock, so it can fail (another git command running); that is reported, not raised,
    because the rewrite has already happened."""
    try:
        listed = git("-c", "core.fsmonitor=false", "ls-files", "-s", "-z").split(b"\0")
        paths = []
        for rec in (x.decode("utf-8", "surrogateescape") for x in listed if x):
            meta, _, p = rec.partition("\t")                     # "<mode> <blob> <stage>\t<path>"
            mode, blob, _ = meta.split(" ")
            if targets.covers(p) or (mode != "160000" and blob in blobs):
                paths.append(p)
        if paths:
            data = b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in paths)
            git("-c", "core.fsmonitor=false", "update-index", "--force-remove", "-z", "--stdin", input=data)
    except ValueError as e:
        return {"done": False, "count": 0, "error": str(e)}
    return {"done": True, "count": len(paths)}


FINISH_PHRASE = "finish purge"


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
