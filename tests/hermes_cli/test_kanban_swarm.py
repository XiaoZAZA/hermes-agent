import json
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_swarm import (
    SwarmWorkerSpec,
    create_swarm,
    latest_blackboard,
    post_blackboard_update,
)


def test_create_swarm_builds_parallel_workers_verifier_and_synthesizer(tmp_path):
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        created = create_swarm(
            conn,
            goal="Map the target market and produce a decision memo.",
            workers=[
                SwarmWorkerSpec(profile="researcher-a", title="Market scan", body="Find competitors"),
                SwarmWorkerSpec(profile="researcher-b", title="Customer scan", body="Find customer pains"),
            ],
            verifier_assignee="reviewer",
            synthesizer_assignee="writer",
            tenant="intel",
            created_by="orchestrator",
        )

        root = kb.get_task(conn, created.root_id)
        workers = [kb.get_task(conn, tid) for tid in created.worker_ids]
        verifier = kb.get_task(conn, created.verifier_id)
        synthesizer = kb.get_task(conn, created.synthesizer_id)

        assert root is not None
        assert all(task is not None for task in workers)
        workers = [task for task in workers if task is not None]
        assert verifier is not None
        assert synthesizer is not None
        assert root.status == "done"
        assert root.assignee == "orchestrator"
        assert [task.status for task in workers] == ["ready", "ready"]
        assert [task.assignee for task in workers] == ["researcher-a", "researcher-b"]
        assert verifier.status == "todo"
        assert synthesizer.status == "todo"
        assert set(kb.parent_ids(conn, created.verifier_id)) == set(created.worker_ids)
        assert kb.parent_ids(conn, created.synthesizer_id) == [created.verifier_id]
        assert all(created.root_id in (task.body or "") for task in workers)
    finally:
        conn.close()


def test_create_swarm_graph_is_atomic_and_rolls_back_partial_build(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    db_path = tmp_path / "kanban.db"
    writer = kbc.connect(db_path)
    reader = kbc.connect(db_path)
    original_create = kb.create_task
    calls = 0

    def observed_create(*args, **kwargs):
        nonlocal calls
        calls += 1
        task_id = original_create(*args, **kwargs)
        if calls == 1:
            # Releasing the nested create_task savepoint must not expose the
            # root before the whole graph's outer transaction commits.
            visible = reader.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            assert visible == 0
        if calls == 3:
            raise RuntimeError("synthetic graph-construction failure")
        return task_id

    monkeypatch.setattr(kb, "create_task", observed_create)
    try:
        with pytest.raises(RuntimeError, match="synthetic graph-construction failure"):
            create_swarm(
                writer,
                goal="Build atomically",
                workers=[
                    SwarmWorkerSpec(profile="worker-a", title="A", body="A"),
                    SwarmWorkerSpec(profile="worker-b", title="B", body="B"),
                ],
                verifier_assignee="reviewer",
                synthesizer_assignee="writer",
            )
        assert writer.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert reader.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0

        monkeypatch.setattr(kb, "create_task", original_create)
        import hermes_cli.kanban_swarm as ks

        original_activate = ks._activate_root_inline
        monkeypatch.setattr(
            ks, "_activate_root_inline", lambda *args, **kwargs: False
        )
        with pytest.raises(RuntimeError, match="could not activate"):
            create_swarm(
                writer,
                goal="Fail activation atomically",
                workers=[
                    SwarmWorkerSpec(profile="worker-a", title="A", body="A"),
                ],
                verifier_assignee="reviewer",
                synthesizer_assignee="writer",
            )
        assert writer.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert reader.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0

        hooks: list[tuple[str, bool]] = []
        monkeypatch.setattr(ks, "_activate_root_inline", original_activate)
        monkeypatch.setattr(
            kb,
            "_fire_kanban_lifecycle_hook",
            lambda event, *_args, **_kwargs: hooks.append(
                (event, writer.in_transaction)
            ),
        )
        create_swarm(
            writer,
            goal="Commit before lifecycle hook",
            workers=[SwarmWorkerSpec(profile="worker-a", title="A", body="A")],
            verifier_assignee="reviewer",
            synthesizer_assignee="writer",
        )
        assert hooks == [("kanban_task_completed", False)]
    finally:
        reader.close()
        writer.close()


def test_plain_write_txn_nesting_raises_and_allow_nested_composes(tmp_path):
    """B1 regression: nesting is explicit opt-in, never silent.

    Plain ``write_txn`` inside an open transaction must raise loudly (the
    historical invariant). ``allow_nested=True`` composes via a savepoint,
    and an outer rollback discards the inner work without any post-commit
    side effects having fired (the workspace directory survives).
    """
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        workspace = tmp_path / "scratch-ws"
        workspace.mkdir()
        tid = kb.create_task(conn, title="ws task", assignee="worker")
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET workspace_path = ? WHERE id = ?",
                (str(workspace), tid),
            )

        # 1) Plain nesting raises loudly.
        with pytest.raises(RuntimeError, match="already inside a transaction"):
            with kb.write_txn(conn):
                with kb.write_txn(conn):
                    pass
        assert not conn.in_transaction

        # 2) allow_nested composes; outer rollback discards inner work
        #    and no side effects (workspace cleanup) fired meanwhile.
        with pytest.raises(RuntimeError, match="outer failure"):
            with kb.write_txn(conn):
                with kb.write_txn(conn, allow_nested=True):
                    conn.execute(
                        "UPDATE tasks SET status = 'done' WHERE id = ?", (tid,)
                    )
                    kb._append_event(conn, tid, "completed", {"result_len": 0})
                # Inner savepoint released, but the outer txn now fails.
                raise RuntimeError("outer failure")
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.status == "ready"  # inner 'done' flip was discarded
        assert not any(
            e.kind == "completed" for e in kb.list_events(conn, tid)
        )
        assert workspace.is_dir()  # no _cleanup_workspace side effect fired
    finally:
        conn.close()


