"""Production serial worker for the SiteGuard Nano 33 BLE controller."""

from time import monotonic

from .arduino_serial import SerialActuator
from .controller_test_protocol import ControllerError, ControllerLink, IDENTITY_V2, warning_command


WARNING_STATE = {"WARN:PERSON:1": 1, "WARN:PERSON:2": 2, "WARN:DOG:1": 3, "WARN:DOG:2": 4}
TRACK_SOUND = {1: "voice_warning", 2: "voice_critical", 3: "tone_warning", 4: "tone_critical"}


def apply_warning(link, output, play):
    """Translate a policy transition into one acknowledged controller command."""
    warning = warning_command(output)
    if warning == "CLEAR":
        link.request("CLEAR")
        return link.request("GET_STATUS")

    current = link.request("GET_STATUS")
    target = WARNING_STATE[warning]
    if current["STATE"] != target or current["TEST"]:
        # The firmware applies the corresponding LED mode and track together.
        link.request(warning)
    elif play and current["AUDIO_READY"] and not (current["AUDIO_PLAYING"] or current.get("AUDIO_PENDING")):
        try:
            link.request("REWARN")
        except ControllerError as error:
            # The DFPlayer can change state after the status response.
            if str(error) not in ("ERR:AUDIO_BUSY", "ERR:AUDIO_NOT_READY"):
                raise
    else:
        return current

    updated = link.request("GET_STATUS")
    if updated["STATE"] != target:
        raise ControllerError("Arduino warning state changed before confirmation")
    return updated


class ControllerActuator(SerialActuator):
    def _make_link(self, transport):
        return ControllerLink(transport, self.config["timeout"], allow_warning_without_audio=True)

    def _start_link(self, link):
        if link.request("HELLO") != IDENTITY_V2:
            raise ControllerError("SiteGuard controller v2 firmware required")
        self._clear_link(link)

    def _update_controller(self, status):
        self.status = {
            "connection": "online",
            "controller": "controller-v2",
            "brightness": 100 if status["LED"] else 0,
            "led_mode": "blink" if status["STATE"] in (2, 4) else "solid" if status["LED"] else "off",
            "sound": TRACK_SOUND.get(status.get("TRACK"), "playing") if status["AUDIO_PLAYING"] else "off",
            "audio_ready": bool(status["AUDIO_READY"]),
            "audio_playing": bool(status["AUDIO_PLAYING"]),
            "audio_pending": bool(status.get("AUDIO_PENDING")),
            "audio_fault": bool(status.get("AUDIO_FAULT")),
            "pir": bool(status["PIR"]),
        }

    def _clear_link(self, link):
        link.request("CLEAR")
        self._refresh_link(link, None)

    def _refresh_link(self, link, desired):
        # The status request keeps the firmware link alive and does not replay a warning.
        self._update_controller(link.request("GET_STATUS"))

    def _send_output(self, link, pending):
        command_id, output, play = pending
        started = monotonic()
        try:
            self._update_controller(apply_warning(link, output, play))
        except (OSError, self.serial.SerialException) as error:
            self._result(command_id, {"ok": False, "error": str(error)}, (monotonic() - started) * 1000)
            raise
        self._result(command_id, dict(self.status, ok=True), (monotonic() - started) * 1000)
