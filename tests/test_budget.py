import json

from conftest import FakeProvider

from silkcode.agent import Agent, StopReason
from silkcode.budget import Budget
from silkcode.checkpoints import Checkpoints
from silkcode.permissions import PermissionManager
from silkcode.providers.base import ChatResult, ToolCall, Usage
from silkcode.workspace import Workspace


def make_agent(tmp_path, results, budget):
    return Agent(FakeProvider(results), "m", Workspace(tmp_path),
                 PermissionManager("edit"), checkpoints=Checkpoints(), budget=budget)


def step(i, usage):
    return ChatResult(tool_calls=[ToolCall(id=f"c{i}", name="list_files", arguments="{}")],
                      usage=usage)


def test_no_caps_means_no_budget():
    assert Budget.from_config({}, {}) is None
    assert Budget.from_config({"budget": {"session_tokens": 0}}, {"price": {"input": 1}}) is None


def test_bad_values_are_ignored():
    assert Budget.from_config({"budget": {"session_tokens": "lots", "session_usd": -1}}, {}) is None


def test_token_cap():
    b = Budget.from_config({"budget": {"session_tokens": 100}}, {})
    assert b.exceeded(Usage(50, 49)) is None
    assert "100-token budget" in b.exceeded(Usage(60, 40))


def test_usd_cap_needs_a_price():
    no_price = Budget.from_config({"budget": {"session_usd": 1}}, {})
    assert no_price.cost(Usage(10**9, 10**9)) is None
    assert no_price.exceeded(Usage(10**9, 10**9)) is None
    priced = Budget.from_config({"budget": {"session_usd": 1}},
                                {"price": {"input": 1.0, "output": 2.0}})
    assert priced.cost(Usage(500_000, 0)) == 0.5
    assert priced.exceeded(Usage(500_000, 0)) is None
    assert "$1.00 budget" in priced.exceeded(Usage(500_000, 250_000))


def test_agent_stops_before_the_call_that_would_overspend(tmp_path):
    budget = Budget(tokens=100)
    agent = make_agent(tmp_path, [step(1, Usage(60, 0)), step(2, Usage(60, 0)),
                                  ChatResult(content="never")], budget)
    reply = agent.run_turn("go")
    assert agent.last_stop is StopReason.BUDGET
    assert reply.startswith("Stopped: this conversation has used 120 of its 100-token budget")
    assert len(agent.provider.calls) == 2


def test_agent_refuses_a_new_turn_once_over(tmp_path):
    agent = make_agent(tmp_path, [ChatResult(content="hi")], Budget(tokens=10))
    agent.usage.add(Usage(10, 0))  # e.g. restored from a saved session
    agent.run_turn("hello")
    assert agent.last_stop is StopReason.BUDGET
    assert agent.provider.calls == []


def test_agent_without_budget_is_unchanged(tmp_path):
    agent = make_agent(tmp_path, [ChatResult(content="hi", usage=Usage(10**9, 0))], None)
    assert agent.run_turn("hello") == "hi"
    assert agent.last_stop is StopReason.DONE


def test_gui_session_reads_budget_from_config(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("SILKCODE_HOME", str(home))
    (home / "config.json").write_text(json.dumps({
        "default_model": "stub",
        "budget": {"session_tokens": 5},
        "providers": {"stub": {"type": "openai_compat", "base_url": "http://127.0.0.1:1",
                               "default_model": "m", "price": {"input": 1, "output": 1}}},
    }))
    (tmp_path / "repo").mkdir()
    from silkcode.gui.server import GuiState
    state = GuiState(str(tmp_path / "repo"), None, "edit")
    session = state.get_session()
    assert session.agent.budget == Budget(tokens=5, price_input=1.0, price_output=1.0)
    session.agent.usage.add(Usage(5, 0))
    queue = state.subscribe()
    state._run_turn(session, "hi")
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    done = [e for e in events if e["type"] == "turn_done"][0]
    assert done["stop_reason"] == "budget"
    assert "5-token budget" in done["stop_note"]
