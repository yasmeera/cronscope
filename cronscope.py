#!/usr/bin/env python3
"""CronScope: a strict cron expression parser and occurrence calculator.

Precision-lane entry for Code Olympics Winter Championship 2026.

Design goals, in order:
1. Never guess. Malformed or ambiguous input raises CronError naming the
   field and the offending token instead of being silently reinterpreted.
2. Be explicit about semantics that differ between cron dialects
   (day-of-month/day-of-week combination, DST gaps and overlaps).
3. Depend on nothing outside the Python standard library.

Supported syntax (five fields: minute hour day-of-month month day-of-week):
  *            every value
  */15         every 15th value starting from the field minimum
  1,15,30      list
  9-17         range (reversed ranges are rejected)
  2/5          from 2 to the field maximum, every 5 (Vixie cron style)
  JAN, MON     three-letter names, case-insensitive, in month/day-of-week
  ?            "no specific value" in day-of-month/day-of-week (like *)
  L            last day of the month (day-of-month only)
  L-3          three days before the last day of the month
  LW           last weekday (Mon-Fri) of the month
  15W          weekday nearest to the 15th, staying inside the month
  5L, FRIL     last Friday of the month (day-of-week only)
  5#3, FRI#3  third Friday of the month (day-of-week only)
  @daily etc.  @yearly/@annually/@monthly/@weekly/@daily/@midnight/@hourly

Semantics:
  * Day-of-month/day-of-week follow Vixie cron: if either field starts
    with '*' or is '?', both fields must match; if both are restricted,
    a day matches when either field matches.
  * Day-of-week accepts 0-7, where both 0 and 7 mean Sunday.
  * Occurrences are computed in a named time zone. A local time that does
    not exist (spring-forward gap) is skipped. A local time that occurs
    twice (fall-back overlap) fires at both instants.
  * Impossible schedules (for example 30 February with day-of-week
    unrestricted) raise NoOccurrenceError after an 8-year search horizon
    instead of looping forever.
"""

from __future__ import annotations

import argparse
import bisect
import calendar
import json
import re
import sys
from dataclasses import dataclass, field as dc_field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "CronError",
    "NoOccurrenceError",
    "CronExpression",
    "parse",
    "main",
]

MAX_EXPRESSION_LENGTH = 500
SEARCH_HORIZON_DAYS = 8 * 366
MAX_COUNT = 1000

MONTH_NAMES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
DOW_NAMES = {
    "SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6,
}
MONTH_LABELS = [None, "January", "February", "March", "April", "May", "June",
                "July", "August", "September", "October", "November", "December"]
DOW_LABELS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday",
              "Friday", "Saturday"]

ALIASES = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}

_DIGITS = re.compile(r"^[0-9]+$")
_ALPHA = re.compile(r"^[A-Za-z]+$")


class CronError(ValueError):
    """The expression is malformed or ambiguous. The message says where."""


class NoOccurrenceError(LookupError):
    """No occurrence exists within the search horizon."""


def _fail(field_name: str, token: str, reason: str) -> CronError:
    return CronError(f"{field_name} field, token {token!r}: {reason}")


def _parse_number(text: str, field_name: str, token: str) -> int:
    if not _DIGITS.match(text):
        raise _fail(field_name, token,
                    f"{text!r} is not a plain ASCII number")
    if len(text) > 9:
        raise _fail(field_name, token, f"{text!r} is unreasonably large")
    return int(text)


def _parse_value(text: str, field_name: str, token: str,
                 names: dict | None, lo: int, hi: int) -> int:
    if _ALPHA.match(text):
        if names is None:
            raise _fail(field_name, token,
                        f"names are not allowed in the {field_name} field")
        key = text.upper()
        if key not in names:
            raise _fail(field_name, token,
                        f"unknown name {text!r}; use a three-letter name "
                        f"such as {next(iter(names))}")
        return names[key]
    value = _parse_number(text, field_name, token)
    if not lo <= value <= hi:
        raise _fail(field_name, token,
                    f"value {value} is outside the allowed range {lo}-{hi}")
    return value


