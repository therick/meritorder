"""When a GPU deployment is kept warm by the clock (``serve.schedule``, docs/05-gpu-autoscaling.md#schedules).

A schedule is a list of windows, each in its own timezone: the weekdays it applies to, the hours (``"07:00-19:00"``; one
that ends before it starts runs past midnight, into the next day), and how many replicas it keeps warm
(``min_replicas``). Inside a window, and for the expected cold start before it opens (so the replicas are ready when it
does), the deployment runs at least that many replicas, whatever the demand. Outside every window, it follows demand
(``schedule_outside: demand``) or runs none (``off``). ``holidays`` are dates on which no window opens.

Every edge is worked out in the window's own timezone, with the standard library's zoneinfo, so a window opens at 07:00 on
the wall clock in New York on both sides of a daylight-saving change. Pure functions: the controller passes the time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
LOOKAHEAD_DAYS = 8  # far enough to find the next edge of any weekly schedule (a window on one day a week, a holiday)


def parse_days(spec: str | list[str]) -> frozenset[int]:
    """'mon-fri', 'mon,wed,fri', 'sat-sun', 'daily' or a list of names: the weekdays (Monday 0) they say."""
    parts = spec if isinstance(spec, list) else [p for p in str(spec).replace(" ", "").split(",") if p]
    out: set[int] = set()
    for p in parts:
        p = str(p).strip().lower()
        if p in ("daily", "all", "every", "*"):
            out.update(range(7))
            continue
        a, _, b = p.partition("-")
        if a[:3] not in DAYS or (b and b[:3] not in DAYS):
            raise ValueError(f"weekdays: {p!r} isn't a day or a range of days (mon-fri, sat, sun, daily)")
        i, j = DAYS.index(a[:3]), DAYS.index((b or a)[:3])
        out.update(range(i, j + 1) if i <= j else [*range(i, 7), *range(0, j + 1)])  # fri-mon wraps over the weekend
    if not out:
        raise ValueError("weekdays: no days given")
    return frozenset(out)


def parse_hours(spec: str) -> tuple[int, int]:
    """'07:00-19:00' as minutes of the day (420, 1140). 24:00 is the end of the day; an end before the start runs past
    midnight. A window can't be empty."""
    try:
        a, b = str(spec).replace(" ", "").split("-")
        start, end = (_minute(a), _minute(b))
    except ValueError as e:
        raise ValueError(f"hours: {spec!r} isn't HH:MM-HH:MM ({e})") from None
    if start == end or start == 1440:
        raise ValueError(f"hours: {spec!r} is empty")
    return start, end


def _minute(hhmm: str) -> int:
    h, _, m = hhmm.partition(":")
    h, m = int(h), int(m or 0)
    if not (0 <= h <= 24 and 0 <= m < 60) or (h == 24 and m):
        raise ValueError(f"{hhmm!r} isn't a time of day")
    return h * 60 + m


