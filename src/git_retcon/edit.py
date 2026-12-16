"""Editing commit metadata: one commit (rewrite) or many (batch), including the date spread."""
import random, re
from datetime import datetime, timedelta, timezone

from .engine import run_rewrite
from .repo import commit_sha, gits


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
    Working hours may run past midnight (end before start, e.g. 21:30 -> 13:30): such a window
    belongs to the day it starts on. Random points are drawn in 'working time' (nights/weekends
    squeezed out), then spread by the gap, so the minimum spacing always holds. Same seed -> same result."""
    tz, off = parse_tz(d.get("tz"), "Dates")
    start, end = parse_dt(d.get("start"), "Start"), parse_dt(d.get("end"), "End")
    try:
        hs = datetime.strptime(d.get("from", "09:00"), "%H:%M").time()
        he = datetime.strptime(d.get("to", "18:00"), "%H:%M").time()
    except ValueError:
        raise ValueError("Working hours: pick a start and end time")
    if end <= start:
        raise ValueError("End must be after start")
    if he == hs:
        raise ValueError("Working hours must start and end at different times")
    gap = max(1, int(d.get("gap") or 60))
    overnight = he < hs
    epoch0 = datetime(1970, 1, 1)
    ts = lambda x: int((x - epoch0).total_seconds())
    wins, days = [], []
    # An overnight window that began the day before the range starts can still reach into it.
    day = start.date() - timedelta(days=1 if overnight else 0)
    while day <= end.date():
        if not (d.get("weekdays") and day.weekday() >= 5):     # weekday of the day the window starts
            wa = datetime.combine(day, hs)
            wb = datetime.combine(day + timedelta(days=1 if overnight else 0), he)
            a, b = max(wa, start), min(wb, end)
            if b > a:
                wins.append((ts(a), ts(b)))
                days.append(day)
        day += timedelta(days=1)
    total = sum(b - a for a, b in wins)
    free = total - (n - 1) * gap
    if free < 0:
        need = (n - 1) * gap
        hm = lambda sec: f"{sec // 3600}h {sec % 3600 // 60}m"
        if not wins:
            have = "no working hours fall inside the range"
        else:
            span = f"{days[0]:%b} {days[0].day} only" if len(days) == 1 else f"across {len(days)} days"
            have = f"only {hm(total)} of working hours fall inside the range ({span})"
        fixes = "Widen the range, widen the working hours, shorten the gap" + (", or allow weekends." if d.get("weekdays") else ".")
        raise ValueError(f"Not enough working time: {n} commits {gap // 60} min apart need about {hm(need)}, but {have}. {fixes}")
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
