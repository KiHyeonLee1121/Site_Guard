import base64
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from siteguard.dashboard.server import Dashboard, DashboardState
from siteguard.storage.database import Database


EVENT = "00000000-0000-4000-8000-000000000001"
CLIP_URL = "/api/events/" + EVENT + "/clip"
CONTROL = {"Content-Type": "application/json", "X-SiteGuard-Control": "1"}


class InferenceRequests:
    def __init__(self):
        self.enabled = True

    def request(self, enabled):
        self.enabled = enabled


class DashboardHTTPTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.state = DashboardState({"source": "camera"})

    def start(self, token="", **options):
        dashboard = Dashboard({"host": "127.0.0.1", "port": 0}, token, self.state,
                              None, self.db, {}, **options)
        self.addCleanup(dashboard.close)
        self.port = dashboard.http.server_port
        return dashboard

    def connect(self):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=2)
        self.addCleanup(connection.close)
        return connection

    def fetch(self, path, method="GET", payload=None, headers=None):
        connection = self.connect()
        connection.request(method, path, payload, headers or {})
        with connection.getresponse() as response:
            return response.status, response.headers, response.read()

    def read_frame(self, response):
        self.assertEqual(response.readline(), b"--siteguard-frame\r\n")
        self.assertEqual(response.readline(), b"Content-Type: image/jpeg\r\n")
        length = int(response.readline().split(b":", 1)[1])
        self.assertEqual(response.readline(), b"\r\n")
        frame = response.read(length)
        self.assertEqual(response.read(2), b"\r\n")
        return frame

    def test_event_category_filter_and_invalid_query(self):
        self.db.add({'id': 'pir', 'kind': 'pir_clear'})
        self.db.add({'id': 'roi', 'kind': 'roi_intrusion', 'track': {'roi': 3}})
        self.start()
        code, _, body = self.fetch('/api/events?category=roi3')
        self.assertEqual(code, 200)
        self.assertEqual([event['id'] for event in json.loads(body)['events']], ['roi'])
        for query in ('unknown', 'roi3&category=pir_idle'):
            self.assertEqual(self.fetch('/api/events?category=' + query)[0], 400)

    def test_stream_delivers_updated_frames_and_closes_with_dashboard(self):
        dashboard = self.start()
        self.state.update({}, jpeg=b"first-frame")
        connection = self.connect()
        connection.request("GET", "/api/stream.mjpg")
        with connection.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"],
                             "multipart/x-mixed-replace; boundary=siteguard-frame")
            self.assertTrue(self.state.wants_preview())
            self.assertEqual(self.read_frame(response), b"first-frame")
            self.state.update({}, jpeg=b"second-frame")
            self.assertEqual(self.read_frame(response), b"second-frame")
            dashboard.close()
            self.assertEqual(response.read(), b"")
        self.assertFalse(self.state.wants_preview())

    def test_stream_admission_keeps_status_and_control_available(self):
        controller = InferenceRequests()
        self.start(inference=controller)
        self.assertFalse(self.state.wants_preview())
        streams = []
        for _ in range(15):
            connection = self.connect()
            connection.request("GET", "/api/stream.mjpg")
            response = connection.getresponse()
            self.addCleanup(response.close)
            if response.status == 503:
                break
            self.assertEqual(response.status, 200)
            streams.append(response)
        else:
            self.fail("Stream admission left too few slots for status and controls")
        self.assertTrue(streams)
        self.assertTrue(self.state.wants_preview())
        self.assertEqual(self.fetch("/api/status")[0], 200)
        self.assertEqual(self.fetch("/api/inference", "PUT", b'{"enabled":false}', CONTROL)[0], 200)
        self.assertFalse(controller.enabled)

    def test_preview_polling_demand_requires_authentication(self):
        self.start(token="preview-token")
        auth = base64.b64encode(b"siteguard:preview-token").decode("ascii")
        self.assertEqual(self.fetch("/api/frame.jpg")[0], 401)
        self.assertEqual(self.fetch("/api/stream.mjpg")[0], 401)
        self.assertFalse(self.state.wants_preview())
        self.assertEqual(self.fetch("/api/frame.jpg", headers={"Authorization": "Basic " + auth})[0], 404)
        self.assertTrue(self.state.wants_preview())

    def test_inference_accepts_only_boolean_control_requests(self):
        controller = InferenceRequests()
        self.start(inference=controller)
        for method, body, headers, expected in (
            ("PUT", b'{"enabled":false}', {"Content-Type": "application/json"}, 403),
            ("PUT", b'{"enabled":false}', dict(CONTROL, Origin="http://foreign.test"), 403),
            ("PUT", b'{"enabled":false}', dict(CONTROL, **{"Content-Type": "text/plain"}), 415),
            ("PUT", b'{"enabled":false,"source":"camera"}', CONTROL, 400),
            ("PUT", b'{"enabled":"false"}', CONTROL, 400),
            ("PUT", b'{"enabled":0}', CONTROL, 400),
            ("PUT", b'{"enabled":false,"enabled":true}', CONTROL, 400),
            ("PUT", b'{"enabled":', CONTROL, 400),
            ("PUT", b" " * 20000, CONTROL, 413),
        ):
            with self.subTest(body=body[:50], headers=headers):
                self.assertEqual(self.fetch("/api/inference", method, body, headers)[0], expected)
                self.assertTrue(controller.enabled)
        origin = "http://127.0.0.1:{}".format(self.port)
        status, _, payload = self.fetch("/api/inference", "PUT", b'{"enabled":false}',
                                        dict(CONTROL, Origin=origin))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload.decode("utf-8")), {"enabled": False})
        self.assertFalse(controller.enabled)
        status, _, payload = self.fetch("/api/inference", "PUT", b'{"enabled":true}', CONTROL)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload.decode("utf-8")), {"enabled": True})
        self.assertTrue(controller.enabled)

    def test_clip_serves_shared_avi_with_byte_ranges(self):
        with TemporaryDirectory() as directory:
            filename = "00000000-0000-4000-8000-000000000002.avi"
            clip = b"RIFFabcdefghAVI xyz"
            Path(directory, filename).write_bytes(clip)
            self.db.add({"id": EVENT, "kind": "warning"})
            self.db.save_clip([EVENT], filename)
            self.start(clips=directory)

            status, headers, body = self.fetch(CLIP_URL)
            self.assertEqual((status, headers["Content-Type"], body), (200, "video/x-msvideo", clip))
            self.assertEqual(headers["Accept-Ranges"], "bytes")
            self.assertEqual(headers["Content-Length"], "19")
            status, headers, body = self.fetch(CLIP_URL, "HEAD")
            self.assertEqual((status, headers["Content-Length"], body), (200, "19", b""))
            for interval, expected_range, piece in (
                ("bytes=4-7", "bytes 4-7/19", b"abcd"),
                ("bytes=16-", "bytes 16-18/19", b"xyz"),
                ("bytes=-3", "bytes 16-18/19", b"xyz"),
            ):
                with self.subTest(interval=interval):
                    status, headers, body = self.fetch(CLIP_URL, headers={"Range": interval})
                    self.assertEqual((status, headers["Content-Range"], body), (206, expected_range, piece))
            status, headers, _ = self.fetch(CLIP_URL, headers={"Range": "bytes=19-"})
            self.assertEqual((status, headers["Content-Range"]), (416, "bytes */19"))

    def test_clip_rejects_missing_and_outside_files(self):
        with TemporaryDirectory() as directory:
            root = Path(directory, "clips")
            root.mkdir()
            outside = Path(directory, "outside.avi")
            outside.write_bytes(b"private")
            self.db.add({"id": EVENT, "kind": "warning"}, clip_pending=True)
            self.start(clips=root)
            self.assertEqual(self.fetch(CLIP_URL)[0], 404)
            for filename in ("../outside.avi", str(outside), "missing.avi"):
                with self.subTest(filename=filename):
                    self.db.save_clip([EVENT], filename)
                    self.assertEqual(self.fetch(CLIP_URL)[0], 404)
            link = root / "link.avi"
            try:
                link.symlink_to(outside)
            except OSError:
                return  # Symlink creation may require developer mode on Windows.
            self.db.save_clip([EVENT], link.name)
            self.assertEqual(self.fetch(CLIP_URL)[0], 404)
