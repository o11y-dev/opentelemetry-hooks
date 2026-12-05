"""Native registration metadata shared by CLI and managed installation."""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from ..parsers.events import _CODEX_EVENTS, _COPILOT_EVENTS, _WINDSURF_EVENT_ALIASES, _ANTIGRAVITY_NATIVE_EVENTS

_CURSOR_EVENTS = [
    "sessionStart",
    "sessionEnd",
    "subagentStart",
    "subagentStop",
    "preToolUse",
    "postToolUse",
    "postToolUseFailure",
    "beforeShellExecution",
    "afterShellExecution",
    "beforeMCPExecution",
    "afterMCPExecution",
    "beforeReadFile",
    "afterFileEdit",
    "beforeSubmitPrompt",
    "stop",
    "preCompact",
    "beforeTabFileRead",
    "afterTabFileEdit",
    "afterAgentResponse",
    "afterAgentThought",
    "workspaceOpen",
]

_CLAUDE_EVENTS = [
    "SessionStart",
    "SessionEnd",
    "SubagentStart",
    "SubagentStop",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "UserPromptSubmit",
    "PreCompact",
    "PostCompact",
    "Stop",
    "PermissionRequest",
    "PermissionDenied",
    "Notification",
    "StopFailure",
    "Setup",
    "InstructionsLoaded",
    "UserPromptExpansion",
    "MessageDisplay",
    "PostToolBatch",
    "TaskCreated",
    "TaskCompleted",
    "TeammateIdle",
    "ConfigChange",
    "CwdChanged",
    "DirectoryAdded",
    "WorktreeRemove",
    "PreModelSwitch",
    "PostModelSwitch",
    "Elicitation",
    "ElicitationResult",
]

# WorktreeCreate replaces worktree creation; FileChanged installs watchers.
# Neither belongs in an automatically installed telemetry observer.
_CLAUDE_MATCHER_EVENTS = {"PreToolUse", "PostToolUse", "PostToolUseFailure"}

_GEMINI_EVENTS = [
    "SessionStart",
    "SessionEnd",
    "BeforeAgent",
    "AfterAgent",
    "BeforeModel",
    "AfterModel",
    "BeforeTool",
    "AfterTool",
    "BeforeToolSelection",
    "Notification",
    "PreCompress",
]

_GEMINI_MATCHER_EVENTS = {"BeforeAgent", "AfterAgent", "BeforeModel", "AfterModel", "BeforeTool", "AfterTool"}

_CODEX_MATCHERS = {
    "SessionStart": "startup|resume|clear|compact",
    "PreToolUse": "*",
    "PermissionRequest": "*",
    "PostToolUse": "*",
}

# Registering transcript callbacks makes the harness write content independently
# of the package's capture policy, so only accept them when explicitly supplied.
_WINDSURF_EVENTS = [event for event in _WINDSURF_EVENT_ALIASES if event != "post_cascade_response_with_transcript"]

_OPENCODE_PLUGIN_SOURCE_FILENAME = "opencode.ts"

_OPENCODE_PLUGIN_FILENAME = "otel-hook.ts"


@dataclass(frozen=True, slots=True)
class ProviderRegistration:
    agent: str
    events: tuple[str, ...]
    format: str
    user_path: tuple[str, ...]
    project_path: tuple[str, ...]
    version: int | None = None
    matcher_events: frozenset[str] = frozenset()
    matchers: Mapping[str, str] | None = None
    availability: tuple[tuple[str, tuple[str, ...]], ...] = ()
    detection_rank: int = 0


PROVIDERS = MappingProxyType(
    {
        "cursor": ProviderRegistration(
            "cursor",
            tuple(_CURSOR_EVENTS),
            "flat",
            (".cursor", "hooks.json"),
            (".cursor", "hooks.json"),
            version=1,
            availability=(("home", (".cursor",)), ("command", ("cursor",))),
            detection_rank=0,
        ),
        "windsurf": ProviderRegistration(
            "windsurf",
            tuple(_WINDSURF_EVENTS),
            "flat",
            (".codeium", "windsurf", "hooks.json"),
            (".windsurf", "hooks.json"),
            availability=(("home", (".codeium", "windsurf")), ("command", ("windsurf",))),
            detection_rank=5,
        ),
        "claude": ProviderRegistration(
            "claude",
            tuple(_CLAUDE_EVENTS),
            "nested",
            (".claude", "settings.json"),
            (".claude", "settings.json"),
            matcher_events=frozenset(_CLAUDE_MATCHER_EVENTS),
            availability=(("home", (".claude",)), ("command", ("claude",))),
            detection_rank=1,
        ),
        "copilot": ProviderRegistration(
            "copilot",
            tuple(_COPILOT_EVENTS),
            "flat",
            (".copilot", "hooks", "otel-hooks.json"),
            (".github", "hooks", "otel-hooks.json"),
            version=1,
            availability=(("command", ("gh",)), ("project", (".github",))),
            detection_rank=2,
        ),
        "gemini": ProviderRegistration(
            "gemini",
            tuple(_GEMINI_EVENTS),
            "nested",
            (".gemini", "settings.json"),
            (".gemini", "settings.json"),
            matcher_events=frozenset(_GEMINI_MATCHER_EVENTS),
            availability=(("home", (".gemini",)), ("command", ("gemini",))),
            detection_rank=3,
        ),
        "codex": ProviderRegistration(
            "codex",
            tuple(_CODEX_EVENTS),
            "nested",
            (".codex", "hooks.json"),
            (".codex", "hooks.json"),
            matchers=MappingProxyType(dict(_CODEX_MATCHERS)),
            availability=(("home", (".codex",)), ("command", ("codex",))),
            detection_rank=6,
        ),
        "opencode": ProviderRegistration(
            "opencode",
            (),
            "plugin",
            (".config", "opencode", "plugins", _OPENCODE_PLUGIN_FILENAME),
            (".opencode", "plugins", _OPENCODE_PLUGIN_FILENAME),
            availability=(("command", ("opencode",)), ("home", (".config", "opencode"))),
            detection_rank=4,
        ),
        "antigravity": ProviderRegistration(
            "antigravity",
            tuple(sorted(_ANTIGRAVITY_NATIVE_EVENTS)),
            "groups",
            (".gemini", "config", "hooks.json"),
            (".agents", "hooks.json"),
            matcher_events=frozenset({"PreToolUse", "PostToolUse"}),
            availability=(("home", (".gemini", "antigravity-cli")), ("command", ("agy",))),
            detection_rank=7,
        ),
    }
)
SUPPORTED_AGENTS = tuple(PROVIDERS)
