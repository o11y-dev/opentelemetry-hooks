"""Bounded, policy-local ownership learned from explicit subagent results.

Callers serialize mutations with the policy's binding lock. Records contain
identity and completion facts only; callback bodies do not belong here.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile


_REQUIRED = {
    'child_session_id', 'parent_session_id', 'parent_session_span_id',
    'parent_execution_epoch', 'parent_trace_id', 'parent_span_id',
    'observed_at_ns', 'completed_at_ns', 'background', 'status',
}
_OPTIONAL = {'provider', 'child_session_span_id', 'child_execution_epoch',
             'parent_trace_flags', 'parent_tracestate'}
_PARENT = ('parent_session_id', 'parent_session_span_id', 'parent_execution_epoch',
           'parent_trace_id', 'parent_span_id', 'parent_trace_flags', 'parent_tracestate')
_MAX_RECORD_BYTES = 32768


def _identity(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 4096


def _hex(value, length):
    return (isinstance(value, str) and bool(re.fullmatch('[0-9a-f]{' + str(length) + '}', value))
            and int(value, 16) != 0)


def _integer(value, *, positive=False):
    return type(value) is int and value >= (1 if positive else 0)


def _trace_flags(value):
    return isinstance(value, str) and bool(re.fullmatch('[0-9a-f]{2}', value))


def _tracestate(value):
    return (isinstance(value, str) and len(value) <= 8192 and value.isascii()
            and all(character == '\t' or ' ' <= character <= '~' for character in value))


class CursorSubagentBindings:
    """Persist exact child ownership without replacing a conflicting owner."""

    def __init__(self, directory, *, ttl_seconds, limit=128):
        if type(ttl_seconds) is not int:
            raise ValueError('ttl_seconds must be an integer')
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError('limit must be between one and 128')
        self.directory = Path(directory)
        self.ttl_seconds = max(0, ttl_seconds)
        self.limit = limit

    def _path(self, child_id):
        return self.directory / (hashlib.sha256(child_id.encode('utf-8')).hexdigest() + '.json')

    def _valid(self, record):
        if (not isinstance(record, dict) or not _REQUIRED <= record.keys()
                or record.keys() - (_REQUIRED | _OPTIONAL)
                or record.get('provider') != 'cursor'
                or not _identity(record.get('child_session_id'))
                or not _identity(record.get('parent_session_id'))
                or record['child_session_id'] == record['parent_session_id']
                or not _hex(record.get('parent_trace_id'), 32)
                or not _hex(record.get('parent_span_id'), 16)
                or not _hex(record.get('parent_session_span_id'), 16)
                or not _trace_flags(record.get('parent_trace_flags', '01'))
                or not _tracestate(record.get('parent_tracestate', ''))
                or not _integer(record.get('parent_execution_epoch'))
                or not _integer(record.get('observed_at_ns'), positive=True)
                or (record.get('completed_at_ns') is not None
                    and not _integer(record['completed_at_ns'], positive=True))
                or type(record.get('background')) is not bool
                or not isinstance(record.get('status'), str) or not record['status'].strip()
                or len(record['status']) > 128):
            return False
        claimed = 'child_session_span_id' in record or 'child_execution_epoch' in record
        return not claimed or (_hex(record.get('child_session_span_id'), 16)
                               and _integer(record.get('child_execution_epoch')))

    def _load(self, path):
        try:
            if path.is_symlink() or path.stat().st_size > _MAX_RECORD_BYTES:
                return None
            record = json.loads(path.read_text(encoding='utf-8'))
            if not self._valid(record):
                return None
            record.setdefault('parent_trace_flags', '01')
            record.setdefault('parent_tracestate', '')
            return record
        except (OSError, ValueError, TypeError, RecursionError):
            return None

    def _fresh(self, record, now_ns):
        return (record['observed_at_ns'] <= now_ns
                and (record['completed_at_ns'] is None or record['completed_at_ns'] <= now_ns)
                and (not self.ttl_seconds
                     or now_ns - record['observed_at_ns'] <= self.ttl_seconds * 1_000_000_000))

    def read(self, child_id, now_ns):
        if not _identity(child_id) or not _integer(now_ns, positive=True):
            return None
        record = self._load(self._path(child_id))
        if record and record['child_session_id'] == child_id and self._fresh(record, now_ns):
            return dict(record)
        return None

    def _prune(self, now_ns):
        """Bound work even when damaged or unrelated files occupy the directory."""
        count = 0
        try:
            with os.scandir(self.directory) as entries:
                for number, entry in enumerate(entries):
                    if number >= 256:
                        return None
                    if not entry.name.endswith('.json'):
                        continue
                    path = Path(entry.path)
                    record = self._load(path)
                    if (record and self.ttl_seconds
                            and now_ns - record['observed_at_ns'] > self.ttl_seconds * 1_000_000_000):
                        path.unlink()
                    else:
                        count += 1
        except OSError:
            return None
        return count

    def _write(self, record):
        encoded = (json.dumps(record, ensure_ascii=True, separators=(',', ':')) + '\n').encode('utf-8')
        if len(encoded) > _MAX_RECORD_BYTES:
            raise ValueError('binding record exceeds byte budget')
        self.directory.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix='.binding-', suffix='.tmp', dir=self.directory)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(encoded)
            os.replace(temporary, self._path(record['child_session_id']))
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def register(self, record, now_ns):
        """Register under the caller's binding lock; preserve the first owner."""
        if not isinstance(record, dict) or not _integer(now_ns, positive=True):
            return False
        proposed = {'provider': 'cursor', 'parent_trace_flags': '01', 'parent_tracestate': '', **record}
        if not self._valid(proposed) or not self._fresh(proposed, now_ns):
            return False
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        count = self._prune(now_ns)
        if count is None:
            return False
        child = proposed['child_session_id']
        path = self._path(child)
        previous = self.read(child, now_ns)
        if previous is None and path.exists():
            return False
        if previous:
            if any(previous[field] != proposed[field] for field in _PARENT):
                return False
            if any(field in record and field in previous and record[field] != previous[field]
                   for field in ('child_session_span_id', 'child_execution_epoch')):
                return False
            if previous['completed_at_ns'] is not None:
                # A replay of the initial background result cannot reopen a
                # completed child or replace its first completion time.
                return proposed['completed_at_ns'] in (None, previous['completed_at_ns'])
            proposed = {**previous, **proposed, 'observed_at_ns': previous['observed_at_ns']}
            for field in ('child_session_span_id', 'child_execution_epoch'):
                if field in previous:
                    if field in record and record[field] != previous[field]:
                        return False
                    proposed[field] = previous[field]
        elif count >= self.limit:
            return False
        # Edges are child -> parent. Traversing existing exact native edges
        # rejects cycles without inferring ownership from observation order.
        parent, seen = proposed['parent_session_id'], {child}
        for _ in range(self.limit + 1):
            if parent in seen:
                return False
            seen.add(parent)
            ancestor = self.read(parent, now_ns)
            if ancestor is None:
                try:
                    self._write(proposed)
                    return True
                except (OSError, ValueError):
                    return False
            parent = ancestor['parent_session_id']
        return False

    def claim_child(self, child_id, child_session_span_id, epoch, now_ns):
        """Bind the native child ID to one execution under the caller's lock."""
        if not _hex(child_session_span_id, 16) or not _integer(epoch):
            return False
        record = self.read(child_id, now_ns)
        if record is None:
            return False
        if 'child_session_span_id' in record:
            return (record['child_session_span_id'] == child_session_span_id
                    and record['child_execution_epoch'] == epoch)
        record.update(child_session_span_id=child_session_span_id, child_execution_epoch=epoch)
        try:
            self._write(record)
            return True
        except (OSError, ValueError):
            return False
