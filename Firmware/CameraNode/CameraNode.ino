/*
 * SeeMore camera node: pan/tilt + camera control over LoRa (JSON).
 * Board: Heltec WiFi LoRa 32 (V4 R8). Libraries: ArduinoJson (v7), AccelStepper, JPEGDEC.
 * Radio: 915 MHz, SF7, 500 kHz, CR 4/5 (must match BaseStation).
 * Pin map: pins.h (Test 1, direct drive).
 */

#include "LoRaWan_APP.h"
#include "Arduino.h"
#include <SPI.h>
#include <ArduinoJson.h>
#include <AccelStepper.h>
#include <SeeMoreSecure.h>
#include <SeeMoreProvision.h>
#include "arducam.h"
#include "pins.h"
#include "camprobe.h"
#include "imgpipe.h"
#include "camdiag.h"

#define RF_FREQUENCY               915000000
#define TX_OUTPUT_POWER            14
#define LORA_BANDWIDTH             2      // 0 = 125 kHz, 1 = 250 kHz, 2 = 500 kHz
#define LORA_SPREADING_FACTOR      7
#define LORA_CODINGRATE            1
#define LORA_PREAMBLE_LENGTH       8
#define LORA_SYMBOL_TIMEOUT        0
#define LORA_FIX_LENGTH_PAYLOAD_ON false
#define LORA_IQ_INVERSION_ON       false

// 28BYJ-48 half-steps per motor shaft turn, and CAD v4.1 gearing
const float HALF_STEPS_PER_REV = 64 * 63.68395f;
const float PAN_RATIO  = 184.0f / 16.0f;
const float TILT_RATIO = 48.0f / 16.0f;
const float PAN_LIMIT  = 170;   // degrees, output shaft
const float TILT_LIMIT = 60;
const float ACCEL      = 1500;  // half-steps/s^2
float maxSpeed         = 800;   // half-steps/s

struct Axis {
  AccelStepper m;
  float stepsPerDeg, limit;
  Axis(const int p[4], float ratio, float lim)
    : m(AccelStepper::HALF4WIRE, p[0], p[2], p[1], p[3], false),
      stepsPerDeg(HALF_STEPS_PER_REV * ratio / 360.0f), limit(lim) {}
  float deg() { return m.currentPosition() / stepsPerDeg; }
  bool moveTo(float d) {
    bool clipped = fabsf(d) > limit;
    d = constrain(d, -limit, limit);
    m.enableOutputs();
    m.moveTo(lroundf(d * stepsPerDeg));
    return clipped;
  }
};

Axis pan(PAN_PINS, PAN_RATIO, PAN_LIMIT);
Axis tilt(TILT_PINS, TILT_RATIO, TILT_LIMIT);
bool moving = false;
int moveId = -1;

SPIClass camSPI(HSPI);   // global SPI belongs to the LoRa radio
ArducamMega camTele(camSPI, PIN_CAM_TELE_CS);
ArducamMega camWide(camSPI, PIN_CAM_WIDE_CS);

static RadioEvents_t RadioEvents;
SeeMoreSecure secureLink;
SeeMoreProvision provision;
uint8_t receivedFrame[SeeMoreSecure::MaxFrame], outgoingFrame[SeeMoreSecure::MaxFrame];
uint16_t receivedSize = 0;
uint32_t sessionGeneration = 0, lastRadioRx = 0;
bool sessionEncrypted = true, bootAnnounced = false, notifyMotionDone = false;
bool txBusy = false, rxOn = false;

// This application payload is carried inside the authenticated radio frame.
const uint8_t IMG_MAGIC = 0xA5;
const int IMG_HDR = 6, IMG_CHUNK = SeeMoreSecure::MaxPlain - IMG_HDR;
const size_t IMG_MAX = 32768;
struct {
  uint8_t *buf = nullptr;              // the last image, kept for resends
  size_t len = 0;
  uint8_t id = 0;
  uint16_t total = 0, remaining = 0, next = 0;
  uint8_t pending[IMG_MAX / IMG_CHUNK + 1];
} img_;
uint32_t lastTxDone = 0;

