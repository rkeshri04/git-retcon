"""One test per attack or mistake we have found. When a new security bug is found,
add its failing test here first, then fix it."""
import os
import re
import socket
import subprocess
import sys

import pytest

from conftest import GIT_ENV, edit_body, git

PKG = os.path.join(os.path.dirname(__file__), "..", "src", "git_retcon")


def package_source():
    """Every .py file of the package as one text, so a banned call can't hide in a new module."""
    names = sorted(n for n in os.listdir(PKG) if n.endswith(".py"))
    return "\n".join(open(os.path.join(PKG, n), encoding="utf-8").read() for n in names)


# ---- 1. loopback only -------------------------------------------------------
def test_bind_address_is_loopback_in_source():
    assert 'LocalServer(("127.0.0.1"' in open(os.path.join(PKG, "server.py"), encoding="utf-8").read()
    src = package_source()
    assert "0.0.0.0" not in src and 'ThreadingHTTPServer(("",' not in src


def test_not_reachable_on_other_interfaces(server):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))          # no packet is sent; picks the outbound interface
        lan = s.getsockname()[0]
        s.close()
    except OSError:
        pytest.skip("no non-loopback interface")
    if lan.startswith("127."):
        pytest.skip("no non-loopback interface")
    c = socket.socket()
    c.settimeout(2)
    assert c.connect_ex((lan, server.port)) != 0
    c.close()


# ---- 2. CSRF token ------------------------------------------------------------
def test_token_is_long_and_random(server):
    assert len(server.token) >= 43               # 32 bytes, url-safe base64


@pytest.mark.parametrize("path", ["/api/info", "/api/people", "/api/commits", "/api/files"])
def test_api_get_needs_token(server, path):
    assert server.request("GET", path, token=None)[0] == 403
    assert server.request("GET", path, token="wrong")[0] == 403
    assert server.request("GET", path)[0] == 200


@pytest.mark.parametrize("path", ["/api/edit", "/api/batch", "/api/purge", "/api/finish"])
def test_api_post_needs_token(server, path):
    assert server.request("POST", path, {}, token=None)[0] == 403
    assert server.request("POST", path, {}, token="wrong")[0] == 403


def test_get_never_changes_the_repo(server, repo):
    before = git(repo, "for-each-ref") + git(repo, "rev-parse", "HEAD")
    for p in ("/", "/style.css", "/api/info", "/api/people", "/api/commits?skip=0&limit=3", "/api/files?q=a"):
        server.request("GET", p)
    for p in ("/api/edit", "/api/batch", "/api/purge", "/api/finish"):          # a GET on a write route must not write
        assert server.request("GET", p)[0] == 404
    assert git(repo, "for-each-ref") + git(repo, "rev-parse", "HEAD") == before


# ---- 3. DNS rebinding / Host header -------------------------------------------
@pytest.mark.parametrize("host", ["evil.com", "evil.com:1", "127.0.0.1", "localhost", "127.0.0.1:1", "localhost:1",
                                  "127.0.0.1.evil.com", "", "[::1]"])
def test_bad_host_is_rejected(server, host):
    assert server.request("GET", "/", host=host)[0] == 403
    assert server.request("GET", "/api/info", host=host)[0] == 403


def test_good_hosts_are_accepted(server):
    assert server.request("GET", "/", host="127.0.0.1:%d" % server.port)[0] == 200
    assert server.request("GET", "/", host="localhost:%d" % server.port)[0] == 200


# ---- 4. injection through commit ids and push command -----------------------------
@pytest.mark.parametrize("bad", ["--output=x", "-x", "HEAD", "main", "HEAD~1", "abc1234", "zz" * 20, ""])
def test_non_hex_commit_ids_are_rejected(server, bad):
    c = server.commits()[0]
    assert server.api("POST", "/api/edit", edit_body(c, sha=bad))[0] == 400
    spec = {"scope": "selected", "shas": [bad], "author": {"name": "X", "email": "x@x"}, "dry": True}
    assert server.api("POST", "/api/batch", spec)[0] == 400


def test_sha_with_suffix_is_rejected(server):
    c = server.commits()[0]
    assert server.api("POST", "/api/edit", edit_body(c, sha=c["sha"] + "^"))[0] == 400