@dataclass(frozen=True)
class Window:
    tz: ZoneInfo
    days: frozenset[int]
    start: int  # minute of the day it opens
    end: int  # minute it closes (1440: midnight); below start: the next day
    min_replicas: int
    label: str

    def _opens_on(self, day: date, holidays: frozenset[date]) -> bool:
        return day.weekday() in self.days and day not in holidays

    def contains(self, t: float, holidays: frozenset[date]) -> bool:
        local = datetime.fromtimestamp(t, self.tz)
        m = local.hour * 60 + local.minute + local.second / 60
        today = local.date()
        if self.start < self.end:
            return self._opens_on(today, holidays) and self.start <= m < self.end
        # Past midnight: today's opening, or yesterday's that hasn't closed yet.
        return (self._opens_on(today, holidays) and m >= self.start) or (self._opens_on(today - timedelta(days=1), holidays) and m < self.end)

    def edges(self, after: float, holidays: frozenset[date]) -> list[float]:
        """Every opening and closing within LOOKAHEAD_DAYS after ``after`` (unix seconds), in its own timezone."""
        first = datetime.fromtimestamp(after, self.tz).date() - timedelta(days=1)
        out = []
        for d in range(LOOKAHEAD_DAYS + 2):
            day = first + timedelta(days=d)
            if not self._opens_on(day, holidays):
                continue
            close_day = day if self.start < self.end and self.end < 1440 else day + timedelta(days=1)
            for when, minute in ((day, self.start), (close_day, self.end % 1440)):
                local = datetime(when.year, when.month, when.day, minute // 60, minute % 60, tzinfo=self.tz)
                ts = local.astimezone(UTC).timestamp()
                if ts > after:
                    out.append(ts)
        return out


def windows(serve) -> list[Window]:
    """A deployment's schedule, read from its config (validated when the config was loaded)."""
    out = []
    for w in serve.schedule or []:
        start, end = parse_hours(w.hours)
        out.append(Window(ZoneInfo(w.tz), parse_days(w.weekdays), start, end, w.min_replicas,
                          f"{w.weekdays if isinstance(w.weekdays, str) else ','.join(w.weekdays)} {w.hours} {w.tz}"))
    return out


def holidays_of(serve) -> frozenset[date]:
    return frozenset(serve.holidays or [])


def floor_at(serve, t: float, warmup_minutes: float = 0.0) -> tuple[int, Window | None]:
    """The replicas the schedule keeps warm at ``t``, and the window that says so (None: outside every window). A window
    counts from ``warmup_minutes`` before it opens, so its replicas are ready when it does."""
    hol = holidays_of(serve)
    best, which = 0, None
    for w in windows(serve):
        if (w.contains(t, hol) or w.contains(t + warmup_minutes * 60, hol)) and w.min_replicas >= best:
            best, which = w.min_replicas, w
    return best, which


def describe(serve, t: float, warmup_minutes: float = 0.0) -> dict | None:
    """What the schedule says now and when that changes next, for the deployment's record and the console. None without
    a schedule. ``warming``: inside the warm-up before a window opens, not the window itself."""
    ws = windows(serve)
    if not ws:
        return None
    hol = holidays_of(serve)
    now_floor, which = floor_at(serve, t, warmup_minutes)
    inside = any(w.contains(t, hol) for w in ws)
    # The next change: the first edge (of any window, shifted by the warm-up for an opening) where the floor differs.
    candidates = sorted({e for w in ws for e in w.edges(t, hol)} | {e - warmup_minutes * 60 for w in ws for e in w.edges(t, hol)
                                                                       if e - warmup_minutes * 60 > t})
    nxt = None
    for e in candidates:
        f, _ = floor_at(serve, e + 1, warmup_minutes)
        if f != now_floor:
            nxt = {"at": round(e), "min_replicas": f, "iso": datetime.fromtimestamp(e, which.tz if which else ws[0].tz).isoformat(timespec="minutes")}
            break
    return {"min_replicas": now_floor, "in_window": inside, "warming": now_floor > 0 and not inside, "window": which.label if which else None,
            "warmup_minutes": round(warmup_minutes, 1), "outside": serve.schedule_outside, "next_change": nxt,
            "remaining_seconds": _remaining(ws, hol, t) if inside else None}


def _remaining(ws: list[Window], hol: frozenset[date], t: float) -> float:
    """Seconds until no window is open any more (windows that touch or overlap count as one), at most LOOKAHEAD_DAYS."""
    end = t
    for e in sorted({e for w in ws for e in w.edges(t, hol)}):
        end = e
        if not any(w.contains(e + 1, hol) for w in ws):
            break
    return max(end - t, 0.0)


def remaining_seconds(serve, t: float) -> float:
    """How long the windows open now stay open (0 outside them): the horizon a scheduled replica is wanted for."""
    ws = windows(serve)
    hol = holidays_of(serve)
    return _remaining(ws, hol, t) if any(w.contains(t, hol) for w in ws) else 0.0
