"""Maintenance windows: occurrences in local time (DST both ways, month and year end, across midnight and the week
boundary), overlapping windows as one, "end now" of only the current occurrence, the form's validation (pure: no
database, no clock)."""

import unittest
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.services.conductor import maintenance
from app.services.conductor.maintenance import Invalid, Window

TZ = ZoneInfo("Europe/Berlin")


def local(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=TZ).astimezone(UTC)


def weekly(weekday: int, at: str, minutes: int, wid: int = 1, reason: str = "patch", **kw) -> Window:
    h, m = (int(x) for x in at.split(":"))
    return Window(wid, 1, "weekly", None, weekday, time(h, m), minutes, reason, **kw)


def once(start: datetime, minutes: int, wid: int = 1, reason: str = "patch", **kw) -> Window:
    return Window(wid, 1, "once", start, None, None, minutes, reason, **kw)


def starts(w: Window, since: datetime, until: datetime) -> list[tuple[datetime, datetime]]:
    return [(o.start, o.end) for o in maintenance.occurrences(w, since, until, TZ)]


class LocalStart(unittest.TestCase):
    def test_spring_forward_moves_a_start_in_the_skipped_hour_to_the_next_valid_time(self) -> None:
        # 2026-03-29: 02:00 CET -> 03:00 CEST; 02:30 does not exist
        self.assertEqual(maintenance.local_start(date(2026, 3, 29), time(2, 30), TZ), local(2026, 3, 29, 3, 0))
        self.assertEqual(
            maintenance.local_start(date(2026, 3, 29), time(2, 30), TZ), datetime(2026, 3, 29, 1, 0, tzinfo=UTC)
        )

    def test_fall_back_takes_the_first_of_the_repeated_hour(self) -> None:
        # 2026-10-25: 03:00 CEST -> 02:00 CET; 02:30 happens twice, the first is 00:30 UTC
        self.assertEqual(
            maintenance.local_start(date(2026, 10, 25), time(2, 30), TZ), datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
        )


class Weekly(unittest.TestCase):
    def test_a_weekly_window_follows_local_time_across_the_spring_change(self) -> None:
        w = weekly(6, "02:30", 120)  # Sundays 02:30, 2 h
        got = starts(w, local(2026, 3, 21), local(2026, 4, 6))
        # 22.03. 02:30 CET (01:30 UTC); 29.03. 02:30 skipped -> 03:00 CEST (01:00 UTC); 05.04. 02:30 CEST (00:30 UTC)
        self.assertEqual(
            [s for s, _e in got],
            [datetime(2026, 3, 22, 1, 30, tzinfo=UTC), datetime(2026, 3, 29, 1, 0, tzinfo=UTC),
             datetime(2026, 4, 5, 0, 30, tzinfo=UTC)],
        )  # fmt: skip
        self.assertTrue(all(e - s == timedelta(hours=2) for s, e in got))  # real elapsed time

    def test_the_repeated_hour_in_autumn_happens_once_and_lasts_real_time(self) -> None:
        w = weekly(6, "02:15", 60)  # Sunday 25.10.2026, inside the repeated hour
        got = starts(w, local(2026, 10, 24), local(2026, 10, 26))
        self.assertEqual(got, [(datetime(2026, 10, 25, 0, 15, tzinfo=UTC), datetime(2026, 10, 25, 1, 15, tzinfo=UTC))])
        # 22:00 Saturday for 6 h across the change: 6 real hours, ends at 03:00 local winter time
        w = weekly(5, "22:00", 360)
        ((s, e),) = starts(w, local(2026, 10, 24, 12), local(2026, 10, 25, 12))
        self.assertEqual((s, e - s), (local(2026, 10, 24, 22), timedelta(hours=6)))
        self.assertEqual(e.astimezone(TZ).strftime("%H:%M"), "03:00")

    def test_month_and_year_end_and_spanning_midnight(self) -> None:
        w = weekly(3, "23:00", 180)  # Thursdays 23:00-02:00
        got = starts(w, local(2026, 12, 28), local(2027, 1, 8))
        self.assertEqual([s for s, _e in got], [local(2026, 12, 31, 23), local(2027, 1, 7, 23)])
        self.assertEqual(got[0][1], local(2027, 1, 1, 2))  # into the next month and year
        # Sat 30.01.2027 23:30 for 2 h: across midnight into February
        w = weekly(5, "23:30", 120)
        self.assertIn(
            (local(2027, 1, 30, 23, 30), local(2027, 1, 31, 1, 30)), starts(w, local(2027, 1, 29), local(2027, 2, 2))
        )

    def test_an_occurrence_across_the_week_boundary_is_found_from_the_next_week(self) -> None:
        w = weekly(6, "22:00", 6 * 60)  # Sunday 22:00 to Monday 04:00
        got = starts(w, local(2026, 12, 7, 1), local(2026, 12, 7, 2))  # asked on Monday 01:00
        self.assertEqual(got, [(local(2026, 12, 6, 22), local(2026, 12, 7, 4))])
        # a 7-day window from last Monday still holds this Sunday
        w = weekly(0, "08:00", maintenance.MAX_MINUTES)
        self.assertEqual(len(starts(w, local(2026, 12, 13, 12), local(2026, 12, 13, 13))), 1)