def test_push_command_is_shell_quoted(repo, tmp_path):
    import shlex
    from git_retcon import repo as repo_module
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))
    branch = "feat;touch${IFS}PWNED;$(id)"
    git(repo, "checkout", "-q", "-b", branch)
    git(repo, "push", "-q", "-u", "origin", branch)
    repo_module.REPO = str(repo)
    _, cmd = repo_module.upstream_info()
    parts = shlex.split(cmd)
    assert parts == ["git", "push", "--force-with-lease", "origin", branch]   # one argument, no shell syntax
    assert not (repo / "PWNED").exists()
    if os.name != "nt":
        # Prove it with a real shell: unquoted, the ; and $() would run commands.
        tail = cmd[len("git push --force-with-lease "):]
        out = subprocess.run(["sh", "-c", 'for a in %s; do echo "[$a]"; done' % tail], cwd=str(repo),
                             capture_output=True, text=True)
        assert out.stdout.splitlines() == ["[origin]", "[%s]" % branch]
        assert not (repo / "PWNED").exists()


def test_commit_message_never_reaches_a_command_line():
    src = package_source()
    assert "shell=True" not in src and "os.system" not in src and "os.popen" not in src


# ---- 5. XSS: static guard for the page ------------------------------------------
RISKY = re.compile(r"\b\w+\.(name|email|message|subject|sha|date|tz|push_cmd|push_cmds|branch|root|busy|backup|matched|path|error|gitignore|untrack_cmd|undo|ref|by_content|skipped_refs)\b|\bsubj\b")


def _strip_esc(expr):
    pat = re.compile(r"(?:esc|escList)\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)")
    while pat.search(expr):
        expr = pat.sub("", expr)
    return expr


def test_page_escapes_every_git_value():
    html = open(os.path.join(PKG, "index.html"), encoding="utf-8").read()
    script = html[html.index("<script>"):]
    bad = []
    for expr in re.findall(r"\$\{((?:[^{}]|\{[^{}]*\})*)\}", script):
        rest = _strip_esc(expr)
        rest = re.sub(r"\b\w+\.(name|sha)\s*(\?|===|!==)", "", rest)          # conditions, not output
        rest = re.sub(r"has\(\w+\.sha\)|commits\[0\]\.sha|\.slice\(", "", rest)
        if RISKY.search(rest):
            bad.append(expr)
    assert not bad, "git data inserted without esc(): %r" % bad


def test_page_has_no_dangerous_apis():
    html = open(os.path.join(PKG, "index.html"), encoding="utf-8").read()
    for word in ("eval(", "document.write", "new Function", "insertAdjacentHTML"):
        assert word not in html


def test_hostile_text_is_served_as_data_not_markup(server, repo):
    git(repo, "commit", "-q", "--allow-empty", "-m", "<img src=x onerror=alert(1)>")
    assert server.commits()[0]["message"] == "<img src=x onerror=alert(1)>"   # raw JSON; page escapes it


# ---- 6. response headers, size cap ------------------------------------------------
@pytest.mark.parametrize("path", ["/", "/style.css", "/api/info"])
def test_security_headers(server, path):
    _, r, _ = server.request("GET", path)
    assert "default-src 'none'" in r.getheader("Content-Security-Policy")
    assert "frame-ancestors 'none'" in r.getheader("Content-Security-Policy")
    assert r.getheader("X-Frame-Options") == "DENY"
    assert r.getheader("X-Content-Type-Options") == "nosniff"
    assert r.getheader("Referrer-Policy") == "no-referrer"
    assert r.getheader("Cache-Control") == "no-store"


def test_oversize_post_is_rejected(server):
    try:
        status = server.request("POST", "/api/edit", "x" * 2_000_000)[0]
    except ConnectionError:    # reset / aborted / broken pipe, depending on the OS
        status = 413           # the server closed the connection without reading the body
    assert status == 413


def test_token_only_appears_on_the_page_itself(server):
    assert server.token not in server.request("GET", "/style.css")[2].decode()
    assert server.token in server.request("GET", "/")[2].decode()


# ---- 7. purge: paths from the browser are never git arguments ----------------------------
from conftest import purge_spec


