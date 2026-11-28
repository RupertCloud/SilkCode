import json

from conftest import FakeProvider

from silkcode.agent import Agent, StopReason
from silkcode.agent.loopguard import LoopGuard
from silkcode.checkpoints import Checkpoints
from silkcode.permissions import PermissionManager
from silkcode.providers.base import ChatResult, ToolCall
from silkcode.workspace import Workspace


def make_agent(tmp_path, results):
    return Agent(FakeProvider(results), "fake-model", Workspace(tmp_path),
                 PermissionManager("edit", asker=lambda p: "no"), checkpoints=Checkpoints())


def read(path, i=0):
    return ChatResult(tool_calls=[ToolCall(id=f"c{i}", name="read_file",
                                           arguments=json.dumps({"path": path}))])


# ---- LoopGuard on its own ---------------------------------------------------

def test_same_call_same_output_three_times_is_a_loop():
    g = LoopGuard()
    assert g.record("bash", '{"c":"ls"}', "a") is None
    assert g.record("bash", '{"c":"ls"}', "a") is None
    assert "3 times" in g.record("bash", '{"c":"ls"}', "a")


def test_poller_with_changing_output_is_not_a_loop():
    g = LoopGuard()
    for i in range(10):
        assert g.record("bash", '{"c":"tail log"}', f"line {i}") is None


def test_different_arguments_are_not_a_loop():
    g = LoopGuard()
    for i in range(10):
        assert g.record("read_file", json.dumps({"path": f"f{i}"}), "same") is None


def test_oscillation_is_a_loop():
    g = LoopGuard()
    assert g.record("a", "{}", "x") is None
    assert g.record("b", "{}", "y") is None
    assert g.record("a", "{}", "x") is None
    assert "alternated" in g.record("b", "{}", "y")


def test_oscillation_with_changing_output_is_not_a_loop():
    g = LoopGuard()
    for i in range(6):
        assert g.record("a" if i % 2 else "b", "{}", str(i)) is None


def test_reset_clears_history():
    g = LoopGuard()
    g.record("t", "{}", "x")
    g.record("t", "{}", "x")
    g.reset()
    assert g.record("t", "{}", "x") is None


# ---- the agent loop ---------------------------------------------------------

def test_done_reason(tmp_path):
    agent = make_agent(tmp_path, [ChatResult(content="hi")])
    assert agent.run_turn("hello") == "hi"
    assert agent.last_stop is StopReason.DONE


def test_agent_warns_once_then_stops_on_loop(tmp_path):
    (tmp_path / "a.txt").write_text("same\n")
    agent = make_agent(tmp_path, [read("a.txt", i) for i in range(4)] + [ChatResult(content="never")])
    reply = agent.run_turn("read a.txt")
    assert agent.last_stop is StopReason.LOOP
    assert reply.startswith("Stopped: the agent called read_file")
    tool_msgs = [m["content"] for m in agent.messages if m["role"] == "tool"]
    assert len(tool_msgs) == 4
    assert "[Silk Code:" in tool_msgs[2]      # warned on the third repeat
    assert "[Silk Code:" not in tool_msgs[3]  # stopped on the fourth


def test_agent_recovers_after_warning(tmp_path):
    (tmp_path / "a.txt").write_text("same\n")
    (tmp_path / "b.txt").write_text("other\n")
    agent = make_agent(tmp_path, [read("a.txt", i) for i in range(3)]
                       + [read("b.txt", 9), ChatResult(content="done")])
    assert agent.run_turn("read") == "done"
    assert agent.last_stop is StopReason.DONE


def test_loop_stop_answers_every_remaining_tool_call(tmp_path):
    (tmp_path / "a.txt").write_text("same\n")
    call = lambda i: ToolCall(id=f"c{i}", name="read_file", arguments='{"path": "a.txt"}')
    agent = make_agent(tmp_path, [
        ChatResult(tool_calls=[call(1), call(2), call(3), call(4), call(5)]),
    ])
    agent.run_turn("read")
    assert agent.last_stop is StopReason.LOOP
    tool_msgs = [m for m in agent.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2", "c3", "c4", "c5"]
    assert tool_msgs[4]["content"].startswith("Cancelled")


def test_loop_state_does_not_carry_across_turns(tmp_path):
    (tmp_path / "a.txt").write_text("same\n")
    agent = make_agent(tmp_path, [read("a.txt", 1), read("a.txt", 2), ChatResult(content="one"),
                                  read("a.txt", 3), read("a.txt", 4), ChatResult(content="two")])
    assert agent.run_turn("first") == "one"
    assert agent.run_turn("second") == "two"
    assert agent.last_stop is StopReason.DONE


def test_max_steps_reason(tmp_path, monkeypatch):
    import silkcode.agent.loop as loop
    monkeypatch.setattr(loop, "MAX_STEPS", 3)
    for i in range(3):
        (tmp_path / f"f{i}.txt").write_text(str(i))
    agent = make_agent(tmp_path, [read(f"f{i}.txt", i) for i in range(3)])
    assert "maximum number" in agent.run_turn("go")
    assert agent.last_stop is StopReason.MAX_STEPS


def test_error_reason_when_provider_raises(tmp_path):
    import pytest
    from silkcode.providers.base import ProviderError

    class Boom(FakeProvider):
        def chat(self, *a, **k):
            raise ProviderError("down")
    agent = Agent(Boom([]), "m", Workspace(tmp_path), PermissionManager("edit"), checkpoints=Checkpoints())
    with pytest.raises(ProviderError):
        agent.run_turn("hi")
    assert agent.last_stop is StopReason.ERROR


def test_stopped_reason(tmp_path):
    agent = make_agent(tmp_path, [ChatResult(tool_calls=[
        ToolCall(id="c1", name="write_file", arguments='{"path": "a.txt", "content": "a"}')])])
    agent.on_event = lambda kind, data: agent.request_stop() if kind == "tool_result" else None
    agent.run_turn("write")
    assert agent.last_stop is StopReason.STOPPED


# ---- the GUI shows why a turn ended ------------------------------------------

def _gui(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("SILKCODE_HOME", str(home))
    (home / "config.json").write_text(json.dumps({
        "default_model": "stub",
        "providers": {"stub": {"type": "openai_compat", "base_url": "http://127.0.0.1:1",
                               "default_model": "m"}},
    }))
    (tmp_path / "repo").mkdir()
    from silkcode.gui.server import GuiState
    return GuiState(str(tmp_path / "repo"), None, "edit")


def _turn_done(state, session, text):
    queue = state.subscribe()
    state._run_turn(session, text)
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    state.unsubscribe(queue)
    return [e for e in events if e["type"] == "turn_done"][0]


def test_gui_turn_done_carries_loop_note(tmp_path, monkeypatch):
    state = _gui(tmp_path, monkeypatch)
    session = state.get_session()
    (session.workspace.root / "a.txt").write_text("same\n")
    session.agent.provider = FakeProvider([read("a.txt", i) for i in range(4)])
    done = _turn_done(state, session, "read")
    assert done["stop_reason"] == "loop"
    assert done["stop_note"].startswith("Stopped:")
    assert session.transcript[-1] == {"kind": "error", "text": done["stop_note"]}


def test_gui_turn_done_has_no_note_when_done(tmp_path, monkeypatch):
    state = _gui(tmp_path, monkeypatch)
    session = state.get_session()
    session.agent.provider = FakeProvider([ChatResult(content="hi")])
    done = _turn_done(state, session, "hello")
    assert done["stop_reason"] == "done"
    assert done["stop_note"] is None
