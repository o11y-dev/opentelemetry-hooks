"""Agent registration and diagnostics CLI; runtime loads only when needed."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from typing import TYPE_CHECKING, Optional, Protocol

import click

from otel_hooks.workspace import _find_repo_root
if TYPE_CHECKING:
    from .runtime.context import HookInvocation, RuntimeSnapshot


# ---------------------------------------------------------------------------
# Setup CLI: per-agent event lists
# ---------------------------------------------------------------------------
from .registration.catalog import (
    PROVIDERS, SUPPORTED_AGENTS,
    _CODEX_EVENTS as _CODEX_EVENTS, _COPILOT_EVENTS as _COPILOT_EVENTS,
    _WINDSURF_EVENT_ALIASES as _WINDSURF_EVENT_ALIASES,
    _ANTIGRAVITY_NATIVE_EVENTS as _ANTIGRAVITY_NATIVE_EVENTS,
    _CURSOR_EVENTS as _CURSOR_EVENTS, _CLAUDE_EVENTS as _CLAUDE_EVENTS,
    _CLAUDE_MATCHER_EVENTS as _CLAUDE_MATCHER_EVENTS, _GEMINI_EVENTS as _GEMINI_EVENTS,
    _GEMINI_MATCHER_EVENTS as _GEMINI_MATCHER_EVENTS, _CODEX_MATCHERS as _CODEX_MATCHERS,
    _WINDSURF_EVENTS as _WINDSURF_EVENTS,
    _OPENCODE_PLUGIN_SOURCE_FILENAME as _OPENCODE_PLUGIN_SOURCE_FILENAME,
    _OPENCODE_PLUGIN_FILENAME as _OPENCODE_PLUGIN_FILENAME,
)
from .registration.formats import FORMATS, RegistrationInspection, inspect_document, copilot_command
from .registration.commands import hook_command, configure_command
from .registration.service import RegistrationContext, backend as registration_backend, registration_path, available_agents
from .registration.storage import write_json as write_registration_json

# ---------------------------------------------------------------------------
# Setup CLI: helpers
# ---------------------------------------------------------------------------

def _resolve_hook_cmd() -> str:
    return shutil.which("otel-hook") or "otel-hook"


def _hook_cmd_for_agent(agent: str) -> str:
    return hook_command(agent, _resolve_hook_cmd(), sys.platform)


def _is_copilot_hook(hook: dict) -> bool:
    return copilot_command(hook)


def _load_json_file(path: str) -> dict:
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            try:
                return json.load(f)
            except json.JSONDecodeError as exc:
                raise click.ClickException(f"Invalid JSON in {path}: {exc}") from exc
    return {}


def _write_json_file(path: str, data: dict) -> None:
    write_registration_json(path, data)


def _ensure_toml_bool(path: str, section: str, key: str, value: bool) -> None:
    """Set a boolean in a simple TOML section while preserving unrelated text."""
    desired = "true" if value else "false"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    else:
        lines = []

    section_header = f"[{section}]"
    section_start = None
    section_end = len(lines)
    section_re = re.compile(r"^\s*\[.*\]\s*$")
    for index, line in enumerate(lines):
        if line.strip() == section_header:
            section_start = index
            section_end = len(lines)
            for probe in range(index + 1, len(lines)):
                if section_re.match(lines[probe]):
                    section_end = probe
                    break
            break

    new_line = f"{key} = {desired}\n"
    if section_start is None:
        if lines and lines[-1].strip():
            lines.append("\n")
        lines.extend([f"{section_header}\n", new_line])
    else:
        key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
        for index in range(section_start + 1, section_end):
            if key_re.match(lines[index]):
                if lines[index] == new_line:
                    return
                lines[index] = new_line
                break
        else:
            lines.insert(section_end, new_line)

    with open(path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def _remove_toml_key(path: str, section: str, key: str) -> None:
    """Remove a key from a simple TOML section while preserving unrelated text."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()

    section_header = f"[{section}]"
    section_start = None
    section_end = len(lines)
    section_re = re.compile(r"^\s*\[.*\]\s*$")
    for index, line in enumerate(lines):
        if line.strip() == section_header:
            section_start = index
            section_end = len(lines)
            for probe in range(index + 1, len(lines)):
                if section_re.match(lines[probe]):
                    section_end = probe
                    break
            break

    if section_start is None:
        return

    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
    new_lines = []
    removed = False
    for index, line in enumerate(lines):
        if section_start < index < section_end and key_re.match(line):
            removed = True
            continue
        new_lines.append(line)

    if not removed:
        return

    with open(path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)


