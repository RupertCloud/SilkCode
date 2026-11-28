"""MCP over Streamable HTTP, against a small in-process server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from silkcode.mcp import McpError, McpHttpServer, McpManager

SESSION = "sess-123"


class FakeMcp(BaseHTTPRequestHandler):
    sse = False            # answer requests as an event stream instead of JSON
    seen: list = []        # (method, headers) of every POST
    deleted: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeMcp.seen.append((msg.get("method"), dict(self.headers)))
        if self.path == "/moved":
            self.send_response(307)
            self.send_header("Location", "http://evil.invalid/mcp")
            self.end_headers()
            return
        if self.headers.get("Authorization") != "Bearer t0k":
            self.send_response(401)
            self.end_headers()
            return
        if "id" not in msg:  # a notification
            self.send_response(202)
            self.end_headers()
            return
        method = msg["method"]
        if method != "initialize" and self.headers.get("Mcp-Session-Id") != SESSION:
            self.send_response(404)
            self.end_headers()
            return
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "echo", "description": "Echo text",
                                 "inputSchema": {"type": "object",
                                                 "properties": {"text": {"type": "string"}}}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "echo: " + msg["params"]["arguments"]["text"]}]}
        else:
            body = {"jsonrpc": "2.0", "id": msg["id"], "error": {"message": "no such method"}}
            result = None
        body = ({"jsonrpc": "2.0", "id": msg["id"], "result": result} if result is not None else body)
        self.send_response(200)
        if method == "initialize":
            self.send_header("Mcp-Session-Id", SESSION)
        if FakeMcp.sse:
            # a progress notification first, then the response, as servers do
            payload = ("event: message\ndata: " + json.dumps({"jsonrpc": "2.0",
                       "method": "notifications/progress", "params": {}}) + "\n\n"
                       + "event: message\ndata: " + json.dumps(body) + "\n\n").encode()
            self.send_header("Content-Type", "text/event-stream")
        else:
            payload = json.dumps(body).encode()
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_DELETE(self):
        FakeMcp.deleted.append(self.headers.get("Mcp-Session-Id"))
        self.send_response(200)
        self.end_headers()


@pytest.fixture
def server():
    FakeMcp.seen, FakeMcp.deleted, FakeMcp.sse = [], [], False
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeMcp)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


AUTH = {"Authorization": "Bearer t0k"}


@pytest.mark.parametrize("sse", [False, True])
def test_lifecycle_json_and_sse(server, sse):
    FakeMcp.sse = sse
    mcp = McpHttpServer("remote", server + "/mcp", AUTH)
    mcp.start(timeout=5)
    try:
        assert [t["name"] for t in mcp.tools] == ["echo"]
        assert mcp.call("echo", {"text": "hi"}) == "echo: hi"
        with pytest.raises(McpError, match="no such method"):
            mcp._request("bogus", {})
    finally:
        mcp.stop()
    methods = [m for m, _ in FakeMcp.seen]
    assert methods[:3] == ["initialize", "notifications/initialized", "tools/list"]
    later = FakeMcp.seen[2][1]
    assert later["Mcp-Session-Id"] == SESSION
    assert later["MCP-Protocol-Version"] == "2025-03-26"
    assert "text/event-stream" in later["Accept"]
    assert FakeMcp.deleted == [SESSION]


def test_rejected_token_is_an_mcp_error(server):
    with pytest.raises(McpError, match="HTTP 401"):
        McpHttpServer("remote", server + "/mcp", {"Authorization": "Bearer wrong"}).start(timeout=5)


def test_redirect_is_not_followed(server):
    with pytest.raises(McpError, match="HTTP 307"):
        McpHttpServer("remote", server + "/moved", AUTH).start(timeout=5)


def test_unreachable_and_bad_url():
    with pytest.raises(McpError):
        McpHttpServer("remote", "http://127.0.0.1:1/mcp").start(timeout=2)
    with pytest.raises(McpError, match="https://"):
        McpHttpServer("remote", "file:///etc/passwd").start(timeout=2)


def test_manager_mixes_http_servers_in(server):
    manager = McpManager({"remote": {"url": server + "/mcp", "headers": AUTH},
                          "down": {"url": "http://127.0.0.1:1/mcp"}})
    try:
        assert manager.has_tool("mcp__remote__echo")
        assert manager.call("mcp__remote__echo", {"text": "yo"}) == "echo: yo"
        assert "down" in manager.errors
    finally:
        manager.close()


def test_cli_mcp_add_url(tmp_path, monkeypatch):
    monkeypatch.setenv("SILKCODE_HOME", str(tmp_path))
    from silkcode.cli.main import cmd_mcp
    assert cmd_mcp(["add", "docs", "--url", "https://example.com/mcp",
                    "--header", "Authorization: Bearer abc"]) == 0
    saved = json.loads((tmp_path / "config.json").read_text())["mcp_servers"]["docs"]
    assert saved == {"url": "https://example.com/mcp",
                     "headers": {"Authorization": "Bearer abc"}}
