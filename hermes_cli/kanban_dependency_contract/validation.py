"""Opt-in dependency contract validation inside the native write transaction."""
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


def _board_owner_home(conn):
    databases = conn.execute('PRAGMA database_list').fetchall()
    main = next((row[2] for row in databases if row[1] == 'main'), '')
    if not main:
        raise ValueError('dependency policy needs an explicit persistent board database')
    db = Path(main).resolve()
    root = db.parent
    if root.parent.name == 'boards' and root.parent.parent.name == 'kanban':
        root = root.parent.parent.parent
    return root


def _imported_profiles(conn):
    """Named Profiles whose pre-sharing projects.db the host's shared store has imported already."""
    shared = _board_owner_home(conn) / 'projects.db'
    try:
        with closing(sqlite3.connect(shared.as_uri() + '?mode=ro', uri=True, timeout=0.5)) as store:
            return {row[0].split(':', 1)[1] for row in store.execute(
                "SELECT key FROM project_meta WHERE key LIKE 'migrated_profile:%'")}
    except sqlite3.Error:
        return set()


def registered_project_ids(conn):
    """Confirm native IDs from the host's registries, read-only.

    Since v1.0.8 every Profile of the host shares <root>/projects.db and imports a named Profile's
    older <root>/profiles/<name>/projects.db once, keeping the file. That file counts only until
    then: afterwards it would keep vouching for projects deleted from the shared store."""
    root = _board_owner_home(conn)
    imported = _imported_profiles(conn)
    registries = [root / 'projects.db', *(path for path in (root / 'profiles').glob('*/projects.db')
                                          if path.parent.name not in imported)]
    registered = set()
    for path in registries:
        if not path.is_file():
            continue
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.5)) as registry:
                registered.update(row[0] for row in registry.execute('SELECT id FROM projects'))
        except sqlite3.Error:
            continue
    return registered


def policy(conn):
    from hermes_cli.config import require_readable_config_before_write
    root = _board_owner_home(conn)
    # The persisted board owner's policy is authoritative, not a caller profile
    # overlay or a frozen worker snapshot. Explicit path also fails closed on bad YAML.
    config = require_readable_config_before_write(root / 'config.yaml')
    kanban = config.get('kanban') or {}
    if not isinstance(kanban, dict):
        raise ValueError('kanban configuration must be a mapping')
    policy = kanban.get('dependency_contract_required', False)
    if not isinstance(policy, bool):
        raise ValueError('kanban.dependency_contract_required must be boolean')
    legacy = kanban.get('dependency_contract_legacy_mode', 'strict')
    if legacy not in ('strict', 'preserve'):
        raise ValueError('dependency_contract_legacy_mode must be strict or preserve')
    return policy, legacy


def enabled(conn):
    return policy(conn)[0]


def validate_edge(conn, parent_id, child_id, *, body_overrides=None):
    if not enabled(conn):
        return False
    rows = {r['id']: r for r in conn.execute(
        'SELECT id, project_id, body FROM tasks WHERE id IN (?,?)', (parent_id, child_id))}
    if len(rows) != 2 or parent_id == child_id:
        raise ValueError('dependency endpoints must exist and differ')
    parent, child = rows[parent_id], rows[child_id]
    dependency_input(parent_id, parent["project_id"], child["project_id"],
                     (body_overrides or {}).get(child_id, child["body"]))
    if not {parent["project_id"], child["project_id"]} <= registered_project_ids(conn):
        raise ValueError('dependency projects must be registered')
    return True


