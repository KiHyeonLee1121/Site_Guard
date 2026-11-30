import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from siteguard.config import load
from siteguard.network.cloud_client import HttpCloud
from siteguard.network.event_sync import EventSync
from siteguard.storage.database import Database

spec = importlib.util.spec_from_file_location('event_receiver', Path(__file__).resolve().parents[1] / 'tools/event_receiver.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
export_spec = importlib.util.spec_from_file_location('export_events', Path(__file__).resolve().parents[1] / 'tools/export_events.py')
export_module = importlib.util.module_from_spec(export_spec)
export_spec.loader.exec_module(export_module)


class EventReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = module.EventStore(self.temp.name)
        self.addCleanup(self.store.close)
        self.token = 'receiver-test-token-with-at-least-24-characters'
        self.server = module.create_server(self.store, self.token, 0)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.url = 'http://127.0.0.1:{}/events'.format(self.server.server_port)
        self.event = {'id': str(uuid4()), 'kind': 'wireless_test', 'detail': '전송 확인'}

    def close_server(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def test_cloud_client_delivers_once_when_retried(self):
        client = HttpCloud(self.url, self.token, 2)
        client.send(self.event)
        client.send(self.event)
        self.assertEqual(self.store.count(), 1)
        lines = self.store.export.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])['event'], self.event)

    def test_unauthorized_event_is_not_saved(self):
        with self.assertRaises(HTTPError) as caught:
            HttpCloud(self.url, 'wrong-token', 2).send(self.event)
        self.assertEqual(caught.exception.code, 401)
        caught.exception.close()
        self.assertEqual(self.store.count(), 0)

    def test_late_hardware_response_updates_the_same_event(self):
        client = HttpCloud(self.url, self.token, 2)
        client.send(dict(self.event, arduino_response=None))
        client.send(dict(self.event, arduino_response={'ok': True}))
        self.assertEqual(self.store.count(), 1)
        lines = self.store.export.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(json.loads(lines[0])['event']['arduino_response']['ok'])

    def test_mismatched_event_id_is_rejected(self):
        headers = {'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json',
                   'Idempotency-Key': str(uuid4())}
        request = Request(self.url, json.dumps(self.event).encode(), headers)
        with self.assertRaises(HTTPError) as caught:
            urlopen(request, timeout=2)
        self.assertEqual(caught.exception.code, 400)
        caught.exception.close()
        self.assertEqual(self.store.count(), 0)

    def test_saved_queue_is_acknowledged_after_delivery(self):
        database = Database(':memory:')
        self.addCleanup(database.close)
        database.add(self.event, cloud=True, now=1)
        sync = EventSync(database, HttpCloud(self.url, self.token, 2), load()['cloud'])
        self.assertEqual(sync.once(2), 1)
        self.assertEqual(database.get(self.event['id'])['cloud_status'], 'sent')
        self.assertEqual(self.store.count(), 1)

    def test_export_is_rebuilt_from_durable_database(self):
        with TemporaryDirectory() as directory:
            before = module.EventStore(directory)
            before.receive(self.event)
            before.export.write_text('incomplete-export', encoding='utf-8')
            before.close()
            after = module.EventStore(directory)
            try:
                self.assertEqual(after.count(), 1)
                self.assertEqual(json.loads(after.export.read_text(encoding='utf-8'))['event'], self.event)
            finally:
                after.close()

    def test_history_export_does_not_reset_pending_hardware_or_clip_state(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'source.sqlite3'
            database = Database(str(path))
            try:
                database.add(self.event, command_id='test-command', clip_pending=True)
                exported = list(export_module.export_events(path))
                self.assertEqual(exported[0]['id'], self.event['id'])
                self.assertIsNone(database.get(self.event['id'])['arduino_response'])
                self.assertTrue(database.get(self.event['id'])['clip_pending'])
            finally:
                database.close()


if __name__ == '__main__':
    unittest.main()
