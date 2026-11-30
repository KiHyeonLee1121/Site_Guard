#include "Arduino.h"
#include <cassert>
#include <iostream>
FakeSerial Serial, Serial1;
unsigned long fakeNow = 0;
int pins[32] = {};
unsigned long millis() { return fakeNow; }
void delay(unsigned long value) { fakeNow += value; }
void pinMode(int, int) {}
void digitalWrite(int pin, int value) { pins[pin] = value; }
int digitalRead(int pin) { return pins[pin]; }
#include "../../firmware/siteguard_controller_test/siteguard_controller_test.ino"

void command(const char* value) {
  Serial.output.clear();
  Serial.input = std::string(value) + "\n";
  loop();
}
void advance(unsigned long duration) { fakeNow += duration; loop(); }
bool replied(const char* value) { return Serial.output.find(value) != std::string::npos; }

int main() {
  setup();
  command("HELLO"); assert(replied("SITEGUARD_CONTROLLER_TEST:1"));
  command("TEST:LED:ON");
  assert(pins[LED_PIN] == HIGH && !player.playing && state == IDLE);
  advance(2999); assert(pins[LED_PIN] == HIGH);
  advance(1); assert(pins[LED_PIN] == LOW && !diagnosticActive);
  command("TEST:LED:BLINK"); advance(250); assert(pins[LED_PIN] == LOW);
  advance(250); assert(pins[LED_PIN] == HIGH);
  command("TEST:SPEAKER:2");
  assert(player.playing && player.track == 2 && pins[LED_PIN] == LOW);
  advance(3999); assert(player.playing);
  advance(1); assert(!player.playing && !audioPlaying);
  command("TEST:SPEAKER:1"); command("CLEAR"); assert(!player.playing);
  command("TEST:PIR"); assert(!player.playing && pins[LED_PIN] == LOW && replied("ACK:TEST:PIR"));
  command("WARN:PERSON:2"); assert(state == PERSON_HIGH && player.track == 2);
  int count = player.starts;
  command("WARN:PERSON:2"); assert(player.starts == count);
  command("REWARN"); assert(replied("ERR:AUDIO_BUSY"));
  // Maintain heartbeat while the original 22-second warning playback timer expires.
  for (int i = 0; i < 44; ++i) { advance(500); command("PING"); }
  assert(!audioPlaying);
  command("REWARN"); assert(replied("ACK:REWARN") && player.playing);
  command("TEST:WATCHDOG"); assert(pins[LED_PIN] == HIGH && !player.playing);
  advance(4999); assert(pins[LED_PIN] == HIGH);
  advance(1); assert(pins[LED_PIN] == LOW && state == IDLE && replied("ERR:TIMEOUT"));
  audioReady = false;
  command("TEST:LED:ON"); assert(pins[LED_PIN] == HIGH);
  command("TEST:SPEAKER:1"); assert(replied("ERR:AUDIO_NOT_READY") && pins[LED_PIN] == LOW);
  command("TEST:SPEAKER:5"); assert(replied("ERR:BAD_TRACK"));
  command("TEST:WATCHDOG");
  Serial.input = std::string(1000, 'x'); advance(5000);
  assert(Serial.input.size() == 936 && pins[LED_PIN] == LOW);
  std::cout << "PASS full controller: module isolation, timers, replay, watchdog, audio errors, bounded input\n";
}
