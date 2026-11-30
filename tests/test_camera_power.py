import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from siteguard.config import EXAMPLE_ROI, load
from siteguard.dashboard.server import DashboardState
from siteguard.engine.controller import ActionController
from siteguard.engine.roi_manager import ROIManager
from siteguard.hardware.camera_power import CameraPower
from siteguard.hardware.mock_hardware import MockActuator
from siteguard.pipeline import Pipeline
from siteguard.runtime import Engine
from siteguard.schemas import Frame
from siteguard.storage.database import Database
from siteguard.storage.event_logger import EventLogger
from siteguard.storage.event_categories import category_for
from siteguard.vision.detector_mock import MockDetector
from siteguard.vision.sources import LatestCamera, fixture
from siteguard.vision.tracker import Tracker


class CameraPowerTests(unittest.TestCase):
    def test_startup_requires_motion_and_repeated_false_keeps_original_deadline(self):
        power = CameraPower(10)
        self.assertFalse(power.update(None, 0))
        self.assertEqual(power.snapshot(0)['state'], 'waiting_pir')
        self.assertFalse(power.update(False, 1))
        self.assertTrue(power.update(True, 2))
        self.assertFalse(power.update(False, 3))
        self.assertFalse(power.update(False, 12.99))
        self.assertTrue(power.active)
        self.assertTrue(power.update(False, 13))
        self.assertFalse(power.active)

    def test_new_motion_cancels_countdown_and_sensor_loss_also_sleeps(self):
        power = CameraPower(10)
        power.update(True, 0)
        power.update(False, 1)
        power.update(True, 9)
        self.assertIsNone(power.snapshot(10)['shutdown_in_sec'])
        power.update(None, 10)
        self.assertEqual(power.snapshot(16)['shutdown_in_sec'], 4)
        self.assertTrue(power.update(None, 20))
        self.assertFalse(power.active)

    def test_uvc_capture_is_released_and_reopened_without_stale_frame(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        node = Path(directory.name, 'usb-camera')
        node.write_bytes(b'')
        discovery = patch('siteguard.vision.sources.camera_usb_node', return_value=str(node))
        discovery.start()
        self.addCleanup(discovery.stop)
        created = []
        class Capture:
            def __init__(self, *args):
                self.released = False
                self.reads = 0
                created.append(self)
            def isOpened(self):
                return True
            def set(self, *args):
                pass
            def read(self):
                time.sleep(.01)
                self.reads += 1
                if self.reads < 4:
                    return False, None  # UVC wake-up must not cause a reopen loop.
                return True, SimpleNamespace(shape=(48, 64, 3))
            def release(self):
                self.released = True
        cv = SimpleNamespace(VideoCapture=Capture, CAP_PROP_FRAME_WIDTH=1,
                             CAP_PROP_FRAME_HEIGHT=2, CAP_PROP_FPS=3)
        camera = LatestCamera(load()['source'])
        camera.cv2 = cv
        camera.set_enabled(False)
        camera.thread.start()
        def wait_until(predicate):
            deadline = time.monotonic() + 2
            while not predicate() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(predicate())
        try:
            time.sleep(.05)
            self.assertEqual(created, [])
            self.assertIsNone(camera.usb_wake.fd)
            camera.set_enabled(True)
            wait_until(lambda: camera.latest is not None)
            self.assertEqual(camera.open_count, 1)
            descriptor = camera.usb_wake.fd
            self.assertIsNotNone(descriptor)
            camera.set_enabled(False)
            wait_until(lambda: camera.close_count == 1)
            self.assertTrue(created[0].released)
            self.assertIsNone(camera.latest)
            self.assertFalse(camera.capture_open)
            self.assertIsNone(camera.usb_wake.fd)
            with self.assertRaises(OSError):
                os.fstat(descriptor)
            camera.set_enabled(True)
            wait_until(lambda: camera.open_count == 2 and camera.latest is not None)
        finally:
            camera.shutdown.set()
            camera.thread.join(2)
        self.assertTrue(all(cap.released for cap in created))
        self.assertIsNone(camera.usb_wake.fd)


class PowerEngineTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.config = load()
        self.config['source']['kind'] = 'camera'
        self.config['pir'].update(camera_control=True, emit_initial=True)
        self.db = Database(':memory:')
        self.addCleanup(self.db.close)
        self.actuator = MockActuator()
        self.actuator.status['pir'] = None
        self.pipeline = Pipeline(MockDetector(.45), Tracker(self.config['tracker']),
                                 ROIManager(directory / 'roi.json', EXAMPLE_ROI),
                                 self.config['policy'], ActionController(self.actuator))
        self.source = SimpleNamespace(status='sleeping', set_enabled=lambda enabled: None)
        self.dashboard = DashboardState({})
        self.engine = Engine(self.config, None, Event(), self.source, self.pipeline,
                             self.actuator, EventLogger(self.db, 'camera', False),
                             self.dashboard, SimpleNamespace(status='disabled'), None)

    def tick(self, now, pir, x=None):
        self.actuator.status['pir'] = pir
        frame = Frame(None, 640, 480, now, None, [fixture('person', x)]) if x is not None else None
        with patch('siteguard.runtime.time.monotonic', return_value=now):
            self.engine.step(frame)

    def test_sleep_stops_detector_and_does_not_report_camera_failure(self):
        self.tick(10, None, .78)
        self.tick(20, False, .78)
        self.assertEqual(self.engine.metrics.frames, 0)
        self.tick(21, True, .78)
        self.tick(21.5, True, .78)
        self.tick(22, True, .78)
        self.assertEqual(self.pipeline.controller.current.level, 2)
        self.tick(23, False, .78)
        self.tick(32.9, False, .78)
        count = self.engine.metrics.frames
        self.tick(33, False, .78)
        self.tick(99, False, .78)
        self.assertEqual(self.engine.metrics.frames, count)
        self.assertEqual(self.pipeline.controller.current.level, 0)
        self.assertEqual(self.pipeline.states, {})
        kinds = [event['kind'] for event in self.db.recent()]
        self.assertIn('camera_sleep', kinds)
        self.assertNotIn('camera_stale', kinds)
        self.tick(100, True, .78)
        self.assertEqual(self.pipeline.controller.current.level, 0)
        self.assertTrue(self.engine.camera_power.active)

    def test_each_roi_entry_is_logged_once_and_records_pir_during_grace(self):
        # Separate long gaps retire old tracks; repeated frames in a zone do not duplicate entry.
        for start, x in [(10, .18), (20, .5), (30, .78)]:
            self.tick(start, True, x)
            self.tick(start + .5, True, x)
            self.tick(start + 1, True, x)
        entries = [event for event in self.db.recent() if event['kind'] == 'roi_intrusion']
        self.assertEqual(sorted(event['category'] for event in entries), ['roi1', 'roi2', 'roi3'])
        self.assertTrue(all(event['pir'] is True for event in entries))
        self.tick(40, False, .5)
        entry = next(event for event in self.db.recent() if event['kind'] == 'roi_intrusion')
        self.assertFalse(entry['pir'])
        self.assertEqual(entry['camera_state'], 'holding')


class CategoryMigrationTests(unittest.TestCase):
    def test_finished_track_is_not_classified_as_intrusion(self):
        self.assertEqual(category_for({'kind': 'cleared', 'track': {'roi': 1}}), 'system')
        self.assertEqual(category_for({'kind': 'lost', 'track': {'roi': 3}}), 'system')

    def test_old_database_migrates_without_changing_event_time_or_identifier(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory, 'old.sqlite3'))
            conn = sqlite3.connect(path)
            conn.execute('''CREATE TABLE events (id TEXT PRIMARY KEY,created REAL NOT NULL,
                kind TEXT NOT NULL,payload TEXT NOT NULL,command_id TEXT,response TEXT,clip TEXT,
                clip_pending INTEGER NOT NULL DEFAULT 0,cloud_status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,next_attempt REAL NOT NULL DEFAULT 0,last_error TEXT)''')
            event = {'id': 'old', 'utc': '2026-11-27T12:00:00+00:00', 'kind': 'warning', 'track': {'roi': 2}}
            conn.execute('INSERT INTO events(id,created,kind,payload,cloud_status) VALUES(?,?,?,?,?)',
                         ('old', 123, 'warning', json.dumps(event), 'disabled'))
            conn.commit()
            conn.close()
            db = Database(path)
            try:
                self.assertEqual(db.get('old')['utc'], event['utc'])
                self.assertEqual(db.get('old')['category'], 'roi2')
                self.assertEqual(db.recent(category='roi2')[0]['id'], 'old')
                self.assertEqual(db.connection.execute('SELECT created FROM events').fetchone()[0], 123)
            finally:
                db.close()

    def test_filter_searches_entire_ledger_and_matches_pir_transitions(self):
        db = Database(':memory:')
        try:
            db.add({'id': 'roi', 'kind': 'roi_intrusion', 'track': {'roi': 1}}, now=0)
            for i in range(60):
                db.add({'id': str(i), 'kind': 'pir_clear'}, now=i + 1)
            self.assertNotIn('roi', [event['id'] for event in db.recent()])
            self.assertEqual(db.recent(category='roi1')[0]['id'], 'roi')
            self.assertEqual(len(db.recent(category='pir_idle')), 50)
            with self.assertRaises(ValueError):
                db.recent(category='invalid')
        finally:
            db.close()