def _detect_available_agents() -> list:
    return available_agents(os.path.expanduser("~"), os.getcwd(), shutil.which)


def _find_opencode_plugin_source() -> Optional[str]:
    """Return the absolute path to the bundled plugin/opencode.ts source file.

    Looks next to otel_hook.py first (source checkout), then in the installed
    package data location (pipx / pip install).
    """
    # Source checkout: plugin/ lives next to otel_hook.py
    candidate = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plugin", _OPENCODE_PLUGIN_SOURCE_FILENAME)
    if os.path.isfile(candidate):
        return candidate
    # Installed package data: setuptools places data files under <prefix>/share/
    # Check the venv that contains this very module (handles pipx venvs correctly),
    # then sys.prefix, then ~/.local as a last-resort fallback.
    module_file = os.path.abspath(__file__)
    # Walk up from the module file to find a share/ sibling (handles any venv layout)
    check = os.path.dirname(module_file)
    for _ in range(6):  # at most 6 levels up
        share_candidate = os.path.join(check, "share", "opentelemetry-hooks", "plugin", _OPENCODE_PLUGIN_SOURCE_FILENAME)
        if os.path.isfile(share_candidate):
            return share_candidate
        parent = os.path.dirname(check)
        if parent == check:
            break
        check = parent
    # Fallbacks: sys.prefix, sys.real_prefix, ~/.local
    for prefix in (sys.prefix, getattr(sys, "real_prefix", None), os.path.expanduser("~/.local")):
        if not prefix:
            continue
        data_candidate = os.path.join(prefix, "share", "opentelemetry-hooks", "plugin", _OPENCODE_PLUGIN_SOURCE_FILENAME)
        if os.path.isfile(data_candidate):
            return data_candidate
    return None


# ---------------------------------------------------------------------------
# Setup CLI: per-agent setup functions (public API, importable)
# ---------------------------------------------------------------------------

def _configure_managed_hook_command(hook: dict, source: str) -> bool:
    return configure_command(hook, source, executable=_resolve_hook_cmd(), rendered=_hook_cmd_for_agent(source), platform=sys.platform)


def _registration_context(global_: bool, cwd: str) -> RegistrationContext:
    return RegistrationContext(
        os.path.expanduser("~"), _find_repo_root(cwd), global_, sys.platform,
        os.getenv("COPILOT_HOME"), _load_json_file, _write_json_file,
        _hook_cmd_for_agent, _configure_managed_hook_command,
        _find_opencode_plugin_source, _ensure_toml_bool, _remove_toml_key,
    )


def _registration_inspection(agent: str, path: str) -> RegistrationInspection:
    if agent == "opencode":
        return RegistrationInspection(("plugin",) if os.path.isfile(path) else (), int(os.path.isfile(path)))
    return inspect_document(_load_json_file(path), PROVIDERS[agent])


def _setup_registration(agent: str, global_: bool, cwd: str) -> None:
    try:
        change = registration_backend(agent, _registration_context(global_, cwd)).setup()
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    if change.plugin_status:
        unchanged = change.plugin_status == "Already up to date"
        click.echo(f"  {'·' if unchanged else '✓'} [{agent}] {change.plugin_status} ({change.path})")
        return
    if change.feature_path and (change.added or change.updated):
        click.echo(f"  ✓ [codex] Enabled hooks feature ({change.feature_path})")
    _log_setup_result(agent, change.path, change.added, change.updated, change.skipped)


