"""The restore queue pass: guests that became due while a restore ran are queued when the drain ends, not an
hour later (seen live: a cadence shortened on several guests one after the other - only the first one ran)."""

from unittest import mock

from app.services import restore_orchestrator as ro


def _run(enqueued: list[int], paused: bool = False) -> list[str]:
    calls: list[str] = []
    counts = iter(enqueued)

    def enqueue(_server, _config):
        calls.append("enqueue")
        return next(counts)

    with (
        mock.patch.object(ro.restore_config, "load", return_value={"x": 1}),
        mock.patch.object(ro.restore_config, "queue_paused", return_value=paused),
        mock.patch.object(ro, "ensure_host_key_pinned", side_effect=lambda c: c),
        mock.patch.object(ro, "build_server", return_value=object()),
        mock.patch.object(ro, "recover_stuck_runs", return_value=0),
        mock.patch.object(ro, "enqueue_due", side_effect=enqueue),
        mock.patch.object(ro, "drain", side_effect=lambda *_a: calls.append("drain")),
        mock.patch.object(ro.error_state, "report"),
        mock.patch.object(ro.error_state, "resolve"),
    ):
        ro.run_restore_queue()
    return calls


def test_guests_that_became_due_during_the_drain_are_queued_and_drained_after_it() -> None:
    assert _run([1, 12]) == ["enqueue", "drain", "enqueue", "drain"]


def test_nothing_new_after_the_drain_ends_the_pass_and_it_never_spins() -> None:
    assert _run([1, 0]) == ["enqueue", "drain", "enqueue"]
    assert _run([1, 5, 5, 5]) == ["enqueue", "drain", "enqueue", "drain"]  # once more only


def test_a_paused_queue_takes_nothing_new_after_the_drain() -> None:
    assert _run([1, 12], paused=True) == ["enqueue", "drain"]
