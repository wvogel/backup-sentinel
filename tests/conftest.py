"""What lives in memory must not reach the next test: the restore queue's wait reasons and the banner's error
states are keyed by run id / name, and every test's database starts its ids at 1 again."""

import pytest


@pytest.fixture(autouse=True)
def _forget_in_memory_states():
    yield
    from app.services import error_state, restore_orchestrator

    restore_orchestrator.reset_waits()
    error_state.reset()


@pytest.fixture(autouse=True)
def _pbs_release_without_network():
    """No test asks a PBS for its version: every PBS is a current one (takes `read-threads`) unless a test
    replaces the read itself."""
    from unittest import mock

    from app.services.conductor import pbs_release

    pbs_release.clear()
    with mock.patch.object(pbs_release, "_get", return_value={"version": "4.2.0"}):
        yield
    pbs_release.clear()