def _expand_item(item: str, field_name: str, lo: int, hi: int,
                 names: dict | None, normalize=None) -> set[int]:
    """Expand one comma-list item of a plain numeric field into values."""
    if item == "":
        raise _fail(field_name, item, "empty list item (check for ',,' or a "
                                      "leading/trailing comma)")
    if item.count("/") > 1:
        raise _fail(field_name, item, "more than one '/' step separator")
    base, sep, step_text = item.partition("/")
    step = 1
    if sep:
        step = _parse_number(step_text, field_name, item)
        if step == 0:
            raise _fail(field_name, item, "step must be at least 1")
    if base == "*":
        start, end = lo, hi
    elif "-" in base:
        parts = base.split("-")
        if len(parts) != 2 or not all(parts):
            raise _fail(field_name, item, "malformed range")
        start = _parse_value(parts[0], field_name, item, names, lo, hi)
        end = _parse_value(parts[1], field_name, item, names, lo, hi)
        if start > end:
            raise _fail(field_name, item,
                        f"reversed range {parts[0]}-{parts[1]}; "
                        "write the smaller value first")
    elif base == "":
        raise _fail(field_name, item, "missing value before '/'")
    else:
        start = _parse_value(base, field_name, item, names, lo, hi)
        # "2/5" means 2..max step 5; a bare "2" means just 2.
        end = hi if sep else start
    values = set(range(start, end + 1, step))
    if normalize is not None:
        values = {normalize(v) for v in values}
    return values


def _parse_plain_field(raw: str, field_name: str, lo: int, hi: int,
                       names: dict | None = None, normalize=None) -> frozenset:
    values: set[int] = set()
    for item in raw.split(","):
        values |= _expand_item(item, field_name, lo, hi, names, normalize)
    return frozenset(values)


@dataclass(frozen=True)
class DayOfMonth:
    values: frozenset
    specials: tuple  # ("last", offset) | ("last_weekday",) | ("nearest_weekday", day)
    star: bool
    raw: str

    def matches(self, day: date) -> bool:
        if day.day in self.values:
            return True
        last_day = calendar.monthrange(day.year, day.month)[1]
        for special in self.specials:
            kind = special[0]
            if kind == "last":
                if day.day == last_day - special[1]:
                    return True
            elif kind == "last_weekday":
                candidate = last_day
                while date(day.year, day.month, candidate).weekday() >= 5:
                    candidate -= 1
                if day.day == candidate:
                    return True
            elif kind == "nearest_weekday":
                target = special[1]
                if target > last_day:
                    continue
                weekday = date(day.year, day.month, target).weekday()
                if weekday == 5:      # Saturday -> Friday, unless the 1st
                    candidate = target - 1 if target > 1 else target + 2
                elif weekday == 6:    # Sunday -> Monday, unless month end
                    candidate = target + 1 if target < last_day else target - 2
                else:
                    candidate = target
                if day.day == candidate:
                    return True
        return False


@dataclass(frozen=True)
class DayOfWeek:
    values: frozenset  # 0=Sunday .. 6=Saturday
    specials: tuple    # ("last", dow) | ("nth", dow, n)
    star: bool
    raw: str

    def matches(self, day: date) -> bool:
        dow = (day.weekday() + 1) % 7
        if dow in self.values:
            return True
        for special in self.specials:
            if special[1] != dow:
                continue
            if special[0] == "last":
                last_day = calendar.monthrange(day.year, day.month)[1]
                if day.day + 7 > last_day:
                    return True
            elif special[0] == "nth":
                if (day.day - 1) // 7 + 1 == special[2]:
                    return True
        return False


