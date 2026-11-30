"""The agent loop: model calls, tool dispatch, permissions, checkpoints."""

from __future__ import annotations

import json
import platform
import re
from enum import Enum
from typing import Callable

from ..checkpoints import Checkpoints
from ..permissions import PermissionManager
from ..providers.base import (AuthError, ChatResult, ModelProvider, ProviderError, ToolCall,
                              TransientProviderError, Usage)
from ..tools import TOOLS, openai_schemas
from ..workspace import ToolError, Workspace
from .loopguard import LoopGuard
from .prompts import SYSTEM_PROMPT

MAX_STEPS = 40


class StopReason(str, Enum):
    """Why the last turn ended. ERROR means run_turn raised."""
    DONE = "done"            # the model answered without asking for a tool
    STOPPED = "stopped"      # the user stopped the turn
    MAX_STEPS = "max_steps"  # hit MAX_STEPS
    LOOP = "loop"            # repeated itself after being warned once
    BUDGET = "budget"        # the conversation's token or dollar cap is used up
    ERROR = "error"


LOOP_WARNING = ("\n\n[Silk Code: you {desc}. Repeating it will not change the result. "
                "Try a different approach, or stop and tell the user what is blocking you. "
                "If it happens again, this turn ends.]")

# Context compaction (SRS section 24). Token counts are estimated at ~4
# characters per token; compaction triggers when the estimate exceeds the
# budget and never touches the most recent turns.
DEFAULT_CONTEXT_TOKENS = 100_000
KEEP_RECENT_TOOL_RESULTS = 6
CHECKPOINT_MARKER = "[Checkpoint of earlier work, written after context trimming]\n"
TRUNCATED_TOOL_CHARS = 500

# Check work before finishing: when a turn changed files and the model ends it
# without having run the tests since, the loop runs them once itself.
VERIFY_CALL_PREFIX = "silk_verify_"
VERIFY_FAILED_NOTE = ("\n\n[Silk Code ran the project's tests after your changes and they "
                      "failed. Fix the failures, or tell the user why you cannot.]")
EXIT_OK = re.compile(r"^(\[sandbox\] )?exit code: 0$", re.MULTILINE)
EXIT_FAILED = re.compile(r"^(\[sandbox\] )?exit code: [1-9]\d*$", re.MULTILINE)
LESSON_NOTE = ("\n\n[Silk Code: this command failed earlier in this turn and passes now. "
               "If what fixed it is a lesson for this project, not a one-off typo, save it "
               "with remember(kind=\"failure\"): what failed, why, and what fixed it.]")

# on_event(kind, data): kind in {"text", "tool_start", "tool_result"}
EventHandler = Callable[[str, object], None]


