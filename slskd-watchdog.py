#!/usr/bin/env python3
"""slskd watchdog: reconnects slskd to the Soulseek server when its session has gone stale.

Why this exists: slskd sometimes stays "Connected, LoggedIn" while the server has stopped
working for it. Searches come back with 0 results, other people's searches reach slskd but
it can't answer them (its log fills with "Failed to resolve search response: The wait timed
out"), and uploads stop because nobody can find the files. Disconnect + connect in the web
UI fixes it at once. This does the same thing, on a schedule (cron, every 10 min).

Signs it looks for:
  replies   5+ "Failed to resolve search response: The wait timed out"
            in the last 20 min                                           -> reconnect
  searches  a search in the last 20 min came back with 0 results         -> test search
  stuck     an upload stuck in Requested/Initializing 15+ min, or queued
            30+ min while upload slots are free                          -> test search
  quiet     no upload requested or finished for 24 h, session 24 h old
            (at most one such reconnect a day)                           -> reconnect
  routine   no test search for 3 h                                       -> test search
The test search (TEST_QUERY) is a common album; 0 results means the session is stale ->
reconnect. When the session is far gone, other people's searches stop reaching slskd too,
so hardly any failed replies get logged, and only a test search shows it.

Never reconnects while a transfer is moving (a reconnect would cut it), never more than
once per 30 min, and after 3 reconnects in 6 h it stops and sends one notice (NOTIFY_CMD)
instead. Quiet otherwise: what it does goes to LOG_FILE.

Settings come from the environment first and settings.env beside this script second
(see settings.example.env).

  slskd-watchdog.py              normal run (cron)
  slskd-watchdog.py --dry-run    show what it sees and would do; changes nothing, no test search
  slskd-watchdog.py --selftest   check the decision rules against made-up cases
"""
import json, os, re, shlex, sqlite3, subprocess, sys, time, uuid
import urllib.request, urllib.error
from datetime import datetime, timedelta, timezone


def read_settings(path):
    """KEY=value lines, with '#' comments, an optional 'export ' and optional quotes."""
    out = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:]
                k, sep, v = line.partition("=")
                if sep:
                    out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return out