String txQueue[6];
int qHead = 0, qLen = 0;

void queueTx(const String &s) {
  if (qLen == 6) { qHead = (qHead + 1) % 6; qLen--; }   // drop oldest
  txQueue[(qHead + qLen) % 6] = s;
  qLen++;
}

void sendFrame(size_t length) {
  txBusy = true;
  rxOn = false;
  Radio.Send(outgoingFrame, length);
}

bool sendPayload(const uint8_t *payload, size_t length) {
  size_t frameLength = secureLink.seal(payload, length, outgoingFrame);
  if (!frameLength) return false;
  sendFrame(frameLength);
  return true;
}

int limitsMv() { return PIN_LIMITS < 0 ? -1 : analogReadMilliVolts(PIN_LIMITS); }

const char *limitsState(int mv) {
  if (mv < 0) return "none";
  if (mv > LIMIT_OPEN_MV) return "open";
  if (mv < LIMIT_PAN_MV) return "pan";
  return "tilt";
}

void addPose(JsonDocument &d) {
  d["pan"] = roundf(pan.deg() * 10) / 10;
  d["tilt"] = roundf(tilt.deg() * 10) / 10;
  d["busy"] = moving;
}

bool send(JsonDocument &d) {
  if (!secureLink.ready()) return false;
  if (measureJson(d) > SeeMoreSecure::MaxPlain) {
    JsonDocument error;
    if (d["id"].is<int>()) error["id"] = d["id"].as<int>();
    error["ok"] = false;
    error["err"] = "reply too long";
    String message;
    serializeJson(error, message);
    queueTx(message);
    return false;
  }
  String s;
  serializeJson(d, s);
  Serial.println("< " + s);
  queueTx(s);
  return true;
}

void reply(int id, bool ok, const char *err = nullptr) {
  JsonDocument d;
  if (id >= 0) d["id"] = id;
  d["ok"] = ok;
  if (err) d["err"] = err;
  addPose(d);
  send(d);
}

void snap(int id, const char *which, const char *res) {
  bool tele = strcmp(which, "wide") != 0;
  ArducamMega &cam = tele ? camTele : camWide;
  if (!cam.ok()) return reply(id, false, "camera not found");
  if (moving) return reply(id, false, "busy");

  uint32_t t0 = millis();
  bool jpeg;
  uint32_t len = cam.capture(res, jpeg);

  JsonDocument d;
  if (id >= 0) d["id"] = id;
  d["ok"] = len > 2 && jpeg;
  d["cam"] = tele ? "tele" : "wide";
  d["res"] = res;
  d["bytes"] = len;
  d["ms"] = millis() - t0;
  send(d);
}

static uint32_t nowMs() { return millis(); }

void markAll(bool on) {
  memset(img_.pending, on, img_.total);
  img_.remaining = on ? img_.total : 0;
  img_.next = 0;
}

// {"cmd":"img","cam":"tele","res":"5MP","x":..,"y":..,"w":..,"h":..,"out":160,"q":35}
// x/y/w/h: crop in full-image pixels (leave out for the whole frame). out: longest side of the
// sent image, 16-320. q: JPEG quality 1-100. Replies, then sends the JPEG as binary packets.
// Camera recovery. A camera that resets itself (for example on a supply dip) goes back to its
// default settings, while the driver still thinks the last resolution is set, so later frames
// fail or come out wrong. When a capture fails or comes back black, reset the camera, let its
// exposure settle for a few frames, and try once more.
const int DARK_MEAN = 2;               // average brightness at or below this = black frame
const int SETTLE_SHOTS = 3;            // frames thrown away after a camera reset
const uint32_t REDETECT_MS = 20000;    // how often status may re-check a missing camera
const uint32_t MAX_JPEG = 3u << 20;     // a 5 MP JPEG is well under this; bigger = garbage length
uint32_t lastRedetect = 0;
uint16_t camRecoveries = 0;            // reported in status, to see how often this happens

