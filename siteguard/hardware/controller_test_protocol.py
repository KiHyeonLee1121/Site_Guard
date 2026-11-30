"""Serial protocol and diagnostic policy for the WARN/CLEAR/PIR controller."""

from collections import deque
import math
from time import monotonic

from siteguard.engine.multi_object import aggregate
from siteguard.engine.roi_manager import ROIManager, validate_zones
from siteguard.engine.state_machine import TrackState

IDENTITY = "SITEGUARD_CONTROLLER_TEST:1"
IDENTITY_V2 = "SITEGUARD_CONTROLLER_TEST:2"
WARNING_COMMANDS = {"voice_warning": "WARN:PERSON:1", "voice_critical": "WARN:PERSON:2",
                    "tone_warning": "WARN:DOG:1", "tone_critical": "WARN:DOG:2"}
STATUS_BITS = {"PIR", "LED", "AUDIO_READY", "AUDIO_PLAYING", "TEST"}
OPTIONAL_BITS = {"AUDIO_PENDING", "AUDIO_FAULT", "LINK"}
MAX_RESPONSE = 256


class ControllerError(IOError):
    pass


def warning_command(output):
    if output.level == 0:
        return "CLEAR"
    if output.level not in (1, 2) or output.sound not in WARNING_COMMANDS:
        raise ValueError("Unsupported controller output")
    command = WARNING_COMMANDS[output.sound]
    if int(command[-1]) != output.level:
        raise ValueError("Warning sound and severity disagree")
    return command


class ControllerLink:
    """One outstanding request; unsolicited PIR/audio messages are never mistaken for ACKs."""
    def __init__(self, transport, timeout=1.0, clock=monotonic, allow_warning_without_audio=False):
        self.transport, self.timeout, self.clock = transport, timeout, clock
        self.events = deque(maxlen=256)
        self.partial = bytearray()
        self.allow_warning_without_audio = allow_warning_without_audio
        self.pir = None
        self.audio_playing = None
        self.audio_ready = None
        self.last_ping = clock()

    def read_line(self, timeout=0.05):
        self.transport.timeout = max(.001, timeout)
        data = self.transport.read_until(b"\n", MAX_RESPONSE - len(self.partial))
        if not data:
            return ""
        self.partial.extend(data)
        if len(self.partial) >= MAX_RESPONSE:
            self.partial.clear()
            raise ControllerError("Oversized controller response")
        if not data.endswith(b"\n"):
            return ""
        try:
            line = self.partial.decode("ascii").strip()
        except UnicodeDecodeError:
            raise ControllerError("Non-ASCII controller response")
        finally:
            self.partial.clear()
        if line.startswith("PIR:") and line[4:] in ("0", "1"):
            self.pir = int(line[4:])
        elif line.startswith("AUDIO:START:"):
            self.audio_playing = True
        elif line in ("AUDIO:CYCLE_FINISHED", "TEST:FINISHED", "ERR:TIMEOUT"):
            self.audio_playing = False
        elif line == "AUDIO:READY":
            self.audio_ready = True
        self.events.append(line)
        return line

    def request(self, command):
        if command == "HELLO":
            expected = IDENTITY
        elif command == "PING":
            expected = "PONG"
        elif command == "GET_STATUS":
            expected = "STATUS:"
        elif command in WARNING_COMMANDS.values():
            expected = "ACK:" + command[5:]
        elif command in ("CLEAR", "REWARN", "AUDIO:REINIT", "TEST:PIR", "TEST:WATCHDOG", "TEST:LED:ON", "TEST:LED:OFF", "TEST:LED:BLINK",
                         "TEST:SPEAKER:STOP") or command in ["TEST:SPEAKER:" + str(n) for n in range(1, 5)]:
            expected = "ACK:" + command
        else:
            raise ValueError("Unsupported test command")
        # Discard queued ACKs before writing a new request (this firmware has no request IDs).
        deadline = self.clock() + .25
        while getattr(self.transport, "in_waiting", 0) and self.clock() < deadline:
            self.read_line(.01)
        packet = (command + "\n").encode("ascii")
        if self.transport.write(packet) != len(packet):
            raise ControllerError("Short serial write")
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            line = self.read_line(min(.1, max(.001, deadline - self.clock())))
            if (line == expected or (command == "HELLO" and line == IDENTITY_V2)
                    or (command == "GET_STATUS" and line.startswith(expected))):
                if command == "CLEAR":
                    self.audio_playing = False
                self.last_ping = self.clock()
                return self.parse_status(line) if command == "GET_STATUS" else line
            if line == "ERR:TIMEOUT" or line.startswith("ERR:AUDIO:"):
                continue
            if (self.allow_warning_without_audio and line == "ERR:AUDIO_NOT_READY"
                    and command in WARNING_COMMANDS.values()):
                continue
            if line.startswith("ERR:"):
                raise ControllerError(line)
        if self.partial:
            self.partial.clear()
            raise ControllerError("Truncated controller response to " + command)
        raise ControllerError("No matching response to " + command)

    def parse_status(self, line):
        try:
            fields = line[len("STATUS:"):].split(";")
            status = {key: int(value) for key, value in (part.split("=", 1) for part in fields)}
            required = STATUS_BITS | {"STATE"}
            allowed = required | OPTIONAL_BITS | {"TRACK", "FILES"}
            if len(fields) != len(status) or not required <= set(status) <= allowed:
                raise ValueError()
            if (status["STATE"] not in range(5) or status.get("TRACK", 0) not in range(5)
                    or not 0 <= status.get("FILES", 0) <= 65535
                    or any(status[key] not in (0, 1) for key in set(status) & (STATUS_BITS | OPTIONAL_BITS))):
                raise ValueError()
        except (ValueError, KeyError):
            raise ControllerError("Malformed controller status")
        self.pir, self.audio_ready, self.audio_playing = status["PIR"], bool(status["AUDIO_READY"]), bool(status["AUDIO_PLAYING"])
        return status

    def heartbeat(self):
        if self.clock() - self.last_ping >= .75:
            self.request("PING")


class ROIControllerPolicy:
    """Fixture/replay policy using the same box overlap and warning state machine."""
    def __init__(self, zones, policy):
        self.zones = validate_zones(zones)
        self.policy = policy
        self.states = {}

    def step(self, now, objects, width, height):
        if width <= 0 or height <= 0:
            raise ValueError("Positive image dimensions required")
        seen, geometry = set(), []
        for obj in objects:
            track_id, name, box = obj["id"], obj["class_name"], obj["bbox"]
            if name not in ("person", "dog"):
                continue
            if (len(box) != 4 or any(not math.isfinite(x) for x in box)
                    or not 0 <= box[0] < box[2] <= width or not 0 <= box[1] < box[3] <= height):
                raise ValueError("Invalid bbox")
            if not obj.get("visible", True):
                continue
            if track_id in seen:
                raise ValueError("Duplicate track ID in one frame")
            seen.add(track_id)
            if track_id not in self.states or self.states[track_id][0].class_name != name:
                self.states[track_id] = (TrackState(track_id, name, self.policy), now)
            state = self.states[track_id][0]
            raw_roi = ROIManager.classify(self.zones, box, width, height)
            state.update(now, raw_roi)
            self.states[track_id] = (state, now)
            geometry.append({"id": track_id, "bbox": box, "roi": raw_roi})
        for track_id, (state, last_seen) in list(self.states.items()):
            if track_id not in seen:
                if now - last_seen > 2.0:
                    del self.states[track_id]
                else:
                    state.update(now, None)
        output = aggregate([state.status() for state, _ in self.states.values()], self.policy)
        return output, geometry
