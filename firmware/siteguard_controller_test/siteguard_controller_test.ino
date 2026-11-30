
#include <DFRobotDFPlayerMini.h>
#include <string.h>

// Full original controller plus isolated diagnostics. Original WARN/CLEAR/PING
// commands, pin assignments and 22-second warning playback are preserved.

// =====================================
// 1. Hardware Configuration
// =====================================

const int PIR_PIN = 2;
const int LED_PIN = 3;

const unsigned long PIR_INTERVAL = 1000;
const unsigned long BLINK_INTERVAL = 250;
const unsigned long COMM_TIMEOUT = 5000;
const unsigned long AUDIO_DURATION = 22000;

const uint8_t AUDIO_VOLUME = 10;

DFRobotDFPlayerMini player;

bool audioReady = false;
bool audioPlaying = false;

unsigned long audioStart = 0;

// =====================================
// 2. System State
// =====================================

enum WarningState {
  IDLE = 0,
  PERSON_LOW = 1,
  PERSON_HIGH = 2,
  DOG_LOW = 3,
  DOG_HIGH = 4
};

WarningState state = IDLE;

bool ledOn = false;
unsigned long lastBlink = 0;

int lastPir = -1;
unsigned long lastPirSend = 0;

unsigned long lastJetson = 0;
bool timeoutReported = false;

// Serial receive buffer
char rxBuffer[64];
size_t rxIndex = 0;
bool rxOverflow = false;

uint8_t diagnosticLed = 0; // 0=none, 1=on, 2=blink
bool diagnosticActive = false;
unsigned long diagnosticSince = 0;
unsigned long diagnosticDuration = 0;

void resetOutputs();
void reportStatus();
bool handleDiagnostic(const char* cmd);
void updateDiagnosticTimer();

// =====================================
// 3. LED Control
// =====================================

void setLed(bool on) {
  ledOn = on;

  digitalWrite(
    LED_PIN,
    on ? HIGH : LOW
  );
}

void updateLed() {
  if (diagnosticLed == 2 || state == PERSON_HIGH ||
      state == DOG_HIGH) {

    unsigned long now = millis();

    if (now - lastBlink >= BLINK_INTERVAL) {
      lastBlink = now;
      setLed(!ledOn);
    }
  }
}

// =====================================
// 4. Audio Control
// =====================================

// 음원 반복 재생 중지
void stopAudio() {
  audioPlaying = false;

  if (audioReady) {
    player.stop();
    player.disableLoop();
  }
}

// 지정된 음원을 22초 동안 반복 재생
void playWarning(int track) {
  if (!audioReady) {
    Serial.println("ERR:AUDIO_NOT_READY");
    return;
  }

  // 기존 음원 정지
  stopAudio();

  // mp3 폴더의 지정 음원 재생
  player.playMp3Folder(track);

  // 동일 음원 반복 활성화
  player.enableLoop();

  audioStart = millis();
  audioPlaying = true;

  Serial.print("AUDIO:START:");
  Serial.println(track);
}

// 음원 반복 재생 시간 확인
void updateAudioTimer() {
  if (audioPlaying &&
      millis() - audioStart >= AUDIO_DURATION) {

    stopAudio();

    Serial.println("AUDIO:CYCLE_FINISHED");
  }
}

// DFPlayer 오류 확인
void updateAudioEvents() {
  if (!audioReady) {
    return;
  }

  if (player.available()) {
    uint8_t type = player.readType();
    int value = player.read();

    if (type == DFPlayerError) {
      Serial.print("ERR:AUDIO:");
      Serial.println(value);
    }
  }
}

// =====================================
// 5. Warning State Control
// =====================================

void changeWarning(WarningState next) {

  diagnosticLed = 0;
  diagnosticActive = false;

  // 동일 명령의 중복 재생 방지
  if (state == next) {
    return;
  }

  state = next;
  lastBlink = millis();

  // 경고 상태에서는 LED 점등
  setLed(state != IDLE);

  if (state == IDLE) {
    // 경고 해제
    stopAudio();
  } else {
    // 경고 상태에 해당하는 음원 재생
    playWarning(static_cast<int>(state));
  }
}

// =====================================
// 6. PIR Sensor
// =====================================

