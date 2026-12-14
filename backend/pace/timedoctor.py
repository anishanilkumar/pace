"""Reading tracked hours from Time Doctor 2's API, and the CSV upload.

Time Doctor moved the company from Classic to Time Doctor 2 at the start of
December 2026. Classic's API had stopped answering and Pace read it with a
headless browser; Time Doctor 2 has a working API (api2.timedoctor.com,
https://timedoctor.redoc.ly/), so this is plain HTTP.

What the API does (checked December 2026, against the web app's own CSV):

* ``POST /authorization/login`` with email, password and
  ``permissions: "read"`` gives a token (valid six months), the person's
  user id, and their companies. Errors come back as
  ``{"error": "invalidCredentials" | "totpNeeded" | ...}``. The token goes in
  ``Authorization: JWT <token>``; a 401 later means it's no longer good, and
  one fresh login is tried.
* ``GET /activity/worklog?company&user&from&to&task-project-names=true&detail=true``
  gives ``{"data": [[entry, ...]]}``, one list per user, each entry
  ``{start (UTC ISO), time (seconds, maybe fractional), mode, taskName,
  projectName, ...}``. Modes seen: ``computer`` and ``manual`` (time added
  by hand); both count, as computer and edited time did in Classic.
* Everything is in UTC. So the worker asks from the person's midnight to
  their next one and adds each stretch to the day it fell on in their zone
  (split at midnight if it runs across). That is what the Timeline report
  was read for in Classic; here it's arithmetic. Over 1-12 December the
  days match Time Doctor's own export in Europe/Berlin to the minute.

Time Doctor 2 holds nothing from before the move, and Classic's hours were
paid out, so nothing before SINCE is read: an empty answer there would
overwrite the Classic days with zeros.

The CSV parser is the manual way in, for when the API can't be reached:
export from Time Doctor and upload in the app.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from .config import settings

log = logging.getLogger(__name__)


class FetchError(Exception):
    """A fetch that failed in a way worth showing the person, in plain words."""


# --- CSV ---------------------------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
# The worklog export's day columns: "Mon 1-Dec", optionally with a year.
_WIDE_DAY = re.compile(r"^\s*[A-Za-z]{3}\s+(\d{1,2})-([A-Za-z]{3})(?:-(\d{2,4}))?\s*$")
_DURATION = re.compile(r"^\s*(\d+):(\d{1,2})(?::(\d{1,2}))?\s*$")
# Time Doctor 2's exports: "1h 46m", "36m", "2h", sometimes with seconds.
_HM = re.compile(r"^\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?\s*$")


def _seconds(cell: str) -> int | None:
    """'5.25' (decimal hours), '5:15[:00]' (h:mm[:ss]) or '5h 15m' to seconds."""
    cell = (cell or "").strip().strip('"')
    if not cell:
        return None
    m = _DURATION.match(cell)
    if m:
        return int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3] or 0)
    m = _HM.match(cell)
    if m and any(m.groups()):
        return int(m[1] or 0) * 3600 + int(m[2] or 0) * 60 + int(m[3] or 0)
    try:
        return round(float(cell) * 3600)
    except ValueError:
        return None


def _year_for(day: int, month: int, near: date) -> date:
    """The year is missing from the export's headers: take the one nearest `near`."""
    candidates = []
    for y in (near.year - 1, near.year, near.year + 1):
        try:
            candidates.append(date(y, month, day))
        except ValueError:
            pass
    return min(candidates, key=lambda d: abs((d - near).days))


def _is_total(row: list[str]) -> bool:
    return bool(row) and row[0].strip().lower().startswith("total")


