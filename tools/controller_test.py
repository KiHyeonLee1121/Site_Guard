"""PIR/LED/DFPlayer and bounding-box ROI tests for siteguard_controller_test.ino.

The production SG1 serial worker is not used. Live mode reads the existing
dashboard so it never competes for ownership of the Jetson camera.
"""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from siteguard.config import load
from siteguard.engine.roi_manager import ROIManager, validate_zones
from siteguard.hardware.controller_test_protocol import (
    ControllerError, ControllerLink, ROIControllerPolicy, WARNING_COMMANDS, warning_command,
)
from siteguard.schemas import Output


def fetch(url, path):
    with urlopen(url.rstrip("/") + path, timeout=3) as response:
        return json.load(response)


@contextmanager
def controller(port):
    try:
        import serial
    except ImportError:
        raise RuntimeError("Install pyserial: .venv-jetson/bin/python -m pip install pyserial==3.5")
    with serial.Serial(port, 115200, timeout=.1, write_timeout=1, exclusive=True) as transport:
        link = ControllerLink(transport)
        deadline = time.monotonic() + 8
        while True:
            try:
                link.request("HELLO")
                break
            except ControllerError:
                if time.monotonic() >= deadline:
                    raise ControllerError("Upload siteguard_controller_test.ino; test firmware identity was not received")
                time.sleep(.2)
        link.request("CLEAR")
        print("Connected to test controller at " + port)
        try:
            yield link
        finally:
            try:
                link.request("CLEAR")
            except (ControllerError, OSError):
                print("CLEAR was not confirmed; firmware watchdog turns outputs off after 5 seconds.", file=sys.stderr)


def observe(link, seconds, heartbeat=True, show=True):
    deadline = time.monotonic() + seconds
    lines = []
    while time.monotonic() < deadline:
        if heartbeat:
            link.heartbeat()
        line = link.read_line(.05)
        if line:
            lines.append(line)
            if show:
                print("  " + line)
    return lines


def module_test(link, module, track=1):
    link.request("CLEAR")
    if module == "pir":
        print("Move in front of the PIR for 10 seconds. LED and speaker remain OFF.")
        link.request("TEST:PIR")
        lines = observe(link, 10)
        print("PIR values observed:", sorted(set(line[4:] for line in lines if line in ("PIR:0", "PIR:1"))))
        print("Seeing both values confirms a transition, not calibrated range or detection accuracy.")
    elif module == "led":
        for command in ("TEST:LED:ON", "TEST:LED:BLINK", "TEST:LED:OFF"):
            print(command + " (speaker OFF)")
            print(link.request(command))
            observe(link, 3.3 if not command.endswith(":OFF") else .3)
    elif module == "speaker":
        print("Track {} for at most 4 seconds; LED remains OFF.".format(track))
        print(link.request("TEST:SPEAKER:" + str(track)))
        observe(link, 4.3)
        print(link.request("TEST:SPEAKER:STOP"))
    elif module == "watchdog":
        print("LED ON only, no audio; then stop heartbeat for 5.7 seconds.")
        link.request("TEST:WATCHDOG")
        lines = observe(link, 5.7, heartbeat=False)
        status = link.request("GET_STATUS")
        if "ERR:TIMEOUT" not in lines or any(status[key] for key in ("STATE", "LED", "AUDIO_PLAYING", "TEST")):
            raise ControllerError("Watchdog test failed: " + json.dumps(status))
        print("PASS: timeout event observed and controller reports outputs OFF.")
    print("Controller state:", link.request("GET_STATUS"))
    print("ACK/STATUS verify firmware state. Observe the actual LED and sound separately.")
    link.request("CLEAR")


