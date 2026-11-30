/*
 * SiteGuard controller v2.0 -- Arduino Nano 33 BLE + Jetson Nano
 *
 * Jetson: USB Serial, 115200 baud, ASCII commands terminated by LF (CRLF OK).
 * PIR: D2. MOSFET/LED signal: D3. DFPlayer: Serial1, 9600 baud, D0 RX/D1 TX.
 * SD card: /MP3/0001.mp3 .. /MP3/0004.mp3. Volume: 30/30.
 * No external library is required. DFPlayer packets are handled asynchronously;
 * neither a missing ACK nor a disconnected USB reader blocks the control loop.
 * Target: Arduino Mbed OS Nano Boards, Nano 33 BLE (tested core: 4.6.0).
 *
 * Commands:
 *   HELLO, GET_STATUS, PING, CLEAR, REWARN, AUDIO:REINIT
 *   WARN:PERSON:1, WARN:PERSON:2, WARN:DOG:1, WARN:DOG:2
 *   TEST:PIR, TEST:LED:ON, TEST:LED:BLINK, TEST:LED:OFF
 *   TEST:SPEAKER:1 .. TEST:SPEAKER:4, TEST:SPEAKER:STOP, TEST:WATCHDOG
 *
 * WARN ACKs retain the original format: ACK:PERSON:1, ACK:DOG:2, etc.
 * ACK means accepted, not physical output verified. AUDIO:REQUESTED is queued;
 * AUDIO:START is emitted only after a DFPlayer playing-state response.
 * AUDIO_PLAYING is UART-confirmed, not an acoustic/speaker continuity test.
 * Audio is limited to 22 s from sending the play packet; LED warning persists.
 * Send PING every 1 s. After 5 s without a valid command all outputs are cleared.
 * The Jetson owns warning priority (including downgrade/person-dog changes).
 * Repeated identical WARN never restarts a successful/completed audio cycle.
 * After an audio failure, REWARN or the same WARN retries once audio is ready.
 * Automatic audio recovery never resumes a warning without a new host request.
 * Diagnostics replace the current warning; they do not restore it afterwards.
 * LED tests end after 3 s; speaker tests after 4 s, regardless of PING traffic.
 * TEST:WATCHDOG has no speaker output; stop host PING to test its 5 s timeout.
 * Open only one host program/Serial Monitor at a time. Do not use 1200 baud
 * (the board bootloader uses it for reset). All timer arithmetic is wrap-safe.
 *
 * Protocol reference (packet format/commands, not copied library code):
 * https://github.com/DFRobot/DFRobotDFPlayerMini
 */

#include <Arduino.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#if !defined(SITEGUARD_HOST_TEST)
#if !defined(ARDUINO_ARDUINO_NANO33BLE)
#error "Select Arduino Nano 33 BLE (Arduino Mbed OS Nano Boards)."
#endif
#include <USB/PluggableUSBSerial.h>
#include <platform/FileHandle.h>
#endif

const uint8_t PIR_PIN = 2;
const uint8_t LED_PIN = 3;
const uint8_t AUDIO_VOLUME = 30;
const uint32_t PIR_INTERVAL = 1000;
const uint32_t PIR_DEBOUNCE = 50;
const uint32_t BLINK_INTERVAL = 250;
const uint32_t COMM_TIMEOUT = 5000;
const uint32_t RX_TIMEOUT = 1000;
const uint32_t AUDIO_DURATION = 22000;
const uint32_t DF_GAP = 150;
const uint32_t DF_RESPONSE_TIMEOUT = 1200;
const uint32_t DF_RETRY_INTERVAL = 5000;
const uint32_t DF_POLL_INTERVAL = 1000;

