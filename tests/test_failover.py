import json

import httpx
import pytest

from conftest import FakeProvider

from silkcode.agent import Agent, StopReason
from silkcode.checkpoints import Checkpoints
from silkcode.config import Config
from silkcode.permissions import PermissionManager
from silkcode.providers import build_fallbacks
from silkcode.providers.base import (AuthError, ChatResult, ProviderError, ToolCall,
                                     TransientProviderError)
from silkcode.providers.openai_compat import OpenAICompatProvider
from silkcode.workspace import Workspace


class Down(FakeProvider):
    def __init__(self, name="down", exc=None):
        super().__init__([])
        self.name = name
        self.exc = exc or TransientProviderError(f"{name}: HTTP 503")
        self.attempts = 0

    def chat(self, *a, **k):
        self.attempts += 1
        raise self.exc


class Up(FakeProvider):
    def __init__(self, name, results):
        super().__init__(results)
        self.name = name


def make_agent(tmp_path, provider, fallbacks, events=None):
    return Agent(provider, "primary-model", Workspace(tmp_path), PermissionManager("edit"),
                 checkpoints=Checkpoints(), fallbacks=fallbacks,
                 on_event=(lambda k, d: events.append((k, d))) if events is not None else None)


# ---- error classes from the HTTP provider -------------------------------------

def http_provider(status):
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status, text="x")))
    return OpenAICompatProvider("p", "http://x", api_key="k", retries=0, client=client)


@pytest.mark.parametrize("status,transient", [(429, True), (500, True), (503, True),
                                              (400, False), (404, False)])
def test_http_status_classes(status, transient):
    for call in (lambda p: p.chat("m", []), lambda p: list(p.stream("m", []))):
        with pytest.raises(ProviderError) as info:
            call(http_provider(status))
        assert isinstance(info.value, TransientProviderError) is transient


def test_auth_failure_is_not_transient():
    with pytest.raises(AuthError):
        list(http_provider(401).stream("m", []))


def test_network_failure_is_transient():
    def refuse(request):
        raise httpx.ConnectError("refused")
    client = httpx.Client(transport=httpx.MockTransport(refuse))
    p = OpenAICompatProvider("p", "http://x", retries=0, client=client)
    with pytest.raises(TransientProviderError):
        list(p.stream("m", []))


# ---- the agent loop ------------------------------------------------------------

def test_falls_back_when_primary_is_down(tmp_path):
    events = []
    backup = Up("backup", [ChatResult(content="from backup")])
    agent = make_agent(tmp_path, Down(), [(backup, "b-model")], events)
    assert agent.run_turn("hi") == "from backup"
    assert agent.last_stop is StopReason.DONE
    notices = [d for k, d in events if k == "notice"]
    assert len(notices) == 1 and "Trying backup/b-model" in notices[0]
    assert agent.provider.name == "down"  # the configured model is unchanged


def test_failover_is_sticky_for_the_turn_then_resets(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    primary = Down()
    call = ChatResult(tool_calls=[ToolCall(id="c", name="read_file", arguments='{"path": "a.txt"}')])
    backup = Up("backup", [call, ChatResult(content="one"), ChatResult(content="two")])
    agent = make_agent(tmp_path, primary, [(backup, "b")])
    assert agent.run_turn("first") == "one"
    assert primary.attempts == 1        # not retried for the second model call
    assert agent.run_turn("second") == "two"
    assert primary.attempts == 2        # a new turn tries the configured model again


def test_skips_a_fallback_without_a_key(tmp_path):
    no_key = Down("nokey", exc=AuthError("nokey: no API key"))
    backup = Up("backup", [ChatResult(content="ok")])
    agent = make_agent(tmp_path, Down(), [(no_key, "n"), (backup, "b")])
    assert agent.run_turn("hi") == "ok"


def test_primary_auth_error_is_not_failed_over(tmp_path):
    backup = Up("backup", [ChatResult(content="never")])
    agent = make_agent(tmp_path, Down(exc=AuthError("down: bad key")), [(backup, "b")])
    with pytest.raises(AuthError):
        agent.run_turn("hi")
    assert backup.calls == []


def test_request_error_is_not_failed_over(tmp_path):
    backup = Up("backup", [ChatResult(content="never")])
    agent = make_agent(tmp_path, Down(exc=ProviderError("down: HTTP 400")), [(backup, "b")])
    with pytest.raises(ProviderError):
        agent.run_turn("hi")
    assert backup.calls == []


def test_all_down_raises_the_first_error(tmp_path):
    agent = make_agent(tmp_path, Down("a"), [(Down("b"), "b")])
    with pytest.raises(TransientProviderError, match="a: HTTP 503"):
        agent.run_turn("hi")
    assert agent.last_stop is StopReason.ERROR


def test_no_failover_after_text_was_streamed(tmp_path):
    class HalfStream(FakeProvider):
        def stream(self, model, messages, tools=None):
            yield ("text", "partial")
            raise TransientProviderError("cut off")
    backup = Up("backup", [ChatResult(content="never")])
    agent = make_agent(tmp_path, HalfStream([]), [(backup, "b")])
    with pytest.raises(TransientProviderError):
        agent.run_turn("hi")
    assert backup.calls == []


# ---- config -------------------------------------------------------------------

def test_build_fallbacks_from_config():
    config = Config({"fallback_models": ["qwen", "deepseek/deepseek-chat", "nope", "auto",
                                         "ollama/qwen2.5-coder"]})
    got = [(p.name, m) for p, m in build_fallbacks(config, "deepseek", "deepseek-chat")]
    assert got == [("qwen", "qwen3-coder-plus"), ("ollama", "qwen2.5-coder")]


def test_gui_notice_reaches_the_conversation(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("SILKCODE_HOME", str(home))
    (home / "config.json").write_text(json.dumps({
        "default_model": "stub", "fallback_models": ["ollama/qwen2.5-coder"],
        "providers": {"stub": {"type": "openai_compat", "base_url": "http://127.0.0.1:1",
                               "default_model": "m"}},
    }))
    (tmp_path / "repo").mkdir()
    from silkcode.gui.server import GuiState
    state = GuiState(str(tmp_path / "repo"), None, "edit")
    session = state.get_session()
    assert [(p.name, m) for p, m in session.agent.fallbacks] == [("ollama", "qwen2.5-coder")]
    session.agent.provider = Down()
    session.agent.fallbacks = [(Up("backup", [ChatResult(content="hi")]), "b")]
    state._run_turn(session, "hello")
    assert any(e.get("kind") == "notice" and "Trying backup/b" in e["text"]
               for e in session.transcript)
