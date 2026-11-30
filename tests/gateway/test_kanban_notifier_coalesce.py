"""One wake per recipient per tick (``kanban.notifier.coalesce_wakes_per_recipient``).

``auto_subscribe_on_create`` adds a ``notify+wake`` subscription per card, and the notifier
claimed and delivered per subscription, so four cards crashing in the same tick woke the
creator four times (2026-11-30 14:40, production). Pings stay per subscription; only the
wake leg is merged. ``wake_diagnostic`` is True only when every event in the group is
diagnostic, so a ``blocked needs_input`` among the crashes turns the wake into a result the
recipient must see instead of a muted diagnostic.
"""

import asyncio

import gateway.kanban_watchers_notifier as notifier_mod
from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

CHAT = "chat-1"


class RecordingAdapter:
    """Push-capable adapter (no supports_async_delivery attr => push)."""

    def __init__(self):
        self.sent = []
        self.handled = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text, "metadata": metadata or {}})

    async def handle_message(self, event):
        self.handled.append(event)
        event._gateway_accepted = True


class FailingWakeAdapter(RecordingAdapter):
    """Push adapter whose wake injection (handle_message) always fails."""

    async def handle_message(self, event):
        self.handled.append(event)
        raise RuntimeError("simulated wake failure")


async def _run_one_notifier_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _make_runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    return runner


def _make_task(chat_id, events, *, delivery_mode="wake"):
    """One card with one subscription to ``chat_id`` and the given terminal events."""
    conn = kbc.connect()
    try:
        tid = kb.create_task(
            conn, title=f"coalesce task for {chat_id}", assignee="worker",
            session_id=f"agent:main:telegram:dm:{chat_id}",
        )
        kbn.add_notify_sub(
            conn, task_id=tid, platform="telegram", chat_id=chat_id, chat_type="dm",
            delivery_mode=delivery_mode,
        )
        with kb.write_txn(conn):
            for kind, payload in events:
                kb._append_event(conn, tid, kind, payload)
        return tid
    finally:
        conn.close()


def _unseen_terminal_events(tid, chat_id=CHAT):
    conn = kbc.connect()
    try:
        _, events = kbn.unseen_events_for_sub(
            conn, task_id=tid, platform="telegram", chat_id=chat_id,
            kinds=["completed", "blocked", "gave_up", "crashed", "timed_out"],
        )
        return events
    finally:
        conn.close()


def _subs(tid):
    conn = kbc.connect()
    try:
        return kbn.list_notify_subs(conn, tid)
    finally:
        conn.close()


def _category(event):
    return event.metadata.get("notification_category")


def test_same_recipient_four_crashes_wake_once(tmp_path, monkeypatch):
    """(a) Four subscriptions, one crashed event each, same chat => one diagnostic wake listing all four."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-4.db"))
    kb.init_db()
    tids = [_make_task(CHAT, [("crashed", {"exit_code": 1})]) for _ in range(4)]

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.handled) == 1, "one wake per recipient per tick, not one per subscription"
    text = adapter.handled[0].text
    for tid in tids:
        assert tid in text, "the merged wake must list every task"
    assert _category(adapter.handled[0]) == "diagnostic", "all four events are diagnostic"
    assert text.count("This is an automatic task-status notification") == 1, "one guidance footer"
    for tid in tids:
        assert _unseen_terminal_events(tid) == [], "every member's cursor advances after the shared wake"
    assert runner._kanban_sub_fail_counts == {}


def test_needs_input_among_crashes_makes_the_wake_a_result(tmp_path, monkeypatch):
    """(b) Three crashes + one ``blocked needs_input`` => still one wake, but not diagnostic."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-needs-input.db"))
    kb.init_db()
    crashed = [_make_task(CHAT, [("crashed", {"exit_code": 1})]) for _ in range(3)]
    blocked = _make_task(CHAT, [("blocked", {"kind": "needs_input", "reason": "need a human decision"})])

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.handled) == 1
    assert _category(adapter.handled[0]) == "result", (
        "a needs_input decision must not be muted as a diagnostic"
    )
    text = adapter.handled[0].text
    assert "need a human decision" not in text  # the ping carries the reason; the wake lists the task
    for tid in crashed + [blocked]:
        assert tid in text
        assert _unseen_terminal_events(tid) == []