bool recoverCamera(ArducamMega &cam, const char *name) {
  uint8_t id = cam.begin(800);
  camRecoveries++;
  Serial.printf("camera %s reset for recovery: id 0x%02X\n", name, id);
  return id != 0;
}

// Quick re-check of cameras that weren't found, at most every REDETECT_MS.
void redetectCameras() {
  if (millis() - lastRedetect < REDETECT_MS) return;
  lastRedetect = millis();
  if (!camTele.ok()) Serial.printf("tele camera re-check: 0x%02X\n", camTele.begin(400));
  if (!camWide.ok()) Serial.printf("wide camera re-check: 0x%02X\n", camWide.begin(400));
}

void takeImage(int id, JsonDocument &in) {
  bool tele = strcmp(in["cam"] | "tele", "wide") != 0;
  ArducamMega &cam = tele ? camTele : camWide;
  const char *name = tele ? "tele" : "wide";
  if (!cam.ok() && !cam.begin(400)) return reply(id, false, "camera not found");
  if (moving) return reply(id, false, "busy");
  const char *res = in["res"] | "5MP";
  img::Request rq;
  rq.x = in["x"] | 0;
  rq.y = in["y"] | 0;
  rq.w = in["w"] | 0;
  rq.h = in["h"] | 0;
  rq.out = in["out"] | 160;
  rq.quality = in["q"] | 35;

  if (!img_.buf) img_.buf = (uint8_t *)IMG_MALLOC(IMG_MAX);
  if (!img_.buf) return reply(id, false, "out of memory");

  markAll(false);                      // the old image is about to be overwritten
  img::Result r;
  uint32_t full = 0, tCap = 0, tRead = 0;
  const char *fail = nullptr;
  bool retried = false;
  int expW, expH;
  ArducamMega::resSize(res, expW, expH);
  for (int attempt = 0; attempt < 2; attempt++) {
    if (attempt) {
      Serial.printf("img: %s camera %s, recovering\n", name, fail);
      if (!recoverCamera(cam, name)) { img_.total = 0; return reply(id, false, "camera not found"); }
      retried = true;
    }
    fail = nullptr;
    uint32_t t0 = millis();
    full = cam.captureToFifo(res, 5000, attempt ? SETTLE_SHOTS : 1);
    tCap = millis() - t0;
    if (full < 2) { fail = "capture failed"; continue; }
    if (full > MAX_JPEG) { fail = "bad length from camera"; continue; }
    uint8_t *jpg = (uint8_t *)IMG_MALLOC(full + 16);
    if (!jpg) { fail = "out of memory"; continue; }
    t0 = millis();
    cam.readFifo(jpg, full);
    tRead = millis() - t0;
    diag::printJpeg(name, jpg, full);
    if (jpg[0] != 0xFF || jpg[1] != 0xD8) { free(jpg); fail = "bad jpeg from camera"; continue; }
    r = img::cropToJpeg(jpg, full, rq, img_.buf, IMG_MAX, nowMs);
    free(jpg);
    Serial.printf("img: full %u B, crop %d,%d %dx%d -> %dx%d, %u B, mean %d, cap %u read %u dec %u enc %u ms\n",
                  (unsigned)full, r.x, r.y, r.w, r.h, r.outW, r.outH, (unsigned)r.bytes, r.mean,
                  tCap, tRead, r.msDecode, r.msEncode);
    if (r.err == img::E_DECODE) { fail = "decode failed"; continue; }
    // Wrong frame size = the camera lost its settings. Reset and retry once; if a reset camera
    // still disagrees, send what it gives (with "src") rather than failing every capture.
    if (r.srcW && (r.srcW != expW || r.srcH != expH) && !attempt) { fail = "wrong resolution"; continue; }
    if (r.err) { img_.total = 0; return reply(id, false, img::errText(r.err)); }   // request problem, not the camera
    if (r.mean <= DARK_MEAN && !attempt) { fail = "black frame"; continue; }       // retry once; a real dark scene is still sent
    break;
  }
  if (fail) { img_.total = 0; return reply(id, false, fail); }

  img_.id++;
  img_.len = r.bytes;
  img_.total = (r.bytes + IMG_CHUNK - 1) / IMG_CHUNK;

  JsonDocument d;
  if (id >= 0) d["id"] = id;
  d["ok"] = true;
  d["img"] = img_.id;
  d["cam"] = tele ? "tele" : "wide";
  d["res"] = res;
  d["full"] = full;
  JsonArray c = d["crop"].to<JsonArray>();
  c.add(r.x); c.add(r.y); c.add(r.w); c.add(r.h);
  d["w"] = r.outW;
  d["h"] = r.outH;
  d["q"] = rq.quality;
  d["bytes"] = r.bytes;
  d["pkts"] = img_.total;
  JsonArray ms = d["ms"].to<JsonArray>();
  ms.add(tCap); ms.add(tRead); ms.add(r.msDecode); ms.add(r.msEncode);
  if (retried) d["retried"] = true;
  if (r.mean <= DARK_MEAN) d["dark"] = true;
  if (r.srcW != expW || r.srcH != expH) { JsonArray src = d["src"].to<JsonArray>(); src.add(r.srcW); src.add(r.srcH); }
  if (send(d)) markAll(true);
  else img_.total = 0;
}

