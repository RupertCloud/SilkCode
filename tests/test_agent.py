import json

from conftest import FakeProvider

from silkcode.agent import Agent
from silkcode.checkpoints import Checkpoints
from silkcode.permissions import PermissionManager
from silkcode.providers.base import ChatResult, ToolCall, Usage
from silkcode.workspace import Workspace


def make_agent(tmp_path, results, mode="edit", asker=None):
    provider = FakeProvider(results)
    agent = Agent(
        provider,
        "fake-model",
        Workspace(tmp_path),
        PermissionManager(mode, asker=asker or (lambda p: "no")),
        checkpoints=Checkpoints(),
    )
    return agent, provider


def tc(name, **args):
    return ToolCall(id=f"call_{name}", name=name, arguments=json.dumps(args))


def test_agent_executes_tools_then_finishes(tmp_path):
    agent, provider = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("write_file", path="hello.py", content="print('hi')\n")],
                   usage=Usage(10, 5)),
        ChatResult(content="Created hello.py", usage=Usage(20, 4)),
    ])
    reply = agent.run_turn("create hello.py")
    assert reply == "Created hello.py"
    assert (tmp_path / "hello.py").read_text() == "print('hi')\n"
    assert agent.usage.total_tokens == 39

    # conversation structure follows the OpenAI tool-calling contract
    roles = [m["role"] for m in agent.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]
    assert agent.messages[2]["tool_calls"][0]["function"]["name"] == "write_file"
    assert agent.messages[3]["tool_call_id"] == "call_write_file"


def test_agent_reports_tool_errors_to_model(tmp_path):
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("read_file", path="missing.txt")]),
        ChatResult(content="done"),
    ])
    agent.run_turn("read it")
    tool_msg = agent.messages[3]
    assert tool_msg["role"] == "tool"
    assert "Error" in tool_msg["content"]


def test_agent_denied_permission(tmp_path):
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("write_file", path="a.txt", content="x")]),
        ChatResult(content="ok, stopping"),
    ], mode="ask", asker=lambda p: "no")
    agent.run_turn("write a file")
    assert not (tmp_path / "a.txt").exists()
    assert "denied" in agent.messages[3]["content"].lower()


def test_agent_unknown_tool(tmp_path):
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[ToolCall(id="c1", name="not_a_tool", arguments="{}")]),
        ChatResult(content="done"),
    ])
    agent.run_turn("go")
    assert "unknown tool" in agent.messages[3]["content"]


def test_agent_stop_cancels_remaining_tools(tmp_path):
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[
            tc("write_file", path="a.txt", content="a"),
            tc("write_file", path="b.txt", content="b"),
        ]),
    ])
    agent.on_event = lambda kind, data: agent.request_stop() if kind == "tool_result" else None
    reply = agent.run_turn("write two files")
    assert reply == "Stopped by user."
    assert (tmp_path / "a.txt").exists()
    assert not (tmp_path / "b.txt").exists()
    # every tool_call still has a tool result, so the history stays valid
    tool_msgs = [m for m in agent.messages if m["role"] == "tool"]
    assert len(tool_msgs) == 2
    assert "Cancelled" in tool_msgs[1]["content"]


def test_repair_dangling_tool_calls(tmp_path):
    agent, _ = make_agent(tmp_path, [])
    agent.messages.append({"role": "user", "content": "go"})
    agent.messages.append({"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
    ]})
    agent.repair_dangling_tool_calls()
    assert agent.messages[-1] == {"role": "tool", "tool_call_id": "c1",
                                  "content": "Cancelled: the user interrupted this turn."}
    # idempotent-ish: repairing again adds nothing (last message is now a tool result)
    n = len(agent.messages)
    agent.repair_dangling_tool_calls()
    assert len(agent.messages) == n


def test_agent_run_tests_autodetect(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "echo jest-ran"}}))
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[ToolCall(id="c1", name="run_tests", arguments="{}")]),
        ChatResult(content="tests pass"),
    ], mode="ask", asker=lambda p: "no")  # npm test is LOW risk: must not prompt
    reply = agent.run_turn("run the tests")
    assert reply == "tests pass"
    tool_msg = agent.messages[3]["content"]
    assert "$ npm test" in tool_msg


