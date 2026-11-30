// Wiring finder: tries clock/CS and MOSI/MISO both ways with bit-banged SPI.
// Set CAM_PROBE to 1 to run it instead of the normal sketch.
#pragma once
#include <Arduino.h>
#include <algorithm>
#define CAM_PROBE 0

namespace probe {
const int ALL[] = {47, 48, 38, 39, 42};
int sck[2], nsck, cs[2], ncs, mosi, miso;

uint8_t xfer(uint8_t out) {
  uint8_t in = 0;
  for (int b = 7; b >= 0; b--) {
    digitalWrite(mosi, (out >> b) & 1);
    delayMicroseconds(10);
    for (int i = 0; i < nsck; i++) digitalWrite(sck[i], HIGH);
    delayMicroseconds(10);
    in = (in << 1) | digitalRead(miso);
    for (int i = 0; i < nsck; i++) digitalWrite(sck[i], LOW);
  }
  return in;
}
void sel(bool on) { for (int i = 0; i < ncs; i++) digitalWrite(cs[i], on ? LOW : HIGH); delayMicroseconds(5); }
uint8_t rd(uint8_t a) { sel(true); xfer(a & 0x7F); xfer(0); uint8_t v = xfer(0); sel(false); return v; }
void wr(uint8_t a, uint8_t v) { sel(true); xfer(a | 0x80); xfer(v); sel(false); }

void setup_pins(std::initializer_list<int> s, std::initializer_list<int> c, int mo, int mi) {
  for (int p : ALL) pinMode(p, INPUT);
  nsck = 0; for (int p : s) sck[nsck++] = p;
  ncs = 0;  for (int p : c) cs[ncs++] = p;
  mosi = mo; miso = mi;
  for (int i = 0; i < ncs; i++) { pinMode(cs[i], OUTPUT); digitalWrite(cs[i], HIGH); }
  for (int i = 0; i < nsck; i++) { pinMode(sck[i], OUTPUT); digitalWrite(sck[i], LOW); }
  pinMode(mosi, OUTPUT); digitalWrite(mosi, LOW);
  pinMode(miso, INPUT_PULLUP);
}

void tryOne(const char *name) {
  wr(0x07, 0x40);
  delay(300);
  uint8_t st = rd(0x44), id = rd(0x40);
  bool good = id >= 0x81 && id <= 0x87;
  Serial.printf("%-46s state 0x%02X  id 0x%02X  %s\n", name, st, id, good ? "<== CAMERA FOUND" : "");
}

void run() {
  // 1) Pin self-test: what does each signal pin read with a pull-up and a pull-down?
  Serial.println("\n--- pin check (pull-up / pull-down) ---");
  for (int p : ALL) {
    pinMode(p, INPUT_PULLUP);   delay(5); int up = digitalRead(p);
    pinMode(p, INPUT_PULLDOWN); delay(5); int dn = digitalRead(p);
    pinMode(p, INPUT);
    const char *v = (up && !dn) ? "floating (nothing driving it)" : (!up && !dn) ? "held LOW" : (up && dn) ? "held HIGH" : "?";
    Serial.printf("GPIO%-2d  pull-up=%d pull-down=%d  -> %s\n", p, up, dn, v);
  }
  // 2) Every assignment of SCK/MOSI/MISO/CS to GPIO 47, 38, 48, 39
  const int pins[4] = {47, 38, 48, 39};
  Serial.println("--- all 24 assignments on GPIO 47/38/48/39 ---");
  int idx[4] = {0, 1, 2, 3}, n = 0, found = 0;
  do {
    setup_pins({pins[idx[0]]}, {pins[idx[3]]}, pins[idx[1]], pins[idx[2]]);
    wr(0x07, 0x40);
    delay(300);
    uint8_t st = rd(0x44), id = rd(0x40);
    n++;
    if (id >= 0x81 && id <= 0x87) {
      found++;
      Serial.printf("CAMERA FOUND: SCK=GPIO%d MOSI=GPIO%d MISO=GPIO%d CS=GPIO%d  id 0x%02X state 0x%02X\n",
                    pins[idx[0]], pins[idx[1]], pins[idx[2]], pins[idx[3]], id, st);
    }
  } while (std::next_permutation(idx, idx + 4));
  if (!found) Serial.printf("no camera found in %d assignments\n", n);
  for (int p : ALL) pinMode(p, INPUT);
}

// Pin finder: touch a header pin and the board says which GPIO it is. Drives nothing.
void pinFinder() {
  const int tp[4] = {1, 3, 4, 6};          // touch-capable pins on header J3
  const int j3[4] = {12, 14, 15, 17};
  uint32_t base[4];
  for (int p : ALL) pinMode(p, INPUT);
  delay(500);
  for (int i = 0; i < 4; i++) {
    uint32_t s = 0;
    for (int k = 0; k < 8; k++) { s += touchRead(tp[i]); delay(5); }
    base[i] = s / 8;
  }
  Serial.println("\n--- pin finder: touch one header pin at a time ---");
  uint32_t last = 0;
  while (true) {
    uint32_t v[4];
    int hit = -1;
    for (int i = 0; i < 4; i++) {
      v[i] = touchRead(tp[i]);
      if (v[i] > base[i] + base[i] / 5 && (hit < 0 || v[i] - base[i] > v[hit] - base[hit])) hit = i;
    }
    if (hit >= 0) {
      Serial.printf(">>> GPIO%d touched  = header J3 pin %d\n", tp[hit], j3[hit]);
    } else if (millis() - last > 3000) {
      Serial.printf("waiting for a touch...  raw: GPIO1=%lu GPIO3=%lu GPIO4=%lu GPIO6=%lu\n",
                    (unsigned long)v[0], (unsigned long)v[1], (unsigned long)v[2], (unsigned long)v[3]);
      last = millis();
    }
    delay(250);
  }
}

// Bridge finder: put one jumper between two header pins and the board names both GPIOs.
void bridgeFinder() {
  const int P[] = {0, 1, 2, 3, 4, 5, 6, 7, 21, 38, 39, 41, 42, 43, 44, 45, 46, 47, 48};
  const int N = sizeof(P) / sizeof(P[0]);
  bool upBase[N], dnBase[N], up[N], dn[N], hi[N], lo[N];
  auto senseOnly = [](int g) { return g == 0 || g == 2 || g == 5 || g == 7; };
  auto readUp = [&](int i) { pinMode(P[i], INPUT_PULLUP);   delayMicroseconds(400); return (bool)digitalRead(P[i]); };
  auto readDn = [&](int i) { pinMode(P[i], INPUT_PULLDOWN); delayMicroseconds(400); return (bool)digitalRead(P[i]); };
  delay(300);
  for (int i = 0; i < N; i++) { upBase[i] = readUp(i); dnBase[i] = readDn(i); pinMode(P[i], INPUT); }
  Serial.println("\n--- bridge finder ready: put ONE jumper between two header pins ---");
  uint32_t last = 0;
  while (true) {
    bool any = false;
    for (int i = 0; i < N; i++) { up[i] = readUp(i); dn[i] = readDn(i); pinMode(P[i], INPUT); }
    for (int i = 0; i < N; i++) {
      if (!up[i] && upBase[i]) { Serial.printf("GPIO%d is being pulled LOW (jumper on a GND pin?)\n", P[i]); any = true; }
      if (dn[i] && !dnBase[i]) { Serial.printf("GPIO%d is being pulled HIGH (jumper on a power pin?)\n", P[i]); any = true; }
    }
    for (int a = 0; a < N; a++) {
      if (senseOnly(P[a]) || dn[a] || (!up[a] && upBase[a])) continue;   // never drive these
      for (int j = 0; j < N; j++) if (j != a) pinMode(P[j], INPUT_PULLDOWN);
      pinMode(P[a], OUTPUT);
      digitalWrite(P[a], HIGH);
      delay(1);
      for (int j = 0; j < N; j++) hi[j] = digitalRead(P[j]);
      digitalWrite(P[a], LOW);
      for (int j = 0; j < N; j++) if (j != a) pinMode(P[j], INPUT_PULLUP);
      delay(1);
      for (int j = 0; j < N; j++) lo[j] = digitalRead(P[j]);
      pinMode(P[a], INPUT);
      for (int j = 0; j < N; j++) {
        if (j == a || !(hi[j] && !lo[j])) continue;
        bool jDrives = !(senseOnly(P[j]) || dn[j] || (!up[j] && upBase[j]));
        if (jDrives && j < a) continue;                                  // already printed from the other side
        Serial.printf(">>> GPIO%d <-> GPIO%d are bridged\n", P[a], P[j]);
        any = true;
      }
    }
    for (int i = 0; i < N; i++) pinMode(P[i], INPUT);
    if (!any && millis() - last > 4000) { Serial.println("no bridge detected"); last = millis(); }
    delay(800);
  }
}
}  // namespace probe