def setup_cursor(global_: bool = True, cwd: str = ".") -> None:
    """Register the package observer with cursor."""
    _setup_registration("cursor", global_, cwd)


def setup_windsurf(global_: bool = True, cwd: str = ".") -> None:
    """Register the package observer with windsurf."""
    _setup_registration("windsurf", global_, cwd)


def setup_antigravity(global_: bool = True, cwd: str = ".") -> None:
    """Register the package observer with antigravity."""
    _setup_registration("antigravity", global_, cwd)


def setup_claude(global_: bool = True, cwd: str = ".") -> None:
    """Register the package observer with claude."""
    _setup_registration("claude", global_, cwd)


def setup_copilot(cwd: str = ".", global_: bool = False) -> None:
    """Register the package observer with copilot."""
    _setup_registration("copilot", global_, cwd)


def setup_gemini(global_: bool = True, cwd: str = ".") -> None:
    """Register the package observer with gemini."""
    _setup_registration("gemini", global_, cwd)


def setup_codex(global_: bool = True, cwd: str = ".") -> None:
    """Register the package observer with codex."""
    _setup_registration("codex", global_, cwd)


def setup_opencode(global_: bool = True, cwd: str = ".") -> None:
    """Register the package observer with opencode."""
    _setup_registration("opencode", global_, cwd)


def setup_agent(agent: str, global_: bool = True, cwd: str = ".") -> None:
    """Configure one catalogued agent through its compatibility wrapper."""
    if agent not in PROVIDERS:
        raise ValueError(f"Unknown agent: {agent}")
    globals()[f"setup_{agent}"](global_=global_, cwd=cwd)


def _log_setup_result(agent: str, path: str, added: list, updated: list, skipped: list) -> None:
    if added:
        click.echo(f"  ✓ [{agent}] Added {len(added)} events ({path})")
    if updated:
        click.echo(f"  ✓ [{agent}] Updated {len(updated)} events")
    if not added and not updated:
        click.echo(f"  · [{agent}] Already up to date ({path})")


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

class RuntimeApi(Protocol):
    def run(self, invocation: HookInvocation) -> int: ...
    def diagnostics(self, invocation: HookInvocation) -> RuntimeSnapshot: ...


def _runtime(ctx: click.Context) -> RuntimeApi:
    """Resolve an injected runtime or lazy factory only for execution/doctor."""
    root = ctx.find_root()
    if root.obj is None:
        from .runtime.application import RuntimeApplication
        root.obj = RuntimeApplication()
    elif callable(root.obj) and (isinstance(root.obj, type) or not all(
            callable(getattr(root.obj, method, None)) for method in ("run", "diagnostics"))):
        root.obj = root.obj()
    return root.obj


def _invocation(ctx: click.Context) -> HookInvocation:
    from .runtime.context import HookInvocation

    params = ctx.find_root().params
    return HookInvocation(
        source=params.get("hook_source"), event=params.get("hook_event"),
        registration_scope="machine" if params.get("managed") else params.get("registration_scope"),
    )


@click.group(invoke_without_command=True)
@click.option("--cursor", "hook_source", flag_value="cursor", default=None, help="Run hook as Cursor.")
@click.option("--windsurf", "hook_source", flag_value="windsurf", help="Run hook as Windsurf.")
@click.option("--claude", "hook_source", flag_value="claude", help="Run hook as Claude Code.")
@click.option("--copilot", "hook_source", flag_value="copilot", help="Run hook as GitHub Copilot.")
@click.option("--gemini", "hook_source", flag_value="gemini", help="Run hook as Gemini CLI.")
@click.option("--codex", "hook_source", flag_value="codex", help="Run hook as Codex CLI.")
@click.option("--opencode", "hook_source", flag_value="opencode", help="Run hook as OpenCode.")
@click.option("--antigravity", "hook_source", flag_value="antigravity", help="Run hook as Antigravity.")
@click.option("--event", "hook_event", default=None, help="Hook event name for runners that omit it from stdin.")
@click.option("--managed", is_flag=True, help="Run a machine-managed registration.")
@click.option("--registration-scope", type=click.Choice(["user"]), default=None, help="Run a managed user registration.")
@click.pass_context
def cli(ctx: click.Context, hook_source: Optional[str], hook_event: Optional[str], managed: bool, registration_scope: Optional[str]) -> None:
    """otel-hook — OpenTelemetry hook runner and setup CLI for AI coding agents.

    When called with no subcommand and piped stdin, runs as the hook runner
    (IDE event JSON → OTel spans). Use subcommands to configure agent hooks.
    """
    if ctx.invoked_subcommand is None:
        if not sys.stdin.isatty():
            raise SystemExit(_runtime(ctx).run(_invocation(ctx)))
        else:
            click.echo(ctx.get_help())


