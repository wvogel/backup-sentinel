"""Form values of the conductor settings (app.services.conductor.validate)."""

import pytest

from app.services.conductor import validate
from app.services.conductor.validate import Invalid


def test_times_are_normalised_and_checked():
    assert validate.hhmm("7:05") == "07:05"
    assert validate.hhmm("23:59") == "23:59"
    for bad in ("24:00", "7", "07:5", "", "ab:cd"):
        with pytest.raises(Invalid):
            validate.hhmm(bad)


def test_numbers_are_bounded():
    assert validate.number("90", 1, 90, "x") == 90
    for bad in ("0", "91", "1.5", "x", ""):
        with pytest.raises(Invalid):
            validate.number(bad, 1, 90, "x")


def test_retention_drops_zero_and_empty_and_may_be_empty():
    assert validate.retention({"keep-daily": "30", "keep-weekly": "0", "keep-monthly": ""}) == {"keep-daily": 30}
    assert validate.retention({"keep-daily": "0"}) is None
    assert validate.retention({}) is None
    for bad in ({"keep-daily": "1000"}, {"keep-daily": "-1"}, {"keep-foo": "1"}):
        with pytest.raises(Invalid):
            validate.retention(bad)


def test_windows_need_one_row_and_valid_parts():
    rows = [("4", "18:00", "0", "07:00"), ("", "", "", "")]
    assert validate.windows(rows) == [{"from": [4, "18:00"], "to": [0, "07:00"]}]
    for bad in ([], [("", "", "", "")], [("7", "18:00", "0", "07:00")], [("4", "18:00", "0", "")]):
        with pytest.raises(Invalid):
            validate.windows(bad)


def test_rate_namespace_and_cycle():
    assert validate.rate_in("") == "" and validate.rate_in("50MiB") == "50MiB" and validate.rate_in("1.5G") == "1.5G"
    with pytest.raises(Invalid):
        validate.rate_in("fast")
    assert validate.namespace("/a//b/") == "a/b" and validate.namespace("") == ""
    with pytest.raises(Invalid):
        validate.namespace("a/../b")
    assert validate.cycle_start("", "") is None and validate.cycle_start("4", "18:00") == [4, "18:00"]
    with pytest.raises(Invalid):
        validate.cycle_start("4", "")


def test_relative_path_only():
    assert validate.relative_path("/clusters/a?x=1#run") == "/clusters/a?x=1#run"
    for tab in ("overview", "run-settings", "run-readiness", "run-jobs"):
        assert validate.relative_path(f"/clusters/a#{tab}") == f"/clusters/a#{tab}"
    for box in ("cluster-active", "dryrun", "readiness", "pve-prune", "gone-guests"):  # tabs.js opens their tab
        assert validate.relative_path(f"/clusters/a#{box}") == f"/clusters/a#{box}"
    assert validate.relative_path("/settings#pve-prune") == "/settings"
    assert validate.relative_path("/clusters/a?x=1#restore") == "/clusters/a?x=1"  # no such tab any more
    assert validate.relative_path("/clusters/a?x=1#y") == "/clusters/a?x=1"
    for tab in ("cluster", "restore", "conductor", "benachrichtigungen", "appearance", "audit"):
        assert validate.relative_path(f"/settings#{tab}") == f"/settings#{tab}"
    assert validate.relative_path("/settings#run") == "/settings"  # a cluster tab is no settings tab
    assert validate.relative_path("/settings#x") == "/settings"
    assert validate.relative_path("/clusters/a#conductor") == "/clusters/a"  # a settings tab only there
    for bad in ("https://evil.example", "//evil.example", "evil", "/\\evil", "/a\nb", "/javascript:x"):
        assert validate.relative_path(bad) == "/"


def test_only_ascii_digits_count():
    for call in (
        lambda: validate.number("١٤", 1, 90, "x"),
        lambda: validate.hhmm("١٩:٣٠"),
        lambda: validate.rate_in("٥٠MiB"),
    ):
        with pytest.raises(Invalid):
            call()
