// Minimal Arducam Mega (SPI) driver on its own SPI port.
// The Heltec LoRa driver owns the global SPI object, so the cameras can't use it
// (the stock Arducam_Mega library is hard-wired to it).
#pragma once
#include <Arduino.h>
#include <SPI.h>

class ArducamMega {
 public:
  ArducamMega(SPIClass &spi, int cs) : spi_(spi), cs_(cs) {}

  // Returns the sensor ID (0x81..0x87), or 0 if nothing answers.
  // Also used to recover a camera that reset itself (e.g. after a supply dip): it puts the
  // camera back in a known state and forgets the cached resolution so it is sent again.
  // idleMs: how long to wait for the camera to answer (shorter for quick re-checks).
  uint8_t begin(uint32_t idleMs = 2500) {
    id_ = 0;
    curRes_ = 0xFF;
    pinMode(cs_, OUTPUT);
    digitalWrite(cs_, HIGH);
    write(0x07, 0x40);                 // reset
    delay(10);
    if (!waitIdle(idleMs)) return 0;
    id_ = read(0x40);
    if (id_ < 0x81 || id_ > 0x87) return id_ = 0;
    if (!waitIdle(2500) || !configure(0x0A, 0x78)) return id_ = 0;
    return id_;
  }

  bool ok() const { return id_ != 0; }

  // Frame size the camera should produce for a resolution name (same fallback as resCode).
  static void resSize(const char *r, int &w, int &h) {
    struct { const char *n; int w, h; } t[] = {
      {"QVGA", 320, 240}, {"VGA", 640, 480}, {"SVGA", 800, 600}, {"HD", 1280, 720},
      {"UXGA", 1600, 1200}, {"FHD", 1920, 1080}, {"QXGA", 2048, 1536}, {"5MP", 2592, 1944}};
    w = 640; h = 480;
    for (auto &e : t)
      if (!strcmp(r, e.n)) { w = e.w; h = e.h; }
  }

  // Raw register read, for wiring checks
  uint8_t peek(uint8_t addr) { return read(addr); }

  // Takes a JPEG into the camera's FIFO and returns its length (0 on failure).
  // minShots > 1 throws away frames first, so exposure can settle after a reset.
  uint32_t captureToFifo(const char *res, uint32_t timeoutMs = 5000, int minShots = 1) {
    if (!id_) return 0;
    uint8_t code = resCode(res);
    int shots = minShots;
    if (code != curRes_) {
      curRes_ = 0xFF;                  // a partial update must be retried
      if (!waitIdle(2500) || !configure(0x20, 0x01) || !configure(0x21, code)) return 0;
      curRes_ = code;
      if (shots < 2) shots = 2;        // first frame after a size change can be stale
    }
    uint32_t len = 0;
    for (int i = 0; i < shots; i++) {
      write(0x04, 0x01);               // clear FIFO flag
      write(0x04, 0x02);               // start capture
      uint32_t t0 = millis();
      while (!(read(0x44) & 0x04)) {
        if (millis() - t0 > timeoutMs) return 0;
        delay(2);
      }
      len = read(0x45) | (read(0x46) << 8) | ((uint32_t)read(0x47) << 16);
    }
    firstBurst_ = true;
    return len;
  }

  // Captures a JPEG. Returns its length (0 on failure). jpegOk is true if it starts with FF D8.
  uint32_t capture(const char *res, bool &jpegOk, uint32_t timeoutMs = 5000) {
    jpegOk = false;
    uint32_t len = captureToFifo(res, timeoutMs);
    if (len >= 2) {
      uint8_t h[2];
      readFifo(h, 2);
      jpegOk = h[0] == 0xFF && h[1] == 0xD8;
    }
    return len;
  }

  // Reads the next n bytes of the captured image, in bursts of up to 255 bytes like Arducam's
  // own library. fifoHz: drop to 4000000 if long reads come back corrupted.
  uint32_t fifoHz = 8000000;           // image reads
  uint32_t regHz = 4000000;            // register reads/writes
  void invalidate() { curRes_ = 0xFF; }   // force format/resolution to be sent on the next capture
  void readFifo(uint8_t *buf, size_t n) {
    // The ESP32 SPI HAL uses 32-bit buffer accesses. Keep intermediate
    // destinations aligned and allow a full word read at the end of zeros.
    alignas(4) static const uint8_t zeros[252] = {};
    while (n) {
      size_t k = n > sizeof(zeros) ? sizeof(zeros) : n;
      spi_.beginTransaction(SPISettings(fifoHz, MSBFIRST, SPI_MODE0));
      digitalWrite(cs_, LOW);
      spi_.transfer(0x3C);
      if (firstBurst_) { spi_.transfer(0); firstBurst_ = false; }   // dummy byte, first burst only
      spi_.transferBytes(zeros, buf, k);
      digitalWrite(cs_, HIGH);
      spi_.endTransaction();
      buf += k;
      n -= k;
    }
  }

 private:
  SPIClass &spi_;
  int cs_;
  uint8_t id_ = 0, curRes_ = 0xFF;
  bool firstBurst_ = true;

  uint8_t resCode(const char *r) {
    bool legacy = id_ <= 0x84;
    struct { const char *n; uint8_t now, old; } t[] = {
      {"QVGA", 0x03, 0x01}, {"VGA", 0x05, 0x02}, {"SVGA", 0x06, 0x02}, {"HD", 0x08, 0x04},
      {"UXGA", 0x0A, 0x06}, {"FHD", 0x0B, 0x07}, {"QXGA", 0x0C, 0x08}, {"5MP", 0x0D, 0x09}};
    for (auto &e : t)
      if (!strcmp(r, e.n)) return legacy ? e.old : e.now;
    return legacy ? 0x02 : 0x05;       // VGA
  }

  void select() { spi_.beginTransaction(SPISettings(regHz, MSBFIRST, SPI_MODE0)); digitalWrite(cs_, LOW); }
  void deselect() { digitalWrite(cs_, HIGH); spi_.endTransaction(); }

  void write(uint8_t addr, uint8_t val) {
    select();
    spi_.transfer(addr | 0x80);
    spi_.transfer(val);
    deselect();
  }

  bool configure(uint8_t addr, uint8_t val) {
    write(addr, val);
    if (waitIdle(2500)) return true;
    Serial.printf("Camera CS %d timed out waiting for register 0x%02x\n", cs_, addr);
    return false;
  }

  uint8_t read(uint8_t addr) {
    select();
    spi_.transfer(addr & 0x7F);
    spi_.transfer(0);
    uint8_t v = spi_.transfer(0);
    deselect();
    return v;
  }

  bool waitIdle(uint32_t ms) {
    uint32_t t0 = millis();
    while ((read(0x44) & 0x03) != 0x02) {
      if (millis() - t0 > ms) return false;
      delay(2);
    }
    return true;
  }
};
