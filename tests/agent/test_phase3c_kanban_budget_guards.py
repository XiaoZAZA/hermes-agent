"""Tests for Phase 3C kanban budget guards, cross-run lease check, and conditional orient guidance."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.prompt_builder import KANBAN_GUIDANCE
from agent.turn_finalizer import _record_kanban_budget_exhausted
from agent.turn_iteration_prep import _maybe_inject_iteration_budget_warning
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HERMES_HOME with an initialized kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_budget_exhausted_does_not_clobber_newer_run(kanban_home: Path, monkeypatch):
    """V2-1: Stale Run 1 exhausting budget after releasing claim must not kill Run 2."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="Cross-run lease test", body="body", assignee="coding-assistant")
        t1 = kb.claim_task(conn, tid, claimer="lock-run1")
        assert t1 is not None
        run1 = t1.current_run_id
        lock1 = t1.claim_lock
        assert run1 is not None and lock1

        # Run 1 calls kanban_block (releasing its claim), then user unblocks and Run 2 claims it.
        assert kb.block_task(conn, tid, reason="transient handoff", expected_run_id=run1)
        assert kb.unblock_task(conn, tid)
        t2 = kb.claim_task(conn, tid, claimer="lock-run2")
        assert t2 is not None
        run2 = t2.current_run_id
        lock2 = t2.claim_lock
        assert run2 is not None and run2 != run1 and lock2

    # Stale Run 1 hits 120/120 and invokes _record_kanban_budget_exhausted with Run 1 env vars.
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run1))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", lock1)

    _record_kanban_budget_exhausted(tid, 120, 120, logging.getLogger("test"))

    with kbc.connect() as check:
        row = check.execute(
            "SELECT status, current_run_id, claim_lock, consecutive_failures FROM tasks WHERE id = ?",
            (tid,),
        ).fetchone()
        assert row["status"] == "running"
        assert row["current_run_id"] == run2
        assert row["claim_lock"] == lock2
        assert row["consecutive_failures"] == 0

        r2_row = check.execute("SELECT status, ended_at FROM task_runs WHERE id = ?", (run2,)).fetchone()
        assert r2_row["status"] == "running"
        assert r2_row["ended_at"] is None

        bad_events = check.execute(
            "SELECT kind FROM task_events WHERE task_id = ? AND run_id = ? AND kind IN ('timed_out', 'gave_up')",
            (tid, run2),
        ).fetchall()
        assert bad_events == []

        # Positive path: active Run 2 itself hitting budget DOES record timed_out cleanly.
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run2))
        monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", lock2)
        _record_kanban_budget_exhausted(tid, 120, 120, logging.getLogger("test"))

        after = check.execute(
            "SELECT status, claim_lock, consecutive_failures FROM tasks WHERE id = ?",
            (tid,),
        ).fetchone()
        assert after["status"] != "running"
        assert after["claim_lock"] is None
        assert after["consecutive_failures"] == 1
        r2_after = check.execute("SELECT status, ended_at FROM task_runs WHERE id = ?", (run2,)).fetchone()
        assert r2_after["status"] == "timed_out"
        assert r2_after["ended_at"] is not None


def test_budget_exhausted_noop_when_task_already_blocked(kanban_home: Path, monkeypatch):
    """Stale worker finishing after kanban_block must not mutate blocked state or failure count."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="Blocked noop test", body="body", assignee="coding-assistant")
        t1 = kb.claim_task(conn, tid, claimer="lock-1")
        assert t1 is not None
        run1 = t1.current_run_id
        lock1 = t1.claim_lock
        assert kb.block_task(conn, tid, reason="needs decision", expected_run_id=run1)

    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run1))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", lock1)

    _record_kanban_budget_exhausted(tid, 120, 120, logging.getLogger("test"))

    with kbc.connect() as check:
        row = check.execute("SELECT status, consecutive_failures FROM tasks WHERE id = ?", (tid,)).fetchone()
        assert row["status"] == "blocked"
        assert row["consecutive_failures"] == 0


def test_kanban_worker_budget_warning_at_80_percent_without_and_continue(monkeypatch):
    """V2-2: Default ratio for kanban_worker is 0.8 (96/120) and omits 'and continue'."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test_budget")

    def _make_agent(used: int):
        return SimpleNamespace(
            _interrupt_requested=False,
            budget_warning_ratio=None,
            valid_tool_names=("read_file", "kanban_complete", "kanban_block"),
            iteration_budget=SimpleNamespace(used=used, max_total=120),
            _iteration_budget_warning_injected=False,
        )

    msgs_95 = [{"role": "tool", "tool_call_id": "1", "content": "ok"}]
    assert _maybe_inject_iteration_budget_warning(_make_agent(95), msgs_95) is False
    assert msgs_95[-1]["content"] == "ok"

    msgs_96 = [{"role": "tool", "tool_call_id": "2", "content": "ok"}]
    agent_96 = _make_agent(96)
    assert _maybe_inject_iteration_budget_warning(agent_96, msgs_96) is True
    assert agent_96._iteration_budget_warning_injected is True
    content = msgs_96[-1]["content"]
    assert "96 of 120" in content
    assert "and continue" not in content
    assert "Stop starting new sub-items" in content
    assert "stop calling further tools" in content


def test_prompt_builder_conditional_initial_kanban_show_guidance():
    """V2-3 (B3.2): KANBAN_GUIDANCE guides workers to skip redundant initial kanban_show()."""
    assert "without calling `kanban_show()` again" in KANBAN_GUIDANCE
    assert "worker_context" in KANBAN_GUIDANCE
    assert "kanban_show(task_id=...)" in KANBAN_GUIDANCE


def test_budget_exhausted_omits_lease_kwargs_when_env_unset(monkeypatch):
    """Backward compatibility: without run/claim env vars, _record_task_failure kwargs match legacy callers."""
    from unittest.mock import ANY, MagicMock

    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_CLAIM_LOCK", raising=False)
    conn = SimpleNamespace(close=lambda: None)
    record = MagicMock(name="record_task_failure")
    monkeypatch.setattr("hermes_cli.kanban_db_connect.connect", lambda: conn)
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch._record_task_failure", record)

    _record_kanban_budget_exhausted("task-123", 60, 60, logging.getLogger("test"))

    record.assert_called_once_with(
        conn,
        "task-123",
        error=ANY,
        outcome="timed_out",
        release_claim=True,
        end_run=True,
        event_payload_extra={"budget_used": 60, "budget_max": 60},
    )
