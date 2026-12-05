"""Builds site/index.html: joint free time for this week + the next two (Mo–So).

Sources (all optional, set as environment variables / GitHub secrets):
  ICS_URLS         whitespace-separated .ics feed URLs (e.g. Google "secret address in iCal format")
  ICLOUD_USER      Apple ID e-mail
  ICLOUD_APP_PW    app-specific password (account.apple.com → Sign-In & Security)
  ICLOUD_CALENDARS comma-separated calendar names to use (default: all event calendars,
                   including calendars others share with this Apple ID)
Nothing but free-time labels ever reaches the page: no titles, no times of events.
"""
import json, os, sys, datetime as dt
from zoneinfo import ZoneInfo
import requests, icalendar, recurring_ical_events, holidays

TZ = ZoneInfo("Europe/Vienna")
FAILED = []
ALLDAY = {}                          # single-day all-day entries by TRANSP (log counts only)
DAY = (7 * 60, 24 * 60)             # waking window
NIGHT = (0, 8 * 60)

# (label, start, end) – closed windows that must be fully free
WINDOWS = [
    ("Morgen", 7 * 60, 10 * 60),
    ("Vormittag", 7 * 60, 12 * 60),
    ("Mittag", 11 * 60, 14 * 60),
    ("Früher Nachmittag", 13 * 60, 16 * 60),
    ("Nachmittag", 15 * 60, 18 * 60),
    ("Früher Abend", 17 * 60 + 30, 20 * 60 + 30),
]
PARTS = [("Vormittag", 7 * 60, 12 * 60), ("Nachmittag", 12 * 60, 17 * 60), ("Abend", 17 * 60, 24 * 60)]
# open-ended intervals (free until midnight), by latest allowed start
OPEN = [
    (10 * 60, "Ab Vormittag"),
    (11 * 60, "Ab Mittag"),
    (13 * 60, "Ab frühem Nachmittag"),
    (15 * 60, "Ab Nachmittag"),
    (17 * 60 + 30, "Ganzer Abend"),
    (19 * 60, "Abend"),
    (21 * 60, "Später Abend"),
]


def week_range(today):
    start = today - dt.timedelta(days=today.weekday())
    return start, start + dt.timedelta(days=21)


def to_local(x, is_end=False):
    if isinstance(x, dt.datetime):
        return (x if x.tzinfo else x.replace(tzinfo=TZ)).astimezone(TZ)
    return None  # all-day


def busy_from_calendar(cal, start, end):
    out = []
    for ev in recurring_ical_events.of(cal).between(start, end):
        if str(ev.get("STATUS", "")).upper() == "CANCELLED":
            continue
        ds = ev.get("DTSTART").dt
        if not isinstance(ds, dt.datetime):
            # all-day: trips of 2+ days always block; single days only if set to "Beschäftigt"
            # (Google/Apple create all-day entries as "Frei", so birthdays and notes stay free)
            de = ev.get("DTEND").dt if ev.get("DTEND") else ds + dt.timedelta(days=1)
            transp = str(ev.get("TRANSP", "")).upper() or "NONE"
            if (de - ds).days < 2:
                ALLDAY[transp] = ALLDAY.get(transp, 0) + 1
            if (de - ds).days >= 2 or transp == "OPAQUE":
                out.append((dt.datetime.combine(ds, dt.time(), TZ), dt.datetime.combine(de, dt.time(), TZ)))
            continue
        if str(ev.get("TRANSP", "")).upper() == "TRANSPARENT":
            continue
        s = to_local(ds)
        e = ev.get("DTEND")
        e = to_local(e.dt) if e else (s + ev.get("DURATION").dt if s and ev.get("DURATION") else s)
        if s is None or e is None or e <= s:
            continue  # all-day entries don't block time
        out.append((s, e))
    return out


