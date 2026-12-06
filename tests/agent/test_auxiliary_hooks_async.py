"""Auxiliary observers cannot block the async caller's event loop."""
import asyncio
from pathlib import Path
import threading

import pytest

from agent import auxiliary_hooks as hooks
from agent.runtime_scope import bind_profile_scope
from hermes_constants import get_hermes_home


@pytest.mark.parametrize('blocking_event', [hooks.PRE_AUXILIARY_CALL, hooks.POST_AUXILIARY_CALL])
def test_async_observer_keeps_loop_responsive_and_profile_bound(monkeypatch, tmp_path, blocking_event):
    observed = []
    released = threading.Event()
    home = tmp_path / 'profile'
    monkeypatch.setattr(hooks, '_has_hook', lambda _name: True)

    async def run():
        loop = asyncio.get_running_loop()

        def observer(name, **_payload):
            if name == blocking_event:
                loop.call_soon_threadsafe(released.set)
                observed.append((released.wait(2), get_hermes_home()))

        monkeypatch.setattr(hooks, '_fire', observer)

        async def provider():
            return 'answer'

        with bind_profile_scope(home, hydrate_secrets=False):
            return await hooks.arun_with_aux_hooks(
                provider, aux_task='title_generation', metadata={}, client=None,
                kwargs={}, provider='test', model='test', api_mode='chat_completions')

    try:
        assert asyncio.run(run()) == 'answer'
        assert observed == [(True, Path(home))]
    finally:
        released.set()


def test_async_provider_failure_still_emits_paired_observers(monkeypatch):
    fired = []
    failure = ValueError('provider failed')
    monkeypatch.setattr(hooks, '_has_hook', lambda _name: True)
    monkeypatch.setattr(hooks, '_fire', lambda name, **payload: fired.append((name, payload)))

    async def run():
        async def provider():
            raise failure
        return await hooks.arun_with_aux_hooks(
            provider, aux_task='title_generation', metadata={}, client=None,
            kwargs={}, provider='test', model='test', api_mode='chat_completions')

    with pytest.raises(ValueError) as error:
        asyncio.run(run())
    assert error.value is failure
    assert [name for name, _ in fired] == [hooks.PRE_AUXILIARY_CALL, hooks.POST_AUXILIARY_CALL]
    assert fired[0][1]['api_request_id'] == fired[1][1]['api_request_id']
    assert fired[1][1]['error']


def test_cancellation_during_pre_observer_preserves_pairing(monkeypatch):
    fired = []
    started = threading.Event()
    released = threading.Event()
    monkeypatch.setattr(hooks, '_has_hook', lambda _name: True)

    def observer(name, **_payload):
        fired.append(name)
        if name == hooks.PRE_AUXILIARY_CALL:
            started.set()
            released.wait(2)

    monkeypatch.setattr(hooks, '_fire', observer)

    async def run():
        async def provider():
            await asyncio.Future()

        task = asyncio.create_task(hooks.arun_with_aux_hooks(
            provider, aux_task='title_generation', metadata={}, client=None,
            kwargs={}, provider='test', model='test', api_mode='chat_completions'))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
            released.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            released.set()

    asyncio.run(run())
    assert fired == [hooks.PRE_AUXILIARY_CALL, hooks.POST_AUXILIARY_CALL]