void updatePir() {
  unsigned long now = millis();

  int value = digitalRead(PIR_PIN);

  // 상태 변경 또는 1초마다 전송
  if (value != lastPir ||
      now - lastPirSend >= PIR_INTERVAL) {

    lastPir = value;
    lastPirSend = now;

    Serial.print("PIR:");
    Serial.println(value);
  }
}

// =====================================
// 7. Jetson Communication
// =====================================

void refreshConnection() {
  lastJetson = millis();
  timeoutReported = false;
}

// Jetson 명령 처리
void handleCommand(const char* cmd) {

  if (handleDiagnostic(cmd)) {
    return;
  }

  // 연결 상태 확인
  if (strcmp(cmd, "PING") == 0) {
    refreshConnection();
    Serial.println("PONG");
    return;
  }

  // 모든 경고 해제
  if (strcmp(cmd, "CLEAR") == 0) {
    refreshConnection();

    resetOutputs();

    Serial.println("ACK:CLEAR");
    return;
  }

  // 현재 경고음 재생
  if (strcmp(cmd, "REWARN") == 0) {
    refreshConnection();

    if (state == IDLE) {
      Serial.println("ERR:NO_ACTIVE_WARNING");
    }
    else if (!audioReady) {
      Serial.println("ERR:AUDIO_NOT_READY");
    }
    else if (audioPlaying) {
      Serial.println("ERR:AUDIO_BUSY");
    }
    else {
      playWarning(static_cast<int>(state));
      Serial.println("ACK:REWARN");
    }

    return;
  }

  WarningState next;

  // 사람 1차 경고
  if (strcmp(cmd, "WARN:PERSON:1") == 0) {
    next = PERSON_LOW;
  }

  // 사람 2차 경고
  else if (strcmp(cmd, "WARN:PERSON:2") == 0) {
    next = PERSON_HIGH;
  }

  // 개 1차 경고
  else if (strcmp(cmd, "WARN:DOG:1") == 0) {
    next = DOG_LOW;
  }

  // 개 2차 경고
  else if (strcmp(cmd, "WARN:DOG:2") == 0) {
    next = DOG_HIGH;
  }

  // 잘못된 명령
  else {
    Serial.println("ERR:UNKNOWN_COMMAND");
    return;
  }

  refreshConnection();

  changeWarning(next);

  Serial.print("ACK:");
  Serial.println(cmd + 5);
}

// =====================================
// 8. Non-blocking Serial Receive
// =====================================

void receiveJetsonCommand() {

  for (int handled = 0; handled < 64 && Serial.available(); ++handled) {

    char c = Serial.read();

    // CR 무시
    if (c == '\r') {
      continue;
    }

    // 줄바꿈 기준 명령 처리
    if (c == '\n') {

      if (rxOverflow) {
        Serial.println("ERR:COMMAND_TOO_LONG");
      }

      else if (rxIndex > 0) {
        rxBuffer[rxIndex] = '\0';

        handleCommand(rxBuffer);
      }

      rxIndex = 0;
      rxOverflow = false;
    }

    else if (!rxOverflow) {

      if (rxIndex < sizeof(rxBuffer) - 1) {
        rxBuffer[rxIndex++] = c;
      }

      else {
        rxOverflow = true;
      }
    }
  }
}

// =====================================
// 9. Communication Watchdog
// =====================================

void checkConnection() {

  if (!timeoutReported &&
      millis() - lastJetson >= COMM_TIMEOUT) {

    // 통신 단절 시 LED 및 음향 정지
    resetOutputs();

    timeoutReported = true;

    Serial.println("ERR:TIMEOUT");
  }
}

// =====================================
// 10. Setup
// =====================================

void setup() {

  pinMode(PIR_PIN, INPUT);
  pinMode(LED_PIN, OUTPUT);

  setLed(false);

  // Jetson USB Serial
  Serial.begin(115200);

  // DFPlayer UART
  Serial1.begin(9600);

  // DFPlayer 전원 안정화
  delay(2000);

  audioReady = player.begin(Serial1);

  if (audioReady) {

    player.volume(AUDIO_VOLUME);

    stopAudio();

    Serial.println("AUDIO:READY");
  }

  else {

    // DFPlayer 오류에도 PIR 및 LED 사용 가능
    Serial.println("ERR:AUDIO_INIT");
  }

  lastJetson = millis();

  Serial.println("READY");
  Serial.println("SITEGUARD_CONTROLLER_TEST:1");
}