def test_different_recipients_wake_separately(tmp_path, monkeypatch):
    """(c) Subscriptions to different chats are different recipients: one wake each."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-2-chats.db"))
    kb.init_db()
    a1, a2 = (_make_task("chat-a", [("crashed", {"exit_code": 1})]) for _ in range(2))
    b1 = _make_task("chat-b", [("crashed", {"exit_code": 1})])

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.handled) == 2
    by_chat = {ev.source.chat_id: ev.text for ev in adapter.handled}
    assert set(by_chat) == {"chat-a", "chat-b"}
    assert a1 in by_chat["chat-a"] and a2 in by_chat["chat-a"] and b1 not in by_chat["chat-a"]
    assert by_chat["chat-b"].count(b1) == 1


def test_switch_off_restores_one_wake_per_subscription(tmp_path, monkeypatch):
    """(d) ``kanban.notifier.coalesce_wakes_per_recipient=false`` => the old per-subscription wakes."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-off.db"))
    kb.init_db()
    tids = [_make_task(CHAT, [("crashed", {"exit_code": 1})]) for _ in range(4)]
    monkeypatch.setattr(notifier_mod, "_coalesce_wakes_enabled", lambda: False)

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.handled) == 4
    for tid, ev in zip(tids, adapter.handled):
        assert tid in ev.text
        assert _unseen_terminal_events(tid) == []


def test_switch_reads_kanban_notifier_config(monkeypatch):
    """The switch is ``kanban.notifier.coalesce_wakes_per_recipient``; missing => on."""
    import hermes_cli.config as cfg_mod

    def fake_load(cfg):
        return lambda: cfg

    monkeypatch.setattr(cfg_mod, "load_config_readonly", fake_load({"kanban": {"notifier": {"coalesce_wakes_per_recipient": False}}}))
    assert notifier_mod._coalesce_wakes_enabled() is False
    monkeypatch.setattr(cfg_mod, "load_config_readonly", fake_load({"kanban": {"notifier": {"coalesce_wakes_per_recipient": True}}}))
    assert notifier_mod._coalesce_wakes_enabled() is True
    monkeypatch.setattr(cfg_mod, "load_config_readonly", fake_load({"kanban": {"notifier": {}}}))
    assert notifier_mod._coalesce_wakes_enabled() is True
    monkeypatch.setattr(cfg_mod, "load_config_readonly", fake_load({}))
    assert notifier_mod._coalesce_wakes_enabled() is True


def test_single_subscription_multiple_events_unchanged(tmp_path, monkeypatch):
    """(e) A lone subscription keeps the per-subscription path: several events, one wake."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-single.db"))
    kb.init_db()
    tid = _make_task(CHAT, [("crashed", {"exit_code": 1}), ("crashed", {"exit_code": 1})])

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.handled) == 1
    assert tid in adapter.handled[0].text
    assert _category(adapter.handled[0]) == "diagnostic"
    assert adapter.handled[0].text.endswith(
        "This is an automatic task-status notification, not a request to decompose the task again. "
        "Inspect the current board before creating follow-up tasks; do not recreate tasks or graphs that already exist."
    ), "the wake text still ends with the guidance footer"
    assert _unseen_terminal_events(tid) == []


def test_single_subscription_keeps_diagnostic_split(tmp_path, monkeypatch):
    """With warning suppression on, a lone subscription still gets separate diagnostic / result wakes."""
    import gateway.warning_notifications as wn

    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-single-split.db"))
    kb.init_db()
    tid = _make_task(CHAT, [
        ("crashed", {"exit_code": 1}),
        ("blocked", {"kind": "needs_input", "reason": "need a human decision"}),
    ])
    monkeypatch.setattr(wn, "warning_notifications_enabled", lambda platform, user_config=None: False)

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert [_category(ev) for ev in adapter.handled] == ["diagnostic", "result"]
    assert _unseen_terminal_events(tid) == []


def test_pings_stay_per_subscription(tmp_path, monkeypatch):
    """notify+wake: every subscription still gets its own text ping; only the wake is shared."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-pings.db"))
    kb.init_db()
    tids = [_make_task(CHAT, [("completed", {"summary": "ok"})], delivery_mode="notify+wake") for _ in range(4)]

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 4, "pings are not coalesced"
    for tid in tids:
        assert sum(tid in m["text"] for m in adapter.sent) == 1
    assert len(adapter.handled) == 1
    for tid in tids:
        assert tid in adapter.handled[0].text
        assert _unseen_terminal_events(tid) == []


def test_failed_shared_wake_rewinds_every_member(tmp_path, monkeypatch):
    """A failed merged wake rewinds (and counts against) every member, like a failed single wake."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-fail.db"))
    kb.init_db()
    tids = [_make_task(CHAT, [("crashed", {"exit_code": 1})]) for _ in range(4)]

    adapter = FailingWakeAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.handled) == 1, "one wake attempt for the whole group"
    for tid in tids:
        assert len(_unseen_terminal_events(tid)) == 1, "cursor rewound so the event is retried"
        assert len(_subs(tid)) == 1, "a transient failure must not drop the sub"
    assert sorted(runner._kanban_sub_fail_counts.values()) == [1, 1, 1, 1]
