"""Exercise the gateway's triage path with the real DB and an offline aux stub."""
import json
from pathlib import Path

import pytest

from gateway.kanban_watchers_dispatcher import _KanbanDispatcher
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_decompose as decomp
from hermes_cli import projects_db as pdb
from hermes_cli.kanban_dependency_contract.validation import read_contract


def body(contract):
    return "Original instructions\n\n```fleet-dependencies\n" + json.dumps(contract) + "\n```\n"


@pytest.mark.parametrize("board", [None, "isolated"])
@pytest.mark.parametrize("case", ["no_project", "stale_project", "no_plan", "accepted", "wrong_artifact",
                                  "child_no_project", "child_no_workflow", "bad_json", "single", "transient",
                                  "edited"])
def test_gateway_decompose_preserves_scope(tmp_path, monkeypatch, board, case):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    (home / "config.yaml").write_text(
        "kanban:\n  dependency_contract_required: true\n  dependency_contract_legacy_mode: preserve\n"
    )
    kb.init_db()
    if board:
        kb.create_board(board, name="Isolated")
    with pdb.connect_closing() as conn:
        project_id = pdb.create_project(conn, name="SPM", primary_path=str(tmp_path))
    if case == "no_project":
        project_id = None
    contract = dict(project_id=project_id, workflow="delivery", parents=[], decomposition_inputs=[
        dict(child_index=0, artifact="spec.md", use="validate specification"),
        dict(child_index=1, artifact="review.md", use="consolidate review"),
    ])
    root_body = "Original triage" if case in {"no_plan", "no_project"} else body(contract)
    child_contract = dict(project_id=project_id, workflow="delivery", parents=[
        dict(task_id="@child:0", artifact="other.md" if case == "wrong_artifact" else "spec.md",
             use="review specification")
    ])
    if case == "child_no_project":
        child_contract.pop("project_id")
    if case == "child_no_workflow":
        child_contract.pop("workflow")
    response = json.dumps({"fanout": True, "tasks": [
        {"title": "Produce specification", "body": "Save spec.md", "parents": []},
        {"title": "Review specification", "body": body(child_contract), "parents": [0]},
    ]})
    if case == "bad_json":
        response = "not a JSON object"
    if case == "single":
        response = json.dumps({"fanout": False, "body": "Would replace authoritative contract"})
    calls = []

    def aux(*args, **kwargs):
        calls.append(kwargs)
        if case == "edited":
            with kbc.connect_closing() as other:
                assert kb.edit_task(other, tid, body="Updated by the leader")
        return (None, "aux temporarily unavailable") if case == "transient" else (response, "")

    monkeypatch.setattr(decomp, "_call_aux", aux)
    with kb.scoped_current_board(board or "default"), kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="Original task", body=root_body, triage=True,
                             project_id=project_id, workspace_kind="scratch", board=board,
                             assignee="coding" if case == "no_plan" else None)
        if case == "stale_project":
            with pdb.connect_closing() as registry:
                registry.execute("DELETE FROM projects WHERE id=?", (project_id,))
                registry.commit()
        slug = board or "default"
        assert _KanbanDispatcher._decompose_one(decomp, slug, tid) == (case not in {"transient", "edited"})
        root = kb.get_task(conn, tid)
        edges = conn.execute("SELECT parent_id, child_id, contract_required FROM task_links").fetchall()
        if case == "accepted":
            assert root.status == "todo"
            assert len(edges) == 3 and {edge[2] for edge in edges} == {1}
            assert {row[0] for row in conn.execute("SELECT project_id FROM tasks")} == {project_id}
            assert "@child:" not in "".join(row[0] for row in conn.execute("SELECT body FROM tasks"))
            assert len(kb.parent_ids(conn, tid)) == 2
            producer = conn.execute("SELECT body FROM tasks WHERE title=?", ("Produce specification",)).fetchone()[0]
            assert producer.startswith("Save spec.md")
            assert read_contract(producer) == dict(project_id=project_id, workflow="delivery", parents=[])
        else:
            assert root.body == ("Updated by the leader" if case == "edited" else root_body)
            assert root.title == "Original task"
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
            assert not edges
            if case in {"transient", "edited"}:
                assert root.status == "triage"
                assert tid in decomp.list_triage_ids()
            else:
                assert root.status == "ready"
                assert root.assignee == ("coding" if case == "no_plan" else "default")
                event = next(e for e in kb.list_events(conn, tid) if e.kind == "specified")
                assert event.payload["decomposition_note"]
                assert tid not in decomp.list_triage_ids()
                assert _KanbanDispatcher._decompose_one(decomp, slug, tid) == 0
        assert len(calls) == (0 if case in {"no_project", "no_plan", "stale_project"} else 1)
        if calls:
            assert "Declared plan:" in calls[0]["user"] and "@child:<index>" in calls[0]["system"]
