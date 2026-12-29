"""Local export index. No network, models, client database access or senders."""
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
from zoneinfo import ZoneInfo

from formats import InvalidExport, identifier, parse_export, require

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_INDEX_BYTES = 256 * 1024 * 1024


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def scoped_path(root, relative, must_exist=True):
    require(isinstance(relative, str), 'relative_path_required')
    relative = Path(relative)
    require(not relative.is_absolute() and bool(relative.parts) and '..' not in relative.parts,
            'path_outside_scope')
    root = Path(root).absolute()
    current = root
    require(root.is_dir() and not root.is_symlink(), 'invalid_workspace')
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise InvalidExport('symlink_refused')
        if current.exists():
            mode = current.stat()
            require(stat.S_ISDIR(mode.st_mode) or stat.S_ISREG(mode.st_mode), 'regular_file_required')
            if stat.S_ISREG(mode.st_mode):
                require(mode.st_nlink == 1, 'hardlink_refused')
    require(current.resolve().is_relative_to(root.resolve()), 'path_outside_scope')
    require(not must_exist or current.is_file(), 'source_unavailable')
    return current


def read_scoped(root, relative, maximum=MAX_FILE_BYTES):
    path = scoped_path(root, relative)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, 'regular_file_required')
        require(before.st_size <= maximum, 'file_limit')
        raw = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())
        require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns), 'source_changed')
        require(len(raw) <= maximum, 'file_limit')
    return raw


