"""The worker: reads Time Doctor on a schedule, then decides on nudges.

One long-running process (systemd unit `pace-worker`), separate from the web
app. The web app asks for an early fetch through the database
(db.request_fetch); the worker looks for that every 30 seconds.

Cadence: hours are flexible, so the same every day: every
PACE_FETCH_EVERY_MIN (20) from an hour before the nudge window to an hour
after it, PACE_FETCH_IDLE_EVERY_MIN (120) through the night, so late work
still shows up.

Several people: the worker reads for everyone who has given a Time Doctor
login (and the owner, with the env login from the single-user days), one
after another, each on their own cadence and in their own time zone.

What a read covers: yesterday and today, which is where new time lands; the
whole month once a day, for time edited after the fact; and, once, the last
six months, in the person's own days, but never before Time Doctor 2's first
day (timedoctor.SINCE): the Classic days before it stay as they were.

Each person's API session (token, company, user id) is kept encrypted in
their kv between reads, so a read every 20 minutes isn't a login every 20
minutes.
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
from datetime import date, datetime, timedelta, timezone

from . import db, nudges, secrets
from .config import settings
from .timedoctor import SINCE, FetchError, fetch_days

log = logging.getLogger(__name__)
TICK = 30

# Months of history kept for the dashboard's "last 6 months" and the month
# browser, read once and then left alone (finished months don't change).
HISTORY_MONTHS = 6

# kv keys. The history mark names the zone it was read in: changing the
# time zone in settings re-splits the days, so the history is read again.
HISTORY_KEY = "history_read"
MONTH_KEY = "month_reread_on"
SESSION_KEY = "td_session"


def month_start(d: date, back: int) -> date:
    """The first day of the month `back` months before d's."""
    i = d.year * 12 + d.month - 1 - back
    return date(i // 12, i % 12 + 1, 1)


def fetch_span(today: date) -> tuple[date, date]:
    """This month so far; in the first days of a month, last month too.

    Time Doctor time can be edited after the fact (manual time, a deleted
    stretch). Re-reading last month for a few days lets its final numbers
    settle before it stops being read.
    """
    first = today.replace(day=1)
    if today.day <= 3:
        first = (first - timedelta(days=1)).replace(day=1)
    return first, today


def history_start(today: date) -> date:
    """The oldest day ever read: six months back, but not before Time Doctor 2 began."""
    return max(month_start(today, HISTORY_MONTHS), SINCE)


def days_to_read(today: date, history_read: str | None, month_reread_on: str | None, zone: str) -> list[date]:
    """The days the next read covers, oldest first, always ending today."""
    oldest = history_start(today)
    read_zone, _, read_from = (history_read or "").partition(":")
    if read_zone != zone or not read_from or date.fromisoformat(read_from) > oldest:
        start = oldest
    elif month_reread_on != today.isoformat():
        start = max(fetch_span(today)[0], oldest)
    else:
        start = max(today - timedelta(days=1), oldest)
    return [start + timedelta(days=n) for n in range((today - start).days + 1)]


def ingest(user: str, seconds: dict[date, int]) -> None:
    """Store a read of someone's hours."""
    db.put_days(user, seconds)


def run_nudges(user: str, now: datetime) -> list[int]:
    prefs = db.get_prefs(user)
    today = now.astimezone(prefs.zone).date()
    good = db.last_good_fetch(user)
    last_good = datetime.fromisoformat(good["finished_at"]) if good else None
    hours = db.hours(user, today.replace(day=1) - timedelta(days=120), today)
    made = []
    for n in nudges.evaluate(prefs, hours, now, last_good):
        nid = db.add_nudge(user, n.key, n.level, n.title, n.body)
        if nid is not None:
            log.info("%s: nudge %s: %s", user, n.key, n.title)
            made.append(nid)
            tell_friday(user, n.title, n.body)
    return made


def tell_friday(user: str, title: str, body: str) -> None:
    """The nudge as a notice in Friday (NATS notify.<user>; Friday pushes it to the phone).
    Optional (PACE_NATS_URL); a failure is logged, never raised: the app's own list has it."""
    s = settings()
    if not s.nats_url:
        return
    import json
    import socket
    payload = json.dumps({"section": "pace", "title": title[:200], "body": body[:1000]}, ensure_ascii=False).encode()
    connect = {"verbose": False, "pedantic": False, "name": "pace", "lang": "python", "version": "1"}
    try:
        if s.nats_password_file:
            with open(s.nats_password_file) as f:
                connect.update(user=s.nats_user, **{"pass": f.read().strip()})
        host, port = s.nats_url.split("://", 1)[-1].rsplit(":", 1)
        with socket.create_connection((host, int(port)), timeout=5) as sock:
            f = sock.makefile("rwb")
            if not f.readline().startswith(b"INFO "):
                raise ConnectionError("not a NATS server")
            f.write(b"CONNECT " + json.dumps(connect).encode() + b"\r\n")
            f.write(f"PUB notify.{user} {len(payload)}\r\n".encode() + payload + b"\r\nPING\r\n")
            f.flush()
            while True:
                line = f.readline()
                if not line or line.startswith(b"-ERR"):
                    raise ConnectionError((line or b"closed").decode().strip())
                if line.startswith(b"PONG"):
                    break
    except OSError as e:
        log.warning("couldn't tell Friday about a nudge: %s", e)


def td_login(user: str) -> tuple[str, str] | None:
    """This person's Time Doctor email and password, decrypted; None if they've given none.

    The owner's env login (TD_EMAIL/TD_PASSWORD, from the single-user days)
    stands in until they set one in settings.
    """
    stored = db.get_td_login(user)
    if stored:
        return stored[0], secrets.decrypt(stored[1])
    s = settings()
    if user and user == db.owner() and s.td_email and s.td_password:
        return s.td_email, s.td_password
    return None


def readers() -> list[str]:
    """Everyone the worker reads Time Doctor for."""
    people = set(db.td_users())
    s = settings()
    if s.td_email and s.td_password and db.owner():
        people.add(db.owner())
    return sorted(people)


def get_session(user: str) -> dict | None:
    """The API session kept from this person's last read, if any."""
    stored = db.get_kv(user, SESSION_KEY)
    try:
        return json.loads(secrets.decrypt(stored)) if stored else None
    except (secrets.SecretError, ValueError):
        return None  # a new key, or junk: sign in again


def forget_session(user: str) -> None:
    db.set_kv(user, SESSION_KEY, "")


async def fetch_once(user: str) -> None:
    prefs = db.get_prefs(user)
    today = datetime.now(timezone.utc).astimezone(prefs.zone).date()
    days = days_to_read(today, db.get_kv(user, HISTORY_KEY), db.get_kv(user, MONTH_KEY), prefs.tz)
    fid = db.fetch_started(user, "api")
    try:
        login = td_login(user)
        if login is None:
            raise FetchError("No Time Doctor login is set. Add it in settings.")
        seconds, tasks, session = await fetch_days(days, prefs.tz, *login, session=get_session(user))
        db.set_kv(user, SESSION_KEY, secrets.encrypt(json.dumps(session)))
    except (FetchError, secrets.SecretError) as e:
        log.warning("%s: fetch failed: %s", user, e)
        db.fetch_finished(fid, str(e))
    except Exception as e:
        log.exception("%s: fetch crashed", user)
        db.fetch_finished(fid, f"{type(e).__name__}: {e}")
    else:
        ingest(user, seconds)
        db.put_tasks(user, days[0], days[-1], tasks)
        if days[0] <= history_start(today):
            db.set_kv(user, HISTORY_KEY, f"{prefs.tz}:{days[0]}")
            log.info("%s: history read from %s, in %s", user, days[0], prefs.tz)
        if days[0] <= today.replace(day=1):
            db.set_kv(user, MONTH_KEY, today.isoformat())
        db.fetch_finished(fid)
        log.info("%s: fetched %s..%s (%d days): %.2f h today",
                 user, days[0], today, len(days), seconds.get(today, 0) / 3600)
    run_nudges(user, datetime.now(timezone.utc))


def due_every(user: str, now: datetime) -> timedelta:
    s, prefs = settings(), db.get_prefs(user)
    local = now.astimezone(prefs.zone)
    start, end = prefs.nudge_window(local.date())
    busy = start - timedelta(hours=1) <= local <= end + timedelta(hours=1)
    return timedelta(minutes=s.fetch_every_min if busy else s.fetch_idle_every_min)


async def run() -> None:
    """Read Time Doctor for each person in turn, each on their own schedule.

    One read at a time: a read is a second or two, and a few colleagues
    every 20 minutes is far from needing more. Someone who adds a login in
    settings is picked up on the next tick, as their Sync request.
    """
    db.init()
    # Classic's browser cookies, from before Time Doctor 2: no use now.
    for old in glob.glob(os.path.join(os.path.dirname(os.path.abspath(settings().db_path)), "timedoctor-state*.json")):
        os.remove(old)
        log.info("removed %s", old)
    log.info("worker started")
    last: dict[str, datetime] = {}
    while True:
        for user in readers():
            now = datetime.now(timezone.utc)
            asked = db.take_fetch_request(user)
            if asked or user not in last or now - last[user] >= due_every(user, now):
                last[user] = now
                await fetch_once(user)
        await asyncio.sleep(TICK)
