"""Shared helpers: throwaway git repos and a real git-retcon server on a free port."""
import http.client
import json
import os
import re
import subprocess
import sys
import time

import pytest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Old Name", "GIT_AUTHOR_EMAIL": "old@example.com",
    "GIT_COMMITTER_NAME": "Old Name", "GIT_COMMITTER_EMAIL": "old@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(repo, *args, input=None):
    p = subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args], input=input,
                       capture_output=True, env={**os.environ, **GIT_ENV})
    if p.returncode:
        raise RuntimeError(p.stderr.decode("utf-8", "replace"))
    return p.stdout.decode("utf-8", "replace").strip()


def make_repo(path, messages=("first", "second", "third", "fourth", "fifth")):
    path.mkdir()
    git(path, "init", "-q")
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")   # works on every git version
    for i, m in enumerate(messages):
        with open(str(path / "f.txt"), "a") as f:
            f.write("line %d\n" % i)
        git(path, "add", "f.txt")
        git(path, "commit", "-q", "-m", m)
    return path


def commit_files(repo, files, message):
    """Commit {path: text} changes; a value of None deletes the path."""
    for name, text in files.items():
        f = repo / name
        if text is None:
            git(repo, "rm", "-q", "--", name)
            continue
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        git(repo, "add", "--", name)
    git(repo, "commit", "-q", "--allow-empty", "-m", message)


def make_purge_repo(path):
    """init -> secret only -> app -> (empty on purpose) -> edit both. Purging config/secrets.env
    leaves the 'secret only' commit empty and the 'empty on purpose' commit alone."""
    path.mkdir()
    git(path, "init", "-q")
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    commit_files(path, {"README.md": "hi\n"}, "init")
    commit_files(path, {"config/secrets.env": "KEY=1\n"}, "add secret")
    commit_files(path, {"src/app.py": "print(1)\n", "build/out.bin": "bin\n"}, "add app")
    commit_files(path, {}, "empty on purpose")
    commit_files(path, {"config/secrets.env": "KEY=2\n", "src/app.py": "print(2)\n"}, "touch both")
    return path


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo")


@pytest.fixture
def prepo(tmp_path):
    return make_purge_repo(tmp_path / "prepo")


class Server:
    def __init__(self, repo):
        self.repo = repo
        env = {**os.environ, **GIT_ENV, "PYTHONUNBUFFERED": "1", "PYTHONPATH": SRC}
        self.proc = subprocess.Popen([sys.executable, "-m", "git_retcon", str(repo), "--no-open", "--port", "0"],
                                     stdout=subprocess.PIPE, text=True, env=env)
        out = self.proc.stdout.readline() + self.proc.stdout.readline()
        m = re.search(r"127\.0\.0\.1:(\d+)", out)
        assert m, "server did not start: " + out
        self.port = int(m.group(1))
        self.token = None
        try:
            _, _, body = self.request("GET", "/")
            self.token = re.search(r'TOKEN="([^"]+)"', body.decode()).group(1)
        except Exception:
            self.stop()
            raise

    def request(self, method, path, body=None, token="__default__", host=None, headers=None):
        """Return (status, response, raw_body). JSON bodies are sent for dict payloads."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = {"Host": host if host is not None else "127.0.0.1:%d" % self.port}
        tok = self.token if token == "__default__" else token
        if tok:
            h["X-Token"] = tok
        data = None
        if body is not None:
            data = body if isinstance(body, (bytes, str)) else json.dumps(body)
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        c.request(method, path, data, h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, r, raw

    def api(self, method, path, body=None, **kw):
        status, r, raw = self.request(method, path, body, **kw)
        return status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw)

    def commits(self, limit=50):
        return self.api("GET", "/api/commits?limit=%d" % limit)[1]["commits"]

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.proc.stdout.close()


@pytest.fixture
def server(repo):
    s = Server(repo)
    yield s
    s.stop()


def edit_body(c, **over):
    b = {"sha": c["sha"], "message": c["message"], "author": dict(c["author"]), "committer": dict(c["committer"])}
    b.update(over)
    return b


def batch_spec(**over):
    s = {"scope": "all", "shas": [], "author": {"name": "", "email": ""}, "committer": {"name": "", "email": ""},
         "match": {"email": ""}, "remove": "", "dry": False}
    s.update(over)
    return s


@pytest.fixture
def pserver(prepo):
    s = Server(prepo)
    yield s
    s.stop()


def purge_spec(*paths, **over):
    s = {"paths": list(paths), "empty": "keep", "dry": False}
    s.update(over)
    return s