// {"cmd":"resend","img":N,"seq":[3,7]}: send those packets again (all of them if seq is left out).
// The base station sends this by itself when packets go missing. No reply, to save airtime.
void resend(int id, JsonDocument &in) {
  if (!img_.total || (in["img"] | -1) != img_.id) return reply(id, false, "image gone");
  JsonArray seq = in["seq"].as<JsonArray>();
  if (seq.isNull()) return markAll(true);
  for (int s : seq)
    if (s >= 0 && s < img_.total && !img_.pending[s]) { img_.pending[s] = 1; img_.remaining++; }
}

void sendChunk() {
  static uint8_t pkt[SeeMoreSecure::MaxPlain];
  while (!img_.pending[img_.next]) img_.next = (img_.next + 1) % img_.total;
  uint16_t s = img_.next;
  size_t off = (size_t)s * IMG_CHUNK;
  size_t n = min((size_t)IMG_CHUNK, img_.len - off);
  pkt[0] = IMG_MAGIC;
  pkt[1] = img_.id;
  pkt[2] = s & 0xFF; pkt[3] = s >> 8;
  pkt[4] = img_.total & 0xFF; pkt[5] = img_.total >> 8;
  memcpy(pkt + IMG_HDR, img_.buf + off, n);
  if (sendPayload(pkt, IMG_HDR + n)) {
    img_.pending[s] = 0;
    img_.remaining--;
  }
}

