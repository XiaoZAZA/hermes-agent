"""Aux accounting must follow a compression rotation to the child session (Batch 0.4).

The turn publishes the accounting ContextVar with the parent session id; after a rotation the
session row is the child, so a stale context bills the child's aux calls to the ended parent
(owner) or is refused outright (worker store: ``permission_denied``) — and the failure used to
be swallowed at DEBUG.
"""
import logging
from types import SimpleNamespace

from agent import aux_accounting as aa
from agent.conversation_compression import _rebind_session_context


def _response():
    return SimpleNamespace(
        model="aux-model",
        usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
    )


def test_rebind_moves_accounting_to_the_child():
    seen = []
    db = SimpleNamespace(record_auxiliary_usage=lambda *a, **k: seen.append(a))
    token = aa.set_accounting_context(db, "parent")
    try:
        _rebind_session_context("child")
        aa.record_aux_usage(_response(), "title_generation")
        assert [a[0] for a in seen] == ["child"], seen
    finally:
        aa.reset_accounting_context(token)
    assert aa._accounting.get() is None


def test_recording_failure_is_a_warning_with_attribution(caplog):
    def refused(*a, **k):
        raise RuntimeError("permission_denied")

    token = aa.set_accounting_context(SimpleNamespace(record_auxiliary_usage=refused), "sess-x")
    try:
        with caplog.at_level(logging.WARNING, logger="agent.aux_accounting"):
            aa.record_aux_usage(_response(), "vision")
    finally:
        aa.reset_accounting_context(token)
    rows = [r for r in caplog.records if "Aux usage recording failed" in r.getMessage()]
    assert rows, caplog.text
    assert rows[0].levelno == logging.WARNING
    msg = rows[0].getMessage()
    assert "session=sess-x" in msg and "task=vision" in msg and "model=aux-model" in msg, msg