def policy_cases(config):
    zones = json.loads((ROOT / "config/roi.example.json").read_text(encoding="utf-8"))
    policy = config["policy"]
    results = []
    def item(x, y, name="person"):
        return {"id": 1, "class_name": name, "bbox": [x - 20, 10, x + 20, y]}
    # The box crosses both ROI 1 and ROI 2 while its bottom edge is outside them.
    trap = [280, 0, 360, 475.2]
    assert ROIManager.classify(zones, trap, 640, 480) == 2
    results.append("PASS box overlapping ROI 1 and ROI 2 is assigned to ROI 2")
    for name in ("person", "dog"):
        engine = ROIControllerPolicy(zones, policy)
        output, _ = engine.step(0, [item(96, 408, name)], 640, 480)
        assert warning_command(output) == "CLEAR"
        results.append("PASS {} ROI 1 -> CLEAR".format(name))
        now = .1
        while now <= policy["dwell"][name] + .4:
            output, _ = engine.step(now, [item(320, 408, name)], 640, 480)
            now += .1
        assert warning_command(output) == "WARN:{}:1".format(name.upper())
        results.append("PASS {} ROI 2 dwell -> {}".format(name, warning_command(output)))
        critical_until = now + policy["critical_dwell"] + .2
        while now < critical_until:
            output, geometry = engine.step(now, [item(512, 408, name)], 640, 480)
            now += .1
        assert geometry[0]["roi"] == 3 and warning_command(output) == "WARN:{}:2".format(name.upper())
        results.append("PASS {} overlapping ROI 3 -> {}".format(name, warning_command(output)))
        stop = now + policy["roi_down_sec"] + policy["clear_sec"] + .5
        while now < stop:
            output, _ = engine.step(now, [item(96, 408, name)], 640, 480)
            now += .1
        assert warning_command(output) == "CLEAR"
        results.append("PASS {} confirmed exit -> CLEAR".format(name))
    return results


def replay(link, config):
    """Real serial output using fixture bboxes and wall-clock dwell; not model accuracy evaluation."""
    zones = json.loads((ROOT / "config/roi.example.json").read_text(encoding="utf-8"))
    for name in ("person", "dog"):
        engine = ROIControllerPolicy(zones, config["policy"])
        started = time.monotonic()
        stages = [("ROI1", 96, 1.0), ("ROI2", 320, config["policy"]["dwell"][name] + .5),
                  ("ROI3", 512, config["policy"]["critical_dwell"] + .5),
                  ("EXIT", 96, config["policy"]["clear_sec"] + config["policy"]["roi_down_sec"] + .7)]
        previous = "CLEAR"
        link.request("CLEAR")
        for label, x, seconds in stages:
            print("{} {} (fixture bboxes, real elapsed time)".format(name, label))
            until = time.monotonic() + seconds
            while time.monotonic() < until:
                obj = {"id": 1, "class_name": name, "bbox": [x - 20, 10, x + 20, 408]}
                output, geometry = engine.step(time.monotonic() - started, [obj], 640, 480)
                command = warning_command(output)
                if command != previous:
                    print(geometry, "->", command)
                    print(link.request(command))
                    previous = command
                observe(link, .1, show=False)
        link.request("CLEAR")


