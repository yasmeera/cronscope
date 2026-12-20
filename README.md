# CronScope

**Discipline: Precision** — Code Olympics Winter Championship 2026.

CronScope is a strict cron expression parser and occurrence calculator.
Cron looks trivial and is not: dialects disagree about day-of-month /
day-of-week combination, `L` means different things in different fields,
DST makes some local times not exist and others happen twice, and
impossible dates like 30 February make naive implementations loop
forever. CronScope's rule is **never guess**: anything malformed or
ambiguous fails loudly with an error naming the field and token, and
every semantic choice is documented below and pinned down by a test.

Pure Python 3.10+ standard library. No dependencies, no network, no
configuration.

## Run it

```bash
python3 cronscope.py "*/15 9-17 * * MON-FRI" \
    --from 2026-12-20T09:00:00+08:00 --tz Asia/Makassar --count 3 --explain
```

```
Minutes: 0, 15, 30, 45
Hours: 9-17
Day of month: every value
Months: every value
Day of week: Monday-Friday

2026-12-21T09:00:00+08:00
2026-12-21T09:15:00+08:00
2026-12-21T09:30:00+08:00
```

(20 December 2026 is a Sunday, so the first weekday run is Monday.)

More:

```bash
# Previous occurrences, JSON output
python3 cronscope.py "0 0 L * *" --from 2026-12-20T00:00:00Z --prev --json

# Aliases work too
python3 cronscope.py "@weekly" --from 2026-12-20T00:00:00+08:00 --tz Asia/Makassar

# As a library
python3 -c "from cronscope import parse; from datetime import datetime, timezone; \
print(parse('0 0 29 2 *').next_after(datetime(2026,1,1,tzinfo=timezone.utc)))"
```

Exit codes: `0` success, `2` malformed expression / bad arguments,
`3` the schedule has no occurrence (impossible date).

## Run the tests

One command, from the repository root:

```bash
python3 -m unittest discover -s tests -v
```

53 tests, organised by claim: parsing, hostile input, calendar edge
cases, DST behaviour, impossible schedules, the CLI contract, and a
brute-force cross-check that compares the fast day-iterating engine
against a naive minute-by-minute scan over 300 seeded random
expressions.

## Supported syntax

Five fields: `minute hour day-of-month month day-of-week`.

| Form | Meaning |
|---|---|
| `*` | every value |
| `*/15` | every 15th value from the field minimum |
| `1,15,30` | list |
| `9-17` | range (reversed ranges are rejected) |
| `2/5` | 2 to field maximum, every 5 |
| `JAN`, `MON` | three-letter names, case-insensitive |
| `?` | "no specific value" in the two day fields |
| `L`, `L-3` | last day of month, or 3 days before it |
| `LW` | last weekday of the month |
| `15W` | weekday nearest the 15th, never crossing the month |
| `FRIL`, `5L` | last Friday of the month |
| `FRI#3`, `5#3` | third Friday of the month |
| `@daily` etc. | `@yearly @annually @monthly @weekly @daily @midnight @hourly` |

## Semantics, stated plainly

- **Day-of-month + day-of-week (Vixie cron):** if either field starts
  with `*` or is `?`, both must match. If both are restricted, a day
  matches when **either** matches — `0 0 13 * FRI` fires on the 13th
  *and* on every Friday. `--explain` warns when this applies.
- **Sunday is 0 and 7.** `5-7` means Friday, Saturday, Sunday.
- **DST gap:** a local time that does not exist (spring forward) is
  skipped that day. `30 2 * * *` in Europe/Berlin skips 29 March 2026.
- **DST overlap:** a local time that happens twice (fall back) fires at
  **both** instants:

  ```
  $ python3 cronscope.py "30 2 * * *" --from 2026-10-24T00:00:00+02:00 \
        --tz Europe/Berlin --count 4
  2026-10-24T02:30:00+02:00
  2026-10-25T02:30:00+02:00
  2026-10-25T02:30:00+01:00
  2026-10-26T02:30:00+01:00
  ```

- **Impossible schedules fail, they don't hang:** `0 0 30 2 *` exits 3
  with an explanation after an 8-year search horizon. Note the OR rule
  above can rescue an impossible day-of-month: `0 0 31 4 FRI` still
  fires on April Fridays.
- **Naive datetimes are rejected** in the library API; a schedule needs
  an unambiguous instant. On the CLI, `--from` without an offset
  requires `--tz`.

## What is rejected, on purpose

Seconds/year fields (6-field expressions), `@reboot`, bare `L` in
day-of-week (ambiguous between dialects — write `SAT` or `FRIL`),
full month names (`JANUARY`), reversed ranges, step 0, empty list
items, `+5`, `5.0`, `0x10`, non-ASCII digits (Arabic-Indic, full-width),
absurdly large numbers, and expressions over 500 characters. Each
rejection names the field and token, e.g.
`minute field, token '99': value 99 is outside the allowed range 0-59`.

## Decisions

- **Day iteration, not minute scanning.** Occurrences are found by
  walking local dates and generating that date's matching times, so a
  leap-day schedule four years out resolves in milliseconds while a
  minute scan would take ~2 million steps. The naive scan still exists
  — in the test suite, as the independent oracle.
- **Instants compared in UTC.** Comparing two datetimes that share one
  `tzinfo` object ignores `fold` in Python, which silently drops the
  second firing of an ambiguous wall time. All comparisons here go
  through UTC; a regression test pins this.
- **One file, standard library only.** A judge can read the whole
  implementation in one sitting and run it on a clean checkout with
  nothing to install.

## Limitations

- No seconds or year field, no `@reboot`, no `L` in day-of-week
  (see above), no wrap-around ranges such as `FRI-MON` or `FRI-SUN`
  (write `5-7` or `5,6,0`).
- Search horizon is 8 years in each direction; a schedule whose next
  occurrence is further away (none exists for valid 5-field cron with
  a possible date) would raise `NoOccurrenceError`.

## AI tools

Built with an AI coding assistant (Muse) during the competition window,
directed and reviewed by the entrant: the assistant wrote the parser,
engine, tests and this README from the entrant's brief (Precision lane,
strictness over cleverness, DST and impossible-date handling as the
headline edge cases). Every claim above is backed by a test in
`tests/test_cronscope.py`, which is the fastest way to verify the
behaviour described here.