void handle(const char *msg) {
  Serial.printf("> %s\n", msg);
  JsonDocument in;
  if (deserializeJson(in, msg)) return reply(-1, false, "bad json");

  int id = in["id"] | -1;
  const char *cmd = in["cmd"] | "";

  if (!strcmp(cmd, "ping")) {
    JsonDocument d;
    if (id >= 0) d["id"] = id;
    d["ok"] = true;
    d["ms"] = millis();
    send(d);
  } else if (!strcmp(cmd, "status")) {
    JsonDocument d;
    if (id >= 0) d["id"] = id;
    d["ok"] = true;
    addPose(d);
    int mv = limitsMv();
    d["lim"] = limitsState(mv);
    d["limMv"] = mv;
    redetectCameras();
    d["tele"] = camTele.ok();
    d["wide"] = camWide.ok();
    d["speed"] = maxSpeed;
    d["camResets"] = camRecoveries;
    d["enc"] = secureLink.encrypted();
    send(d);
  } else if (!strcmp(cmd, "move") || !strcmp(cmd, "jog")) {
    bool rel = cmd[0] == 'j';
    bool clipped = false;
    if (in["pan"].is<float>())  clipped |= pan.moveTo((rel ? pan.deg() : 0) + in["pan"].as<float>());
    if (in["tilt"].is<float>()) clipped |= tilt.moveTo((rel ? tilt.deg() : 0) + in["tilt"].as<float>());
    moving = true;
    notifyMotionDone = true;
    moveId = id;
    reply(id, true, clipped ? "clipped to soft limit" : nullptr);
  } else if (!strcmp(cmd, "stop")) {
    pan.m.stop();
    tilt.m.stop();
    reply(id, true);
  } else if (!strcmp(cmd, "zero")) {
    if (moving) return reply(id, false, "busy");
    pan.m.setCurrentPosition(0);
    tilt.m.setCurrentPosition(0);
    reply(id, true);
  } else if (!strcmp(cmd, "speed")) {
    maxSpeed = constrain(in["v"] | maxSpeed, 100.0f, 1000.0f);
    pan.m.setMaxSpeed(maxSpeed);
    tilt.m.setMaxSpeed(maxSpeed);
    reply(id, true);
  } else if (!strcmp(cmd, "release")) {
    pan.m.disableOutputs();
    tilt.m.disableOutputs();
    reply(id, true);
  } else if (!strcmp(cmd, "snap")) {
    snap(id, in["cam"] | "tele", in["res"] | "VGA");
  } else if (!strcmp(cmd, "img")) {
    takeImage(id, in);
  } else if (!strcmp(cmd, "resend")) {
    resend(id, in);
  } else {
    reply(id, false, "unknown cmd");
  }
}

void OnRxDone(uint8_t *payload, uint16_t size, int16_t rssi, int8_t snr) {
  rxOn = false;
  lastRadioRx = millis();
  if (!size || size > sizeof receivedFrame || receivedSize) return;
  memcpy(receivedFrame, payload, size);
  receivedSize = size;
}

void updateSession() {
  bool newSession = sessionGeneration != secureLink.generation();
  if (!newSession && sessionEncrypted == secureLink.encrypted()) return;
  sessionGeneration = secureLink.generation();
  sessionEncrypted = secureLink.encrypted();
  // Discard transport state from the previous session or confidentiality mode.
  qHead = qLen = 0;
  img_.total = img_.remaining = 0;
  if (newSession && moving) {
    pan.m.stop();
    tilt.m.stop();
    notifyMotionDone = false;
  }
}

void processReceived() {
  if (!receivedSize) return;
  uint8_t plain[SeeMoreSecure::MaxPlain + 1];
  size_t length = 0;
  auto result = secureLink.receive(receivedFrame, receivedSize, plain, length);
  receivedSize = 0;
  updateSession();
  if (result != SeeMoreSecure::Result::Data || !length || length > SeeMoreSecure::MaxPlain ||
      plain[0] != '{' || memchr(plain, 0, length)) return;
  plain[length] = 0;
  handle((const char *)plain);
}

void OnTxDone(void) { txBusy = false; lastTxDone = millis(); }
void OnTxTimeout(void) { Radio.Sleep(); txBusy = false; }
void OnRxTimeout(void) { rxOn = false; }
void OnRxError(void) { rxOn = false; }