def live(args, config, link=None):
    """Check box overlap and forward the live engine's time/ROI policy output."""
    previous, revision, sound_revision = None, None, None
    started = time.monotonic()
    if link and not (ROOT / config["roi_file"]).is_file():
        raise ValueError("Save calibrated ROI polygons in the dashboard before --send")
    while not args.seconds or time.monotonic() - started < args.seconds:
        try:
            state = fetch(args.dashboard_url, "/api/status")
            roi = fetch(args.dashboard_url, "/api/roi")
            zones = validate_zones(roi)
            if state.get("hardware", {}).get("connection") != "mock":
                raise ValueError("The production serial worker must be disabled during this separate test")
            if state.get("backend") == "mock":
                raise ValueError("Live mode requires a real detector, not mock input")
            if state.get("roi_revision") != roi.get("revision"):
                if link:
                    link.request("CLEAR")
                previous = None
                time.sleep(.15)
                continue
            if revision != roi.get("revision"):
                if link:
                    link.request("CLEAR")
                revision, previous, sound_revision = roi.get("revision"), None, None
            inference = state.get("inference", {})
            active = bool(state.get("running") and state.get("has_image") and inference.get("enabled")
                          and inference.get("active") and state.get("input_status") in ("capturing", "processing"))
            details = []
            if active:
                width, height = state["width"], state["height"]
                if not width or not height:
                    raise ValueError("Missing live image dimensions")
                for obj in state.get("objects", []):
                    if obj.get("visible"):
                        details.append({"id": obj["id"], "class": obj["class_name"],
                                        "bbox": obj["bbox"],
                                        "raw_roi": ROIManager.classify(zones, obj["bbox"], width, height),
                                        "confirmed_roi": obj.get("roi"), "dwell": obj.get("dwell")})
                data = state["output"]
                output = Output(data["level"], data["brightness"], data["sound"], tuple(data["sound_revision"]))
                command = warning_command(output)
                next_revision = output.sound_revision
            else:
                command, next_revision = "CLEAR", None
            if command != previous:
                print(json.dumps({"objects": details, "command": command, "send": bool(link)}, ensure_ascii=False))
                if link:
                    print(link.request(command))
                previous, sound_revision = command, next_revision
            elif command != "CLEAR" and next_revision != sound_revision:
                if link:
                    status = link.request("GET_STATUS")
                    if not status["AUDIO_PLAYING"]:
                        print(link.request("REWARN"))
                        sound_revision = next_revision
                else:
                    print("REWARN (dry-run)")
                    sound_revision = next_revision
            if link:
                observe(link, .2, show=False)
            else:
                time.sleep(.2)
        except (OSError, ValueError, KeyError) as error:
            if link:
                link.request("CLEAR")
            raise ControllerError("Live input stopped; outputs cleared: " + str(error))


def menu(link, config):
    while True:
        print("\n1 PIR / 2 LED / 3 Speaker / 4 bbox-ROI replay / 5 Watchdog / 6 Status / q Quit")
        # No heartbeat while waiting for user input: outputs expire, rather than staying on at a prompt.
        choice = input("> ").strip().lower()
        if choice == "q":
            return
        try:
            if choice == "1":
                module_test(link, "pir")
            elif choice == "2":
                module_test(link, "led")
            elif choice == "3":
                track = int(input("Track 1=person-low, 2=person-high, 3=dog-low, 4=dog-high: "))
                if track not in range(1, 5):
                    raise ValueError("Choose track 1–4")
                module_test(link, "speaker", track)
            elif choice == "4":
                replay(link, config)
            elif choice == "5":
                module_test(link, "watchdog")
            elif choice == "6":
                print(link.request("GET_STATUS"))
        except (ControllerError, ValueError) as error:
            print("TEST FAILED:", error)
            link.request("CLEAR")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("ports", "policy", "modules", "pir", "led", "speaker", "watchdog", "replay", "live"))
    parser.add_argument("--port", help="Arduino /dev/serial/by-id/... port; never the Jetson's /dev/ttyGS0")
    parser.add_argument("--config", default=str(ROOT / "config/edge-server.yaml"))
    parser.add_argument("--track", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--dashboard-url", default="http://127.0.0.1:8080")
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--send", action="store_true", help="Live mode only: send real output commands; default is dry-run")
    args = parser.parse_args()
    if args.seconds < 0:
        parser.error("--seconds must be nonnegative (0 means run until Ctrl+C)")
    if args.mode == "ports":
        from serial.tools import list_ports
        for port in list_ports.comports():
            print("{} | {} | {}".format(port.device, port.description, port.hwid))
        return
    config = load(args.config)
    if args.mode == "policy":
        for result in policy_cases(config):
            print(result)
        return
    if args.mode == "live" and not args.send:
        live(args, config)
        return
    if not args.port or args.port == "/dev/ttyGS0":
        parser.error("Specify the Arduino --port; /dev/ttyGS0 is the Jetson-PC console")
    with controller(args.port) as link:
        if args.mode == "modules":
            menu(link, config)
        elif args.mode == "replay":
            replay(link, config)
        elif args.mode == "live":
            live(args, config, link)
        else:
            module_test(link, args.mode, args.track)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nTest stopped; CLEAR requested when a controller session was open.")
    except (ControllerError, OSError, ValueError, RuntimeError) as error:
        print("ERROR: " + str(error), file=sys.stderr)
        sys.exit(1)