_DOM_LAST = re.compile(r"^L(?:-([0-9]+))?$", re.IGNORECASE)
_DOM_NEAREST = re.compile(r"^([0-9]+)W$", re.IGNORECASE)
_DOW_LAST = re.compile(r"^([A-Za-z]{3}|[0-9]{1,2})L$", re.IGNORECASE)
_DOW_NTH = re.compile(r"^([A-Za-z]{3}|[0-9]{1,2})#([0-9]+)$")


def _parse_dom(raw: str) -> DayOfMonth:
    if raw == "?":
        return DayOfMonth(frozenset(range(1, 32)), (), True, raw)
    values: set[int] = set()
    specials: list[tuple] = []
    for item in raw.split(","):
        upper = item.upper()
        if upper == "LW":
            specials.append(("last_weekday",))
        elif (m := _DOM_LAST.match(item)) is not None:
            offset = int(m.group(1)) if m.group(1) else 0
            if m.group(1) and offset == 0:
                raise _fail("day-of-month", item,
                            "L-0 is just L; write L")
            if offset > 30:
                raise _fail("day-of-month", item,
                            "offset from the last day must be at most 30")
            specials.append(("last", offset))
        elif (m := _DOM_NEAREST.match(item)) is not None:
            target = _parse_value(m.group(1), "day-of-month", item, None, 1, 31)
            specials.append(("nearest_weekday", target))
        elif "L" in upper or "W" in upper or "#" in item or "?" in item:
            raise _fail("day-of-month", item,
                        "unsupported modifier; supported forms are L, L-n, "
                        "LW and nW, each as its own list item")
        else:
            values |= _expand_item(item, "day-of-month", 1, 31, None)
    return DayOfMonth(frozenset(values), tuple(specials),
                      raw.startswith("*"), raw)


def _dow_value(text: str, item: str) -> int:
    value = _parse_value(text, "day-of-week", item, DOW_NAMES, 0, 7)
    return 0 if value == 7 else value


def _parse_dow(raw: str) -> DayOfWeek:
    if raw == "?":
        return DayOfWeek(frozenset(range(7)), (), True, raw)
    values: set[int] = set()
    specials: list[tuple] = []
    for item in raw.split(","):
        if item.upper() == "L":
            raise _fail("day-of-week", item,
                        "bare L is ambiguous here; write SAT for Saturday "
                        "or e.g. 5L / FRIL for the last Friday of the month")
        if (m := _DOW_LAST.match(item)) is not None:
            specials.append(("last", _dow_value(m.group(1), item)))
        elif (m := _DOW_NTH.match(item)) is not None:
            n = _parse_number(m.group(2), "day-of-week", item)
            if not 1 <= n <= 5:
                raise _fail("day-of-week", item,
                            "the # ordinal must be between 1 and 5")
            specials.append(("nth", _dow_value(m.group(1), item), n))
        elif "L" in item.upper() or "#" in item or "?" in item:
            raise _fail("day-of-week", item,
                        "unsupported modifier; supported forms are nL and "
                        "n#k, each as its own list item")
        else:
            values |= _expand_item(item, "day-of-week", 0, 7, DOW_NAMES,
                                   normalize=lambda v: 0 if v == 7 else v)
    return DayOfWeek(frozenset(values), tuple(specials),
                     raw.startswith("*"), raw)


