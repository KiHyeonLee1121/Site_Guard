from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest

from siteguard.config import EXAMPLE_ROI, load
from siteguard.dashboard.server import DashboardState
from siteguard.engine.controller import ActionController
from siteguard.engine.roi_manager import ROIManager
from siteguard.hardware.mock_hardware import MockActuator
from siteguard.pipeline import Pipeline
from siteguard.runtime import Engine
from siteguard.schemas import Frame
from siteguard.storage.database import Database
from siteguard.storage.event_logger import EventLogger
from siteguard.vision.detector_mock import MockDetector
from siteguard.vision.sources import fixture
from siteguard.vision.tracker import Tracker


class InferenceControlTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        config = load()
        self.database = Database(str(directory / "events.sqlite3"))
        self.addCleanup(self.database.close)
        actuator = MockActuator()
        self.pipeline = Pipeline(MockDetector(0.45), Tracker(config["tracker"]),
                                 ROIManager(directory / "roi.json", EXAMPLE_ROI),
                                 config["policy"], ActionController(actuator))
        self.engine = Engine(config, None, Event(), SimpleNamespace(), self.pipeline, actuator,
                             EventLogger(self.database, "mock", False), DashboardState({}),
                             SimpleNamespace(status="disabled"), None)

    def step(self, timestamp):
        self.engine.step(Frame(None, 640, 480, timestamp, None, [fixture("person", 0.78)]))

    def test_off_clears_warning_stops_detection_and_preserves_events(self):
        self.step(0)
        self.step(0.5)
        self.step(1.0)
        self.assertEqual(self.pipeline.controller.current.level, 2)
        self.engine.control.request(False)
        self.step(1.1)
        self.assertEqual(self.pipeline.controller.current.level, 0)
        self.assertEqual(self.pipeline.states, {})
        self.assertEqual(self.engine.metrics.frames, 3)
        self.assertTrue(any(event["kind"] == "critical" for event in self.database.recent()))
        self.engine.control.request(True)
        self.step(1.2)
        self.assertEqual(self.pipeline.controller.current.level, 0)
        self.step(1.7)
        self.step(2.2)
        self.assertEqual(self.pipeline.controller.current.level, 2)

    def test_off_then_on_between_frames_still_discards_previous_tracks(self):
        self.step(0)
        self.step(0.5)
        self.step(1.0)
        first_track = next(iter(self.pipeline.states))
        self.engine.control.request(False)
        self.engine.control.request(True)
        self.step(1.1)
        self.assertNotIn(first_track, self.pipeline.states)
        self.assertEqual(self.pipeline.controller.current.level, 0)

    def test_inference_result_cannot_start_warning_after_off(self):
        self.step(0)
        self.step(0.5)
        detector = self.pipeline.detector

        def finish_in_flight(frame):
            self.engine.control.request(False)
            return detector.detect(frame)

        self.pipeline.detector = SimpleNamespace(detect=finish_in_flight)
        self.step(1.0)
        self.assertEqual(self.pipeline.controller.current.level, 0)
        self.assertFalse(any(event["kind"] == "critical" for event in self.database.recent()))

    def test_live_controller_requires_saved_nonempty_roi_for_physical_warning(self):
        self.engine.config["serial"].update(enabled=True, protocol="controller-v2")
        self.step(0)
        self.step(0.5)
        self.step(1.0)
        self.assertEqual(self.pipeline.controller.current.level, 0)
        self.assertFalse(self.engine.actuator.commands)
        roi = self.pipeline.roi
        roi.save(roi.snapshot()[1])
        self.step(1.1)
        self.step(1.6)
        self.step(2.1)
        self.assertEqual(self.pipeline.controller.current.level, 2)
        roi.save({"zones": []})
        self.step(2.2)
        self.assertEqual(self.pipeline.controller.current.level, 0)