enum WarningState : uint8_t {
  IDLE = 0, PERSON_LOW = 1, PERSON_HIGH = 2, DOG_LOW = 3, DOG_HIGH = 4
};
enum AudioPhase : uint8_t {
  A_BOOT, A_RESET, A_RESET_WAIT, A_INIT_STOP, A_INIT_LOOP_OFF,
  A_DEVICE, A_VOLUME, A_COUNT_SEND, A_COUNT_WAIT, A_IDLE, A_RETRY,
  A_PLAY_STOP, A_PLAY_LOOP_OFF, A_PLAY_TRACK, A_PLAY_LOOP_ON,
  A_VERIFY_SEND, A_VERIFY_WAIT, A_STOP, A_STOP_LOOP_OFF
};

WarningState state = IDLE;
bool ledOn = false;
uint32_t lastBlink = 0;
uint8_t diagnosticLed = 0; // 0=none, 1=on, 2=blink
bool diagnosticActive = false;
bool watchdogTest = false;
uint32_t diagnosticSince = 0;
uint32_t diagnosticDuration = 0;

bool audioReady = false;
bool audioPlaying = false; // latest confirmed state for the requested track
bool audioPending = false;
bool audioFault = false;
uint8_t requestedTrack = 0;
uint16_t audioFileCount = 0;
uint32_t audioStart = 0;
bool audioClockRunning = false;
AudioPhase audioPhase = A_BOOT;
uint32_t phaseSince = 0;
uint32_t lastAudioPoll = 0;
uint8_t stoppedReplies = 0;
uint8_t waitingQuery = 0;
uint32_t querySince = 0;
uint32_t audioErrors = 0;
uint32_t dfBadFrames = 0;

uint8_t dfRx[10];
uint8_t dfRxIndex = 0;
uint32_t dfRxSince = 0;
uint8_t dfTx[10];
uint8_t dfTxOffset = 10;
uint32_t lastDfSend = 0;
bool dfHasSent = false;

char rxBuffer[64];
size_t rxIndex = 0;
bool rxOverflow = false;
bool rxInvalid = false;
uint32_t rxSince = 0;
uint32_t lastJetson = 0;
bool timeoutReported = false;
bool usbWasConnected = false;
uint32_t rxErrors = 0;

int pirCandidate = LOW;
int stablePir = LOW;
int lastPir = -1;
uint32_t pirSince = 0;
uint32_t lastPirSend = 0;

// Fixed-size USB output queue. A host which stops reading cannot stall timers.
const uint8_t TX_SLOTS = 12;
const size_t TX_LINE_SIZE = 256;
char txLines[TX_SLOTS][TX_LINE_SIZE];
uint16_t txLengths[TX_SLOTS];
uint8_t txHead = 0;
uint8_t txCount = 0;
uint16_t txOffset = 0;
uint32_t txDropped = 0;

bool elapsed(uint32_t since, uint32_t duration) {
  return uint32_t(millis() - since) >= duration;
}

bool usbConnected() {
#if defined(SITEGUARD_HOST_TEST)
  return Serial.connected();
#else
  return _SerialUSB.connected();
#endif
}

void emit(const char *format, ...) {
  if (!usbConnected()) return;
  if (txCount == TX_SLOTS) { ++txDropped; return; }
  uint8_t slot = (txHead + txCount) % TX_SLOTS;
  va_list args;
  va_start(args, format);
  int length = vsnprintf(txLines[slot], TX_LINE_SIZE - 1, format, args);
  va_end(args);
  if (length < 0 || size_t(length) >= TX_LINE_SIZE - 1) {
    ++txDropped;
    return;
  }
  txLines[slot][length++] = '\n';
  txLengths[slot] = uint16_t(length);
  ++txCount;
}

void flushHostOutput() {
  if (!usbConnected() || txCount == 0) return;
  uint32_t count = txLengths[txHead] - txOffset;
  if (count > 64) count = 64;
  uint32_t sent = 0;
#if defined(SITEGUARD_HOST_TEST)
  Serial.send_nb(reinterpret_cast<uint8_t *>(txLines[txHead] + txOffset), count, &sent);
#else
  _SerialUSB.send_nb(reinterpret_cast<uint8_t *>(txLines[txHead] + txOffset), count, &sent);
#endif
  txOffset += uint16_t(sent);
  if (txOffset == txLengths[txHead]) {
    txOffset = 0;
    txHead = (txHead + 1) % TX_SLOTS;
    --txCount;
  }
}