@cli.command("setup")
@click.option(
    "--agent", "agents",
    type=click.Choice(list(SUPPORTED_AGENTS)),
    multiple=True,
    help="Agent to configure. Omit to auto-detect all available agents.",
)
@click.option("--global/--no-global", "global_", default=True, show_default=True,
              help="Install to global agent config (~/.claude, ~/.cursor, etc.)")
@click.option("--cwd", default=".", show_default=True,
              help="Project root for project-scoped installs.")
def setup_cmd(agents: tuple, global_: bool, cwd: str) -> None:
    """Register otel-hook in one or more AI agent configs."""
    targets = list(agents) or _detect_available_agents()
    if not targets:
        click.echo("No agents detected. Use --agent cursor|windsurf|claude|copilot|gemini|codex|opencode|antigravity to specify one.", err=True)
        raise SystemExit(1)
    errors = []
    for agent in targets:
        try:
            setup_agent(agent, global_=global_, cwd=cwd)
        except Exception as exc:
            click.echo(f"  ✗ [{agent}] {exc}", err=True)
            errors.append(agent)
    if errors:
        raise SystemExit(1)


_SUPPORTED_AGENTS = SUPPORTED_AGENTS


def _agent_config_paths(global_: bool, cwd: str) -> dict[str, str]:
    context = _registration_context(global_, cwd)
    return {agent: registration_path(agent, context) for agent in PROVIDERS}


def _registration_hooks(agent: str, doc: dict) -> dict:
    hooks = {}
    for container in FORMATS[PROVIDERS[agent].format].containers(doc, enabled_only=True):
        for event, entries in container.items():
            if isinstance(entries, list):
                hooks.setdefault(event, []).extend(entries)
    return hooks


def _registered_hook_events(agent: str, path: str) -> list[str]:
    return list(_registration_inspection(agent, path).enabled_events)


def _pending_state_summary(snapshot: RuntimeSnapshot) -> dict:
    return dict(snapshot.state)


def _doctor_report(snapshot: RuntimeSnapshot, agents: tuple, global_: bool, cwd: str) -> tuple[dict, int]:
    from . import managed
    registrations = []
    context = _registration_context(global_, cwd)
    for agent in list(agents) or list(_SUPPORTED_AGENTS):
        scope = "user" if global_ else "project"
        if managed.active(agent, "machine"):
            path, scope = managed.registration_path(agent, "machine"), "machine"
            enabled_events = sorted(managed._events(agent))
        else:
            path = registration_path(agent, context)
            enabled_events = _registered_hook_events(agent, path)
        registrations.append({
            "agent": agent, "path": path, "scope": scope,
            "registered_events": len(enabled_events), "enabled_events": enabled_events,
        })
    return _assemble_doctor_report(snapshot, registrations)