def parse_worklog(text: str, near: date) -> dict[date, int]:
    """Seconds per day from a Time Doctor worklog CSV.

    Two shapes are understood:

    * **wide**, the Classic worklog export: one column per day headed
      "Mon 1-Dec", followed by that day's decimal hours. Rows are summed
      (one per project or user), except a "Total" row, which is used alone
      when it is all there is.
    * **long**: a date column and an hours, time or duration column, one row
      per day or per stretch of work. Time Doctor 2's "Hours Tracked" export
      is this shape: ``Date,Total (Hours & minutes)`` with rows like
      ``"Tue, Dec 1",1h 46m``.

    `near` resolves the year the wide headers and Time Doctor 2's dates leave out.
    """
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("﻿"))) if any(c.strip() for c in r)]
    if len(rows) < 2:
        raise FetchError("The worklog CSV has no data rows.")
    header = [h.strip() for h in rows[0]]
    data = rows[1:]

    day_cols = [(i, _WIDE_DAY.match(h)) for i, h in enumerate(header)]
    day_cols = [(i, m) for i, m in day_cols if m]
    if day_cols:
        body = [r for r in data if not _is_total(r)] or [r for r in data if _is_total(r)]
        out: dict[date, int] = {}
        for i, m in day_cols:
            month = _MONTHS.get(m[2].lower())
            if not month:
                continue
            d = (date(int(m[3]) + (2000 if len(m[3]) == 2 else 0), month, int(m[1]))
                 if m[3] else _year_for(int(m[1]), month, near))
            # The day's decimal hours sit in the column after it (the day's
            # own cell holds h:mm); use the own cell when there is no such column.
            value_col = i + 1 if i + 1 < len(header) and not _WIDE_DAY.match(header[i + 1]) else i
            total = 0
            for r in body:
                s = _seconds(r[value_col]) if value_col < len(r) else None
                if s is None and i < len(r):
                    s = _seconds(r[i])
                total += s or 0
            out[d] = out.get(d, 0) + total
        if not out:
            raise FetchError("The worklog CSV's day columns couldn't be read as dates.")
        return out

    lower = [h.lower() for h in header]
    date_col = next((i for i, h in enumerate(lower) if h in ("date", "day") or h.startswith("date")), None)
    time_col = next((i for i, h in enumerate(lower)
                     if any(k in h for k in ("decimal", "hours", "duration", "time worked", "total time"))), None)
    if date_col is None or time_col is None:
        raise FetchError("The CSV doesn't look like a Time Doctor worklog: no day columns, "
                         "and no date and hours columns.")
    out = {}
    for r in data:
        if _is_total(r) or max(date_col, time_col) >= len(r):
            continue
        d = _parse_date(r[date_col], near)
        s = _seconds(r[time_col])
        if d is None or s is None:
            continue
        out[d] = out.get(d, 0) + s
    if not out:
        raise FetchError("The worklog CSV had rows, but none with a date and a time.")
    return out


def _parse_date(cell: str, near: date) -> date | None:
    cell = cell.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d.%m.%Y", "%b %d, %Y", "%a, %b %d, %Y", "%d %b %Y"):
        try:
            return datetime.strptime(cell, fmt).date()
        except ValueError:
            pass
    # Without a year ("Tue, Dec 1"): the one nearest `near`. strptime alone
    # would take 1900, and refuse Feb 29.
    m = re.match(r"^(?:[A-Za-z]{3},?\s+)?([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})$", cell)
    if m and m[1].lower() in _MONTHS:
        return _year_for(int(m[2]), _MONTHS[m[1].lower()], near)
    return None


def cover(found: dict[date, int], start: date, end: date) -> dict[date, int]:
    """Every day of the range, with 0 where the report had nothing.

    A day the report covers but leaves out had no tracked time; storing 0
    replaces anything older, so a day Time Doctor emptied doesn't linger.
    """
    out = {}
    d = start
    while d <= end:
        out[d] = found.get(d, 0)
        d += timedelta(days=1)
    return out


# --- the API --------------------------------------------------------------------

API = "https://api2.timedoctor.com/api/1.0"
# The first day Time Doctor 2 has; days before it are Classic's and left alone.
SINCE = date(2026, 12, 1)
# Worklog modes that are work. Others (breaks, or anything new) are left out
# and logged, so a mode that should count can be added here.
COUNTED = {"computer", "manual", "mobile"}

TaskRow = tuple[date, str, str, str, int]  # day, task_id, task, project, seconds


