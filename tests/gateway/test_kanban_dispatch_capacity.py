"""Slot wait evidence follows the embedded dispatcher and actual board path."""

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kbd
from hermes_cli import kanban_dispatch_capacity as capacity
from gateway.kanban_watchers_dispatcher import _KanbanDispatcher, _resolve_dispatcher_settings


def test_native_tick_publishes_and_clears_slot_wait(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setattr(kbd, "_system_memory_sample", dict)
    kb.init_db()
    def run_dry_tick(conn, **kwargs):
        return native_dispatch(conn, dry_run=True, **kwargs)
    native_dispatch = kbd.dispatch_once
    monkeypatch.setattr(kbd, "dispatch_once", run_dry_tick)
    with kbc.connect_closing(board="default") as conn:
        first = kb.create_task(conn, title="First", assignee="default", priority=1)
        second = kb.create_task(conn, title="Second", assignee="default")
    dispatcher = _KanbanDispatcher(kb, _resolve_dispatcher_settings({"max_in_progress_per_profile": 1}, kb))
    result = dispatcher.tick_once_for_board("default")
    assert result.skipped_per_profile_capped == [(second, "default", 1)]
    path = kb.kanban_db_path("default")
    assert capacity.read_profile_capacity(path) == (1, {second: "default"})
    assert capacity.read_profile_capacity(tmp_path / "other.db") == (0, {})
    with kbc.connect_closing(board="default") as conn:
        assert kb.complete_task(conn, first, summary="Done", fire_lifecycle_hook=False)
    dispatcher.tick_once_for_board("default")
    assert capacity.read_profile_capacity(path) == (0, {})


def test_snapshot_falls_back_when_stale_or_unreadable(tmp_path, monkeypatch):
    now = 12345
    monkeypatch.setattr(capacity.time, "time", lambda: now)
    board = tmp_path / "kanban.db"
    capacity.record_profile_capacity(board, cap=1, deferred=[("t1", "default", 1)], interval=10)
    assert capacity.read_profile_capacity(board) == (1, {"t1": "default"})
    now += 20
    assert capacity.read_profile_capacity(board) == (0, {})
    (tmp_path / "kanban.db.profile-capacity.json").write_text("{")
    assert capacity.read_profile_capacity(board) == (0, {})
