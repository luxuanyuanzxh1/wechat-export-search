"""Bounded import parsers. Export content is inert data, never instructions."""
import json
import math
from datetime import datetime, timezone

MAX_MESSAGES = 100_000
MAX_TEXT = 200_000
CHATLAB_TYPES = {0: 'text', 1: 'image', 2: 'voice', 3: 'video', 4: 'file',
                 5: 'emoji', 7: 'link', 8: 'location', 20: 'red_packet',
                 21: 'transfer', 22: 'poke', 23: 'call', 24: 'share',
                 25: 'reply', 26: 'forward', 27: 'contact', 80: 'system',
                 81: 'recall', 99: 'unknown'}
KINDS = {'dm', 'group', 'official_account', 'unknown'}
TYPES = set(CHATLAB_TYPES.values()) | {'article', 'unknown'}


class InvalidExport(ValueError):
    """Only fixed error codes are safe for CLI output."""


def require(condition, code):
    if not condition:
        raise InvalidExport(code)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate_json_key')
        result[key] = value
    return result


def loads(text):
    try:
        return json.loads(text, object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(InvalidExport('invalid_number')))
    except (json.JSONDecodeError, RecursionError, UnicodeError):
        raise InvalidExport('invalid_json') from None


def string(value, nullable=False, maximum=MAX_TEXT):
    if nullable and value is None:
        return None
    require(isinstance(value, str) and len(value) <= maximum and '\x00' not in value,
            'invalid_string')
    return value


def identifier(value, nullable=False):
    if nullable and value is None:
        return None
    value = string(value, maximum=1024)
    require(bool(value), 'empty_identifier')
    return value


def timestamp(value):
    """Never invent a timezone or substitute import time for missing source time."""
    if value is None:
        return None
    try:
        if type(value) in (int, float):
            require(math.isfinite(value) and abs(value) < 253402300800, 'timestamp_not_seconds')
            moment = datetime.fromtimestamp(value, timezone.utc)
        else:
            require(isinstance(value, str) and len(value) <= 64, 'invalid_timestamp')
            moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
            require(moment.utcoffset() is not None, 'timezone_required')
        return moment.astimezone(timezone.utc).isoformat(timespec='microseconds')
    except (ValueError, OverflowError, OSError) as error:
        if isinstance(error, InvalidExport):
            raise
        raise InvalidExport('invalid_timestamp') from None


def attachments(value):
    if value is None:
        return []
    require(isinstance(value, list) and len(value) <= 100, 'invalid_attachments')
    result = []
    for entry in value:
        require(isinstance(entry, dict), 'invalid_attachment')
        ref = string(entry.get('ref'), nullable=True, maximum=4096)
        declared = entry.get('available')
        require(declared is None or type(declared) is bool, 'invalid_attachment_availability')
        result.append({'ref': ref, 'kind': string(entry.get('kind'), nullable=True, maximum=64),
                       'declared_available': declared, 'availability_verified': False})
    return result


def native(document):
    require(isinstance(document, dict) and document.get('format') == 'personal-wechat-export'
            and type(document.get('version')) is int and document.get('version') == 1
            and document.get('platform') == 'wechat', 'native_header')
    conversations = document.get('conversations')
    require(isinstance(conversations, list), 'conversations_required')
    rows = []
    for conv in conversations:
        require(isinstance(conv, dict), 'invalid_conversation')
        conv_id = identifier(conv.get('id'))
        kind = conv.get('kind', 'unknown')
        require(kind in KINDS, 'invalid_conversation_kind')
        messages = conv.get('messages')
        require(isinstance(messages, list), 'messages_required')
        for message in messages:
            require(isinstance(message, dict), 'invalid_message')
            source_type = message.get('type')
            require(source_type is None or isinstance(source_type, (str, int))
                    and not isinstance(source_type, bool), 'invalid_message_type')
            message_type = source_type if source_type in TYPES else 'unknown'
            rows.append({'conversation_id': conv_id, 'conversation_kind': kind,
                         'platform_conversation_id': identifier(conv.get('platform_id'), nullable=True),
                         'platform_message_id': identifier(message.get('id'), nullable=True),
                         'sender_id': identifier(message.get('sender_id'), nullable=True),
                         'timestamp_utc': timestamp(message.get('timestamp')),
                         'source_timestamp': message.get('timestamp'),
                         'type': message_type, 'source_type': source_type,
                         'text': string(message.get('text'), nullable=True),
                         'reply_to_id': identifier(message.get('reply_to_id'), nullable=True),
                         'attachments': attachments(message.get('attachments'))})
            require(len(rows) <= MAX_MESSAGES, 'message_limit')
    return rows


def chatlab(document, conversation_id):
    require(isinstance(document, dict), 'chatlab_header')
    header, meta = document.get('chatlab'), document.get('meta')
    require(isinstance(header, dict) and header.get('version') == '0.0.2', 'unsupported_chatlab_version')
    require(isinstance(meta, dict) and meta.get('platform') in ('wechat', 'weixin'), 'wechat_platform_required')
    require(meta.get('type') in ('private', 'group'), 'invalid_conversation_kind')
    # Names are not identity. The local selection supplies a stable conversation id.
    conv_id = identifier(conversation_id)
    rows = []
    messages = document.get('messages')
    require(isinstance(messages, list) and len(messages) <= MAX_MESSAGES, 'message_limit')
    for message in messages:
        require(isinstance(message, dict), 'invalid_message')
        kind = message.get('type')
        require(type(kind) is int, 'invalid_message_type')
        rows.append({'conversation_id': conv_id,
                     'platform_conversation_id': identifier(meta.get('groupId'), nullable=True),
                     'conversation_kind': 'dm' if meta['type'] == 'private' else 'group',
                     'platform_message_id': identifier(message.get('platformMessageId'), nullable=True),
                     'sender_id': identifier(message.get('sender'), nullable=True),
                     'timestamp_utc': timestamp(message.get('timestamp')),
                     'source_timestamp': message.get('timestamp'),
                     'type': CHATLAB_TYPES.get(kind, 'unknown'), 'source_type': kind,
                     'text': string(message.get('content'), nullable=True),
                     'reply_to_id': identifier(message.get('replyToMessageId'), nullable=True),
                     # No attachment schema in the reviewed v0.0.2 core. Do not
                     # interpret content as a path or download an embedded URL.
                     'attachments': []})
    return rows


def parse_export(raw, format_name, conversation_id=None):
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeError:
        raise InvalidExport('utf8_required') from None
    if format_name == 'native-json':
        return native(loads(text))
    if format_name == 'chatlab-json':
        return chatlab(loads(text), conversation_id)
    require(format_name == 'chatlab-jsonl', 'unsupported_format')
    document = None
    messages = []
    seen_message = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        row = loads(line)
        require(isinstance(row, dict), 'invalid_jsonl_row')
        row_type = row.get('_type')
        if document is None:
            require(row_type == 'header', 'jsonl_header_first')
            document = row
        elif row_type == 'message':
            seen_message = True
            messages.append(row)
            require(len(messages) <= MAX_MESSAGES, 'message_limit')
        elif row_type == 'member':
            require(not seen_message, 'jsonl_member_after_message')
            # Do not copy contact names, avatars or a member directory to the index.
        else:
            raise InvalidExport('invalid_jsonl_row_type')
    require(document is not None and bool(messages), 'jsonl_messages_required')
    document['messages'] = messages
    return chatlab(document, conversation_id)
