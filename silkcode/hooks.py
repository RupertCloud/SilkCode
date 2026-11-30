"""Project hooks: shell commands a project runs around the agent's tools.

A project may keep `.silkcode/hooks.json`:

    {
      "before_command": [
        {"match": "^git push", "run": "pytest -q", "block": true}
      ],
      "after_edit": [
        {"match": "\\.py$", "run": "ruff check {path}"}
      ]
    }

before_command  runs before a command the agent wants to run, when `match`
                (a regular expression) is found in that command. With
                "block": true, a non-zero exit stops the agent's command and
                the hook's output goes to the model instead.
after_edit      runs after the agent writes or edits a file whose
                workspace-relative path matches. `{path}` is replaced by that
                path, shell-quoted. The output is added to the tool result.

The file is repository content, so it is never trusted on sight: the first
time a session would run hooks from it, the user is asked, and the answer
holds only for that exact file content. Every hook command also passes the
normal permission check, so plan mode and denied commands still apply.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex

from .workspace import Workspace

HOOKS_RELPATH = ".silkcode/hooks.json"
EVENTS = ("before_command", "after_edit")
HOOK_TIMEOUT = 120
MAX_HOOK_OUTPUT = 4000


def load_hooks(ws: Workspace) -> tuple[dict, str | None, str | None]:
    """Return (hooks by event, content digest, error). Missing file: ({}, None, None)."""
    path = ws.root / HOOKS_RELPATH
    try:
        raw = path.read_text()
    except (OSError, ValueError):
        return {}, None, None
    digest = hashlib.sha256(raw.encode()).hexdigest()
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return {}, digest, f"{HOOKS_RELPATH} is not valid JSON: {exc}"
    if not isinstance(data, dict):
        return {}, digest, f"{HOOKS_RELPATH} must be a JSON object"
    hooks: dict[str, list[dict]] = {}
    for event in EVENTS:
        entries = data.get(event) or []
        if not isinstance(entries, list):
            return {}, digest, f"{HOOKS_RELPATH}: {event} must be a list"
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict) or not isinstance(entry.get("run"), str) \
                    or not entry["run"].strip():
                return {}, digest, f"{HOOKS_RELPATH}: {event}[{i}] needs a \"run\" command"
            try:
                re.compile(str(entry.get("match") or ""))
            except re.error as exc:
                return {}, digest, f"{HOOKS_RELPATH}: {event}[{i}] has a bad match pattern: {exc}"
        hooks[event] = entries
    unknown = sorted(set(data) - set(EVENTS))
    if unknown:
        return {}, digest, f"{HOOKS_RELPATH}: unknown event(s) {', '.join(unknown)}"
    return hooks, digest, None


class HookRunner:
    """Runs one agent's project hooks, asking the user once per file content."""

    def __init__(self, permissions):
        self.permissions = permissions
        self._trusted: set[str] = set()
        self._refused: set[str] = set()

    def _matching(self, ws: Workspace, event: str, subject: str) -> list[dict]:
        hooks, digest, _error = load_hooks(ws)
        entries = [e for e in hooks.get(event, [])
                   if re.search(str(e.get("match") or ""), subject)]
        if not entries or digest in self._refused:
            return []
        if digest not in self._trusted:
            listing = "\n".join(f"  {e['run']}" for es in hooks.values() for e in es)
            answer = self.permissions.asker(
                f"This project's {HOOKS_RELPATH} wants to run these commands around "
                f"the agent's tools:\n{listing}\nAllow hooks from this file?")
            if answer in ("yes", "always"):
                self._trusted.add(digest)
            else:
                self._refused.add(digest)
                return []
        return entries

    def _run(self, ws: Workspace, command: str) -> tuple[bool, str]:
        from .tools import shell
        if not self.permissions.check_command(command):
            return True, f"hook not run (permission denied): {command}"
        output = shell.run_command(ws, command, timeout=HOOK_TIMEOUT)
        ok = bool(re.search(r"^(\[sandbox\] )?exit code: 0$", output, re.MULTILINE))
        if len(output) > MAX_HOOK_OUTPUT:
            output = output[:MAX_HOOK_OUTPUT] + "\n... [hook output truncated]"
        return ok, f"$ {command}\n{output}"

    def before_command(self, ws: Workspace, command: str) -> str | None:
        """None to go ahead; otherwise the reason the command was blocked."""
        for entry in self._matching(ws, "before_command", command):
            ok, report = self._run(ws, entry["run"])
            if not ok and entry.get("block"):
                return (f"Blocked by a project hook in {HOOKS_RELPATH}. "
                        f"Fix what it reports, then retry.\n{report}")
        return None

    def after_edit(self, ws: Workspace, rel_path: str) -> str:
        """Hook reports to append to the edit's tool result ('' when none ran)."""
        reports = []
        for entry in self._matching(ws, "after_edit", rel_path):
            command = entry["run"].replace("{path}", shlex.quote(rel_path))
            reports.append(self._run(ws, command)[1])
        if not reports:
            return ""
        return "\n\n[Project hook output]\n" + "\n\n".join(reports)
