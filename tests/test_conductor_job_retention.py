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

    def test_more_options_with_values_at_least_as_high_can_still_delete_more(self) -> None:
        # PBS's prune is not monotone: history pruned daily by keep-monthly 5; adding keep-weekly 1 lets the
        # weekly option take a slot of the newest snapshot's week and REMOVE the month's last one.
        now = jr.today([job("j", keep_monthly=5)], "")
        self.assertTrue(jr.stricter(now, {"keep-monthly": 5, "keep-weekly": 1}))
        times = [datetime(2024, 1, 1, 22, tzinfo=UTC) + timedelta(days=d) for d in range(154)]
        left = jr.replay(times, [{"keep-monthly": 5}])
        lost = jr.kept(left, {"keep-monthly": 5}) - jr.kept(left, {"keep-monthly": 5, "keep-weekly": 1})
        self.assertEqual([t.date().isoformat() for t in lost], ["2024-05-31"])  # the only May snapshot

    def test_the_same_option_set_with_values_at_least_as_high_is_not_stricter(self) -> None:
        now = jr.today([job("j", keep_daily=7, keep_monthly=6)], "")
        self.assertFalse(jr.stricter(now, {"keep-daily": 7, "keep-monthly": 6}))
        self.assertFalse(jr.stricter(now, {"keep-daily": 14, "keep-monthly": 12}))
        self.assertTrue(jr.dominates({"keep-daily": 14, "keep-monthly": 12}, {"keep-daily": 7, "keep-monthly": 6}))
        self.assertFalse(jr.dominates({"keep-daily": 14, "keep-monthly": 12, "keep-yearly": 1}, {"keep-daily": 7}))

    def test_another_option_set_is_simulated_and_may_pass(self) -> None:
        now = jr.today([job("j", keep_last=3)], "")
        self.assertFalse(jr.stricter(now, {"keep-last": 3, "keep-daily": 7}))  # simulated: no loss
        self.assertTrue(jr.stricter(now, {"keep-daily": 2}))

    def test_several_jobs_are_compared_one_by_one_not_as_their_merged_values(self) -> None:
        now = jr.today([job("m", keep_monthly=5), job("w", keep_weekly=1)], "")
        self.assertEqual(dict(now.keep), {"keep-weekly": 1, "keep-monthly": 5})
        self.assertEqual(now.rules, ({"keep-monthly": 5}, {"keep-weekly": 1}))
        self.assertTrue(jr.loses([{"keep-monthly": 5}], dict(now.keep)))  # the merged values lose against one job

    def test_several_backups_a_day_are_simulated_where_keep_last_or_hourly_is_in_play(self) -> None:
        # rev2 fuzz: keep-last 3 keeps the day's three; keep-daily 12 keeps one a day -> deletes two of them.
        now = jr.today([job("j", keep_last=3, keep_daily=4)], "")
        self.assertTrue(jr.stricter(now, {"keep-daily": 12}))
        self.assertFalse(jr.stricter(now, {"keep-last": 3, "keep-daily": 4}))

    def test_an_invalid_retention_is_stricter(self) -> None:
        now = jr.today([job("j", keep_daily=7)], "")
        self.assertTrue(jr.stricter(now, {"keep-daily": 0}))
        self.assertTrue(jr.stricter(now, {"keep-sometimes": 3}))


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
        self.assertEqual(jr.parse_pve({"keep-daily": "7", "keep-last": 3}), {"keep-last": 3, "keep-daily": 7})
        self.assertIsNone(jr.parse_pve({"keep-all": "1"}))
        self.assertIsNone(jr.parse_pve({"keep-all": True}))


_FORMATS = {
    "keep-hourly": "%Y/%m/%d/%H",
    "keep-daily": "%Y/%m/%d",
    "keep-weekly": "%G/%V",
    "keep-monthly": "%Y/%m",
    "keep-yearly": "%Y",
}


def pbs_compute_prune_info(times, keep, tz, protected=frozenset()):
    """A LITERAL transcription of PBS's `compute_prune_info` / `mark_selections` (pbs-datastore src/prune.rs,
    scratchpad dl/prune.rs): an independent code path for the randomized comparison with `job_retention.kept`."""
    order = sorted(set(times), reverse=True)  # BackupInfo::sort_list(&mut list, false): newest first
    mark = {}

    def mark_selections(keep_n, select_id):
        include_hash, already_included = set(), set()
        for info in order:
            if mark.get(info) == "keep":
                already_included.add(select_id(info))
        for info in order:
            if info in mark:
                continue
            if info in protected:
                mark[info] = "protected"
                continue
            sel_id = select_id(info)
            if sel_id in already_included:
                continue
            if sel_id not in include_hash:
                if len(include_hash) >= keep_n:
                    break
                include_hash.add(sel_id)
                mark[info] = "keep"
            else:
                mark[info] = "remove"

    if "keep-last" in keep:
        mark_selections(keep["keep-last"], lambda info: info.isoformat())
    for option, fmt in _FORMATS.items():
        if option in keep:
            mark_selections(keep[option], lambda info, fmt=fmt: info.astimezone(tz).strftime(fmt))
    return {info for info in order if info in protected or mark.get(info, "remove") == "keep"}