class Agent:
    def __init__(
        self,
        provider: ModelProvider,
        model: str,
        workspace: Workspace,
        permissions: PermissionManager,
        checkpoints: Checkpoints | None = None,
        on_event: EventHandler | None = None,
        context: str | None = None,
        mcp=None,
        max_context_tokens: int = DEFAULT_CONTEXT_TOKENS,
        session_id: int | None = None,
        attribution: bool = True,
        lock_owner: str | None = None,
        redact_output: bool = True,
        summarizer=None,
        budget=None,
        fallbacks=None,
        verify: bool = False,
    ):
        # `verify`: run the project's tests once at the end of a turn that
        # changed files without testing them since (see _verify_before_done).
        # `summarizer` (optional): transcript -> checkpoint text, run on a
        # configured light model (lightmodel.py). When present, turns that
        # compaction is about to drop are summarized into a checkpoint
        # instead of vanishing.
        self.summarizer = summarizer
        self.budget = budget  # silkcode.budget.Budget, or None for no cap
        # [(provider, model)] tried in order when the model is unreachable
        # (TransientProviderError). Sticky for the rest of the turn; the next
        # turn tries the configured model first again.
        self.fallbacks: list[tuple[ModelProvider, str]] = list(fallbacks or [])
        self._failed_over: tuple[ModelProvider, str] | None = None
        self.provider = provider
        self.model = model
        self.workspace = workspace
        self.permissions = permissions
        self.checkpoints = checkpoints or Checkpoints()
        self.on_event: EventHandler = on_event or (lambda kind, data: None)
        self.mcp = mcp
        self.session_id = session_id
        self.attribution = attribution
        # Owner identity for the advisory per-workspace lock (e.g. "session-3").
        # None means the agent does not hold/refresh the workspace lock.
        self._lock_owner = lock_owner
        self.usage = Usage()
        self.stop_requested = False
        self.last_stop = StopReason.DONE
        self._loop_guard = LoopGuard()
        self.max_context_tokens = max_context_tokens
        self.trimmed_messages = 0
        # Per-owner optimistic-concurrency registry for the file tools: this
        # agent's reads/writes never mask another session's stale base.
        self._fp_registry: dict = {}
        # Where this turn's instructions came from, so the permission gate
        # can tell the human whether an outward-facing action traces back to
        # their request or to something the agent read.
        from ..provenance import TurnProvenance
        self.provenance = TurnProvenance()
        if hasattr(permissions, "watch"):
            permissions.watch(self.provenance)
        # Literal credentials this installation holds, so tool output that
        # happens to print one is scrubbed before it reaches the provider.
        # Resolved once per agent: it reads the config and the environment.
        self._known_secrets: tuple[str, ...] = ()
        if redact_output:
            try:
                from ..config import Config
                from ..redact import known_secrets
                self._known_secrets = known_secrets(Config.load())
            except Exception:
                pass  # never let redaction setup stop an agent from starting
        self.redact_output = redact_output
        self.verify = verify
        from ..hooks import HookRunner
        self.hooks = HookRunner(permissions)
        self._unverified_edits = False
        self._verified_this_turn = False
        system = SYSTEM_PROMPT.format(root=workspace.root, platform=platform.platform())
        if context:
            system += "\n" + context
        self._base_system = system
        self.messages: list[dict] = [{"role": "system", "content": system}]

    def set_workspace(self, workspace: "Workspace", context: str) -> None:
        """Point this agent at a different project. The conversation (including
        checkpoints and attribution) is kept; the system prompt is regenerated
        with the new root and context so the model orients on the new project."""
        self.workspace = workspace
        system = SYSTEM_PROMPT.format(root=workspace.root, platform=platform.platform())
        if context:
            system += "\n" + context
        self._base_system = system
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0]["content"] = system
        self.trimmed_messages = 0  # stale trim note refers to the old project
        self.checkpoints.begin()

    def run_turn(self, user_input: str) -> str:
        from ..tools.git import clear_attribution, set_attribution
        if self.attribution:
            set_attribution(model=f"{self.provider.name}/{self.model}", session=self.session_id)
        self.stop_requested = False
        self.checkpoints.begin()
        self.provenance.begin(user_input)
        self._note_project_sources()
        self.messages.append({"role": "user", "content": user_input})
        self.last_stop = StopReason.ERROR  # until a return below says otherwise
        self._loop_guard.reset()
        self._failed_over = None
        loop_warned = False
        loop_desc = None
        self._unverified_edits = False
        self._verified_this_turn = False
        self._failed_commands: set[str] = set()
        try:
            for _ in range(MAX_STEPS):
                over = self.budget.exceeded(self.usage) if self.budget else None
                if over:
                    self.last_stop = StopReason.BUDGET
                    return (f"Stopped: {over}. Raise \"budget\" in the config, "
                            "or start a new conversation.")
                result = self._call_model()
                self.usage.add(result.usage)
                self._append_assistant(result)
                if not result.tool_calls:
                    if self._verify_before_done():
                        continue  # tests failed: the model gets one more look
                    self.last_stop = StopReason.DONE
                    return result.content
                for call in result.tool_calls:
                    if self.stop_requested:
                        output = "Cancelled: the user stopped this turn."
                    elif loop_desc:
                        output = "Cancelled: the turn ended because the agent was repeating itself."
                    else:
                        output = self._execute_tool(call)
                        found = self._loop_guard.record(call.name, call.arguments, output)
                        if found and loop_warned:
                            loop_desc = found
                        elif found:
                            loop_warned = True
                            output += LOOP_WARNING.format(desc=found)
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": self._scrub(output),
                    })
                if self.stop_requested:
                    self.last_stop = StopReason.STOPPED
                    return "Stopped by user."
                if loop_desc:
                    self.last_stop = StopReason.LOOP
                    return (f"Stopped: the agent {loop_desc}, even after a warning. "
                            "Try rephrasing the request or adding detail.")
            self.last_stop = StopReason.MAX_STEPS
            return "Stopped: reached the maximum number of agent steps for one turn."
        finally:
            clear_attribution()  # attribution never outlives the turn
            self.provenance.end()  # nor does what this turn read

    def _verify_before_done(self) -> bool:
        """Run the tests once if this turn changed files and nothing has run
        them since. Returns True when they failed and the model should go on.

        The run is recorded as a run_tests call so the transcript, the GUI and
        the next turn all see exactly what happened.
        """
        if not (self.verify and self._unverified_edits) or self._verified_this_turn \
                or self.stop_requested:
            return False
        self._verified_this_turn = True
        from ..tools import testing
        try:
            command = testing.detect_test_command(self.workspace)
        except Exception:
            command = None
        if not command or not self.permissions.check_command(command):
            return False
        call_id = f"{VERIFY_CALL_PREFIX}{len(self.messages)}"
        args = {"command": command}
        self.messages.append({"role": "assistant", "content": "", "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": "run_tests", "arguments": json.dumps(args)}}]})
        self.on_event("tool_start", {"name": "run_tests", "args": args})
        try:
            output = testing.run_tests(self.workspace, command)
        except Exception as exc:
            output = f"Error: {type(exc).__name__}: {exc}"
        failed = not EXIT_OK.search(output)
        if failed:
            output += VERIFY_FAILED_NOTE
        self._note_source("run_tests", args, output)
        self.on_event("tool_result", {"name": "run_tests", "output": output})
        self.messages.append({"role": "tool", "tool_call_id": call_id,
                              "content": self._scrub(output)})
        return failed

    def _track_verification(self, tool, args: dict, changed: str | None = None) -> None:
        """Note whether project files changed since the tests last ran.
        Silk Code's own state (.silkcode/: memory, plan) does not count."""
        if tool.kind == "write":
            if not (changed or "").replace("\\", "/").startswith(".silkcode/"):
                self._unverified_edits = True
        elif tool.name == "run_tests":
            self._unverified_edits = False
        elif tool.name == "run_command":
            from ..tools import testing
            try:
                test_command = testing.detect_test_command(self.workspace)
            except Exception:
                test_command = None
            if test_command and test_command in str(args.get("command") or ""):
                self._unverified_edits = False

    def _lesson_nudge(self, command: str, output: str) -> str:
        """A command that failed and now passes usually means something was
        learned. Suggest saving it as a failure memory; the model decides."""
        if EXIT_FAILED.search(output):
            self._failed_commands.add(command)
        elif EXIT_OK.search(output) and command in self._failed_commands:
            self._failed_commands.discard(command)
            return LESSON_NOTE
        return ""

    def _scrub(self, output: str) -> str:
        """Remove credentials from tool output before it joins the
        conversation - which is to say, before it is sent to the provider.

        A backstop for the ordinary case: a `printenv`, a `cat .env`, a stack
        trace carrying a connection string. It is not a boundary and cannot
        be one; the boundaries are the sandbox never holding a credential as
        a string, an owner-only config file, and the permission gate.
        """
        if not self.redact_output:
            return output
        try:
            from ..redact import redact
            return redact(output, extra=self._known_secrets)
        except Exception:
            # A failure here must never lose the tool's result: the agent
            # needs it to make progress, and redaction is the backstop.
            return output

    def request_stop(self) -> None:
        """Stop after the current model call or tool finishes."""
        self.stop_requested = True

    def repair_dangling_tool_calls(self) -> None:
        """Append cancelled tool results if a turn was interrupted mid-call,
        so the message history stays valid for the next request."""
        if not self.messages:
            return
        last = self.messages[-1]
        if last.get("role") == "assistant" and last.get("tool_calls"):
            for tc in last["tool_calls"]:
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": "Cancelled: the user interrupted this turn.",
                })

    # ---- context compaction (SRS section 24) -------------------------------

    def context_tokens(self) -> int:
        """Rough token estimate for the current conversation."""
        chars = 0
        for m in self.messages:
            chars += len(str(m.get("content") or ""))
            for tc in m.get("tool_calls") or []:
                chars += len(tc["function"]["name"]) + len(tc["function"]["arguments"])
        return chars // 4

    def _compact(self) -> None:
        if self.context_tokens() <= self.max_context_tokens:
            return
        # Stage 1: truncate all but the most recent tool results.
        tool_messages = [m for m in self.messages if m.get("role") == "tool"]
        for m in tool_messages[:-KEEP_RECENT_TOOL_RESULTS]:
            content = str(m.get("content") or "")
            if len(content) > TRUNCATED_TOOL_CHARS:
                m["content"] = content[:TRUNCATED_TOOL_CHARS] + "\n...[old output truncated to save context]"
        # Stage 2: drop the oldest turns, always cutting at a user-message
        # boundary so assistant/tool pairs stay intact. What is dropped is
        # collected first: with a light model configured it becomes a
        # checkpoint instead of vanishing.
        dropped: list[dict] = []
        while self.context_tokens() > self.max_context_tokens:
            user_indices = [i for i, m in enumerate(self.messages) if m.get("role") == "user"]
            if len(user_indices) < 2:
                break  # only the current turn remains; nothing left to drop
            start, end = user_indices[0], user_indices[1]
            self.trimmed_messages += end - start
            dropped.extend(self.messages[start:end])
            del self.messages[start:end]
        if dropped:
            self._write_checkpoint(dropped)
        if self.trimmed_messages:
            self.messages[0]["content"] = (
                self._base_system
                + f"\n[Context note: {self.trimmed_messages} earlier messages were trimmed to fit "
                "the context window. Re-read files or re-run searches if you need that information.]"
            )

    def _write_checkpoint(self, dropped: list[dict]) -> None:
        """Summarize dropped turns into one checkpoint message, replacing any
        earlier checkpoint (its text joins the input, so nothing stacks).

        The checkpoint is history the agent wrote about itself, so it is
        inserted as an assistant message: it must never read as the user
        speaking, and never carry a user message's authority.
        """
        if self.summarizer is None:
            return
        parts = []
        for i, m in enumerate(self.messages):
            content = str(m.get("content", ""))
            if m.get("role") == "assistant" and content.startswith(CHECKPOINT_MARKER):
                parts.append(content[len(CHECKPOINT_MARKER):])
                del self.messages[i]
                break
        for m in dropped:
            content = str(m.get("content") or "")
            calls = " ".join(tc["function"]["name"] for tc in m.get("tool_calls") or [])
            if content or calls:
                parts.append(f"{m.get('role', '?')}: {calls + ' ' if calls else ''}{content}")
        try:
            checkpoint = self.summarizer("\n".join(parts))
        except Exception:
            return  # compaction must never break the turn; the trim stands
        if not checkpoint:
            return
        self.messages.insert(1, {"role": "assistant",
                                 "content": CHECKPOINT_MARKER + checkpoint})

    def _call_model(self) -> ChatResult:
        self._compact()
        schemas = openai_schemas()
        if self.mcp is not None:
            schemas = schemas + self.mcp.tool_schemas()
        candidates = [self._failed_over] if self._failed_over else [(self.provider, self.model)]
        if not self._failed_over:
            candidates += self.fallbacks
        first_error: TransientProviderError | None = None
        for i, (provider, model) in enumerate(candidates):
            streamed = False
            try:
                result = None
                for kind, data in provider.stream(model, self.messages, tools=schemas):
                    if kind == "text":
                        streamed = True
                        self.on_event("text", data)
                    elif kind == "result":
                        result = data
                if result is None:
                    raise ProviderError(f"{provider.name}: stream ended without a result")
            except (TransientProviderError, AuthError) as exc:
                # The configured model's key problem is the user's to fix: say so.
                # A fallback's is only a reason to try the next one.
                if streamed or (i == 0 and not isinstance(exc, TransientProviderError)):
                    raise
                first_error = first_error or exc
                if i + 1 < len(candidates):
                    nxt = candidates[i + 1]
                    self.on_event("notice", f"{provider.name}/{model} is unavailable ({exc}). "
                                            f"Trying {nxt[0].name}/{nxt[1]} for the rest of this turn.")
                continue
            if i > 0:
                self._failed_over = (provider, model)
            return result
        raise first_error

    def _append_assistant(self, result: ChatResult) -> None:
        message: dict = {"role": "assistant", "content": result.content or ""}
        if result.tool_calls:
            message["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": c.arguments},
                }
                for c in result.tool_calls
            ]
        self.messages.append(message)

    def _execute_tool(self, call: ToolCall) -> str:
        tool = TOOLS.get(call.name)
        if tool is None and not (self.mcp is not None and self.mcp.has_tool(call.name)):
            return f"Error: unknown tool '{call.name}'"
        try:
            args = json.loads(call.arguments or "{}")
        except json.JSONDecodeError as exc:
            return f"Error: invalid tool arguments (not JSON): {exc}"
        if not isinstance(args, dict):
            return "Error: tool arguments must be a JSON object"
        self.on_event("tool_start", {"name": call.name, "args": args})
        if tool is None:
            output = self._execute_mcp(call.name, args)
            # An MCP result is the least trusted content the agent sees: it
            # came off the network, through a server this process does not own.
            self._note_source(call.name, args, output)
            self.on_event("tool_result", {"name": call.name, "output": output})
            return output
        try:
            output = self._run_with_permissions(tool, args)
        except ToolError as exc:
            output = f"Error: {exc}"
        except TypeError as exc:
            output = f"Error: bad arguments for {call.name}: {exc}"
        except Exception as exc:  # surface unexpected failures to the model
            output = f"Error: {type(exc).__name__}: {exc}"
        self._note_source(call.name, args, output)
        self.on_event("tool_result", {"name": call.name, "output": output})
        return output

    def _note_project_sources(self) -> None:
        """Record what the repository put in front of the model before this
        turn started.

        SILKCODE.md, project memory and the skill descriptions reach the
        conversation without any tool being called, so nothing else in the
        turn would ever record them — they are the one input the provenance
        record used to miss entirely. Re-read each turn rather than cached
        from start-up: the agent edits files, and one of the files it can edit
        is the one telling it what to do.
        """
        try:
            from ..context import project_sources
            for label, text in project_sources(self.workspace):
                self.provenance.record(label, text, kind="file",
                                       addressed_to_agent=True)
        except Exception:
            pass  # provenance is context for a human, never a failure path

    def _note_source(self, name: str, args: dict, output: str) -> None:
        """Record what this turn read. Tool output describes the world; it
        never carries the authority to approve an action."""
        try:
            detail = args.get("path") or args.get("command") or args.get("url") or ""
            label = f"{name}({str(detail)[:60]})" if detail else name
            self.provenance.record(label, str(output), kind="tool")
        except Exception:
            pass  # provenance is context for a human, never a failure path

    def _execute_mcp(self, qualified: str, args: dict) -> str:
        if not self.permissions.check_mcp(qualified):
            return "User denied permission to call this MCP tool."
        try:
            return self.mcp.call(qualified, args)
        except Exception as exc:
            return f"Error: {type(exc).__name__}: {exc}"

    def _run_with_permissions(self, tool, args: dict) -> str:
        if tool.kind == "write":
            if tool.path_of is not None:
                raw_path = str(tool.path_of(args, self.workspace))
            else:
                raw_path = str(args.get("path", ""))
            resolved = self.workspace.resolve(raw_path)
            if not self.permissions.check_write(self.workspace.relative(resolved)):
                if self.permissions.mode == "plan":
                    return ("Plan mode is read-only: investigate and propose, "
                            "do not modify. Write the steps with propose_plan "
                            "and ask the user to approve by switching mode.")
                return "User denied permission to modify this file."
            self.checkpoints.snapshot(resolved)
        elif tool.kind == "command":
            if tool.command_of is not None:
                command = str(tool.command_of(args, self.workspace) or "")
            else:
                command = str(args.get("command") or "")
            if command and not self.permissions.check_command(command):
                if self.permissions.mode == "plan":
                    return ("Plan mode runs read-only commands only. Note the "
                            "step in your plan instead; it runs once the user "
                            "approves and switches mode.")
                return "User denied permission to run this command."
            blocked = self.hooks.before_command(self.workspace, command) if command else None
            if blocked:
                return blocked
        if getattr(tool, "owner_aware", False):
            output = tool.func(self.workspace, _registry=self._fp_registry,
                               _owner=self._lock_owner, **args)
        else:
            output = tool.func(self.workspace, **args)
        changed = str(self.workspace.relative(resolved)) if tool.kind == "write" else None
        self._track_verification(tool, args, changed)  # only reached when the tool succeeded
        if tool.kind == "command" and command and isinstance(output, str):
            output += self._lesson_nudge(command, output)
        if tool.kind == "write":
            output += self.hooks.after_edit(self.workspace, changed)
        return output
