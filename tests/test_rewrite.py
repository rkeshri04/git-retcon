"""History rewriting: correctness and safety nets."""
import datetime
import os
import re
import shlex

import pytest

from conftest import GIT_ENV, batch_spec, edit_body, git, make_repo


def shas(repo):
    return git(repo, "rev-list", "--reverse", "HEAD").split()


def trees(repo):
    return [git(repo, "rev-parse", s + "^{tree}") for s in shas(repo)]


def edit(server, c, **over):
    return server.api("POST", "/api/edit", edit_body(c, **over))


def test_edit_changes_only_that_commit_and_descendants(server, repo):
    before, t_before = shas(repo), trees(repo)
    target = server.commits()[2]                      # "third"
    status, r = edit(server, target, message="third edited")
    assert status == 200 and r["changed"] == 1
    after = shas(repo)
    assert after[:2] == before[:2]                    # earlier commits keep their hash
    assert all(a != b for a, b in zip(before[2:], after[2:]))
    assert trees(repo) == t_before                    # file contents never change
    assert git(repo, "log", "--format=%s", "-n3").splitlines()[2] == "third edited"


def test_noop_save_rewrites_nothing(server, repo):
    before = shas(repo)
    status, r = edit(server, server.commits()[1])
    assert status == 200 and r["changed"] == 0 and shas(repo) == before
    assert git(repo, "for-each-ref", "refs/git-retcon") == ""        # and no backup is made


def test_edit_author_and_date_with_timezone(server, repo):
    c = server.commits()[0]
    a = dict(c["author"], name="New Name", email="new@example.com", date="2020-01-02T10:00:00", tz="+0530")
    assert edit(server, c, author=a)[0] == 200
    assert git(repo, "log", "-1", "--format=%an|%ae|%aI") == "New Name|new@example.com|2020-01-02T10:00:00+05:30"


@pytest.mark.parametrize("field,value", [("name", "a<b"), ("email", "a>b"), ("name", ""), ("tz", "0530"), ("date", "nope")])
def test_invalid_identity_is_rejected(server, field, value):
    c = server.commits()[0]
    assert edit(server, c, author=dict(c["author"], **{field: value}))[0] == 400


def test_empty_message_is_rejected(server):
    assert edit(server, server.commits()[0], message="  \n")[0] == 400


def test_backup_restores_original_history(server, repo):
    original = shas(repo)
    edit(server, server.commits()[2], message="changed")
    ref = git(repo, "for-each-ref", "--format=%(refname)", "refs/git-retcon").split()[0]
    git(repo, "reset", "-q", "--hard", ref)
    assert shas(repo) == original


def test_same_second_edits_keep_separate_backups(server, repo):
    for i in range(3):
        edit(server, server.commits()[0], message="again %d" % i)
    refs = git(repo, "for-each-ref", "--format=%(refname)", "refs/git-retcon").split()
    assert len(refs) == 3 and len(set(refs)) == 3
    tips = {git(repo, "rev-parse", r) for r in refs}
    assert len(tips) == 3                              # none was overwritten by a later one


def test_uncommitted_changes_survive(server, repo):
    with open(str(repo / "f.txt"), "a") as f:
        f.write("UNCOMMITTED\n")
    assert server.api("GET", "/api/info")[1]["dirty"] is True
    assert edit(server, server.commits()[2], message="x")[0] == 200
    assert open(str(repo / "f.txt")).read().endswith("UNCOMMITTED\n")
    assert not (repo / ".git" / "index.lock").exists()


@pytest.mark.parametrize("marker,label,is_dir", [("MERGE_HEAD", "merge", False), ("CHERRY_PICK_HEAD", "cherry-pick", False),
                                                  ("REVERT_HEAD", "revert", False), ("BISECT_LOG", "bisect", False),
                                                  ("rebase-merge", "rebase", True), ("rebase-apply", "rebase", True)])
def test_rewrite_blocked_while_git_operation_in_progress(server, repo, marker, label, is_dir):
    p = repo / ".git" / marker
    p.mkdir() if is_dir else p.write_text(git(repo, "rev-parse", "HEAD") + "\n")
    before = shas(repo)
    assert server.api("GET", "/api/info")[1]["busy"] == label
    status, r = edit(server, server.commits()[0], message="blocked")
    assert status == 400 and label in r["error"]
    assert shas(repo) == before
    assert git(repo, "for-each-ref", "refs/git-retcon") == ""


# ---- batch --------------------------------------------------------------------------
def test_batch_dry_run_changes_nothing_and_matches_real_run(server, repo):
    spec = batch_spec(author={"name": "Fixed", "email": "fixed@example.com"}, match={"email": "old@example.com"})
    before = shas(repo)
    status, dry = server.api("POST", "/api/batch", dict(spec, dry=True))
    assert status == 200 and shas(repo) == before and git(repo, "for-each-ref", "refs/git-retcon") == ""
    status, real = server.api("POST", "/api/batch", spec)
    assert status == 200 and real["changed"] == dry["changed"] == 5
    assert set(git(repo, "log", "--format=%an|%ae").splitlines()) == {"Fixed|fixed@example.com"}


def test_batch_match_only_changes_that_person(server, repo):
    c = server.commits()[0]
    edit(server, c, author=dict(c["author"], name="Other", email="other@example.com"))
    spec = batch_spec(author={"name": "Fixed", "email": "fixed@example.com"}, match={"email": "old@example.com"})
    server.api("POST", "/api/batch", spec)
    assert "Other|other@example.com" in git(repo, "log", "--format=%an|%ae")


def test_batch_removes_matching_message_lines(tmp_path):
    from conftest import Server
    r = make_repo(tmp_path / "r", ["a\n\nCo-Authored-By: Bot <bot@x.com>", "b", "c\n\nbody\nco-authored-by: x <x@y>"])
    s = Server(r)
    try:
        status, res = s.api("POST", "/api/batch", batch_spec(remove="Co-Authored-By"))
        assert status == 200 and res["changed"] == 2
        log = git(r, "log", "--format=%B")
        assert "o-authored" not in log.lower() and "body" in log
    finally:
        s.stop()


def test_batch_with_nothing_to_do_is_an_error(server):
    assert server.api("POST", "/api/batch", batch_spec())[0] == 400


def test_batch_selected_scope_only_touches_selection(server, repo):
    pick = server.commits()[1]["sha"]
    spec = batch_spec(scope="selected", shas=[pick], author={"name": "Only", "email": "only@example.com"})
    assert server.api("POST", "/api/batch", spec)[1]["changed"] == 1
    assert git(repo, "log", "--format=%an").splitlines().count("Only") == 1


