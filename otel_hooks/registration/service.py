"""Registration backends compose provider contracts, formats and filesystem I/O."""

from dataclasses import dataclass
import os
import shutil
from typing import Callable, Protocol

from .catalog import PROVIDERS, ProviderRegistration
from .formats import FORMATS, RegistrationInspection, copilot_command, inspect_document, package_command


@dataclass(frozen=True, slots=True)
class RegistrationContext:
    home: str
    project: str
    global_: bool
    platform: str
    copilot_home: str | None
    load: Callable
    write: Callable
    command: Callable
    configure: Callable
    plugin_source: Callable
    ensure_toml: Callable
    remove_toml: Callable


@dataclass(frozen=True, slots=True)
class RegistrationChange:
    path: str
    added: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    removed: int = 0
    plugin_status: str | None = None
    feature_path: str | None = None


class RegistrationBackend(Protocol):
    def setup(self) -> RegistrationChange: ...
    def inspect(self) -> RegistrationInspection: ...
    def remove(self) -> RegistrationChange: ...


def registration_path(agent: str, context: RegistrationContext) -> str:
    spec = PROVIDERS[agent]
    if context.global_:
        if agent == "copilot" and context.copilot_home:
            return os.path.join(context.copilot_home, "hooks", "otel-hooks.json")
        return os.path.join(context.home, *spec.user_path)
    if agent == "windsurf":
        devin = os.path.join(context.project, ".devin", "hooks.json")
        if context.load(devin).get("hooks"):
            return devin
    return os.path.join(context.project, *spec.project_path)


def available_agents(home: str, project: str, which: Callable) -> list[str]:
    def present(probe):
        kind, value = probe
        if kind == "command":
            return bool(which(value[0]))
        return os.path.isdir(os.path.join(home if kind == "home" else project, *value))

    return [
        spec.agent
        for spec in sorted(PROVIDERS.values(), key=lambda item: item.detection_rank)
        if any(present(probe) for probe in spec.availability)
    ]


class JsonRegistrationBackend:
    def __init__(self, spec: ProviderRegistration, context: RegistrationContext, path: str | None = None):
        self.spec, self.context = spec, context
        self.path = path or registration_path(spec.agent, context)
        self.format = FORMATS[spec.format]
        self.owned = copilot_command if spec.agent == "copilot" else package_command

    def _new_handler(self, event: str) -> dict:
        agent, context = self.spec.agent, self.context
        if agent == "copilot":
            key = "powershell" if context.platform == "win32" else "bash"
            return {"type": "command", key: f"{context.command(agent)} --event {event}", "timeoutSec": 30}
        handler = {"command": context.command(agent)}
        if self.spec.format != "flat":
            handler["type"] = "command"
        if agent == "gemini":
            handler["name"] = "otel-hook"
        if agent == "codex":
            handler["timeout"] = 3 if event in {"SessionEnd", "Interrupt"} else 30
        context.configure(handler, agent)
        return handler

    def _update_handler(self, handler: dict, event: str) -> bool:
        agent, context = self.spec.agent, self.context
        if agent == "copilot":
            key = "powershell" if context.platform == "win32" else "bash"
            command = f"{context.command(agent)} --event {event}"
            changed = "timeoutSec" not in handler or handler.get(key) != command
            handler[key] = command
            handler.setdefault("timeoutSec", 30)
            return changed
        changed = False
        if agent == "codex":
            if handler.get("type") != "command":
                handler["type"] = "command"
                changed = True
            timeout = 3 if event in {"SessionEnd", "Interrupt"} else 30
            if "timeout" not in handler or event in {"SessionEnd", "Interrupt"} and handler["timeout"] != timeout:
                handler["timeout"] = timeout
                changed = True
        return context.configure(handler, agent) or changed

    def setup(self) -> RegistrationChange:
        spec, context = self.spec, self.context
        feature_path = None
        if spec.agent == "codex":
            feature_path = os.path.join(os.path.dirname(self.path), "config.toml")
            context.ensure_toml(feature_path, "features", "hooks", True)
            context.remove_toml(feature_path, "features", "codex_hooks")
        document = context.load(self.path)
        if spec.version is not None:
            document.setdefault("version", spec.version)
        hooks = self.format.setup_container(document)
        added, updated, skipped = [], [], []
        for event in spec.events:
            entries = hooks.setdefault(event, [])
            if not isinstance(entries, list):
                raise ValueError(f"{event} must be a list of hook handlers")
            if spec.agent == "codex" and event == "SessionStart":
                for entry in list(entries):
                    if entry.get("matcher") == "startup|resume|clear":
                        children = [handler for handler in entry.get("hooks", []) if not self.owned(handler)]
                        entry["hooks"] = children
                        if not children:
                            entries.remove(entry)
            matches = [
                handler
                for entry in entries
                if self.format.matches(entry, event, spec)
                for handler in self.format.handlers(entry, event, spec)
                if self.owned(handler)
            ]
            legacy_update = False
            if spec.agent in {"claude", "gemini"}:
                exact = [handler for handler in matches if handler.get("command") == context.command(spec.agent)]
                legacy_update = bool(matches) and not exact
                matches = exact or matches
            if matches:
                changed = legacy_update
                for handler in matches:
                    changed = self._update_handler(handler, event) or changed
                (updated if changed else skipped).append(event)
            else:
                entries.append(self.format.wrap(self._new_handler(event), event, spec))
                added.append(event)
        context.write(self.path, document)
        return RegistrationChange(self.path, tuple(added), tuple(updated), tuple(skipped), feature_path=feature_path)

    def inspect(self) -> RegistrationInspection:
        return inspect_document(self.context.load(self.path), self.spec)

    def remove(self) -> RegistrationChange:
        document = self.context.load(self.path)
        removed = self.format.remove(document, self.spec, self.owned)
        if removed:
            self.context.write(self.path, document)
        return RegistrationChange(self.path, removed=removed)


class PluginRegistrationBackend:
    def __init__(self, spec: ProviderRegistration, context: RegistrationContext, path: str | None = None):
        self.context = context
        self.path = path or registration_path(spec.agent, context)

    def setup(self) -> RegistrationChange:
        source = self.context.plugin_source()
        if source is None:
            raise ValueError(
                "Cannot find plugin/opencode.ts — ensure the opentelemetry-hooks package "
                "is installed correctly (pip install opentelemetry-hooks)."
            )
        existed = os.path.isfile(self.path)
        if existed:
            with open(source, encoding="utf-8") as stream:
                current = stream.read()
            with open(self.path, encoding="utf-8") as stream:
                installed = stream.read()
            if current == installed:
                return RegistrationChange(self.path, plugin_status="Already up to date")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        shutil.copy2(source, self.path)
        return RegistrationChange(self.path, plugin_status="Updated plugin" if existed else "Installed plugin")

    def inspect(self) -> RegistrationInspection:
        return RegistrationInspection(("plugin",) if os.path.isfile(self.path) else (), int(os.path.isfile(self.path)))

    def remove(self) -> RegistrationChange:
        existed = os.path.isfile(self.path)
        if existed:
            os.remove(self.path)
        return RegistrationChange(
            self.path, removed=int(existed), plugin_status="Removed plugin" if existed else "Not installed"
        )


def backend(agent: str, context: RegistrationContext, *, path: str | None = None) -> RegistrationBackend:
    spec = PROVIDERS[agent]
    implementation = PluginRegistrationBackend if spec.format == "plugin" else JsonRegistrationBackend
    return implementation(spec, context, path)
