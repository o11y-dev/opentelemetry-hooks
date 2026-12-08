"""SDK-free managed registration, detection and duplicate suppression.

Machine settings are separate from the current-user ``setup --global`` command.
Only entries bearing this package's explicit registration marker are owned here.
"""
import copy
import os
import shlex
import sys

from .config import claude_settings_paths, _load_json_config
from .registration.catalog import PROVIDERS
from .registration.formats import FORMATS, validate_document
from .registration.storage import write_json as write_registration_json


def registration_path(agent: str, scope: str) -> str:
    if scope == "user":
        return os.path.expanduser("~/.claude/settings.json" if agent == "claude" else "~/.cursor/hooks.json")
    if agent == "claude":
        return claude_settings_paths()[0]
    if sys.platform == "darwin":
        return "/Library/Application Support/Cursor/hooks.json"
    if sys.platform == "win32":
        return os.path.join(os.getenv("ProgramData", r"C:\ProgramData"), "Cursor", "hooks.json")
    return "/etc/cursor/hooks.json"


def _events(agent: str) -> list[str]:
    return list(PROVIDERS[agent].events)


def _marked(hook: dict, scope: str) -> bool:
    command = hook.get("command", "")
    args = hook.get("args", [])
    text = command + " " + " ".join(str(a) for a in args)
    marker = "--managed" if scope == "machine" else "--registration-scope user"
    return ("otel-hook" in text or "otel_hook" in text) and marker in text


def _commands(doc: dict, agent: str, event_name: str | None = None):
    spec = PROVIDERS[agent]
    strategy = FORMATS[spec.format]
    for hooks in strategy.containers(doc):
        for event, entries in hooks.items():
            if event_name is not None and event != event_name:
                continue
            for entry in entries:
                yield from strategy.handlers(entry, event, spec)


def _target_exists(hook: dict) -> bool:
    args = hook.get("args", [])
    if "-File" in args:
        target = args[args.index("-File") + 1]
    elif args:
        target = hook.get("command", "")
    else:
        tokens = shlex.split(hook.get("command", ""), posix=sys.platform != "win32")
        if "-File" in tokens:
            target = tokens[tokens.index("-File") + 1].strip('"')
        else:
            target = tokens[0].strip('"') if tokens else ""
    return os.path.isabs(target) and os.path.isfile(target)


def _validate(doc: dict, agent: str) -> None:
    validate_document(doc, PROVIDERS[agent])


def _write(path: str, doc: dict) -> None:
    write_registration_json(path, doc, ensure_ascii=False, new_mode=0o644)


def _remove(doc: dict, agent: str, scope: str) -> None:
    spec = PROVIDERS[agent]
    FORMATS[spec.format].remove(doc, spec, lambda handler: _marked(handler, scope))


def command(executable: str, agent: str, scope: str) -> dict:
    args = ["--" + agent, "--managed"] if scope == "machine" else ["--" + agent, "--registration-scope", "user"]
    if sys.platform == "win32":
        if executable.lower().endswith(".ps1"):
            prefix = ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", executable]
            if agent == "claude":
                return {"type": "command", "command": "powershell.exe", "args": prefix + args, "timeout": 10}
            value = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "' + executable + '" ' + " ".join(args)
            return {"command": value, "timeout": 10}
        if agent == "claude":
            return {"type": "command", "command": executable, "args": args, "timeout": 10}
        value = '"' + executable + '" ' + " ".join(args)
    else:
        value = shlex.quote(executable) + " " + " ".join(args)
    return {**({"type": "command"} if agent == "claude" else {}), "command": value, "timeout": 10}


def register(agent: str, scope: str, executable: str) -> dict:
    if not os.path.isabs(executable) or not os.path.isfile(executable):
        raise ValueError("registration requires an existing absolute executable path")
    if os.path.basename(executable).lower() not in {"otel-hook", "otel-hook.exe", "otel-hook.ps1"}:
        raise ValueError("executable must be the installed otel-hook command")
    if scope == "user" and active(agent, "machine"):
        raise ValueError("machine registration is active; do not add a duplicate user registration")
    path = registration_path(agent, scope)
    doc = _load_json_config(path)
    _validate(doc, agent)
    original = copy.deepcopy(doc)
    _remove(doc, agent, scope)
    hooks = doc.setdefault("hooks", {})
    if agent == "cursor":
        doc.setdefault("version", 1)
    for event in _events(agent):
        hook = command(executable, agent, scope)
        spec = PROVIDERS[agent]
        entry = FORMATS[spec.format].wrap(hook, event, spec)
        hooks.setdefault(event, []).append(entry)
    if doc != original:
        _write(path, doc)
    return inspect(agent, scope, executable)


def unregister(agent: str, scope: str) -> None:
    path = registration_path(agent, scope)
    doc = _load_json_config(path)
    _validate(doc, agent)
    original = copy.deepcopy(doc)
    _remove(doc, agent, scope)
    if doc != original:
        _write(path, doc)


def active(agent: str, scope: str, event: str | None = None) -> bool:
    if agent not in {"claude", "cursor"}:
        return False
    try:
        doc = _load_json_config(registration_path(agent, scope))
        _validate(doc, agent)
        events = _events(agent)
        if event is not None:
            events = [name for name in events if name.casefold() == event.casefold()]
            if not events:
                return False
        # Suppression is per callback; detection requires the complete event set.
        for name in events:
            commands = _commands(doc, agent, name)
            if not any(_marked(h, scope) and _target_exists(h) for h in commands):
                return False
        return True
    except (OSError, ValueError, TypeError, IndexError):
        return False


def should_skip(agent: str, scope: str | None, event: str | None = None) -> bool:
    if scope != "machine" and active(agent, "machine", event):
        return True
    return scope is None and active(agent, "user", event)


def inspect(agent: str, scope: str, executable: str | None = None) -> dict:
    path = registration_path(agent, scope)
    doc = _load_json_config(path)
    _validate(doc, agent)
    issues = []
    if not active(agent, scope):
        issues.append("missing_or_incomplete_registration")
    if executable:
        expected = command(executable, agent, scope)
        for event in _events(agent):
            commands = list(_commands(doc, agent, event))
            if sum(h == expected for h in commands) != 1 or sum(_marked(h, scope) for h in commands) != 1:
                issues.append("unexpected_command_or_duplicate")
                break
        if not os.path.isfile(executable):
            issues.append("missing_executable")
    return {"agent": agent, "scope": scope, "path": path, "issues": issues,
            "status": "degraded" if issues else "installed", "backend_delivery": "unverified"}
