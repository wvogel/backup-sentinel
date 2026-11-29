"""What today's prune jobs keep per namespace, whether Sentinel would keep less, and "do not prune" in the
retention chain (pure: no database)."""

import unittest

from app.services.conductor import job_retention as jr
from app.services.conductor import observer
from app.services.conductor import settings as chain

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
