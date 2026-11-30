from collections import deque
import copy
import unittest

from siteguard.config import load
from siteguard.engine.roi_manager import ROIManager
from siteguard.hardware.controller_actuator import apply_warning
from siteguard.hardware.controller_test_protocol import (
    ControllerError, ControllerLink, IDENTITY, ROIControllerPolicy, warning_command,
)
from siteguard.schemas import OFF, Output


ZONES = {"zones": [
    {"level": 1, "name": "Observe", "points": [[0, .1], [1, .1], [1, .98], [0, .98]]},
    {"level": 2, "name": "Caution", "points": [[.3, .2], [.9, .2], [.9, .9], [.3, .9]]},
    {"level": 3, "name": "Core", "points": [[.6, .3], [.8, .3], [.8, .8], [.6, .8]]},
]}


class FakeTransport:
    timeout = .01
    in_waiting = 0

    def __init__(self, responses):
        self.responses = responses
        self.pending = deque()
        self.writes = []

    def write(self, packet):
        self.writes.append(packet)
        self.pending.extend(self.responses)
        return len(packet)

    def read_until(self, delimiter, limit):
        return self.pending.popleft() if self.pending else b""


class ScriptedTransport(FakeTransport):
    def __init__(self, requests):
        super().__init__([])
        self.requests = deque(requests)

    def write(self, packet):
        expected, replies = self.requests.popleft()
        if packet != expected:
            raise AssertionError("Expected {!r}, got {!r}".format(expected, packet))
        self.responses = replies
        return super().write(packet)


class ControllerProtocolTests(unittest.TestCase):
    def test_all_policy_sound_types_map_to_actual_controller_commands(self):
        self.assertEqual(warning_command(OFF), "CLEAR")
        for name, sound in (("PERSON", "voice"), ("DOG", "tone")):
            for level, suffix in ((1, "warning"), (2, "critical")):
                self.assertEqual(warning_command(Output(level, 65, sound + "_" + suffix, (1, 1))),
                                 "WARN:{}:{}".format(name, level))

    def test_async_pir_audio_and_unrelated_ack_do_not_finish_warning_request(self):
        transport = FakeTransport([b"PIR:1\r\n", b"AUDIO:START:1\r\n", b"ACK:DOG:2\n", b"ACK:PERSON:1\r\n"])
        link = ControllerLink(transport)
        self.assertEqual(link.request("WARN:PERSON:1"), "ACK:PERSON:1")
        self.assertEqual(transport.writes, [b"WARN:PERSON:1\n"])
        self.assertEqual(link.pir, 1)
        self.assertTrue(link.audio_playing)

    def test_audio_error_is_not_misreported_as_successful_playback(self):
        link = ControllerLink(FakeTransport([b"ERR:AUDIO_NOT_READY\n", b"ACK:PERSON:1\n"]))
        with self.assertRaisesRegex(ControllerError, "AUDIO_NOT_READY"):
            link.request("WARN:PERSON:1")

    def test_status_reports_firmware_state_not_measured_sound(self):
        link = ControllerLink(FakeTransport([b"STATUS:STATE=0;PIR=1;LED=0;AUDIO_READY=0;AUDIO_PLAYING=0;TEST=0\n"]))
        self.assertEqual(link.request("GET_STATUS")["PIR"], 1)
        self.assertFalse(link.audio_ready)

    def test_v2_status_accepts_audio_confirmation_and_track_fields(self):
        packet = (b"STATUS:STATE=3;PIR=1;LED=1;AUDIO_READY=1;AUDIO_PLAYING=0;TEST=0;"
                  b"AUDIO_PENDING=1;AUDIO_FAULT=0;TRACK=3;FILES=4;LINK=1\n")
        status = ControllerLink(FakeTransport([packet])).request("GET_STATUS")
        self.assertEqual((status["PIR"], status["LED"], status["AUDIO_PENDING"], status["TRACK"]), (1, 1, 1, 3))

    def test_v2_identity_can_be_read_with_pir_traffic(self):
        transport = FakeTransport([b"PIR:1\n", b"SITEGUARD_CONTROLLER_TEST:2\n"])
        self.assertEqual(ControllerLink(transport).request("HELLO"), "SITEGUARD_CONTROLLER_TEST:2")

    def test_audio_unavailable_still_applies_new_warning_led(self):
        transport = ScriptedTransport([
            (b"GET_STATUS\n", [b"STATUS:STATE=0;PIR=0;LED=0;AUDIO_READY=0;AUDIO_PLAYING=0;TEST=0\n"]),
            (b"WARN:PERSON:1\n", [b"ERR:AUDIO_NOT_READY\n", b"ACK:PERSON:1\n"]),
            (b"GET_STATUS\n", [b"STATUS:STATE=1;PIR=0;LED=1;AUDIO_READY=0;AUDIO_PLAYING=0;TEST=0\n"]),
        ])
        link = ControllerLink(transport, allow_warning_without_audio=True)
        status = apply_warning(link, Output(1, 65, "voice_warning", (1, 1)), play=True)
        self.assertEqual((status["LED"], status["AUDIO_PLAYING"]), (1, 0))
        self.assertFalse(transport.requests)

    def test_same_warning_does_not_restart_pending_playback(self):
        packet = (b"STATUS:STATE=4;PIR=1;LED=1;AUDIO_READY=1;AUDIO_PLAYING=0;TEST=0;"
                  b"AUDIO_PENDING=1;AUDIO_FAULT=0;TRACK=4;FILES=4;LINK=1\n")
        transport = ScriptedTransport([(b"GET_STATUS\n", [packet])])
        status = apply_warning(ControllerLink(transport), Output(2, 100, "tone_critical", (1, 2)), play=True)
        self.assertEqual(status["AUDIO_PENDING"], 1)
        self.assertEqual(transport.writes, [b"GET_STATUS\n"])

    def test_no_matching_ack_times_out_without_replaying_audio_command(self):
        now = [0.0]
        def clock():
            now[0] += .01
            return now[0]
        transport = FakeTransport([b"PIR:0\n", b"PONG\n"])
        with self.assertRaisesRegex(ControllerError, "No matching"):
            ControllerLink(transport, timeout=.2, clock=clock).request("TEST:SPEAKER:1")
        self.assertEqual(len(transport.writes), 1)

    def test_bad_or_truncated_frames_are_rejected(self):
        with self.assertRaisesRegex(ControllerError, "Truncated"):
            ControllerLink(FakeTransport([b"ACK:CLEAR"])).request("CLEAR")

    def test_test_firmware_identity_is_checked(self):
        link = ControllerLink(FakeTransport([(IDENTITY + "\n").encode("ascii")]))
        self.assertEqual(link.request("HELLO"), IDENTITY)


