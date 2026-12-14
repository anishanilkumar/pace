import asyncio
import json
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import httpx

import pytest

from pace.timedoctor import FetchError, cover, fetch_days, parse_worklog, split_entries

# The Classic worklog export the old dashboard took: per day, a h:mm column
# headed "Mon 1-Dec" and then the decimal hours.
WIDE = (
    '"Name","Mon 1-Dec","","Tue 2-Dec","","Wed 3-Dec","","Total",""\n'
    '"Sample","5:15","5.25","0:00","0","3:30","3.5","8:45","8.75"\n'
)


def test_wide_export():
    out = parse_worklog(WIDE, near=date(2025, 12, 10))
    assert out == {date(2025, 12, 1): 18900, date(2025, 12, 2): 0, date(2025, 12, 3): 12600}


def test_wide_year_follows_near_date_across_new_year():
    out = parse_worklog(WIDE, near=date(2026, 1, 2))
    assert date(2025, 12, 1) in out


def test_wide_sums_project_rows_and_ignores_total_row():
    text = (
        '"Project","Mon 1-Dec",""\n'
        '"Alpha","2:00","2"\n'
        '"Beta","1:30","1.5"\n'
        '"Total","3:30","3.5"\n'
    )
    assert parse_worklog(text, near=date(2025, 12, 1)) == {date(2025, 12, 1): 12600}


def test_long_format():
    text = "Date,Task,Time Worked\n2026-10-01,Build,2:30:00\n2026-10-01,Review,0:30:00\n2026-10-02,Build,1:00\n"
    assert parse_worklog(text, near=date(2026, 10, 2)) == {date(2026, 10, 1): 10800, date(2026, 10, 2): 3600}


def test_not_a_worklog():
    with pytest.raises(FetchError):
        parse_worklog("a,b\n1,2\n", near=date(2026, 10, 1))
    with pytest.raises(FetchError):
        parse_worklog("only a header\n", near=date(2026, 10, 1))


def test_cover_fills_missing_days_with_zero():
    out = cover({date(2026, 10, 2): 60}, date(2026, 10, 1), date(2026, 10, 3))
    assert out == {date(2026, 10, 1): 0, date(2026, 10, 2): 60, date(2026, 10, 3): 0}


# Time Doctor 2's Reports, Hours Tracked, Totals, export CSV (December 2026).
TD2_TOTALS = (
    'Date,Total (Hours & minutes)\n'
    '"Tue, Dec 1",1h 46m\n'
    '"Thu, Dec 3",36m\n'
    '"Sat, Dec 5",0m\n'
    '"Mon, Dec 7",2h\n'
)


def test_td2_hours_tracked_export():
    out = parse_worklog(TD2_TOTALS, near=date(2026, 12, 14))
    assert out == {date(2026, 12, 1): 6360, date(2026, 12, 3): 2160, date(2026, 12, 5): 0, date(2026, 12, 7): 7200}
    # The year comes from the upload's date, also across New Year.
    assert date(2026, 12, 1) in parse_worklog(TD2_TOTALS, near=date(2027, 1, 3))


# GET /activity/worklog's entries, as Time Doctor 2 gives them (trimmed).
def entry(start, seconds, task="Build", project="TAI", mode="computer"):
    return {"start": start, "time": seconds, "mode": mode, "taskName": task, "projectName": project}


BERLIN = ZoneInfo("Europe/Berlin")


def test_entries_land_on_the_persons_days():
    entries = [
        entry("2026-12-01T08:00:00.000Z", 3600, "Meeting - Daily Standup"),
        entry("2026-12-01T09:00:00.000Z", 1800.4, mode="manual"),
        # 23:30 Berlin on the 1st, for an hour: half on each day.
        entry("2026-12-01T22:30:00.000Z", 3600),
        # Breaks, and modes Pace doesn't know, don't count.
        entry("2026-12-01T12:00:00.000Z", 900, mode="unpaidBreak"),
        entry("2026-12-01T13:00:00.000Z", 0),
    ]
    seconds, rows = split_entries(entries, BERLIN, date(2026, 12, 1), date(2026, 12, 3))
    assert seconds == {date(2026, 12, 1): 3600 + 1800 + 1800, date(2026, 12, 2): 1800, date(2026, 12, 3): 0}
    assert sorted(rows) == [
        (date(2026, 12, 1), "TAI/Build", "Build", "TAI", 3600),
        (date(2026, 12, 1), "TAI/Meeting - Daily Standup", "Meeting - Daily Standup", "TAI", 3600),
        (date(2026, 12, 2), "TAI/Build", "Build", "TAI", 1800),
    ]


