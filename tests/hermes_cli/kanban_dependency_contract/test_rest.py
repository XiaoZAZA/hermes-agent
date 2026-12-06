"""The actual dashboard router obeys the opt-in contract gate without partial writes."""
import importlib.util
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, projects_db as pdb


@pytest.mark.parametrize('board', [None, 'isolated'])
@pytest.mark.parametrize('legacy', ['strict', 'preserve'])
def test_rest_contract_create_readback_and_rollback(tmp_path, monkeypatch, board, legacy):
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    kb.init_db()
    projects = []
    with pdb.connect_closing() as conn:
        for name in ['SPM', 'Screen']:
            folder = tmp_path / name
            folder.mkdir()
            projects.append(pdb.create_project(conn, name=name, primary_path=str(folder)))
    if board:
        kb.create_board(board, name='Isolated')
    (home / 'config.yaml').write_text(
        'kanban:\n  dependency_contract_required: true\n  dependency_contract_legacy_mode: ' + legacy + '\n')
    plugin_file = Path(__file__).resolve().parents[3] / 'plugins/kanban/dashboard/plugin_api.py'
    spec = importlib.util.spec_from_file_location('fleet_contract_rest_test', plugin_file)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router, prefix='/api/plugins/kanban')
    suffix = '?board=' + board if board else ''
    base = '/api/plugins/kanban/tasks'

    def counts():
        with kbc.connect_closing(board=board) as conn:
            return tuple(conn.execute('select count(*) from ' + table).fetchone()[0]
                         for table in ['tasks', 'task_links', 'task_events'])

    with TestClient(app) as client:
        def scoped(project, workflow='delivery', parents=()):
            return ('```fleet-dependencies\n' + json.dumps(
                dict(project_id=project, workflow=workflow, parents=list(parents))) + '\n```')

        parent_response = client.post(base + suffix, json=dict(
            title='SPM interface', project_id=projects[0], workspace_kind='scratch',
            body=scoped(projects[0])))
        assert parent_response.status_code == 200, parent_response.text
        parent = parent_response.json()['task']['id']
        original = counts()
        payload = dict(title='Screen integration', project_id=projects[1],
                       workspace_kind='scratch', parents=[parent])
        response = client.post(base + suffix, json=payload)
        assert response.status_code == 400, response.text
        assert counts() == original
        edge = dict(task_id=parent, artifact='interface.json', use='consume interface')
        contract = dict(project_id=projects[1], workflow='screen-integration', parents=[edge])

        def body():
            return '```fleet-dependencies\n' + json.dumps(contract) + '\n```'

        payload['body'] = body()
        response = client.post(base + suffix, json=payload)
        assert response.status_code == 400, response.text
        assert counts() == original
        edge['cross_project_reason'] = 'Screen explicitly consumes the versioned SPM interface'
        payload['body'] = body()
        response = client.post(base + suffix, json=payload)
        assert response.status_code == 200, response.text
        child = response.json()['task']['id']
        response = client.get(base + '/' + child + suffix)
        assert response.status_code == 200
        with kbc.connect_closing(board=board) as conn:
            task = kb.get_task(conn, child)
            assert task.project_id == projects[1] and task.body == body()
            assert conn.execute('select parent_id,child_id from task_links').fetchall()[0][:] == (parent, child)
        accepted = counts()
        response = client.patch(base + '/' + child + suffix, json={'body': 'lost contract'})
        assert response.status_code == 400, response.text
        assert counts() == accepted
        response = client.patch(base + '/' + child + suffix, json={
            'body': 'lost contract', 'title': 'should not change', 'priority': 999})
        assert response.status_code == 400, response.text
        assert counts() == accepted
        with kbc.connect_closing(board=board) as conn:
            task = kb.get_task(conn, child)
            assert task.body == body() and task.title == payload['title'] and task.priority == 0
        contract['project_id'] = projects[0]
        payload.update(title='Same project followup', project_id=projects[0], body=body())
        assert client.post(base + suffix, json=payload).status_code == 200
        accepted = counts()
        payload['project_id'] = 'p_missing'
        assert client.post(base + suffix, json=payload).status_code == 400
        assert counts() == accepted

        standalone = dict(title='Scoped request', project_id=projects[0], body=scoped(projects[0]),
                          workspace_kind='scratch', idempotency_key='scoped-request')
        initial = client.post(base + suffix, json=standalone)
        assert initial.status_code == 200, initial.text
        accepted = counts()
        repeat = client.post(base + suffix, json=standalone)
        assert repeat.status_code == 200
        assert repeat.json()['task']['id'] == initial.json()['task']['id']
        assert counts() == accepted
        for rejected_project in (projects[1], 'p_missing', None, ''):
            response = client.post(base + suffix, json=dict(standalone, project_id=rejected_project))
            assert response.status_code == 400, response.text
            assert 'project' in response.json()['detail']
            assert counts() == accepted
        response = client.post(base + suffix, json=dict(standalone, project_id='p_missing',
                                                        idempotency_key=None))
        assert response.status_code == 400, response.text
        assert counts() == accepted

        def start(project):
            return client.post(base + suffix, json=dict(
                standalone, project_id=project, idempotency_key='concurrent-key')).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(start, projects)) == [200, 400]
        assert counts() == (accepted[0] + 1, accepted[1], accepted[2] + 1)

        def scoped(workflow):
            return '```fleet-dependencies\n' + json.dumps(dict(
                project_id=projects[0], workflow=workflow, parents=[])) + '\n```'

        delivery = dict(standalone, idempotency_key='delivery', body=scoped('implementation'))
        created = client.post(base + suffix, json=delivery)
        assert created.status_code == 200, created.text
        accepted = counts()
        repeat = client.post(base + suffix, json=delivery)
        assert repeat.json()['task']['id'] == created.json()['task']['id']
        for other_body in (scoped('verification'), ''):
            response = client.post(base + suffix, json=dict(delivery, body=other_body))
            assert response.status_code == 400, response.text
            detail = response.json()['detail']
            assert 'workflow' in detail or 'fleet-dependencies' in detail
            assert counts() == accepted

        bulk = client.post(base + '/bulk' + suffix, json=dict(
            ids=[parent, child, 'missing'], assignee='coding', priority=7))
        assert bulk.status_code == 200
        assert [entry['ok'] for entry in bulk.json()['results']] == [True, True, False]
        with kbc.connect_closing(board=board) as conn:
            readback = [kb.get_task(conn, tid) for tid in [parent, child]]
            assert [task.project_id for task in readback] == projects
            assert all(task.assignee == 'coding' and task.priority == 7 for task in readback)
            assert kb.parent_ids(conn, child) == [parent]
            assert readback[1].status == 'todo'
