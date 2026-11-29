"""What today's prune jobs keep per namespace, whether Sentinel would keep less, and "do not prune" in the
retention chain (pure: no database)."""

import unittest
from datetime import UTC, datetime, timedelta

from app.services.conductor import job_retention as jr
from app.services.conductor import observer
from app.services.conductor import settings as chain
from app.services.conductor.prefill import KEEP_KEYS as KEEP_OPTIONS

HOST, STORE = "pbs-frankfurt.example.com", "nas-a"


def job(job_id: str, ns: str | None = None, depth: int | None = None, **keep: int) -> dict:
    row = {"id": job_id, "store": STORE, "schedule": "daily"}
    if ns is not None:
        row["ns"] = ns
    if depth is not None:
        row["max-depth"] = depth
    row.update({k.replace("_", "-"): v for k, v in keep.items()})
    return row


class Coverage(unittest.TestCase):
    def test_a_job_without_ns_covers_every_namespace(self) -> None:
        for ns in ("", "a", "a/b/c"):
            self.assertTrue(jr.covers(job("all"), ns), ns)

    def test_ns_and_max_depth(self) -> None:
        self.assertTrue(jr.covers(job("j", ns="a"), "a"))
        self.assertTrue(jr.covers(job("j", ns="a"), "a/b/c"))
        self.assertFalse(jr.covers(job("j", ns="a"), "ab"))
        self.assertFalse(jr.covers(job("j", ns="a"), ""))
        self.assertFalse(jr.covers(job("j", ns="a", depth=0), "a/b"))
        self.assertTrue(jr.covers(job("j", ns="a", depth=1), "a/b"))
        self.assertFalse(jr.covers(job("j", ns="a", depth=1), "a/b/c"))
        self.assertFalse(jr.covers(job("j", depth=0), "a"))


class Today(unittest.TestCase):
    def test_no_job_keep_all_and_the_most_generous_value_per_option(self) -> None:
        self.assertEqual(jr.today([], "a").kind, jr.NONE)
        self.assertEqual(jr.today([job("nothing")], "a").kind, jr.ALL)
        now = jr.today([job("x", keep_daily=30, keep_monthly=6), job("y", ns="a", keep_daily=7, keep_weekly=4)], "a")
        self.assertEqual(
            (now.kind, dict(now.keep), now.jobs),
            (jr.KEEP, {"keep-daily": 30, "keep-weekly": 4, "keep-monthly": 6}, ("x", "y")),
        )
        # A covering job that keeps everything wins.
        self.assertEqual(jr.today([job("x", keep_last=1), job("all")], "a").kind, jr.ALL)


class Stricter(unittest.TestCase):
    def test_lower_or_absent_value_is_stricter(self) -> None:
        now = jr.today([job("x", keep_daily=30, keep_monthly=6)], "")
        self.assertFalse(jr.stricter(now, {"keep-daily": 30, "keep-monthly": 6}))
        self.assertFalse(jr.stricter(now, {"keep-daily": 60, "keep-monthly": 12, "keep-yearly": 1}))
        self.assertTrue(jr.stricter(now, {"keep-daily": 29, "keep-monthly": 6}))
        self.assertTrue(jr.stricter(now, {"keep-weekly": 5, "keep-monthly": 6}))  # the weekly default vs a daily job

    def test_pruning_where_nothing_is_pruned_today_is_stricter_and_keeping_everything_never(self) -> None:
        for now in (jr.today([], ""), jr.today([job("all")], "")):
            self.assertTrue(jr.stricter(now, {"keep-last": 100}))
            self.assertFalse(jr.stricter(now, {}))
            self.assertFalse(jr.stricter(now, None))
        self.assertFalse(jr.stricter(jr.today([job("x", keep_last=1)], ""), {}))


