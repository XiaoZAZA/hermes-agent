"""Scope contract is enforced on every real task/link write entry."""
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@contextmanager
def strict_policy(root):
    config = root / 'config.yaml'
    before = config.read_bytes() if config.exists() else None
    config.write_text('kanban:\n  dependency_contract_required: true\n')
    try:
        yield
    finally:
        if before is None:
            config.unlink()
        else:
            config.write_bytes(before)


def scope(project, workflow='release', parents=()):
    return '```fleet-dependencies\n' + json.dumps(
        dict(project_id=project, workflow=workflow, parents=list(parents))) + '\n```\n'


def edge(parent, **extra):
    return dict(task_id=parent, artifact='candidate.json', use='consume declared output', **extra)


def counts(conn):
    return tuple(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                 for table in ('tasks', 'task_links', 'task_events'))


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    from hermes_cli import projects_db
    ids = {}
    with projects_db.connect_closing() as registry:
        for project_id in ('p', 'q'):
            path = tmp_path / ('repo-' + project_id)
            path.mkdir()
            ids[project_id] = projects_db.create_project(registry, name=project_id, primary_path=str(path))
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield SimpleNamespace(conn=conn, p=ids['p'], q=ids['q'])


def project_task(conn, project):
    task_id = kb.create_task(conn, title='existing task')
    conn.execute('UPDATE tasks SET project_id=? WHERE id=?', (project, task_id))
    conn.commit()
    return task_id


def test_create_task_rejects_missing_scope_without_writing(board, tmp_path):
    conn = board.conn
    with strict_policy(tmp_path):
        before = counts(conn)
        with pytest.raises(ValueError, match='fleet-dependencies'):
            kb.create_task(conn, title='no contract', project_id=board.p, body='plain brief')
        with pytest.raises(ValueError, match='workflow'):
            kb.create_task(conn, title='no workflow', project_id=board.p, body=scope(board.p, workflow=''))
        with pytest.raises(ValueError, match='not registered'):
            kb.create_task(conn, title='unknown project', project_id='p_unknown', body=scope('p_unknown'))
        assert counts(conn) == before


def test_create_task_enforces_declared_parents(board, tmp_path):
    conn = board.conn
    parent = project_task(conn, board.q)
    with strict_policy(tmp_path):
        before = counts(conn)
        with pytest.raises(ValueError, match='跨项目前置必须说明理由'):
            kb.create_task(conn, title='cross without reason', project_id=board.p,
                           body=scope(board.p, parents=[edge(parent)]), parents=[parent])
        assert counts(conn) == before
        child = kb.create_task(conn, title='cross', project_id=board.p,
                               body=scope(board.p, parents=[edge(parent, cross_project_reason='consume SPM interface')]),
                               parents=[parent])
        task = kb.get_task(conn, child)
        assert task.project_id == board.p and 'release' in task.body
        assert conn.execute('SELECT contract_required FROM task_links WHERE parent_id=? AND child_id=?',
                            (parent, child)).fetchone()[0] == 1
        parallel = kb.create_task(conn, title='parallel', project_id=board.p, body=scope(board.p))
        assert conn.execute('SELECT COUNT(*) FROM task_links WHERE child_id=?', (parallel,)).fetchone()[0] == 0


def test_link_task_requires_declared_scope(board, tmp_path):
    conn = board.conn
    parent = project_task(conn, board.p)
    child = project_task(conn, board.p)
    with strict_policy(tmp_path):
        before = counts(conn)
        with pytest.raises(ValueError, match='fleet-dependencies'):
            kb.link_tasks(conn, parent, child)
        assert counts(conn) == before
        conn.execute('UPDATE tasks SET body=? WHERE id=?', (scope(board.p, parents=[edge(parent)]), child))
        conn.commit()
        kb.link_tasks(conn, parent, child)
        assert conn.execute('SELECT contract_required FROM task_links WHERE parent_id=? AND child_id=?',
                            (parent, child)).fetchone()[0] == 1


def test_tool_layer_create_uses_the_same_contract(board, tmp_path, monkeypatch):
    from tools import kanban_tools
    monkeypatch.setattr(kanban_tools, '_reject_delegated_child_mutation', lambda name: None)
    with strict_policy(tmp_path):
        before = counts(board.conn)
        error = kanban_tools._handle_create(dict(title='tool create', assignee='worker', project=board.p))
        assert 'fleet-dependencies' in error
        assert counts(board.conn) == before


def test_successor_continues_confirmed_scope_only(board, tmp_path):
    conn = board.conn
    source = kb.create_task(conn, title='source', project_id=board.p, body=scope(board.p, workflow='release'))
    with strict_policy(tmp_path):
        before = counts(conn)
        with pytest.raises(ValueError, match='workflow'):
            kb.create_task(conn, title='other workflow', project_id=board.p, project_source_task_id=source,
                           body=scope(board.p, workflow='verification'))
        assert counts(conn) == before
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (source,))
        conn.commit()
        before = counts(conn)
        with pytest.raises(ValueError, match='running'):
            kb.create_task(conn, title='second executor', project_id=board.p, project_source_task_id=source,
                           body=scope(board.p, workflow='release'))
        assert counts(conn) == before
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (source,))
        conn.commit()
        successor = kb.create_task(conn, title='continuation', project_id=board.p, project_source_task_id=source,
                                   body=scope(board.p, workflow='release'))
        task = kb.get_task(conn, successor)
        assert task.project_id == board.p and 'release' in task.body
