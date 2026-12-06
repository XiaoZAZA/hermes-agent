"""Recent per-board capacity decisions made by the embedded dispatcher."""

import math
from pathlib import Path
import time

from utils.files import atomic_json_write, read_json_or_empty


def _snapshot_path(db_path: Path) -> Path:
    path = db_path.resolve()
    return path.with_name(path.name + ".profile-capacity.json")


def record_profile_capacity(
    db_path: Path, *, cap: int | None, deferred: list[tuple[str, str, int]], interval: float
) -> None:
    path = _snapshot_path(db_path)
    if not deferred or not cap or not math.isfinite(interval):
        path.unlink(missing_ok=True)
        return
    observed_at = time.time()
    atomic_json_write(path, {
        "observed_at": observed_at,
        "expires_at": observed_at + 2 * interval,
        "cap": cap,
        "tasks": {task_id: assignee for task_id, assignee, _ in deferred},
    }, mode=0o600)


def read_profile_capacity(db_path: Path) -> tuple[int, dict[str, str]]:
    try:
        data = read_json_or_empty(_snapshot_path(db_path))
    except (OSError, RecursionError, RuntimeError):
        return 0, {}
    observed, expiry, cap, tasks = (data.get(k) for k in ("observed_at", "expires_at", "cap", "tasks"))
    now = time.time()
    if (type(observed) not in (int, float) or type(expiry) not in (int, float)
            or not observed <= now < expiry < math.inf or type(cap) is not int or cap < 1
            or not isinstance(tasks, dict)):
        return 0, {}
    return cap, tasks