class DoNotPrune(unittest.TestCase):
    def test_no_prune_resolves_to_no_retention_even_with_a_guest_override(self) -> None:
        row = {"no_prune": True, "retention_daily": {"keep-daily": 5}}
        for pull in (False, True):
            self.assertEqual(chain.resolve_retention({"keep-last": 1}, "daily", row, None, {}, pull_target=pull), {})
        found = chain.resolve_retention_sourced(None, "weekly", row, None, {}, pull_target=False)
        self.assertEqual((found.value, found.source), ({}, chain.NAMESPACE))

    def test_the_observer_gives_no_group_of_such_a_namespace_a_retention(self) -> None:
        keys = {(HOST, STORE, "keep", "vm/100"), (HOST, STORE, "other", "vm/100")}
        guest = observer._RetentionGuest((HOST, STORE, "keep", "vm/101"), None, {"keep-last": 1}, "daily")
        rows = {(HOST, STORE, "keep"): {"no_prune": True}}
        found = observer._retention({*keys, guest.target}, [guest], set(), rows, {}, {})
        self.assertEqual(found, {(HOST, STORE, "other", "vm/100"): chain.DAILY_DEFAULT})


ROOT = (HOST, STORE, "offsite")
SUB = (HOST, STORE, "offsite/site-a")
OFFSITE_ROW = {"retention_daily": {"keep-last": 3}, "retention_weekly": {"keep-last": 3}}


def resolve(keys, guests=(), rows=None, active=frozenset()):
    return observer._retention(set(keys), list(guests), {ROOT}, rows or {}, {}, {}, active=active)


class PullRootSubNamespaces(unittest.TestCase):
    def test_an_offsite_copy_in_a_do_not_prune_sub_namespace_gets_no_retention(self) -> None:
        copy = (*SUB, "vm/100")
        guest = observer._RetentionGuest((HOST, "nas-src", "", "vm/100"), copy, None, "daily")
        rows = {ROOT: OFFSITE_ROW}
        self.assertEqual(resolve({copy}, [guest], rows)[copy], {"keep-last": 3})
        rows[SUB] = {"no_prune": True}
        self.assertNotIn(copy, resolve({copy}, [guest], rows))

    def test_an_unknown_group_in_a_sub_namespace_follows_the_roots_offsite_retention(self) -> None:
        unknown = (*SUB, "vm/900")
        self.assertEqual(resolve({unknown}, rows={ROOT: OFFSITE_ROW})[unknown], {"keep-last": 3})
        self.assertNotIn(unknown, resolve({unknown}, rows={ROOT: OFFSITE_ROW, SUB: {"no_prune": True}}))

    def test_a_sub_namespace_a_guest_backs_up_into_is_its_own(self) -> None:
        unknown = (*SUB, "vm/900")
        guest = observer._RetentionGuest((*SUB, "vm/101"), None, None, "daily")
        found = resolve({unknown, guest.target}, [guest], rows={ROOT: OFFSITE_ROW})
        self.assertEqual(found[unknown], chain.DAILY_DEFAULT)


class ActiveWithoutRetention(unittest.TestCase):
    """I3: on an ACTIVE datastore a namespace with no retention row of its own is not pruned (fail closed)."""

    def test_no_row_on_an_active_datastore_means_no_retention(self) -> None:
        unknown = (HOST, STORE, "new", "vm/900")
        guest = observer._RetentionGuest((HOST, STORE, "new", "vm/101"), None, None, "weekly")
        keys = {unknown, guest.target}
        self.assertEqual(resolve(keys, [guest])[unknown], chain.DAILY_DEFAULT)  # dry run: as before
        self.assertEqual(resolve(keys, [guest], active={(HOST, STORE)}), {})
        rows = {(HOST, STORE, "new"): {"retention_daily": {"keep-last": 5}}}
        found = resolve(keys, [guest], rows, active={(HOST, STORE)})
        self.assertEqual(found[unknown], {"keep-last": 5})
        self.assertEqual(found[guest.target], chain.WEEKLY_DEFAULT)  # the row exists: the chain as before

    def test_a_follower_of_a_root_with_a_row_is_pruned_by_the_root(self) -> None:
        unknown = (*SUB, "vm/900")
        found = resolve({unknown}, rows={ROOT: OFFSITE_ROW}, active={(HOST, STORE)})
        self.assertEqual(found[unknown], {"keep-last": 3})
        self.assertEqual(resolve({unknown}, active={(HOST, STORE)}), {})  # root without a row: nothing


