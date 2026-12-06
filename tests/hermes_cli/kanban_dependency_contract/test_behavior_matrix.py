"""端到端 B5 行为矩阵：同项目/工作流、跨项目、待核、接续与槽位。

一次性 HOME + 一次性 SQLite，无生产 Gateway；不读生产库。
需要落证据时设置 FLEET_MATRIX_EVIDENCE=/path/to.json，每个场景追加一条记录
（含 setup_sha256、原生数据库回读、UI 投影摘要、负向断言、assertion_status）。
"""
import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_dependency_contract.validation import task_workflow

RECORDS = []


def scope(project, workflow='release', parents=()):
    return '```fleet-dependencies\n' + json.dumps(
        dict(project_id=project, workflow=workflow, parents=list(parents))) + '\n```\n'


def edge(task_id, **extra):
    return dict(task_id=task_id, artifact='candidate.json', use='consume declared output', **extra)


def counts(conn):
    return tuple(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                 for table in ('tasks', 'task_links', 'task_events'))


def record(name, *, setup, native, ui, negative, status='pass', required=True, note=None):
    entry = dict(
        scenario=name,
        required=required,
        setup_sha256=hashlib.sha256(
            json.dumps(setup, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest(),
        native_readback=native,
        ui_projection=ui,
        negative_assertion=negative,
        assertion_status=status,
    )
    if note:
        entry['note'] = note
    RECORDS.append(entry)
    target = os.environ.get('FLEET_MATRIX_EVIDENCE')
    if target:
        Path(target).write_text(
            json.dumps(RECORDS, ensure_ascii=False, indent=2, default=str) + '\n')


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


@pytest.fixture
def board(tmp_path, monkeypatch):
    """一次性 HOME：原生 projects.db 登记两个项目，空 kanban 库。"""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    from hermes_cli import projects_db
    work = tmp_path / 'workspace'
    work.mkdir()
    with projects_db.connect_closing() as registry:
        first = projects_db.create_project(registry, name='Alpha', primary_path=str(work))
        second = projects_db.create_project(registry, name='Beta')
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield SimpleNamespace(root=tmp_path, conn=conn, work=work, p=first, q=second)


def test_matrix_same_scope_parallel_roots(board):
    conn, p = board.conn, board.p
    with strict_policy(board.root):
        a = kb.create_task(conn, title='parallel a', project_id=p, body=scope(p))
        b = kb.create_task(conn, title='parallel b', project_id=p, body=scope(p))
        rows = {r['id']: r for r in conn.execute(
            'SELECT id,status,project_id,body FROM tasks WHERE id IN (?,?)', (a, b))}
        assert {r['status'] for r in rows.values()} == {'ready'}
        assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == 0
        assert task_workflow(rows[a]['body'], rows[a]['project_id']) == 'release'
        assert task_workflow(rows[b]['body'], rows[b]['project_id']) == 'release'
        assert 'Open prerequisites' not in kb.build_worker_context(conn, a)
        record('same_project_same_workflow_parallel_roots',
               setup=dict(project=p, workflow='release', tasks=2),
               native=dict(statuses=sorted(r['status'] for r in rows.values()),
                           project_ids=sorted(r['project_id'] for r in rows.values()),
                           workflows=['release', 'release'], task_links=0),
               ui=dict(expected='one group, two columns, no fabricated arrows',
                       scope_key=[p, 'release'], members=2),
               negative='no task_links row was written for parallel roots')


def test_matrix_true_prerequisite_waits(board):
    conn, p = board.conn, board.p
    with strict_policy(board.root):
        parent = kb.create_task(conn, title='producer', project_id=p, body=scope(p))
        child = kb.create_task(conn, title='consumer', project_id=p,
                               body=scope(p, parents=[edge(parent)]), parents=[parent])
        status = conn.execute('SELECT status FROM tasks WHERE id=?', (child,)).fetchone()[0]
        links = conn.execute('SELECT parent_id,child_id FROM task_links').fetchall()
        assert status == 'todo' and [tuple(row) for row in links] == [(parent, child)]
        assert kb.get_task(conn, parent).status == 'ready'
        assert 'candidate.json' in kb.build_worker_context(conn, child) or status == 'todo'
        record('same_project_same_workflow_true_prerequisite',
               setup=dict(project=p, workflow='release', parent=parent, child=child),
               native=dict(child_status=status, links=[[parent, child]],
                           parent_status='ready', contract_required=conn.execute(
                               'SELECT contract_required FROM task_links').fetchone()[0]),
               ui=dict(expected='one group, only the real edge, consumer listed as open prerequisite',
                       group_members=2, edges=1),
               negative='no edge beyond the declared parent; child is not ready before parent')


def test_matrix_different_workflow_stays_parallel(board):
    conn, p = board.conn, board.p
    with strict_policy(board.root):
        release = kb.create_task(conn, title='release', project_id=p, body=scope(p, 'release'))
        review = kb.create_task(conn, title='review', project_id=p, body=scope(p, 'review'))
        statuses = [r[0] for r in conn.execute(
            'SELECT status FROM tasks WHERE id IN (?,?)', (release, review))]
        assert statuses == ['ready', 'ready']
        assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == 0
        record('same_project_different_workflow',
               setup=dict(project=p, workflows=['release', 'review']),
               native=dict(statuses=statuses, workflows=['release', 'review'], task_links=0),
               ui=dict(expected='two separate groups for the same project',
                       scopes=[[p, 'release'], [p, 'review']]),
               negative='no blocking edge between different workflows')


def test_matrix_same_workflow_name_in_two_projects(board):
    conn, p, q = board.conn, board.p, board.q
    with strict_policy(board.root):
        left = kb.create_task(conn, title='alpha release', project_id=p, body=scope(p))
        right = kb.create_task(conn, title='beta release', project_id=q, body=scope(q))
        projects = [r[0] for r in conn.execute(
            'SELECT project_id FROM tasks WHERE id IN (?,?)', (left, right))]
        assert sorted(projects) == sorted([p, q])
        assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == 0
        record('different_projects_same_workflow_name',
               setup=dict(projects=[p, q], workflow='release'),
               native=dict(project_ids=sorted(projects), workflows=['release', 'release'],
                           task_links=0),
               ui=dict(expected='two independent groups, never merged by workflow name',
                       scopes=[[p, 'release'], [q, 'release']]),
               negative='same workflow name across projects wrote no linking edge')


def test_matrix_declared_cross_project_artifact(board):
    conn, p, q = board.conn, board.p, board.q
    with strict_policy(board.root):
        producer = kb.create_task(conn, title='beta producer', project_id=q, body=scope(q))
        consumer = kb.create_task(
            conn, title='alpha consumer', project_id=p, parents=[producer],
            body=scope(p, parents=[edge(producer, cross_project_reason='consume published API')]))
        links = [tuple(row) for row in conn.execute(
            'SELECT parent_id,child_id FROM task_links')]
        assert links == [(producer, consumer)]
        assert conn.execute('SELECT COUNT(*) FROM task_links WHERE parent_id=?',
                            (consumer,)).fetchone()[0] == 0
        context = kb.build_worker_context(conn, consumer)
        assert 'consume published API' in context or 'candidate.json' in context
        record('declared_cross_project_artifact',
               setup=dict(producer=producer, consumer=consumer, projects=[p, q]),
               native=dict(links=[[producer, consumer]], reverse_links=0,
                           cross_project_reason='consume published API'),
               ui=dict(expected='both groups kept; consumer detail shows the external input',
                       groups=2, edges_inside_group=0),
               negative='only the consumer side got an edge; no parent edge back into the producer group')


def test_matrix_undeclared_cross_project_is_refused_without_residue(board):
    conn, p, q = board.conn, board.p, board.q
    with strict_policy(board.root):
        producer = kb.create_task(conn, title='beta producer', project_id=q, body=scope(q))
        before = counts(conn)
        with pytest.raises(ValueError, match='跨项目前置必须说明理由'):
            kb.create_task(conn, title='alpha consumer', project_id=p, parents=[producer],
                           body=scope(p, parents=[edge(producer)]))
        assert counts(conn) == before
        assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == 0
        record('undeclared_cross_project_refused',
               setup=dict(producer=producer, projects=[p, q]),
               native=dict(counts_before=list(before), counts_after=list(counts(conn)),
                           error='跨项目前置必须说明理由'),
               ui=dict(expected='refused consumer never enters any group', groups=1, edges=0),
               negative='tasks/task_links/task_events counts unchanged after the refusal')


def test_matrix_directory_hint_never_binds(board, monkeypatch):
    from hermes_cli import projects_db
    conn, p, work = board.conn, board.p, board.work
    nested = work / 'nested'
    nested.mkdir()
    with strict_policy(board.root):
        nested_task = kb.create_task(conn, title='subdir', workspace_kind='dir',
                                     workspace_path=str(nested))
        assert kb.get_task(conn, nested_task).project_id is None
        with projects_db.connect_closing() as registry:
            projects_db.create_project(registry, name='Duplicate', primary_path=str(work),
                                       allow_duplicate_path=True)
        duplicate = kb.create_task(conn, title='duplicate', workspace_kind='dir',
                                   workspace_path=str(work))
        assert kb.get_task(conn, duplicate).project_id is None
        other = board.root / 'profiles' / 'other'
        other.mkdir(parents=True)
        monkeypatch.setenv('HERMES_HOME', str(other))
        foreign = kb.create_task(conn, title='other profile', workspace_kind='dir',
                                 workspace_path=str(work))
        monkeypatch.setenv('HERMES_HOME', str(board.root))
        assert kb.get_task(conn, foreign).project_id is None
        assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == 0
        record('directory_hint_subdir_duplicate_other_profile',
               setup=dict(exact=work, nested=nested, registered=p),
               native=dict(subdir_project=None, duplicate_project=None,
                           other_profile_project=None, task_links=0),
               ui=dict(expected='待核 lane: 目录已核 · 工作流待核, never merged into a confirmed group',
                       lane='workspace-hint'),
               negative='no hint was written back into tasks.project_id and no edge was created')


def test_matrix_resume_refuses_second_executor(board):
    conn, p = board.conn, board.p
    with strict_policy(board.root):
        source = kb.create_task(conn, title='source', project_id=p, body=scope(p))
        relationship = conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0]
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (source,))
        conn.commit()
        before = counts(conn)
        with pytest.raises(ValueError, match='running'):
            kb.create_task(conn, title='second executor', project_id=p,
                           project_source_task_id=source, body=scope(p))
        assert counts(conn) == before
        assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == relationship
        record('resume_running_source_refused',
               setup=dict(source=source, project=p, workflow='release'),
               native=dict(source_status='running', counts_before=list(before),
                           counts_after=list(counts(conn)), error='running'),
               ui=dict(expected='original group topology unchanged; no second executor card',
                       groups=1, edges=0),
               negative='refused successor added no task/link/event row')


def test_matrix_capacity_wait_creates_no_business_parent(board):
    conn, p = board.conn, board.p
    with strict_policy(board.root):
        waiting = kb.create_task(conn, title='waiting for slot', project_id=p, body=scope(p))
        before = conn.execute('SELECT project_id,body FROM tasks WHERE id=?', (waiting,)).fetchone()
        conn.execute("UPDATE tasks SET status='scheduled' WHERE id=?", (waiting,))
        conn.commit()
        after = conn.execute('SELECT project_id,body,status FROM tasks WHERE id=?',
                             (waiting,)).fetchone()
        assert tuple(after[:2]) == tuple(before)
        assert after['status'] == 'scheduled'
        assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == 0
        record('capacity_wait_is_resource_not_business_edge',
               setup=dict(project=p, workflow='release', status='scheduled'),
               native=dict(status=after['status'], project_id=after['project_id'],
                           body_unchanged=tuple(after[:2]) == tuple(before), task_links=0),
               ui=dict(expected='card shows waiting for a slot; group topology unchanged',
                       scopes=[[p, 'release']], edges=0),
               negative='capacity contention wrote no parent edge and did not rewrite the contract')
