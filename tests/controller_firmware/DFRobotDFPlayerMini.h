#pragma once
#include "Arduino.h"
constexpr uint8_t DFPlayerError = 6;
class DFRobotDFPlayerMini {
 public:
  bool ready = true, playing = false;
  int track = 0, starts = 0;
  bool begin(FakeSerial&) { return ready; }
  void volume(int) {}
  void stop() { playing = false; }
  void disableLoop() {}
  void enableLoop() {}
  void playMp3Folder(int value) { track = value; starts++; playing = true; }
  bool available() { return false; }
  uint8_t readType() { return 0; }
  int read() { return 0; }
};