void setLed(bool on) {
  ledOn = on;
  digitalWrite(LED_PIN, on ? HIGH : LOW);
}

void resetReceiver() {
  rxIndex = 0;
  rxOverflow = false;
  rxInvalid = false;
}

void refreshConnection() {
  lastJetson = millis();
  timeoutReported = false;
}

// Only one ten-byte UART packet can be pending. Partial writes are retained.
bool sendDf(uint8_t command, uint16_t parameter = 0) {
  if (dfTxOffset != 10 || (dfHasSent && !elapsed(lastDfSend, DF_GAP))) return false;
  dfTx[0] = 0x7E; dfTx[1] = 0xFF; dfTx[2] = 0x06;
  dfTx[3] = command; dfTx[4] = 0x00; // no ACK requested; replies are queried
  dfTx[5] = uint8_t(parameter >> 8); dfTx[6] = uint8_t(parameter);
  uint16_t sum = 0;
  for (uint8_t i = 1; i <= 6; ++i) sum += dfTx[i];
  uint16_t checksum = uint16_t(0 - sum);
  dfTx[7] = uint8_t(checksum >> 8); dfTx[8] = uint8_t(checksum);
  dfTx[9] = 0xEF;
  dfTxOffset = 0;
  lastDfSend = millis();
  dfHasSent = true;
  return true;
}

void flushDfOutput() {
  if (dfTxOffset == 10) return;
#if defined(SITEGUARD_HOST_TEST)
  int written = Serial1.writeNonBlocking(dfTx + dfTxOffset, 10 - dfTxOffset);
#else
  mbed::FileHandle *port = Serial1;
  int written = port->write(dfTx + dfTxOffset, 10 - dfTxOffset);
#endif
  if (written > 0) dfTxOffset += uint8_t(written);
}

void stopAudio() {
  requestedTrack = 0;
  audioPending = false;
  audioPlaying = false;
  audioClockRunning = false;
  // Finish the current packet, then replace all future playback operations.
  // Even an offline module receives a best-effort stop before recovery/reset.
  if (audioReady) { waitingQuery = 0; audioPhase = A_STOP; }
}

void resetOutputs() {
  state = IDLE;
  diagnosticLed = 0;
  diagnosticActive = false;
  watchdogTest = false;
  setLed(false);
  stopAudio();
}

void failAudio(const char *reason, uint16_t detail = 0) {
  ++audioErrors;
  audioFault = true;
  stopAudio();
  audioReady = false;
  waitingQuery = 0;
  stoppedReplies = 0;
  audioFileCount = 0;
  // Queue an unconditional stop, then retry initialization after a cooldown.
  audioPhase = A_RETRY;
  phaseSince = millis();
  emit("ERR:AUDIO:%s:%u", reason, unsigned(detail));
}

void reinitializeAudio() {
  stopAudio();
  audioReady = false;
  audioFileCount = 0;
  waitingQuery = 0;
  audioPhase = A_RESET;
  phaseSince = millis();
}

bool requestAudio(uint8_t track) {
  if (!audioReady) {
    audioFault = true;
    emit("ERR:AUDIO_NOT_READY");
    return false;
  }
  requestedTrack = track;
  audioPlaying = false;
  audioPending = true;
  audioFault = false;
  audioClockRunning = false;
  waitingQuery = 0;
  stoppedReplies = 0;
  audioPhase = A_PLAY_STOP;
  emit("AUDIO:REQUESTED:%u", unsigned(track));
  return true;
}