class Once(unittest.TestCase):
    def test_a_one_time_window_and_end_now_of_it(self) -> None:
        start = local(2026, 12, 1, 22)
        w = once(start, 120)
        self.assertEqual(
            starts(w, start - timedelta(hours=1), start + timedelta(hours=5)), [(start, start + timedelta(hours=2))]
        )
        self.assertFalse(maintenance.past(w, start + timedelta(minutes=30)))
        ended = once(start, 120, ended_occurrence_start=start, ended_at=start + timedelta(minutes=30))
        self.assertEqual(starts(ended, start, start + timedelta(hours=5)), [(start, start + timedelta(minutes=30))])
        self.assertTrue(maintenance.past(ended, start + timedelta(minutes=31)))
        self.assertTrue(maintenance.past(w, start + timedelta(hours=2)))


class EndNowOfAWeeklySeries(unittest.TestCase):
    def test_only_the_current_occurrence_ends_and_next_week_comes_again(self) -> None:
        first = local(2026, 12, 1, 22)  # Tuesday
        w = weekly(1, "22:00", 120, ended_occurrence_start=first, ended_at=first + timedelta(minutes=10))
        got = starts(w, first - timedelta(hours=1), first + timedelta(days=8))
        self.assertEqual(got, [(first, first + timedelta(minutes=10)),
                               (local(2026, 12, 8, 22), local(2026, 12, 9, 0))])  # fmt: skip
        spans = maintenance.merged(maintenance.occurrences(w, first, first + timedelta(days=8), TZ))
        self.assertIsNone(maintenance.active(spans, first + timedelta(minutes=20)))
        self.assertIsNotNone(maintenance.active(spans, local(2026, 12, 8, 23)))


class Overlap(unittest.TestCase):
    def test_overlapping_windows_are_one_maintenance_with_both_reasons(self) -> None:
        a = once(local(2026, 12, 1, 22), 120, wid=1, reason="firmware")
        b = weekly(1, "23:00", 180, wid=2, reason="switch swap")  # Tuesday 23:00-02:00
        c = once(local(2026, 12, 2, 10), 30, wid=3, reason="later")
        occs = maintenance.all_occurrences([a, b, c], local(2026, 12, 1), local(2026, 12, 3), TZ)
        spans = maintenance.merged(occs)
        self.assertEqual(
            [(s.start, s.end, s.reasons) for s in spans],
            [(local(2026, 12, 1, 22), local(2026, 12, 2, 2), ("firmware", "switch swap")),
             (local(2026, 12, 2, 10), local(2026, 12, 2, 10, 30), ("later",))],
        )  # fmt: skip
        span = maintenance.active(spans, local(2026, 12, 2, 0))
        self.assertEqual((span.end, span.reason), (local(2026, 12, 2, 2), "firmware; switch swap"))
        self.assertEqual(len(maintenance.holding(occs, local(2026, 12, 1, 23, 30))), 2)
        self.assertTrue(maintenance.covers(spans, local(2026, 12, 2, 1)))
        self.assertFalse(maintenance.covers(spans, local(2026, 12, 2, 2)))  # the end is exclusive


