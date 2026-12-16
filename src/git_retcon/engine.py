"""The rewrite engine: replay commits with a transform, keep unchanged hashes, back up, move HEAD.
Everything that changes history goes through run_rewrite()."""
from .repo import git, gits, in_progress, make_backup, upstream_info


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
