"""``hermes kanban set-project``: claim a not-yet-running card for a registered project."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import projects_db as pdb
from hermes_cli.kanban_parser import build_parser


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    for name in ("HERMES_KANBAN_BOARD", "HERMES_KANBAN_DB", "HERMES_KANBAN_TASK"):
        monkeypatch.delenv(name, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    with pdb.connect_closing() as registry:
        project = pdb.create_project(registry, name="claim target", primary_path=str(repo))
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield SimpleNamespace(conn=conn, project=project)


def cli(*tokens: str) -> tuple[int, str, str]:
    """Drive the real parser + dispatch, returning ``(rc, stdout, stderr)``."""
    parser = build_parser(argparse.ArgumentParser(add_help=False).add_subparsers(dest="_top"))
    args = parser.parse_args(list(tokens))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = kc.kanban_command(args)
    return rc, out.getvalue(), err.getvalue()


def project_events(conn, task_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'project_set' ORDER BY id",
        (task_id,),
    ).fetchall()
    return [json.loads(row["payload"]) for row in rows]


def stored_project(conn, task_id: str):
    return conn.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]


def test_sets_project_and_records_before_after_event(board):
    task_id = kb.create_task(board.conn, title="claim me")

    rc, out, err = cli("set-project", task_id, "--project", board.project)

    assert rc == 0, err
    assert stored_project(board.conn, task_id) == board.project
    assert project_events(board.conn, task_id) == [
        {"before": None, "after": board.project, "reason": "hermes kanban set-project", "source": "cli"}
    ]
    assert board.project in out


def test_refuses_running_task_without_touching_column(board):
    task_id = kb.create_task(board.conn, title="in flight")
    board.conn.execute(
        "UPDATE tasks SET status = 'running', claim_lock = 'host:1' WHERE id = ?", (task_id,)
    )
    board.conn.commit()

    rc, _out, err = cli("set-project", task_id, "--project", board.project)

    assert rc != 0
    assert "running" in err
    assert stored_project(board.conn, task_id) is None
    assert project_events(board.conn, task_id) == []


def test_rejects_unregistered_project(board):
    task_id = kb.create_task(board.conn, title="unknown project")

    rc, _out, err = cli("set-project", task_id, "--project", "p_not_registered")

    assert rc != 0
    assert "p_not_registered" in err
    assert stored_project(board.conn, task_id) is None
    assert project_events(board.conn, task_id) == []


def test_rejects_archived_project(board):
    task_id = kb.create_task(board.conn, title="archived project")
    with pdb.connect_closing() as registry:
        assert pdb.archive_project(registry, board.project)

    rc, _out, err = cli("set-project", task_id, "--project", board.project)

    assert rc != 0
    assert board.project in err
    assert stored_project(board.conn, task_id) is None
    assert project_events(board.conn, task_id) == []


def test_second_identical_call_is_a_no_op(board):
    task_id = kb.create_task(board.conn, title="idempotent")

    assert cli("set-project", task_id, "--project", board.project)[0] == 0
    rc, _out, err = cli("set-project", task_id, "--project", board.project)

    assert rc == 0, err
    assert stored_project(board.conn, task_id) == board.project
    assert len(project_events(board.conn, task_id)) == 1


def test_empty_project_clears_to_null(board):
    task_id = kb.create_task(board.conn, title="clear me")
    board.conn.execute("UPDATE tasks SET project_id = ? WHERE id = ?", (board.project, task_id))
    board.conn.commit()

    rc, out, err = cli("set-project", task_id, "--project", "")

    assert rc == 0, err
    assert stored_project(board.conn, task_id) is None
    assert project_events(board.conn, task_id) == [
        {"before": board.project, "after": None, "reason": "hermes kanban set-project", "source": "cli"}
    ]
    assert "none" in out


def test_unknown_task_exits_nonzero(board):
    rc, _out, err = cli("set-project", "t_missing", "--project", board.project)

    assert rc != 0
    assert "t_missing" in err


@pytest.mark.parametrize("role", ["parent", "child", "independent_workflow"])
def test_strict_project_change_does_not_invalidate_existing_dependency(board, tmp_path, role):
    (tmp_path / "config.yaml").write_text(
        "database:\n  journal_mode: delete\nkanban:\n  dependency_contract_required: true\n"
        "  dependency_contract_legacy_mode: preserve\n"
    )
    other_root = tmp_path / "other"
    other_root.mkdir()
    with pdb.connect_closing() as registry:
        other = pdb.create_project(registry, name="other project", primary_path=str(other_root))

    def contract(parents):
        return "```fleet-dependencies\n" + json.dumps(
            dict(project_id=board.project, workflow="delivery", parents=parents)
        ) + "\n```"

    conn = board.conn
    producer = kb.create_task(conn, title="producer", project_id=board.project,
        body=contract([]), workspace_kind="dir", workspace_path=str(tmp_path / "repo"))
    consumer = kb.create_task(conn, title="consumer", project_id=board.project,
        body=contract([dict(task_id=producer, artifact="result.json", use="verify result")]),
        parents=[producer], workspace_kind="dir", workspace_path=str(tmp_path / "repo"))
    independent = kb.create_task(conn, title="independent", project_id=board.project,
        body=contract([]), workspace_kind="dir", workspace_path=str(tmp_path / "repo"))
    key = dict(parent=producer, child=consumer, independent_workflow=independent)[role]
    side = [(r[0],r[1],r[2]) for r in conn.execute("select * from task_links")]
    assert side == [(producer, consumer, 1)]

    rc, _out, err = cli("set-project", key, "--project", other)
    assert rc != 0, err
    assert stored_project(conn, key) == board.project
    assert project_events(conn, key) == []
    assert [(r[0],r[1],r[2]) for r in conn.execute("select * from task_links")] == side
