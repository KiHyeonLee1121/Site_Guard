"""Live preview, recorded clips and protected dashboard controls."""

import base64
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
from select import select
from socket import SHUT_RDWR
from socketserver import ThreadingMixIn
import sqlite3
from threading import BoundedSemaphore, Condition, Thread
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from siteguard.storage.event_categories import CATEGORIES

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
EVENT_ID = re.compile(r"/api/events/([0-9a-f-]{36})(/clip)?\Z")
CLIP_NAME = re.compile(r"[A-Za-z0-9_-]+\.avi\Z", re.IGNORECASE)
BYTE_RANGE = re.compile(r"bytes=([0-9]*)-([0-9]*)\Z")
STREAM_BOUNDARY = "siteguard-frame"
MAX_STREAMS = 4


def loopback(host):
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class DashboardState:
    def __init__(self, initial):
        self.data, self.jpeg = initial, None
        self.condition = Condition()
        self.version = 0
        self.poll_until = 0
        self.streams = set()
        self.closed = False

    def update(self, fields, jpeg=None, clear_image=False):
        with self.condition:
            self.data = dict(self.data, **fields)
            if jpeg is not None or (clear_image and self.jpeg is not None):
                self.jpeg = jpeg
                self.version += 1
                self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return self.data, self.jpeg

    def wants_preview(self):
        with self.condition:
            return not self.closed and (bool(self.streams) or monotonic() < self.poll_until)

    def poll_frame(self):
        with self.condition:
            self.poll_until = monotonic() + 3
            return self.jpeg

    def add_stream(self, connection):
        with self.condition:
            if self.closed or len(self.streams) >= MAX_STREAMS:
                return False
            self.streams.add(connection)
            return True

    def remove_stream(self, connection):
        with self.condition:
            self.streams.discard(connection)

    def wait_for_frame(self, version):
        with self.condition:
            self.condition.wait_for(lambda: self.closed or self.version != version, timeout=1)
            return self.closed, self.version, self.jpeg

    def stop_streams(self):
        with self.condition:
            self.closed = True
            connections = tuple(self.streams)
            self.condition.notify_all()
        for connection in connections:
            try:
                connection.shutdown(SHUT_RDWR)
            except OSError:
                pass


def clip_range(value, size):
    if value is None:
        return 0, size - 1
    match = BYTE_RANGE.fullmatch(value) if len(value) <= 80 else None
    if not match:
        return None
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
        return (start, end) if start <= end else None
    if last and int(last) > 0:
        return max(size - int(last), 0), size - 1
    return None


class WebServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler):
        self.slots = BoundedSemaphore(16)
        super().__init__(address, handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        request.settimeout(3)
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class Dashboard:
    def __init__(self, config, token, state, roi, database, policy, inference=None, clips=None):
        local = loopback(config["host"])
        if not local and len(token) < 24:
            raise ValueError("Set SITEGUARD_DASHBOARD_TOKEN (at least 24 characters) for a LAN bind.")
        auth = "Basic " + base64.b64encode(("siteguard:" + token).encode("utf-8")).decode("ascii")
        assets = {path: ((STATIC / filename).read_bytes(), content_type)
                  for path, (filename, content_type) in ASSETS.items()}
        clip_root = Path(clips).resolve() if clips is not None else None

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                # Polling would otherwise produce several messages a second.
                pass

            def send_payload_headers(self, status, content_type, length=None, forbidden=False, headers=None):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                if length is not None:
                    self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
                if forbidden:
                    self.send_header("WWW-Authenticate", 'Basic realm="SiteGuard", charset="UTF-8"')
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()

            def respond(self, status, payload, content_type, **kwargs):
                try:
                    self.send_payload_headers(status, content_type, len(payload), **kwargs)
                    if self.command != "HEAD":
                        self.wfile.write(payload)
                except OSError:
                    pass

            def json(self, status, payload, **kwargs):
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.respond(status, encoded, "application/json; charset=utf-8", **kwargs)

            def authorized(self):
                host = self.headers.get("Host", "")
                try:
                    parsed = urlsplit("http://" + host)
                    valid_host = bool(parsed.hostname) and not (parsed.username or parsed.path or parsed.query or parsed.fragment)
                except ValueError:
                    valid_host = False
                if not valid_host or (local and not loopback(parsed.hostname)):
                    self.json(403, {"error": "Host is not allowed"})
                    return False
                credentials = self.headers.get("Authorization", "")
                if token and not hmac.compare_digest(credentials.encode("utf-8"), auth.encode("ascii")):
                    self.json(401, {"error": "Authentication required"}, forbidden=True)
                    return False
                return True

            def stream_frames(self):
                if not state.add_stream(self.connection):
                    self.json(503, {"error": "Live preview is busy"})
                    return
                try:
                    self.send_payload_headers(200, "multipart/x-mixed-replace; boundary=" + STREAM_BOUNDARY,
                                              headers={"Connection": "close"})
                    version = -1
                    while True:
                        closed, current, jpeg = state.wait_for_frame(version)
                        if closed:
                            break
                        if current != version and jpeg:
                            part = "--{}\r\nContent-Type: image/jpeg\r\nContent-Length: {}\r\n\r\n"
                            self.wfile.write(part.format(STREAM_BOUNDARY, len(jpeg)).encode("ascii"))
                            self.wfile.write(jpeg)
                            self.wfile.write(b"\r\n")
                        elif select([self.connection], [], [], 0)[0]:
                            # The client sends no further data on this response.
                            break
                        version = current
                except OSError:
                    pass
                finally:
                    state.remove_stream(self.connection)

            def send_event(self, match):
                try:
                    event = database.get(match.group(1))
                except sqlite3.Error:
                    self.json(503, {"error": "Event database unavailable"})
                    return
                if not event:
                    self.json(404, {"error": "Not found"})
                elif match.group(2):
                    self.send_clip(event.get("clip"))
                else:
                    self.json(200, event)

            def send_clip(self, filename):
                if clip_root is None or not isinstance(filename, str) or not CLIP_NAME.fullmatch(filename):
                    self.json(404, {"error": "Recorded clip unavailable"})
                    return
                try:
                    file_path = (clip_root / filename).resolve(strict=True)
                    file_path.relative_to(clip_root)
                    if not file_path.is_file():
                        raise OSError("Clip is not a regular file")
                    clip = file_path.open("rb")
                except (OSError, RuntimeError, ValueError):
                    self.json(404, {"error": "Recorded clip unavailable"})
                    return
                with clip:
                    try:
                        size = os.fstat(clip.fileno()).st_size
                        if not size:
                            self.json(404, {"error": "Recorded clip unavailable"})
                            return
                        requested = self.headers.get("Range")
                        interval = clip_range(requested, size)
                        headers = {"Accept-Ranges": "bytes", "Content-Disposition": 'inline; filename="' + filename + '"'}
                        if interval is None:
                            headers["Content-Range"] = "bytes */{}".format(size)
                            self.respond(416, b"", "video/x-msvideo", headers=headers)
                            return
                        start, end = interval
                        count = end - start + 1
                        status = 200
                        if requested is not None:
                            status = 206
                            headers["Content-Range"] = "bytes {}-{}/{}".format(start, end, size)
                        self.send_payload_headers(status, "video/x-msvideo", count, headers=headers)
                        if self.command == "HEAD":
                            return
                        clip.seek(start)
                        while count:
                            data = clip.read(min(count, 65536))
                            if not data:
                                return
                            self.wfile.write(data)
                            count -= len(data)
                    except OSError:
                        pass

            def do_HEAD(self):
                if not self.authorized():
                    return
                match = EVENT_ID.fullmatch(urlsplit(self.path).path)
                if match and match.group(2):
                    self.send_event(match)
                else:
                    self.json(404, {"error": "Not found"})

            def do_GET(self):
                if not self.authorized():
                    return
                path = urlsplit(self.path).path
                if path in assets:
                    data, content_type = assets[path]
                    self.respond(200, data, content_type + "; charset=utf-8")
                elif path == "/api/status":
                    self.json(200, state.snapshot()[0])
                elif path == "/api/stream.mjpg":
                    self.stream_frames()
                elif path == "/api/frame.jpg":
                    jpeg = state.poll_frame()
                    if jpeg:
                        self.respond(200, jpeg, "image/jpeg")
                    else:
                        self.json(404, {"error": "No camera or video frame available"})
                elif path == "/api/roi":
                    revision, zones = roi.snapshot()
                    self.json(200, dict(zones, revision=revision))
                elif path == "/api/policy":
                    self.json(200, policy)
                elif path == "/api/events":
                    values = parse_qs(urlsplit(self.path).query).get('category', [])
                    category = values[0] if len(values) == 1 else None
                    if len(values) > 1 or (category is not None and category not in CATEGORIES):
                        self.json(400, {'error': 'Unknown event category'})
                        return
                    try:
                        self.json(200, {"events": database.recent(category=category)})
                    except sqlite3.Error:
                        self.json(503, {"error": "Event database unavailable"})
                else:
                    match = EVENT_ID.fullmatch(path)
                    if match:
                        self.send_event(match)
                    else:
                        self.json(404, {"error": "Not found"})

            def same_origin_editor(self, marker):
                origin = self.headers.get("Origin")
                host = self.headers.get("Host")
                return (not origin or origin in ("http://" + host, "https://" + host)) and self.headers.get(marker) == "1"

            def do_PUT(self):
                if not self.authorized():
                    return
                if self.path == "/api/roi":
                    self.update_roi()
                elif self.path == "/api/inference" and inference is not None:
                    self.update_inference()
                else:
                    self.json(404, {"error": "Not found"})

            def update_roi(self):
                if not self.same_origin_editor("X-SiteGuard-ROI"):
                    self.json(403, {"error": "ROI updates require a same-origin editor request"})
                    return
                if self.headers.get_content_type() != "application/json":
                    self.json(415, {"error": "Expected JSON"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 16384:
                        raise ValueError("Unexpected request length")
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(payload, dict) or type(payload.get("revision")) is not int:
                        raise ValueError("Current ROI revision is required")
                    revision = roi.save(payload, payload["revision"])
                    self.json(200, {"saved": True, "revision": revision})
                except (ValueError, UnicodeError) as error:
                    self.json(400, {"error": str(error)})
                except OSError:
                    self.json(503, {"error": "Could not persist ROI settings"})

            def update_inference(self):
                if not self.same_origin_editor("X-SiteGuard-Control"):
                    self.json(403, {"error": "Inference updates require a same-origin editor request"})
                    return
                if self.headers.get_content_type() != "application/json":
                    self.json(415, {"error": "Expected JSON"})
                    return
                try:
                    lengths = self.headers.get_all("Content-Length", [])
                    if len(lengths) != 1 or "Transfer-Encoding" in self.headers:
                        raise ValueError("Unexpected request length")
                    length = int(lengths[0])
                    if length > 256:
                        self.json(413, {"error": "Inference request is too large"})
                        return
                    if length <= 0:
                        raise ValueError("Unexpected request length")
                    data = self.rfile.read(length)
                    if len(data) != length:
                        raise ValueError("Incomplete inference request")
                    # Preserve duplicate keys so only a single enabled field is accepted.
                    fields = json.loads(data.decode("utf-8"), object_pairs_hook=tuple)
                    if type(fields) is not tuple or len(fields) != 1:
                        raise ValueError("Expected a Boolean enabled field")
                    name, enabled = fields[0]
                    if name != "enabled" or type(enabled) is not bool:
                        raise ValueError("Expected a Boolean enabled field")
                except ValueError:
                    self.json(400, {"error": "Expected JSON with one Boolean enabled field"})
                    return
                except OSError:
                    self.json(408, {"error": "Inference request timed out"})
                    return
                inference.request(enabled)
                self.json(200, {"enabled": enabled})

        self.state = state
        self.http = WebServer((config["host"], config["port"]), Handler)
        self.thread = Thread(target=self.http.serve_forever, daemon=True, name="dashboard")
        self.thread.start()

    def close(self):
        self.state.stop_streams()
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(1)