def _assemble_doctor_report(snapshot: RuntimeSnapshot, registrations: list[dict]) -> tuple[dict, int]:
    """Combine sanitized runtime facts and registration inspections, without I/O."""
    report = {
        "schema_version": 1, "status": "healthy", "package": dict(snapshot.package),
        "detected_agent": snapshot.detected_agent, "hook_schema_version": snapshot.hook_schema_version,
        "registrations": registrations, "privacy": dict(snapshot.privacy),
        "exporter": dict(snapshot.exporter), "state": _pending_state_summary(snapshot),
        "configuration_sources": dict(snapshot.policy_sources),
        "recent_delivery_failures": [dict(failure) for failure in snapshot.recent_delivery_failures],
    }
    warnings = []
    if not any(item["registered_events"] for item in registrations):
        warnings.append("no requested agent hooks are registered")
    if report["exporter"].get("status", "disabled") in {"disabled", "failing_recent"}:
        warnings.append("authoritative trace exporter or enabled log exporter is not healthy")
    if not report["state"].get("state_directory_writable", False):
        warnings.append("hook state directory is not writable")
    if warnings:
        report["status"] = "degraded"
        report["warnings"] = warnings
        return report, 1
    return report, 0


@cli.group("managed")
def managed_group() -> None:
    """Stage registration separately from package installation (no SDK initialization)."""


def _managed_options(function):
    function = click.option("--agent", required=True, type=click.Choice(["claude", "cursor"]))(function)
    return click.option("--scope", required=True, type=click.Choice(["machine", "user"]))(function)


@managed_group.command("register")
@_managed_options
@click.option("--executable", required=True, type=click.Path(dir_okay=False))
def managed_register(agent: str, scope: str, executable: str) -> None:
    """Merge owned registrations, preserving unrelated settings. Machine scope needs admin rights."""
    from .managed import register
    try:
        click.echo(json.dumps(register(agent, scope, executable), sort_keys=True))
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@managed_group.command("unregister")
@_managed_options
def managed_unregister(agent: str, scope: str) -> None:
    """Remove only marked entries; keep credentials, unrelated hooks and per-user state."""
    from .managed import unregister
    try:
        unregister(agent, scope)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@managed_group.command("status")
@_managed_options
@click.option("--executable", type=click.Path(dir_okay=False))
@click.option("--expected-version", default=None)
def managed_status(agent: str, scope: str, executable: Optional[str], expected_version: Optional[str]) -> None:
    """Machine-readable installation detection; does not claim backend delivery."""
    import importlib.metadata
    from .managed import inspect
    try:
        report = inspect(agent, scope, executable)
        try:
            version = importlib.metadata.version("opentelemetry-hooks")
        except importlib.metadata.PackageNotFoundError:
            version = "source-checkout"
        report["version"] = version
        if expected_version and version != expected_version:
            report["issues"].append("unexpected_version")
        # Distribution metadata does not initialize the SDK or trigger provisioning.
        for dependency in ("click", "opentelemetry-sdk", "opentelemetry-exporter-otlp-proto-http", "opentelemetry-exporter-otlp-proto-grpc"):
            try:
                importlib.metadata.version(dependency)
            except importlib.metadata.PackageNotFoundError:
                report["issues"].append("missing_dependency:" + dependency)
        report["status"] = "degraded" if report["issues"] else "installed"
    except (OSError, ValueError):
        report = {"status": "degraded", "issues": ["unreadable_or_invalid_registration"], "backend_delivery": "unverified"}
    click.echo(json.dumps(report, sort_keys=True))
    if report["status"] != "installed":
        raise SystemExit(1)


def _doctor_human_lines(report: dict) -> list[str]:
    """Render complete or minimal doctor reports without raising another error."""
    status = report.get("status") or "unknown"
    lines = [f"otel-hook doctor: {status}"]
    error = report.get("error")
    if status == "error" or isinstance(error, dict):
        error_type = error.get("type") if isinstance(error, dict) else None
        lines.append(f"  error: {error_type or 'InternalError'}")
        return lines

    package = report.get("package") or {}
    lines.append(
        f"  package: {package.get('version', 'unknown')} "
        f"({package.get('executable') or 'not on PATH'})"
    )
    lines.append(f"  detected agent: {report.get('detected_agent') or 'unknown'}")
    for registration in report.get("registrations") or []:
        if not isinstance(registration, dict):
            continue
        lines.append(
            f"  [{registration.get('agent', 'unknown')}] "
            f"{registration.get('registered_events', 0)} events "
            f"({registration.get('path') or 'unknown path'})"
        )
    exporter = report.get("exporter") or {}
    lines.append(
        f"  exporter: {exporter.get('status', 'unknown')} "
        f"({exporter.get('endpoint') or 'no endpoint'})"
    )
    state = report.get("state") or {}
    lines.append(
        f"  state: {state.get('sessions', 0)} sessions, "
        f"{state.get('batches', 0)} batches, {state.get('callbacks', 0)} callbacks"
    )
    for warning in report.get("warnings") or []:
        lines.append(f"  warning: {warning}")
    return lines


