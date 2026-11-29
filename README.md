# slskd watchdog

I share music on Soulseek with [slskd](https://github.com/slskd/slskd), which runs in Docker on a
small Linux server I keep at home. Every so often its session with the Soulseek server goes stale
while slskd itself still says everything is fine. The web UI shows "Connected, LoggedIn", but
searches come back with nothing, other people's searches can't be answered, and uploads stop because
nobody can find the files. Clicking disconnect and then connect in the web UI fixes it at once. The
hard part is noticing, because nothing looks wrong until you go looking.

This is a small Python script that does the noticing. Cron runs it every 10 minutes, it looks at
what slskd is doing through its API and its log, and when the session has gone stale it does the
same disconnect and connect, then runs a test search to make sure it worked. It's careful about it:
it never reconnects while a file is moving, never more than once in 30 minutes, and if it has had to
do it three times in six hours it stops and sends a notice instead. When everything is fine it
doesn't say anything at all.

It isn't part of slskd and isn't made by its authors. It talks to slskd through its API, the same way
the web UI does, and it never changes any of slskd's settings.

## What's going on when it goes stale

Soulseek works through a central server. slskd stays logged in to it, sends its searches through
it, gets other people's searches from it, and asks it where another user is whenever it needs to
reach them, for example to send them the results of their search. When the session goes stale, the
connection to the server is still open, which is why slskd keeps saying "Connected, LoggedIn", but
as far as I can tell the server has stopped doing its part for that session. That's what this line
in slskd's log means:

```
Failed to resolve search response: The wait timed out
```

slskd found a match for someone's search, asked the server where that person is, and never got an
answer. One or two of those now and then are normal. Five or more in 20 minutes is what the
watchdog treats as stale.

Disconnecting and connecting logs in from scratch, which gives slskd a brand new session, and
everything comes back right away. That's all the watchdog does too.

When a session is far gone, other people's searches stop reaching slskd at all, so hardly any of
those errors get logged, and the only way to see it is to search for something that's always there
and get nothing back. That's why the watchdog also runs its own test search now and then.

## What it looks for

| Sign | What it does |
|---|---|
| 5 or more of those "wait timed out" lines in slskd's log in the last 20 minutes | reconnects |
| A search made in slskd in the last 20 minutes came back with 0 results | test search |
| An upload stuck in Requested or Initializing for 15+ minutes, or queued for 30+ minutes while upload slots are free | test search (at most every 3 hours) |
| No upload requested or finished for 24 hours, and the session is more than 24 hours old | reconnects (at most once a day) |
| No test search for 3 hours | test search |

The test search is `TEST_QUERY`, a common album that always finds plenty on a healthy session. If it
gets 0 results, the session is stale and the watchdog reconnects. Its own test searches are removed
from slskd's search list afterwards, so they don't pile up, and they never count as an empty search.
Each empty search is only looked at once.

An empty search isn't always a stale session, since sometimes nobody has the thing. That's why an
empty search only leads to a test search, and only the test search coming back empty leads to a
reconnect.

If slskd isn't logged in at all, the watchdog connects it. If slskd is already busy connecting or
logging in, it's left alone, because slskd retries on its own.

## The safety rules

- It NEVER reconnects while a transfer is moving, up or down, because a reconnect would cut it off.
  It waits and tries again on the next run.
- It reconnects at most once in 30 minutes.
- After 3 reconnects in 6 hours it gives up. It writes one line to its log and sends one notice a
  day through `NOTIFY_CMD`, because at that point reconnecting again isn't helping and a person
  should take a look.
- If it reconnects and slskd doesn't log back in, it sends a notice too.
- The "no uploads for 24 hours" reconnect happens at most once a day, so a quiet day doesn't turn
  into a reconnect every 10 minutes.
- Routine test searches that come back fine aren't written down. The log only gets the runs where
  something happened: a reconnect, a reconnect it held back and why, a stuck upload that turned out
  to be fine, or a problem reading slskd's log or event log.

## What it needs

- Python 3.8 or newer. It only uses the standard library, so there's nothing to install.
- slskd with an API key that has the `readwrite` role. Connecting, disconnecting and searching all
  need it. A `readonly` key is enough for `--dry-run`.
- If slskd runs in Docker, the watchdog reads its log with `docker logs`, so the user that runs it
  has to be allowed to use Docker (in the `docker` group, usually).
- Optionally, read access to slskd's event log (see below).

## Setting it up

First give slskd an API key. In `slskd.yml`:

```yaml
web:
  authentication:
    api_keys:
      watchdog:
        key: <a long random string, 16 to 255 characters>
        role: readwrite
```

`openssl rand -hex 24` makes a good one. Then restart slskd. You can add a `cidr:` line to say where
the key may be used from, but if slskd runs in Docker, requests from the host usually come in from
Docker's own network (often somewhere in `172.16.0.0/12`), not from `127.0.0.1`.

Then:

```bash
git clone https://github.com/franz-rosenzweig/slskd-watchdog
cd slskd-watchdog
cp settings.example.env settings.env   # then fill in the key and the paths
python3 slskd-watchdog.py --selftest
python3 slskd-watchdog.py --dry-run
```

The dry run shows what it sees and what it would do, without doing it:

```
server: Connected, LoggedIn  failed replies (20 min): 0  empty searches: 0  moving: 0  stuck: 0
session age: 5:02:41.118301  since last upload: 0:47:09.552873
decision: probe (routine check)
```

"probe" is the test search. On the first run there's no test search on record yet, so a routine
one is always due.

When that looks right, add it to cron:

```
*/10 * * * * flock -n /tmp/slskd-watchdog.lock python3 /path/to/slskd-watchdog/slskd-watchdog.py >> ~/slskd-watchdog-cron.log 2>&1
```

`flock` keeps two runs from overlapping, since a run with a reconnect and a test search can take
about a minute.

## Settings

They come from the environment first and `settings.env` (next to the script) second.

| Setting | Default | What it's for |
|---|---|---|
| `SLSKD_URL` | `http://127.0.0.1:5030` | slskd's web address, with the URL base if you set one |
| `SLSKD_API_KEY` | | the API key |
| `SLSKD_API_KEY_FILE` | | a file that holds the key, used when `SLSKD_API_KEY` is empty |
| `SLSKD_EVENTS_DB` | off | slskd's event log, `data/events.db` in its app folder |
| `SLSKD_CONTAINER` | `slskd` | the Docker container slskd runs in; empty if it isn't in Docker |
| `SLSKD_UPLOAD_SLOTS` | `10` | your upload slots, the same number as in `slskd.yml` |
| `TEST_QUERY` | `radiohead ok computer` | the test search |
| `STATE_FILE` | `~/.local/state/slskd-watchdog/state.json` | what it remembers between runs |
| `LOG_FILE` | `~/.local/state/slskd-watchdog/watchdog.log` | what it did |
| `NOTIFY_CMD` | stderr | run as `$NOTIFY_CMD "<title>" "<message>"` when it gives up |

The state file holds the time of the last test search, the ids of its own test searches, the empty
searches it already checked, when it reconnected, and which notices went out today. If you delete
it, the watchdog starts over: it forgets how often it has reconnected and runs a routine test search.

Times in the log are the machine's local time, so set `TZ` if the server runs on UTC and you'd
rather read your own.

### The event log is optional

slskd keeps an event log in `data/events.db` in its app folder (inside the official Docker image
that's `/app/data/events.db`, so it's in whatever folder you mount at `/app`). The watchdog only
reads it, and only for two things: when slskd last connected to the server, and when an upload last
finished.

The first one is what the "no uploads for 24 hours" sign needs, because it only reconnects a quiet
session that's more than a day old. Without the event log, that sign is skipped and the watchdog goes
by the other four. It still sees upload requests in slskd's log; it just can't tell how old the
session is.

### If slskd doesn't run in Docker

Set `SLSKD_CONTAINER` to nothing. Then the watchdog can't see the "wait timed out" lines or the upload
requests, which leaves the empty searches, the stuck uploads, the test searches and, with the event
log, the quiet sign. The routine test search still catches a stale session; it can just take up to
3 hours.

## Running it in Docker

If you'd rather not run it on the host, there's a small Dockerfile. The image has the Docker command
line in it as well as Python, because the watchdog reads slskd's log with `docker logs`, which means
the container gets the Docker socket. That gives it full control of Docker, the same as being in the
`docker` group on the host, so only do this if you're fine with that.

```bash
docker build -t slskd-watchdog .
```

And the cron line (one line):

```
*/10 * * * * flock -n /tmp/slskd-watchdog.lock docker run --rm --network host -v /var/run/docker.sock:/var/run/docker.sock -v /path/to/slskd/data:/slskd-data:ro -v /path/to/watchdog-state:/state --env-file /path/to/slskd-watchdog/settings.env -e SLSKD_EVENTS_DB=/slskd-data/events.db -e STATE_FILE=/state/state.json -e LOG_FILE=/state/watchdog.log slskd-watchdog >> ~/slskd-watchdog-cron.log 2>&1
```

`--network host` lets it reach slskd at `127.0.0.1:5030` the same way the host does. Put the key
itself in `SLSKD_API_KEY` here, since a key file would have to be mounted in too. Docker reads the
settings file as it is, so keep the values without quotes. `NOTIFY_CMD` runs inside the container, so
it has to point at something that's there, like a small script you mount in.

## Using it

- `python3 slskd-watchdog.py` is the normal run, the one cron does.
- `python3 slskd-watchdog.py --dry-run` shows what it sees and what it would do. It changes nothing,
  doesn't run a test search, and doesn't write the state or the log.
- `python3 slskd-watchdog.py --selftest` checks the decision rules against made-up cases. It doesn't
  need slskd at all.

## License

MIT, see [LICENSE](LICENSE).
