"""Tests for ACP `/goal` and `/subgoal` command routing and post-turn continuation."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from acp.schema import TextContentBlock

from acp_adapter.server import HermesACPAgent
from acp_adapter.session import SessionManager, SessionState


class _StubAgent:
    def __init__(self):
        self.model = "stub-model"
        self.provider = "stub-provider"
        self.enabled_toolsets = ["hermes-acp"]
        self.disabled_toolsets = []
        self.tools = []
        self.valid_tool_names = set()
        self.runs: list[str] = []

    def run_conversation(self, *, user_message, conversation_history, task_id, **kwargs):
        self.runs.append(user_message)
        messages = list(conversation_history or [])
        messages.append({"role": "user", "content": user_message})
        final = f"done: {user_message}"
        messages.append({"role": "assistant", "content": final})
        return {"final_response": final, "messages": messages}


class _CaptureConn:
    def __init__(self):
        self.updates = []

    async def session_update(self, session_id, update):
        self.updates.append((session_id, update))

    async def request_permission(self, *args, **kwargs):
        return SimpleNamespace(outcome="allow")


class _NoopDb:
    def get_session(self, *_a, **_k):
        return None

    def create_session(self, *_a, **_k):
        return None

    def update_session(self, *_a, **_k):
        return None


class _FakeGoalManager:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.goal: str | None = None
        self.status: str = "cleared"
        self.paused_reason: str | None = None
        self.subgoals: list[str] = []
        self.eval_calls: list[str] = []
        self.next_decision: dict = {"should_continue": False, "message": "", "continuation_prompt": ""}

    def is_active(self) -> bool:
        return self.status == "active"

    def has_goal(self) -> bool:
        return self.goal is not None and self.status != "cleared"

    def status_line(self) -> str:
        return f"Goal ({self.status}): {self.goal}"

    def set(self, text: str, max_turns=None, **kwargs):
        self.goal = text
        self.status = "active"
        return SimpleNamespace(goal=text, status="active", max_turns=max_turns or 20)

    def pause(self, reason: str = "user-paused"):
        if not self.has_goal():
            return None
        self.status = "paused"
        self.paused_reason = reason
        return SimpleNamespace(goal=self.goal, status="paused", paused_reason=reason)

    def clear(self) -> bool:
        had = self.has_goal()
        self.goal = None
        self.status = "cleared"
        return had

    def add_subgoal(self, text: str) -> str:
        self.subgoals.append(text)
        return f"Added subgoal #{len(self.subgoals)}: {text}"

    def remove_subgoal(self, idx: int) -> str:
        removed = self.subgoals.pop(idx - 1)
        return f"Removed subgoal: {removed}"

    def clear_subgoals(self) -> int:
        n = len(self.subgoals)
        self.subgoals.clear()
        return n

    def render_subgoals(self) -> str:
        return "\n".join(f"{i}. {s}" for i, s in enumerate(self.subgoals, 1)) or "(none)"

    def evaluate_after_turn(self, final_response: str, **_kwargs) -> dict:
        self.eval_calls.append(final_response)
        return dict(self.next_decision)


def _make_harness():
    fake = _StubAgent()
    mgr = _FakeGoalManager("s-goal")
    sm = SessionManager(agent_factory=lambda **kwargs: fake, db=_NoopDb())
    server = HermesACPAgent(session_manager=sm)
    state = sm.create_session(cwd=".")
    state.session_id = "s-goal"
    sm._sessions["s-goal"] = state
    conn = _CaptureConn()
    server.on_connect(conn)
    server._goal_manager_for_state = lambda _st: mgr  # type: ignore[method-assign]
    return server, state, fake, conn, mgr


def test_available_commands_advertise_goal_and_subgoal():
    names = {c.name for c in HermesACPAgent._available_commands()}
    assert "goal" in names
    assert "subgoal" in names


def test_goal_and_subgoal_slash_commands_dispatch_and_queue_kickoff(monkeypatch):
    server, state, fake, _conn, mgr = _make_harness()
    from hermes_cli import goal_command, goals

    monkeypatch.setattr(goals, "last_user_message_from_db", lambda _sid: None)
    monkeypatch.setattr(
        goal_command,
        "dispatch_goal_command",
        lambda m, args, **_kw: SimpleNamespace(
            output=f"Goal set: {args}",
            prompt=f"Start working on: {args}" if args and args not in ("pause", "clear", "status") else None,
            clear_pending=args in ("pause", "clear"),
            kickoff=True,
        ),
    )

    resp = asyncio.run(server.prompt([TextContentBlock(type="text", text="/goal ship acp parity")], "s-goal"))
    assert resp.stop_reason == "end_turn"
    assert fake.runs == ["Start working on: ship acp parity"]

    mgr.set("ship acp parity")
    out_add = server._handle_slash_command("/subgoal add unit tests", state)
    assert "add unit tests" in (out_add or "")
    assert mgr.subgoals == ["add unit tests"]

    out_list = server._handle_slash_command("/subgoal", state)
    assert "add unit tests" in (out_list or "")

    # Pause clears queued goal continuations.
    header = goals.CONTINUATION_PROMPT_TEMPLATE.splitlines()[0]
    state.queued_prompts.append(f"{header}\nGoal: ship acp parity")
    state.queued_prompts.append("ordinary user follow-up")
    server._handle_slash_command("/goal pause", state)
    assert state.queued_prompts == ["ordinary user follow-up"]


def test_finish_turn_evaluates_goal_continues_and_pauses_on_cancel():
    server, state, _fake, conn, mgr = _make_harness()
    mgr.set("finish tasks")
    mgr.next_decision = {
        "should_continue": True,
        "message": "Continuing goal...",
        "continuation_prompt": "[Continuing toward your standing goal]\nGoal: finish tasks",
    }

    drained = []

    async def capture_prompt(*, prompt, session_id, **kwargs):
        from acp.schema import PromptResponse

        drained.append(prompt[0].text)
        return PromptResponse(stop_reason="end_turn")

    server.prompt = capture_prompt  # type: ignore[method-assign]
    state.is_running = True
    asyncio.run(server._finish_turn(state, "s-goal", conn, {"final_response": "step 1 done", "messages": []}, None, False))
    assert mgr.eval_calls == ["step 1 done"]
    assert drained == ["[Continuing toward your standing goal]\nGoal: finish tasks"]

    # session/cancel pauses active goal with reason="cancelled" and clears queued continuations.
    state.cancel_event = threading.Event()
    state.cancel_event.set()
    state.is_running = True
    state.queued_prompts.append("[Continuing toward your standing goal]\nGoal: finish tasks")
    drained.clear()
    resp = asyncio.run(server._finish_turn(state, "s-goal", conn, {"final_response": "", "messages": []}, None, False))
    assert resp.stop_reason == "cancelled"
    assert mgr.status == "paused"
    assert mgr.paused_reason == "cancelled"
    assert drained == []


def test_goal_slash_command_calls_real_dispatch_goal_command_with_authorize_gate(tmp_path, monkeypatch):
    """Unmocked regression test: _cmd_goal must pass required keyword-only authorize_gate to dispatch_goal_command."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from hermes_cli.goals import GoalManager

    fake = _StubAgent()
    sm = SessionManager(agent_factory=lambda **kwargs: fake, db=_NoopDb())
    server = HermesACPAgent(session_manager=sm)
    state = sm.create_session(cwd=str(tmp_path))
    state.session_id = "s-real-goal"
    sm._sessions["s-real-goal"] = state
    real_mgr = GoalManager(session_id="s-real-goal")
    server._goal_manager_for_state = lambda _st: real_mgr  # type: ignore[method-assign]

    out_set = server._handle_slash_command("/goal ship unmocked parity", state)
    assert out_set and "Error executing /goal" not in out_set
    assert "ship unmocked parity" in out_set
    assert real_mgr.is_active()

    out_status = server._handle_slash_command("/goal status", state)
    assert out_status and "ship unmocked parity" in out_status

    out_gate = server._handle_slash_command("/goal gate add true", state)
    assert out_gate and "Error executing /goal" not in out_gate

    out_pause = server._handle_slash_command("/goal pause", state)
    assert out_pause and "Error executing /goal" not in out_pause
    assert not real_mgr.is_active()

    out_resume = server._handle_slash_command("/goal resume", state)
    assert out_resume and "Error executing /goal" not in out_resume
    assert real_mgr.is_active()

    out_clear = server._handle_slash_command("/goal clear", state)
    assert out_clear and "Error executing /goal" not in out_clear
    assert not real_mgr.has_goal()