class PbsPruneSelection(unittest.TestCase):
    """`kept(times, keep, tz)`: PBS's own prune selection, against a literal transcription of the PBS source."""

    def days(self, n: int, start: datetime | None = None) -> list[datetime]:
        start = start or datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
        return [start - timedelta(days=i) for i in range(n)]

    def test_each_option_looks_only_past_what_the_earlier_ones_cover(self) -> None:
        times = self.days(10)
        self.assertEqual(len(jr.kept(times, {"keep-last": 3})), 3)
        found = jr.kept(times, {"keep-last": 3, "keep-daily": 2})
        self.assertEqual(sorted(found, reverse=True), times[:5])
        self.assertEqual(jr.kept(times, {}), set(times))  # no keep option: everything stays

    def test_a_week_spanning_two_months_is_not_picked_twice(self) -> None:
        # Tue 2026-12-01 and Mon 2026-11-30 share ISO week 49: keep-weekly takes 12-01 and marks 11-30 REMOVE,
        # so keep-monthly may not take 11-30 for November - it takes 11-15 (PBS's mark_selections).
        times = [datetime(2026, 12, 1, 12, tzinfo=UTC), datetime(2026, 11, 30, 12, tzinfo=UTC),
                 datetime(2026, 11, 15, 12, tzinfo=UTC)]  # fmt: skip
        keep = {"keep-weekly": 1, "keep-monthly": 1}
        expected = {times[0], times[2]}
        self.assertEqual(pbs_compute_prune_info(times, keep, UTC), expected)
        self.assertEqual(jr.kept(times, keep, UTC), expected)

    def test_protected_snapshots_are_kept_and_take_no_slot(self) -> None:
        times = self.days(5)
        found = jr.kept(times, {"keep-last": 2}, UTC, protected={times[0]})
        self.assertEqual(found, {times[0], times[1], times[2]})

    def test_several_snapshots_a_day_keep_the_latest_per_day(self) -> None:
        base = datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
        times = [base - timedelta(hours=h) for h in range(0, 72, 6)]
        found = jr.kept(times, {"keep-daily": 2})
        self.assertEqual(sorted(found, reverse=True), [base, base - timedelta(hours=24)])

    def test_weeks_are_iso_weeks_and_periods_use_the_given_timezone(self) -> None:
        from zoneinfo import ZoneInfo

        berlin = ZoneInfo("Europe/Berlin")
        sunday = datetime(2026, 11, 29, 23, 30, tzinfo=UTC)  # Monday 00:30 in Berlin: a new ISO week there
        times = [sunday, sunday - timedelta(hours=2)]
        self.assertEqual(len(jr.kept(times, {"keep-weekly": 2}, UTC)), 1)
        self.assertEqual(len(jr.kept(times, {"keep-weekly": 2}, berlin)), 2)

    def test_agrees_with_the_pbs_source_on_5000_random_sets(self) -> None:
        import random
        from zoneinfo import ZoneInfo

        rng = random.Random(9)
        tz = ZoneInfo("Europe/Berlin")
        options = list(KEEP_OPTIONS)
        for _round in range(5000):
            base = datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
            times = {base - timedelta(minutes=rng.randrange(0, 60 * 24 * 900)) for _ in range(rng.randrange(1, 40))}
            protected = {x for x in times if rng.random() < 0.05}
            keep = {k: rng.randrange(1, 6) for k in rng.sample(options, rng.randrange(1, 4))}
            self.assertEqual(jr.kept(times, keep, tz, protected=protected),
                             pbs_compute_prune_info(times, keep, tz, protected), keep)  # fmt: skip

    def test_the_fake_pbs_agrees_with_the_pbs_source(self) -> None:
        week = [datetime(2026, 12, 1, 12, tzinfo=UTC), datetime(2026, 11, 30, 12, tzinfo=UTC),
                datetime(2026, 11, 15, 12, tzinfo=UTC)]  # fmt: skip
        from fake_pbs import FakePbs as Fake

        marks = Fake._marks([{"backup-time": int(x.timestamp()), "protected": False} for x in week],
                            {"keep-weekly": 1, "keep-monthly": 1})  # fmt: skip
        self.assertEqual([marks[int(x.timestamp())] for x in week], [True, False, True])
        import random

        from fake_pbs import FakePbs

        rng = random.Random(3)
        for _round in range(500):
            base = datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
            times = sorted({base - timedelta(minutes=rng.randrange(0, 60 * 24 * 900)) for _ in range(rng.randrange(1, 40))},
                           reverse=True)  # fmt: skip
            keep = {k: rng.randrange(1, 6) for k in rng.sample(list(KEEP_OPTIONS), rng.randrange(1, 4))}
            group = [{"backup-time": int(x.timestamp()), "protected": False} for x in times]
            marks = FakePbs._marks(group, keep)
            self.assertEqual({x for x in times if marks[int(x.timestamp())]}, pbs_compute_prune_info(times, keep, UTC))