def test_swarm_blackboard_merges_structured_updates(tmp_path):
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        created = create_swarm(
            conn,
            goal="Collect evidence.",
            workers=[SwarmWorkerSpec(profile="researcher", title="Evidence", body="Find proof")],
            verifier_assignee="reviewer",
            synthesizer_assignee="writer",
        )

        post_blackboard_update(
            conn,
            created.root_id,
            author="researcher",
            key="sources",
            value=["https://example.com/a"],
        )
        post_blackboard_update(
            conn,
            created.root_id,
            author="reviewer",
            key="risks",
            value={"missing_primary_source": True},
        )

        board = latest_blackboard(conn, created.root_id)
        assert board["sources"] == ["https://example.com/a"]
        assert board["risks"] == {"missing_primary_source": True}
        assert board["_authors"]["sources"] == "researcher"
    finally:
        conn.close()


def test_swarm_verifier_and_synthesis_are_dependency_gated(tmp_path):
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        created = create_swarm(
            conn,
            goal="Research two branches then verify and synthesize.",
            workers=[
                SwarmWorkerSpec(profile="a", title="Branch A", body="A"),
                SwarmWorkerSpec(profile="b", title="Branch B", body="B"),
            ],
            verifier_assignee="reviewer",
            synthesizer_assignee="writer",
        )

        kb.complete_task(
            conn,
            created.worker_ids[0],
            summary="A done",
            metadata={"confidence": 0.8},
        )
        kb.recompute_ready(conn)
        verifier = kb.get_task(conn, created.verifier_id)
        synthesizer = kb.get_task(conn, created.synthesizer_id)
        assert verifier is not None
        assert synthesizer is not None
        assert verifier.status == "todo"
        assert synthesizer.status == "todo"

        kb.complete_task(conn, created.worker_ids[1], summary="B done")
        kb.recompute_ready(conn)
        verifier = kb.get_task(conn, created.verifier_id)
        synthesizer = kb.get_task(conn, created.synthesizer_id)
        assert verifier is not None
        assert synthesizer is not None
        assert verifier.status == "ready"
        assert synthesizer.status == "todo"

        kb.complete_task(
            conn,
            created.verifier_id,
            summary="Verified both branches",
            metadata={"gate": "pass"},
        )
        kb.recompute_ready(conn)
        synthesizer = kb.get_task(conn, created.synthesizer_id)
        assert synthesizer is not None
        assert synthesizer.status == "ready"
    finally:
        conn.close()