@dataclass(frozen=True)
class CronExpression:
    raw: str
    minutes: frozenset
    hours: frozenset
    months: frozenset
    day_of_month: DayOfMonth
    day_of_week: DayOfWeek
    alias: str | None = dc_field(default=None)

    # -- matching ---------------------------------------------------------
    def matches_date(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        dom_ok = self.day_of_month.matches(day)
        dow_ok = self.day_of_week.matches(day)
        if self.day_of_month.star or self.day_of_week.star:
            return dom_ok and dow_ok
        return dom_ok or dow_ok

    def matches(self, moment: datetime) -> bool:
        """True if the wall-clock fields of an aware datetime match."""
        _require_aware(moment, "moment")
        if not (moment.minute in self.minutes
                and moment.hour in self.hours
                and moment.second == 0
                and moment.microsecond == 0
                and self.matches_date(moment.date())):
            return False
        # A wall time inside a DST gap never occurs, so it cannot match
        # even though its fields look right.
        round_trip = moment.astimezone(timezone.utc).astimezone(moment.tzinfo)
        return (round_trip.replace(tzinfo=None) == moment.replace(tzinfo=None)
                and round_trip.utcoffset() == moment.utcoffset())

    # -- occurrences ------------------------------------------------------
    def _times(self) -> list[tuple[int, int]]:
        cached = self.__dict__.get("_times_cache")
        if cached is None:
            cached = sorted((h, m) for h in self.hours for m in self.minutes)
            object.__setattr__(self, "_times_cache", cached)
        return cached

    def _candidates_on(self, day: date, tz, lo_minute: int = 0,
                       hi_minute: int = 1439) -> list[datetime]:
        """Real instants on a local date, in instant order.

        Nonexistent wall times (DST gap) produce nothing; ambiguous wall
        times (DST overlap) produce both instants.
        """
        found = []
        for hour, minute in self._times():
            if not lo_minute <= hour * 60 + minute <= hi_minute:
                continue
            first = datetime(day.year, day.month, day.day,
                             hour, minute, tzinfo=tz, fold=0)
            second = datetime(day.year, day.month, day.day,
                              hour, minute, tzinfo=tz, fold=1)
            if first.utcoffset() == second.utcoffset():
                found.append(first)  # unambiguous, definitely exists
                continue
            for candidate in (first, second):
                round_trip = candidate.astimezone(timezone.utc).astimezone(tz)
                if (round_trip.hour, round_trip.minute) != (hour, minute):
                    continue  # wall time never happens on this date
                if round_trip.utcoffset() != candidate.utcoffset():
                    continue
                found.append(candidate)
        # Deduplicate identical instants (fold is meaningless outside an
        # overlap, so both folds usually describe the same instant).
        unique = {c.astimezone(timezone.utc): c for c in found}
        return [unique[key] for key in sorted(unique)]

    @staticmethod
    def _offset_spread_minutes(day: date, tz) -> int:
        """Largest UTC-offset change during a local date, in minutes.

        Bounds how far a wall time's instant can drift from its wall
        position, which lets the search window below stay exact even on
        DST transition days.
        """
        offsets = set()
        for hour in (0, 6, 12, 18, 23):
            for fold in (0, 1):
                probe = datetime(day.year, day.month, day.day, hour, 59,
                                 tzinfo=tz, fold=fold)
                offsets.add(probe.utcoffset())
        spread = max(offsets) - min(offsets)
        return int(spread.total_seconds() // 60) + 1

    def next_after(self, after: datetime, tz=None) -> datetime:
        """First occurrence strictly after `after`, in `tz` if given."""
        _require_aware(after, "after")
        zone = _require_zone(tz) if tz is not None else after.tzinfo
        local_after = after.astimezone(zone)
        start = local_after.date()
        for offset in range(SEARCH_HORIZON_DAYS + 1):
            try:
                day = start + timedelta(days=offset)
            except OverflowError:
                break
            if not self.matches_date(day):
                continue
            if offset == 0:
                margin = self._offset_spread_minutes(day, zone)
                wall = local_after.hour * 60 + local_after.minute
                minutes = [h * 60 + m for h, m in self._times()]
                idx = bisect.bisect_right(minutes, wall)
                nxt = minutes[idx] if idx < len(minutes) else 1439
                candidates = self._candidates_on(
                    day, zone, lo_minute=wall - margin,
                    hi_minute=nxt + margin)
                if not any(c.astimezone(timezone.utc)
                           > after.astimezone(timezone.utc)
                           for c in candidates):
                    candidates = self._candidates_on(day, zone)
            else:
                margin = self._offset_spread_minutes(day, zone)
                first = self._times()[0]
                hi = first[0] * 60 + first[1] + margin
                candidates = self._candidates_on(day, zone, hi_minute=hi)
                if not candidates:
                    candidates = self._candidates_on(day, zone)
            for candidate in candidates:
                # Compare instants in UTC: comparing two datetimes that
                # share one tzinfo object ignores fold, which would drop
                # the second firing of an ambiguous wall time.
                if candidate.astimezone(timezone.utc) > after.astimezone(timezone.utc):
                    return candidate
        raise NoOccurrenceError(
            f"{self.raw!r} has no occurrence within 8 years after "
            f"{after.isoformat()} (impossible date such as 30 February?)")

    def previous_before(self, before: datetime, tz=None) -> datetime:
        """Last occurrence strictly before `before`, in `tz` if given."""
        _require_aware(before, "before")
        zone = _require_zone(tz) if tz is not None else before.tzinfo
        local_before = before.astimezone(zone)
        start = local_before.date()
        for offset in range(SEARCH_HORIZON_DAYS + 1):
            try:
                day = start - timedelta(days=offset)
            except OverflowError:
                break
            if not self.matches_date(day):
                continue
            if offset == 0:
                margin = self._offset_spread_minutes(day, zone)
                wall = local_before.hour * 60 + local_before.minute
                minutes = [h * 60 + m for h, m in self._times()]
                idx = bisect.bisect_left(minutes, wall)
                prv = minutes[idx - 1] if idx > 0 else 0
                candidates = self._candidates_on(
                    day, zone, lo_minute=prv - margin,
                    hi_minute=wall + margin)
                if not any(c.astimezone(timezone.utc)
                           < before.astimezone(timezone.utc)
                           for c in candidates):
                    candidates = self._candidates_on(day, zone)
            else:
                margin = self._offset_spread_minutes(day, zone)
                last = self._times()[-1]
                lo = last[0] * 60 + last[1] - margin
                candidates = self._candidates_on(day, zone, lo_minute=lo)
                if not candidates:
                    candidates = self._candidates_on(day, zone)
            for candidate in reversed(candidates):
                if candidate.astimezone(timezone.utc) < before.astimezone(timezone.utc):
                    return candidate
        raise NoOccurrenceError(
            f"{self.raw!r} has no occurrence within 8 years before "
            f"{before.isoformat()} (impossible date such as 30 February?)")

    def next_n(self, after: datetime, count: int, tz=None) -> list[datetime]:
        _require_count(count)
        results, cursor = [], after
        for _ in range(count):
            cursor = self.next_after(cursor, tz=tz)
            results.append(cursor)
        return results

    def previous_n(self, before: datetime, count: int, tz=None) -> list[datetime]:
        _require_count(count)
        results, cursor = [], before
        for _ in range(count):
            cursor = self.previous_before(cursor, tz=tz)
            results.append(cursor)
        return results

    # -- explanation ------------------------------------------------------
    def explain(self) -> str:
        lines = []
        if self.alias:
            lines.append(f"{self.alias} is shorthand for: {self.raw}")
        lines.append(f"Minutes: {_describe_values(self.minutes, 0, 59)}")
        lines.append(f"Hours: {_describe_values(self.hours, 0, 23)}")
        lines.append(f"Day of month: {_describe_dom(self.day_of_month)}")
        lines.append("Months: " + _describe_values(
            self.months, 1, 12, labels=MONTH_LABELS))
        lines.append(f"Day of week: {_describe_dow(self.day_of_week)}")
        if not self.day_of_month.star and not self.day_of_week.star:
            lines.append(
                "Note: both day fields are restricted, so (Vixie cron "
                "semantics) a day matches when either field matches.")
        return "\n".join(lines)


def _require_aware(moment, name: str) -> None:
    if not isinstance(moment, datetime):
        raise CronError(f"{name} must be a datetime, got {type(moment).__name__}")
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise CronError(
            f"{name} must be timezone-aware; a naive datetime has no "
            "unambiguous instant to schedule from")


def _require_zone(tz):
    from datetime import tzinfo as _tzinfo
    if not isinstance(tz, _tzinfo):
        raise CronError(f"tz must be a tzinfo such as ZoneInfo('Asia/Makassar'), "
                        f"got {tz!r}")
    return tz


def _require_count(count) -> None:
    if isinstance(count, bool) or not isinstance(count, int):
        raise CronError(f"count must be an integer, got {count!r}")
    if not 1 <= count <= MAX_COUNT:
        raise CronError(f"count must be between 1 and {MAX_COUNT}, got {count}")


def _describe_values(values, lo, hi, labels=None) -> str:
    if set(values) == set(range(lo, hi + 1)):
        return "every value"
    ordered = sorted(values)
    parts, start, prev = [], ordered[0], ordered[0]
    for value in ordered[1:] + [None]:
        if value is not None and value == prev + 1:
            prev = value
            continue
        label = (lambda v: labels[v]) if labels else str
        parts.append(label(start) if start == prev
                     else f"{label(start)}-{label(prev)}")
        if value is not None:
            start = prev = value
    return ", ".join(parts)


def _describe_dom(dom: DayOfMonth) -> str:
    parts = []
    if dom.values:
        parts.append(_describe_values(dom.values, 1, 31))
    for special in dom.specials:
        if special[0] == "last":
            parts.append("last day of the month" if special[1] == 0
                         else f"{special[1]} day(s) before the last day")
        elif special[0] == "last_weekday":
            parts.append("last weekday of the month")
        elif special[0] == "nearest_weekday":
            parts.append(f"weekday nearest to day {special[1]}")
    return "; ".join(parts) if parts else "no day"


def _describe_dow(dow: DayOfWeek) -> str:
    parts = []
    if dow.values:
        parts.append(_describe_values(dow.values, 0, 6, labels=DOW_LABELS))
    ordinals = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth"}
    for special in dow.specials:
        if special[0] == "last":
            parts.append(f"last {DOW_LABELS[special[1]]} of the month")
        elif special[0] == "nth":
            parts.append(f"{ordinals[special[2]]} {DOW_LABELS[special[1]]} "
                         "of the month")
    return "; ".join(parts) if parts else "no day"


def parse(expression: str) -> CronExpression:
    """Parse a cron expression, raising CronError on anything unclear."""
    if not isinstance(expression, str):
        raise CronError(f"expression must be a string, got "
                        f"{type(expression).__name__}")
    text = expression.strip()
    if not text:
        raise CronError("expression is empty")
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise CronError(f"expression is longer than "
                        f"{MAX_EXPRESSION_LENGTH} characters")
    if any((ord(ch) < 32 and ch != "\t") or ord(ch) == 127 for ch in text):
        raise CronError("expression contains control characters")
    if not text.isascii():
        raise CronError("expression must be plain ASCII; non-ASCII digits "
                        "and whitespace are not accepted")
    alias = None
    if text.startswith("@"):
        key = text.lower()
        if key == "@reboot":
            raise CronError("@reboot has no schedule to compute; it means "
                            "'at daemon startup'")
        if key not in ALIASES:
            raise CronError(f"unknown alias {text!r}; supported aliases: "
                            + ", ".join(sorted(ALIASES)))
        alias, text = key, ALIASES[key]
    fields = text.split()
    if len(fields) != 5:
        raise CronError(
            f"expected 5 fields (minute hour day-of-month month "
            f"day-of-week), got {len(fields)} in {expression!r}; "
            "seconds and year fields are not supported")
    minute_raw, hour_raw, dom_raw, month_raw, dow_raw = fields
    return CronExpression(
        raw=text,
        minutes=_parse_plain_field(minute_raw, "minute", 0, 59),
        hours=_parse_plain_field(hour_raw, "hour", 0, 23),
        months=_parse_plain_field(month_raw, "month", 1, 12, MONTH_NAMES),
        day_of_month=_parse_dom(dom_raw),
        day_of_week=_parse_dow(dow_raw),
        alias=alias,
    )


# ---------------------------------------------------------------------------
# Command line interface
# ---------------------------------------------------------------------------

def _parse_instant(text: str, zone) -> datetime:
    cleaned = text.strip()
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(cleaned)
    except ValueError:
        raise CronError(f"cannot parse --from {text!r}; use ISO 8601, "
                        "for example 2026-12-20T09:00:00+08:00") from None
    if moment.tzinfo is None:
        if zone is None:
            raise CronError("--from has no UTC offset; add one "
                            "(2026-12-20T09:00:00+08:00) or pass --tz")
        folds = [moment.replace(tzinfo=zone, fold=fold) for fold in (0, 1)]
        valid = []
        for candidate in folds:
            round_trip = candidate.astimezone(timezone.utc).astimezone(zone)
            if (round_trip.replace(tzinfo=None) == moment
                    and round_trip.utcoffset() == candidate.utcoffset()):
                valid.append(candidate)
        if not valid:
            raise CronError(
                f"--from {text!r} never happens in {zone} "
                "(daylight-saving gap); give an explicit UTC offset")
        if len(valid) == 2 and valid[0].utcoffset() != valid[1].utcoffset():
            raise CronError(
                f"--from {text!r} happens twice in {zone} "
                "(daylight-saving overlap); give an explicit UTC offset "
                "to say which one you mean")
        moment = valid[0]
    return moment


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cronscope",
        description="Parse a cron expression strictly and compute its "
                    "next (or previous) occurrences in a time zone.")
    parser.add_argument("expression", help="five-field cron expression, "
                                           "or an alias such as @daily")
    parser.add_argument("--from", dest="from_text", metavar="ISO",
                        help="start instant, ISO 8601 (default: now, UTC)")
    parser.add_argument("--tz", metavar="ZONE",
                        help="IANA time zone for the schedule, "
                             "e.g. Asia/Makassar (default: the --from offset)")
    parser.add_argument("--count", type=int, default=5,
                        help=f"how many occurrences, 1-{MAX_COUNT} (default 5)")
    parser.add_argument("--prev", action="store_true",
                        help="list previous occurrences instead of next")
    parser.add_argument("--explain", action="store_true",
                        help="also print a plain-language explanation")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON instead of plain text")
    args = parser.parse_args(argv)

    try:
        zone = None
        if args.tz:
            try:
                zone = ZoneInfo(args.tz)
            except (ZoneInfoNotFoundError, ValueError):
                raise CronError(f"unknown time zone {args.tz!r}; use an IANA "
                                "name such as Asia/Makassar or Europe/Berlin") \
                    from None
        schedule = parse(args.expression)
        start = (_parse_instant(args.from_text, zone) if args.from_text
                 else datetime.now(timezone.utc))
        if args.prev:
            occurrences = schedule.previous_n(start, args.count, tz=zone)
        else:
            occurrences = schedule.next_n(start, args.count, tz=zone)
    except NoOccurrenceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    except CronError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        payload = {
            "expression": schedule.raw,
            "alias": schedule.alias,
            "direction": "previous" if args.prev else "next",
            "from": start.isoformat(),
            "occurrences": [o.isoformat() for o in occurrences],
        }
        if args.explain:
            payload["explanation"] = schedule.explain()
        print(json.dumps(payload, indent=2))
    else:
        if args.explain:
            print(schedule.explain())
            print()
        for occurrence in occurrences:
            print(occurrence.isoformat())
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        # Downstream closed the pipe (e.g. `| head -1`): exit quietly.
        import os
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        sys.exit(141)