class Simulation(unittest.TestCase):
    """Task 9c: which rule decides - a chronological REPLAY on a regular history: PVE prunes after each backup,
    the PBS jobs and (on an ACTIVE datastore) Sentinel once a day; each prunes what the others left."""

    NOW = datetime(2026, 11, 29, 22, 0, tzinfo=UTC)

    def sim(self, pve, pbs=(), sentinel=None, cadence="daily", sentinel_active=True):
        return jr.simulate(pve, list(pbs), sentinel, self.NOW, cadence, UTC, sentinel_active=sentinel_active)

    def test_history_steps_by_local_calendar_day_and_week(self) -> None:
        from zoneinfo import ZoneInfo

        berlin = ZoneInfo("Europe/Berlin")
        daily = jr.history(self.NOW, "daily", berlin)
        self.assertGreaterEqual(len(daily), 11 * 365)
        self.assertEqual({x.astimezone(berlin).strftime("%H:%M") for x in daily}, {"23:00"})  # no DST drift
        weekly = jr.history(self.NOW, "weekly", berlin)
        self.assertGreaterEqual(len(weekly), 11 * 52)
        self.assertEqual({x.astimezone(berlin).weekday() for x in weekly}, {self.NOW.astimezone(berlin).weekday()})

    def test_pve_keep_last_3_against_a_pbs_job_of_30_days_and_6_months_decides(self) -> None:
        found = self.sim({"keep-last": 3}, [{"keep-daily": 30, "keep-monthly": 6}])
        self.assertEqual((found.pve.count, found.pbs.count, found.combined.count), (3, 36, 3))
        self.assertEqual(found.verdict, "decisive")

    def test_replay_values_of_the_review(self) -> None:
        found = self.sim({"keep-last": 3, "keep-daily": 14}, [], {"keep-daily": 14, "keep-monthly": 3})
        self.assertEqual(found.combined.count, 16)  # 14 days and two month ends, not 14
        self.assertEqual(self.sim({"keep-last": 3}, [{"keep-weekly": 4, "keep-monthly": 6}]).combined.count, 2)
        found = self.sim({"keep-last": 10}, [{"keep-daily": 7, "keep-monthly": 6}])
        self.assertEqual(found.combined.count, 9)
        self.assertEqual(found.verdict, "both")
        found = self.sim({"keep-weekly": 8}, [{"keep-last": 1, "keep-monthly": 2}], cadence="weekly")
        self.assertEqual(found.verdict, "laxer")

    def test_a_laxer_pve_has_no_effect(self) -> None:
        found = self.sim({"keep-daily": 60, "keep-monthly": 12}, [{"keep-daily": 30, "keep-monthly": 6}])
        self.assertEqual(found.verdict, "laxer")
        self.assertEqual(found.combined.count, found.pbs.count)

    def test_alone_and_rules_that_keep_everything(self) -> None:
        found = self.sim({"keep-last": 3}, [{}], {})  # a job without keep, Sentinel "do not prune"
        self.assertEqual((found.verdict, found.others_prune), ("decisive", False))
        self.assertIsNone(found.pbs)  # no PBS job prunes there

    def test_sentinel_in_dry_run_is_not_in_force_but_shown(self) -> None:
        found = self.sim({"keep-last": 3}, [], {"keep-last": 1}, sentinel_active=False)
        self.assertIsNone(found.sentinel)
        self.assertEqual(found.sentinel_dry.count, 1)
        self.assertEqual((found.combined.count, found.verdict, found.others_prune), (3, "decisive", False))

    def test_the_simulation_is_cached(self) -> None:
        jr.simulate.cache_clear() if hasattr(jr.simulate, "cache_clear") else None
        first = self.sim({"keep-last": 3}, [{"keep-daily": 30}])
        self.assertIs(self.sim({"keep-last": 3}, [{"keep-daily": 30}]), first)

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