void handleDfFrame(uint8_t command, uint16_t value) {
  if (command == 0x40) { failAudio("DEVICE", value); return; }
  if (command == 0x3B && (value & 0x02)) {
    failAudio("CARD_REMOVED");
    return;
  }
  if ((command == 0x3A || command == 0x3F) && (value & 0x02)) {
    // A spontaneous online event while ready usually indicates a power reset.
    // Never retain a stale READY/volume/loop configuration across such a reset.
    if (audioReady || audioPhase == A_RETRY) reinitializeAudio();
    return;
  }
  if (command == 0x3D) {
    // Single-track loop can report track boundaries. Poll, do not restart timer.
    if (requestedTrack && audioPhase == A_IDLE)
      lastAudioPoll = uint32_t(millis() - DF_POLL_INTERVAL);
    return;
  }
  if (command != waitingQuery || waitingQuery == 0) return;
  waitingQuery = 0;
  if (command == 0x48 && audioPhase == A_COUNT_WAIT) {
    if (value < 4) { failAudio("SD_FILES", value); return; }
    audioFileCount = value;
    audioReady = true;
    audioPhase = A_IDLE;
    lastAudioPoll = millis();
    emit("AUDIO:READY");
    return;
  }
  if (command == 0x42 && audioPhase == A_VERIFY_WAIT) {
    uint8_t playbackState = uint8_t(value & 0xFF);
    if (requestedTrack) {
      if (playbackState == 1) {
        bool starting = audioPending;
        audioPending = false;
        audioPlaying = true;
        stoppedReplies = 0;
        if (starting) emit("AUDIO:START:%u", unsigned(requestedTrack));
      } else {
        audioPlaying = false;
        if (++stoppedReplies >= 3) { failAudio("NOT_PLAYING", value); return; }
      }
    } else if (playbackState == 1) {
      // A stale/lost stop must not leave unsolicited playback running forever.
      if (++stoppedReplies >= 3) { failAudio("STOP_FAILED", value); return; }
      audioPhase = A_STOP;
      return;
    } else {
      stoppedReplies = 0;
    }
    audioPhase = A_IDLE;
    lastAudioPoll = millis();
  }
}

void receiveDfEvents() {
  if (dfRxIndex && elapsed(dfRxSince, 150)) { dfRxIndex = 0; ++dfBadFrames; }
  for (uint8_t handled = 0; handled < 32 && Serial1.available(); ++handled) {
    uint8_t c = uint8_t(Serial1.read());
    dfRxSince = millis();
    if (dfRxIndex == 0 && c != 0x7E) continue;
    dfRx[dfRxIndex++] = c;
    if ((dfRxIndex == 2 && c != 0xFF) || (dfRxIndex == 3 && c != 0x06)) {
      dfRxIndex = (c == 0x7E) ? 1 : 0;
      dfRx[0] = 0x7E;
      ++dfBadFrames;
      continue;
    }
    if (dfRxIndex != 10) continue;
    dfRxIndex = 0;
    uint16_t sum = 0;
    for (uint8_t i = 1; i <= 6; ++i) sum += dfRx[i];
    uint16_t checksum = (uint16_t(dfRx[7]) << 8) | dfRx[8];
    if (c != 0xEF || uint16_t(sum + checksum) != 0) {
      ++dfBadFrames;
      if (c == 0x7E) { dfRx[0] = c; dfRxIndex = 1; }
      continue;
    }
    handleDfFrame(dfRx[3], (uint16_t(dfRx[5]) << 8) | dfRx[6]);
  }
}