class LocalIndex:
    def __init__(self, root):
        self.root = Path(root).absolute()

    def preflight(self, relative, format_name, conversation_id=None):
        require(Path(relative).parts and Path(relative).parts[0] == 'inbox', 'input_area_required')
        raw = read_scoped(self.root, relative)
        rows = parse_export(raw, format_name, conversation_id)
        known = [row['timestamp_utc'] for row in rows if row['timestamp_utc'] is not None]
        return {'source_sha256': hashlib.sha256(raw).hexdigest(), 'format': format_name,
                'messages': len(rows), 'conversations': len({row['conversation_id'] for row in rows}),
                'known_time_start_utc': min(known) if known else None,
                'known_time_end_utc': max(known) if known else None,
                'unknown_timestamps': sum(row['timestamp_utc'] is None for row in rows),
                'raw_content_returned': False, 'index_written': False,
                'full_wechat_coverage': None}

    def _database(self, writable=False):
        private = scoped_path(self.root, 'private', must_exist=False)
        if writable and not private.exists():
            private.mkdir(mode=0o700)
        require(private.is_dir(), 'index_not_initialized')
        path = scoped_path(self.root, 'private/index.sqlite', must_exist=False)
        new = not path.exists()
        if writable and new:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        require(path.is_file(), 'index_not_initialized')
        require(path.stat().st_size <= MAX_INDEX_BYTES, 'index_limit')
        connection = sqlite3.connect(path.as_uri() + ('?mode=rw' if writable else '?mode=ro'),
                                     uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        if writable:
            page_size = connection.execute('PRAGMA page_size').fetchone()[0]
            connection.execute('PRAGMA max_page_count=' + str(MAX_INDEX_BYTES // page_size))
        if writable and new:
            with connection:
                connection.executescript('''
                    CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE messages (
                        key TEXT PRIMARY KEY, conversation_ref TEXT NOT NULL,
                        kind TEXT NOT NULL, timestamp_utc TEXT, type TEXT NOT NULL,
                        text TEXT, payload TEXT NOT NULL, fingerprint TEXT NOT NULL);
                    CREATE INDEX message_time ON messages(timestamp_utc);
                    CREATE INDEX message_conversation ON messages(conversation_ref);
                    CREATE TABLE sources (
                        key TEXT PRIMARY KEY, file_sha256 TEXT NOT NULL, format TEXT NOT NULL,
                        namespace TEXT NOT NULL, imported_at TEXT NOT NULL,
                        count INTEGER NOT NULL, synthetic INTEGER NOT NULL);
                    CREATE TABLE origins (
                        source_key TEXT REFERENCES sources(key), ordinal INTEGER,
                        message_key TEXT REFERENCES messages(key),
                        source_payload TEXT NOT NULL,
                        PRIMARY KEY(source_key, ordinal));
                ''')
                connection.executemany('INSERT INTO metadata VALUES (?, ?)',
                                       [('version', '1'), ('salt', secrets.token_hex(32))])
        version = connection.execute("SELECT value FROM metadata WHERE key='version'").fetchone()
        require(version is not None and version[0] == '1', 'unsupported_index_version')
        return connection

    @staticmethod
    def _ref(connection, value, prefix):
        salt = connection.execute("SELECT value FROM metadata WHERE key='salt'").fetchone()[0]
        return prefix + hmac.new(bytes.fromhex(salt), encoded(value).encode(), hashlib.sha256).hexdigest()[:24]

    def import_export(self, relative, format_name, namespace, conversation_id=None,
                      *, grant=None, synthetic=False):
        identifier(namespace)
        area = Path(relative).parts[0] if Path(relative).parts else ''
        require(area in ('examples', 'inbox'), 'input_area_required')
        # True is a local provenance assertion, not a detector of private data.
        # Only bundled demonstrations may use the synthetic path.
        if synthetic:
            require(area == 'examples' and grant is None, 'synthetic_scope')
        else:
            require(area == 'inbox' and isinstance(grant, dict)
                    and grant.get('approved') is True and grant.get('version') == 1,
                    'real_source_not_approved')
            require(grant.get('source') == relative and grant.get('namespace') == namespace
                    and grant.get('format') == format_name
                    and grant.get('conversation_id') == conversation_id, 'grant_scope_mismatch')
        raw = read_scoped(self.root, relative)
        source_hash = hashlib.sha256(raw).hexdigest()
        if not synthetic:
            require(grant.get('sha256') == source_hash, 'grant_hash_mismatch')
        rows = parse_export(raw, format_name, conversation_id)
        if not synthetic:
            scope = grant.get('conversation_scope', 'listed')
            require(scope in ('listed', 'whole_selected_export'), 'invalid_conversation_scope')
            if scope == 'listed':
                allowed = grant.get('allowed_conversations')
                require(isinstance(allowed, list) and bool(allowed)
                        and all(row['conversation_id'] in allowed for row in rows), 'conversation_not_approved')
        source_key = digest([namespace, conversation_id, format_name, source_hash])
        fallback_counts = Counter()
        with closing(self._database(writable=True)) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            previous = connection.execute('SELECT count FROM sources WHERE key=?', (source_key,)).fetchone()
            if previous:
                return {'added': 0, 'duplicates': previous['count'], 'source_replay': True,
                        'source_sha256': source_hash, 'real_source_read': not synthetic}
            connection.execute('INSERT INTO sources VALUES (?, ?, ?, ?, ?, ?, ?)',
                               (source_key, source_hash, format_name, namespace,
                                datetime.now(timezone.utc).isoformat(), len(rows), int(synthetic)))
            added = duplicates = 0
            for ordinal, row in enumerate(rows, start=1):
                # Encoding differences in equivalent exports are provenance,
                # not edits to the message. Preserve every variant in origins.
                fingerprint = digest({key: value for key, value in row.items()
                                      if key not in ('source_timestamp', 'platform_conversation_id')
                                      and (key != 'source_type' or row['type'] == 'unknown')})
                conv_ref = self._ref(connection, [namespace, row['conversation_id']], 'c_')
                if row['platform_message_id'] is None:
                    fallback_counts[fingerprint] += 1
                    identity = ['fallback', namespace, row['conversation_id'], fingerprint,
                                fallback_counts[fingerprint]]
                else:
                    identity = ['platform', namespace, row['conversation_id'], row['platform_message_id']]
                key = self._ref(connection, identity, 'm_')
                old = connection.execute('SELECT fingerprint FROM messages WHERE key=?', (key,)).fetchone()
                if old:
                    require(old['fingerprint'] == fingerprint, 'platform_id_content_conflict')
                    duplicates += 1
                else:
                    connection.execute('INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                                       (key, conv_ref, row['conversation_kind'], row['timestamp_utc'],
                                        row['type'], row['text'], encoded(row), fingerprint))
                    added += 1
                connection.execute('INSERT INTO origins VALUES (?, ?, ?, ?)',
                                   (source_key, ordinal, key, encoded(row)))
        return {'added': added, 'duplicates': duplicates, 'source_replay': False,
                'source_sha256': source_hash, 'real_source_read': not synthetic,
                'raw_content_returned': False}

    def conversations(self):
        with closing(self._database()) as connection:
            rows = connection.execute('''SELECT conversation_ref, kind, COUNT(*) AS count,
                MIN(timestamp_utc) AS first_known_utc, MAX(timestamp_utc) AS last_known_utc
                FROM messages GROUP BY conversation_ref, kind ORDER BY conversation_ref''').fetchall()
            return {'conversations': [dict(row) for row in rows], 'raw_identifiers_returned': False}

    def query(self, *, keyword=None, conversation_ref=None, from_date=None, to_date=None,
              timezone_name='Asia/Shanghai', limit=20):
        require(type(limit) is int and 1 <= limit <= 100, 'invalid_query_limit')
        require(keyword is None or isinstance(keyword, str) and 0 < len(keyword) <= 200,
                'invalid_keyword')
        clauses, params = [], []
        if keyword:
            escaped = keyword.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            clauses.append("text LIKE ? ESCAPE '\\'")
            params.append('%' + escaped + '%')
        if conversation_ref:
            require(isinstance(conversation_ref, str) and len(conversation_ref) == 26
                    and conversation_ref.startswith('c_')
                    and all(c in '0123456789abcdef' for c in conversation_ref[2:]), 'invalid_conversation_ref')
            clauses.append('conversation_ref=?')
            params.append(conversation_ref)
        try:
            zone = ZoneInfo(timezone_name)
            start = date.fromisoformat(from_date) if from_date is not None else None
            end = date.fromisoformat(to_date) if to_date is not None else None
            require(not (start and end) or start <= end, 'invalid_date_range')
            for value, operator in ((start, '>='), (end + timedelta(days=1) if end else None, '<')):
                if value:
                    utc = datetime.combine(value, datetime.min.time(), zone).astimezone(timezone.utc)
                    clauses.append('timestamp_utc ' + operator + ' ?')
                    params.append(utc.isoformat(timespec='microseconds'))
        except (ValueError, TypeError, OverflowError, KeyError):
            raise InvalidExport('invalid_query_date_or_timezone') from None
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        with closing(self._database()) as connection:
            total = connection.execute('SELECT COUNT(*) FROM messages' + where, params).fetchone()[0]
            rows = connection.execute('SELECT * FROM messages' + where
                                      + ' ORDER BY timestamp_utc IS NULL, timestamp_utc, key LIMIT ?',
                                      [*params, limit]).fetchall()
            results = []
            for row in rows:
                payload = json.loads(row['payload'])
                results.append({'message_ref': row['key'], 'conversation_ref': row['conversation_ref'],
                                'timestamp_utc': row['timestamp_utc'], 'type': row['type'],
                                'text_characters': len(row['text']) if row['text'] is not None else None,
                                'attachment_references': len(payload['attachments']),
                                'content': None, 'content_disclosed': False})
        return {'matched': total, 'returned': len(results), 'truncated': total > limit,
                'messages': results, 'unknown_time_matches_date_filter': False,
                'raw_content_returned': False, 'ai_summary': None}

    def report(self):
        counts = Counter()
        with closing(self._database()) as connection:
            types = dict(connection.execute('SELECT type, COUNT(*) FROM messages GROUP BY type').fetchall())
            for entry in connection.execute('SELECT payload FROM messages'):
                row = json.loads(entry['payload'])
                counts['messages'] += 1
                for label, value in [('missing_platform_id', row['platform_message_id']),
                                     ('unknown_timestamp', row['timestamp_utc']),
                                     ('unknown_sender', row['sender_id'])]:
                    counts[label] += int(value is None)
                counts['unknown_type'] += int(row['type'] == 'unknown')
                counts['media_without_reference'] += int(row['type'] in ('image', 'voice', 'video', 'file')
                                                         and not row['attachments'])
                for attachment in row['attachments']:
                    counts['attachment_references'] += 1
                    counts['declared_missing_attachments'] += int(attachment['declared_available'] is False)
                    counts['unchecked_attachments'] += 1
            totals = connection.execute('SELECT COUNT(*), SUM(NOT synthetic) FROM sources').fetchone()
        keys = ('messages', 'missing_platform_id', 'unknown_timestamp', 'unknown_sender', 'unknown_type',
                'media_without_reference', 'attachment_references', 'declared_missing_attachments',
                'unchecked_attachments')
        return {'schema_version': 1, 'counts': {key: counts[key] for key in keys}, 'types': types,
                'sources': totals[0], 'real_sources': totals[1] or 0,
                'all_wechat_messages': None, 'coverage_ratio': None, 'history_complete': None,
                'moments_coverage': None, 'favorites_coverage': None, 'official_account_archive_coverage': None,
                'attachment_bytes_read': False, 'attachment_availability_verified': False,
                'dedup_without_platform_id': 'content_and_occurrence_heuristic_not_exact',
                'live_collection_enabled': False, 'ai_summary_enabled': False, 'sending_enabled': False,
                'raw_content_returned': False}
