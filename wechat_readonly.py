"""Explicit local file import and metadata-only query CLI. No live WeChat access."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from formats import InvalidExport, loads, require
from local_index import LocalIndex, encoded, read_scoped

ROOT = Path(__file__).resolve().parent


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('demo', help='Import only bundled synthetic fixtures; safe to repeat')
    ingest = commands.add_parser('import-selection', help='Requires a locally reviewed source grant')
    ingest.add_argument('selection', help='Relative JSON path under inbox/')
    for name in ('preflight', 'import-local'):
        selection = commands.add_parser(name, help='Inspect selected file; import-local asks once in your local terminal')
        selection.add_argument('source', help='One owner-selected file under inbox/')
        selection.add_argument('--format', required=True, choices=('native-json', 'chatlab-json', 'chatlab-jsonl'))
        selection.add_argument('--namespace', default='owner-selected-wechat', help='A local account alias, not a raw account ID')
        selection.add_argument('--conversation-key', default=None, help='Stable local alias for a single ChatLab conversation')
    commands.add_parser('conversations', help='Opaque conversation references and counts only')
    commands.add_parser('report', help='Coverage, missing evidence, disabled capabilities')
    commands.add_parser('query', help='Read a bounded JSON request from stdin; never return original text')
    args = parser.parse_args(argv)
    index = LocalIndex(ROOT)
    try:
        if args.command == 'demo':
            result = {'synthetic_only': True, 'imports': [
                index.import_export('examples/synthetic-native.json', 'native-json', 'synthetic-owner', synthetic=True),
                index.import_export('examples/synthetic-chatlab.jsonl', 'chatlab-jsonl', 'synthetic-owner',
                                    'synthetic-group', synthetic=True)]}
        elif args.command == 'import-selection':
            parts = Path(args.selection).parts
            require(bool(parts) and parts[0] == 'inbox', 'selection_area_required')
            grant = loads(read_scoped(ROOT, args.selection, 16_384).decode('utf-8'))
            require(isinstance(grant, dict), 'invalid_selection')
            result = index.import_export(grant.get('source'), grant.get('format'), grant.get('namespace'),
                                         grant.get('conversation_id'), grant=grant)
        elif args.command == 'query':
            raw = sys.stdin.buffer.read(8193)
            require(len(raw) <= 8192, 'query_size_limit')
            request = loads(raw.decode('utf-8'))
            require(isinstance(request, dict) and set(request) <=
                    {'keyword', 'conversation_ref', 'from_date', 'to_date', 'timezone_name', 'limit'},
                    'invalid_query_fields')
            result = index.query(**request)
        elif args.command in ('preflight', 'import-local'):
            result = index.preflight(args.source, args.format, args.conversation_key)
            if args.command == 'import-local':
                # This prompt is for the owner at a local terminal. It is not
                # permission for an AI to manufacture consent by typing it.
                require(sys.stdin.isatty(), 'local_owner_confirmation_required')
                print(encoded(result))
                confirmation = input('仅将指定整份导出文件建立本地明文索引。工具不会联网或发消息。确认请输入 IMPORT：')
                require(confirmation == 'IMPORT', 'import_not_confirmed')
                grant = {'version': 1, 'approved': True, 'source': args.source,
                         'sha256': result['source_sha256'], 'namespace': args.namespace,
                         'format': args.format, 'conversation_id': args.conversation_key,
                         'conversation_scope': 'whole_selected_export'}
                result = index.import_export(args.source, args.format, args.namespace,
                                             args.conversation_key, grant=grant)
        elif args.command == 'conversations':
            result = index.conversations()
        else:
            result = index.report()
        print(encoded(result))
        return 0
    except InvalidExport as error:
        print(encoded({'ok': False, 'error': str(error), 'raw_content_returned': False}))
    except (OSError, sqlite3.Error, TypeError, KeyError, UnicodeError, ValueError):
        # Never echo paths, source JSON, query terms, contact IDs or exception text.
        print(encoded({'ok': False, 'error': 'invalid_or_unavailable', 'raw_content_returned': False}))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