// Diagnostics are bounded even if the host continues sending PING.
// PING/GET_STATUS do not extend a LED/speaker diagnostic duration.
void resetOutputs() {
  state = IDLE;
  diagnosticLed = 0;
  diagnosticActive = false;
  setLed(false);
  stopAudio();
}

void reportStatus() {
  Serial.print("STATUS:STATE="); Serial.print(static_cast<int>(state));
  Serial.print(";PIR="); Serial.print(digitalRead(PIR_PIN));
  Serial.print(";LED="); Serial.print(ledOn ? 1 : 0);
  Serial.print(";AUDIO_READY="); Serial.print(audioReady ? 1 : 0);
  Serial.print(";AUDIO_PLAYING="); Serial.print(audioPlaying ? 1 : 0);
  Serial.print(";TEST="); Serial.println(diagnosticActive ? 1 : 0);
}

bool handleDiagnostic(const char* cmd) {
  if (strcmp(cmd, "HELLO") == 0) {
    refreshConnection();
    Serial.println("SITEGUARD_CONTROLLER_TEST:1");
    return true;
  }
  if (strcmp(cmd, "GET_STATUS") == 0) {
    refreshConnection();
    reportStatus();
    return true;
  }
  if (strcmp(cmd, "TEST:PIR") == 0) {
    refreshConnection();
    resetOutputs();
    Serial.print("PIR:"); Serial.println(digitalRead(PIR_PIN));
    Serial.println("ACK:TEST:PIR");
    return true;
  }
  if (strcmp(cmd, "TEST:WATCHDOG") == 0) {
    refreshConnection();
    resetOutputs();
    state = PERSON_LOW;
    setLed(true);
    Serial.println("ACK:TEST:WATCHDOG");
    return true;
  }
  if (strcmp(cmd, "TEST:LED:ON") == 0 || strcmp(cmd, "TEST:LED:BLINK") == 0 ||
      strcmp(cmd, "TEST:LED:OFF") == 0) {
    refreshConnection();
    resetOutputs();
    if (strcmp(cmd, "TEST:LED:OFF") != 0) {
      diagnosticLed = strcmp(cmd, "TEST:LED:BLINK") == 0 ? 2 : 1;
      diagnosticActive = true;
      diagnosticSince = lastBlink = millis();
      diagnosticDuration = 3000;
      setLed(true);
    }
    Serial.print("ACK:"); Serial.println(cmd);
    return true;
  }
  if (strcmp(cmd, "TEST:SPEAKER:STOP") == 0) {
    refreshConnection();
    resetOutputs();
    Serial.println("ACK:TEST:SPEAKER:STOP");
    return true;
  }
  const char* speakerPrefix = "TEST:SPEAKER:";
  if (strncmp(cmd, speakerPrefix, strlen(speakerPrefix)) == 0) {
    const char* value = cmd + strlen(speakerPrefix);
    if (strlen(value) != 1 || value[0] < '1' || value[0] > '4') {
      Serial.println("ERR:BAD_TRACK");
      return true;
    }
    refreshConnection();
    resetOutputs();
    if (!audioReady) {
      Serial.println("ERR:AUDIO_NOT_READY");
      return true;
    }
    playWarning(value[0] - '0');
    diagnosticActive = true;
    diagnosticSince = millis();
    diagnosticDuration = 4000;
    Serial.print("ACK:"); Serial.println(cmd);
    return true;
  }
  return false;
}

void updateDiagnosticTimer() {
  if (diagnosticActive && millis() - diagnosticSince >= diagnosticDuration) {
    resetOutputs();
    Serial.println("TEST:FINISHED");
  }
}

// =====================================
// 11. Main Loop
// =====================================

void loop() {

  // Jetson 연결 상태 확인
  checkConnection();

  // Jetson 경고 명령 수신
  receiveJetsonCommand();

  updateDiagnosticTimer();

  // 22초 음원 반복 재생 시간 확인
  updateAudioTimer();

  // PIR 센싱 및 상태 전송
  updatePir();

  // LED 점등 및 점멸
  updateLed();

  // DFPlayer 상태 확인
  updateAudioEvents();
}
