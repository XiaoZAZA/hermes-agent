"""A card pinning skills its assignee's profile lacks is refused at create time and parked, not
crashed, at dispatch (t_46099a95: ``kanban_skills_unavailable`` burned the dispatcher's retries)."""
import json
import sys
import types

from gateway import session_kanban
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.turn_exit import turn_exit_code
from tools.kanban_tools import _handle_create


def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    monkeypatch.delenv("HERMES_KANBAN_TURN_RECOVERY", raising=False)


def _skill(home, name):
    (home / "skills" / name).mkdir(parents=True)
    (home / "skills" / name / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Use when testing {name}.\n---\n\n# {name}\n", encoding="utf-8")


class _Agent:
    session_id = "s1"

    def __init__(self):
        self.calls = []

    def run_conversation(self, message, conversation_history=None, turn_author=None):
        self.calls.append(message)
        return {"completed": True, "final_response": "done"}


def _claimed_card(skills):
    kb.init_db()
    path = kb.kanban_db_path()
    with connect_closing(path) as conn:
        task_id = kb.create_task(conn, title="k1", assignee="default", skills=list(skills))
        task = kb.claim_task(conn, task_id, claimer="private-host:owner")
        assert task is not None
    context = {"db": str(path), "task_id": task_id, "run_id": task.current_run_id,
               "claim_lock": task.claim_lock, "skills": list(skills), "context": "",
               "goal_mode": False, "goal_text": "g", "goal_max_turns": 2}
    return path, task_id, context


def _no_gateway_bootstrap(monkeypatch):
    # Importing gateway.run runs hermes_bootstrap, which reads the payload manifest above the
    # checkout root: absent in a worktree, but the REAL home when the checkout is ~/.hermes/hermes-agent.
    monkeypatch.setitem(sys.modules, "gateway.run", types.SimpleNamespace(_load_gateway_config=dict))


def _row(path, task_id):
    with connect_closing(path) as conn:
        row = conn.execute("SELECT status, block_kind FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return tuple(row)


def test_create_rejects_a_skill_the_assignee_profile_lacks(tmp_path, monkeypatch):
    _isolated(tmp_path, monkeypatch)
    peer = tmp_path / "profiles" / "peer"
    peer.mkdir(parents=True)
    (peer / "config.yaml").write_text("", encoding="utf-8")  # identity: a live profile
    _skill(peer, "docx-helper")
    args = {"title": "write it up", "assignee": "peer", "skills": ["docx"]}

    out = json.loads(_handle_create(dict(args)))

    assert "docx" in out["error"] and "docx-helper" in out["error"], out
    created = json.loads(_handle_create({**args, "skills": ["docx-helper"]}))
    assert created.get("task_id"), created
    assert "skills_unverified" not in created


def test_create_passes_unverified_when_the_assignee_home_cannot_be_resolved(tmp_path, monkeypatch):
    _isolated(tmp_path, monkeypatch)

    out = json.loads(_handle_create({"title": "t", "assignee": "no-such-profile", "skills": ["docx"]}))

    assert out.get("task_id") and out["skills_unverified"], out


def test_all_pinned_skills_missing_parks_the_card_instead_of_raising(tmp_path, monkeypatch):
    _isolated(tmp_path, monkeypatch)
    path, task_id, context = _claimed_card(["docx"])
    _no_gateway_bootstrap(monkeypatch)
    monkeypatch.setattr("agent.skill_commands.build_preloaded_skills_prompt",
                        lambda *a, **k: ("", [], ["docx"]))
    agent = _Agent()

    result = session_kanban._run_task_turns(agent, {"text": "work"}, [], context)

    assert turn_exit_code(result, kanban_worker=True) == 0, result
    assert "docx" in result["final_response"]
    assert agent.calls == []  # no model turn under a card nobody equipped
    assert _row(path, task_id) == ("blocked", "needs_input")
    with connect_closing(path) as conn:
        runs = conn.execute("SELECT outcome FROM task_runs WHERE task_id = ?", (task_id,)).fetchall()
    assert [r["outcome"] for r in runs] == ["blocked"]


def test_partially_missing_skills_still_run_and_say_what_was_skipped(tmp_path, monkeypatch):
    _isolated(tmp_path, monkeypatch)
    path, task_id, context = _claimed_card(["real-skill", "docx"])
    _no_gateway_bootstrap(monkeypatch)
    monkeypatch.setattr("agent.skill_commands.build_preloaded_skills_prompt",
                        lambda *a, **k: ("", ["real-skill"], ["docx"]))
    agent = _Agent()

    result = session_kanban._run_task_turns(agent, {"text": "work"}, [], context)

    assert result["final_response"] == "done" and len(agent.calls) == 1
    assert _row(path, task_id) == ("running", None)
    with connect_closing(path) as conn:
        bodies = [c.body for c in kb.list_comments(conn, task_id)]
    assert any(b.startswith("skills skipped: docx") for b in bodies), bodies
