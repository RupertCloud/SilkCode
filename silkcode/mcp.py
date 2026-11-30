"""Minimal MCP (Model Context Protocol) client (SRS section 41), over stdio
or Streamable HTTP.

Servers are configured in config.json:

    "mcp_servers": {
        "fetch": {"command": "uvx", "args": ["mcp-server-fetch"], "env": {}},
        "docs": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ..."}}
    }

Each server's tools are exposed to the model as `mcp__<server>__<tool>`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import threading

from . import __version__

PROTOCOL_VERSION = "2024-11-05"
HTTP_PROTOCOL_VERSION = "2025-03-26"  # the revision that defined Streamable HTTP
DEFAULT_TIMEOUT = 30.0


class McpError(RuntimeError):
    pass


def sanitize_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "-", name)
    return cleaned.replace("__", "-")


class McpServer:
    def __init__(self, name: str, command: str, args: list[str] | None = None, env: dict | None = None):
        self.name = sanitize_name(name)
        if args is None:
            parts = shlex.split(command)
            command, args = parts[0], parts[1:]
        self.command = command
        self.args = args
        self.env = env or {}
        self.tools: list[dict] = []
        self._proc: subprocess.Popen | None = None
        self._pending: dict[int, dict] = {}
        self._lock = threading.Lock()
        self._next_id = 0

    def start(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        env = dict(os.environ)
        env.update(self.env)
        try:
            self._proc = subprocess.Popen(
                [self.command, *self.args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                env=env,
            )
        except OSError as exc:
            raise McpError(f"{self.name}: cannot start '{self.command}': {exc}") from exc
        threading.Thread(target=self._read_loop, daemon=True).start()
        self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "silkcode", "version": __version__},
        }, timeout)
        self._notify("notifications/initialized", {})
        listed = self._request("tools/list", {}, timeout)
        self.tools = listed.get("tools", [])

    def _read_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            with self._lock:
                slot = self._pending.get(msg.get("id"))
            if slot is not None:
                slot["msg"] = msg
                slot["event"].set()
        with self._lock:
            for slot in self._pending.values():
                if slot["msg"] is None:
                    slot["msg"] = {"error": {"message": f"MCP server '{self.name}' exited"}}
                slot["event"].set()

    def _send(self, msg: dict) -> None:
        if self._proc is None or self._proc.poll() is not None or self._proc.stdin is None:
            raise McpError(f"{self.name}: server is not running")
        self._proc.stdin.write(json.dumps(msg) + "\n")
        self._proc.stdin.flush()

    def _request(self, method: str, params: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
        with self._lock:
            self._next_id += 1
            msg_id = self._next_id
            slot = {"event": threading.Event(), "msg": None}
            self._pending[msg_id] = slot
        try:
            self._send({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
            if not slot["event"].wait(timeout):
                raise McpError(f"{self.name}: '{method}' timed out after {timeout}s")
        finally:
            with self._lock:
                self._pending.pop(msg_id, None)
        msg = slot["msg"] or {}
        if msg.get("error"):
            raise McpError(f"{self.name}: {msg['error'].get('message', 'unknown error')}")
        return msg.get("result") or {}

    def _notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def call(self, tool: str, arguments: dict, timeout: float = DEFAULT_TIMEOUT) -> str:
        result = self._request("tools/call", {"name": tool, "arguments": arguments}, timeout)
        parts = [c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text"]
        text = "\n".join(p for p in parts if p) or "(no output)"
        if result.get("isError"):
            return f"MCP tool error: {text}"
        return text

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()


class McpHttpServer(McpServer):
    """An MCP server reached over Streamable HTTP: every JSON-RPC message is a
    POST to one URL, and the answer comes back as JSON or as a short SSE
    stream. A session id the server hands out on initialize is sent back on
    every later request. Redirects are not followed, so configured headers
    (often a bearer token) never reach a host the config did not name."""

    def __init__(self, name: str, url: str, headers: dict | None = None):
        self.name = sanitize_name(name)
        self.url = url
        self.headers = {str(k): str(v) for k, v in (headers or {}).items()}
        self.tools: list[dict] = []
        self._session_id: str | None = None
        self._protocol: str | None = None
        self._lock = threading.Lock()
        self._next_id = 0
        self._client = None

    def start(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        import httpx
        if not self.url.startswith(("https://", "http://")):
            raise McpError(f"{self.name}: url must start with https:// or http://")
        self._client = httpx.Client(follow_redirects=False)
        init = self._request("initialize", {
            "protocolVersion": HTTP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "silkcode", "version": __version__},
        }, timeout)
        self._protocol = init.get("protocolVersion") or HTTP_PROTOCOL_VERSION
        self._notify("notifications/initialized", {})
        self.tools = self._request("tools/list", {}, timeout).get("tools", [])

    def _post(self, msg: dict, timeout: float):
        if self._client is None:
            raise McpError(f"{self.name}: server is not connected")
        headers = {**self.headers, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        return self._client.stream("POST", self.url, json=msg, headers=headers, timeout=timeout)

    def _request(self, method: str, params: dict, timeout: float = DEFAULT_TIMEOUT) -> dict:
        import httpx
        with self._lock:
            self._next_id += 1
            msg_id = self._next_id
        try:
            with self._post({"jsonrpc": "2.0", "id": msg_id, "method": method,
                             "params": params}, timeout) as resp:
                if resp.status_code >= 300:  # a redirect is an error, not a destination
                    raise McpError(f"{self.name}: '{method}' failed: HTTP {resp.status_code}")
                if resp.headers.get("mcp-session-id"):
                    self._session_id = resp.headers["mcp-session-id"]
                if resp.headers.get("content-type", "").startswith("text/event-stream"):
                    msg = self._read_sse(resp, msg_id)
                else:
                    try:
                        msg = json.loads(resp.read())
                    except ValueError as exc:
                        raise McpError(f"{self.name}: '{method}' returned non-JSON") from exc
        except httpx.HTTPError as exc:
            raise McpError(f"{self.name}: '{method}' failed: {exc}") from exc
        if not isinstance(msg, dict):
            raise McpError(f"{self.name}: '{method}' returned an unexpected response")
        if msg.get("error"):
            raise McpError(f"{self.name}: {msg['error'].get('message', 'unknown error')}")
        return msg.get("result") or {}

    def _read_sse(self, resp, msg_id: int) -> dict:
        data: list[str] = []
        for line in resp.iter_lines():
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
                continue
            if line or not data:
                continue  # event:, id:, comments; or a blank line with no data
            try:
                msg = json.loads("\n".join(data))
            except ValueError:
                msg = None
            data = []
            if isinstance(msg, dict) and msg.get("id") == msg_id:
                return msg
        raise McpError(f"{self.name}: the event stream ended without a response")

    def _notify(self, method: str, params: dict) -> None:
        import httpx
        try:
            with self._post({"jsonrpc": "2.0", "method": method, "params": params},
                            DEFAULT_TIMEOUT) as resp:
                if resp.status_code >= 300:  # a redirect is an error, not a destination
                    raise McpError(f"{self.name}: '{method}' failed: HTTP {resp.status_code}")
        except httpx.HTTPError as exc:
            raise McpError(f"{self.name}: '{method}' failed: {exc}") from exc

    def stop(self) -> None:
        if self._client is None:
            return
        if self._session_id:
            try:  # end the session politely; servers may answer 405
                self._client.delete(self.url, timeout=5, headers={
                    **self.headers, "Mcp-Session-Id": self._session_id})
            except Exception:
                pass
        self._client.close()
        self._client = None


def server_from_config(name: str, cfg: dict) -> McpServer:
    if cfg.get("url"):
        return McpHttpServer(name, cfg["url"], cfg.get("headers"))
    return McpServer(name, cfg.get("command", ""), cfg.get("args"), cfg.get("env"))


class McpManager:
    def __init__(self, servers_cfg: dict):
        self.servers: dict[str, McpServer] = {}
        self.errors: dict[str, str] = {}
        self._tool_map: dict[str, tuple[McpServer, str]] = {}
        for name, cfg in servers_cfg.items():
            server = server_from_config(name, cfg)
            try:
                server.start()
            except McpError as exc:
                self.errors[server.name] = str(exc)
                continue
            self.servers[server.name] = server
            for tool in server.tools:
                qualified = f"mcp__{server.name}__{tool['name']}"
                self._tool_map[qualified] = (server, tool["name"])

    def has_tool(self, qualified: str) -> bool:
        return qualified in self._tool_map

    def tool_schemas(self) -> list[dict]:
        schemas = []
        for qualified, (server, tool_name) in self._tool_map.items():
            tool = next(t for t in server.tools if t["name"] == tool_name)
            schemas.append({
                "type": "function",
                "function": {
                    "name": qualified,
                    "description": f"[MCP: {server.name}] {tool.get('description', '')}",
                    "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
                },
            })
        return schemas

    def call(self, qualified: str, arguments: dict) -> str:
        entry = self._tool_map.get(qualified)
        if entry is None:
            raise McpError(f"unknown MCP tool '{qualified}'")
        server, tool_name = entry
        return server.call(tool_name, arguments)

    def close(self) -> None:
        for server in self.servers.values():
            server.stop()
