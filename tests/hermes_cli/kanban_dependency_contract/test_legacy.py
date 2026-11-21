"""An additive edge marker permits legacy edits without exempting new dependencies."""
import json
import sqlite3
from contextlib import closing

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc


@pytest.mark.parametrize('board', [None, 'legacy'])
def test_legacy_schema_and_new_edges_remain_distinct(tmp_path, monkeypatch, board):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    with closing(sqlite3.connect(tmp_path / 'projects.db')) as registry, registry:
        registry.execute("CREATE TABLE projects (id TEXT)")
        registry.execute("INSERT INTO projects VALUES ('p')")
    kb.init_db()
    if board:
        kb.create_board(board, name='Legacy')
    with kbc.connect_closing(board=board) as conn:
        parent = kb.create_task(conn, title='old parent')
        child = kb.create_task(conn, title='old child', body='original', parents=[parent])
        conn.execute('ALTER TABLE task_links DROP COLUMN contract_required')
        conn.commit()
        rows = {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table)]
                for table in ['tasks', 'task_events', 'task_runs', 'task_links']}
    # Simulate the real two-column legacy relation, then migrate twice.
    kb.init_db(board=board)
    kb.init_db(board=board)
    (tmp_path / 'config.yaml').write_text(
        'kanban:\n  dependency_contract_required: true\n  dependency_contract_legacy_mode: preserve\n')
    with kbc.connect_closing(board=board) as conn:
        for table in ['tasks', 'task_events', 'task_runs']:
            assert [tuple(row) for row in conn.execute('SELECT * FROM ' + table)] == rows[table]
        assert [tuple(row) for row in conn.execute('SELECT parent_id,child_id FROM task_links')] == rows['task_links']
        assert conn.execute('SELECT contract_required FROM task_links').fetchone()[0] == 0
        assert kb.edit_task(conn, child, body='legacy note')
        # A new link to/from legacy cards still requires explicit identities/contracts.
        before = conn.execute('SELECT count(*) FROM tasks').fetchone()[0]
        with pytest.raises(ValueError, match='identities'):
            kb.create_task(conn, title='new invalid dependency', parents=[child])
        assert conn.execute('SELECT count(*) FROM tasks').fetchone()[0] == before
        conn.execute("UPDATE tasks SET project_id='p' WHERE id=?", (parent,))
        new_child = kb.create_task(conn, title='new child')
        body = '```fleet-dependencies\n' + json.dumps(dict(
            project_id='p', workflow='current', parents=[dict(
                task_id=parent, artifact='result.json', use='consume result')])) + '\n```'
        conn.execute('UPDATE tasks SET project_id=?,body=? WHERE id=?', ('p', body, new_child))
        conn.commit()
        assert kb.link_tasks(conn, parent, new_child)
        assert conn.execute('SELECT contract_required FROM task_links WHERE child_id=?', (new_child,)).fetchone()[0] == 1
        with pytest.raises(ValueError, match='fleet-dependencies'):
            kb.edit_task(conn, new_child, body='remove current contract')
        assert kb.get_task(conn, new_child).body == body
        # Disabling the gate allows edits; the marker persists for re-enabling.
        (tmp_path / 'config.yaml').write_text('kanban:\n  dependency_contract_required: false\n')
        assert kb.edit_task(conn, new_child, body='temporarily unguarded')
        (tmp_path / 'config.yaml').write_text(
            'kanban:\n  dependency_contract_required: true\n  dependency_contract_legacy_mode: preserve\n')
        with pytest.raises(ValueError, match='fleet-dependencies'):
            kb.edit_task(conn, new_child, body='still invalid')
        assert kb.edit_task(conn, new_child, body=body)