def _instant(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _midnight(d: date, zone: ZoneInfo) -> datetime:
    """The start of day d in the zone, as a UTC instant."""
    return datetime.combine(d, time(), tzinfo=zone).astimezone(timezone.utc)


def split_entries(entries, zone: ZoneInfo, first: date, last: date) -> tuple[dict[date, int], list[TaskRow]]:
    """Worked seconds per day of first..last (in the zone), and task time, from worklog entries.

    A stretch running past midnight is split between the days. Every day of
    the range is in the result, 0 where nothing was tracked.
    """
    per_day: dict[date, float] = {}
    per_task: dict[tuple[date, str, str], float] = {}
    skipped: dict[str, float] = {}
    for e in entries:
        seconds = float(e.get("time") or 0)
        mode = str(e.get("mode") or "")
        if seconds <= 0:
            continue
        if mode not in COUNTED:
            skipped[mode] = skipped.get(mode, 0) + seconds
            continue
        task = str(e.get("taskName") or "").strip() or "No task"
        project = str(e.get("projectName") or "").strip()
        cur = _instant(str(e["start"]))
        end = cur + timedelta(seconds=seconds)
        while cur < end:
            day = cur.astimezone(zone).date()
            upto = min(end, _midnight(day + timedelta(days=1), zone))
            part = (upto - cur).total_seconds()
            if first <= day <= last:
                per_day[day] = per_day.get(day, 0) + part
                per_task[(day, task, project)] = per_task.get((day, task, project), 0) + part
            cur = upto
    if skipped:
        log.info("left out of the hours, by mode: %s",
                 ", ".join(f"{m or '?'} {s / 3600:.2f} h" for m, s in sorted(skipped.items())))
    seconds_by_day = cover({d: round(s) for d, s in per_day.items()}, first, last)
    rows = [(d, f"{project}/{task}", task, project, round(s))
            for (d, task, project), s in per_task.items() if round(s) > 0]
    return seconds_by_day, rows


class _Expired(Exception):
    pass


def _error_code(r: httpx.Response) -> str:
    try:
        return str(r.json().get("error") or "")
    except Exception:
        return ""


async def login(client: httpx.AsyncClient, email: str, password: str) -> dict:
    """A read-only session: {token, company, user}."""
    r = await client.post("/authorization/login", json={"email": email, "password": password, "permissions": "read"})
    code = _error_code(r)
    if r.status_code == 401 and code == "totpNeeded":
        raise FetchError("Time Doctor asks for a two-factor code at login, which Pace can't give. "
                         "Turn two-factor off for this account, or upload a CSV in settings.")
    if r.status_code in (401, 422):
        raise FetchError("Time Doctor refused the login. Check the email and password in settings.")
    if r.status_code == 429:
        raise FetchError("Time Doctor has locked logins for a while after too many failed tries.")
    if r.status_code != 200:
        raise FetchError(f"Time Doctor's login answered HTTP {r.status_code}.")
    data = r.json().get("data") or {}
    companies = data.get("companies") or []
    want = settings().td_company
    if want:
        companies = [c for c in companies if want in (str(c.get("id")), str(c.get("name")))]
    if len(companies) != 1:
        names = ", ".join(str(c.get("name")) for c in data.get("companies") or []) or "none"
        raise FetchError(f"Can't tell which Time Doctor company to read (yours: {names}); set TD_COMPANY.")
    log.info("signed in to Time Doctor 2")
    return {"token": data["token"], "company": str(companies[0]["id"]), "user": str(data["id"])}


async def _worklog(client: httpx.AsyncClient, session: dict, start: datetime, end: datetime) -> list[dict]:
    r = await client.get("/activity/worklog", headers={"Authorization": f"JWT {session['token']}"}, params={
        "company": session["company"], "user": session["user"],
        "from": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "to": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task-project-names": "true", "detail": "true",
    })
    if r.status_code in (401, 403):
        raise _Expired()
    if r.status_code != 200:
        raise FetchError(f"Time Doctor's worklog answered HTTP {r.status_code}.")
    data = r.json().get("data")
    if not isinstance(data, list):
        raise FetchError("Time Doctor's worklog came back without data.")
    return [e for user in data for e in (user if isinstance(user, list) else [user]) if isinstance(e, dict)]


def _months(first: date, last: date) -> list[tuple[date, date]]:
    """first..last cut at month ends: one request each, however long the range."""
    out = []
    while first <= last:
        nxt = (first.replace(day=1) + timedelta(days=32)).replace(day=1)
        out.append((first, min(last, nxt - timedelta(days=1))))
        first = nxt
    return out


async def fetch_days(
    days: list[date], iana: str, email: str, password: str, session: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict[date, int], list[TaskRow], dict]:
    """One person's worked seconds and task time for each day, days counted in `iana`.

    `session` is the one a previous read returned (token, company, user);
    without one, or once it stops working, this signs in again. Returns the
    session to keep for the next read. Every day asked for is in the result,
    0 where nothing was tracked.
    """
    zone = ZoneInfo(iana)
    first, last = min(days), max(days)
    try:
        async with httpx.AsyncClient(base_url=API, timeout=60, transport=transport) as client:
            if not session:
                session = await login(client, email, password)
            entries: list[dict] = []
            for a, b in _months(first, last):
                start, end = _midnight(a, zone), _midnight(b + timedelta(days=1), zone)
                try:
                    entries += await _worklog(client, session, start, end)
                except _Expired:
                    session = await login(client, email, password)
                    try:
                        entries += await _worklog(client, session, start, end)
                    except _Expired:
                        raise FetchError("Signed in, but Time Doctor still refuses to give the worklog.")
    except httpx.HTTPError as e:
        raise FetchError(f"Couldn't reach Time Doctor: {type(e).__name__}.") from e
    seconds, rows = split_entries(entries, zone, first, last)
    return seconds, rows, session