@pytest.mark.parametrize("legacy", ["strict", "preserve"])
def test_scoped_swarm_passes_native_contract_gate_and_reassigns(tmp_path, monkeypatch, legacy):
    from hermes_cli import projects_db
    from hermes_cli.kanban_dependency_contract.validation import read_contract

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text(
        f"kanban:\n  dependency_contract_required: true\n  dependency_contract_legacy_mode: {legacy}\n"
    )
    with projects_db.connect_closing() as registry:
        project = projects_db.create_project(registry, name="Alpha", primary_path=str(tmp_path))
        other = projects_db.create_project(registry, name="Beta")
    with kbc.connect_closing(home / "kanban.db") as conn:
        args = dict(goal="Verify and synthesize Alpha", workers=[
            SwarmWorkerSpec(profile="a", title="Branch A", body="A"),
            SwarmWorkerSpec(profile="b", title="Branch B", body="B"),
        ], verifier_assignee="reviewer", synthesizer_assignee="writer", idempotency_key="alpha")
        with pytest.raises(ValueError, match="registered project ID"):
            create_swarm(conn, **args)
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        created = create_swarm(conn, **args, project_id=project, workflow="delivery")
        assert create_swarm(conn, **args, project_id=project, workflow="delivery") == created
        with pytest.raises(ValueError, match="another project scope"):
            create_swarm(conn, **args, project_id=other, workflow="delivery")
        with pytest.raises(ValueError, match="another workflow"):
            create_swarm(conn, **args, project_id=project, workflow="other")
        members = [created.root_id, *created.worker_ids, created.verifier_id, created.synthesizer_id]
        assert {t.id for t in kb.list_tasks(conn)} == set(members)
        for task_id in members:
            task = kb.get_task(conn, task_id)
            contract = read_contract(task.body)
            assert task.project_id == contract["project_id"] == project
            assert contract["workflow"] == "delivery"
            assert {edge["task_id"] for edge in contract["parents"]} == set(kb.parent_ids(conn, task_id))
        assert {row[0] for row in conn.execute("SELECT contract_required FROM task_links")} == {1}
        first, second = created.worker_ids
        kb.complete_task(conn, first, summary="A done")
        assert kb.get_task(conn, created.verifier_id).status == "todo"
        assert kb.reassign_task(conn, second, "other-profile")
        assert kb.get_task(conn, second).project_id == project
        continued = kb.get_task(conn, second)
        assert continued.id == second and continued.workspace_path.endswith(f"/.worktrees/{second}")
        with monkeypatch.context() as other_profile:
            secondary = home / "profiles" / "other-profile"
            secondary.mkdir(parents=True)
            other_profile.setenv("HERMES_HOME", str(secondary))
            with projects_db.connect_closing() as other_registry:
                assert projects_db.get_project(other_registry, project) is None
            successor = kb.create_task(conn, title="Isolated follow-up", project_id=project,
                                       project_source_task_id=continued.id,
                                       body="```fleet-dependencies\n" + json.dumps(
                                           dict(project_id=project, workflow="delivery", parents=[])) + "\n```\n")
            followup = kb.get_task(conn, successor)
            assert followup.project_id == project
            assert followup.workspace_path.endswith(f"/.worktrees/{successor}")
            assert followup.workspace_path != continued.workspace_path
        kb.complete_task(conn, second, summary="B done", metadata={"artifact": "branch-b"})
        kb.recompute_ready(conn)
        assert kb.get_task(conn, created.verifier_id).status == "ready"
        assert kb.get_task(conn, created.synthesizer_id).status == "todo"
        kb.complete_task(conn, created.verifier_id, summary="Verified", metadata={"gate": "pass"})
        kb.recompute_ready(conn)
        assert kb.get_task(conn, created.synthesizer_id).status == "ready"