@cli.command("doctor")
@click.option(
    "--agent", "agents",
    type=click.Choice(list(_SUPPORTED_AGENTS)),
    multiple=True,
    help="Agent to inspect. Omit to inspect all.",
)
@click.option("--global/--no-global", "global_", default=True)
@click.option("--cwd", default=".")
@click.option("--json", "json_output", is_flag=True, help="Emit a stable machine-readable report.")
@click.pass_context
def doctor_cmd(ctx: click.Context, agents: tuple, global_: bool, cwd: str, json_output: bool) -> None:
    """Inspect hook registration, privacy, exporter health, and pending state."""
    try:
        snapshot = _runtime(ctx).diagnostics(_invocation(ctx))
        report, exit_code = _doctor_report(snapshot, agents, global_, cwd)
    except Exception as exc:
        report = {
            "schema_version": 1,
            "status": "error",
            "error": {"type": type(exc).__name__},
        }
        exit_code = 2
    if json_output:
        click.echo(json.dumps(report, ensure_ascii=True, sort_keys=True))
    else:
        for line in _doctor_human_lines(report):
            click.echo(line)
    if exit_code:
        raise SystemExit(exit_code)


@cli.command("diagnose")
@click.option(
    "--agent", "agents",
    type=click.Choice(list(_SUPPORTED_AGENTS)),
    multiple=True,
    help="Agent to check. Omit to check all.",
)
@click.option("--global/--no-global", "global_", default=True)
@click.option("--cwd", default=".")
def diagnose_cmd(agents: tuple, global_: bool, cwd: str) -> None:
    """Show hook registration status for each agent."""
    paths = _agent_config_paths(global_, cwd)
    for agent in list(agents) or list(_SUPPORTED_AGENTS):
        path = paths[agent]
        if agent == "opencode":
            installed = bool(_registration_inspection(agent, path).enabled_events)
            click.echo(f"  {'✓' if installed else '·'} [opencode] {'Plugin installed' if installed else 'Not installed'} ({path})")
        elif not os.path.exists(path):
            click.echo(f"  · [{agent}] Not found ({path})")
        else:
            count = _registration_inspection(agent, path).handler_count
            status = f"{count} events registered" if count else "not registered"
            click.echo(f"  {'✓' if count else '·'} [{agent}] {status} ({path})")


@cli.command("uninstall")
@click.option(
    "--agent", "agents",
    type=click.Choice(list(_SUPPORTED_AGENTS)),
    multiple=True,
    required=True,
)
@click.option("--global/--no-global", "global_", default=True)
@click.option("--cwd", default=".")
def uninstall_cmd(agents: tuple, global_: bool, cwd: str) -> None:
    """Remove only owned package handlers from each selected agent."""
    context = _registration_context(global_, cwd)
    for agent in agents:
        change = registration_backend(agent, context).remove()
        if change.plugin_status:
            click.echo(f"  {'✓' if change.removed else '·'} [{agent}] {change.plugin_status} ({change.path})")
        else:
            click.echo(f"  {'✓' if change.removed else '·'} [{agent}] Removed {change.removed} entries ({change.path})")


def run_cli(runtime=None) -> None:
    """Use UTF-8 for redirected Windows output before Click renders help/errors."""
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    cli(obj=runtime)

