import json
import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path

import pytest
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc



def register_ids(root, *ids):
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / 'projects.db')) as conn, conn:
        conn.execute('CREATE TABLE projects (id TEXT PRIMARY KEY)')
        conn.executemany('INSERT INTO projects VALUES (?)', [(project_id,) for project_id in ids])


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


def contract(parent, project='p', reason=None, artifact='candidate.json'):
    edge=dict(task_id=parent,artifact=artifact,use='consume declared output')
    if reason:edge['cross_project_reason']=reason
    return '```fleet-dependencies\n'+json.dumps(dict(project_id=project,workflow='delivery',parents=[edge]))+'\n```\n'


def test_native_create_and_link_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME',str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME',str(tmp_path))
    register_ids(tmp_path, "p", "q")
    kb.init_db()
    with kbc.connect_closing() as conn:
        parent=kb.create_task(conn,title='SPM')
        conn.execute('update tasks set project_id=? where id=?',('p',parent));conn.commit()
        with strict_policy(tmp_path):
            before=conn.execute('select count(*) from tasks').fetchone()[0]
            with pytest.raises(ValueError,match='identities'):
                kb.create_task(conn,title='screen',parents=[parent])
            assert conn.execute('select count(*) from tasks').fetchone()[0]==before
            assert conn.execute('select count(*) from task_links').fetchone()[0]==0
            child=kb.create_task(conn,title='screen')
            conn.execute('update tasks set project_id=? where id=?',('q',child));conn.commit()
            with pytest.raises(ValueError,match='fleet-dependencies'):
                kb.link_tasks(conn,parent,child)
            assert conn.execute('select status from tasks where id=?',(child,)).fetchone()[0]=='ready'
            conn.execute('update tasks set body=? where id=?',(contract(parent,'q'),child));conn.commit()
            with pytest.raises(ValueError,match='explicit reason'):
                kb.link_tasks(conn,parent,child)
            conn.execute('update tasks set body=? where id=?',(contract(parent,'q','consume SPM interface'),child));conn.commit()
            assert kb.link_tasks(conn,parent,child)
            assert conn.execute('select count(*) from task_links').fetchone()[0]==1

            old_body=conn.execute('select body from tasks where id=?',(child,)).fetchone()[0]
            event_count=conn.execute('select count(*) from task_events').fetchone()[0]
            with pytest.raises(ValueError,match='fleet-dependencies'):
                kb.edit_task(conn,child,body='remove dependency contract')
            assert conn.execute('select body from tasks where id=?',(child,)).fetchone()[0]==old_body
            assert conn.execute('select count(*) from task_events').fetchone()[0]==event_count
            assert kb.edit_task(conn,child,body='Updated brief\n'+old_body)
            conn.execute("update tasks set status='triage' where id=?",(child,));conn.commit()
            with pytest.raises(ValueError,match='fleet-dependencies'):
                kb.specify_triage_task(conn,child,body='invalid replacement')
            assert conn.execute('select status from tasks where id=?',(child,)).fetchone()[0]=='triage'
            assert 'Updated brief' in conn.execute('select body from tasks where id=?',(child,)).fetchone()[0]


def test_strict_decompose_refusal_rolls_back_whole_graph(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME',str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME',str(tmp_path))
    register_ids(tmp_path, "p")
    kb.init_db()
    from hermes_cli.kanban_db_graph import decompose_triage_task
    with kbc.connect_closing() as conn:
        root=kb.create_task(conn,title='triage',triage=True)
        conn.execute('update tasks set project_id=? where id=?',('p',root));conn.commit()
        with strict_policy(tmp_path):
            with pytest.raises(ValueError,match='fleet-dependencies'):
                decompose_triage_task(conn,root,root_assignee='default',children=[dict(title='part one')])
        assert conn.execute('select count(*) from tasks').fetchone()[0]==1
        assert conn.execute('select status from tasks where id=?',(root,)).fetchone()[0]=='triage'
        assert conn.execute('select count(*) from task_links').fetchone()[0]==0