def test_worker_history_omits_other_projects_and_workflows(tmp_path, monkeypatch):
    import json
    from hermes_cli import projects_db

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    with projects_db.connect_closing() as registry:
        a = projects_db.create_project(registry, name="Context A")
        b = projects_db.create_project(registry, name="Context B")
    (home / "config.yaml").write_text("kanban:\n  dependency_contract_required: true\n")
    with kbc.connect_closing(home / "kanban.db") as conn:
        def card(title, project, workflow, assignee="worker"):
            body = "```fleet-dependencies\n" + json.dumps(dict(
                project_id=project, workflow=workflow, parents=[])) + "\n```"
            return kb.create_task(conn, title=title, body=body, project_id=project, assignee=assignee)
        for title, project, workflow in [
            ("same_scope_marker", a, "one"), ("other_workflow_marker", a, "two"),
            ("other_project_marker", b, "one"), ("unknown_project_marker", None, "one"),
        ]:
            assert kb.complete_task(conn, card(title, project, workflow), summary=title)
        target = card("target", a, "one", "initial")
        assert kb.reassign_task(conn, target, "worker")
        context = kb.build_worker_context(conn, target)
        assert "same_scope_marker" in context
        assert not any(marker in context for marker in [
            "other_workflow_marker", "other_project_marker", "unknown_project_marker",
        ])
        unknown = card("unregistered target", None, "one")
        assert "Recent work by" not in kb.build_worker_context(conn, unknown)


def test_external_parent_context_contains_only_declared_handoff(tmp_path, monkeypatch):
    import json
    from hermes_cli import projects_db

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    with projects_db.connect_closing() as registry:
        a = projects_db.create_project(registry, name="Source A")
        b = projects_db.create_project(registry, name="Consumer B")
    config = home / "config.yaml"
    with kbc.connect_closing(home / "kanban.db") as conn:
        def card(title, project_id, parents=(), declarations=()):
            body = "```fleet-dependencies\n" + json.dumps(dict(
                project_id=project_id, workflow="delivery", parents=list(declarations))) + "\n```"
            return kb.create_task(conn, title=title, project_id=project_id, body=body, parents=parents)
        legacy = card("Legacy source", a)
        legacy_child = card("Legacy consumer", b, parents=[legacy])
        config.write_text("kanban:\n  dependency_contract_required: true\n"
                          "  dependency_contract_legacy_mode: preserve\n")
        source = card("Source", a)
        sibling = card("Sibling", b)
        target = card("Target", b, parents=[source, sibling], declarations=[
            dict(task_id=source, artifact="/tmp/interface.json", use="read public interface",
                 cross_project_reason="consume registered output"),
            dict(task_id=sibling, artifact="work summary", use="combine same-group output"),
        ])
        assert kb.get_task(conn, target).status == "todo"
        assert kb.complete_task(conn, source, summary="out_of_scope_summary_marker",
                                metadata={"other": "out_of_scope_metadata_marker"})
        assert kb.get_task(conn, target).status == "todo"
        assert kb.complete_task(conn, sibling, summary="in_scope_summary_marker")
        assert kb.get_task(conn, target).status == "ready"
        context = kb.build_worker_context(conn, target)
        assert "External artifact: /tmp/interface.json" in context
        assert "Intended use: read public interface" in context
        assert "in_scope_summary_marker" in context
        assert "out_of_scope_summary_marker" not in context
        assert "out_of_scope_metadata_marker" not in context
        assert kb.complete_task(conn, legacy, summary="legacy_unscoped_marker")
        assert kb.get_task(conn, legacy_child).status == "ready"
        legacy_context = kb.build_worker_context(conn, legacy_child)
        assert "External dependency: no verified artifact declaration." in legacy_context
        assert "legacy_unscoped_marker" not in legacy_context