def dependency_input(parent_id, parent_project, child_project, body):
    """Return the declared input after validating the native dependency contract."""
    if not parent_project or not child_project:
        raise ValueError('dependency requires explicit project identities')
    contract = read_contract(body)
    if not isinstance(contract, dict) or contract.get('project_id') != child_project:
        raise ValueError('dependency contract project does not match stored child')
    if not isinstance(contract.get('workflow'), str) or not contract['workflow'].strip():
        raise ValueError('dependency contract needs workflow')
    edges = contract.get('parents')
    if not isinstance(edges, list):
        raise ValueError('dependency contract parents must be a list')
    seen = set()
    selected = None
    for edge in edges:
        if not isinstance(edge, dict):
            raise ValueError('invalid dependency input')
        for key in ('task_id', 'artifact', 'use'):
            if not isinstance(edge.get(key), str) or not edge[key].strip():
                raise ValueError('dependency input missing ' + key)
        if edge['task_id'] in seen:
            raise ValueError('duplicate dependency input')
        seen.add(edge['task_id'])
        if edge['task_id'] == parent_id:
            selected = edge
    if selected is None:
        raise ValueError('parent not declared in dependency contract')
    if parent_project != child_project and (
        not isinstance(selected.get('cross_project_reason'), str)
        or not selected['cross_project_reason'].strip()
    ):
        raise ValueError('cross-project dependency needs explicit reason')
    return selected


def validate_task_edges(conn, task_id, *, body_override=None):
    """Recheck both directions after a task body edit, within the same txn."""
    required, legacy = policy(conn)
    if not required:
        return
    # The native edge bit survives edits and cannot be confused by rowid reuse.
    restriction = ' AND contract_required=1' if legacy == 'preserve' else ''
    edges = conn.execute(
        'SELECT parent_id, child_id FROM task_links WHERE (parent_id=? OR child_id=?)' + restriction,
        (task_id, task_id)).fetchall()
    for edge in edges:
        validate_edge(conn, edge['parent_id'], edge['child_id'],
                      body_overrides={task_id: body_override} if body_override is not None else None)


PATTERN = r'(?ms)^```fleet-dependencies\s*\n(.*?)^```\s*$'


def read_contract(body):
    matches = list(re.finditer(PATTERN, body or ''))
    if len(matches) != 1:
        raise ValueError('child must contain one fleet-dependencies JSON contract')
    contract = json.loads(matches[0].group(1))
    if not isinstance(contract, dict):
        raise ValueError('dependency contract must be an object')
    return contract


def task_workflow(body, project_id):
    """Read a workflow only from a contract matching the native project."""
    if not project_id:
        return None
    try:
        contract = read_contract(body)
    except (ValueError, RecursionError):
        return None
    value = contract.get('workflow')
    return value if contract.get('project_id') == project_id and isinstance(value, str) and value.strip() else None


def _contract_block(contract):
    return '```fleet-dependencies\n' + json.dumps(contract) + '\n```\n'


def replace_contract(body, contract):
    return re.sub(PATTERN, lambda _: _contract_block(contract), body)


def decomposition_plan(project_id, body):
    """Read the leader's declared outputs before spending an auxiliary call."""
    if not project_id:
        raise ValueError('dependency requires explicit project identities')
    contract = read_contract(body)
    if contract.get('project_id') != project_id:
        raise ValueError('decomposition contract project does not match root')
    if not isinstance(contract.get('workflow'), str) or not contract['workflow'].strip():
        raise ValueError('decomposition contract needs workflow')
    if not isinstance(contract.get('parents'), list):
        raise ValueError('root contract parents must be a list')
    inputs = contract.get('decomposition_inputs')
    if not isinstance(inputs, list) or not inputs:
        raise ValueError('root needs declared decomposition inputs')
    mapped = {}
    for edge in inputs:
        if not isinstance(edge, dict) or type(edge.get('child_index')) is not int:
            raise ValueError('decomposition input needs child_index')
        idx = edge['child_index']
        if idx < 0 or idx >= len(inputs) or idx in mapped:
            raise ValueError('invalid or duplicate decomposition child index')
        for key in ('artifact', 'use'):
            if not isinstance(edge.get(key), str) or not edge[key].strip():
                raise ValueError('decomposition input missing ' + key)
        mapped[idx] = edge
    return contract, mapped


