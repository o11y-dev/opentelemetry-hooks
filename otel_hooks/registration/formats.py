"""Document strategies shared by setup, inspection and owned-hook removal."""

from dataclasses import dataclass
from typing import Callable, Iterator

from .catalog import ProviderRegistration

Ownership = Callable[[dict], bool]


def package_command(handler: dict) -> bool:
    return any(token in handler.get("command", "") for token in ("otel-hook", "otel_hook"))


def copilot_command(handler: dict) -> bool:
    return any(
        token in handler.get(field, "") for field in ("bash", "powershell") for token in ("otel-hook", "otel_hook")
    )


@dataclass(frozen=True, slots=True)
class RegistrationInspection:
    enabled_events: tuple[str, ...]
    handler_count: int


class FlatHooks:
    """A hooks object containing direct command handlers."""

    def containers(self, document: dict, *, create: bool = False, enabled_only: bool = False) -> Iterator[dict]:
        hooks = document.setdefault("hooks", {}) if create else document.get("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError("hooks must be an object")
        yield hooks

    def setup_container(self, document: dict) -> dict:
        return next(self.containers(document, create=True))

    def handlers(self, entry: dict, event: str, spec: ProviderRegistration) -> list[dict]:
        return [entry]

    def wrap(self, handler: dict, event: str, spec: ProviderRegistration) -> dict:
        return handler

    def matches(self, entry: dict, event: str, spec: ProviderRegistration) -> bool:
        return True

    def remove(self, document: dict, spec: ProviderRegistration, owned: Ownership) -> int:
        removed = 0
        for hooks in self.containers(document):
            for event, entries in list(hooks.items()):
                if not isinstance(entries, list):
                    continue
                retained = []
                for entry in entries:
                    if owned(entry):
                        removed += 1
                    else:
                        retained.append(entry)
                if retained:
                    hooks[event] = retained
                elif retained != entries:
                    hooks.pop(event)
        return removed


class NestedHooks(FlatHooks):
    """A hooks object containing matcher groups and nested command handlers."""

    def handlers(self, entry: dict, event: str, spec: ProviderRegistration) -> list[dict]:
        return entry.get("hooks", [])

    def wrap(self, handler: dict, event: str, spec: ProviderRegistration) -> dict:
        result = {"hooks": [handler]}
        if spec.matchers is not None:
            if event in spec.matchers:
                result["matcher"] = spec.matchers[event]
        elif event in spec.matcher_events:
            result["matcher"] = "*"
        return result

    def matches(self, entry: dict, event: str, spec: ProviderRegistration) -> bool:
        if spec.matchers is None:
            return True
        matcher = spec.matchers.get(event)
        return entry.get("matcher", "") == matcher if matcher is not None else "matcher" not in entry

    def remove(self, document: dict, spec: ProviderRegistration, owned: Ownership) -> int:
        removed = 0
        for hooks in self.containers(document):
            for event, entries in list(hooks.items()):
                if not isinstance(entries, list):
                    continue
                retained = []
                for entry in entries:
                    children = entry.get("hooks", [])
                    surviving = [handler for handler in children if not owned(handler)]
                    count = len(children) - len(surviving)
                    if not count:
                        retained.append(entry)
                    elif surviving:
                        retained.append({**entry, "hooks": surviving})
                    removed += count
                if retained:
                    hooks[event] = retained
                elif retained != entries:
                    hooks.pop(event)
        return removed


class NamedGroups(NestedHooks):
    """Named groups with direct handlers and nested tool matchers."""

    def containers(self, document: dict, *, create: bool = False, enabled_only: bool = False) -> Iterator[dict]:
        if create:
            group = document.setdefault("opentelemetry-hooks", {})
            if not isinstance(group, dict):
                raise ValueError("opentelemetry-hooks must be a hook-definition object")
            yield group
        else:
            yield from (
                group
                for group in document.values()
                if isinstance(group, dict) and (not enabled_only or group.get("enabled") is not False)
            )

    def handlers(self, entry: dict, event: str, spec: ProviderRegistration) -> list[dict]:
        return entry.get("hooks", []) if event in spec.matcher_events else [entry]

    def wrap(self, handler: dict, event: str, spec: ProviderRegistration) -> dict:
        return {"matcher": "", "hooks": [handler]} if event in spec.matcher_events else handler

    def remove(self, document: dict, spec: ProviderRegistration, owned: Ownership) -> int:
        removed = 0
        for name, group in list(document.items()):
            if not isinstance(group, dict):
                continue
            for event in spec.events:
                entries = group.get(event)
                if not isinstance(entries, list):
                    continue
                retained = []
                for entry in entries:
                    if "hooks" in entry:
                        children = entry["hooks"]
                        surviving = [handler for handler in children if not owned(handler)]
                        removed += len(children) - len(surviving)
                        if surviving or len(surviving) == len(children):
                            retained.append({**entry, "hooks": surviving})
                    elif owned(entry):
                        removed += 1
                    else:
                        retained.append(entry)
                if retained:
                    group[event] = retained
                elif retained != entries:
                    group.pop(event)
            if not group:
                document.pop(name)
        return removed


FORMATS = {"flat": FlatHooks(), "nested": NestedHooks(), "groups": NamedGroups()}


def validate_document(document: dict, spec: ProviderRegistration) -> None:
    strategy = FORMATS[spec.format]
    for hooks in strategy.containers(document):
        for event, entries in hooks.items():
            if spec.format == "groups" and event not in spec.events:
                continue
            if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
                raise ValueError("hook entries must be arrays of objects")
            for entry in entries:
                handlers = strategy.handlers(entry, event, spec)
                if not isinstance(handlers, list) or any(not isinstance(handler, dict) for handler in handlers):
                    raise ValueError("nested hook entries must be arrays of objects")


def inspect_document(document: dict, spec: ProviderRegistration) -> RegistrationInspection:
    enabled, count = set(), 0
    for hooks in FORMATS[spec.format].containers(document, enabled_only=True):
        for event, entries in hooks.items():
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict):
                    continue
                direct = int(package_command(entry)) + int(copilot_command(entry))
                nested = sum(
                    package_command(handler) for handler in entry.get("hooks", []) if isinstance(handler, dict)
                )
                count += direct + nested
                if direct or nested:
                    enabled.add(event)
    return RegistrationInspection(tuple(sorted(enabled)), count)
