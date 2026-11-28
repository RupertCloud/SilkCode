import json

from silkcode.hooks import HOOKS_RELPATH, load_hooks
from silkcode.providers.base import ChatResult, ToolCall
from silkcode.workspace import Workspace
from tests.test_agent import make_agent


def tc(name, **args):
    return ToolCall(id=f"call_{name}", name=name, arguments=json.dumps(args))


def write_hooks(root, data):
    (root / ".silkcode").mkdir(exist_ok=True)
    (root / HOOKS_RELPATH).write_text(json.dumps(data))


def test_load_hooks_reports_bad_files(tmp_path):
    assert load_hooks(Workspace(tmp_path)) == ({}, None, None)
    write_hooks(tmp_path, {"after_edit": [{"match": "x"}]})
    assert "needs a \"run\"" in load_hooks(Workspace(tmp_path))[2]
    write_hooks(tmp_path, {"on_whatever": []})
    assert "unknown event" in load_hooks(Workspace(tmp_path))[2]
    (tmp_path / HOOKS_RELPATH).write_text("{nope")
    assert "not valid JSON" in load_hooks(Workspace(tmp_path))[2]


def test_after_edit_hook_output_reaches_the_model(tmp_path):
    write_hooks(tmp_path, {"after_edit": [{"match": r"\.py$", "run": "echo checked {path}"}]})
    asked = []
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("write_file", path="a.py", content="x"),
                               tc("write_file", path="b.txt", content="x"),
                               tc("write_file", path="c.py", content="x")]),
        ChatResult(content="done"),
    ], asker=lambda p: asked.append(p) or "yes")
    agent.run_turn("write files")
    results = [m["content"] for m in agent.messages if m.get("role") == "tool"]
    assert "checked a.py" in results[0]
    assert "Project hook" not in results[1]
    assert "checked c.py" in results[2]
    assert len([p for p in asked if "hooks" in p]) == 1  # asked once per file content


def test_blocking_before_command_hook_stops_the_command(tmp_path):
    write_hooks(tmp_path, {"before_command": [
        {"match": "^echo ship", "run": "echo not yet && exit 3", "block": True}]})
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("run_command", command="echo ship > shipped")]),
        ChatResult(content="blocked"),
    ], mode="agent", asker=lambda p: "yes")
    agent.run_turn("ship it")
    result = [m["content"] for m in agent.messages if m.get("role") == "tool"][0]
    assert "Blocked by a project hook" in result
    assert "not yet" in result
    assert not (tmp_path / "shipped").exists()


def test_refused_hooks_do_not_run(tmp_path):
    write_hooks(tmp_path, {"after_edit": [{"match": "", "run": "touch ran"}]})
    agent, _ = make_agent(tmp_path, [
        ChatResult(tool_calls=[tc("write_file", path="a.py", content="x")]),
        ChatResult(content="done"),
    ], asker=lambda p: "no")
    agent.run_turn("write")
    assert (tmp_path / "a.py").exists()
    assert not (tmp_path / "ran").exists()
