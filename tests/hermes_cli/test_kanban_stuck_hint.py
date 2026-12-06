"""The "dispatcher stuck" warning must not blame profile health for a P0-D reconcile-gate hold.

``describe_suppression`` names why a tick held ready work back. When the only reason is
``needs_reconcile`` (crashed runs the gate keeps un-dispatched until a human reconciles
them), a ready-but-unspawned queue is the design working, and "Check profile health (venv,
PATH, credentials)" is a false alarm (production: 20 such lines in two days). Any other mix
keeps listing every reason with the generic advice.
"""

from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_ops as ops

import gateway.kanban_watchers as gateway_watchers


def test_lone_reconcile_gate_hold_names_the_release_commands():
    line = ops._stuck_warning_line(7, "needs_reconcile=5", now=1_700_000_000)

    assert "WARN dispatcher stuck: ready queue non-empty for 7 consecutive ticks" in line
    assert "Last tick held back: needs_reconcile=5." in line
    assert "5 crashed run(s) are held by the P0-D reconcile gate" in line
    assert "`hermes kanban claim` / `hermes kanban reclaim`" in line
    assert "not a profile health problem" in line
    assert "venv" not in line and "credentials" not in line


def test_mixed_holds_list_every_reason_and_keep_the_generic_advice():
    line = ops._stuck_warning_line(7, "needs_reconcile=2, rate_limited=1, skipped_locked=1", now=1_700_000_000)

    assert "Last tick held back: needs_reconcile=2, rate_limited=1, skipped_locked=1." in line
    assert "Check profile health (venv, PATH, credentials)" in line
    assert "not a profile health problem" not in line


def test_unknown_hold_keeps_the_generic_advice():
    line = ops._stuck_warning_line(7, "", now=1_700_000_000)
    assert "Last tick held back" not in line
    assert "Check profile health (venv, PATH, credentials)" in line


def test_hint_follows_describe_suppression_from_real_results():
    res = kbd.DispatchResult(respawn_guarded=[("t_a", "needs_reconcile"), ("t_b", "needs_reconcile")])
    held = kbd.describe_suppression([res])
    assert held == "needs_reconcile=2"
    assert kbd.needs_reconcile_only_hint(held).startswith("2 crashed run(s) are held by the P0-D reconcile gate")
    assert kbd.needs_reconcile_only_hint("needs_reconcile=1, recent_success=3") is None
    assert kbd.needs_reconcile_only_hint("") is None


# The in-gateway watcher (``_kanban_dispatcher_watcher``) does not go through
# ``kanban_ops._stuck_warning_line`` — it builds its own warning — so ④'s fix missed it and
# production kept logging "Check profile health" for a lone gate hold (owner verify4). The
# advice is a module-level helper so this path can be asserted without driving the loop.
GENERIC_GATEWAY_ADVICE = (
    "Check profile health (venv, PATH, credentials) and `hermes kanban list --status ready`."
)


def test_gateway_watcher_lone_reconcile_gate_hold_names_the_release_commands():
    advice = gateway_watchers._stuck_advice("needs_reconcile=17")

    assert "17 crashed run(s) are held by the P0-D reconcile gate" in advice
    assert "`hermes kanban claim` / `hermes kanban reclaim`" in advice
    assert "not a profile health problem" in advice
    assert "Check profile health" not in advice
    assert "venv" not in advice and "credentials" not in advice


def test_gateway_watcher_mixed_or_unknown_hold_keeps_the_generic_advice():
    assert gateway_watchers._stuck_advice("needs_reconcile=2, rate_limited=1, skipped_locked=1") == GENERIC_GATEWAY_ADVICE
    assert gateway_watchers._stuck_advice("") == GENERIC_GATEWAY_ADVICE
