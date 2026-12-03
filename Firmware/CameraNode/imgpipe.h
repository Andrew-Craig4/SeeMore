// Gauge crop pipeline: full-size camera JPEG -> grayscale crop -> resize -> small grayscale JPEG.
// Decoding uses JPEGDEC (Library Manager: "JPEGDEC" by Larry Bank).
// The encoder below is a small baseline grayscale JPEG writer (standard tables, no chroma).
// Plain C++ so it also builds on a PC for testing.
#pragma once
#include <stdint.h>
#include <string.h>
#include <stdlib.h>
#include <math.h>
#include "JPEGDEC.h"

#if defined(ARDUINO) && defined(ESP32)
#include <esp32-hal-psram.h>
#define IMG_MALLOC(n) ps_malloc(n)
#else
#define IMG_MALLOC(n) malloc(n)
#endif

namespace img {

// ---------- grayscale JPEG encoder ----------
static const uint8_t ZZ[64] = {   // zigzag position -> natural (row-major) index
  0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6,
  7, 14, 21, 28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31,
  39, 46, 53, 60, 61, 54, 47, 55, 62, 63};
static const uint8_t QLUM[64] = {   // JPEG Annex K luminance table, natural order
  16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55, 14, 13, 16, 24, 40, 57, 69, 56,
  14, 17, 22, 29, 51, 87, 80, 62, 18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92,
  49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99};
static const uint8_t DC_BITS[16] = {0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0};
static const uint8_t DC_VALS[12] = {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11};
static const uint8_t AC_BITS[16] = {0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7d};
static const uint8_t AC_VALS[162] = {
  0x01, 0x02, 0x03, 0x00, 0x04, 0x11, 0x05, 0x12, 0x21, 0x31, 0x41, 0x06, 0x13, 0x51, 0x61, 0x07,
  0x22, 0x71, 0x14, 0x32, 0x81, 0x91, 0xa1, 0x08, 0x23, 0x42, 0xb1, 0xc1, 0x15, 0x52, 0xd1, 0xf0,
  0x24, 0x33, 0x62, 0x72, 0x82, 0x09, 0x0a, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x25, 0x26, 0x27, 0x28,
  0x29, 0x2a, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3a, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49,
  0x4a, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5a, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69,
  0x6a, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7a, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89,
  0x8a, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9a, 0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7,
  0xa8, 0xa9, 0xaa, 0xb2, 0xb3, 0xb4, 0xb5, 0xb6, 0xb7, 0xb8, 0xb9, 0xba, 0xc2, 0xc3, 0xc4, 0xc5,
  0xc6, 0xc7, 0xc8, 0xc9, 0xca, 0xd2, 0xd3, 0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xda, 0xe1, 0xe2,
  0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8, 0xe9, 0xea, 0xf1, 0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7, 0xf8,
  0xf9, 0xfa};

struct Huff { uint16_t code[256]; uint8_t len[256]; };

static void buildHuff(Huff &h, const uint8_t bits[16], const uint8_t *vals) {
  memset(&h, 0, sizeof h);
  uint16_t code = 0;
  int k = 0;
  for (int l = 1; l <= 16; l++) {
    for (int i = 0; i < bits[l - 1]; i++, k++) { h.code[vals[k]] = code++; h.len[vals[k]] = l; }
    code <<= 1;
  }
}

class Writer {
 public:
  Writer(uint8_t *out, size_t cap) : out_(out), cap_(cap) {}
  void byte(uint8_t b) { if (n_ < cap_) out_[n_] = b; n_++; }
  void word(uint16_t w) { byte(w >> 8); byte(w & 0xFF); }
  void bytes(const uint8_t *p, size_t n) { while (n--) byte(*p++); }
  void bits(uint32_t v, int n) {               // MSB first, with 0xFF byte stuffing
    acc_ = (acc_ << n) | (v & ((1u << n) - 1));
    nb_ += n;
    while (nb_ >= 8) {
      uint8_t b = (acc_ >> (nb_ - 8)) & 0xFF;
      byte(b);
      if (b == 0xFF) byte(0);
      nb_ -= 8;
    }
  }
  void flush() { if (nb_ > 0) bits(0x7F, 8 - nb_); }   // pad with 1s
  size_t size() const { return n_; }
  bool overflow() const { return n_ > cap_; }
 private:
  uint8_t *out_;
  size_t cap_, n_ = 0;
  uint32_t acc_ = 0;
  int nb_ = 0;
};

static void putCoef(Writer &w, const Huff &h, int sym, int v, int nbits) {
  w.bits(h.code[sym], h.len[sym]);
  if (nbits) w.bits(v < 0 ? v + (1 << nbits) - 1 : v, nbits);
}
static int nbitsOf(int v) { v = v < 0 ? -v : v; int n = 0; while (v) { n++; v >>= 1; } return n; }

// Encodes an 8-bit grayscale image. Returns the JPEG size, or 0 if it didn't fit in cap.
static size_t encodeGray(const uint8_t *px, int w, int h, int quality, uint8_t *out, size_t cap) {
  static Huff dcH, acH;
  static float cosT[8][8];
  static bool init = false;
  if (!init) {
    buildHuff(dcH, DC_BITS, DC_VALS);
    buildHuff(acH, AC_BITS, AC_VALS);
    for (int x = 0; x < 8; x++)
      for (int u = 0; u < 8; u++)
        cosT[x][u] = cosf((2 * x + 1) * u * (float)M_PI / 16) * (u ? 0.5f : 0.353553391f);
    init = true;
  }
  quality = quality < 1 ? 1 : quality > 100 ? 100 : quality;
  int s = quality < 50 ? 5000 / quality : 200 - 2 * quality;
  uint8_t q[64];
  for (int i = 0; i < 64; i++) { int t = (QLUM[i] * s + 50) / 100; q[i] = t < 1 ? 1 : t > 255 ? 255 : t; }

  Writer wr(out, cap);
  static const uint8_t jfif[] = {0xFF, 0xD8, 0xFF, 0xE0, 0, 16, 'J', 'F', 'I', 'F', 0, 1, 1, 0, 0, 1, 0, 1, 0, 0};
  wr.bytes(jfif, sizeof jfif);
  wr.word(0xFFDB); wr.word(67); wr.byte(0);
  for (int k = 0; k < 64; k++) wr.byte(q[ZZ[k]]);
  wr.word(0xFFC0); wr.word(11); wr.byte(8); wr.word(h); wr.word(w);
  wr.byte(1); wr.byte(1); wr.byte(0x11); wr.byte(0);
  wr.word(0xFFC4); wr.word(2 + 17 + 12 + 17 + 162);
  wr.byte(0x00); wr.bytes(DC_BITS, 16); wr.bytes(DC_VALS, 12);
  wr.byte(0x10); wr.bytes(AC_BITS, 16); wr.bytes(AC_VALS, 162);
  wr.word(0xFFDA); wr.word(8); wr.byte(1); wr.byte(1); wr.byte(0x00);
  wr.byte(0); wr.byte(63); wr.byte(0);

  int dcPrev = 0;
  float blk[64], tmp[64];
  for (int by = 0; by < h; by += 8)
    for (int bx = 0; bx < w; bx += 8) {
      for (int y = 0; y < 8; y++)
        for (int x = 0; x < 8; x++) {
          int sx = bx + x < w ? bx + x : w - 1, sy = by + y < h ? by + y : h - 1;   // replicate edges
          blk[y * 8 + x] = px[sy * w + sx] - 128.0f;
        }
      for (int y = 0; y < 8; y++)            // rows
        for (int u = 0; u < 8; u++) {
          float a = 0;
          for (int x = 0; x < 8; x++) a += blk[y * 8 + x] * cosT[x][u];
          tmp[y * 8 + u] = a;
        }
      int c[64];
      for (int u = 0; u < 8; u++)            // columns, then quantise
        for (int v = 0; v < 8; v++) {
          float a = 0;
          for (int y = 0; y < 8; y++) a += tmp[y * 8 + u] * cosT[y][v];
          c[v * 8 + u] = (int)lroundf(a / q[v * 8 + u]);
        }
      int d = c[0] - dcPrev;
      dcPrev = c[0];
      int nb = nbitsOf(d);
      putCoef(wr, dcH, nb, d, nb);
      int run = 0;
      for (int k = 1; k < 64; k++) {
        int v = c[ZZ[k]];
        if (!v) { run++; continue; }
        while (run >= 16) { wr.bits(acH.code[0xF0], acH.len[0xF0]); run -= 16; }
        nb = nbitsOf(v);
        putCoef(wr, acH, (run << 4) | nb, v, nb);
        run = 0;
      }
      if (run) wr.bits(acH.code[0x00], acH.len[0x00]);
    }
  wr.flush();
  wr.word(0xFFD9);
  return wr.overflow() ? 0 : wr.size();
}

// ---------- decode + crop ----------
struct Gray { uint8_t *px = nullptr; int w = 0, h = 0, stride = 0; };

struct DecodeCtx { Gray *g; int x0, y0; };   // x0,y0: offset of the buffer's (0,0) in decoder output coordinates

static int drawGray(JPEGDRAW *d) {
  DecodeCtx *c = (DecodeCtx *)d->pUser;
  const uint8_t *src = (const uint8_t *)d->pPixels;
  int y0 = d->y - c->y0;
  if (y0 >= c->g->h) return 0;                  // past the crop: stop decoding early
  for (int y = 0; y < d->iHeight; y++) {
    int ty = y0 + y;
    if (ty < 0 || ty >= c->g->h) continue;
    for (int x = 0; x < d->iWidthUsed; x++) {
      int tx = d->x - c->x0 + x;
      if (tx >= 0 && tx < c->g->w) c->g->px[ty * c->g->stride + tx] = src[y * d->iWidth + x];
    }
  }
  return 1;
}

// Box-filter resize of the w x h area at (ox, oy) in s (also handles mild upscaling by sampling).
static void resize(const Gray &s, int ox, int oy, Gray &d) {
  for (int y = 0; y < d.h; y++) {
    int y0 = (int)((int64_t)y * s.h / d.h), y1 = (int)((int64_t)(y + 1) * s.h / d.h);
    if (y1 <= y0) y1 = y0 + 1;
    for (int x = 0; x < d.w; x++) {
      int x0 = (int)((int64_t)x * s.w / d.w), x1 = (int)((int64_t)(x + 1) * s.w / d.w);
      if (x1 <= x0) x1 = x0 + 1;
      uint32_t sum = 0;
      for (int yy = y0; yy < y1; yy++)
        for (int xx = x0; xx < x1; xx++) sum += s.px[(oy + yy) * s.stride + ox + xx];
      d.px[y * d.w + x] = sum / ((y1 - y0) * (x1 - x0));
    }
  }
}

struct Request { int x = 0, y = 0, w = 0, h = 0; int out = 160; int quality = 35; };  // w=0: whole frame
struct Result {
  int err = 0;              // 0 ok, else one of the codes below
  int srcW = 0, srcH = 0;   // full image size
  int x = 0, y = 0, w = 0, h = 0;   // crop actually used (full-image pixels)
  int outW = 0, outH = 0;
  size_t bytes = 0;
  uint32_t msDecode = 0, msEncode = 0;
  int mean = -1;            // average brightness of the sent image, 0-255
};
enum { E_OK = 0, E_DECODE, E_MEMORY, E_RECT, E_TOOBIG };
static const char *errText(int e) {
  static const char *t[] = {"ok", "decode failed", "out of memory", "bad crop", "image too big, lower q"};
  return t[e];
}

// out must hold outCap bytes. clockMs is millis() or a PC equivalent, for timing.
static Result cropToJpeg(uint8_t *jpg, size_t len, Request rq, uint8_t *out, size_t outCap,
                         uint32_t (*clockMs)()) {
  static JPEGDEC dec;      // ~20 KB of state: keep it out of the stack
  Result r;
  uint32_t t0 = clockMs();
  if (!dec.openRAM(jpg, (int)len, drawGray)) { r.err = E_DECODE; return r; }
  r.srcW = dec.getWidth();
  r.srcH = dec.getHeight();
  bool whole = rq.w <= 0 || rq.h <= 0;
  if (whole) { rq.x = rq.y = 0; rq.w = r.srcW; rq.h = r.srcH; }
  if (rq.x < 0 || rq.y < 0 || rq.w < 8 || rq.h < 8 || rq.x + rq.w > r.srcW || rq.y + rq.h > r.srcH) {
    dec.close(); r.err = E_RECT; return r;
  }
  r.x = rq.x; r.y = rq.y; r.w = rq.w; r.h = rq.h;
  int side = rq.out < 16 ? 16 : rq.out > 320 ? 320 : rq.out;
  if (rq.w >= rq.h) { r.outW = side; r.outH = (int)lroundf((float)side * rq.h / rq.w); }
  else              { r.outH = side; r.outW = (int)lroundf((float)side * rq.w / rq.h); }
  if (r.outW < 8) r.outW = 8;
  if (r.outH < 8) r.outH = 8;

  Gray g;          // decoded pixels; the crop starts at (offX, offY) inside it
  int offX = 0, offY = 0;
  int ok;
  dec.setPixelType(EIGHT_BIT_GRAYSCALE);
  if (whole) {
    // Whole frame (aiming preview): let the decoder downscale by up to 8x on the fly.
    int scale = 1;
    while (scale < 8 && rq.w / (scale * 2) >= r.outW && rq.h / (scale * 2) >= r.outH) scale *= 2;
    int opt = scale == 2 ? JPEG_SCALE_HALF : scale == 4 ? JPEG_SCALE_QUARTER : scale == 8 ? JPEG_SCALE_EIGHTH : 0;
    g.w = g.stride = (r.srcW + scale - 1) / scale;
    g.h = (r.srcH + scale - 1) / scale;
    g.px = (uint8_t *)IMG_MALLOC((size_t)g.w * g.h);
    if (!g.px) { dec.close(); r.err = E_MEMORY; return r; }
    memset(g.px, 128, (size_t)g.w * g.h);
    DecodeCtx ctx{&g, 0, 0};
    dec.setUserPointer(&ctx);
    ok = dec.decode(0, 0, opt);
  } else {
    // Crop: the decoder skips the IDCT for everything outside its crop window and writes the
    // window straight into our buffer. Two JPEGDEC 1.8.5 quirks, found by testing on a PC:
    //  - a window that ends before the right edge of the image gets corrupted, so the window
    //    always runs to the right edge (MCU-aligned) and we take our crop out of it;
    //  - a window reaching the last partial MCU row is mis-sized, so crops stay above it.
    int W16 = r.srcW & ~15, H16 = r.srcH & ~15;
    if (rq.w > W16 || rq.h > H16) { dec.close(); r.err = E_RECT; return r; }
    if (rq.x + rq.w > W16) rq.x = W16 - rq.w;   // nudge into the decodable area
    if (rq.y + rq.h > H16) rq.y = H16 - rq.h;
    r.x = rq.x; r.y = rq.y;
    int x0 = rq.x & ~15, y0 = rq.y & ~15, y1 = (rq.y + rq.h + 15) & ~15;
    dec.setCropArea(x0, y0, W16 - x0, y1 - y0);
    int cx, cy, cw, ch;
    dec.getCropArea(&cx, &cy, &cw, &ch);
    g.w = rq.w; g.h = rq.h; g.stride = cw;
    offX = rq.x - cx; offY = rq.y - cy;
    size_t n = (size_t)cw * (ch + 16) + 64;          // margin: the decoder can overrun by an MCU row
    g.px = (uint8_t *)IMG_MALLOC(n);
    if (!g.px) { dec.close(); r.err = E_MEMORY; return r; }
    dec.setFramebuffer(g.px);
    ok = dec.decode(0, 0, 0);
  }
  int lastErr = dec.getLastError();
  dec.close();
  if (!ok && lastErr != JPEG_SUCCESS) { free(g.px); r.err = E_DECODE; return r; }
  r.msDecode = clockMs() - t0;

  t0 = clockMs();
  Gray o;
  o.w = o.stride = r.outW; o.h = r.outH;
  o.px = (uint8_t *)IMG_MALLOC((size_t)o.w * o.h);
  if (!o.px) { free(g.px); r.err = E_MEMORY; return r; }
  resize(g, offX, offY, o);
  free(g.px);
  uint64_t sum = 0;
  for (int i = 0; i < o.w * o.h; i++) sum += o.px[i];
  r.mean = (int)(sum / ((uint64_t)o.w * o.h));
  r.bytes = encodeGray(o.px, o.w, o.h, rq.quality, out, outCap);
  free(o.px);
  r.msEncode = clockMs() - t0;
  if (!r.bytes) r.err = E_TOOBIG;
  return r;
}

}  // namespace img
