"""The rewrite engine: replay commits with a transform, keep unchanged hashes, back up, move HEAD.
Everything that changes history goes through run_rewrite()."""
import re, shlex
from collections import deque

from .repo import (delete_refs, git, gits, in_progress, make_backups, push_all_cmds, rewrite_refs,
                   upstream_info, upstream_parts)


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


TAG_SIG = re.compile(r"^-----BEGIN (PGP SIGNATURE|SSH SIGNATURE|SIGNED MESSAGE)-----$", re.M)


def drop_tag_sig(msg):
    """Remove the signature block that ends an annotated tag's message (it would be invalid after a rewrite)."""
    found = list(TAG_SIG.finditer(msg))
    if found and msg[found[-1].start():].rstrip().endswith(f"-----END {found[-1].group(1)}-----"):
        return msg[:found[-1].start()]
    return msg


def retag(obj, new, dry, memo):
    """The id an annotated tag object gets once the commits are rewritten: the same tag (name, tagger,
    message) pointing at the new commit, without its signature. Tags of tags are followed. A tag whose
    target did not change keeps its id; a tag on a tree or blob is left alone."""
    if obj in memo:
        return memo[obj]
    head, sep, msg = git("cat-file", "tag", obj).decode("utf-8", "surrogateescape").partition("\n\n")
    lines = head.split("\n")
    target = next(ln[7:] for ln in lines if ln.startswith("object "))
    kind = next(ln[5:] for ln in lines if ln.startswith("type "))
    moved = new.get(target, target) if kind == "commit" else retag(target, new, dry, memo) if kind == "tag" else target
    if moved == target:
        memo[obj] = obj
    elif dry:
        memo[obj] = "~" + obj
    else:
        lines = ["object " + moved if ln.startswith("object ") else ln for ln in lines]
        data = ("\n".join(lines) + sep + drop_tag_sig(msg)).encode("utf-8", "surrogateescape")
        memo[obj] = gits("hash-object", "-t", "tag", "-w", "--stdin", input=data)
    return memo[obj]


def tree_of(lines):
    """The tree id in a commit's header lines."""
    return next(ln[5:] for ln in lines if ln.startswith("tree "))


def run_rewrite(selected, transform, dry=False, require=False, prune=False, all_refs=False):
    """Apply transform(header_lines, body) -> (lines, body, notes) to the selected commits
    (None = every commit) and replay everything after them. Unchanged commits keep their hash.

    prune=True (only with selected=None) also drops single-parent commits that the transform
    left with the same tree as their parent, when they didn't before: children are reattached to
    the grandparent. Merges and the root commit are never dropped.

    all_refs=True (only with selected=None) rewrites every local branch and tag in one go, using one
    shared old->new map so the refs stay consistent with each other. Annotated tags are re-created
    pointing at the new commits. Every ref that moves gets its own backup, and all refs are updated in a
    single transaction: either all of them move or none does."""
    busy = in_progress()
    if busy:
        raise ValueError(f"A {busy} is in progress in this repo. Finish or abort it first.")
    if (prune or all_refs) and selected is not None:
        raise ValueError("prune and all_refs need every commit to be selected")
    head = gits("rev-parse", "HEAD")
    refs = rewrite_refs(all_refs)
    tips = "".join(c + "\n" for c in sorted({r["commit"] for r in refs if r["commit"]}))
    rows = [l.split() for l in gits("rev-list", "--reverse", "--topo-order", "--parents", "--stdin", input=tips.encode()).splitlines()]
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

    moves = plan_moves(refs, new, dry)
    up, cmd = upstream_info()
    if all_refs:
        on_remote = set(gits("rev-list", "--remotes").split()) if changed else set()
    else:
        on_remote = set(gits("rev-list", up).split()) if up and changed else set()
    res = {"changed": len(changed), "total": len(rows), "items": changed[:60],
           "rewritten": sum(1 for c in new if new[c] != c),
           "pushed": any(c["sha"] in on_remote for c in changed), "push_cmd": cmd}
    if prune:
        res["dropped"] = len(dropped)
        res["dropped_items"] = dropped[:60]
    if all_refs:
        res.update(ref_impact(refs, moves, rows, new))
        res["push_cmds"] = push_all_cmds(upstream_parts()[1])
    if not dry and changed and moves:
        res.update(apply_moves(moves, head, all_refs))
    return res, new


def plan_moves(refs, new, dry):
    """[{name, old, new}] for the refs whose target changes."""
    memo, moves = {}, []
    for r in refs:
        if new.get(r["commit"], r["commit"]) == r["commit"]:
            continue                                  # the commit it ends at is unchanged, so is the tag
        target = new[r["commit"]] if r["obj"] == r["commit"] else retag(r["obj"], new, dry, memo)
        if target != r["obj"]:
            moves.append({"name": r["name"], "old": r["obj"], "new": target})
    return moves


def ref_impact(refs, moves, rows, new):
    """What an all-refs rewrite does to each ref: whether it moves and how many rewritten commits lie in its
    history (found from the parent links already in memory, no extra git calls). Moved refs come first."""
    parents = {c: ps for c, *ps in rows}
    moved = {m["name"] for m in moves}
    out = []
    for r in sorted(refs, key=lambda r: (r["name"] not in moved, r["name"])):
        count = 0
        if r["name"] in moved:
            seen, todo = {r["commit"]}, deque([r["commit"]])
            while todo:
                c = todo.popleft()
                count += new[c] != c
                for p in parents[c]:
                    if p not in seen:
                        seen.add(p)
                        todo.append(p)
        out.append({"ref": r["name"], "moves": r["name"] in moved, "commits": count,
                    "annotated": r["obj"] != r["commit"]})
    return {"refs": out[:60], "refs_total": len(out), "refs_moved": len(moved)}


def apply_moves(moves, head, detail):
    """Back up every moving ref, then move them all in one transaction (compare-and-swap on the old value).
    If that fails nothing has moved and the backups made for it are removed again. `detail` (all-refs mode)
    adds the per-ref backups and the undo commands to the result."""
    here = gits("symbolic-ref", "-q", "HEAD", check=False)              # the branch HEAD is on, if any
    primary = lambda name: name in ("HEAD", here)                       # its backup is the main one
    backup, mirrors = make_backups(head, [(m["name"], m["old"]) for m in moves if not primary(m["name"])])
    try:
        git("update-ref", "-m", "git-retcon: edit commits", "--stdin",
            input="".join(f"update {m['name']} {m['new']} {m['old']}\n" for m in moves).encode())
    except ValueError:
        delete_refs([backup, *mirrors.values()])
        raise
    if not detail:
        return {"backup": backup}
    backups = [{"ref": m["name"], "backup": backup if primary(m["name"]) else mirrors[m["name"]]} for m in moves]
    q = shlex.quote                                   # ref names can hold anything a shell would act on
    undo = [f"git reset --hard {q(b['backup'])}" if primary(b["ref"]) else f"git update-ref {q(b['ref'])} {q(b['backup'])}"
            for b in backups]
    return {"backup": backup, "backups": backups[:60], "backups_total": len(backups), "undo": undo[:60]}