void updateAudio() {
  if (audioClockRunning && elapsed(audioStart, AUDIO_DURATION)) {
    stopAudio();
    emit("AUDIO:CYCLE_FINISHED");
  }
  if (waitingQuery && elapsed(querySince, DF_RESPONSE_TIMEOUT)) {
    failAudio("TIMEOUT", waitingQuery);
  }
  switch (audioPhase) {
    case A_BOOT:
      if (elapsed(phaseSince, 2000)) audioPhase = A_RESET;
      break;
    case A_RESET:
      if (sendDf(0x0C)) { audioPhase = A_RESET_WAIT; phaseSince = millis(); }
      break;
    case A_RESET_WAIT:
      if (elapsed(phaseSince, 2000)) audioPhase = A_INIT_STOP;
      break;
    case A_INIT_STOP:
      if (sendDf(0x16)) audioPhase = A_INIT_LOOP_OFF;
      break;
    case A_INIT_LOOP_OFF:
      if (sendDf(0x19, 1)) audioPhase = A_DEVICE;
      break;
    case A_DEVICE:
      if (sendDf(0x09, 2)) { audioPhase = A_VOLUME; phaseSince = millis(); }
      break;
    case A_VOLUME:
      if (elapsed(phaseSince, 300) && sendDf(0x06, AUDIO_VOLUME)) audioPhase = A_COUNT_SEND;
      break;
    case A_COUNT_SEND:
      if (sendDf(0x48)) {
        waitingQuery = 0x48; querySince = millis(); audioPhase = A_COUNT_WAIT;
      }
      break;
    case A_COUNT_WAIT: break;
    case A_RETRY:
      // Send stop once even when the UART/module has failed, without waiting.
      if (!elapsed(phaseSince, DF_RETRY_INTERVAL)) {
        if (requestedTrack == 0 && stoppedReplies != 255 && sendDf(0x16))
          stoppedReplies = 255;
      } else {
        stoppedReplies = 0;
        audioPhase = A_RESET;
      }
      break;
    case A_PLAY_STOP:
      if (sendDf(0x16)) audioPhase = A_PLAY_LOOP_OFF;
      break;
    case A_PLAY_LOOP_OFF:
      if (sendDf(0x19, 1)) audioPhase = A_PLAY_TRACK;
      break;
    case A_PLAY_TRACK:
      if (sendDf(0x12, requestedTrack)) {
        audioStart = millis(); audioClockRunning = true; audioPhase = A_PLAY_LOOP_ON;
      }
      break;
    case A_PLAY_LOOP_ON:
      if (sendDf(0x19, 0)) audioPhase = A_VERIFY_SEND;
      break;
    case A_STOP:
      if (sendDf(0x16)) audioPhase = A_STOP_LOOP_OFF;
      break;
    case A_STOP_LOOP_OFF:
      if (sendDf(0x19, 1)) {
        audioPhase = A_IDLE;
        lastAudioPoll = uint32_t(millis() - DF_POLL_INTERVAL);
      }
      break;
    case A_IDLE:
      if (elapsed(lastAudioPoll, DF_POLL_INTERVAL)) audioPhase = A_VERIFY_SEND;
      break;
    case A_VERIFY_SEND:
      if (sendDf(0x42)) {
        waitingQuery = 0x42; querySince = millis(); audioPhase = A_VERIFY_WAIT;
      }
      break;
    case A_VERIFY_WAIT: break;
  }
}

void reportStatus() {
  emit("STATUS:STATE=%u;PIR=%d;LED=%u;AUDIO_READY=%u;AUDIO_PLAYING=%u;TEST=%u;AUDIO_PENDING=%u;AUDIO_FAULT=%u;TRACK=%u;FILES=%u;LINK=%u",
       unsigned(state), stablePir, unsigned(ledOn), unsigned(audioReady),
       unsigned(audioPlaying), unsigned(diagnosticActive || watchdogTest), unsigned(audioPending),
       unsigned(audioFault), unsigned(requestedTrack), unsigned(audioFileCount),
       unsigned(!timeoutReported));
  emit("DIAG:RX_ERRORS=%lu;DF_BAD_FRAMES=%lu;AUDIO_ERRORS=%lu;TX_DROPPED=%lu;UPTIME_MS=%lu",
       (unsigned long)rxErrors, (unsigned long)dfBadFrames, (unsigned long)audioErrors,
       (unsigned long)txDropped, (unsigned long)millis());
}

