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
import argparse, json, os, random, re, secrets, shlex, socketserver, subprocess, sys, threading, time, webbrowser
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


def run_rewrite(selected, transform, dry=False, require=False):
    """Apply transform(header_lines, body) -> (lines, body, notes) to the selected commits
    (None = every commit) and replay everything after them. Unchanged commits keep their hash."""
    busy = in_progress()
    if busy:
        raise ValueError(f"A {busy} is in progress in this repo. Finish or abort it first.")
    head = gits("rev-parse", "HEAD")
    rows = [l.split() for l in gits("rev-list", "--reverse", "--topo-order", "--parents", head).splitlines()]
    if selected is not None and require and not selected <= {r[0] for r in rows}:
        raise ValueError("That commit isn't on the current branch.")
    new, changed = {}, []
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
        lines, notes = header.split("\n"), []
        if sel:
            lines, body, notes = transform(lines, body, c)
            if notes:
                changed.append({"sha": c, "subject": body.split("\n", 1)[0], "notes": notes})
        if not notes and np_ == ps:
            new[c] = c
            continue
        if dry:
            new[c] = "~" + c
            continue
        lines, k = drop_sig(lines), 0
        for n, ln in enumerate(lines):
            if ln.startswith("parent "):
                lines[n] = "parent " + np_[k]
                k += 1
        data = ("\n".join(lines) + "\n\n" + body).encode("utf-8", "surrogateescape")
        new[c] = gits("hash-object", "-t", "commit", "-w", "--stdin", input=data)

    up, cmd = upstream_info()
    on_remote = set(gits("rev-list", up).split()) if up and changed else set()
    res = {"changed": len(changed), "total": len(rows), "items": changed[:60],
           "rewritten": sum(1 for c in new if new[c] != c),
           "pushed": any(c["sha"] in on_remote for c in changed), "push_cmd": cmd}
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
            "busy": in_progress(), "dirty": is_dirty()}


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
            if self.path not in ("/api/edit", "/api/batch"):
                return self.json(404, {"error": "not found"})
            with LOCK:
                if self.path == "/api/batch":
                    return self.json(200, batch(body, bool(body.get("dry"))))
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
