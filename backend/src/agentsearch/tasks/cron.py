"""Five-field cron (minute hour day-of-month month day-of-week), evaluated in UTC.

Fields take `*`, numbers, ranges `a-b`, steps `*/n` and `a-b/n`, and lists `a,b`. Day-of-week is 0-6 with Sunday 0
(7 is also Sunday). As in Vixie cron, when both day fields are restricted a day matches if either matches.
Macros: @hourly, @daily (@midnight), @weekly, @monthly, @yearly (@annually).
"""
from datetime import UTC, datetime, timedelta

_MACROS = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@weekly": "0 0 * * 0",
           "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *"}
_BOUNDS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
_SEARCH_DAYS = 366 * 5  # Feb 29 on a given weekday recurs within 28 years; five years is plenty for real specs


class CronError(ValueError):
    pass


def _field(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            if not s.isdigit() or int(s) < 1:
                raise CronError(f"bad step in {spec!r}")
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            if not (x.isdigit() and y.isdigit()):
                raise CronError(f"bad range in {spec!r}")
            a, b = int(x), int(y)
        elif part.isdigit():
            a = b = int(part)
            if step > 1:
                b = hi
        else:
            raise CronError(f"bad field {spec!r}")
        if a < lo or b > hi or a > b:
            raise CronError(f"{spec!r} out of range {lo}-{hi}")
        out.update(range(a, b + 1, step))
    return out


class Cron:
    def __init__(self, expr: str):
        expr = _MACROS.get(expr.strip().lower(), expr.strip())
        parts = expr.split()
        if len(parts) != 5:
            raise CronError(f"expected 5 fields, got {len(parts)}: {expr!r}")
        self.expr = expr
        self.minutes, self.hours, self.days, self.months, dows = (
            _field(p, lo, hi) for p, (lo, hi) in zip(parts, _BOUNDS, strict=True))
        self.dows = {d % 7 for d in dows}
        self.dom_any, self.dow_any = parts[2] == "*", parts[4] == "*"

    def _day_ok(self, d: datetime) -> bool:
        if d.month not in self.months:
            return False
        dom, dow = d.day in self.days, (d.isoweekday() % 7) in self.dows
        if self.dom_any or self.dow_any:
            return dom and dow
        return dom or dow

    def next_after(self, t: datetime) -> datetime:
        """The first fire time strictly after `t` (UTC, minute resolution)."""
        t = (t.astimezone(UTC) if t.tzinfo else t.replace(tzinfo=UTC)).replace(second=0, microsecond=0)
        t += timedelta(minutes=1)
        day = t.replace(hour=0, minute=0)
        for _ in range(_SEARCH_DAYS):
            if self._day_ok(day):
                for h in sorted(self.hours):
                    for m in sorted(self.minutes):
                        c = day.replace(hour=h, minute=m)
                        if c >= t:
                            return c
            day += timedelta(days=1)
        raise CronError(f"{self.expr!r} never fires")


def next_fire(expr: str, after: datetime | None = None) -> datetime:
    return Cron(expr).next_after(after or datetime.now(UTC))


def validate(expr: str) -> str:
    """-> the normalised expression; raises CronError."""
    c = Cron(expr)
    c.next_after(datetime.now(UTC))
    return c.expr
