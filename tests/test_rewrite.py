"""History rewriting: correctness and safety nets."""
import datetime
import os
import re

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
    from git_retcon import cli
    d = {"start": "2024-03-04T00:00", "end": "2024-03-10T23:59", "tz": "+0000", "from": "09:00", "to": "18:00",
         "gap": 3600, "weekdays": True, "seed": 7}
    d.update(over)
    return cli.make_schedule(6, d)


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


def test_date_spread_end_to_end(server, repo):
    spec = batch_spec(dates={"start": "2024-03-04T00:00", "end": "2024-03-10T23:59", "tz": "+0000", "from": "09:00",
                             "to": "18:00", "gap": 3600, "weekdays": True, "seed": 3, "committer": False})
    committer_before = git(repo, "log", "--reverse", "--format=%ct")
    assert server.api("POST", "/api/batch", spec)[0] == 200
    out = git(repo, "log", "--reverse", "--date=format:%Y-%m-%dT%H:%M:%S", "--format=%ad")
    got = [datetime.datetime.strptime(x, "%Y-%m-%dT%H:%M:%S") for x in out.split()]
    assert all(g.weekday() < 5 and 9 <= g.hour < 18 for g in got)
    assert git(repo, "log", "--reverse", "--format=%ct") == committer_before     # committer dates untouched