@pytest.mark.parametrize('bad_input', [None, 'missing_use', 'undeclared_reference'])
def test_strict_decompose_declared_inputs(tmp_path, monkeypatch, bad_input):
    monkeypatch.setenv('HERMES_HOME',str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME',str(tmp_path))
    register_ids(tmp_path, "p")
    kb.init_db()
    from hermes_cli.kanban_db_graph import decompose_triage_task
    inputs=[dict(child_index=i,artifact=f'part-{i}.json',use='assemble final report') for i in range(2)]
    if bad_input=='missing_use':del inputs[1]['use']
    body='```fleet-dependencies\n'+json.dumps(dict(project_id='p',workflow='delivery',parents=[],decomposition_inputs=inputs))+'\n```\n'
    child_body=contract('@child:1' if bad_input=='undeclared_reference' else '@child:0', artifact='part-0.json')
    with kbc.connect_closing() as conn:
        root=kb.create_task(conn,title='delivery',body=body,triage=True)
        conn.execute('update tasks set project_id=? where id=?',('p',root));conn.commit()
        children=[dict(title='collect'),dict(title='analyze',body=child_body,parents=[0])]
        with strict_policy(tmp_path):
            if bad_input:
                with pytest.raises(ValueError):
                    decompose_triage_task(conn,root,root_assignee='default',children=children)
                assert conn.execute('select count(*) from tasks').fetchone()[0]==1
                assert conn.execute('select body from tasks where id=?',(root,)).fetchone()[0]==body
                assert conn.execute('select count(*) from task_links').fetchone()[0]==0
            else:
                ids=decompose_triage_task(conn,root,root_assignee='default',children=children)
                assert len(ids)==2
                assert conn.execute('select count(*) from task_links').fetchone()[0]==3
                assert {r[0] for r in conn.execute('select project_id from tasks')}=={'p'}
                assert '@child:' not in conn.execute('select body from tasks where id=?',(ids[1],)).fetchone()[0]


@pytest.mark.parametrize('named', [False, True])
def test_policy_follows_board_not_calling_profile(tmp_path, monkeypatch, named):
    from hermes_cli.kanban_dependency_contract.validation import enabled
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    kb.init_db()
    db=tmp_path/'kanban/boards/pilot/kanban.db' if named else tmp_path/'kanban.db'
    db.parent.mkdir(parents=True,exist_ok=True)
    # Policy resolution requires only the connection identity, not task schema.
    with closing(sqlite3.connect(db)) as conn:
        profile=tmp_path/'profiles/other'
        profile.mkdir(parents=True)
        (profile/'config.yaml').write_text('kanban:\n  dependency_contract_required: false\n')
        monkeypatch.setenv('HERMES_HOME',str(profile))
        with strict_policy(tmp_path):
            assert enabled(conn) is True
            (tmp_path/'config.yaml').write_text('kanban:\n  dependency_contract_required: "false"\n')
            with pytest.raises(ValueError,match='boolean'):
                enabled(conn)
        assert enabled(conn) is False



def test_unknown_project_link_and_context_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    kb.init_db()
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title='predecessor', assignee='worker')
        target = kb.create_task(conn, title='target', assignee='worker')
        body = contract(parent, 'moved-project')
        conn.execute("UPDATE tasks SET project_id='moved-project' WHERE id IN (?, ?)", (parent, target))
        conn.execute('UPDATE tasks SET body=? WHERE id=?', (body, target))
        conn.commit()
        with strict_policy(tmp_path):
            with pytest.raises(ValueError, match='projects must be registered'):
                kb.link_tasks(conn, parent, target)
            assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == 0
            assert kb.get_task(conn, target).status == 'ready'
        assert kb.link_tasks(conn, parent, target)
        assert kb.complete_task(conn, parent, summary='other_task_marker')
        with strict_policy(tmp_path):
            context = kb.build_worker_context(conn, target)
            assert 'other_task_marker' not in context
            assert 'External dependency: no verified artifact declaration.' in context
            assert 'Recent work by' not in context
        register_ids(tmp_path / 'profiles' / 'named', 'moved-project')
        with strict_policy(tmp_path):
            assert 'External artifact: candidate.json' in kb.build_worker_context(conn, target)



