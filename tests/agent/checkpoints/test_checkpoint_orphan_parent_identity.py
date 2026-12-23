"""Orphan pruning across a reboot.

``st_dev`` is a per-boot number: macOS hands every APFS volume a fresh one at each boot, so
a project last checkpointed before the current boot carries a device number that no longer
exists while its parent directory is still the one we recorded. Within one boot a device
mismatch stays what it was — a different directory visible at that path.
"""

import json
import shutil
import time

import pytest

from agent.checkpoints import maintenance as checkpoint_maintenance
from agent.checkpoints.manager import (
    CheckpointManager,
    _project_hash,
    _project_meta_path,
    _ref_name,
    _store_path,
)
from hermes_constants import get_hermes_home


def _probe(workdir: str, **identity) -> bool:
    return checkpoint_maintenance._workdir_is_observably_gone(workdir, **identity)


def _snapshotted_project(parent):
    """``parent/task`` with one checkpoint; the parent holds another entry, so its emptiness
    can never be mistaken for a detached volume."""
    parent.mkdir()
    (parent / "keep").write_text("", encoding="utf-8")
    project = parent / "task"
    project.mkdir()
    (project / "a.txt").write_text("a", encoding="utf-8")
    assert CheckpointManager(enabled=True).ensure_checkpoint(str(project), "snap")
    return project


def _ref_survives(store, base, project) -> bool:
    ok, out, _ = checkpoint_maintenance._run_git(
        ["rev-parse", "--verify", _ref_name(_project_hash(str(project))) + "^{commit}"],
        store,
        str(base),
        allowed_returncodes={128},
    )
    return ok and bool(out)


def _age_identity(store, project, last_touch: float) -> None:
    """The volume was renumbered since the identity was written ``last_touch``."""
    meta_path = _project_meta_path(store, _project_hash(str(project)))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["workdir_parent_dev"] += 1
    meta["last_touch"] = last_touch
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


@pytest.fixture
def previous_boot(monkeypatch):
    """The machine booted an hour ago."""
    boot = time.time() - 3600
    monkeypatch.setattr("psutil.boot_time", lambda: boot)
    return boot


@pytest.fixture
def deleted_project(tmp_path):
    """A populated parent whose project directory was removed, and the identity
    recorded while it was live."""
    parent = tmp_path / "tasks"
    parent.mkdir()
    (parent / "keep").write_text("", encoding="utf-8")
    project = parent / "task"
    project.mkdir()
    st = parent.stat()
    shutil.rmtree(project)
    return str(project), {"parent_dev": st.st_dev, "parent_ino": st.st_ino}


def test_device_renumbered_by_a_reboot_still_identifies_the_parent(
    deleted_project, previous_boot
):
    workdir, identity = deleted_project
    renumbered = {**identity, "parent_dev": identity["parent_dev"] + 1}

    # Unsure never deletes: no record time, or the identity is from this boot.
    assert not _probe(workdir, **renumbered)
    assert not _probe(workdir, **renumbered, identity_recorded_at=previous_boot + 60)
    assert _probe(workdir, **renumbered, identity_recorded_at=previous_boot - 60)


def test_another_directory_at_that_path_is_still_not_a_deletion(
    deleted_project, previous_boot
):
    workdir, identity = deleted_project
    swapped = {**identity, "parent_ino": identity["parent_ino"] + 1}

    assert not _probe(workdir, **swapped, identity_recorded_at=previous_boot - 60)


def test_prune_retires_a_project_deleted_before_the_last_reboot(
    tmp_path, previous_boot
):
    base = get_hermes_home() / "checkpoints"
    project = _snapshotted_project(tmp_path / "tasks")
    _age_identity(_store_path(base), project, previous_boot - 60)
    shutil.rmtree(project)

    result = checkpoint_maintenance.prune_checkpoints(
        retention_days=0,
        checkpoint_base=base,
        delete_orphans=True,
    )

    assert result["errors"] == 0
    assert result["deleted_orphan"] == 1
    assert not _ref_survives(_store_path(base), base, project)


def test_prune_keeps_a_project_whose_volume_changed_within_one_boot(
    tmp_path, previous_boot
):
    base = get_hermes_home() / "checkpoints"
    project = _snapshotted_project(tmp_path / "tasks")
    _age_identity(_store_path(base), project, previous_boot + 60)
    shutil.rmtree(project)

    result = checkpoint_maintenance.prune_checkpoints(
        retention_days=0,
        checkpoint_base=base,
        delete_orphans=True,
    )

    assert result["deleted_orphan"] == 0
    assert _ref_survives(_store_path(base), base, project)