def from_ics(urls, start, end):
    busy = []
    for n, url in enumerate(urls, 1):
        orig = url
        try:
            if os.path.isfile(url):  # local file, for testing
                raw = open(url, "rb").read()
            else:
                url = url.replace("webcal://", "https://")
                if "://" not in url:
                    url = "https://" + url.lstrip("/")
                r = requests.get(url, timeout=30)
                r.raise_for_status()
                raw = r.content
            got = busy_from_calendar(icalendar.Calendar.from_ical(raw), start, end)
            print(f"ICS source {n}: ok, {len(got)} busy blocks, single all-day: {ALLDAY}", file=sys.stderr)
            ALLDAY.clear()
            busy += got
        except Exception as ex:
            # never echo the URL itself (it is a private address)
            if "@" in orig and "/" not in orig:
                hint = "looks like an e-mail/calendar id, not the iCal address"
            elif "calendar.google.com" not in orig and "icloud.com" not in orig:
                hint = f"not a calendar address ({type(ex).__name__})"
            else:
                kind = "private" if "/private-" in orig else "public" if "/public/" in orig else "other"
                code = getattr(getattr(ex, "response", None), "status_code", None)
                hint = f"{type(ex).__name__}, HTTP {code}, address type: {kind}"
            print(f"ICS source {n}: FAILED ({hint})", file=sys.stderr)
            FAILED.append(f"ics{n}")
    return busy


OWN_ICLOUD = "Michael_iCloud"
PROPS = ('<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" xmlns:cs="http://calendarserver.org/ns/">'
         '<d:prop><d:resourcetype/><cs:invite/></d:prop></d:propfind>')


def icloud_group(client, cal):
    """Own calendars -> OWN_ICLOUD; calendars someone shares with this Apple ID -> "<Firstname>_iCloud"."""
    import xml.etree.ElementTree as ET
    CS = "{http://calendarserver.org/ns/}"
    try:
        raw = client.propfind(str(cal.url), PROPS, 0).raw
        root = ET.fromstring(raw.encode() if isinstance(raw, str) else raw)
        if root.find(f".//{{DAV:}}resourcetype/{CS}shared") is None:
            return OWN_ICLOUD
        cn = root.find(f".//{CS}organizer/{CS}common-name")
        first = (cn.text or "").split()[0] if cn is not None and (cn.text or "").strip() else ""
        return f"{first}_iCloud" if first else "Partnerin_iCloud"
    except Exception:
        return OWN_ICLOUD


def from_icloud(user, pw, names, start, end):
    import caldav
    groups, own, shared = {}, 0, 0
    with caldav.DAVClient(url="https://caldav.icloud.com", username=user, password=pw) as client:
        for c in client.principal().calendars():
            name = (c.get_display_name() or "").strip()
            if names and name not in names:
                continue
            try:
                items = c.search(start=start, end=end, event=True, expand=False)
            except Exception as ex:  # reminders lists etc.
                print(f"skip one calendar: {type(ex).__name__}", file=sys.stderr)
                continue
            g = icloud_group(client, c)
            own, shared = own + (g == OWN_ICLOUD), shared + (g != OWN_ICLOUD)
            busy = groups.setdefault(g, [])
            for it in items:
                busy += busy_from_calendar(icalendar.Calendar.from_ical(it.data), start, end)
    # counts only: workflow logs of a public repo are public
    n = sum(len(b) for b in groups.values())
    print(f"iCloud: {own} own + {shared} shared calendars, {n} busy blocks, single all-day: {ALLDAY}", file=sys.stderr)
    return groups


def free_intervals(lo, hi, busy):
    busy = sorted((max(lo, a), min(hi, b)) for a, b in busy if b > lo and a < hi)
    out, cur = [], lo
    for a, b in busy:
        if a > cur:
            out.append((cur, a))
        cur = max(cur, b)
    if hi > cur:
        out.append((cur, hi))
    return out


def label(s, e):
    if s <= 7 * 60 and e >= 23 * 60:
        return "Ganztag"
    if e >= 23 * 60:
        for latest, name in OPEN:
            if s <= latest:
                return name
        return None
    if s <= 8 * 60 and e >= 17 * 60 + 30:
        return "Tagsüber"
    inside = [w for w in WINDOWS if w[1] >= s and w[2] <= e]
    if any(w[0] == "Vormittag" for w in inside):
        inside = [w for w in inside if w[0] != "Morgen"]
    if not inside:
        return None
    first, last = inside[0], max(inside, key=lambda w: w[2])
    return first[0] if first is last else f"{first[0]} bis {last[0]}"


def night_kind(free):
    """free = free intervals within 00–08 of a day (the night INTO that day)."""
    if not free:
        return None
    a, b = free[0]
    if a == 0 and b >= 8 * 60:
        return "full"                       # nothing before 8
    if a == 0 and b >= 6 * 60:
        return "early"                      # first appointment between 6 and 8
    if any(0 < a <= 3 * 60 and b >= 7 * 60 for a, b in free):
        return "late"                       # busy past midnight, then free until morning
    return None