def test_followup_cannot_inherit_unregistered_project_from_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    kb.init_db()
    with kbc.connect_closing() as conn:
        source = kb.create_task(conn, title='source worktree')
        repo = tmp_path / 'project'
        conn.execute(
            "UPDATE tasks SET project_id=?,workspace_kind='worktree',workspace_path=? WHERE id=?",
            ('old-project', str(repo / '.worktrees' / source), source),
        )
        conn.commit()
        with strict_policy(tmp_path):
            with pytest.raises(ValueError, match='source task project is no longer registered'):
                kb.create_task(conn, title='followup', project_id='old-project', project_source_task_id=source)
            assert conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1
        register_ids(tmp_path / 'profiles' / 'named', 'old-project')
        with strict_policy(tmp_path):
            child = kb.create_task(conn, title='followup', project_id='old-project', project_source_task_id=source,
                                   body='```fleet-dependencies\n' + json.dumps(
                                       dict(project_id='old-project', workflow='delivery', parents=[])) + '\n```\n')
            assert kb.get_task(conn, child).project_id == 'old-project'


def test_fixed_workspace_binds_only_unique_exact_active_project_of_writer(tmp_path, monkeypatch):
    from hermes_cli import projects_db
    work = tmp_path / "workspace"
    work.mkdir()
    child = work / "nested"
    child.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(work, target_is_directory=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    with projects_db.connect_closing() as registry:
        project_id = projects_db.create_project(registry, name="Workspace", primary_path=str(work))
    kb.init_db()
    with kbc.connect_closing() as conn:
        def create(path, **extra):
            task_id = kb.create_task(conn, title="Fixed directory", workspace_kind="dir",
                                    workspace_path=str(path),
                                    body='```fleet-dependencies\n' + json.dumps(
                                        dict(project_id=project_id, workflow="delivery", parents=[])) + '\n```\n',
                                    **extra)
            return kb.get_task(conn, task_id)

        assert create(work).project_id is None
        with strict_policy(tmp_path):
            assert create(work).project_id == project_id
            task = create(alias)
            assert task.project_id == project_id
            assert task.workspace_kind == "dir"
            assert Path(task.workspace_path).resolve() == work
            assert create(child).project_id is None
            assert create(work, project_id="").project_id is None
            assert conn.execute("SELECT count(*) FROM task_links").fetchone()[0] == 0
            writer = tmp_path / "profiles" / "different"
            writer.mkdir(parents=True)
            monkeypatch.setenv("HERMES_HOME", str(writer))
            assert create(work).project_id is None
            monkeypatch.setenv("HERMES_HOME", str(tmp_path))
            with projects_db.connect_closing() as registry:
                projects_db.create_project(registry, name="Duplicate", primary_path=str(work), allow_duplicate_path=True)
            assert create(work).project_id is None


def scope_block(**contract_fields):
    return '```fleet-dependencies\n' + json.dumps(contract_fields) + '\n```\n'


def test_scope_contract_normalizes_declared_scope(tmp_path, monkeypatch):
    from hermes_cli.kanban_dependency_contract.validation import validate_scope_contract
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    register_ids(tmp_path, 'p', 'q')
    kb.init_db()
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title='parent')
        q_task = kb.create_task(conn, title='other project parent')
        conn.execute("UPDATE tasks SET project_id='p' WHERE id=?", (parent,))
        conn.execute("UPDATE tasks SET project_id='q' WHERE id=?", (q_task,))
        conn.commit()
        edge = dict(task_id=parent, artifact='candidate.json', use='consume declared output')
        with strict_policy(tmp_path):
            assert validate_scope_contract(
                conn, task_project_id='p', task_body=scope_block(project_id='p', workflow='release', parents=[edge]),
                parent_ids=[parent], writer_profile_ids={'p'}) == {
                    'project_id': 'p', 'workflow': 'release', 'parents': [parent]}
            assert validate_scope_contract(
                conn, task_project_id='p', task_body=scope_block(project_id='p', workflow='release', parents=[]),
                parent_ids=[], writer_profile_ids={'p'}) == {
                    'project_id': 'p', 'workflow': 'release', 'parents': []}
            cross = dict(edge, task_id=q_task, cross_project_reason='consume SPM interface')
            assert validate_scope_contract(
                conn, task_project_id='p', task_body=scope_block(project_id='p', workflow='release', parents=[cross]),
                parent_ids=[q_task], writer_profile_ids={'p', 'q'})['parents'] == [q_task]
            assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == 0