bool handleDiagnostic(const char *cmd) {
  if (strcmp(cmd, "TEST:PIR") == 0) {
    refreshConnection(); resetOutputs();
    emit("PIR:%d", digitalRead(PIR_PIN)); emit("ACK:TEST:PIR"); return true;
  }
  if (strcmp(cmd, "TEST:WATCHDOG") == 0) {
    refreshConnection(); resetOutputs();
    watchdogTest = true; diagnosticLed = 1; setLed(true);
    emit("ACK:TEST:WATCHDOG"); return true;
  }
  if (strcmp(cmd, "TEST:LED:ON") == 0 || strcmp(cmd, "TEST:LED:BLINK") == 0 ||
      strcmp(cmd, "TEST:LED:OFF") == 0) {
    refreshConnection(); resetOutputs();
    if (strcmp(cmd, "TEST:LED:OFF") != 0) {
      diagnosticLed = strcmp(cmd, "TEST:LED:BLINK") == 0 ? 2 : 1;
      diagnosticActive = true;
      diagnosticSince = lastBlink = millis();
      diagnosticDuration = 3000;
      setLed(true);
    }
    emit("ACK:%s", cmd); return true;
  }
  if (strcmp(cmd, "TEST:SPEAKER:STOP") == 0) {
    refreshConnection(); resetOutputs(); emit("ACK:%s", cmd); return true;
  }
  const char *prefix = "TEST:SPEAKER:";
  if (strncmp(cmd, prefix, strlen(prefix)) == 0) {
    const char *value = cmd + strlen(prefix);
    if (strlen(value) != 1 || value[0] < '1' || value[0] > '4') {
      emit("ERR:BAD_TRACK"); return true;
    }
    refreshConnection(); resetOutputs();
    if (requestAudio(uint8_t(value[0] - '0'))) {
      diagnosticActive = true; diagnosticSince = millis(); diagnosticDuration = 4000;
      emit("ACK:%s", cmd);
    }
    return true;
  }
  return false;
}

void handleCommand(const char *cmd) {
  if (strcmp(cmd, "PING") == 0) {
    refreshConnection(); emit("PONG"); return;
  }
  if (strcmp(cmd, "HELLO") == 0) {
    refreshConnection();
    emit("SITEGUARD_CONTROLLER_TEST:2"); emit("VERSION:2.0"); return;
  }
  if (strcmp(cmd, "GET_STATUS") == 0) {
    refreshConnection(); reportStatus(); return;
  }
  if (strcmp(cmd, "CLEAR") == 0) {
    refreshConnection(); resetOutputs(); emit("ACK:CLEAR"); return;
  }
  if (strcmp(cmd, "AUDIO:REINIT") == 0) {
    refreshConnection();
    diagnosticActive = false; watchdogTest = false; diagnosticLed = 0;
    lastBlink = millis(); setLed(state != IDLE);
    reinitializeAudio(); emit("ACK:AUDIO:REINIT"); return;
  }
  if (strcmp(cmd, "REWARN") == 0) {
    refreshConnection();
    if (state == IDLE) emit("ERR:NO_ACTIVE_WARNING");
    else if (audioPlaying || audioPending) emit("ERR:AUDIO_BUSY");
    else if (requestAudio(uint8_t(state))) emit("ACK:REWARN");
    return;
  }
  if (handleDiagnostic(cmd)) return;
  WarningState next;
  if (strcmp(cmd, "WARN:PERSON:1") == 0) next = PERSON_LOW;
  else if (strcmp(cmd, "WARN:PERSON:2") == 0) next = PERSON_HIGH;
  else if (strcmp(cmd, "WARN:DOG:1") == 0) next = DOG_LOW;
  else if (strcmp(cmd, "WARN:DOG:2") == 0) next = DOG_HIGH;
  else { emit("ERR:UNKNOWN_COMMAND"); return; }

  refreshConnection();
  bool changed = state != next || diagnosticActive || watchdogTest;
  diagnosticLed = 0;
  diagnosticActive = false;
  watchdogTest = false;
  if (changed) {
    state = next; lastBlink = millis(); setLed(true);
    // Stop an old track even when the new audio request cannot be accepted.
    stopAudio(); requestAudio(uint8_t(state));
  } else if (audioFault && !audioPending && !audioPlaying) {
    requestAudio(uint8_t(state));
  }
  emit("ACK:%s", cmd + 5); // compatibility with original Jetson protocol
}

