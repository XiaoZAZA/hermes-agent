"""A managed worker's aux usage lands on the compression child, not the refused parent (Batch 0.4)."""
import logging
from types import SimpleNamespace

from agent import aux_accounting as aa
from agent.conversation_compression import _rebind_session_context
from tests.persistence_sqlite.workers._runtime_worker import worker as worker  # noqa: PLC0414 -- fixture self-alias


def _response():
    return SimpleNamespace(
        model="aux-model",
        usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
        choices=[SimpleNamespace(message=SimpleNamespace(role="assistant", content="ok"))],
    )


def _aux_call(task):
    # The real aux-client chokepoint every successful non-streaming aux response passes through.
    from agent.auxiliary_client import _validate_llm_response
    _validate_llm_response(_response(), task=task)


def _rows(persistence, session_id):
    return persistence.holder()._read_all(
        "SELECT task, model, input_tokens FROM session_model_usage WHERE session_id = ? ORDER BY rowid",
        (session_id,))


def test_aux_usage_follows_the_rotated_worker_scope(worker, caplog):
    persistence, store = worker
    token = aa.set_accounting_context(store, "owned")
    try:
        _aux_call("title_generation")
        assert len(_rows(persistence, "owned")) == 1
        assert store.try_acquire_compression_lock("owned", "compressor")
        store.publish_compression_child(
            parent_session_id="owned", child_session_id="owned-2", source="cli",
            messages=[{"role": "user", "content": "handoff"}], compression_lock_holder="compressor")
        assert store.scope["session_id"] == "owned-2"
        _rebind_session_context("owned-2")
        with caplog.at_level(logging.WARNING, logger="agent.aux_accounting"):
            _aux_call("vision")
        assert "permission_denied" not in caplog.text, caplog.text
        assert len(_rows(persistence, "owned-2")) == 1, _rows(persistence, "owned-2")
        assert len(_rows(persistence, "owned")) == 1
    finally:
        aa.reset_accounting_context(token)