_FILE = read_settings(os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.env"))


def setting(name, default=""):
    v = os.environ.get(name)
    return _FILE.get(name, default) if v is None else v


API = setting("SLSKD_URL", "http://127.0.0.1:5030").rstrip("/") + "/api/v0"
API_KEY = setting("SLSKD_API_KEY")
API_KEY_FILE = os.path.expanduser(setting("SLSKD_API_KEY_FILE"))
EVENTS_DB = os.path.expanduser(setting("SLSKD_EVENTS_DB"))   # optional: adds the "quiet" sign
CONTAINER = setting("SLSKD_CONTAINER", "slskd")                # empty: don't read slskd's log
UPLOAD_SLOTS = int(setting("SLSKD_UPLOAD_SLOTS", "10"))        # the same as slskd's own setting
STATE = os.path.expanduser(setting("STATE_FILE", "~/.local/state/slskd-watchdog/state.json"))
LOG = os.path.expanduser(setting("LOG_FILE", "~/.local/state/slskd-watchdog/watchdog.log"))
NOTIFY_CMD = setting("NOTIFY_CMD")                             # run as: NOTIFY_CMD "<title>" "<message>"

PROBE_TEXT = setting("TEST_QUERY", "radiohead ok computer")  # hundreds of results on a healthy session
REPLY_FAILS = 5                        # failed replies in WINDOW -> stale
WINDOW = timedelta(minutes=20)
STUCK_INIT = timedelta(minutes=15)
STUCK_QUEUE = timedelta(minutes=30)
QUIET_RECONNECT = timedelta(hours=24)
PROBE_EVERY = timedelta(hours=3)       # test searches for the "quiet"/"stuck" signs
COOLDOWN = timedelta(minutes=30)
MAX_RECONNECTS, MAX_SPAN = 3, timedelta(hours=6)

NOW = datetime.now(timezone.utc)
DRY = "--dry-run" in sys.argv


def ts(s):
    """slskd/.NET timestamps: up to 7 fraction digits, 'Z' or nothing (both UTC)."""
    if not s:
        return None
    s = s.rstrip("Z")
    m = re.match(r"(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)(?:\.(\d+))?", s)
    if not m:
        return None
    frac = (m.group(2) or "0")[:6].ljust(6, "0")
    return datetime.fromisoformat(f"{m.group(1).replace(' ', 'T')}.{frac}").replace(tzinfo=timezone.utc)


def log(msg):
    line = f"[{NOW.astimezone():%Y-%m-%d %H:%M}] {msg}"
    if DRY:
        print(line)
        return
    os.makedirs(os.path.dirname(LOG) or ".", exist_ok=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    if DRY:
        return
    os.makedirs(os.path.dirname(STATE) or ".", exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE)


# ---------------------------------------------------------------- slskd API

class Api:
    def __init__(self):
        self.key = API_KEY
        if not self.key and API_KEY_FILE:
            with open(API_KEY_FILE) as f:
                self.key = f.read().strip()
        self.server()   # slskd answers and takes the key

    def call(self, method, path, body=None, timeout=20):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(API + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.key:
            req.add_header("X-API-Key", self.key)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        return json.loads(raw) if raw.strip() else None

    def server(self):
        return self.call("GET", "/application")["server"]

    def transfers(self, kind):
        out = []
        for u in self.call("GET", f"/transfers/{kind}"):
            for d in u.get("directories", []):
                out.extend(d.get("files", []))
        return out

    def probe(self, st):
        """One test search; returns its result count. Removes itself from the search list."""
        sid = str(uuid.uuid4())
        st["probe_ids"] = (st.get("probe_ids", []) + [sid])[-20:]
        st["last_probe"] = NOW.isoformat()
        self.call("POST", "/searches", {"id": sid, "searchText": PROBE_TEXT,
                                        "searchTimeout": 15000, "responseLimit": 25})
        n = 0
        try:
            for _ in range(12):
                time.sleep(2)
                s = self.call("GET", f"/searches/{sid}")
                n = s.get("responseCount", 0)
                if n >= 5 or s.get("isComplete"):
                    break
        finally:
            try:
                self.call("DELETE", f"/searches/{sid}")
            except Exception:
                pass
        return n

    def reconnect(self):
        self.call("DELETE", "/server", "disconnected by the watchdog (stale session)")
        time.sleep(3)
        self.call("PUT", "/server")
        for _ in range(15):
            time.sleep(2)
            if self.server().get("isLoggedIn"):
                return True
        return False


# ---------------------------------------------------------------- what it sees

def docker_log_lines(since, timestamps=False):
    """slskd's own log, from Docker. Its lines carry no date, so ask for timestamps when needed."""
    cmd = ["docker", "logs"] + (["--timestamps"] if timestamps else []) + ["--since", since, CONTAINER]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError((r.stderr.strip().splitlines() or [f"docker logs exited {r.returncode}"])[-1])
    return (r.stdout + r.stderr).splitlines()


def last_events():
    """(last connect, last finished upload) from slskd's own event log, read-only."""
    con = sqlite3.connect(f"file:{EVENTS_DB}?mode=ro", uri=True, timeout=10)
    try:
        q = "select max(Timestamp) from Events where Type=?"
        conn = ts(con.execute(q, ("SoulseekClientConnected",)).fetchone()[0])
        up = ts(con.execute(q, ("UploadFileComplete",)).fetchone()[0])
    finally:
        con.close()
    return conn, up


def gather(api, st):
    s = {"notes": []}
    srv = api.server()
    s["logged_in"] = bool(srv.get("isLoggedIn"))
    s["transitioning"] = bool(srv.get("isTransitioning") or srv.get("isConnecting") or srv.get("isLoggingIn"))
    s["server_state"] = srv.get("state")

    # Only the timeout kind: the server not answering "where is this user?". (While
    # disconnected, slskd logs a different "must be connected" kind; that's not staleness.)
    log_ok, recent = bool(CONTAINER), []
    if log_ok:
        try:
            recent = docker_log_lines("20m")
        except (OSError, subprocess.SubprocessError, RuntimeError) as e:
            log_ok = False
            s["notes"].append(f"can't read the log of container {CONTAINER!r}: {e}")
    s["reply_fails"] = sum("Failed to resolve search response: The wait timed out" in l for l in recent)

    # Empty searches made by people using slskd (the web UI or other tools); skip ones
    # already checked and our own.
    skip = set(st.get("probe_ids", [])) | set(st.get("checked_searches", []))
    s["empty_searches"], s["empty_ids"] = [], []
    for x in api.call("GET", "/searches"):
        started = ts(x.get("startedAt"))
        if (x.get("isComplete") and x.get("id") not in skip and started
                and NOW - started < WINDOW and x.get("responseCount", 0) == 0):
            s["empty_searches"].append(x.get("searchText"))
            s["empty_ids"].append(x.get("id"))

    ups, downs = api.transfers("uploads"), api.transfers("downloads")
    s["moving"] = sum(f.get("state") == "InProgress" for f in ups + downs)
    s["uploading"] = sum(f.get("state") == "InProgress" for f in ups)
    stuck = []
    for f in ups:
        state, req = f.get("state", ""), ts(f.get("requestedAt") or f.get("enqueuedAt"))
        if not req:
            continue
        if state in ("Requested", "Initializing") and NOW - req > STUCK_INIT:
            stuck.append(f"{state} for {int((NOW - req).total_seconds() // 60)} min")
        elif state == "Queued, Locally" and NOW - req > STUCK_QUEUE:
            stuck.append(f"queued for {int((NOW - req).total_seconds() // 60)} min")
    s["stuck"] = stuck
    s["free_slots"] = s["uploading"] < UPLOAD_SLOTS

    # Last upload activity: the newest finished upload (slskd's event log) or the newest
    # upload request (slskd's log). The session's age comes from the event log only.
    conn, last_up = None, None
    if EVENTS_DB:
        try:
            conn, last_up = last_events()
        except sqlite3.Error as e:
            s["notes"].append(f"can't read {EVENTS_DB}: {e}")
    if log_ok:
        try:
            day = docker_log_lines("24h", timestamps=True)
        except (OSError, subprocess.SubprocessError, RuntimeError) as e:
            day = []
            s["notes"].append(f"can't read the log of container {CONTAINER!r}: {e}")
        for l in day:
            if "Upload of" in l and l.rstrip().endswith("requested"):
                t = ts(l.split(" ", 1)[0])
                if t and (last_up is None or t > last_up):
                    last_up = t
    s["session_age"] = (NOW - conn) if conn else None
    s["upload_quiet"] = (NOW - last_up) if last_up else None
    return s


# ---------------------------------------------------------------- what it does

def decide(s, st, now=None):
    """-> (want, reason). want: None, 'probe', 'reconnect' or 'connect'. Pure, so --selftest can check it."""
    now = now or NOW
    if not s["logged_in"]:
        if s["transitioning"]:
            return None, f"slskd is {s['server_state']}; leaving it to its own retry"
        return "connect", f"slskd is not logged in ({s['server_state']})"
    if s["reply_fails"] >= REPLY_FAILS:
        return "reconnect", f"{s['reply_fails']} answers to other people's searches failed in 20 min"
    if s["empty_searches"]:
        return "probe", f"search {s['empty_searches'][0]!r} came back empty"
    last_probe = ts(st.get("last_probe"))
    may_probe = not last_probe or now - last_probe > PROBE_EVERY
    if s["stuck"] and s["free_slots"] and may_probe:
        return "probe", f"upload {s['stuck'][0]}"
    age, quiet = s["session_age"], s["upload_quiet"]
    last_rc = ts(st.get("last_quiet_reconnect"))
    if (age is not None and age > QUIET_RECONNECT and (quiet is None or quiet > QUIET_RECONNECT)
            and (not last_rc or now - last_rc > QUIET_RECONNECT)):
        hours = "ever" if quiet is None else f"{quiet.total_seconds() / 3600:.0f} h"
        return "reconnect", f"no uploads for {hours}"
    if may_probe:
        return "probe", "routine check"
    return None, "healthy"


def gate(s, st, now=None):
    """May we reconnect right now? -> (ok, why_not)."""
    now = now or NOW
    if s["moving"]:
        return False, f"{s['moving']} transfer(s) moving; trying again next run"
    recent = [t for t in map(ts, st.get("reconnects", [])) if t and now - t < MAX_SPAN]
    if recent and now - max(recent) < COOLDOWN:
        return False, "reconnected less than 30 min ago"
    if len(recent) >= MAX_RECONNECTS:
        return False, "giveup"
    return True, ""


def notify_once(st, key, msg):
    """One notice a day per kind. NOTIFY_CMD gets a title and a message; unset = stderr."""
    today = NOW.astimezone().strftime("%Y-%m-%d")
    if st.get("notified", {}).get(key) == today or DRY:
        return
    if NOTIFY_CMD:
        try:
            r = subprocess.run(shlex.split(NOTIFY_CMD) + ["slskd", msg],
                               capture_output=True, text=True, timeout=60)
            sent = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            sent = False
    else:
        print(f"slskd: {msg}", file=sys.stderr)
        sent = True
    if sent:
        st.setdefault("notified", {})[key] = today


def run():
    st = load_state()
    try:
        api = Api()
    except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
        # slskd being down is for whatever watches the service itself; just note it.
        log(f"can't reach slskd's API: {e}")
        return
    s = gather(api, st)
    for note in s["notes"]:
        log(note)
    want, reason = decide(s, st)

    if DRY:
        quiet = s["upload_quiet"]
        print(f"server: {s['server_state']}  failed replies (20 min): {s['reply_fails']}  "
              f"empty searches: {len(s['empty_searches'])}  moving: {s['moving']}  stuck: {len(s['stuck'])}")
        print(f"session age: {s['session_age']}  since last upload: {quiet}")
        print(f"decision: {want or 'nothing'} ({reason})")
        return

    if s["empty_ids"]:
        st["checked_searches"] = (st.get("checked_searches", []) + s["empty_ids"])[-50:]

    if want == "probe":
        n = api.probe(st)
        if n:
            # A routine check, or an empty search when the test search is fine (nobody has
            # it), isn't news: no log line.
            if not s["empty_searches"] and reason != "routine check":
                log(f"{reason}; test search got {n} results, so the session is fine")
            save_state(st)
            return
        reason += f"; test search {PROBE_TEXT!r} got 0 results"
        want = "reconnect"

    if want in ("reconnect", "connect"):
        ok, why = gate(s, st)
        if not ok:
            if why == "giveup":
                log(f"stale again ({reason}), but already reconnected {MAX_RECONNECTS}x in 6 h; not trying")
                notify_once(st, "giveup", "slskd keeps losing its Soulseek session: the watchdog "
                            f"reconnected it {MAX_RECONNECTS} times in 6 hours and it went stale again. "
                            f"Log: {LOG}")
            else:
                log(f"stale ({reason}), waiting: {why}")
            save_state(st)
            return
        if want == "connect":
            api.call("PUT", "/server")
            time.sleep(10)
            good = api.server().get("isLoggedIn")
        else:
            good = api.reconnect()
        st.setdefault("reconnects", []).append(NOW.isoformat())
        st["reconnects"] = st["reconnects"][-20:]
        if "no uploads" in reason and want == "reconnect":
            st["last_quiet_reconnect"] = NOW.isoformat()
        if not good:
            log(f"reconnected ({reason}) but it didn't log back in")
            notify_once(st, "nologin", "slskd didn't log back in to Soulseek after the watchdog "
                        f"reconnected it. Log: {LOG}")
            save_state(st)
            return
        time.sleep(5)
        n = api.probe(st)
        log(f"reconnected ({reason}); test search after: {n} results")
        save_state(st)
        return

    save_state(st)


# ---------------------------------------------------------------- self-test

def selftest():
    now = datetime(2026, 1, 15, 20, 0, tzinfo=timezone.utc)
    h = lambda n: timedelta(hours=n)
    base = dict(logged_in=True, transitioning=False, server_state="Connected, LoggedIn",
                reply_fails=0, empty_searches=[], moving=0, uploading=0, stuck=[],
                free_slots=True, session_age=h(5), upload_quiet=h(1))
    cases = [
        ("healthy, tested 1 h ago", {}, {"last_probe": (now - h(1)).isoformat()}, None),
        ("healthy, not tested for 4 h", {}, {"last_probe": (now - h(4)).isoformat()}, "probe"),
        ("failed replies", {"reply_fails": 9}, {"last_probe": (now - h(1)).isoformat()}, "reconnect"),
        ("a few failed replies is normal", {"reply_fails": 2}, {"last_probe": (now - h(1)).isoformat()}, None),
        ("empty search, even if just tested", {"empty_searches": ["some rare demo tape"]},
         {"last_probe": (now - h(0.2)).isoformat()}, "probe"),
        ("stuck upload", {"stuck": ["Initializing for 40 min"]}, {}, "probe"),
        ("stuck but tested an hour ago", {"stuck": ["queued for 50 min"]},
         {"last_probe": (now - h(1)).isoformat()}, None),
        ("quiet 30 h", {"session_age": h(30), "upload_quiet": h(30)},
         {"last_probe": (now - h(1)).isoformat()}, "reconnect"),
        ("quiet 30 h, fresh session", {"session_age": h(2), "upload_quiet": h(30)},
         {"last_probe": (now - h(1)).isoformat()}, None),
        ("quiet 30 h, quiet-reconnected 5 h ago", {"session_age": h(26), "upload_quiet": h(30)},
         {"last_quiet_reconnect": (now - h(5)).isoformat(), "last_probe": (now - h(1)).isoformat()}, None),
        ("never uploaded, old session", {"session_age": h(30), "upload_quiet": None}, {}, "reconnect"),
        ("quiet 30 h, no event log (session age unknown)", {"session_age": None, "upload_quiet": h(30)},
         {"last_probe": (now - h(1)).isoformat()}, None),
        ("logged out, slskd retrying", {"logged_in": False, "transitioning": True, "server_state": "Connecting"}, {}, None),
        ("logged out, idle", {"logged_in": False, "server_state": "Disconnected"}, {}, "connect"),
    ]
    bad = 0
    for name, over, st, expect in cases:
        got, why = decide({**base, **over}, st, now)
        ok = got == expect
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} {name}: {got} ({why})")
    gates = [
        ("transfer moving", {"moving": 1}, {}, False),
        ("cooldown", {}, {"reconnects": [(now - timedelta(minutes=10)).isoformat()]}, False),
        ("3 in 6 h", {}, {"reconnects": [(now - h(n)).isoformat() for n in (1, 2, 3)]}, False),
        ("2 in 6 h, last 1 h ago", {}, {"reconnects": [(now - h(n)).isoformat() for n in (1, 2)]}, True),
        ("old reconnects don't count", {}, {"reconnects": [(now - h(n)).isoformat() for n in (7, 8, 9)]}, True),
    ]
    for name, over, st, expect in gates:
        got, why = gate({**base, **over}, st, now)
        ok = got == expect
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} gate {name}: {got} {why}")
    for raw, want in [("2026-01-15T20:10:33.3515759Z", "2026-01-15 20:10:33.351575+00:00"),
                      ("2025-03-02T02:58:11.1710458", "2025-03-02 02:58:11.171045+00:00"),
                      ("2026-01-15 20:06:52.140306", "2026-01-15 20:06:52.140306+00:00"),
                      ("2026-01-15T20:06:52.140306123Z", "2026-01-15 20:06:52.140306+00:00")]:
        ok = str(ts(raw)) == want
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} time {raw} -> {ts(raw)}")
    print("all good" if not bad else f"{bad} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    run()