void setup() {
  for (int p : PAN_PINS)  { pinMode(p, OUTPUT); digitalWrite(p, LOW); }
  for (int p : TILT_PINS) { pinMode(p, OUTPUT); digitalWrite(p, LOW); }
  pinMode(PIN_CAM_TELE_CS, OUTPUT); digitalWrite(PIN_CAM_TELE_CS, HIGH);
  pinMode(PIN_CAM_WIDE_CS, OUTPUT); digitalWrite(PIN_CAM_WIDE_CS, HIGH);

  Serial.begin(115200);
  Mcu.begin(HELTEC_BOARD, SLOW_CLK_TPYE);
  if (!secureLink.begin(SeeMoreSecure::Role::Camera)) Serial.println("! secure storage unavailable");

  pinMode(PIN_VEXT, OUTPUT);
  digitalWrite(PIN_VEXT, VEXT_ON);
  delay(100);

#if CAM_PROBE
  pinMode(PIN_VEXT, OUTPUT);
  digitalWrite(PIN_VEXT, VEXT_ON);
  delay(500);
  while (true) { probe::run(); delay(6000); }
#endif
  if (PIN_LIMITS >= 0) analogSetPinAttenuation(PIN_LIMITS, ADC_11db);

  for (Axis *a : {&pan, &tilt}) {
    a->m.setMaxSpeed(maxSpeed);
    a->m.setAcceleration(ACCEL);
  }

  camSPI.begin(PIN_SPI_SCK, PIN_SPI_MISO, PIN_SPI_MOSI);
  uint8_t tid = camTele.begin(), wid = camWide.begin();
  Serial.printf("tele camera 0x%02X, wide camera 0x%02X (0 = not found)\n", tid, wid);
  Serial.printf("raw reads  tele: state 0x%02X id 0x%02X   wide: state 0x%02X id 0x%02X\n",
                camTele.peek(0x44), camTele.peek(0x40), camWide.peek(0x44), camWide.peek(0x40));

  RadioEvents.RxDone = OnRxDone;
  RadioEvents.TxDone = OnTxDone;
  RadioEvents.TxTimeout = OnTxTimeout;
  RadioEvents.RxTimeout = OnRxTimeout;
  RadioEvents.RxError = OnRxError;
  Radio.Init(&RadioEvents);
  Radio.SetChannel(RF_FREQUENCY);
  Radio.SetTxConfig(MODEM_LORA, TX_OUTPUT_POWER, 0, LORA_BANDWIDTH,
                    LORA_SPREADING_FACTOR, LORA_CODINGRATE,
                    LORA_PREAMBLE_LENGTH, LORA_FIX_LENGTH_PAYLOAD_ON,
                    true, 0, 0, LORA_IQ_INVERSION_ON, 3000);
  Radio.SetRxConfig(MODEM_LORA, LORA_BANDWIDTH, LORA_SPREADING_FACTOR,
                    LORA_CODINGRATE, 0, LORA_PREAMBLE_LENGTH,
                    LORA_SYMBOL_TIMEOUT, LORA_FIX_LENGTH_PAYLOAD_ON,
                    0, true, 0, 0, LORA_IQ_INVERSION_ON, true);

}

void loop() {
  Radio.IrqProcess();
  char unused[SeeMoreSecure::MaxPlain + 1];
  if (provision.poll(secureLink, "camera", unused, sizeof unused)) diag::command(unused);   // USB "diag ..." lines
  updateSession();
  processReceived();

  pan.m.run();
  tilt.m.run();

  if (moving && pan.m.distanceToGo() == 0 && tilt.m.distanceToGo() == 0) {
    moving = false;
    pan.m.disableOutputs();
    tilt.m.disableOutputs();
    JsonDocument d;
    d["evt"] = "done";
    if (moveId >= 0) d["id"] = moveId;
    addPose(d);
    d["lim"] = limitsState(limitsMv());
    if (notifyMotionDone) send(d);
    notifyMotionDone = false;
  }

  if (secureLink.ready() && !bootAnnounced) {
    JsonDocument d;
    d["evt"] = "boot";
    d["tele"] = camTele.ok();
    d["wide"] = camWide.ok();
    bootAnnounced = send(d);
  }

  // The base needs time to return to RX after sending its request.
  const uint32_t now = millis();
  if (!txBusy && now - lastRadioRx >= 18 && now - lastTxDone >= 8) {
    size_t length = secureLink.poll(now, outgoingFrame);
    updateSession();
    if (length) sendFrame(length);
    else if (secureLink.ready() && qLen > 0) {
      String &s = txQueue[qHead];
      if (sendPayload((const uint8_t *)s.c_str(), s.length())) {
        qHead = (qHead + 1) % 6;
        qLen--;
      }
    } else if (secureLink.ready() && img_.remaining > 0) sendChunk();
  }
  if (!txBusy && !rxOn) {
    rxOn = true;
    Radio.Rx(0);
  }
}