void receiveHostCommands() {
  if ((rxIndex || rxOverflow || rxInvalid) && elapsed(rxSince, RX_TIMEOUT)) {
    resetReceiver(); ++rxErrors; emit("ERR:COMMAND_TIMEOUT");
  }
  // At most one completed command and 64 bytes per control-loop iteration.
  for (uint8_t handled = 0; handled < 64 && Serial.available(); ++handled) {
    int input = Serial.read();
    if (input < 0) break;
    char c = char(input);
    rxSince = millis();
    if (c == '\r') continue;
    if (c == '\n') {
      if (rxOverflow) { ++rxErrors; emit("ERR:COMMAND_TOO_LONG"); }
      else if (rxInvalid) { ++rxErrors; emit("ERR:BAD_COMMAND_CHAR"); }
      else if (rxIndex) {
        rxBuffer[rxIndex] = '\0'; handleCommand(rxBuffer);
      }
      resetReceiver();
      break;
    }
    if (uint8_t(c) < 0x20 || uint8_t(c) > 0x7E) { rxInvalid = true; continue; }
    if (rxOverflow || rxInvalid) continue;
    if (rxIndex < sizeof(rxBuffer) - 1) rxBuffer[rxIndex++] = c;
    else rxOverflow = true;
  }
}

void checkConnection() {
  bool connected = usbConnected();
  if (connected != usbWasConnected) {
    usbWasConnected = connected;
    resetReceiver();
    txHead = txCount = 0; txOffset = 0;
    resetOutputs(); // a new USB session always starts with cleared outputs
    lastJetson = millis();
    timeoutReported = !connected;
    if (connected) {
      emit("READY"); emit("SITEGUARD_CONTROLLER_TEST:2"); emit("VERSION:2.0");
    }
  }
  if (!timeoutReported && elapsed(lastJetson, COMM_TIMEOUT)) {
    resetOutputs(); resetReceiver();
    timeoutReported = true;
    emit("ERR:TIMEOUT");
  }
}

void updateDiagnostic() {
  if (diagnosticActive && elapsed(diagnosticSince, diagnosticDuration)) {
    resetOutputs(); emit("TEST:FINISHED");
  }
}

void updateLed() {
  if (diagnosticLed == 2 || state == PERSON_HIGH || state == DOG_HIGH) {
    if (elapsed(lastBlink, BLINK_INTERVAL)) {
      lastBlink = millis(); setLed(!ledOn);
    }
  }
}

void updatePir() {
  int raw = digitalRead(PIR_PIN);
  if (raw != pirCandidate) { pirCandidate = raw; pirSince = millis(); }
  if (elapsed(pirSince, PIR_DEBOUNCE)) stablePir = pirCandidate;
  if (stablePir != lastPir || elapsed(lastPirSend, PIR_INTERVAL)) {
    lastPir = stablePir; lastPirSend = millis();
    // Reserve queue space for command responses and fault messages.
    if (txCount < TX_SLOTS - 3) emit("PIR:%d", stablePir);
  }
}

void setup() {
  pinMode(PIR_PIN, INPUT); pinMode(LED_PIN, OUTPUT); setLed(false);
  Serial.begin(115200); Serial1.begin(9600);
#if !defined(SITEGUARD_HOST_TEST)
  mbed::FileHandle *port = Serial1;
  port->set_blocking(false);
#endif
  pirCandidate = stablePir = digitalRead(PIR_PIN);
  phaseSince = pirSince = lastJetson = millis();
}

void loop() {
  checkConnection();
  if (usbConnected()) receiveHostCommands();
  receiveDfEvents();
  updateDiagnostic();
  updateAudio();
  updateLed();
  updatePir();
  flushDfOutput();
  flushHostOutput();
}
