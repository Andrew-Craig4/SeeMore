// Camera diagnostics over USB serial. In the Serial Monitor (115200, Newline), type:
//   diag            test both cameras
//   diag wide       test one camera (or "diag tele")
// Pause the setup app's live preview first. Each test prints one line; see the summary at the end.
// Also used by takeImage() to print one "jpeg:" line per capture.
#pragma once
#include <Arduino.h>
#include <JPEGDEC.h>
#include "arducam.h"

extern ArducamMega camTele, camWide;

namespace diag {

struct JpegInfo { bool soi = false; int w = 0, h = 0, sof = 0; long eoi = -1; };

// Start marker, frame size from the SOF header, and where the last end marker (FF D9) sits.
inline JpegInfo inspect(const uint8_t *p, size_t n) {
  JpegInfo j;
  j.soi = n >= 2 && p[0] == 0xFF && p[1] == 0xD8;
  for (size_t i = 2; i + 9 < n && i < 65536; i++)
    if (p[i] == 0xFF && (p[i + 1] == 0xC0 || p[i + 1] == 0xC1 || p[i + 1] == 0xC2)) {
      j.sof = p[i + 1];
      j.h = (p[i + 5] << 8) | p[i + 6];
      j.w = (p[i + 7] << 8) | p[i + 8];
      break;
    }
  for (size_t i = n; i >= 2; i--)
    if (p[i - 2] == 0xFF && p[i - 1] == 0xD9) { j.eoi = (long)i; break; }
  return j;
}

inline void printJpeg(const char *tag, const uint8_t *p, uint32_t len) {
  JpegInfo j = inspect(p, len);
  Serial.printf("jpeg: %s len %u head %02X %02X %02X %02X  sof %02X %dx%d  end-marker at %ld (%s)\n",
                tag, (unsigned)len, p[0], p[1], len > 2 ? p[2] : 0, len > 3 ? p[3] : 0, j.sof, j.w, j.h, j.eoi,
                j.eoi < 0 ? "MISSING" : (len - j.eoi > 64 ? "early" : "ok"));
}

static int nullDraw(JPEGDRAW *) { return 1; }

// Full decode at 1/8 size: catches corruption anywhere in the image data.
inline bool decodes(uint8_t *p, uint32_t len, int &err) {
  static JPEGDEC d;
  err = -1;
  if (!d.openRAM(p, (int)len, nullDraw)) { err = d.getLastError(); return false; }
  d.setPixelType(EIGHT_BIT_GRAYSCALE);
  int ok = d.decode(0, 0, JPEG_SCALE_EIGHTH);
  err = d.getLastError();
  d.close();
  return ok && err == JPEG_SUCCESS;
}

// Reads the sensor ID register n times at one speed; returns how many reads disagreed.
inline int regTest(ArducamMega &cam, uint32_t hz, uint8_t &first, int n = 300) {
  uint32_t keep = cam.regHz;
  cam.regHz = hz;
  first = cam.peek(0x40);
  int bad = 0;
  for (int i = 0; i < n; i++) if (cam.peek(0x40) != first) bad++;
  cam.regHz = keep;
  return bad;
}

inline void captureTest(ArducamMega &cam, const char *name, const char *res, uint32_t fifoHz) {
  uint32_t keep = cam.fifoHz;
  cam.fifoHz = fifoHz;
  cam.invalidate();                   // send format + resolution again
  uint32_t t0 = millis();
  uint32_t len = cam.captureToFifo(res, 5000, 3);
  uint32_t tc = millis() - t0;
  uint8_t st = cam.peek(0x44);
  Serial.printf("  capture %s @ %u MHz read: len %u, state 0x%02X, %u ms", res, (unsigned)(fifoHz / 1000000), (unsigned)len, st, (unsigned)tc);
  if (len < 2 || len > (3u << 20)) { Serial.println("  -> BAD LENGTH"); cam.fifoHz = keep; return; }
  uint8_t *p = (uint8_t *)ps_malloc(len + 16);
  if (!p) { Serial.println("  -> no memory"); cam.fifoHz = keep; return; }
  cam.readFifo(p, len);
  JpegInfo j = inspect(p, len);
  int err;
  bool ok = decodes(p, len, err);
  Serial.printf("\n    head %02X %02X, frame %dx%d, end-marker %ld, decode %s (err %d)\n",
                p[0], p[1], j.w, j.h, j.eoi, ok ? "OK" : "FAILED", err);
  free(p);
  cam.fifoHz = keep;
}

inline void testCamera(ArducamMega &cam, const char *name) {
  Serial.printf("=== %s camera (id 0x%02X, %s)\n", name, cam.peek(0x40), cam.ok() ? "detected" : "not detected");
  uint8_t states[8];
  for (int i = 0; i < 8; i++) { states[i] = cam.peek(0x44); delay(5); }
  Serial.printf("  state reg x8: %02X %02X %02X %02X %02X %02X %02X %02X (expect steady 22 when idle)\n",
                states[0], states[1], states[2], states[3], states[4], states[5], states[6], states[7]);
  for (uint32_t hz : {1000000u, 4000000u, 8000000u}) {
    uint8_t first;
    int bad = regTest(cam, hz, first);
    Serial.printf("  ID reads @ %u MHz: first 0x%02X, %d of 300 disagreed\n", (unsigned)(hz / 1000000), first, bad);
  }
  if (!cam.ok() && !cam.begin(800)) { Serial.println("  camera does not answer a reset; skipping captures"); return; }
  captureTest(cam, name, "VGA", 8000000);
  captureTest(cam, name, "VGA", 2000000);
  captureTest(cam, name, "VGA", 8000000);
}

inline void command(const char *line) {
  if (strncmp(line, "diag", 4)) return;
  const char *which = line + 4;
  while (*which == ' ') which++;
  Serial.println("--- camera diagnostics start ---");
  if (!*which || !strcmp(which, "tele")) testCamera(camTele, "tele");
  if (!*which || !strcmp(which, "wide")) testCamera(camWide, "wide");
  Serial.println("--- done. Expect: 0 disagreed reads, VGA = 640x480, end-marker found, decode OK at both speeds.");
  Serial.println("--- Errors at 8 MHz only -> wiring/signal quality. Errors at every speed -> power or a bad connection.");
}

}  // namespace diag
