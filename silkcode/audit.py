"""`silkcode audit`: one security report over what steers the agent.

The agent reads SILKCODE.md, project memory and skills without a tool call,
runs project hooks, and starts MCP servers from the config. Each of those is
already guarded where it is used (provenance scan, permission gate, redaction).
This puts them in one place for a person to read before trusting a project:

    high  a credential written into a steering file, a hook that runs a
          high-risk command, or a config file other users can read
    warn  text that tries to give the agent orders, a broken hooks file,
          an MCP server with a literal secret in its environment
    info  what is there (hooks, MCP servers), so nothing runs unseen

Read-only: it changes nothing and starts nothing.
"""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path

from .workspace import Workspace

SEVERITIES = ("high", "warn", "info")


@dataclass
class Finding:
    severity: str
    where: str
    what: str


def _steering_files(ws: Workspace) -> list[tuple[str, str]]:
    """(label, text) for each file that reaches the model without a tool call,
    plus full skill bodies (the agent reads those on request)."""
    from .context import INSTRUCTIONS_FILE, load_project_instructions
    from .memory import MEMORY_RELPATH, load_memory
    from .skills import load_skills

    files: list[tuple[str, str]] = []
    try:
        if text := load_project_instructions(ws):
            files.append((INSTRUCTIONS_FILE, text))
    except Exception:
        pass
    try:
        if text := load_memory(ws):
            files.append((MEMORY_RELPATH, text))
    except Exception:
        pass
    try:
        for skill in load_skills(ws).values():
            files.append((f"skill {skill.name} ({skill.path})",
                          skill.path.read_text(errors="replace")))
    except Exception:
        pass
    return files


def audit(ws: Workspace, config) -> list[Finding]:
    from .hooks import HOOKS_RELPATH, load_hooks
    from .permissions import Risk, classify_command
    from .provenance import scan
    from .redact import findings as secret_kinds

    out: list[Finding] = []

    for label, text in _steering_files(ws):
        for kind in secret_kinds(text):
            out.append(Finding("high", label, f"contains a credential ({kind})"))
        for sighting in scan(text, label, addressed_to_agent=label.startswith(("SILKCODE", ".silkcode"))):
            out.append(Finding("warn", label, f"{sighting.reason}: \"{sighting.excerpt}\""))

    hooks, _digest, error = load_hooks(ws)
    if error:
        out.append(Finding("warn", HOOKS_RELPATH, error))
    for event, entries in hooks.items():
        for entry in entries:
            command = entry["run"]
            risk = classify_command(command)
            severity = "high" if risk == Risk.HIGH else "info"
            out.append(Finding(severity, HOOKS_RELPATH,
                               f"{event} runs `{command}` ({risk.name.lower()} risk)"))
            for kind in secret_kinds(command):
                out.append(Finding("high", HOOKS_RELPATH, f"hook command contains a credential ({kind})"))

    for name, server in (config.data.get("mcp_servers") or {}).items():
        command = str(server.get("command") or "")
        out.append(Finding("info", f"MCP server {name}", f"starts `{command}`"))
        for key, value in (server.get("env") or {}).items():
            if secret_kinds(f"{key}={value}"):
                out.append(Finding("warn", f"MCP server {name}",
                                   f"env {key} holds a literal secret; prefer a variable "
                                   "from your shell environment"))

    path = Path(config.path)
    try:
        mode = path.stat().st_mode
        if mode & (stat.S_IRGRP | stat.S_IROTH):
            out.append(Finding("high", str(path),
                               "the config holds API keys and other users can read it "
                               f"(run: chmod 600 {path})"))
    except OSError:
        pass

    out.sort(key=lambda f: SEVERITIES.index(f.severity))
    return out
