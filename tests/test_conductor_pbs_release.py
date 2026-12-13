"""The PBS release Backup Sentinel reads once and keeps: whether a verify may carry `read-threads` (PBS 4.1)."""

from unittest import mock

from app.services.conductor import pbs_release
from app.services.pbs import APIError

CONN = {"id": 1, "name": "pbs-a", "api_url": "https://pbs-a.example.de:8007"}
OTHER = {"id": 2, "name": "pbs-a-2", "api_url": "https://pbs-a.example.de:8007"}


def setup_function() -> None:
    pbs_release.clear()


def teardown_function() -> None:
    pbs_release.clear()


def answers(*replies):
    replies = list(replies)

    def get(conn, path):
        assert path == "/version"
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    return mock.patch.object(pbs_release, "_get", side_effect=get)


def test_the_release_is_read_once_and_kept():
    with answers({"version": "4.2.11", "release": "4.2"}) as get:
        assert pbs_release.release("pbs-a.example.de", [CONN]) == (4, 2)
        assert pbs_release.release("pbs-a.example.de", [CONN]) == (4, 2)
    assert get.call_count == 1


def test_read_threads_from_4_1_on():
    for version, want in (("4.1.0", True), ("4.2.11", True), ("5.0.1", True), ("4.0.9", False), ("3.4.2", False)):
        pbs_release.clear()
        with answers({"version": version}):
            assert pbs_release.takes_read_threads("pbs-a.example.de", [CONN]) is want, version


def test_an_unreadable_version_is_unknown_and_asked_again_only_after_a_while():
    clock = [1000.0]
    with (
        mock.patch.object(pbs_release, "_now", lambda: clock[0]),
        answers(APIError("down"), {"version": "4.2.1"}) as get,
    ):
        assert pbs_release.release("pbs-a.example.de", [CONN]) is None
        assert pbs_release.takes_read_threads("pbs-a.example.de", [CONN]) is False  # not asked again yet
        assert get.call_count == 1
        clock[0] += pbs_release.RETRY_S + 1
        assert pbs_release.release("pbs-a.example.de", [CONN]) == (4, 2)


def test_the_next_registration_answers_when_the_first_does_not():
    with answers(APIError("no rights"), {"version": "4.1.2"}):
        assert pbs_release.release("pbs-a.example.de", [CONN, OTHER]) == (4, 1)


def test_a_kept_release_is_read_again_after_its_time():
    clock = [1000.0]
    with mock.patch.object(pbs_release, "_now", lambda: clock[0]), answers({"version": "4.0.3"}, {"version": "4.1.1"}):
        assert pbs_release.takes_read_threads("pbs-a.example.de", [CONN]) is False
        clock[0] += pbs_release.KEEP_S + 1
        assert pbs_release.takes_read_threads("pbs-a.example.de", [CONN]) is True  # the PBS was updated


def test_no_registration_is_unknown():
    assert pbs_release.release("pbs-a.example.de", []) is None
