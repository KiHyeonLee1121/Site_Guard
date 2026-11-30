#pragma once
#include <cstdint>
#include <cstddef>
#include <string>
#include <vector>
using std::uint8_t;
constexpr int LOW = 0, HIGH = 1, OUTPUT = 1, INPUT = 0;
struct FakeSerial {
  std::string input, output;
  void begin(int) {}
  int available() { return !input.empty(); }
  char read() { char c = input.front(); input.erase(0, 1); return c; }
  void print(const char* value) { output += value; }
  void print(int value) { output += std::to_string(value); }
  void println(const char* value) { output += std::string(value) + "\r\n"; }
  void println(int value) { output += std::to_string(value) + "\r\n"; }
};
extern FakeSerial Serial, Serial1;
unsigned long millis();
void delay(unsigned long value);
void pinMode(int, int);
void digitalWrite(int, int);
int digitalRead(int);
