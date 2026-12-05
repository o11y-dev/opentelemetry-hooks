"""Shared callback pairs with explicit operation-scope applicability."""

CALLBACK_PAIRS = {
    'PreToolUse': {'PostToolUse', 'PostToolUseFailure'},
    'BeforeShellExecution': {'AfterShellExecution'},
    'BeforeMCPExecution': {'AfterMCPExecution'},
    'SubagentStart': {'SubagentStop'},
    'BeforeModel': {'AfterModel'},
    'BeforeReadFile': {'AfterReadFile'},
    'BeforeFileEdit': {'AfterFileEdit'},
}

STREAM_SCOPE_PAIRS = {name: CALLBACK_PAIRS[name] for name in (
    'PreToolUse', 'BeforeShellExecution', 'BeforeMCPExecution', 'SubagentStart',
)}
