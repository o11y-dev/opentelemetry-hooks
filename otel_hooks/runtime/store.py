"""Policy-scoped durable state; telemetry emission belongs to the caller.

The on-disk documents deliberately remain dictionaries. Unknown fields survive
transactions and snapshots, allowing installed versions to share the existing
queue format during upgrade and rollback.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterator, NamedTuple, Protocol

from ..parsers.base import ProviderEventAdapter
from ..parsers.common import _session_key
from ..timing import new_span_id
from ..persistence import atomic_replace
from ..payloads import hash_text


@dataclass(slots=True)
class _LockHold:
    path: str
    domain: str
    pid: int
    thread_id: int
    probe: ContextVar
    token: Any
    active: bool = True

    @classmethod
    def create(cls, path: str, domain: str):
        probe = ContextVar('state_lock_context')
        return cls(path, domain, os.getpid(), threading.get_ident(), probe, probe.set(True))

    def same_execution(self) -> bool:
        return self.active and self.pid == os.getpid() and self.thread_id == threading.get_ident()

    def same_context(self) -> bool:
        # A copied Context inherits ContextVar values, but it cannot reset a
        # token created in the original Context. Refreshing the token after a
        # successful probe keeps the owner's final reset valid.
        try:
            self.probe.reset(self.token)
        except (ValueError, RuntimeError):
            return False
        self.token = self.probe.set(True)
        return True


_HELD_LOCKS: ContextVar[tuple[_LockHold, ...]] = ContextVar('state_lock_ownership', default=())
_LEGACY_LOCK_ALIASES = {frozenset(('session', 'generation')), frozenset(('session', 'finalization'))}


class StatePaths(Protocol):
    state_dir: str | Path
    session_dir: str | Path
    batch_dir: str | Path
    lock_dir: str | Path
    local_spans_dir: str | Path
    cleanup_marker: str | Path


@dataclass(frozen=True, slots=True)
class StoreSettings:
    ttl_seconds: int = 86400
    cleanup_interval_seconds: int = 3600
    lock_timeout_seconds: float = 2.0
    stale_flush_session_limit: int = 1


class ExecutionOwner(NamedTuple):
    span_id: str | None
    epoch: int


class ExecutionSignature(NamedTuple):
    span_id: str | None
    epoch: int
    observation_revision: int


def execution_owner(context: dict) -> ExecutionOwner:
    return ExecutionOwner(context.get('session_span_id'), context.get('execution_epoch', 0))


def execution_signature(context: dict) -> ExecutionSignature:
    return ExecutionSignature(*execution_owner(context), context.get('observation_revision', 0))


def batch_record_key(record: dict) -> str:
    if record.get('span_id'):
        return record['span_id']
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode('utf-8')).hexdigest()


@dataclass(frozen=True, slots=True)
class TransactionResult:
    context: dict | None
    value: Any = None
    matched: bool = True


@dataclass(frozen=True, slots=True)
class BatchSnapshot:
    generation_key: str
    records: tuple[dict, ...]
    consumed: frozenset[str]


@dataclass(frozen=True, slots=True)
class RootExportSnapshot:
    session_key: str
    filename: str
    expected_signature: ExecutionSignature
    context: dict
    events: tuple[dict, ...]


@dataclass(frozen=True, slots=True)
class AckResult:
    complete: bool
    remaining: int = 0

    def __bool__(self) -> bool:
        return self.complete


@dataclass(frozen=True, slots=True)
class ObservationOwner:
    context: dict
    closed: bool


@dataclass(frozen=True, slots=True)
class ObservationSnapshot:
    path: Path
    record: dict


@dataclass(frozen=True, slots=True)
class ObservationBatch:
    observations: tuple[ObservationSnapshot, ...]
    invalid_paths: tuple[Path, ...] = ()


class SessionStore(Protocol):
    def load_session(self, session_key: str | None) -> dict | None: ...
    def transact_session(self, session_key: str, transition: Callable[[dict], Any], *,
                         expected_owner: ExecutionOwner | tuple | None = None) -> TransactionResult: ...
    def append_batch(self, generation_key: str, event: str, data: dict) -> dict: ...
    def snapshot_batch(self, generation_key: str, session_context: dict | None = None) -> BatchSnapshot: ...
    def ack_batch(self, snapshot: BatchSnapshot, *, retire: bool = False) -> AckResult: ...
    def snapshot_root(self, session_key: str, context: dict,
                      expected: ExecutionSignature | tuple) -> RootExportSnapshot | None: ...
    def ack_root(self, snapshot: RootExportSnapshot) -> AckResult: ...
    def observe(self, session_key: str, ide: str, event: str, data: dict,
                initial_context: dict | None, new_context_factory: Callable[[], dict]) -> ObservationOwner: ...
    def queue_observation(self, record: dict) -> ObservationSnapshot: ...
    def load_export_identity(self, generation_key: str) -> dict | None: ...
    def save_export_identity(self, generation_key: str, identity: dict) -> None: ...


class FileSessionStore:
    """Own file transactions, lock domains and exact-snapshot acknowledgment."""

    def __init__(self, paths: StatePaths, settings: StoreSettings | None = None, *,
                 clock=time, span_id_factory: Callable[[], str] = new_span_id):
        self.paths = paths
        self.settings = settings or StoreSettings()
        self.clock = clock
        self.span_id_factory = span_id_factory
        self._held_domains = ContextVar(f'state_locks_{id(self)}', default=())

    @staticmethod
    def _safe_key(key: str) -> str:
        return re.sub(r'[^A-Za-z0-9_.-]+', '_', key)

    def session_path(self, key: str) -> Path:
        return Path(self.paths.session_dir) / (self._safe_key(key) + '.json')

    def batch_path(self, key: str) -> Path:
        return Path(self.paths.batch_dir) / (self._safe_key(key) + '.jsonl')

    def local_span_path(self, key: str | None) -> Path:
        return Path(self.paths.local_spans_dir) / (self._safe_key(key or 'unscoped') + '.jsonl')

    def session_lock_path(self, key: str) -> Path:
        return Path(self.paths.lock_dir) / (self._safe_key(key) + '.lock')

    def batch_lock_path(self, key: str) -> Path:
        return Path(self.paths.lock_dir) / 'batches' / (self._safe_key(key) + '.lock')

    def generation_lock_path(self, key: str) -> Path:
        return Path(self.paths.lock_dir) / ('flush_' + self._safe_key(key) + '.lock')

    def finalization_lock_path(self, key: str) -> Path:
        return Path(self.paths.lock_dir) / ('finalize_' + self._safe_key(key) + '.lock')

    @contextmanager
    def acquire_lock(self, path: str | Path, *, domain: str = 'other') -> Iterator[None]:
        """Serialize one state domain without ever yielding on timeout.

        A batch acknowledgment cannot acquire a session lock. Exporters may
        hold a generation/finalization serialization lock, but not session or
        batch locks while performing network I/O.
        """
        ownership = _HELD_LOCKS.get()
        execution_holds = [item for item in ownership if item.same_execution()]
        held = tuple(item.domain for item in execution_holds)
        if domain == 'session' and any(item.domain == 'batch' for item in execution_holds):
            raise RuntimeError('session lock cannot be acquired inside a batch lock')
        path = Path(path)
        physical_path = os.path.normcase(os.path.abspath(path))
        same_file = [item for item in execution_holds if item.path == physical_path and item.same_context()]
        if any(item.domain == domain for item in same_file):
            raise RuntimeError('recursive acquisition of the same state lock domain')
        # Preserve legacy filenames for cross-version serialization. Their
        # prefixes can alias native session IDs such as "flush_x". Reenter
        # only those known logical aliases owned by this exact execution and
        # Context; another thread, process or copied Context still waits.
        reentry = bool(same_file) and all(frozenset((item.domain, domain)) in _LEGACY_LOCK_ALIASES
                                         for item in same_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        timeout = self.settings.lock_timeout_seconds
        start = self.clock.time()
        fd = None
        while not reentry:
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                break
            except FileExistsError:
                try:
                    if self.clock.time() - path.stat().st_mtime > max(5.0, timeout * 5):
                        path.unlink()
                except OSError:
                    pass
                if self.clock.time() - start > timeout:
                    raise TimeoutError(f'timed out acquiring state lock: {path}')
                self.clock.sleep(0.01)
        owner = _LockHold.create(physical_path, domain)
        ownership_token = _HELD_LOCKS.set((*ownership, owner))
        token = self._held_domains.set((*held, domain))
        try:
            yield
        finally:
            owner.active = False
            self._held_domains.reset(token)
            _HELD_LOCKS.reset(ownership_token)
            active_domains = tuple(item.domain for item in _HELD_LOCKS.get() if item.same_execution())
            if self._held_domains.get() != active_domains:
                self._held_domains.set(active_domains)
            owner.probe.reset(owner.token)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    path.unlink()
                except OSError:
                    pass

    def session_lock(self, key: str):
        return self.acquire_lock(self.session_lock_path(key), domain='session')

    def batch_lock(self, key: str):
        return self.acquire_lock(self.batch_lock_path(key), domain='batch')

    def generation_lock(self, key: str):
        return self.acquire_lock(self.generation_lock_path(key), domain='generation')

    def finalization_lock(self, key: str):
        return self.acquire_lock(self.finalization_lock_path(key), domain='finalization')

    def atomic_write_json(self, path: str | Path, payload: dict) -> None:
        def write(stream):
            json.dump(payload, stream, indent=2)
            stream.write('\n')
        atomic_replace(path, write, cleanup=False)

    def load_delivery_health(self) -> dict:
        path = getattr(self.paths, 'delivery_health_path', Path(self.paths.state_dir) / 'delivery_health.json')
        try:
            with open(path, encoding='utf-8') as stream:
                value = json.load(stream)
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, RecursionError):
            return {}

    def record_delivery_health(self, signal, success, *, endpoint=None, error=None):
        path = getattr(self.paths, 'delivery_health_path', Path(self.paths.state_dir) / 'delivery_health.json')
        try:
            with self.acquire_lock(Path(self.paths.lock_dir) / 'delivery_health.lock', domain='health'):
                health = self.load_delivery_health()
                health.update(schema_version=1, updated_at_ns=self.clock.time_ns())
                record = health.setdefault('signals', {}).setdefault(signal, {})
                record['last_success_at_ns' if success else 'last_failure_at_ns'] = self.clock.time_ns()
                record['endpoint'] = endpoint
                if success:
                    record.pop('last_error', None)
                elif error is not None:
                    text = str(error)
                    record['last_error'] = {'type': type(error).__name__, 'message_length': len(text),
                                            'message_sha256': hash_text(text)}
                else:
                    record['last_error'] = {'type': 'ExportFailure'}
                self.atomic_write_json(path, health)
        except (OSError, TimeoutError, TypeError, AttributeError):
            pass

    def load_session(self, session_key: str | None) -> dict | None:
        if not session_key:
            return None
        try:
            with self.session_path(session_key).open(encoding='utf-8') as stream:
                return json.load(stream) or None
        except (OSError, json.JSONDecodeError):
            return None

    def write_session(self, session_key: str, context: dict) -> None:
        with self.session_lock(session_key):
            self.atomic_write_json(self.session_path(session_key), context)

    def clear_session(self, session_key: str | None) -> None:
        if session_key:
            try:
                self.session_path(session_key).unlink(missing_ok=True)
            except OSError:
                pass

    def transact_session(self, session_key: str, transition: Callable[[dict], Any], *,
                         expected_owner: ExecutionOwner | tuple | None = None) -> TransactionResult:
        with self.session_lock(session_key):
            context = self.load_session(session_key)
            if not context:
                return TransactionResult(None, matched=False)
            if expected_owner is not None and execution_owner(context) != expected_owner:
                return TransactionResult(context, matched=False)
            value = transition(context)
            self.atomic_write_json(self.session_path(session_key), context)
            return TransactionResult(context, value)

    def create_session(self, session_key: str, factory: Callable[[], dict]) -> dict:
        with self.session_lock(session_key):
            context = self.load_session(session_key)
            if context:
                return context
            context = factory()
            context['session_id'] = session_key
            self.atomic_write_json(self.session_path(session_key), context)
            return context

    @staticmethod
    def closed_root_identity(context: dict) -> dict:
        keys = ('session_id', 'session_span_id', 'trace_id', 'trace_flags', 'tracestate',
                'root_agent_id', 'root_agent_id_source', 'conversation_id', 'ide',
                'agent_engine', 'agent_engine_confirmed', 'execution_epoch',
                'start_time_ns', 'end_time_ns', 'cursor_subagent', 'cursor_subagent_link_only')
        return {key: context[key] for key in keys if key in context}

    def closed_session_path(self, session_key: str, ide: str) -> Path:
        key = hashlib.sha256(json.dumps([ide, session_key], separators=(',', ':')).encode('utf-8')).hexdigest()
        return Path(self.paths.session_dir).parent / 'closed' / (key + '.json')

    def load_closed_session(self, session_key: str, ide: str) -> dict | None:
        path = self.closed_session_path(session_key, ide)
        try:
            ttl = self.settings.ttl_seconds
            if ttl > 0 and self.clock.time() - path.stat().st_mtime > ttl:
                return None
            with path.open(encoding='utf-8') as stream:
                context = json.load(stream)
            if (isinstance(context, dict) and context.get('ide') == ide
                    and ProviderEventAdapter._native_trace_id(context.get('trace_id'))
                    and ProviderEventAdapter._native_span_id(context.get('session_span_id'))
                    and type(context.get('execution_epoch', 0)) is int and context.get('execution_epoch', 0) >= 0
                    and type(context.get('start_time_ns')) is int and context['start_time_ns'] > 0):
                return context
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        return None

    def remember_closed_session(self, session_key: str, context: dict) -> None:
        ide = context.get('ide', 'unknown')
        prior = self.load_closed_session(session_key, ide)
        def order(record):
            return record.get('execution_epoch', 0), record.get('start_time_ns', 0)
        if not prior or order(context) >= order(prior):
            self.atomic_write_json(self.closed_session_path(session_key, ide), self.closed_root_identity(context))

    def queue_observation(self, record: dict) -> ObservationSnapshot:
        """Persist an already prepared observation without assigning ancestry."""
        path = Path(self.paths.session_dir).parent / 'closed-events' / (record['span_id'] + '.json')
        self.atomic_write_json(path, record)
        return ObservationSnapshot(path, record)

    def observation_export_lock(self):
        return self.acquire_lock(Path(self.paths.lock_dir) / 'closed-events-export.lock', domain='observation-export')

    @staticmethod
    def _validate_observation(record: dict) -> None:
        context, data = record.get('context'), record.get('data')
        standalone = record.get('kind') == 'standalone'
        if (not isinstance(context, dict) or not isinstance(data, dict)
                or record.get('kind') not in (None, 'standalone')
                or not ProviderEventAdapter._native_trace_id(context.get('trace_id'))
                or not ProviderEventAdapter._native_span_id(record.get('span_id'))
                or not isinstance(record.get('event'), str) or not record['event']
                or type(record.get('timestamp_ns')) is not int or record['timestamp_ns'] <= 0
                or type(record.get('attempts', 0)) is not int or record.get('attempts', 0) < 0):
            raise ValueError('invalid callback record')
        if standalone:
            if (record.get('session_id') is not None or context.get('session_span_id') is not None
                    or (context.get('upstream_parent_span_id') is not None
                        and not ProviderEventAdapter._native_span_id(context['upstream_parent_span_id']))):
                raise ValueError('invalid standalone callback record')
        elif (not isinstance(record.get('session_id'), str)
              or not ProviderEventAdapter._native_span_id(context.get('session_span_id'))):
            raise ValueError('invalid session callback record')

    def observation_snapshots(self, ide: str, *, limit: int = 16) -> ObservationBatch:
        directory = Path(self.paths.session_dir).parent / 'closed-events'
        if not directory.is_dir():
            return ObservationBatch(())
        observations, invalid = [], []
        for path in sorted(directory.iterdir()):
            if not path.name.endswith('.json'):
                continue
            try:
                with path.open(encoding='utf-8') as stream:
                    record = json.load(stream)
                if not isinstance(record, dict) or not isinstance(record.get('ide'), str):
                    raise ValueError('invalid callback record')
                if record['ide'] != ide:
                    continue
                self._validate_observation(record)
            except (ValueError, TypeError, RecursionError):
                invalid_path = Path(str(path) + '.invalid')
                os.replace(path, invalid_path)
                invalid.append(invalid_path)
                continue
            if len(observations) >= limit:
                break
            observations.append(ObservationSnapshot(path, record))
        return ObservationBatch(tuple(observations), tuple(invalid))

    def ack_observation(self, snapshot: ObservationSnapshot) -> None:
        snapshot.path.unlink()

    def fail_observation(self, snapshot: ObservationSnapshot, *, max_attempts: int, policy_id: str) -> bool:
        """Retain an attempted callback, or quarantine it at the existing limit."""
        record = snapshot.record
        record['attempts'] = record.get('attempts', 0) + 1
        if record['attempts'] >= max_attempts:
            self.atomic_write_json(Path(self.paths.batch_dir) / (record['span_id'] + '.quarantine.json'), {
                'record': record, 'policy_id': policy_id, 'reason': 'export_attempts_exhausted',
            })
            snapshot.path.unlink()
            return True
        self.atomic_write_json(snapshot.path, record)
        return False

    def queue_closed_observation(self, session_key: str, ide: str, context: dict,
                                 event: str, data: dict) -> ObservationSnapshot:
        return self.queue_observation({
            'context': self.closed_root_identity(context), 'session_id': session_key,
            'ide': ide, 'event': event, 'data': data, 'span_id': self.span_id_factory(),
            'timestamp_ns': data['_hook_event_time_ns'],
        })

    def observe(self, session_key: str, ide: str, event: str, data: dict,
                initial_context: dict | None, new_context_factory: Callable[[], dict]) -> ObservationOwner:
        with self.session_lock(session_key):
            latest = self.load_session(session_key)
            closed = self.load_closed_session(session_key, ide)
            target = None
            if event == 'SessionEnd':
                if (initial_context and initial_context.get('ide') == ide and latest
                        and execution_owner(initial_context) != execution_owner(latest)):
                    target = initial_context
                elif latest is None:
                    target = closed
                elif (closed and data['_hook_event_time_ns'] < latest.get('start_time_ns', 0)
                      and data['_hook_event_time_ns'] >= closed.get('start_time_ns', 0)):
                    target = closed
            if target:
                self.queue_closed_observation(session_key, ide, target, event, data)
                return ObservationOwner(target, True)
            if latest is None:
                latest = new_context_factory()
                latest['session_id'] = session_key
                if closed:
                    latest['execution_epoch'] = closed.get('execution_epoch', 0) + 1
                self.atomic_write_json(self.session_path(session_key), latest)
            return ObservationOwner(latest, False)

    def append_batch(self, generation_key: str, event: str, data: dict) -> dict:
        observed = data.get('_hook_observed_time_ns') or self.clock.time_ns()
        record = {'event': event, 'timestamp_ns': data.get('_hook_event_time_ns') or observed,
                  'observed_time_ns': observed, 'span_id': self.span_id_factory(), 'data': data}
        with self.batch_lock(generation_key):
            path = self.batch_path(generation_key)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=True) + '\n')
        return record

    def load_batch(self, key: str) -> list[dict]:
        events = []
        try:
            with self.batch_path(key).open(encoding='utf-8') as stream:
                for line in stream:
                    if line.strip():
                        try:
                            events.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except OSError:
            pass
        return events

    def clear_batch(self, key: str) -> None:
        try:
            self.batch_path(key).unlink(missing_ok=True)
        except OSError:
            pass

    def snapshot_batch(self, generation_key: str, session_context: dict | None = None) -> BatchSnapshot:
        def read():
            with self.batch_lock(generation_key):
                return sorted(self.load_batch(generation_key), key=lambda item: item.get('timestamp_ns') or 0)
        def snapshot(latest):
            records = read()
            if records:
                latest.setdefault('batch_handoffs', {}).setdefault(generation_key, {'installed': False, 'pending': []})
            return records
        owner = (session_context or {}).get('session_id')
        if owner:
            transaction = self.transact_session(owner, snapshot, expected_owner=execution_owner(session_context))
            if transaction.matched and transaction.context is not None:
                session_context.update(transaction.context)
                records = transaction.value
            else:
                records = read()
        else:
            records = read()
        return BatchSnapshot(generation_key, tuple(records), frozenset(batch_record_key(item) for item in records))

    def ack_batch(self, snapshot: BatchSnapshot, *, retire: bool = False) -> AckResult:
        with self.batch_lock(snapshot.generation_key):
            current = self.load_batch(snapshot.generation_key)
            remaining = [item for item in current if batch_record_key(item) not in snapshot.consumed]
            if remaining and not retire:
                return AckResult(False, len(remaining))
            if remaining:
                path = self.batch_path(snapshot.generation_key)
                temporary = Path(str(path) + '.ack.tmp')
                with temporary.open('w', encoding='utf-8') as stream:
                    stream.writelines(json.dumps(item, ensure_ascii=True) + '\n' for item in remaining)
                os.replace(temporary, path)
            else:
                self.clear_batch(snapshot.generation_key)
            return AckResult(not remaining, len(remaining))

    def identity_path(self, generation_key: str) -> Path:
        return Path(str(self.batch_path(generation_key)) + '.identity.json')

    def load_export_identity(self, generation_key: str) -> dict | None:
        try:
            with self.identity_path(generation_key).open(encoding='utf-8') as stream:
                return json.load(stream)
        except FileNotFoundError:
            return None

    def save_export_identity(self, generation_key: str, identity: dict) -> None:
        self.atomic_write_json(self.identity_path(generation_key), identity)

    def clear_export_identity(self, generation_key: str) -> None:
        self.identity_path(generation_key).unlink(missing_ok=True)

    def quarantine_generation(self, generation_key: str, identity: dict, events: list | tuple,
                              session_context: dict | None, policy_id: str) -> None:
        self.atomic_write_json(str(self.identity_path(generation_key)) + '.quarantine.json', {
            'identity': identity, 'events': events, 'session_context': session_context,
            'policy_id': policy_id, 'reason': 'export_attempts_exhausted',
        })

    def snapshot_root(self, session_key: str, context: dict,
                      expected: ExecutionSignature | tuple) -> RootExportSnapshot | None:
        def freeze(latest):
            if execution_signature(latest) != expected:
                return None
            filename = latest.get('root_export_file') or self.span_id_factory() + '.session-export.json'
            path = Path(self.paths.batch_dir) / filename
            if latest.get('root_export_file'):
                with path.open(encoding='utf-8') as stream:
                    snapshot = json.load(stream)
            else:
                snapshot = {'context': dict(context), 'events': []}
            known = {batch_record_key(item) for item in snapshot['events']}
            snapshot['events'].extend(item for item in self.load_batch(f'{session_key}_session')
                                      if batch_record_key(item) not in known)
            self.atomic_write_json(path, snapshot)
            latest['root_export_file'] = filename
            return RootExportSnapshot(session_key, filename, ExecutionSignature(*expected),
                                      snapshot['context'], tuple(snapshot['events']))
        return self.transact_session(session_key, freeze).value

    def load_root_snapshot(self, session_key: str, filename: str,
                           expected: ExecutionSignature | tuple | None = None) -> RootExportSnapshot:
        with (Path(self.paths.batch_dir) / filename).open(encoding='utf-8') as stream:
            snapshot = json.load(stream)
        signature = execution_signature(snapshot['context']) if expected is None else ExecutionSignature(*expected)
        return RootExportSnapshot(session_key, filename, signature,
                                  snapshot['context'], tuple(snapshot['events']))

    def ack_root(self, snapshot: RootExportSnapshot) -> AckResult:
        path = Path(self.paths.batch_dir) / snapshot.filename
        with path.open(encoding='utf-8') as stream:
            accepted_context = json.load(stream)['context']
        with self.session_lock(snapshot.session_key):
            latest = self.load_session(snapshot.session_key)
            if latest and execution_signature(latest) == snapshot.expected_signature:
                # A producer journals before committing the session revision.
                # Revision equality therefore cannot alone prove that every
                # callback in the journal was in the accepted export snapshot.
                journal_key = f'{snapshot.session_key}_session'
                with self.batch_lock(journal_key):
                    consumed = {batch_record_key(item) for item in snapshot.events}
                    remaining = [item for item in self.load_batch(journal_key)
                                 if batch_record_key(item) not in consumed]
                    if remaining:
                        return AckResult(False, len(remaining))
                    self.remember_closed_session(snapshot.session_key, accepted_context)
                    self.clear_batch(journal_key)
                    self.clear_session(snapshot.session_key)
            elif latest and execution_owner(latest) != snapshot.expected_signature[:2]:
                self.remember_closed_session(snapshot.session_key, accepted_context)
                latest['pending_session_exports'] = [item for item in latest.get('pending_session_exports', [])
                                                     if item != snapshot.filename]
                self.atomic_write_json(self.session_path(snapshot.session_key), latest)
            elif latest:
                return AckResult(False)
            else:
                self.remember_closed_session(snapshot.session_key, accepted_context)
        path.unlink()
        return AckResult(True)

    def pending_batch_keys(self, session_key: str, context: dict | None) -> list[str]:
        keys = []
        if context:
            for key in [*(context.get('pending_generations') or []), context.get('current_generation')]:
                if key and key not in keys:
                    keys.append(key)
        directory = Path(self.paths.batch_dir)
        if directory.is_dir():
            for path in directory.iterdir():
                if not path.name.endswith('.jsonl'):
                    continue
                key = path.name[:-6]
                if key == f'{session_key}_session' or key in keys:
                    continue
                if any(_session_key(item.get('data') or {}) == session_key for item in self.load_batch(key)):
                    keys.append(key)
        return keys

    def cleanup(self) -> None:
        """Expire only baseline-approved closed roots and orphaned batches.

        Ownership aliases, pending session records, immutable root snapshots and
        quarantine retain their existing lifetime.
        """
        ttl = self.settings.ttl_seconds
        if ttl <= 0:
            return
        now = self.clock.time()
        marker = Path(self.paths.cleanup_marker)
        try:
            if marker.exists() and now - marker.stat().st_mtime < self.settings.cleanup_interval_seconds:
                return
            Path(self.paths.state_dir).mkdir(parents=True, exist_ok=True)
            marker.write_text(str(now), encoding='utf-8')
        except OSError:
            return
        cutoff = now - ttl
        directory = Path(self.paths.session_dir).parent / 'closed'
        if directory.is_dir():
            for path in directory.iterdir():
                try:
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        with path.open(encoding='utf-8') as stream:
                            closed = json.load(stream)
                        if isinstance(closed, dict) and isinstance(closed.get('session_id'), str):
                            with self.session_lock(closed['session_id']):
                                if path.stat().st_mtime < cutoff:
                                    path.unlink()
                except (OSError, ValueError, TypeError):
                    continue
        directory = Path(self.paths.batch_dir)
        if directory.is_dir():
            for path in directory.iterdir():
                try:
                    if not path.is_file() or path.stat().st_mtime >= cutoff:
                        continue
                    if path.name.endswith(('.quarantine.json', '.session-export.json')):
                        continue
                    if path.name.endswith('.identity.json') and Path(str(path).removesuffix('.identity.json')).exists():
                        continue
                    events = self.load_batch(path.name.removesuffix('.jsonl'))
                    owner = next((_session_key(item.get('data') or {}) for item in events
                                  if _session_key(item.get('data') or {})), None)
                    if not owner or not self.session_path(owner).exists():
                        path.unlink()
                except OSError:
                    continue

    def stale_sessions(self) -> list[tuple[Path, dict]]:
        """Bound both selected sessions and decoding work during maintenance.

        Preserve the sixteen-record recent retry window, then decode at most
        max(16, session limit) stale records. Malformed backlogs cannot turn one
        callback into unbounded JSON parsing. Empty documents retain the
        existing cleanup behavior; malformed nonempty documents are retained.
        """
        if self.settings.ttl_seconds <= 0 or self.settings.stale_flush_session_limit <= 0:
            return []
        directory = Path(self.paths.session_dir)
        if not directory.is_dir():
            return []
        cutoff = self.clock.time() - self.settings.ttl_seconds
        stale, recent = [], []
        for path in directory.iterdir():
            try:
                if path.is_file():
                    item = (path.stat().st_mtime, path)
                    (stale if item[0] < cutoff else recent).append(item)
            except OSError:
                continue
        ready = []
        for mtime, path in sorted(recent, reverse=True)[:16]:
            try:
                with path.open(encoding='utf-8') as stream:
                    context = json.load(stream)
                if isinstance(context, dict) and context.get('finalizing') is True:
                    ready.append((mtime, path, context))
            except (OSError, ValueError, RecursionError):
                continue
        candidates = sorted(ready) + [(mtime, path, None) for mtime, path in sorted(stale)]
        result = []
        stale_probes = 0
        stale_probe_limit = max(16, self.settings.stale_flush_session_limit)
        for _mtime, path, context in candidates:
            if len(result) >= self.settings.stale_flush_session_limit:
                break
            try:
                if context is None:
                    if stale_probes >= stale_probe_limit:
                        break
                    stale_probes += 1
                    with path.open(encoding='utf-8') as stream:
                        context = json.load(stream)
                if not context:
                    path.unlink()
                    continue
                if not isinstance(context, dict):
                    continue
                key = context.get('session_id')
                if not isinstance(key, str) or not key:
                    key = path.name.removesuffix('.json')
                if self.session_path(key).absolute() == path.absolute():
                    result.append((path, context))
            except (OSError, ValueError, TypeError, RecursionError):
                continue
        return result
