"""Authenticated local receiver for events delivered through an SSH reverse tunnel."""

import argparse
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sqlite3
from threading import RLock
from urllib.parse import urlsplit
from uuid import UUID


class EventStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.export = self.directory / 'received-events.jsonl'
        self.lock = RLock()
        self.db = sqlite3.connect(str(self.directory / 'received-events.sqlite3'), check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS messages '
                        '(id TEXT PRIMARY KEY, received_utc TEXT NOT NULL, payload TEXT NOT NULL)')
        self.db.commit()
        self.rebuild_needed = True
        self._rebuild_export()

    def _rebuild_export(self):
        temporary = self.export.with_suffix('.jsonl.tmp')
        with temporary.open('w', encoding='utf-8', newline='\n') as stream:
            for row in self.db.execute('SELECT received_utc,payload FROM messages ORDER BY rowid'):
                stream.write(json.dumps({'received_utc': row[0], 'event': json.loads(row[1])}, ensure_ascii=False) + '\n')
        temporary.replace(self.export)
        self.rebuild_needed = False

    def receive(self, event):
        received = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(event, ensure_ascii=False)
        with self.lock:
            previous = self.db.execute('SELECT payload FROM messages WHERE id=?', (event['id'],)).fetchone()
            with self.db:
                inserted = previous is None
                if inserted:
                    self.db.execute('INSERT INTO messages VALUES (?,?,?)', (event['id'], received, payload))
                else:
                    existing = json.loads(previous[0])
                    merged = dict(existing, **event)
                    if merged != existing:
                        self.db.execute('UPDATE messages SET payload=? WHERE id=?',
                                        (json.dumps(merged, ensure_ascii=False), event['id']))
                        self.rebuild_needed = True
            try:
                if self.rebuild_needed:
                    self._rebuild_export()
                elif inserted:
                    with self.export.open('a', encoding='utf-8', newline='\n') as stream:
                        stream.write(json.dumps({'received_utc': received, 'event': event}, ensure_ascii=False) + '\n')
            except OSError:
                self.rebuild_needed = True
                raise
            return inserted

    def count(self):
        with self.lock:
            return self.db.execute('SELECT count(*) FROM messages').fetchone()[0]

    def close(self):
        self.db.close()


def create_server(store, token, port=8770):
    if len(token) < 24:
        raise ValueError('Receiver token must have at least 24 characters')
    expected = ('Bearer ' + token).encode('utf-8')

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, *args):
            pass

        def respond(self, status, data):
            content = json.dumps(data).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            try:
                self.wfile.write(content)
            except OSError:
                pass

        def authorized(self):
            if not hmac.compare_digest(self.headers.get('Authorization', '').encode('utf-8'), expected):
                self.respond(401, {'error': 'Authentication required'})
                return False
            return True

        def do_GET(self):
            if not self.authorized():
                return
            if urlsplit(self.path).path == '/health':
                self.respond(200, {'stored': store.count()})
            else:
                self.respond(404, {'error': 'Not found'})

        def do_POST(self):
            if not self.authorized():
                return
            if urlsplit(self.path).path != '/events':
                self.respond(404, {'error': 'Not found'})
                return
            try:
                lengths = self.headers.get_all('Content-Length', [])
                if len(lengths) != 1 or self.headers.get('Transfer-Encoding'):
                    raise ValueError('One Content-Length is required')
                size = int(lengths[0])
                if not 0 < size <= 65536 or self.headers.get_content_type() != 'application/json':
                    raise ValueError('Expected a JSON event of at most 64 KiB')
                content = self.rfile.read(size)
                if len(content) != size:
                    raise ValueError('Incomplete event')
                event = json.loads(content.decode('utf-8'))
                if not isinstance(event, dict) or not isinstance(event.get('id'), str):
                    raise ValueError('Event id is required')
                UUID(event['id'])
                if self.headers.get('Idempotency-Key') != event['id']:
                    raise ValueError('Idempotency-Key must match event id')
                if not isinstance(event.get('kind'), str) or not 0 < len(event['kind']) <= 100:
                    raise ValueError('Event kind is required')
            except (ValueError, UnicodeError, RecursionError, OSError) as error:
                self.respond(400, {'error': str(error)})
                return
            try:
                inserted = store.receive(event)
            except (OSError, sqlite3.Error):
                self.respond(503, {'error': 'Event storage temporarily unavailable'})
                return
            if inserted:
                print('Received {} id={}'.format(event['kind'], event['id']), flush=True)
            self.respond(200, {'id': event['id'], 'duplicate': not inserted})

    # Wireless transport is encrypted by SSH; the receiver itself is local only.
    return HTTPServer(('127.0.0.1', port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='Private client JSON containing receiver_token')
    parser.add_argument('--directory', default='received-events')
    parser.add_argument('--port', type=int, default=8770)
    args = parser.parse_args()
    token = json.loads(Path(args.config).read_text(encoding='utf-8-sig'))['receiver_token']
    store = EventStore(args.directory)
    server = create_server(store, token, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()


if __name__ == '__main__':
    main()