def test_agent_checkpoint_revert(tmp_path):
    (tmp_path / "app.py").write_text("v1")
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("read_file", path="app.py"),
                               tc("write_file", path="app.py", content="v2")]),
        ChatResult(content="updated"),
    ])
    agent.run_turn("update app.py")
    assert (tmp_path / "app.py").read_text() == "v2"
    agent.checkpoints.revert_last()
    assert (tmp_path / "app.py").read_text() == "v1"


def test_agent_must_read_before_editing_existing_file(tmp_path):
    (tmp_path / "app.py").write_text("v1")
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("edit_file", path="app.py", old_string="v1", new_string="v2")]),
        ChatResult(tool_calls=[tc("write_file", path="app.py", content="v3")]),
        ChatResult(tool_calls=[tc("read_file", path="app.py"),
                               tc("edit_file", path="app.py", old_string="v1", new_string="v2")]),
        ChatResult(content="done"),
    ])
    agent.run_turn("change app.py")
    tool_msgs = [m["content"] for m in agent.messages if m.get("role") == "tool"]
    assert "have not read it" in tool_msgs[0]
    assert "have not read it" in tool_msgs[1]
    assert (tmp_path / "app.py").read_text() == "v2"


def test_agent_may_create_and_then_edit_new_file_without_reading(tmp_path):
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("write_file", path="new.py", content="a")]),
        ChatResult(tool_calls=[tc("edit_file", path="new.py", old_string="a", new_string="b")]),
        ChatResult(content="done"),
    ])
    agent.run_turn("make new.py")
    assert (tmp_path / "new.py").read_text() == "b"


def _failing_suite(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "exit 1"}}))


def test_verify_runs_tests_after_edits_and_reopens_turn_on_failure(tmp_path):
    _failing_suite(tmp_path)
    agent, provider = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("write_file", path="a.js", content="x")]),
        ChatResult(content="done"),
        ChatResult(content="the suite was already failing"),
    ])
    agent.verify = True
    reply = agent.run_turn("make a.js")
    assert reply == "the suite was already failing"
    verify_results = [m for m in agent.messages
                      if m.get("role") == "tool" and m["tool_call_id"].startswith("silk_verify_")]
    assert len(verify_results) == 1  # once per turn, never a loop
    assert "$ npm test" in verify_results[0]["content"]
    assert "they failed" in verify_results[0]["content"]


def test_verify_passing_tests_end_the_turn(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "true"}}))
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("write_file", path="a.js", content="x")]),
        ChatResult(content="done"),
    ])
    agent.verify = True
    assert agent.run_turn("make a.js") == "done"
    assert any(m.get("tool_call_id", "").startswith("silk_verify_") for m in agent.messages)


def test_verify_skipped_when_model_already_ran_tests(tmp_path):
    _failing_suite(tmp_path)
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("write_file", path="a.js", content="x")]),
        ChatResult(tool_calls=[tc("run_tests")]),
        ChatResult(content="done, tests fail for an unrelated reason"),
    ])
    agent.verify = True
    agent.run_turn("make a.js")
    assert not any(m.get("tool_call_id", "").startswith("silk_verify_") for m in agent.messages)


def test_verify_skipped_without_edits_or_when_off(tmp_path):
    _failing_suite(tmp_path)
    agent, _ = make_agent(tmp_path, [ChatResult(content="just answering")])
    agent.verify = True
    assert agent.run_turn("what is this?") == "just answering"
    agent2, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("write_file", path="b.js", content="x")]),
        ChatResult(content="done"),
    ])
    assert agent2.run_turn("make b.js") == "done"  # verify defaults to off
    assert not any(m.get("tool_call_id", "").startswith("silk_verify_") for m in agent2.messages)


def test_verify_ignores_silkcode_state_writes(tmp_path):
    _failing_suite(tmp_path)
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("remember", text="tests use npm", kind="fact")]),
        ChatResult(content="noted"),
    ])
    agent.verify = True
    assert agent.run_turn("remember this") == "noted"


def test_fail_then_pass_suggests_a_failure_memory(tmp_path):
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("run_command", command="test -f ok")]),
        ChatResult(tool_calls=[tc("write_file", path="ok", content="")]),
        ChatResult(tool_calls=[tc("run_command", command="test -f ok")]),
        ChatResult(content="fixed"),
    ], mode="agent")
    agent.run_turn("make the check pass")
    results = [m["content"] for m in agent.messages if m.get("role") == "tool"]
    assert "remember(kind=\"failure\")" not in results[0]
    assert "remember(kind=\"failure\")" in results[2]
