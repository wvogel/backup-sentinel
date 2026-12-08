"""What lives in memory must not reach the next test: the restore queue's wait reasons and the banner's error
states are keyed by run id / name, and every test's database starts its ids at 1 again."""

import pytest


@pytest.fixture(autouse=True)
def _forget_in_memory_states():
    yield
    from app.services import error_state, restore_orchestrator

    restore_orchestrator.reset_waits()
    error_state.reset()