class PveRules(unittest.TestCase):
    """Task 9c: PVE's own retention (storage or backup job) and which rule decides (PBS semantics: every rule
    prunes on its own, a snapshot survives only if EVERY rule that runs keeps it)."""

    def test_parse_pve_retention(self) -> None:
        self.assertEqual(jr.parse_pve("keep-daily=7,keep-last=3"), {"keep-last": 3, "keep-daily": 7})
        self.assertIsNone(jr.parse_pve("keep-all=1"))  # PVE does not prune
        self.assertIsNone(jr.parse_pve(""))
        self.assertIsNone(jr.parse_pve(None))
        self.assertEqual(jr.parse_pve("maxfiles=4"), {"keep-last": 4})  # legacy maxfiles = keep-last
        self.assertIsNone(jr.parse_pve("maxfiles=0"))  # 0 = unlimited
        self.assertEqual(jr.parse_pve("keep-all=0,keep-weekly=2"), {"keep-weekly": 2})
        self.assertIsNone(jr.parse_pve("keep-daily=x"))  # unreadable: not claimed


class PbsPruneSelection(unittest.TestCase):
    """`kept(times, keep, tz)`: PBS's own prune selection, cross-checked against tests/fake_pbs.py."""

    def days(self, n: int, start: datetime | None = None) -> list[datetime]:
        start = start or datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
        return [start - timedelta(days=i) for i in range(n)]

    def test_each_option_looks_only_past_what_the_earlier_ones_cover(self) -> None:
        times = self.days(10)
        self.assertEqual(len(jr.kept(times, {"keep-last": 3})), 3)
        # keep-last 3 covers three days; keep-daily 2 adds the two days before them.
        found = jr.kept(times, {"keep-last": 3, "keep-daily": 2})
        self.assertEqual(sorted(found, reverse=True), times[:5])
        self.assertEqual(jr.kept(times, {}), set(times))  # no keep option: everything stays

    def test_several_snapshots_a_day_keep_the_latest_per_day(self) -> None:
        base = datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
        times = [base - timedelta(hours=h) for h in range(0, 72, 6)]
        found = jr.kept(times, {"keep-daily": 2})
        self.assertEqual(sorted(found, reverse=True), [base, base - timedelta(hours=24)])

    def test_weeks_are_iso_weeks_and_periods_use_the_given_timezone(self) -> None:
        from zoneinfo import ZoneInfo

        berlin = ZoneInfo("Europe/Berlin")
        # 23:30 UTC on a Sunday is Monday 00:30 in Berlin: a new ISO week there, the same week in UTC.
        sunday = datetime(2026, 11, 29, 23, 30, tzinfo=UTC)
        times = [sunday, sunday - timedelta(hours=2)]
        self.assertEqual(len(jr.kept(times, {"keep-weekly": 2}, UTC)), 1)
        self.assertEqual(len(jr.kept(times, {"keep-weekly": 2}, berlin)), 2)

    def test_agrees_with_the_fake_pbs_on_random_snapshot_sets(self) -> None:
        import random

        from fake_pbs import FakePbs

        rng = random.Random(9)
        options = list(KEEP_OPTIONS)
        for _round in range(300):
            base = datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
            times = sorted({base - timedelta(minutes=rng.randrange(0, 60 * 24 * 900)) for _ in range(rng.randrange(1, 60))},
                           reverse=True)  # fmt: skip
            keep = {k: rng.randrange(1, 6) for k in rng.sample(options, rng.randrange(1, 4))}
            group = [{"backup-time": int(t.timestamp()), "protected": False} for t in times]
            marks = FakePbs._marks(group, keep)
            expected = {t for t in times if marks[int(t.timestamp())]}
            self.assertEqual(jr.kept(times, keep, UTC), expected, keep)