def test_scope_contract_rejects_before_write(tmp_path, monkeypatch):
    from hermes_cli.kanban_dependency_contract.validation import validate_scope_contract
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    register_ids(tmp_path, 'p', 'q')
    kb.init_db()
    with kbc.connect_closing() as conn:
        q_task = kb.create_task(conn, title='other project parent')
        conn.execute("UPDATE tasks SET project_id='q' WHERE id=?", (q_task,))
        conn.commit()

        def check(body, parent_ids, match, writer=None):
            writer = {'p', 'q'} if writer is None else writer
            before = conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0]
            with pytest.raises(ValueError, match=match):
                validate_scope_contract(conn, task_project_id='p', task_body=body,
                                        parent_ids=parent_ids, writer_profile_ids=writer)
            assert conn.execute('SELECT COUNT(*) FROM task_links').fetchone()[0] == before

        with strict_policy(tmp_path):
            check(scope_block(project_id='p', parents=[]), [], 'workflow')
            check(scope_block(project_id='q', workflow='release', parents=[]), [], 'project')
            check(scope_block(project_id='p', workflow='release', parents=None), [], 'parents')
            check(scope_block(project_id='p', workflow='release',
                              parents=[dict(task_id=q_task, artifact='a.json', use='u')]), [q_task],
                  '跨项目前置必须说明理由')
            check(scope_block(project_id='p', workflow='release',
                              parents=[dict(task_id=q_task, use='u', cross_project_reason='r')]), [q_task], 'artifact')
            check(scope_block(project_id='p', workflow='release',
                              parents=[dict(task_id=q_task, artifact='a.json', use='u', cross_project_reason='r')]),
                  ['t_missing'], 'does not exist')
            check(scope_block(project_id='p', workflow='release', parents=[]), [], 'registered', writer=set())


def test_registry_ids_follow_the_shared_store(tmp_path, monkeypatch):
    from hermes_cli import projects_db
    from hermes_cli.kanban_dependency_contract.validation import registered_project_ids
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    kb.init_db()
    other = tmp_path / 'profiles' / 'other'
    other.mkdir(parents=True)
    with projects_db.connect_closing(db_path=other / 'projects.db') as conn:  # that Profile's pre-sharing file
        kept = projects_db.create_project(conn, name='Kept')
        gone = projects_db.create_project(conn, name='Gone')
    with kbc.connect_closing() as conn:
        assert registered_project_ids(conn) == {kept, gone}  # no shared store yet: the file itself counts
        monkeypatch.setenv('HERMES_HOME', str(other))
        with projects_db.connect_closing():  # the Profile opens the host store once: its file is imported, kept
            pass
        assert registered_project_ids(conn) == {kept, gone}
        with projects_db.connect_closing() as store:
            projects_db.delete_project(store, gone)
        assert registered_project_ids(conn) == {kept}  # the imported file no longer vouches for it
        assert (other / 'projects.db').is_file()
