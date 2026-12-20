"""CronScope test suite.

Run everything with one command from the repository root:

    python3 -m unittest discover -s tests -v

The suite is organised by the claims the README makes: strict parsing,
field semantics, calendar edge cases, DST behaviour, impossible
schedules, the CLI contract, and a brute-force cross-check that compares
the fast day-iterating engine against a naive minute-by-minute scan.
"""

import io
import json
import random
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import cronscope
from cronscope import CronError, NoOccurrenceError, parse

UTC = timezone.utc
MAKASSAR = ZoneInfo("Asia/Makassar")
BERLIN = ZoneInfo("Europe/Berlin")
NEW_YORK = ZoneInfo("America/New_York")


def dt(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class ParsingTests(unittest.TestCase):
    def test_star_fields(self):
        expr = parse("* * * * *")
        self.assertEqual(expr.minutes, frozenset(range(60)))
        self.assertEqual(expr.hours, frozenset(range(24)))

    def test_steps_ranges_lists(self):
        expr = parse("*/15 9-17 1,15 JAN-MAR MON-FRI")
        self.assertEqual(expr.minutes, frozenset({0, 15, 30, 45}))
        self.assertEqual(expr.hours, frozenset(range(9, 18)))
        self.assertEqual(expr.months, frozenset({1, 2, 3}))
        self.assertEqual(expr.day_of_week.values, frozenset({1, 2, 3, 4, 5}))

    def test_open_ended_step(self):
        self.assertEqual(parse("2/5 * * * *").minutes,
                         frozenset(range(2, 60, 5)))

    def test_range_step(self):
        self.assertEqual(parse("0-30/10 * * * *").minutes,
                         frozenset({0, 10, 20, 30}))

    def test_step_larger_than_range_yields_start(self):
        self.assertEqual(parse("5/100 * * * *").minutes, frozenset({5}))

    def test_names_case_insensitive(self):
        expr = parse("0 0 * jan mon")
        self.assertEqual(expr.months, frozenset({1}))
        self.assertEqual(expr.day_of_week.values, frozenset({1}))

    def test_sunday_is_zero_and_seven(self):
        self.assertEqual(parse("0 0 * * 0").day_of_week.values, frozenset({0}))
        self.assertEqual(parse("0 0 * * 7").day_of_week.values, frozenset({0}))
        self.assertEqual(parse("0 0 * * 5-7").day_of_week.values,
                         frozenset({5, 6, 0}))

    def test_question_mark(self):
        expr = parse("0 0 ? * MON")
        self.assertTrue(expr.day_of_month.star)

    def test_aliases(self):
        self.assertEqual(parse("@daily").raw, "0 0 * * *")
        self.assertEqual(parse("@weekly").day_of_week.values, frozenset({0}))
        self.assertEqual(parse("@hourly").minutes, frozenset({0}))

    def test_extra_whitespace_and_tabs(self):
        self.assertEqual(parse("  0\t0   * * *  ").minutes, frozenset({0}))

    def test_duplicates_deduplicated(self):
        self.assertEqual(parse("5,5,5 * * * *").minutes, frozenset({5}))

    def test_leading_zeros_allowed(self):
        self.assertEqual(parse("05 09 * * *").hours, frozenset({9}))


class HostileInputTests(unittest.TestCase):
    """Every malformed expression must fail loudly, naming the problem."""

    BAD = [
        "", "   ", "* * * *", "* * * * * *", "0 0 * * * 2027",
        "60 * * * *", "* 24 * * *", "* * 0 * *", "* * 32 * *",
        "* * * 13 *", "* * * 0 *", "* * * * 8",
        "*/0 * * * *", "*/-1 * * * *", "5/ * * * *", "/5 * * * *",
        "5//2 * * * *", "5-2 * * * *", "17-9 * * * *",
        "1,,2 * * * *", ",1 * * * *", "1, * * * *",
        "a * * * *", "0 0 * FOO *", "0 0 * JANUARY *", "0 0 * JA *",
        "0 0 * * FUNDAY", "JAN * * * *", "0 MON * * *",
        "+5 * * * *", "-5 * * * *", "5.0 * * * *", "5e1 * * * *",
        "0x10 * * * *", "٥ * * * *",  # Arabic-Indic digit five
        "５ * * * *",                  # full-width digit five
        "9999999999 * * * *", "*/9999999999 * * * *",
        "? * * * *", "* ? * * *", "* * * ? *",
        "0 0 L-0 * *", "0 0 L-31 * *", "0 0 0W * *", "0 0 32W * *",
        "0 0 1L * *", "0 0 * * L", "0 0 * * 5#0", "0 0 * * 5#6",
        "0 0 * * 8L", "0 0 * * 5#", "0 0 * * #3",
        "@reboot", "@sometimes", "@daily extra", "@",
        "0 0 * * MON#2,FRIL extra",
        "* * * * *\n0 0 * * *", "0;0 * * * *", "$(reboot) * * * *",
    ]

    def test_all_rejected(self):
        for expression in self.BAD:
            with self.subTest(expression=expression):
                with self.assertRaises(CronError):
                    parse(expression)

    def test_non_string_rejected(self):
        for value in (None, 42, ["* * * * *"], b"* * * * *"):
            with self.subTest(value=value):
                with self.assertRaises(CronError):
                    parse(value)

    def test_overlong_expression_rejected(self):
        with self.assertRaises(CronError):
            parse("0 " * 400 + "* * *")

    def test_error_names_the_field(self):
        with self.assertRaises(CronError) as caught:
            parse("99 * * * *")
        self.assertIn("minute", str(caught.exception))
        with self.assertRaises(CronError) as caught:
            parse("* * * * 9")
        self.assertIn("day-of-week", str(caught.exception))


class OccurrenceTests(unittest.TestCase):
    def test_next_is_strictly_after(self):
        expr = parse("0 9 * * *")
        start = dt("2026-12-20T09:00:00+08:00")
        self.assertEqual(expr.next_after(start, tz=MAKASSAR),
                         dt("2026-12-21T09:00:00+08:00"))

    def test_previous_is_strictly_before(self):
        expr = parse("0 9 * * *")
        start = dt("2026-12-20T09:00:00+08:00")
        self.assertEqual(expr.previous_before(start, tz=MAKASSAR),
                         dt("2026-12-19T09:00:00+08:00"))

    def test_weekday_schedule_skips_weekend(self):
        # 2026-12-20 is a Sunday; next weekday 09:00 is Monday 21st.
        expr = parse("0 9 * * MON-FRI")
        start = dt("2026-12-20T00:00:00+08:00")
        self.assertEqual(expr.next_after(start, tz=MAKASSAR),
                         dt("2026-12-21T09:00:00+08:00"))

    def test_leap_day(self):
        expr = parse("0 0 29 2 *")
        self.assertEqual(expr.next_after(dt("2026-01-01T00:00:00Z")),
                         dt("2028-02-29T00:00:00Z"))
        self.assertEqual(expr.next_after(dt("2028-02-29T00:00:00Z")),
                         dt("2032-02-29T00:00:00Z"))

    def test_month_end_and_short_months(self):
        expr = parse("0 0 31 * *")
        results = expr.next_n(dt("2026-01-30T00:00:00Z"), 3)
        self.assertEqual([r.day for r in results], [31, 31, 31])
        self.assertEqual([r.month for r in results], [1, 3, 5])

    def test_last_day_of_month(self):
        expr = parse("0 0 L * *")
        results = expr.next_n(dt("2026-01-01T00:00:00Z"), 3)
        self.assertEqual([(r.month, r.day) for r in results],
                         [(1, 31), (2, 28), (3, 31)])

    def test_last_day_offset(self):
        expr = parse("0 0 L-1 * *")
        self.assertEqual(expr.next_after(dt("2026-02-01T00:00:00Z")),
                         dt("2026-02-27T00:00:00Z"))

    def test_last_weekday(self):
        # 2026-01-31 is a Saturday, so LW is Friday 30th.
        expr = parse("0 0 LW * *")
        self.assertEqual(expr.next_after(dt("2026-01-01T00:00:00Z")),
                         dt("2026-01-30T00:00:00Z"))

    def test_nearest_weekday(self):
        # 2026-08-15 is a Saturday -> Friday 14th.
        expr = parse("0 0 15W * *")
        self.assertEqual(expr.next_after(dt("2026-08-01T00:00:00Z")),
                         dt("2026-08-14T00:00:00Z"))
        # 2026-03-01 is a Sunday -> Monday 2nd (never crosses the month).
        expr = parse("0 0 1W * *")
        self.assertEqual(expr.next_after(dt("2026-02-15T00:00:00Z")),
                         dt("2026-03-02T00:00:00Z"))

    def test_nth_weekday(self):
        # Third Friday of December 2026 is the 18th.
        expr = parse("0 0 * * FRI#3")
        self.assertEqual(expr.next_after(dt("2026-12-01T00:00:00Z")),
                         dt("2026-12-18T00:00:00Z"))

    def test_fifth_weekday_may_not_exist(self):
        # February 2026 has only four Mondays; March 2026 has five,
        # the fifth being 30 March.
        expr = parse("0 0 * * MON#5")
        self.assertEqual(expr.next_after(dt("2026-02-01T00:00:00Z")),
                         dt("2026-03-30T00:00:00Z"))

    def test_last_weekday_of_month_by_name(self):
        # Last Friday of December 2026 is the 25th.
        expr = parse("0 0 * * FRIL")
        self.assertEqual(expr.next_after(dt("2026-12-01T00:00:00Z")),
                         dt("2026-12-25T00:00:00Z"))

    def test_dom_dow_or_semantics(self):
        # Both restricted: Vixie semantics fire on the 13th AND on
        # every Friday. From Sunday 2026-12-20 the next is Friday 25th,
        # not Friday 2027-01-13-style intersection behaviour.
        expr = parse("0 0 13 * FRI")
        self.assertEqual(expr.next_after(dt("2026-12-20T00:00:00Z")),
                         dt("2026-12-25T00:00:00Z"))
        self.assertEqual(expr.next_after(dt("2027-01-01T00:00:00Z")),
                         dt("2027-01-01T00:00:00Z") if False else
                         dt("2027-01-08T00:00:00Z"))

    def test_dom_dow_and_when_one_is_star(self):
        expr = parse("0 0 * * FRI")
        self.assertEqual(expr.next_after(dt("2026-12-20T00:00:00Z")),
                         dt("2026-12-25T00:00:00Z"))
        expr = parse("0 0 13 * *")
        self.assertEqual(expr.next_after(dt("2026-12-20T00:00:00Z")),
                         dt("2027-01-13T00:00:00Z"))

    def test_impossible_date_raises(self):
        for expression in ("0 0 30 2 *", "0 0 31 4 *", "0 0 31 2 *"):
            with self.subTest(expression=expression):
                with self.assertRaises(NoOccurrenceError):
                    parse(expression).next_after(dt("2026-01-01T00:00:00Z"))

    def test_impossible_dom_rescued_by_dow_or(self):
        # 31 April never exists, but both day fields are restricted, so
        # the Friday side still fires.
        expr = parse("0 0 31 4 FRI")
        result = expr.next_after(dt("2026-04-01T00:00:00Z"))
        self.assertEqual(result.weekday(), 4)  # a Friday in April
        self.assertEqual(result.month, 4)

    def test_naive_datetime_rejected(self):
        expr = parse("* * * * *")
        with self.assertRaises(CronError):
            expr.next_after(datetime(2026, 1, 1))
        with self.assertRaises(CronError):
            expr.matches(datetime(2026, 1, 1))

    def test_count_validation(self):
        expr = parse("* * * * *")
        start = dt("2026-01-01T00:00:00Z")
        for bad in (0, -1, 1001, 1.5, "3", True):
            with self.subTest(count=bad):
                with self.assertRaises(CronError):
                    expr.next_n(start, bad)

    def test_matches(self):
        expr = parse("30 9 * * MON")
        self.assertTrue(expr.matches(dt("2026-12-21T09:30:00+08:00")))
        self.assertFalse(expr.matches(dt("2026-12-21T09:30:30+08:00")))
        self.assertFalse(expr.matches(dt("2026-12-22T09:30:00+08:00")))

    def test_year_boundary(self):
        expr = parse("0 0 1 1 *")
        self.assertEqual(expr.next_after(dt("2026-12-31T23:59:00Z")),
                         dt("2027-01-01T00:00:00Z"))
        self.assertEqual(expr.previous_before(dt("2027-01-01T00:00:00Z")),
                         dt("2026-01-01T00:00:00Z"))


class DstTests(unittest.TestCase):
    def test_spring_forward_gap_is_skipped_berlin(self):
        # 2026-03-29 02:30 does not exist in Berlin.
        expr = parse("30 2 * * *")
        results = expr.next_n(dt("2026-03-28T00:00:00+01:00"), 3, tz=BERLIN)
        self.assertEqual([r.day for r in results], [28, 30, 31])

    def test_fall_back_overlap_fires_twice_berlin(self):
        # 2026-10-25 02:30 happens at +02:00 and again at +01:00.
        expr = parse("30 2 * * *")
        results = expr.next_n(dt("2026-10-24T00:00:00+02:00"), 4, tz=BERLIN)
        offsets = [r.utcoffset() for r in results]
        self.assertEqual(offsets, [timedelta(hours=2), timedelta(hours=2),
                                   timedelta(hours=1), timedelta(hours=1)])
        instants = [r.astimezone(UTC) for r in results]
        self.assertEqual(instants, sorted(instants))
        self.assertEqual(instants[2] - instants[1], timedelta(hours=1))

    def test_fall_back_previous_walks_both_instants(self):
        expr = parse("30 2 * * *")
        results = expr.previous_n(dt("2026-10-26T00:00:00+01:00"), 3,
                                  tz=BERLIN)
        # 25 Oct 02:30 at +01:00, then the same wall time at +02:00,
        # then 24 Oct at +02:00.
        self.assertEqual([r.utcoffset() for r in results],
                         [timedelta(hours=1), timedelta(hours=2),
                          timedelta(hours=2)])

    def test_spring_forward_new_york(self):
        # 2026-03-08 02:30 does not exist in New York.
        expr = parse("30 2 * * *")
        results = expr.next_n(dt("2026-03-07T00:00:00-05:00"), 3,
                              tz=NEW_YORK)
        self.assertEqual([r.day for r in results], [7, 9, 10])

    def test_no_dst_zone_is_stable(self):
        expr = parse("0 9 * * *")
        results = expr.next_n(dt("2026-12-20T00:00:00+08:00"), 3,
                              tz=MAKASSAR)
        self.assertTrue(all(r.utcoffset() == timedelta(hours=8)
                            for r in results))


class BruteForceCrossCheckTests(unittest.TestCase):
    """The day-iterating engine must agree with a naive minute scan."""

    def naive_next(self, expr, start, limit_minutes=60 * 24 * 40):
        cursor = start.replace(second=0, microsecond=0)
        for _ in range(limit_minutes):
            cursor += timedelta(minutes=1)
            if expr.matches(cursor):
                return cursor
        return None

    def test_random_expressions_agree_with_naive_scan(self):
        rng = random.Random(20261220)
        start = dt("2026-12-20T00:00:00+08:00")
        checked = 0
        for _ in range(300):
            minute = rng.choice(["*", "*/7", "0", "13", "0,30", "5-55/10"])
            hour = rng.choice(["*", "9", "9-17", "*/6", "0,12"])
            dom = rng.choice(["*", "1", "15", "L", "1,15", "*/3"])
            month = rng.choice(["*", "12", "1,12", "*/2"])
            dow = rng.choice(["*", "MON", "MON-FRI", "0", "SAT,SUN", "FRI#2"])
            expr = parse(f"{minute} {hour} {dom} {month} {dow}")
            expected = self.naive_next(expr, start)
            if expected is None:
                continue
            self.assertEqual(expr.next_after(start, tz=MAKASSAR), expected,
                             msg=expr.raw)
            checked += 1
        self.assertGreater(checked, 200)


class ExplainTests(unittest.TestCase):
    def test_explain_mentions_or_semantics(self):
        text = parse("0 0 13 * FRI").explain()
        self.assertIn("either field matches", text)

    def test_explain_alias(self):
        self.assertIn("@daily", parse("@daily").explain())

    def test_explain_specials(self):
        text = parse("0 0 LW * FRIL").explain()
        self.assertIn("last weekday", text)
        self.assertIn("last Friday", text)


class CliTests(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cronscope.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_basic_run(self):
        code, out, _ = self.run_cli(
            ["0 9 * * MON-FRI", "--from", "2026-12-20T00:00:00+08:00",
             "--tz", "Asia/Makassar", "--count", "2"])
        self.assertEqual(code, 0)
        self.assertIn("2026-12-21T09:00:00+08:00", out)
        self.assertIn("2026-12-22T09:00:00+08:00", out)

    def test_json_output(self):
        code, out, _ = self.run_cli(
            ["@daily", "--from", "2026-12-20T12:00:00Z", "--count", "1",
             "--json", "--explain"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["occurrences"], ["2026-12-21T00:00:00+00:00"])
        self.assertEqual(payload["alias"], "@daily")
        self.assertIn("explanation", payload)

    def test_prev_flag(self):
        code, out, _ = self.run_cli(
            ["0 9 * * *", "--from", "2026-12-20T09:00:00+08:00",
             "--tz", "Asia/Makassar", "--count", "1", "--prev"])
        self.assertEqual(code, 0)
        self.assertIn("2026-12-19T09:00:00+08:00", out)

    def test_bad_expression_exit_2(self):
        code, _, err = self.run_cli(["99 * * * *"])
        self.assertEqual(code, 2)
        self.assertIn("minute", err)

    def test_impossible_exit_3(self):
        code, _, err = self.run_cli(
            ["0 0 30 2 *", "--from", "2026-01-01T00:00:00Z"])
        self.assertEqual(code, 3)
        self.assertIn("no occurrence", err)

    def test_bad_timezone_exit_2(self):
        code, _, err = self.run_cli(["* * * * *", "--tz", "Mars/Olympus"])
        self.assertEqual(code, 2)
        self.assertIn("time zone", err)

    def test_naive_from_without_tz_exit_2(self):
        code, _, err = self.run_cli(
            ["* * * * *", "--from", "2026-12-20T09:00:00"])
        self.assertEqual(code, 2)
        self.assertIn("offset", err)

    def test_naive_from_with_tz_ok(self):
        code, out, _ = self.run_cli(
            ["0 9 * * *", "--from", "2026-12-20T00:00:00",
             "--tz", "Asia/Makassar", "--count", "1"])
        self.assertEqual(code, 0)
        self.assertIn("2026-12-20T09:00:00+08:00", out)


if __name__ == "__main__":
    unittest.main()


class RegressionTests(unittest.TestCase):
    """Bugs found by hostile review, pinned so they stay fixed."""

    def test_naive_from_in_dst_gap_rejected(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cronscope.main(
                ["15 3 * * *", "--from", "2026-03-08T02:30:00",
                 "--tz", "America/New_York", "--count", "1"])
        self.assertEqual(code, 2)
        self.assertIn("never happens", err.getvalue())

    def test_naive_from_in_dst_overlap_rejected(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cronscope.main(
                ["15 3 * * *", "--from", "2026-11-01T01:30:00",
                 "--tz", "America/New_York", "--count", "1"])
        self.assertEqual(code, 2)
        self.assertIn("happens twice", err.getvalue())

    def test_datetime_bounds_raise_no_occurrence_not_overflow(self):
        expr = parse("0 0 * * *")
        with self.assertRaises(NoOccurrenceError):
            expr.next_after(datetime(9999, 12, 31, 23, 59, tzinfo=UTC))
        with self.assertRaises(NoOccurrenceError):
            expr.previous_before(datetime(1, 1, 1, 0, 0, tzinfo=UTC))

    def test_matches_rejects_gap_wall_time_and_microseconds(self):
        self.assertFalse(parse("30 2 * * *").matches(
            datetime(2026, 3, 8, 2, 30, tzinfo=NEW_YORK)))
        self.assertFalse(parse("0 9 * * *").matches(
            datetime(2026, 1, 1, 9, 0, 0, 500000, tzinfo=UTC)))

    def test_leading_zeros_consistent_in_specials(self):
        self.assertEqual(parse("0 0 * * 07L").day_of_week.specials,
                         (("last", 0),))
        self.assertEqual(parse("0 0 * * 05#3").day_of_week.specials,
                         (("nth", 5, 3),))

    def test_non_ascii_whitespace_rejected(self):
        with self.assertRaises(CronError):
            parse("0 0 * * *")   # non-breaking space
        with self.assertRaises(CronError):
            parse("0　0 * * *")   # ideographic space

    def test_tz_argument_type_checked(self):
        with self.assertRaises(CronError):
            parse("* * * * *").next_after(
                dt("2026-01-01T00:00:00Z"), tz="America/New_York")