def test_entries_outside_the_range_are_dropped():
    # 00:30 Berlin on the 1st is 23:30 UTC on Nov 30: still the 1st here.
    seconds, _ = split_entries([entry("2026-11-30T23:30:00Z", 600), entry("2026-11-30T22:00:00Z", 600)],
                               BERLIN, date(2026, 12, 1), date(2026, 12, 1))
    assert seconds == {date(2026, 12, 1): 600}


def test_entries_across_a_dst_change():
    # 2027-03-28: Berlin skips 02:00-03:00. 01:30 to 03:30 local is one hour of work... at 01:30 CET
    # (00:30 UTC) for 3600 s ends 02:30 UTC = 04:30 CEST, all on the 28th.
    seconds, _ = split_entries([entry("2027-03-28T00:30:00Z", 3600)], BERLIN, date(2027, 3, 28), date(2027, 3, 28))
    assert seconds == {date(2027, 3, 28): 3600}


def api(handler):
    return httpx.MockTransport(handler)


LOGIN_OK = {"data": {"token": "tok", "id": "u1", "companies": [{"id": "c1", "name": "drup1"}]}}


def test_fetch_signs_in_reads_by_month_and_keeps_the_session():
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        if req.url.path.endswith("/authorization/login"):
            assert json.loads(req.content)["permissions"] == "read"
            return httpx.Response(200, json=LOGIN_OK)
        assert req.headers["Authorization"] == "JWT tok"
        q = req.url.params
        assert (q["company"], q["user"]) == ("c1", "u1")
        if q["from"] == "2026-11-30T23:00:00Z":
            assert q["to"] == "2026-12-31T23:00:00Z"
            return httpx.Response(200, json={"data": [[entry("2026-12-31T10:00:00Z", 60)]]})
        assert (q["from"], q["to"]) == ("2026-12-31T23:00:00Z", "2027-01-02T23:00:00Z")
        return httpx.Response(200, json={"data": [[entry("2027-01-02T10:00:00Z", 120)]]})

    days = [date(2026, 12, 1) + timedelta(days=n) for n in range(33)]
    seconds, rows, session = asyncio.run(
        fetch_days(days, "Europe/Berlin", "me@example.com", "pw", None, transport=api(handler)))
    assert len(seen) == 3
    assert seconds[date(2026, 12, 31)] == 60 and seconds[date(2027, 1, 2)] == 120 and len(seconds) == 33
    assert session == {"token": "tok", "company": "c1", "user": "u1"}


def test_fetch_signs_in_again_when_the_token_is_refused():
    calls = []

    def handler(req: httpx.Request):
        calls.append(req.url.path)
        if req.url.path.endswith("/authorization/login"):
            return httpx.Response(200, json=LOGIN_OK)
        if req.headers["Authorization"] == "JWT old":
            return httpx.Response(401, json={"error": "invalidToken"})
        return httpx.Response(200, json={"data": [[]]})

    old = {"token": "old", "company": "c1", "user": "u1"}
    seconds, _, session = asyncio.run(fetch_days([date(2026, 12, 14)], "Europe/Berlin", "e@x.y", "pw", old,
                                                 transport=api(handler)))
    assert seconds == {date(2026, 12, 14): 0}
    assert session["token"] == "tok"
    assert [c.rsplit("/", 1)[-1] for c in calls] == ["worklog", "login", "worklog"]


@pytest.mark.parametrize("status, body, says", [
    (401, {"error": "invalidCredentials"}, "refused the login"),
    (401, {"error": "totpNeeded"}, "two-factor"),
    (429, {"error": "tooManyFailedLogin"}, "too many"),
    (200, {"data": {"token": "t", "id": "u", "companies": [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}]}},
     "TD_COMPANY"),
])
def test_login_failures_are_plain(status, body, says):
    t = api(lambda req: httpx.Response(status, json=body))
    with pytest.raises(FetchError, match=says):
        asyncio.run(fetch_days([date(2026, 12, 14)], "Europe/Berlin", "e@x.y", "pw", None, transport=t))