class Validation(unittest.TestCase):
    NOW = local(2026, 11, 30, 12)

    def parse(self, **form):
        base = {
            "kind": "once",
            "date": "2026-12-01",
            "time": "22:00",
            "preset": "120",
            "reason": "  firmware   update ",
        }
        return maintenance.parse_form(base | form, TZ, self.NOW)

    def key(self, **form) -> str:
        with self.assertRaises(Invalid) as caught:
            self.parse(**form)
        return caught.exception.key

    def test_a_valid_one_time_and_weekly_window(self) -> None:
        fields = self.parse()
        self.assertEqual((fields["start_at"], fields["duration_minutes"], fields["reason"]),
                         (local(2026, 12, 1, 22), 120, "firmware update"))  # fmt: skip
        fields = self.parse(kind="weekly", weekday="1", time="7:05", preset="custom", hours="1", minutes="30")
        self.assertEqual((fields["weekday"], fields["start_time"], fields["duration_minutes"], fields["start_at"]),
                         (1, time(7, 5), 90, None))  # fmt: skip

    def test_every_field_is_checked(self) -> None:
        self.assertEqual(self.key(kind="daily"), "maintenance.err_kind")
        self.assertEqual(self.key(reason="   "), "maintenance.err_reason_missing")
        self.assertEqual(self.key(reason="x" * 201), "maintenance.err_reason_long")
        self.assertEqual(self.key(preset="custom", hours="0", minutes="14"), "maintenance.err_duration_range")
        self.assertEqual(self.key(preset="custom", hours="168", minutes="1"), "maintenance.err_duration_range")
        self.assertEqual(self.key(preset="custom", hours="x"), "maintenance.err_duration")
        self.assertEqual(self.key(time="24:00"), "maintenance.err_time")
        self.assertEqual(self.key(time="22"), "maintenance.err_time")
        self.assertEqual(self.key(date="2026-13-01"), "maintenance.err_date")
        self.assertEqual(self.key(kind="weekly", weekday="7"), "maintenance.err_weekday")
        self.assertEqual(self.key(date="2026-11-30", time="09:00", preset="60"), "maintenance.err_in_past")
        self.assertEqual(
            self.parse(preset="custom", hours="168", minutes="0")["duration_minutes"], maintenance.MAX_MINUTES
        )
        self.assertEqual(len(self.parse(reason="x" * 200)["reason"]), 200)

    def test_describe_is_language_neutral(self) -> None:
        self.assertEqual(maintenance.describe(self.parse(), TZ), "once · 2026-12-01 22:00 · 120 min")
        weekly_fields = self.parse(kind="weekly", weekday="1")
        self.assertEqual(maintenance.describe(weekly_fields, TZ), "weekly_1 · 22:00 · 120 min")


if __name__ == "__main__":
    unittest.main()


class Extension(unittest.TestCase):
    def test_an_extension_lengthens_only_the_occurrence_it_names(self) -> None:
        start = local(2026, 12, 1, 22)
        w = weekly(1, "22:00", 120, extended_occurrence_start=start, extended_minutes=90)
        got = starts(w, local(2026, 12, 1), local(2026, 12, 9, 12))
        self.assertEqual(got, [(start, start + timedelta(minutes=210)),
                               (local(2026, 12, 8, 22), local(2026, 12, 9, 0))])  # fmt: skip

    def test_an_extended_occurrence_can_be_ended_early_and_the_end_wins(self) -> None:
        start = local(2026, 12, 1, 22)
        w = once(start, 120, extended_occurrence_start=start, extended_minutes=60, ended_occurrence_start=start,
                 ended_at=start + timedelta(minutes=150))  # fmt: skip
        (occ,) = maintenance.occurrences(w, start, start + timedelta(days=1), TZ)
        self.assertEqual((occ.end, occ.planned_end, occ.ended_early, occ.extended_minutes),
                         (start + timedelta(minutes=150), start + timedelta(minutes=180), True, 60))  # fmt: skip

    def test_a_long_extension_is_still_found_a_week_later(self) -> None:
        start = local(2026, 12, 1, 22)
        w = weekly(1, "22:00", 120, extended_occurrence_start=start, extended_minutes=7 * 24 * 60 - 120)
        holding = maintenance.holding(maintenance.occurrences(w, local(2026, 12, 8, 20), local(2026, 12, 8, 21), TZ),
                                      local(2026, 12, 8, 20, 30))  # fmt: skip
        self.assertEqual([o.start for o in holding], [start])

    def test_only_offered_steps_up_to_the_maximum_in_all(self) -> None:
        start = local(2026, 12, 1, 22)
        w = once(start, 120, extended_occurrence_start=start, extended_minutes=30)
        (occ,) = maintenance.occurrences(w, start, start + timedelta(days=1), TZ)
        self.assertEqual(maintenance.extended_total(w, occ, 60), 90)
        with self.assertRaises(Invalid):
            maintenance.extended_total(w, occ, 45)
        long = once(start, maintenance.MAX_MINUTES - 20)
        (occ,) = maintenance.occurrences(long, start, start + timedelta(days=1), TZ)
        with self.assertRaises(Invalid):
            maintenance.extended_total(long, occ, 30)
