"""A worker that stops ITSELF on an agent loop guard is ``blocked/needs_input``, not ``crashed``.

rc=0 without a board call is otherwise a protocol violation: ``crashed`` run, violation
streak, and on trip ``gave_up`` (a diagnostic, muted event) for what is really a decision
the model could not make. When the worker's last output carries a loop-guard sentence, the
sweep books it like ``kanban_block(kind="needs_input")``: status ``blocked``, run outcome
``blocked``, a ``blocked`` event with ``kind=needs_input`` (the P0-D claim gate reads it),
no ``consecutive_failures``, no ``gave_up``. Everything else is unchanged.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_owner_recovery
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER

SIGNATURES = [
    "Tool loop hard stop: identical tool call repeated 12 times",
    "identical_call_streak_halt after 8 identical calls",
    "I stopped retrying because the file does not exist",
    "The API keeps returning 404; stopped retrying after 5 attempts",
]


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    kbd._recent_worker_exits.clear()
    kb.init_db()
    return home


def _dead_worker_with_log(conn, tid: str, pid: int, rc: int, last_output: str) -> None:
    """Claim ``tid`` for a worker that already exited ``rc`` and wrote its log — never reaped here."""
    host = kb._claimer_id().split(":", 1)[0]
    kb.claim_task(conn, tid, claimer=f"{host}:w{pid}")
    conn.execute(
        "UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
        (pid, int(time.time()) - 120, tid),
    )
    conn.commit()
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"{last_output}\n\nResume this session with:\n  hermes --resume x\n\n{KANBAN_WORKER_EXIT_TRAILER}{rc}\n")


def _latest_event(conn, tid):
    return conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)
    ).fetchone()


def _latest_run(conn, tid):
    return conn.execute(
        "SELECT outcome, status, summary, error FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)
    ).fetchone()


@pytest.mark.parametrize("signature", SIGNATURES)
def test_strategic_stop_is_booked_needs_input_not_crashed(kanban_home, signature):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _dead_worker_with_log(conn, tid, 70001, 0, last_output=signature)

        assert kbd.detect_crashed_workers(conn) == [], "a strategic stop is not a crash"

        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.block_kind == "needs_input"
        assert task.consecutive_failures == 0, "must not consume the failure budget"

        ev = _latest_event(conn, tid)
        assert ev["kind"] == "blocked"
        payload = kb._json_dict(ev["payload"])
        assert payload["kind"] == "needs_input"
        assert payload["strategic_stop"] is True
        assert payload["exit_code"] == 0
        assert signature[:30] in payload["reason"], "the board carries the worker's own sentence"
        assert len(payload["reason"]) <= 200

        run = _latest_run(conn, tid)
        assert (run["outcome"], run["status"]) == ("blocked", "blocked")
        assert run["error"] is None, "a decision is not an error"
        assert run["summary"] == payload["reason"]
        assert kb._json_dict(conn.execute(
            "SELECT metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)
        ).fetchone()["metadata"]).get("protocol_violation") is None, (
            "must not feed the protocol-violation streak either"
        )
        assert conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,)
        ).fetchone()[0] == 0, "no breaker trip for a human decision"
        # Only a human releases it: nothing promotes or claims the card automatically.
        kb.recompute_ready(conn, failure_limit=10)
        assert kb.get_task(conn, tid).status == "blocked"
        assert kb.claim_task(conn, tid) is None


def test_clean_exit_without_signature_stays_a_protocol_violation(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _dead_worker_with_log(conn, tid, 70002, 0, last_output="the model said something")

        kbd.detect_crashed_workers(conn)

        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert _latest_event(conn, tid)["kind"] == "protocol_violation"
        assert _latest_run(conn, tid)["outcome"] == "crashed"


def test_nonzero_exit_with_signature_stays_crashed(kanban_home):
    """The signature only reclassifies rc=0; a worker that died is a crash whatever it printed."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _dead_worker_with_log(conn, tid, 70003, 1, last_output="Tool loop hard stop: then it crashed")

        assert kbd.detect_crashed_workers(conn) == [tid]

        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 1
        assert _latest_event(conn, tid)["kind"] == "crashed"
        assert _latest_run(conn, tid)["outcome"] == "crashed"


def test_repeated_strategic_stop_routes_to_triage_like_any_block(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        for i in range(kb.BLOCK_RECURRENCE_LIMIT):
            _dead_worker_with_log(conn, tid, 71000 + i, 0, last_output="Tool loop hard stop")
            kbd.detect_crashed_workers(conn)
            if i < kb.BLOCK_RECURRENCE_LIMIT - 1:
                assert kb.get_task(conn, tid).status == "blocked"
                kb.unblock_task(conn, tid)
                assert kb.get_task(conn, tid).status == "ready"
        task = kb.get_task(conn, tid)
        assert task.status == "triage"
        assert _latest_event(conn, tid)["kind"] == "block_loop_detected"
        assert task.consecutive_failures == 0


def test_strategic_stop_reason_is_a_bounded_excerpt():
    assert kbd._strategic_stop_reason("all good, nothing to see") is None
    short = kbd._strategic_stop_reason("Tool loop hard stop: too many identical calls")
    assert short == "Tool loop hard stop: too many identical calls"
    lead = "x" * 300
    long = kbd._strategic_stop_reason(lead + " Tool loop hard stop " + "y" * 300)
    assert long.startswith("…")
    assert "Tool loop hard stop" in long
    assert len(long) <= 200


def test_worker_lost_evidence_outranks_a_strategic_stop(kanban_home):
    """The owner's ``worker_lost`` record says the turn never finished: that is still a crash."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        host = kb._claimer_id().split(":", 1)[0]
        kb.claim_task(conn, tid, claimer=f"{host}:w1")
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "worker_lost", {"reason": "adopt handshake never completed"},
                             run_id=kb._current_run_id(conn, tid))
        dead = kbd._DeadWorker(
            "clean_exit", 0, "x", "blocked",
            {"pid": 1, "kind": "needs_input", "reason": "r", "strategic_stop": True},
            protocol_violation=True, needs_input=True,
        )

        kanban_owner_recovery.apply_attempt_note(conn, tid, 1, dead)

        assert dead.needs_input is False
        assert dead.event_kind == "crashed"
        assert dead.run_outcome == "crashed"
        assert "kind" not in dead.event_payload and "strategic_stop" not in dead.event_payload
        assert dead.event_payload["exit_kind"] == "clean_exit"