def _purge(server, *paths, **over):
    return server.api("POST", "/api/purge", purge_spec(*paths, **over))


@pytest.mark.parametrize("bad", ["../x", "a/../b", "..", "a/./b", ".", "/", "/etc/passwd", "a//b", "a\\b", "a\0b",
                                 "*/x", "src/*.py", "dir*/", "a" * 5000])
def test_purge_rejects_unsafe_paths(pserver, prepo, bad):
    """Rejected by the validator itself. A path that merely matched nothing would also be a 400,
    so check the reason: it must not be 'Nothing to do'."""
    before = git(prepo, "rev-parse", "HEAD")
    status, r = _purge(pserver, bad, dry=True)
    assert status == 400 and "Nothing to do" not in r["error"]
    assert git(prepo, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("bad", [[], ["", "  "], "config/secrets.env", None, [1], [["a"]]])
def test_purge_rejects_malformed_lists(pserver, bad):
    assert pserver.api("POST", "/api/purge", {"paths": bad, "dry": True})[0] == 400


def test_purge_rejects_oversize_lists_and_long_paths(pserver):
    too_many = ["config/secrets.env"] + ["f%d" % i for i in range(100)]          # 101 paths, the first one real
    status, r = _purge(pserver, *too_many, dry=True)
    assert status == 400 and "Too many" in r["error"]
    assert _purge(pserver, *too_many[:100], dry=True)[0] == 200                  # exactly 100 is fine


def test_purge_bad_empty_option_is_rejected(pserver):
    assert _purge(pserver, "config/secrets.env", empty="--all", dry=True)[0] == 400


@pytest.mark.parametrize("magic", [":(glob)**", ":(top)config", ":(exclude)README.md", ":/", ":(attr:x)", "--all", "-rf"])
def test_purge_path_text_is_never_interpreted_by_git(pserver, prepo, magic):
    """A path that looks like git pathspec magic or an option is just a name: it matches nothing."""
    before = git(prepo, "rev-parse", "HEAD")
    status, r = _purge(pserver, magic)
    assert status == 400 and "Nothing to do" in r["error"]
    assert git(prepo, "rev-parse", "HEAD") == before


no_colon_names = pytest.mark.skipif(sys.platform == "win32", reason="Windows can't have ':' in a file name; git refuses the path")


@no_colon_names
def test_purge_other_refs_check_does_not_apply_magic_to_patterns(pserver, prepo):
    """A name pattern that starts with ':(exclude)' must not be read by git as an exclude pathspec."""
    git(prepo, "branch", "feature")
    blob = git(prepo, "hash-object", "-w", "--stdin", input=b"x")
    git(prepo, "update-index", "--add", "--cacheinfo", "100644,%s,:(exclude)k.env" % blob)
    git(prepo, "commit", "-q", "-m", "odd name")
    status, r = _purge(pserver, ":(exclude)*.env", dry=True)
    assert status == 200 and r["matched"] == [":(exclude)k.env"] and r["other_refs"] == []


@no_colon_names
def test_purge_other_refs_check_does_not_apply_pathspec_magic(pserver, prepo):
    # A real file literally named like pathspec magic. If git read it as magic, ':(top)config' would
    # match config/ and warn about 'feature'; as plain text it matches only this odd file.
    git(prepo, "branch", "feature")
    blob = git(prepo, "hash-object", "-w", "--stdin", input=b"x")
    git(prepo, "update-index", "--add", "--cacheinfo", "100644,%s,:(top)config" % blob)
    git(prepo, "commit", "-q", "-m", "odd name")
    status, r = _purge(pserver, ":(top)config", dry=True)
    assert status == 200 and r["other_refs"] == []
    assert r["matched"] == [":(top)config"]


def test_purge_is_post_only_and_token_protected(pserver, prepo):
    before = git(prepo, "for-each-ref") + git(prepo, "rev-parse", "HEAD")
    assert pserver.request("GET", "/api/purge")[0] == 404
    assert pserver.request("POST", "/api/purge", purge_spec("config/secrets.env"), token=None)[0] == 403
    assert pserver.request("POST", "/api/purge", purge_spec("config/secrets.env"), token="wrong")[0] == 403
    assert pserver.request("POST", "/api/purge", purge_spec("config/secrets.env"), host="evil.com")[0] == 403
    assert git(prepo, "for-each-ref") + git(prepo, "rev-parse", "HEAD") == before


# ---- 8. purge phase 2: history search, untrack, finish ---------------------------------------
def _files(server, q):
    return server.api("GET", "/api/files?q=" + q)


def test_files_is_get_only_and_token_protected(pserver):
    assert pserver.request("GET", "/api/files", token=None)[0] == 403
    assert pserver.request("GET", "/api/files", token="wrong")[0] == 403
    assert pserver.request("GET", "/api/files", host="evil.com")[0] == 403
    assert pserver.request("POST", "/api/files", {})[0] == 404


def test_files_result_is_capped(pserver, prepo):
    for i in range(230):
        (prepo / ("f%03d.txt" % i)).write_text("x\n")
    git(prepo, "add", "-A")
    git(prepo, "commit", "-q", "-m", "many")
    status, r = _files(pserver, "")
    assert status == 200 and len(r["files"]) == 200 and r["total"] >= 230


def test_files_search_text_is_length_capped(pserver):
    assert _files(pserver, "a" * 200)[0] == 200
    status, r = _files(pserver, "a" * 201)
    assert status == 400 and "too long" in r["error"]


@pytest.mark.parametrize("q", ["--output=pwned.txt", "--all", ":(top)", "%00", "%0a--help", "../..", "*"])
def test_files_search_text_never_reaches_git(pserver, prepo, tmp_path, q):
    status, r = _files(pserver, q)
    assert status == 200 and r["files"] == []                       # just a filter that matches nothing
    assert not (prepo / "pwned.txt").exists() and not os.path.exists("pwned.txt")


def test_finish_demands_the_typed_phrase(pserver, prepo):
    status, r = pserver.api("POST", "/api/purge", {"paths": ["config/secrets.env"], "empty": "keep", "dry": False})
    assert status == 200
    before = git(prepo, "for-each-ref", "refs/git-retcon")
    for bad in ({}, {"confirm": "finish"}, {"confirm": "finish  purge"}, {"confirm": True}, {"dry": True}):
        status, r = pserver.api("POST", "/api/finish", bad)
        assert status == 400 and "confirm" in r["error"]
    assert git(prepo, "for-each-ref", "refs/git-retcon") == before


def test_finish_only_deletes_backup_refs(pserver, prepo):
    pserver.api("POST", "/api/purge", {"paths": ["config/secrets.env"], "empty": "keep", "dry": False})
    head = git(prepo, "rev-parse", "HEAD")
    git(prepo, "update-ref", "refs/git-retcon/keep-me", head)       # not a backup
    git(prepo, "branch", "feature")
    git(prepo, "tag", "v1")
    assert pserver.api("POST", "/api/finish", {"confirm": "finish purge"})[0] == 200
    refs = git(prepo, "for-each-ref", "--format=%(refname)").splitlines()
    assert "refs/git-retcon/keep-me" in refs and "refs/heads/feature" in refs and "refs/tags/v1" in refs
    assert not [r for r in refs if "backup-" in r]


@pytest.mark.parametrize("bad", ["yes", 1, ["x"], None])
def test_untrack_must_be_a_real_boolean(pserver, prepo, bad):
    index = git(prepo, "ls-files", "-s")
    head = git(prepo, "rev-parse", "HEAD")
    status, r = pserver.api("POST", "/api/purge", {"paths": ["config/secrets.env"], "empty": "keep", "dry": False, "untrack": bad})
    assert status == 400 and "Untrack" in r["error"]
    assert git(prepo, "rev-parse", "HEAD") == head and git(prepo, "ls-files", "-s") == index


@no_colon_names
def test_untrack_never_reads_paths_from_the_client(pserver, prepo):
    """It removes what the purge matched, found with git ls-files; a pattern or path that merely
    looks like git pathspec magic must not widen it."""
    (prepo / "keep.txt").write_text("k\n")
    (prepo / ":(top)evil").write_text("e\n")
    git(prepo, "--literal-pathspecs", "add", "-A")
    git(prepo, "commit", "-q", "-m", "extra")
    status, r = pserver.api("POST", "/api/purge", {"paths": [":(top)evil"], "empty": "keep", "dry": False, "untrack": True})
    assert status == 200 and r["untrack"] == {"done": True, "count": 1}
    left = git(prepo, "ls-files").splitlines()
    assert "keep.txt" in left and "config/secrets.env" in left and ":(top)evil" not in left


# ---- purge, phase 3: scope, content matching, many refs ------------------------------------------------------
@pytest.mark.parametrize("scope", ["--all", "everything", "ALL", "", None, 1, ["all"], True])
def test_purge_scope_must_be_one_of_the_known_values(pserver, prepo, scope):
    before = git(prepo, "for-each-ref")
    status, r = _purge(pserver, "config/secrets.env", scope=scope, dry=True)
    assert status == 400 and "Scope" in r["error"]
    assert git(prepo, "for-each-ref") == before


@pytest.mark.parametrize("blobs", ["true", "yes", 1, 0, None, ["abc"], {"x": 1}, "e69de29bb2d1d6434b8b29ae775ad8c28d6d68c8"])
def test_purge_blobs_needs_a_real_boolean_and_never_takes_ids_from_the_client(pserver, blobs):
    status, r = _purge(pserver, "config/secrets.env", blobs=blobs, dry=True)
    assert status == 400 and "Blobs must be true or false" in r["error"]


def test_purge_ref_list_from_the_client_is_ignored(pserver, prepo):
    """Which refs get rewritten comes from git, never from the request."""
    git(prepo, "branch", "feature", "main~2")
    git(prepo, "tag", "keepme", "main~2")
    status, r = _purge(pserver, "config/secrets.env", scope="all", refs=["refs/heads/nothing", "--all"],
                       branches=["--delete"], tags=[], dry=True)
    assert status == 200 and r["refs_total"] == 3                              # main, feature, keepme


def test_purge_path_text_stays_out_of_git_in_every_scope(pserver, prepo):
    before = git(prepo, "for-each-ref") + git(prepo, "rev-parse", "HEAD")
    for scope in ("branch", "all"):
        for magic in (":(glob)**", ":(top)config", "--all", "-rf"):
            status, r = _purge(pserver, magic, scope=scope, blobs=True)
            assert status == 400 and "Nothing to do" in r["error"]
    assert git(prepo, "for-each-ref") + git(prepo, "rev-parse", "HEAD") == before


def test_purge_everywhere_never_writes_in_a_preview(pserver, prepo):
    git(prepo, "branch", "feature", "main~2")
    git(prepo, "tag", "-a", "-m", "m", "v1", "main~2")
    before, objects = git(prepo, "for-each-ref"), git(prepo, "count-objects", "-v")
    status, r = _purge(pserver, "config/secrets.env", scope="all", blobs=True, untrack=True, dry=True)
    assert status == 200 and "untrack" not in r and "backup" not in r
    assert git(prepo, "for-each-ref") == before and git(prepo, "count-objects", "-v") == objects


def test_undo_commands_for_odd_ref_names_cannot_run_anything(pserver, prepo):
    """Branch names may hold ; $() and backticks. The commands we print for the user to paste are quoted."""
    git(prepo, "branch", "a;b$(id)`id`", "main~2")
    r = _purge(pserver, "config/secrets.env", scope="all")[1]
    odd = [c for c in r["undo"] if "$(id)" in c]
    assert odd and all("'refs/heads/a;b$(id)`id`'" in c for c in odd)
    assert all(c.startswith(("git reset --hard ", "git update-ref ")) for c in r["undo"])


def test_backup_refs_for_other_branches_live_only_under_the_backup_namespace(pserver, prepo):
    git(prepo, "branch", "feature", "main~2")
    git(prepo, "tag", "v1", "main~2")
    r = _purge(pserver, "config/secrets.env", scope="all")[1]
    refs = git(prepo, "for-each-ref", "--format=%(refname)", "refs/git-retcon").splitlines()
    assert refs and all(x.startswith("refs/git-retcon/backup-") for x in refs)
    assert all(b["backup"] in refs for b in r["backups"])