class BoxOverlapPolicyTests(unittest.TestCase):
    def item(self, name="person", box=(40, 10, 80, 80)):
        return {"id": 1, "class_name": name, "bbox": box}

    def test_body_overlap_counts_when_bottom_of_box_is_outside(self):
        box = (40, 0, 80, 99)
        self.assertEqual(ROIManager.classify(ZONES, box, 100, 100), 3)

    def test_highest_overlapping_roi_and_boundary_are_used(self):
        self.assertEqual(ROIManager.classify(ZONES, (60, 10, 80, 70), 100, 100), 3)
        self.assertEqual(ROIManager.classify(ZONES, (50, 10, 70, 80), 100, 100), 3)

    def test_direct_core_requires_one_second_then_raises_person_and_dog_commands(self):
        for name in ("person", "dog"):
            engine = ROIControllerPolicy(ZONES, load()["policy"])
            obj = self.item(name, (60, 10, 80, 70))
            first, _ = engine.step(0, [obj], 100, 100)
            second, _ = engine.step(.5, [obj], 100, 100)
            third, _ = engine.step(1.0, [obj], 100, 100)
            self.assertEqual(warning_command(first), "CLEAR")
            self.assertEqual(warning_command(second), "CLEAR")
            self.assertEqual(warning_command(third), "WARN:{}:2".format(name.upper()))

    def test_duplicate_track_cannot_satisfy_two_consecutive_frame_rule(self):
        engine = ROIControllerPolicy(ZONES, load()["policy"])
        obj = self.item(box=(60, 10, 80, 70))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            engine.step(0, [obj, obj], 100, 100)

    def test_short_dropout_retains_warning_but_missing_track_expires(self):
        engine = ROIControllerPolicy(ZONES, load()["policy"])
        obj = self.item(box=(60, 10, 80, 70))
        engine.step(0, [obj], 100, 100)
        engine.step(.5, [obj], 100, 100)
        engine.step(1.0, [obj], 100, 100)
        held, _ = engine.step(1.4, [], 100, 100)
        expired, _ = engine.step(3.1, [], 100, 100)
        self.assertEqual(warning_command(held), "WARN:PERSON:2")
        self.assertEqual(warning_command(expired), "CLEAR")


if __name__ == "__main__":
    unittest.main()