def day_view(mins):
    free = [(a, b) for a, b in free_intervals(*DAY, mins) if b - a >= 60]
    labs, rest = [], list(free)
    # two or more real (>= 2 h, i.e. also shown as hours) free blocks inside one part of the day
    # -> "<Teil> mit Pause"; a short gap like 17:00–18:15 doesn't make an evening "with a pause"
    for name, lo, hi in PARTS:
        inside = [(a, b) for a, b in rest if a >= lo and b <= hi and hours(a, b)]
        if len(inside) >= 2:
            labs.append((sum(b - a for a, b in inside), inside[0][0], f"{name} mit Pause"))
            rest = [x for x in rest if x not in inside]
    labs += [(b - a, a, label(a, b)) for a, b in rest]
    labs = sorted([x for x in labs if x[2]], reverse=True)[:2]
    labs = [x[2] for x in sorted(labs, key=lambda x: x[1])]
    hrs = [h for h in (hours(a, b) for a, b in free) if h]
    return [labs, hrs, night_kind(free_intervals(*NIGHT, mins))]


def hours(s, e):
    a, b = -(-s // 60), e // 60
    return f"{a}–{b}" if b - a >= 2 else None


def main():
    now = dt.datetime.now(TZ)
    d0, d1 = week_range(now.date())
    start = dt.datetime.combine(d0, dt.time(), TZ) - dt.timedelta(days=1)
    end = dt.datetime.combine(d1, dt.time(), TZ) + dt.timedelta(days=1)

    sources = {}                          # name -> busy list
    urls = os.environ.get("ICS_URLS", "").split()
    if urls:
        sources["Michael_Gmail"] = from_ics(urls, start, end)
    if os.environ.get("ICLOUD_USER") and os.environ.get("ICLOUD_APP_PW"):
        names = [n.strip() for n in os.environ.get("ICLOUD_CALENDARS", "").split(",") if n.strip()]
        try:
            got = from_icloud(os.environ["ICLOUD_USER"].strip(), os.environ["ICLOUD_APP_PW"].strip(), names, start, end)
            sources.update(sorted(got.items(), key=lambda kv: kv[0] != OWN_ICLOUD))
        except Exception as ex:
            import re
            u, p = os.environ["ICLOUD_USER"].strip(), os.environ["ICLOUD_APP_PW"].strip()
            print(f"iCloud: FAILED ({type(ex).__name__}); user looks like e-mail: {'@' in u}; "
                  f"password looks app-specific (xxxx-xxxx-xxxx-xxxx): {bool(re.fullmatch(r'[a-z]{4}-[a-z]{4}-[a-z]{4}-[a-z]{4}', p))}",
                  file=sys.stderr)
            FAILED.append("icloud")
    if not urls and not os.environ.get("ICLOUD_USER"):
        sys.exit("no calendar sources configured")
    if FAILED:
        # don't publish a calendar that silently misses someone's appointments
        sys.exit("sources failed: " + ", ".join(FAILED))

    names = list(sources)
    at_hol = holidays.country_holidays("AT", years={d0.year, d1.year})
    days = []
    for i in range(22):  # one extra day so the last night is known
        d = d0 + dt.timedelta(days=i)
        base = dt.datetime.combine(d, dt.time(), TZ)
        mins = [[(int((a - base).total_seconds() // 60), int((b - base).total_seconds() // 60)) for a, b in sources[n]]
                for n in names]
        # every combination of calendars (bitmask over names), so the page can switch instantly
        v = {m: day_view([x for k in range(len(names)) if m >> k & 1 for x in mins[k]])
             for m in range(1, 2 ** len(names))}
        days.append({
            "date": d.isoformat(),
            "past": d < now.date(),
            "today": d == now.date(),
            "holiday": at_hol.get(d),
            "v": v,
        })
    data = {"updated": now.strftime("%d.%m. %H:%M"), "sources": names, "days": days}
    here = os.path.dirname(os.path.abspath(__file__))
    tpl = open(os.path.join(here, "template.html"), encoding="utf8").read()
    os.makedirs(os.path.join(here, "site"), exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    with open(os.path.join(here, "site", "index.html"), "w", encoding="utf8") as f:
        f.write(tpl.replace("/*DATA*/null", payload))
    with open(os.path.join(here, "site", "data.json"), "w", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False)
    print(json.dumps(data, ensure_ascii=False, indent=1)[:3000])


if __name__ == "__main__":
    main()
