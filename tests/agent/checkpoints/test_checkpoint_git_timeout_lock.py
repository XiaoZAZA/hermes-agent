"""A git call killed on timeout must not leave its index lock behind.

``subprocess.run`` kills and reaps the child before raising, so nothing will ever release a
lock that git had taken: every later call on that project fails fast with "File exists" and
its snapshots silently stop. Only a call that takes the lock may remove it — a read-only
call that times out says nothing about who holds it.
"""

import subprocess
import types
from pathlib import Path

import pytest

from agent.checkpoints import manager


@pytest.fixture
def timed_out_git(monkeypatch):
    """Every git child hangs until the timeout; git itself is never spawned."""

    def run(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=1)

    monkeypatch.setattr(
        manager,
        "subprocess",
        types.SimpleNamespace(
            run=run,
            TimeoutExpired=subprocess.TimeoutExpired,
            DEVNULL=subprocess.DEVNULL,
        ),
    )


def _project(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    workdir = tmp_path / "project"
    workdir.mkdir()
    index_file = tmp_path / "indexes" / "abc"
    index_file.parent.mkdir()
    return (
        tmp_path / "store",
        workdir,
        index_file,
        index_file.with_name(index_file.name + ".lock"),
    )


def test_index_writer_releases_its_lock_when_killed(tmp_path, timed_out_git):
    store, workdir, index_file, lock = _project(tmp_path)
    lock.touch()

    ok, out, err = manager._run_git(
        ["add", "-A"], store, str(workdir), index_file=index_file
    )

    assert (ok, out) == (False, "")
    assert "timed out" in err
    assert not lock.exists()


def test_read_only_call_leaves_the_lock_to_its_holder(tmp_path, timed_out_git):
    store, workdir, index_file, lock = _project(tmp_path)
    lock.touch()

    manager._run_git(
        ["diff", "--cached", "--quiet"], store, str(workdir), index_file=index_file
    )

    assert lock.exists()


def test_timeout_without_a_lock_is_just_a_timeout(tmp_path, timed_out_git):
    store, workdir, index_file, _lock = _project(tmp_path)

    ok, _, err = manager._run_git(
        ["read-tree", "HEAD"], store, str(workdir), index_file=index_file
    )

    assert ok is False
    assert "timed out" in err
