"""P0-D acceptance replay tests for kanban claim, redispatch reconcile, and manual settle gates.

Covers the four scenarios specified in Hermes-Fleet-运行复盘与恢复验收方案-20261127-修订2:
1. t_39cf6e2b replay: needs_input -> triage -> specified/promoted -> 2 scan cycles => 0 claims;
   after explicit release => 1 claim. Also verifies HERMES_KANBAN_CLAIM_NEEDS_INPUT_GATE=0 switch.
2. t_f0275336 positive case: parent completes -> child unlocks and claims naturally.
3. t_3c3acd46 scenario: latest closed run crashed/interrupted without reconcile => skipped & marked needs_reconcile;
   after reconciled event => dispatches normally.
4. t_32a2cedb scenario: completing a task with no owner_admitted event leaves manual_settle + operator marker;
   normal admitted worker completion does not.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


class TestKanbanP0DGates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "kanban.db"
        self.conn = kbc.connect(self.db_path)
        self.addCleanup(self.conn.close)

    def _dispatch_once(self, spawned: list[str]):
        def fake_spawn(task, workspace, board):
            spawned.append(task.id)
            return 99990 + len(spawned)

        with (
            mock.patch.object(kbd, "_profile_exists_fn", return_value=lambda name: True),
            mock.patch.object(kbd, "_workspace_env_block_reason", return_value=None),
            mock.patch.object(kbd._kbw, "resolve_workspace", return_value=Path(self.tmp.name)),
        ):
            return kbd.dispatch_once(
                self.conn,
                max_in_progress=5,
                spawn_fn=fake_spawn,
                board="default",
            )

    def test_t39cf6e2b_needs_input_triage_blocks_auto_claim_until_explicit_release(self):
        tid = kb.create_task(self.conn, title="L3 replay card", assignee="coding-assistant")
        # Simulate two block_task(needs_input) cycles hitting BLOCK_RECURRENCE_LIMIT -> triage
        c1 = kb.claim_task(self.conn, tid)
        self.assertIsNotNone(c1)
        kb.block_task(self.conn, tid, reason="need user decision #1", kind="needs_input")
        kb.unblock_task(self.conn, tid)
        c2 = kb.claim_task(self.conn, tid)
        self.assertIsNotNone(c2)
        kb.block_task(self.conn, tid, reason="need user decision #2", kind="needs_input")
        self.assertEqual(kb.get_task(self.conn, tid).status, "triage")

        # Automated specification + promotion moves triage -> todo -> ready (exact t_39cf6e2b sequence)
        ok = kb.specify_triage_task(
            self.conn, tid, decomposition_note="root needs declared decomposition inputs"
        )
        self.assertTrue(ok)
        self.assertEqual(kb.get_task(self.conn, tid).status, "ready")

        # Two scan cycles while waiting: 0 auto-claims
        spawned: list[str] = []
        r1 = self._dispatch_once(spawned)
        r2 = self._dispatch_once(spawned)
        self.assertEqual(spawned, [], f"Should not auto-claim during wait: r1={r1}, r2={r2}")
        self.assertEqual(kb.get_task(self.conn, tid).status, "triage")
        rej = self.conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        self.assertIsNotNone(rej)
        self.assertEqual(json.loads(rej["payload"])["reason"], "needs_input_triage_unreleased")

        # Explicit release event + ready -> claims and spawns ONCE
        with kb.write_txn(self.conn):
            kb._append_event(self.conn, tid, "triage_released", {"actor": "default"})
            self.conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
        r3 = self._dispatch_once(spawned)
        self.assertEqual(spawned, [tid], f"Expected 1 spawn after explicit release: {r3}")
        self.assertEqual(kb.get_task(self.conn, tid).status, "running")

    def test_claim_gate_switch_can_be_disabled_without_rollback(self):
        tid = kb.create_task(self.conn, title="Switch test card", assignee="coding-assistant")
        with kb.write_txn(self.conn):
            kb._append_event(
                self.conn, tid, "block_loop_detected",
                {"kind": "needs_input", "recurrences": 2, "limit": 2},
            )
            self.conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_CLAIM_NEEDS_INPUT_GATE": "0"}):
            claimed = kb.claim_task(self.conn, tid)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.status, "running")

    def test_tf0275336_parent_completion_unlocks_child_naturally(self):
        parent_id = kb.create_task(self.conn, title="Parent card", assignee="coding-assistant")
        child_id = kb.create_task(
            self.conn, title="Child card", assignee="coding-assistant", parents=[parent_id]
        )
        self.assertEqual(kb.get_task(self.conn, child_id).status, "todo")
        # Complete parent
        self.assertTrue(kb.complete_task(self.conn, parent_id, summary="parent done", operator="default"))
        self.assertEqual(kb.get_task(self.conn, child_id).status, "ready")
        spawned: list[str] = []
        self._dispatch_once(spawned)
        self.assertEqual(spawned, [child_id])

    def test_t3c3acd46_crashed_run_without_reconcile_is_skipped_and_marked(self):
        tid = kb.create_task(self.conn, title="Crashed card", assignee="coding-assistant")
        claimed = kb.claim_task(self.conn, tid)
        self.assertIsNotNone(claimed)
        run_id = claimed.current_run_id
        # Simulate crashed run returned to ready
        with kb.write_txn(self.conn):
            self.conn.execute(
                "UPDATE task_runs SET status = 'crashed', outcome = 'crashed', ended_at = started_at + 5 WHERE id = ?",
                (run_id,),
            )
            self.conn.execute(
                "UPDATE tasks SET status = 'ready', claim_lock = NULL, claim_expires = NULL, "
                "worker_pid = NULL, current_run_id = NULL WHERE id = ?",
                (tid,),
            )
            kb._append_event(self.conn, tid, "crashed", {"exit_code": 1}, run_id=run_id)

        spawned: list[str] = []
        r1 = self._dispatch_once(spawned)
        self.assertEqual(spawned, [])
        self.assertIn(tid, r1.needs_reconcile)
        evts = self.conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind = 'needs_reconcile'",
            (tid,),
        ).fetchall()
        self.assertEqual(len(evts), 1)

        # Second tick does not duplicate the needs_reconcile event
        r2 = self._dispatch_once(spawned)
        self.assertEqual(spawned, [])
        self.assertIn(tid, r2.needs_reconcile)
        evts2 = self.conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ? AND kind = 'needs_reconcile'",
            (tid,),
        ).fetchall()
        self.assertEqual(len(evts2), 1)

        # After reconciled event, dispatcher can start a new run
        with kb.write_txn(self.conn):
            kb._append_event(self.conn, tid, "reconciled", {"actor": "default"}, run_id=run_id)
        r3 = self._dispatch_once(spawned)
        self.assertEqual(spawned, [tid], f"Expected spawn after reconcile: {r3}")

    def test_t32a2cedb_manual_settle_marks_unadmitted_completion(self):
        # Unadmitted / synthesized completion (like t_32a2cedb run 1143)
        tid = kb.create_task(self.conn, title="Manual settle card", assignee="projects_assistant")
        ok = kb.complete_task(self.conn, tid, summary="settled manually", operator="default")
        self.assertTrue(ok)
        run = self.conn.execute(
            "SELECT metadata FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (tid,)
        ).fetchone()
        self.assertIsNotNone(run)
        meta = json.loads(run["metadata"])
        self.assertTrue(meta.get("manual_settle"))
        self.assertEqual(meta.get("manual_settle_operator"), "default")
        evt = self.conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'completed' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        ep = json.loads(evt["payload"])
        self.assertTrue(ep.get("manual_settle"))
        self.assertEqual(ep.get("manual_settle_operator"), "default")

        # Admitted worker completion must NOT set manual_settle
        tid2 = kb.create_task(self.conn, title="Normal admitted card", assignee="projects_assistant")
        c2 = kb.claim_task(self.conn, tid2)
        with kb.write_txn(self.conn):
            kb._append_event(
                self.conn, tid2, "owner_admitted",
                {"session_id": "local-abc"}, run_id=c2.current_run_id,
            )
        ok2 = kb.complete_task(
            self.conn, tid2, summary="normal worker done", expected_run_id=c2.current_run_id
        )
        self.assertTrue(ok2)
        evt2 = self.conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'completed' ORDER BY id DESC LIMIT 1",
            (tid2,),
        ).fetchone()
        ep2 = json.loads(evt2["payload"])
        self.assertNotIn("manual_settle", ep2)

    def test_unblock_after_crashed_run_is_claimed_on_next_tick(self):
        """Batch 0.4: crash -> breaker blocks -> operator unblocks => the very next tick claims.

        The crash left the latest closed run ``crashed`` with no ``reconciled`` event; an
        unblock used to revive the card to ``ready`` but leave the P0-D gate holding it in
        ``needs_reconcile`` forever (t_bac070f8 / t_4d42d15e: manual claim + reclaim)."""
        tid = kb.create_task(self.conn, title="crashed then unblocked", assignee="coding-assistant")
        self.assertIsNotNone(kb.claim_task(self.conn, tid))
        # detect_crashed_workers: close the run as crashed, park the card back (claim cleared),
        # then count the failure until the breaker blocks it.
        with kb.write_txn(self.conn):
            run_id = kb._end_run(self.conn, tid, outcome="crashed", status="crashed", error="boom")
            kb._append_event(self.conn, tid, "crashed", {"error": "boom"}, run_id=run_id)
            self.conn.execute(
                "UPDATE tasks SET status = 'ready', claim_lock = NULL, claim_expires = NULL, "
                "worker_pid = NULL WHERE id = ?", (tid,))
        self.assertTrue(kbd._record_task_failure(
            self.conn, tid, error="boom", outcome="crashed",
            force_trip=True, release_claim=False, end_run=False))
        self.assertEqual(kb.get_task(self.conn, tid).status, "blocked")

        self.assertTrue(kb.unblock_task(self.conn, tid))
        self.assertIsNotNone(kb.get_task(self.conn, tid))
        self.assertEqual(kb.get_task(self.conn, tid).status, "ready")
        spawned: list[str] = []
        r = self._dispatch_once(spawned)
        self.assertEqual(spawned, [tid], f"unblocked card must be claimed by the next tick: {r}")
        self.assertEqual(r.respawn_guarded, [])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0], "running")


if __name__ == "__main__":
    unittest.main(verbosity=2)