def test_merge_commits_and_branching_are_preserved(tmp_path):
    from conftest import Server
    r = make_repo(tmp_path / "r", ["base"])
    git(r, "checkout", "-q", "-b", "side")
    git(r, "commit", "-q", "--allow-empty", "-m", "side work")
    git(r, "checkout", "-q", "main")
    git(r, "commit", "-q", "--allow-empty", "-m", "main work")
    git(r, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    before = git(r, "log", "--format=%P").splitlines()
    s = Server(r)
    try:
        spec = batch_spec(author={"name": "Fixed", "email": "f@x.com"})
        assert s.api("POST", "/api/batch", spec)[0] == 200
        after = git(r, "log", "--format=%P").splitlines()
        assert [len(p.split()) for p in after] == [len(p.split()) for p in before]    # merge still has 2 parents
    finally:
        s.stop()


def test_signature_header_is_dropped_on_rewritten_commits(server, repo):
    head = git(repo, "rev-parse", "HEAD")
    raw = git(repo, "cat-file", "commit", head)
    header, _, body = raw.partition("\n\n")
    signed = header + "\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n fake\n -----END PGP SIGNATURE-----\n\n" + body + "\n"
    new = git(repo, "hash-object", "-t", "commit", "-w", "--stdin", input=signed.encode())
    git(repo, "update-ref", "HEAD", new)
    assert "gpgsig" in git(repo, "cat-file", "commit", "HEAD")
    assert edit(server, server.commits()[0], message="resigned?")[0] == 200
    assert "gpgsig" not in git(repo, "cat-file", "commit", "HEAD")


def test_non_utf8_message_round_trips(tmp_path):
    from conftest import Server
    import subprocess
    r = make_repo(tmp_path / "r", ["one", "two"])
    head = git(r, "rev-parse", "HEAD")
    raw = subprocess.run(["git", "-C", str(r), "cat-file", "commit", head], capture_output=True).stdout
    header, _, _ = raw.partition(b"\n\n")
    latin = header + b"\n\ncaf\xe9 latin-1 message\n"
    new = subprocess.run(["git", "-C", str(r), "hash-object", "-t", "commit", "-w", "--stdin"], input=latin,
                         capture_output=True, check=True).stdout.decode().strip()
    git(r, "update-ref", "HEAD", new)
    s = Server(r)
    try:
        assert s.api("POST", "/api/batch", batch_spec(author={"name": "Fixed", "email": "f@x.com"}))[0] == 200
        out = subprocess.run(["git", "-C", str(r), "cat-file", "commit", "HEAD"], capture_output=True).stdout
        assert out.endswith(b"\n\ncaf\xe9 latin-1 message\n")
    finally:
        s.stop()


# ---- date spread --------------------------------------------------------------------
def spread(**over):
    from git_retcon import edit as edit_module
    d = {"start": "2024-03-04T00:00", "end": "2024-03-10T23:59", "tz": "+0000", "from": "09:00", "to": "18:00",
         "gap": 3600, "weekdays": True, "seed": 7}
    d.update(over)
    return edit_module.make_schedule(6, d)


def test_dates_stay_in_working_hours_apart_and_increasing():
    stamps, tz = spread()
    dts = [datetime.datetime.utcfromtimestamp(t) for t in stamps]
    assert all(9 <= d.hour < 18 or (d.hour == 18 and d.minute == 0) for d in dts)
    assert all(d.weekday() < 5 for d in dts)
    assert all(b - a >= 3600 for a, b in zip(stamps, stamps[1:]))


def test_same_seed_gives_same_dates_and_other_seed_differs():
    assert spread(seed=1) == spread(seed=1)
    assert spread(seed=1) != spread(seed=2)


def test_not_enough_working_time_is_a_clear_error():
    with pytest.raises(ValueError, match="Not enough working time"):
        spread(end="2024-03-04T12:00", gap=7200)


def local_times(stamps):
    return [datetime.datetime.utcfromtimestamp(t) for t in stamps]


def test_overnight_working_hours_run_past_midnight():
    stamps, _ = spread(**{"from": "21:30", "to": "01:30", "weekdays": False,
                          "start": "2024-03-04T00:00", "end": "2024-03-06T23:59"})
    for d in local_times(stamps):
        mins = d.hour * 60 + d.minute
        assert mins >= 21 * 60 + 30 or mins <= 90                     # evening part or the small hours
    assert any(d.hour < 2 for d in local_times(stamps)) and any(d.hour >= 21 for d in local_times(stamps))
    assert all(b - a >= 3600 for a, b in zip(stamps, stamps[1:]))


def test_overnight_window_started_the_day_before_the_range_still_counts():
    # the range opens at 00:30; the 22:00 -> 02:00 window that began on Mar 3 covers 00:30-02:00
    stamps, _ = spread(**{"from": "22:00", "to": "02:00", "weekdays": False, "gap": 600,
                          "start": "2024-03-04T00:30", "end": "2024-03-04T12:00"})
    assert all(datetime.datetime(2024, 3, 4, 0, 30) <= d <= datetime.datetime(2024, 3, 4, 2, 0) for d in local_times(stamps))


def test_overnight_window_belongs_to_the_day_it_starts_on_for_weekdays_only():
    # Fri 22:00 -> Sat 02:00 is allowed (starts Friday); Sat 22:00 -> Sun 02:00 is not
    stamps, _ = spread(**{"from": "22:00", "to": "02:00", "weekdays": True, "gap": 600,
                          "start": "2024-03-08T12:00", "end": "2024-03-10T23:59"})
    for d in local_times(stamps):
        assert datetime.datetime(2024, 3, 8, 22, 0) <= d <= datetime.datetime(2024, 3, 9, 2, 0)


def test_working_hours_that_start_and_end_together_are_rejected():
    with pytest.raises(ValueError, match="different times"):
        spread(**{"from": "09:00", "to": "09:00"})


def test_not_enough_time_error_says_how_much_there_is_and_where():
    # a 21:35-23:30 window inside 12/15 21:30 -> 12/16 13:50 only has 1h 55m, all on Dec 15
    with pytest.raises(ValueError) as e:
        spread(**{"from": "21:35", "to": "23:30", "weekdays": False, "gap": 3600,
                  "start": "2026-12-15T21:30", "end": "2026-12-16T13:50"})
    msg = str(e.value)
    assert "only 1h 55m of working hours fall inside the range (Dec 15 only)" in msg
    assert "allow weekends" not in msg                                 # weekends are already allowed


def test_not_enough_time_error_when_no_working_hours_fall_in_range():
    with pytest.raises(ValueError, match="no working hours fall inside the range") as e:
        spread(start="2024-03-04T19:00", end="2024-03-04T23:00")
    assert "allow weekends" in str(e.value)


def test_date_spread_end_to_end(server, repo):
    spec = batch_spec(dates={"start": "2024-03-04T00:00", "end": "2024-03-10T23:59", "tz": "+0000", "from": "09:00",
                             "to": "18:00", "gap": 3600, "weekdays": True, "seed": 3, "committer": False})
    committer_before = git(repo, "log", "--reverse", "--format=%ct")
    assert server.api("POST", "/api/batch", spec)[0] == 200
    out = git(repo, "log", "--reverse", "--date=format:%Y-%m-%dT%H:%M:%S", "--format=%ad")
    got = [datetime.datetime.strptime(x, "%Y-%m-%dT%H:%M:%S") for x in out.split()]
    assert all(g.weekday() < 5 and 9 <= g.hour < 18 for g in got)
    assert git(repo, "log", "--reverse", "--format=%ct") == committer_before     # committer dates untouched


# ---- purge ----------------------------------------------------------------------------
from conftest import commit_files, make_purge_repo, purge_spec

SECRET = "config/secrets.env"


def purge(server, *paths, **over):
    return server.api("POST", "/api/purge", purge_spec(*paths, **over))


def subjects(repo):
    return git(repo, "log", "--reverse", "--format=%s").splitlines()


def test_purge_removes_the_file_from_every_commit(pserver, prepo):
    status, r = purge(pserver, SECRET)
    assert status == 200 and r["changed"] == 4                 # every commit from "add secret" on holds it
    assert git(prepo, "log", "--format=%H", "--", SECRET) == ""
    for sha in shas(prepo):
        assert SECRET not in git(prepo, "ls-tree", "-r", "--name-only", sha).splitlines()
    assert r["matched"] == [SECRET]


def test_purge_keeps_unrelated_hashes_and_blobs(pserver, prepo):
    before = shas(prepo)
    app_blob = git(prepo, "rev-parse", "HEAD:src/app.py")
    purge(pserver, SECRET)
    after = shas(prepo)
    assert after[0] == before[0]                               # "init" never held the file
    assert after[1] != before[1]
    assert git(prepo, "rev-parse", "HEAD:src/app.py") == app_blob
    assert git(prepo, "rev-parse", "HEAD:README.md") == git(prepo, "rev-parse", before[0] + ":README.md")


def test_purge_dry_run_equals_real_run_and_writes_nothing(pserver, prepo):
    before = shas(prepo)
    tree_before = git(prepo, "count-objects", "-v")
    status, dry = purge(pserver, SECRET, dry=True)
    assert status == 200 and shas(prepo) == before and git(prepo, "for-each-ref", "refs/git-retcon") == ""
    assert git(prepo, "count-objects", "-v") == tree_before    # a preview leaves no objects behind
    status, real = purge(pserver, SECRET)
    for k in ("changed", "total", "rewritten", "items", "matched", "matched_total", "other_refs"):
        assert dry[k] == real[k]
    assert "backup" in real and "backup" not in dry


def test_purge_backup_restores_history(pserver, prepo):
    original = shas(prepo)
    status, r = purge(pserver, SECRET)
    assert shas(prepo) != original
    git(prepo, "reset", "-q", "--hard", r["backup"])
    assert shas(prepo) == original


def test_purge_directory_glob_and_nested_paths(pserver, prepo):
    status, r = purge(pserver, "build/", "*.env", "src/app.py")
    assert status == 200
    names = git(prepo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert names == ["README.md"]                              # emptied src/, build/, config/ are gone too
    assert git(prepo, "ls-tree", "HEAD").count("\n") == 0
    assert set(r["matched"]) == {"build/", SECRET, "src/app.py"}


def test_purge_exact_path_does_not_match_same_name_elsewhere(tmp_path):
    from conftest import Server
    r = make_purge_repo(tmp_path / "r")
    commit_files(r, {"other/secrets.env": "x\n", "secrets.env": "y\n"}, "lookalikes")
    s = Server(r)
    try:
        assert purge(s, SECRET)[0] == 200
        names = git(r, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
        assert "other/secrets.env" in names and "secrets.env" in names and SECRET not in names
        assert purge(s, "secrets.env")[0] == 200               # exact = at the root only
        names = git(r, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
        assert "other/secrets.env" in names and "secrets.env" not in names
        assert purge(s, "*.env")[0] == 200                     # a pattern matches anywhere
        assert "other/secrets.env" not in git(r, "ls-tree", "-r", "--name-only", "HEAD")
    finally:
        s.stop()


def test_purge_directory_slash_only_matches_directories(tmp_path):
    from conftest import Server
    r = make_purge_repo(tmp_path / "r")
    commit_files(r, {"docs": "a file named docs\n"}, "file named like a dir")
    s = Server(r)
    try:
        assert purge(s, "docs/")[0] == 400                     # no such directory: nothing to do
        assert purge(s, "docs")[0] == 200
    finally:
        s.stop()


def test_purge_keep_leaves_emptied_commits_in_place(pserver, prepo):
    before = subjects(prepo)
    status, r = purge(pserver, SECRET, empty="keep")
    assert status == 200 and subjects(prepo) == before and "dropped" not in r
    assert git(prepo, "rev-parse", shas(prepo)[1] + "^{tree}") == git(prepo, "rev-parse", shas(prepo)[0] + "^{tree}")


def test_purge_drop_removes_only_commits_the_purge_emptied(pserver, prepo):
    status, dry = purge(pserver, SECRET, empty="drop", dry=True)
    assert status == 200 and dry["dropped"] == 1 and dry["dropped_items"][0]["subject"] == "add secret"
    assert subjects(prepo)[1] == "add secret"                  # preview changed nothing
    status, r = purge(pserver, SECRET, empty="drop")
    assert r["dropped"] == 1
    assert subjects(prepo) == ["init", "add app", "empty on purpose", "touch both"]   # empty-on-purpose survives
    assert git(prepo, "rev-parse", "HEAD~2^") == git(prepo, "rev-parse", "HEAD~3")    # re-attached to the grandparent
    git(prepo, "fsck", "--no-dangling", "--strict")


def test_purge_drop_keeps_the_root_commit_even_if_empty(tmp_path):
    from conftest import Server
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q")
    git(r, "symbolic-ref", "HEAD", "refs/heads/main")
    commit_files(r, {SECRET: "k\n"}, "root holds only the secret")
    commit_files(r, {"a.txt": "a\n"}, "real work")
    s = Server(r)
    try:
        status, res = purge(s, SECRET, empty="drop")
        assert status == 200 and res["dropped"] == 0
        assert subjects(r) == ["root holds only the secret", "real work"]
        assert git(r, "ls-tree", "-r", "--name-only", shas(r)[0]) == ""
    finally:
        s.stop()


def test_purge_drop_never_drops_merges_and_keeps_parents_distinct(tmp_path):
    from conftest import Server
    r = make_purge_repo(tmp_path / "r")
    git(r, "checkout", "-q", "-b", "side", "HEAD~3")           # branch off "add secret"
    commit_files(r, {"side.txt": "s\n"}, "side work")
    git(r, "checkout", "-q", "main")
    git(r, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    s = Server(r)
    try:
        status, res = purge(s, SECRET, empty="drop")
        assert status == 200
        assert "merge side" in subjects(r)
        parents = git(r, "log", "-1", "--format=%P").split()
        assert len(parents) == 2 and len(set(parents)) == 2
        git(r, "fsck", "--no-dangling", "--strict")
        assert SECRET not in git(r, "ls-tree", "-r", "--name-only", "HEAD")
    finally:
        s.stop()


def test_purge_drop_does_not_leave_a_merge_with_a_repeated_parent(tmp_path):
    """A --no-ff merge whose side branch held only the secret: dropping that commit would make
    both parents the same commit. The merge must end up with one parent, not two copies."""
    from conftest import Server
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q")
    git(r, "symbolic-ref", "HEAD", "refs/heads/main")
    commit_files(r, {"a.txt": "a\n"}, "base")
    git(r, "checkout", "-q", "-b", "side")
    commit_files(r, {SECRET: "k\n"}, "side secret")
    git(r, "checkout", "-q", "main")
    git(r, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    s = Server(r)
    try:
        status, res = purge(s, SECRET, empty="drop")
        assert status == 200 and res["dropped"] == 1
        parents = git(r, "log", "-1", "--format=%P").split()
        assert len(parents) == len(set(parents)) == 1
        git(r, "fsck", "--no-dangling", "--strict")
    finally:
        s.stop()


def test_purge_preserves_merges(tmp_path):
    from conftest import Server
    r = make_purge_repo(tmp_path / "r")
    git(r, "checkout", "-q", "-b", "side", "HEAD~1")
    commit_files(r, {"side.txt": "s\n"}, "side work")
    git(r, "checkout", "-q", "main")
    git(r, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    before = [len(p.split()) for p in git(r, "log", "--format=%P").splitlines()]
    s = Server(r)
    try:
        assert purge(s, SECRET)[0] == 200
        assert [len(p.split()) for p in git(r, "log", "--format=%P").splitlines()] == before
    finally:
        s.stop()


def test_purge_drops_signatures_on_rewritten_commits(pserver, prepo):
    head = git(prepo, "rev-parse", "HEAD")
    header, _, body = git(prepo, "cat-file", "commit", head).partition("\n\n")
    signed = header + "\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n fake\n -----END PGP SIGNATURE-----\n\n" + body + "\n"
    git(prepo, "update-ref", "HEAD", git(prepo, "hash-object", "-t", "commit", "-w", "--stdin", input=signed.encode()))
    assert purge(pserver, SECRET)[0] == 200
    assert "gpgsig" not in git(prepo, "cat-file", "commit", "HEAD")


def test_purge_with_dirty_tree_keeps_uncommitted_work(pserver, prepo):
    (prepo / "README.md").write_text("UNCOMMITTED\n")
    assert purge(pserver, SECRET)[0] == 200
    assert (prepo / "README.md").read_text() == "UNCOMMITTED\n"
    assert (prepo / SECRET).exists()                           # the file stays on disk
    assert not (prepo / ".git" / "index.lock").exists()


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "REVERT_HEAD"])
def test_purge_blocked_while_git_operation_in_progress(pserver, prepo, marker):
    (prepo / ".git" / marker).write_text(git(prepo, "rev-parse", "HEAD") + "\n")
    before = shas(prepo)
    status, r = purge(pserver, SECRET)
    assert status == 400 and "in progress" in r["error"] and shas(prepo) == before


def test_purge_with_no_match_is_an_error_and_changes_nothing(pserver, prepo):
    before = shas(prepo)
    status, r = purge(pserver, "nothing/here.txt")
    assert status == 400 and "Nothing to do" in r["error"]
    assert shas(prepo) == before and git(prepo, "for-each-ref", "refs/git-retcon") == ""


def test_purge_that_empties_the_tip_is_refused(pserver, prepo):
    before = shas(prepo)
    status, r = purge(pserver, "*")
    assert status == 400 and "every file" in r["error"] and shas(prepo) == before


def test_purge_reports_other_branches_and_tags_that_still_hold_the_file(pserver, prepo):
    git(prepo, "branch", "feature", "HEAD~1")
    git(prepo, "tag", "v1", "HEAD~3")
    git(prepo, "branch", "clean", "HEAD~4")                    # forked before the secret existed
    status, r = purge(pserver, SECRET)
    assert status == 200
    assert sorted(r["other_refs"]) == ["refs/heads/feature", "refs/tags/v1"]
    assert git(prepo, "rev-parse", "feature") == git(prepo, "rev-parse", r["backup"] + "~1")   # not rewritten
    assert not [x for x in r["other_refs"] if "git-retcon" in x or x == "refs/heads/main"]


def test_purge_other_refs_check_handles_patterns_and_folders(pserver, prepo):
    git(prepo, "branch", "feature", "HEAD")
    assert sorted(purge(pserver, "build/", dry=True)[1]["other_refs"]) == ["refs/heads/feature"]
    assert sorted(purge(pserver, "*.bin", dry=True)[1]["other_refs"]) == ["refs/heads/feature"]


def test_purge_preserves_non_utf8_paths_and_other_entries(tmp_path):
    from conftest import Server
    r = make_purge_repo(tmp_path / "r")
    blob = git(r, "hash-object", "-w", "--stdin", input=b"x")
    bad = b"100644 blob " + blob.encode() + b"\tcaf\xe9.txt\0"
    import subprocess
    top = subprocess.run(["git", "-C", str(r), "ls-tree", "-z", "HEAD"], capture_output=True).stdout
    tree = subprocess.run(["git", "-C", str(r), "mktree", "-z"], input=top + bad, capture_output=True, check=True).stdout.decode().strip()
    commit = git(r, "commit-tree", tree, "-p", "HEAD", "-m", "latin-1 name", )
    git(r, "update-ref", "HEAD", commit)
    s = Server(r)
    try:
        assert purge(s, SECRET)[0] == 200
        out = subprocess.run(["git", "-C", str(r), "ls-tree", "-z", "--name-only", "HEAD"], capture_output=True).stdout
        assert b"caf\xe9.txt" in out.split(b"\0")
    finally:
        s.stop()


def test_purge_leaves_other_edits_working(server, repo):
    status, r = server.api("POST", "/api/batch", batch_spec(author={"name": "Fixed", "email": "f@x.com"}, dry=True))
    assert status == 200 and r["changed"] == 5 and "dropped" not in r


# ---- purge, phase 2: find files, untrack, finish ----------------------------------------
def files(server, q=""):
    status, r = server.api("GET", "/api/files?q=" + q)
    assert status == 200
    return r


def indexed(repo):
    return git(repo, "ls-files").splitlines()


def blobs_of(repo, path):
    """Every version of `path` that any commit on the branch holds."""
    out = set()
    for sha in shas(repo):
        try:
            out.add(git(repo, "rev-parse", sha + ":" + path))
        except RuntimeError:
            pass
    return out


def exists(repo, obj):
    try:
        git(repo, "cat-file", "-e", obj)
        return True
    except RuntimeError:
        return False


def test_files_lists_every_path_that_ever_existed_with_size_and_commit_count(pserver, prepo):
    commit_files(prepo, {"big.bin": "x" * 5000}, "big")
    commit_files(prepo, {"big.bin": None}, "remove big")           # deleted, but still in history
    r = files(pserver)
    by = {f["path"]: f for f in r["files"]}
    assert set(by) == {"README.md", SECRET, "src/app.py", "build/out.bin", "big.bin"} and r["total"] == 5
    assert by["big.bin"] == {"path": "big.bin", "commits": 2, "size": 5000}
    sizes = [int(git(prepo, "cat-file", "-s", b)) for b in blobs_of(prepo, SECRET)]   # line endings differ on Windows
    assert by[SECRET]["commits"] == 2 and by[SECRET]["size"] == max(sizes)
    assert r["files"][0]["path"] == "big.bin"                       # largest first


def test_files_search_filters_case_insensitively_in_python(pserver, prepo):
    assert [f["path"] for f in files(pserver, "SECRETS")["files"]] == [SECRET]
    assert [f["path"] for f in files(pserver, "src/")["files"]] == ["src/app.py"]
    assert files(pserver, "no-such-thing") == {"files": [], "total": 0}


def test_files_only_covers_the_checked_out_branch(pserver, prepo):
    git(prepo, "checkout", "-q", "-b", "side")
    commit_files(prepo, {"only-on-side.txt": "x\n"}, "side")
    git(prepo, "checkout", "-q", "main")
    assert "only-on-side.txt" not in [f["path"] for f in files(pserver)["files"]]


def test_untrack_removes_paths_from_the_index_and_keeps_the_files(pserver, prepo):
    assert SECRET in indexed(prepo)
    status, r = purge(pserver, SECRET, "*.bin", untrack=True)
    assert status == 200 and r["untrack"] == {"done": True, "count": 2}
    assert SECRET not in indexed(prepo) and "build/out.bin" not in indexed(prepo)
    assert (prepo / SECRET).read_text() == "KEY=2\n" and (prepo / "build" / "out.bin").exists()
    assert "src/app.py" in indexed(prepo) and "README.md" in indexed(prepo)
    status_lines = git(prepo, "status", "--porcelain", "-uall").splitlines()
    assert "?? " + SECRET in status_lines and not [l for l in status_lines if l.startswith("A")]
    assert git(prepo, "diff", "--cached", "--name-only") == ""      # index now matches the new HEAD


def test_untrack_matches_the_same_things_the_purge_does(pserver, prepo):
    commit_files(prepo, {"secrets.env": "top\n", "deep/er/key.pem": "k\n", "deep/other.txt": "o\n"}, "more")
    status, r = purge(pserver, "secrets.env", "*.pem", "build/", untrack=True)
    assert status == 200 and r["untrack"]["done"]
    left = indexed(prepo)
    assert "secrets.env" not in left and "deep/er/key.pem" not in left and "build/out.bin" not in left
    assert SECRET in left and "deep/other.txt" in left              # a lookalike elsewhere stays


def test_untrack_is_opt_in_and_never_in_a_preview(pserver, prepo):
    index_before = git(prepo, "ls-files", "-s")
    status, r = purge(pserver, SECRET, untrack=True, dry=True)
    assert status == 200 and "untrack" not in r and git(prepo, "ls-files", "-s") == index_before
    status, r = purge(pserver, SECRET)
    assert status == 200 and "untrack" not in r
    assert SECRET in indexed(prepo)                                 # untouched unless ticked


def test_untrack_failure_does_not_undo_the_purge_and_is_reported(pserver, prepo):
    (prepo / ".git" / "index.lock").write_text("")                  # another git command "is running"
    status, r = purge(pserver, SECRET, untrack=True)
    assert status == 200 and r["untrack"]["done"] is False and "index.lock" in r["untrack"]["error"]
    assert git(prepo, "log", "--format=%H", "--", SECRET) == ""     # history was still rewritten
    assert (prepo / SECRET).exists()
    (prepo / ".git" / "index.lock").unlink()
    assert SECRET in indexed(prepo)


def test_result_carries_the_gitignore_lines_and_a_command_that_works(pserver, prepo):
    import shlex
    import subprocess
    status, r = purge(pserver, SECRET, "build/", "*.pem", "#hash*", "!bang*")
    assert status == 200
    assert r["gitignore"] == ["/" + SECRET, "/build/", "*.pem", "\\#hash*", "\\!bang*"]
    cmd = shlex.split(r["untrack_cmd"])
    assert cmd[:6] == ["git", "rm", "-r", "--cached", "--ignore-unmatch", "--"]
    subprocess.run(["git", "-C", str(prepo)] + cmd[1:], check=True, capture_output=True)
    assert SECRET not in indexed(prepo) and "build/out.bin" not in indexed(prepo)
    assert (prepo / SECRET).exists()                                # the command keeps the file too
    assert git(prepo, "diff", "--cached", "--name-only") == ""


def test_untrack_command_quotes_awkward_names(pserver, prepo):
    import shlex
    name = "x;touch pwned $(id) 'q'.txt"
    commit_files(prepo, {name: "boom\n"}, "awkward")
    status, r = purge(pserver, name, dry=True)
    assert status == 200
    assert shlex.split(r["untrack_cmd"])[-1] == ":(literal)" + name


def test_finish_requires_the_phrase_and_leaves_everything_otherwise(pserver, prepo):
    status, r = purge(pserver, SECRET)
    for bad in ({}, {"confirm": ""}, {"confirm": "yes"}, {"confirm": "FINISH PURGE"}, {"confirm": None}, {"confirm": ["finish purge"]}):
        status, e = pserver.api("POST", "/api/finish", bad)
        assert status == 400 and "confirm" in e["error"]
    assert git(prepo, "for-each-ref", "refs/git-retcon").count("backup-") == 1
    assert exists(prepo, r["backup"])


def test_finish_deletes_backups_and_the_old_data_but_keeps_live_history(pserver, prepo):
    old = blobs_of(prepo, SECRET)
    assert len(old) == 2
    purge(pserver, SECRET, untrack=True)
    assert all(exists(prepo, b) for b in old)                       # still there: backup + reflog hold them
    live = shas(prepo)
    status, r = pserver.api("POST", "/api/finish", {"confirm": "finish purge"})
    assert status == 200 and r["deleted"] == 1 and r["staged"] == 0
    assert git(prepo, "for-each-ref", "refs/git-retcon") == ""
    assert not any(exists(prepo, b) for b in old)                   # really gone
    assert shas(prepo) == live and git(prepo, "fsck", "--no-dangling") == ""
    assert git(prepo, "show", "HEAD:src/app.py") == "print(2)"      # live content untouched


def test_finish_cannot_remove_what_the_index_still_holds(pserver, prepo):
    """Without untracking, the staged copy keeps the newest version alive. `staged` says so."""
    old = blobs_of(prepo, SECRET)
    purge(pserver, SECRET)
    status, r = pserver.api("POST", "/api/finish", {"confirm": "finish purge"})
    assert status == 200 and r["staged"] == 1
    alive = [b for b in old if exists(prepo, b)]
    assert alive == [git(prepo, "rev-parse", ":" + SECRET)]


def test_finish_keeps_objects_other_branches_still_use(pserver, prepo):
    git(prepo, "branch", "feature", "HEAD")                         # not rewritten, still holds the secret
    old = blobs_of(prepo, SECRET)
    purge(pserver, SECRET, untrack=True)
    pserver.api("POST", "/api/finish", {"confirm": "finish purge"})
    assert all(exists(prepo, b) for b in old)


def test_finish_works_on_packed_objects_and_removes_every_backup(pserver, prepo):
    old = blobs_of(prepo, SECRET)
    git(prepo, "gc", "-q")                                          # everything is in a pack now
    purge(pserver, SECRET, untrack=True)
    purge(pserver, "build/")                                        # a second backup
    assert git(prepo, "for-each-ref", "refs/git-retcon").count("backup-") == 2
    status, r = pserver.api("POST", "/api/finish", {"confirm": "finish purge"})
    assert status == 200 and r["deleted"] == 2
    assert not any(exists(prepo, b) for b in old)


def test_finish_is_blocked_while_a_git_operation_is_in_progress(pserver, prepo):
    purge(pserver, SECRET)
    (prepo / ".git" / "MERGE_HEAD").write_text(git(prepo, "rev-parse", "HEAD") + "\n")
    status, r = pserver.api("POST", "/api/finish", {"confirm": "finish purge"})
    assert status == 400 and "merge" in r["error"]
    assert git(prepo, "for-each-ref", "refs/git-retcon").count("backup-") == 1


def test_info_reports_how_many_backups_exist(pserver, prepo):
    assert pserver.api("GET", "/api/info")[1]["backups"] == 0
    purge(pserver, SECRET)
    assert pserver.api("GET", "/api/info")[1]["backups"] == 1
    pserver.api("POST", "/api/finish", {"confirm": "finish purge"})
    assert pserver.api("GET", "/api/info")[1]["backups"] == 0


# ---- purge, phase 3: every branch and tag, and matching by content ------------------------------------------
def ref_ids(repo):
    return dict(l.split(" ", 1)[::-1] for l in git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/tags").splitlines())


def multi(prepo):
    """prepo plus: a branch off 'add app', a lightweight tag, an annotated tag, a tag of that tag, a tag on a tree
    and a tag on the first commit (which never held the secret). History: init, add secret, add app, empty, touch both."""
    git(prepo, "checkout", "-q", "-b", "feature", "main~2")
    commit_files(prepo, {"src/feat.py": "f\n", SECRET: "KEY=feature\n"}, "feature work")
    git(prepo, "checkout", "-q", "main")
    git(prepo, "tag", "lw", "main~1")
    git(prepo, "tag", "-a", "-m", "release one", "v1", "main~2")
    git(prepo, "tag", "-a", "-m", "tag of a tag", "v1n", "v1")
    git(prepo, "tag", "treetag", "main^{tree}")
    git(prepo, "tag", "old", "main~4")


def everywhere(server, *paths, **over):
    return purge(server, *paths, scope="all", **over)


def test_all_refs_rewrites_every_branch_and_tag_without_a_trace(pserver, prepo):
    multi(prepo)
    feat_blob = git(prepo, "rev-parse", "feature:src/feat.py")
    status, r = everywhere(pserver, SECRET)
    assert status == 200 and r["scope"] == "all" and r["other_refs"] == []
    assert git(prepo, "log", "--format=%H", "--branches", "--tags", "--", SECRET) == ""
    for ref in ("main", "feature", "lw", "v1"):
        assert SECRET not in git(prepo, "ls-tree", "-r", "--name-only", ref + "^{commit}").splitlines()
    assert git(prepo, "rev-parse", "feature:src/feat.py") == feat_blob            # other content intact


def test_all_refs_keep_one_consistent_history(pserver, prepo):
    multi(prepo)
    git(prepo, "tag", "-d", "treetag")                                               # a tag on a tree is never rewritten
    old_blobs = {git(prepo, "rev-parse", r + ":" + SECRET) for r in ("main", "main~3", "feature")}
    everywhere(pserver, SECRET)
    assert git(prepo, "merge-base", "main", "feature") == git(prepo, "rev-parse", "main~2")   # shared ancestor is the new one
    assert git(prepo, "rev-parse", "feature~1") == git(prepo, "rev-parse", "main~2")
    assert git(prepo, "rev-parse", "v1^{commit}") == git(prepo, "rev-parse", "main~2")
    assert git(prepo, "rev-parse", "lw") == git(prepo, "rev-parse", "main~1")
    # no commit reachable from any branch or tag still holds the old content of the secret
    objs = git(prepo, "rev-list", "--objects", "--branches", "--tags")
    for old in old_blobs:
        assert old not in objs


def test_all_refs_merges_stay_merges_across_branches(pserver, prepo):
    git(prepo, "checkout", "-q", "-b", "side", "main~1")
    commit_files(prepo, {"side.txt": "s\n"}, "side work")
    git(prepo, "checkout", "-q", "main")
    git(prepo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    status, r = everywhere(pserver, SECRET)
    assert status == 200
    assert git(prepo, "rev-parse", "main^2") == git(prepo, "rev-parse", "side")
    assert git(prepo, "merge-base", "main", "side") == git(prepo, "rev-parse", "side")


def test_annotated_tags_are_recreated_on_the_new_commits(pserver, prepo):
    multi(prepo)
    old_v1, old_old = git(prepo, "rev-parse", "v1"), git(prepo, "rev-parse", "old")
    everywhere(pserver, SECRET)
    assert git(prepo, "cat-file", "-t", "v1") == "tag" and git(prepo, "rev-parse", "v1") != old_v1
    body = git(prepo, "cat-file", "-p", "v1")
    assert "tag v1" in body and "tagger Old Name <old@example.com>" in body and body.endswith("release one")
    assert git(prepo, "cat-file", "-t", "v1n") == "tag"                              # a tag of a tag is followed
    assert git(prepo, "rev-parse", "v1n^{tag}^{commit}") == git(prepo, "rev-parse", "main~2")
    assert git(prepo, "cat-file", "-p", "v1n").splitlines()[0] == git(prepo, "rev-parse", "v1").join(["object ", ""])
    assert git(prepo, "rev-parse", "old") == old_old                                 # a tag nothing touched keeps its id


def test_tag_signatures_are_dropped(pserver, prepo):
    sig = "-----BEGIN PGP SIGNATURE-----\n\niQEzBAABCAAdFiEE\n-----END PGP SIGNATURE-----"
    git(prepo, "tag", "-a", "-m", "signed release\n\n" + sig, "v2", "main~2")
    everywhere(pserver, SECRET)
    body = git(prepo, "cat-file", "-p", "v2")
    assert "BEGIN PGP" not in body and body.endswith("signed release")


def test_tags_on_trees_are_left_alone_and_reported(pserver, prepo):
    multi(prepo)
    before = git(prepo, "rev-parse", "treetag")
    status, r = everywhere(pserver, SECRET)
    assert status == 200 and r["skipped_refs"] == ["refs/tags/treetag"]
    assert git(prepo, "rev-parse", "treetag") == before


def test_all_refs_dry_run_equals_real_run_and_writes_nothing(pserver, prepo):
    multi(prepo)
    before, objects = ref_ids(prepo), git(prepo, "count-objects", "-v")
    status, dry = everywhere(pserver, SECRET, dry=True)
    assert status == 200 and ref_ids(prepo) == before and git(prepo, "for-each-ref", "refs/git-retcon") == ""
    assert git(prepo, "count-objects", "-v") == objects                              # no tag or tree objects written either
    status, real = everywhere(pserver, SECRET)
    for k in ("changed", "total", "rewritten", "items", "matched", "refs", "refs_total", "refs_moved", "pushed", "push_cmds"):
        assert dry[k] == real[k]
    assert "backup" in real and "backup" not in dry


def test_all_refs_preview_lists_what_happens_to_each_ref(pserver, prepo):
    multi(prepo)
    r = everywhere(pserver, SECRET, dry=True)[1]
    by = {x["ref"]: x for x in r["refs"]}
    assert r["refs_total"] == 7 and r["refs_moved"] == 5
    assert by["refs/heads/main"]["moves"] and by["refs/heads/main"]["commits"] == 4
    assert by["refs/heads/feature"]["commits"] == 3                                  # add secret, add app, feature work
    assert by["refs/tags/v1"]["annotated"] and not by["refs/tags/lw"]["annotated"]
    assert not by["refs/tags/old"]["moves"] and by["refs/tags/old"]["commits"] == 0
    assert [x["moves"] for x in r["refs"]] == sorted((x["moves"] for x in r["refs"]), reverse=True)   # moved refs first


def test_single_branch_mode_still_leaves_other_refs_alone(pserver, prepo):
    multi(prepo)
    others = {k: v for k, v in ref_ids(prepo).items() if k != "refs/heads/main"}
    status, r = purge(pserver, SECRET)
    assert status == 200 and r["scope"] == "branch" and "refs" not in r and "undo" not in r
    assert {k: v for k, v in ref_ids(prepo).items() if k != "refs/heads/main"} == others
    assert "refs/heads/feature" in r["other_refs"]


def test_all_refs_each_moved_ref_gets_its_own_backup_and_undo_restores_everything(pserver, prepo):
    multi(prepo)
    before = ref_ids(prepo)
    status, r = everywhere(pserver, SECRET)
    assert r["backups_total"] == 5 and len(r["undo"]) == 5
    assert r["backup"] == next(b["backup"] for b in r["backups"] if b["ref"] == "refs/heads/main")
    assert len(git(prepo, "for-each-ref", "refs/git-retcon").splitlines()) == 5
    assert ref_ids(prepo) != before
    for cmd in r["undo"]:                                                            # run the commands we print
        args = shlex.split(cmd)
        git(prepo, *args[1:])
    assert ref_ids(prepo) == before
    assert git(prepo, "status", "--porcelain", "-uno") == ""


def test_all_refs_undo_commands_are_shell_quoted(pserver, prepo):
    git(prepo, "branch", "x;touch pwned".replace(" ", "_") + "$(id)", "main~2")
    r = everywhere(pserver, SECRET)[1]
    cmds = [c for c in r["undo"] if "$(id)" in c]
    assert cmds and all("'refs/heads/x;touch_pwned$(id)'" in c for c in cmds)


def test_all_refs_is_all_or_nothing(pserver, prepo):
    """One ref can't be updated (locked): no ref moves and no backup is left behind."""
    multi(prepo)
    before = ref_ids(prepo)
    lock = os.path.join(git(prepo, "rev-parse", "--absolute-git-dir"), "refs", "heads", "feature.lock")
    open(lock, "w").close()
    status, r = everywhere(pserver, SECRET)
    assert status == 400
    assert ref_ids(prepo) == before
    assert git(prepo, "for-each-ref", "refs/git-retcon") == ""
    os.remove(lock)
    assert everywhere(pserver, SECRET)[0] == 200                                     # and it works once the lock is gone


def test_all_refs_with_a_detached_head_moves_head_too(pserver, prepo):
    multi(prepo)
    git(prepo, "checkout", "-q", "--detach", "main")
    old = git(prepo, "rev-parse", "HEAD")
    status, r = everywhere(pserver, SECRET)
    assert status == 200
    assert git(prepo, "rev-parse", "HEAD") == git(prepo, "rev-parse", "main") != old
    assert git(prepo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert git(prepo, "rev-parse", r["backup"]) == old


def test_all_refs_refuses_a_branch_that_would_end_up_empty_and_names_it(pserver, prepo):
    git(prepo, "checkout", "-q", "--orphan", "only")
    git(prepo, "rm", "-rfq", ".")
    commit_files(prepo, {SECRET: "x\n"}, "just the secret")
    git(prepo, "checkout", "-q", "main")
    before = ref_ids(prepo)
    status, r = everywhere(pserver, SECRET)
    assert status == 400 and "every file" in r["error"] and "only" in r["error"]
    assert ref_ids(prepo) == before
    assert purge(pserver, SECRET, dry=True)[0] == 200                                 # this branch alone is fine


def test_all_refs_drop_empty_commits_consistently(pserver, prepo):
    multi(prepo)
    r = everywhere(pserver, SECRET, empty="drop")[1]
    assert r["dropped"] == 1                                                         # "add secret" is shared by every ref
    assert git(prepo, "rev-parse", "feature~1~1") == git(prepo, "rev-parse", "main~3")   # reattached to "init"
    assert git(prepo, "merge-base", "main", "feature") == git(prepo, "rev-parse", "main~2")


def test_all_refs_reports_push_commands_for_every_branch_and_tag(pserver, prepo, tmp_path):
    multi(prepo)
    remote = str(tmp_path / "remote.git")
    os.makedirs(remote)
    git(remote, "init", "-q", "--bare")
    git(prepo, "remote", "add", "origin", remote)
    git(prepo, "push", "-q", "origin", "--all")
    git(prepo, "push", "-q", "origin", "--tags")
    git(prepo, "fetch", "-q", "origin")
    r = everywhere(pserver, SECRET)[1]
    assert r["pushed"] is True
    assert r["push_cmds"] == ["git push --force-with-lease --all origin", "git push --force origin --tags"]


def test_all_refs_leaves_remote_tracking_refs_alone(pserver, prepo, tmp_path):
    remote = str(tmp_path / "remote.git")
    os.makedirs(remote)
    git(remote, "init", "-q", "--bare")
    git(prepo, "remote", "add", "origin", remote)
    git(prepo, "push", "-q", "origin", "main")
    git(prepo, "fetch", "-q", "origin")
    tracked = git(prepo, "rev-parse", "origin/main")
    everywhere(pserver, SECRET)
    assert git(prepo, "rev-parse", "origin/main") == tracked


def test_all_refs_then_finish_leaves_no_old_copy(pserver, prepo):
    multi(prepo)
    git(prepo, "tag", "-d", "treetag")                                               # a tag on a tree is never rewritten
    old_blobs = [git(prepo, "rev-parse", "main:" + SECRET), git(prepo, "rev-parse", "feature:" + SECRET),
                 git(prepo, "rev-parse", "main~4:README.md")]
    old_secret = old_blobs[:2]
    status, r = everywhere(pserver, SECRET, untrack=True)
    assert pserver.api("GET", "/api/info")[1]["backups"] == r["backups_total"]
    status, f = pserver.api("POST", "/api/finish", {"confirm": "finish purge"})
    assert status == 200 and f["deleted"] == 5
    assert git(prepo, "for-each-ref", "refs/git-retcon") == ""
    objects = git(prepo, "rev-list", "--all", "--objects")
    for b in old_secret:
        assert b not in objects
        with pytest.raises(RuntimeError):
            git(prepo, "cat-file", "-e", b)
    assert git(prepo, "rev-parse", "main:README.md") == old_blobs[2]                 # live history intact


# ---- matching by content ---------------------------------------------------------------------------------
def renamed_repo(prepo):
    """The secret is renamed, and one version is also copied elsewhere; an empty file exists at both ends."""
    git(prepo, "mv", SECRET, "config/renamed.txt")
    git(prepo, "commit", "-q", "-m", "rename")
    commit_files(prepo, {"copies/old-version.txt": "KEY=1\n", "keep/.gitkeep": "", "other/unrelated.txt": "mine\n"}, "copies")


def test_without_the_option_a_renamed_file_survives(pserver, prepo):
    renamed_repo(prepo)
    status, r = purge(pserver, SECRET)
    assert status == 200 and r["by_content"] == []
    assert git(prepo, "show", "HEAD:config/renamed.txt") == "KEY=2"


def test_blob_matching_catches_renames_and_copies_of_any_version(pserver, prepo):
    renamed_repo(prepo)
    status, r = purge(pserver, SECRET, blobs=True)
    assert status == 200
    assert r["by_content"] == ["config/renamed.txt", "copies/old-version.txt"] and r["by_content_total"] == 2
    names = git(prepo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert "config/renamed.txt" not in names and "copies/old-version.txt" not in names
    assert "other/unrelated.txt" in names
    assert git(prepo, "log", "--format=%H", "--", "config/renamed.txt", "copies/old-version.txt") == ""


def test_blob_matching_never_matches_the_empty_file(pserver, prepo):
    commit_files(prepo, {SECRET: "", "keep/.gitkeep": ""}, "empty secret for a while")
    status, r = purge(pserver, SECRET, blobs=True)
    assert status == 200 and r["by_content"] == []
    assert git(prepo, "ls-tree", "-r", "--name-only", "HEAD").count(".gitkeep") == 1


def test_blob_matching_takes_a_removed_folders_files_too(pserver, prepo):
    commit_files(prepo, {"elsewhere/out.copy": "bin\n"}, "copy of a build file")
    status, r = purge(pserver, "build/", blobs=True)
    assert status == 200 and r["by_content"] == ["elsewhere/out.copy"]
    assert git(prepo, "ls-tree", "-r", "--name-only", "HEAD").count("out") == 0


def test_blob_matching_works_in_every_ref_and_in_a_dry_run(pserver, prepo):
    multi(prepo)
    git(prepo, "checkout", "-q", "feature")
    commit_files(prepo, {"feature-copy.txt": "KEY=2\n"}, "copy on a branch")
    git(prepo, "checkout", "-q", "main")
    before = ref_ids(prepo)
    dry = everywhere(pserver, SECRET, blobs=True, dry=True)[1]
    assert dry["by_content"] == ["feature-copy.txt"] and ref_ids(prepo) == before
    real = everywhere(pserver, SECRET, blobs=True)[1]
    assert real["by_content"] == dry["by_content"] and real["refs"] == dry["refs"]
    assert git(prepo, "ls-tree", "-r", "--name-only", "feature").count("feature-copy") == 0


def test_untrack_also_covers_files_matched_by_content(pserver, prepo):
    renamed_repo(prepo)
    status, r = purge(pserver, SECRET, blobs=True, untrack=True)
    assert r["untrack"]["done"] and r["untrack"]["count"] == 2
    assert (prepo / "config" / "renamed.txt").exists()                              # still on disk
    assert "config/renamed.txt" not in git(prepo, "ls-files").splitlines()