class Simulation(unittest.TestCase):
    """Task 9c: which rule decides, by simulating a regular history (one snapshot a day / a week)."""

    NOW = datetime(2026, 11, 29, 22, 0, tzinfo=UTC)

    def sim(self, pve, pbs=(), sentinel=None, cadence="daily"):
        return jr.simulate(pve, list(pbs), sentinel, self.NOW, cadence, UTC)

    def test_history_is_long_enough_and_regular(self) -> None:
        daily = jr.history(self.NOW, "daily", UTC)
        self.assertGreaterEqual(len(daily), 11 * 365)
        self.assertEqual(daily[0] - daily[1], timedelta(days=1))
        weekly = jr.history(self.NOW, "weekly", UTC)
        self.assertGreaterEqual(len(weekly), 11 * 52)
        self.assertEqual(weekly[0] - weekly[1], timedelta(days=7))

    def test_pve_keep_last_3_against_a_pbs_job_of_30_days_and_6_months_decides(self) -> None:
        found = self.sim({"keep-last": 3}, [{"keep-daily": 30, "keep-monthly": 6}])
        self.assertEqual((found.pve.count, found.pbs.count, found.combined.count), (3, 36, 3))
        self.assertEqual(found.verdict, "decisive")

    def test_a_laxer_pve_has_no_effect(self) -> None:
        found = self.sim({"keep-daily": 60, "keep-monthly": 12}, [{"keep-daily": 30, "keep-monthly": 6}])
        self.assertEqual(found.verdict, "laxer")
        self.assertEqual(found.combined.count, found.pbs.count)

    def test_both_limit_when_neither_contains_the_other(self) -> None:
        # PVE keeps the last 10, the job 7 days and 6 month-ends: only the 7 days are kept by both.
        found = self.sim({"keep-last": 10}, [{"keep-daily": 7, "keep-monthly": 6}])
        self.assertEqual((found.pve.count, found.pbs.count, found.combined.count), (10, 13, 7))
        self.assertEqual(found.verdict, "both")
        self.assertLess(found.combined.count, min(found.pve.count, found.pbs.count))

    def test_alone_and_rules_that_keep_everything(self) -> None:
        found = self.sim({"keep-last": 3}, [{}], {})  # a job without keep, Sentinel "do not prune"
        self.assertEqual((found.verdict, found.others_prune), ("decisive", False))
        self.assertIsNone(found.pbs)  # no PBS job prunes there

    def test_several_pbs_jobs_run_all_and_sentinel_counts(self) -> None:
        found = self.sim({"keep-weekly": 8}, [{"keep-daily": 7}, {"keep-weekly": 4}], {"keep-weekly": 5}, "weekly")
        self.assertEqual(found.pbs.count, 4)  # weekly snapshots: keep-daily 7 keeps 7, keep-weekly 4 then 4 of them
        self.assertEqual(found.sentinel.count, 5)
        self.assertEqual(found.verdict, "laxer")

    def test_age_in_words(self) -> None:
        from app.i18n import set_language

        set_language("de")
        self.assertEqual(jr_age(timedelta(days=2, hours=23)), "2 Tage")
        self.assertEqual(jr_age(timedelta(days=1)), "1 Tag")
        self.assertEqual(jr_age(timedelta(days=200)), "ca. 6 Monate")
        self.assertEqual(jr_age(timedelta(days=800)), "ca. 2 Jahre")


def jr_age(delta):
    from app.services.conductor import pve_prune

    return pve_prune.age_text(delta)