def prepare_decomposition(conn, root_id, child_ids, children):
    """Resolve declared child indices inside the existing atomic fan-out txn."""
    if not enabled(conn):
        return
    root = conn.execute('SELECT project_id,body FROM tasks WHERE id=?', (root_id,)).fetchone()
    contract, mapped = decomposition_plan(root['project_id'], root['body'])
    if len(mapped) != len(child_ids):
        raise ValueError('root needs one decomposition input per child')
    for idx, child_id in enumerate(child_ids):
        declaration = mapped[idx]
        contract['parents'].append(dict(task_id=child_id, artifact=declaration['artifact'],
                                        use=declaration['use']))
    conn.execute('UPDATE tasks SET body=? WHERE id=?', (replace_contract(root['body'], contract), root_id))
    for idx, child_id in enumerate(child_ids):
        body = children[idx].get('body') or ''
        parents = children[idx].get('parents') or []
        if parents or re.search(PATTERN, body):
            child_contract = read_contract(body)
            if child_contract.get('project_id') != root['project_id']:
                raise ValueError('decomposed child contract project must match root')
            if child_contract.get('workflow') != contract['workflow']:
                raise ValueError('decomposed child contract workflow must match root')
            edges = child_contract.get('parents')
            if not isinstance(edges, list):
                raise ValueError('child contract parents must be a list')
            expected = {f'@child:{parent_idx}': parent_idx for parent_idx in parents}
            for edge in edges:
                if not isinstance(edge, dict) or not isinstance(edge.get('task_id'), str):
                    raise ValueError('invalid decomposition dependency input')
                parent_idx = expected.pop(edge['task_id'], None)
                if parent_idx is None:
                    raise ValueError('child contract reference not in declared graph')
                if edge.get('artifact') != mapped[parent_idx]['artifact']:
                    raise ValueError('child contract artifact does not match declared output')
                edge['task_id'] = child_ids[parent_idx]
            if expected:
                raise ValueError('child contract missing a declared graph reference')
            body = replace_contract(body, child_contract)
        else:
            body += '\n\n' + _contract_block(dict(project_id=root['project_id'],
                                                  workflow=contract['workflow'], parents=[]))
        conn.execute('UPDATE tasks SET project_id=?,body=? WHERE id=?',
                     (root['project_id'], body, child_id))


def validate_scope_contract(conn, *, task_project_id, task_body, parent_ids, writer_profile_ids):
    """Return normalized workflow/parents or raise ValueError before any write."""
    if not enabled(conn):
        return None
    contract = read_contract(task_body)
    project_id = contract.get('project_id')
    if not isinstance(project_id, str) or project_id != task_project_id:
        raise ValueError('dependency contract project does not match task project')
    workflow = contract.get('workflow')
    if not isinstance(workflow, str) or not workflow.strip():
        raise ValueError('dependency contract needs workflow')
    edges = contract.get('parents')
    if not isinstance(edges, list):
        raise ValueError('dependency contract parents must be a list')
    declared = {}
    for edge in edges:
        if not isinstance(edge, dict):
            raise ValueError('invalid dependency input')
        for key in ('task_id', 'artifact', 'use'):
            if not isinstance(edge.get(key), str) or not edge[key].strip():
                raise ValueError('dependency input missing ' + key)
        if edge['task_id'] in declared:
            raise ValueError('duplicate dependency input')
        declared[edge['task_id']] = edge
    requested = list(parent_ids)
    if len(set(requested)) != len(requested):
        raise ValueError('duplicate parent ids')
    if project_id not in writer_profile_ids:
        raise ValueError('task project must be registered by the writing profile')
    registered = registered_project_ids(conn)
    for parent_id in requested:
        row = conn.execute('SELECT project_id FROM tasks WHERE id=?', (parent_id,)).fetchone()
        if row is None:
            raise ValueError('parent task does not exist: ' + parent_id)
        parent_project = row['project_id']
        if not parent_project or parent_project not in registered:
            raise ValueError('dependency projects must be registered')
        edge = declared.get(parent_id)
        if parent_project != project_id and (
            edge is None or not isinstance(edge.get('cross_project_reason'), str)
            or not edge['cross_project_reason'].strip()
        ):
            raise ValueError('跨项目前置必须说明理由')
    if set(requested) != set(declared):
        raise ValueError('parents must match the declared dependency contract')
    return {'project_id': project_id, 'workflow': workflow, 'parents': requested}
