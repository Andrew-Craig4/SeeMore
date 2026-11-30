/*
 * SeeMore base station: Serial <-> LoRa bridge for JSON commands, plus image reassembly.
 * Type a JSON line (e.g. {"id":1,"cmd":"move","pan":30}) and press Enter.
 * Replies from the camera node print as:  < {json}  (rssi X, snr Y)
 * Images (sent after an "img" command) arrive as binary packets. The base station collects them,
 * asks the camera to resend any that went missing, then prints one line:
 *   < {"evt":"img","img":N,"ok":true,"bytes":B,"pkts":P,"resent":R,"ms":T,"jpg":"<base64 JPEG>"}  (rssi X, snr Y)
 * Use tools/seemore_term.py to save those images as .jpg files.
 * Board: Heltec WiFi LoRa 32 (V4 R8). Serial: 115200, line ending "Newline".
 * Radio: authenticated SeeMore frames, 915 MHz, SF7, 500 kHz, CR 4/5 (must match CameraNode).
 */

#include "LoRaWan_APP.h"
#include "Arduino.h"
#include <ArduinoJson.h>
#include <SeeMoreSecure.h>
#include <SeeMoreProvision.h>

#define RF_FREQUENCY               915000000
#define TX_OUTPUT_POWER            14
#define LORA_BANDWIDTH             2      // 0 = 125 kHz, 1 = 250 kHz, 2 = 500 kHz
#define LORA_SPREADING_FACTOR      7
#define LORA_CODINGRATE            1
#define LORA_PREAMBLE_LENGTH       8
#define LORA_SYMBOL_TIMEOUT        0
#define LORA_FIX_LENGTH_PAYLOAD_ON false
#define LORA_IQ_INVERSION_ON       false

const uint8_t IMG_MAGIC = 0xA5;
const int IMG_HDR = 6, IMG_CHUNK = SeeMoreSecure::MaxPlain - IMG_HDR;
const size_t IMG_MAX_BYTES = 32768;
const int IMG_MAX_PKTS = (IMG_MAX_BYTES + IMG_CHUNK - 1) / IMG_CHUNK;
const uint32_t PKT_MS = 105;       // airtime of one full packet at SF7/500 kHz, plus the camera's gap
const uint32_t IMG_GAP_MS = 300;   // extra quiet time before asking for missing packets
const int IMG_MAX_ROUNDS = 8;

static RadioEvents_t RadioEvents;
SeeMoreSecure secureLink;
SeeMoreProvision provision;
uint8_t receivedFrame[SeeMoreSecure::MaxFrame], outgoingFrame[SeeMoreSecure::MaxFrame];
uint16_t receivedSize = 0;
int16_t receivedRssi = 0;
int8_t receivedSnr = 0;
char pendingCommand[SeeMoreSecure::MaxPlain + 1] = {};
uint32_t sessionGeneration = 0, lastRadioRx = 0, lastRadioTx = 0;
bool sessionEncrypted = true;
bool txBusy = false, rxOn = false;
int16_t lastRssi = 0;
int8_t lastSnr = 0;

struct {
  bool active = false;
  uint8_t id = 0;
  uint16_t total = 0, have = 0, lastLen = 0;
  uint8_t *buf = nullptr, *got = nullptr;
  uint32_t startMs = 0, lastMs = 0, deadline = 0;   // deadline: when this round's packets should all be in
  uint8_t rounds = 0;
  uint16_t resent = 0;
} rx_;

void sendFrame(size_t length) {
  txBusy = true;
  rxOn = false;
  Radio.Send(outgoingFrame, length);
}

bool sendJson(const char *json) {
  size_t length = secureLink.seal((const uint8_t *)json, strlen(json), outgoingFrame);
  if (!length) return false;
  sendFrame(length);
  return true;
}

void freeImage() {
  free(rx_.buf);
  free(rx_.got);
  rx_.buf = rx_.got = nullptr;
  rx_.active = false;
}

void printBase64(const uint8_t *p, size_t n) {
  static const char T[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  char out[4 * 64 + 1];
  size_t o = 0;
  for (size_t i = 0; i < n; i += 3) {
    uint32_t v = p[i] << 16 | (i + 1 < n ? p[i + 1] << 8 : 0) | (i + 2 < n ? p[i + 2] : 0);
    out[o++] = T[v >> 18 & 63];
    out[o++] = T[v >> 12 & 63];
    out[o++] = i + 1 < n ? T[v >> 6 & 63] : '=';
    out[o++] = i + 2 < n ? T[v & 63] : '=';
    if (o == sizeof out - 1) { out[o] = 0; Serial.print(out); o = 0; }
  }
  out[o] = 0;
  Serial.print(out);
}

void finishImage(bool ok) {
  uint32_t ms = millis() - rx_.startMs;
  if (ok) {
    size_t bytes = (size_t)(rx_.total - 1) * IMG_CHUNK + rx_.lastLen;
    Serial.printf("< {\"evt\":\"img\",\"img\":%u,\"ok\":true,\"bytes\":%u,\"pkts\":%u,\"resent\":%u,\"ms\":%u,\"jpg\":\"",
                  rx_.id, (unsigned)bytes, rx_.total, rx_.resent, (unsigned)ms);
    printBase64(rx_.buf, bytes);
    Serial.printf("\"}  (rssi %d, snr %d)\n", lastRssi, lastSnr);
  } else {
    Serial.printf("< {\"evt\":\"img\",\"img\":%u,\"ok\":false,\"err\":\"incomplete\",\"have\":%u,\"pkts\":%u,\"ms\":%u}  (rssi %d, snr %d)\n",
                  rx_.id, rx_.have, rx_.total, (unsigned)ms, lastRssi, lastSnr);
  }
  freeImage();
}

void onChunk(const uint8_t *p, uint16_t size) {
  uint8_t id = p[1];
  uint16_t seq = p[2] | p[3] << 8, total = p[4] | p[5] << 8;
  if (total == 0 || total > IMG_MAX_PKTS || seq >= total) return;
  uint16_t n = size - IMG_HDR;
  if (!n || n > IMG_CHUNK || (seq + 1 < total && n != IMG_CHUNK) ||
      (size_t)seq * IMG_CHUNK + n > IMG_MAX_BYTES) return;
  if (rx_.active && (id != rx_.id || total != rx_.total)) finishImage(false);   // a newer image started
  if (!rx_.active) {
    rx_.buf = (uint8_t *)malloc((size_t)total * IMG_CHUNK);
    rx_.got = (uint8_t *)calloc(total, 1);
    if (!rx_.buf || !rx_.got) { freeImage(); Serial.println("! out of memory for image"); return; }
    rx_.active = true;
    rx_.id = id;
    rx_.total = total;
    rx_.have = rx_.rounds = rx_.resent = 0;
    rx_.lastLen = IMG_CHUNK;
    rx_.startMs = millis();
    // The camera sends packets in order, so the rest of the first round takes about this long:
    rx_.deadline = millis() + (uint32_t)(total - 1 - seq) * PKT_MS + IMG_GAP_MS;
  }
  rx_.lastMs = millis();
  if ((int32_t)(rx_.deadline - (rx_.lastMs + IMG_GAP_MS)) < 0) rx_.deadline = rx_.lastMs + IMG_GAP_MS;
  if (rx_.got[seq]) return;
  memcpy(rx_.buf + (size_t)seq * IMG_CHUNK, p + IMG_HDR, n);
  if (seq == total - 1) rx_.lastLen = n;
  rx_.got[seq] = 1;
  rx_.have++;
}

// After a quiet gap, ask the camera for whatever is still missing (up to 40 packets per request).
void checkImage() {
  if (!rx_.active) return;
  if (rx_.have == rx_.total) return finishImage(true);
  if (txBusy || (int32_t)(millis() - rx_.deadline) < 0) return;   // camera may still be sending
  if (rx_.rounds >= IMG_MAX_ROUNDS) return finishImage(false);
  static char req[SeeMoreSecure::MaxPlain + 1];
  int n = snprintf(req, sizeof req, "{\"cmd\":\"resend\",\"img\":%u,\"seq\":[", rx_.id);
  int listed = 0;
  for (uint16_t s = 0; s < rx_.total && listed < 40; s++) {
    if (rx_.got[s]) continue;
    const int wrote = snprintf(req + n, sizeof req - n, "%s%u", listed ? "," : "", s);
    if (wrote < 0 || n + wrote + 2 >= (int)sizeof req) break;
    n += wrote;
    listed++;
  }
  snprintf(req + n, sizeof req - n, "]}");
  if (!sendJson(req)) return;
  rx_.rounds++;
  rx_.resent += listed;
  rx_.deadline = millis() + 40 + listed * PKT_MS + IMG_GAP_MS;   // request airtime + the resent packets
  Serial.printf("> %s  (auto)\n", req);
}

void OnRxDone(uint8_t *payload, uint16_t size, int16_t rssi, int8_t snr) {
  rxOn = false;
  lastRadioRx = millis();
  if (!size || size > sizeof receivedFrame || receivedSize) return;
  memcpy(receivedFrame, payload, size);
  receivedRssi = rssi;
  receivedSnr = snr;
  receivedSize = size;
}

void updateSession() {
  if (sessionGeneration == secureLink.generation() && sessionEncrypted == secureLink.encrypted()) return;
  sessionGeneration = secureLink.generation();
  sessionEncrypted = secureLink.encrypted();
  pendingCommand[0] = '\0';
  freeImage();
}

void processReceived() {
  if (!receivedSize) return;
  uint8_t plain[SeeMoreSecure::MaxPlain + 1];
  size_t length = 0;
  auto result = secureLink.receive(receivedFrame, receivedSize, plain, length);
  receivedSize = 0;
  updateSession();
  if (result != SeeMoreSecure::Result::Data || !length || length > SeeMoreSecure::MaxPlain) return;
  lastRssi = receivedRssi;
  lastSnr = receivedSnr;
  if (plain[0] == IMG_MAGIC) {
    if (length > IMG_HDR) onChunk(plain, length);
    return;
  }
  if (plain[0] != '{' || memchr(plain, 0, length)) return;
  plain[length] = 0;
  Serial.printf("< %s  (rssi %d, snr %d)\n", (char *)plain, lastRssi, lastSnr);
}

// ArduinoJson stops at the closing brace. Retain the cursor to reject trailing input.
struct UsbJsonReader {
  const char *cursor;
  int read() { return *cursor ? (unsigned char)*cursor++ : -1; }
  size_t readBytes(char *dest, size_t count) {
    size_t n = 0;
    while (n < count && *cursor) dest[n++] = *cursor++;
    return n;
  }
};

void acceptUsbCommand(const char *line) {
  while (*line == ' ') ++line;
  UsbJsonReader input{line};
  JsonDocument command;
  const auto invalid = deserializeJson(command, input);
  while (*input.cursor == ' ') ++input.cursor;
  if (line[0] != '{' || invalid || *input.cursor ||
      !command.is<JsonObject>() || !command["cmd"].is<const char*>()) {
    Serial.println("! expected a JSON command");
    return;
  }
  if (!secureLink.ready()) {
    Serial.println("! authenticated camera link unavailable");
    return;
  }
  if (pendingCommand[0]) {
    Serial.println("! a command is already waiting for the radio");
    return;
  }
  if (measureJson(command) > SeeMoreSecure::MaxPlain) {
    Serial.println("! command too long");
    return;
  }
  // Re-serialize just the parsed object, never echo or transmit raw serial input.
  serializeJson(command, pendingCommand, sizeof pendingCommand);
}

void OnTxDone(void) { txBusy = false; lastRadioTx = millis(); }
void OnTxTimeout(void) { Radio.Sleep(); txBusy = false; lastRadioTx = millis(); Serial.println("! tx timeout"); }
void OnRxTimeout(void) { rxOn = false; }
void OnRxError(void) { rxOn = false; }

void setup() {
  Serial.begin(115200);
  Mcu.begin(HELTEC_BOARD, SLOW_CLK_TPYE);
  if (!secureLink.begin(SeeMoreSecure::Role::Base)) Serial.println("! secure storage unavailable");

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
  Serial.println("SeeMore base station ready (SF7, 500 kHz). Type a JSON command.");
}

void loop() {
  Radio.IrqProcess();
  char line[SeeMoreSecure::MaxPlain + 1];
  bool hasCommand = provision.poll(secureLink, "base", line, sizeof line);
  updateSession();
  processReceived();
  if (hasCommand) acceptUsbCommand(line);
  const uint32_t now = millis();
  if (!txBusy && now - lastRadioRx >= 18 && now - lastRadioTx >= 8) {
    size_t length = secureLink.poll(now, outgoingFrame);
    updateSession();
    if (length) sendFrame(length);
    else if (secureLink.ready()) {
      if (pendingCommand[0]) {
        if (sendJson(pendingCommand)) Serial.printf("> %s\n", pendingCommand);
        else Serial.println("! command could not be authenticated");
        pendingCommand[0] = '\0';
      } else checkImage();
    }
  }

  if (!txBusy && !rxOn) {
    rxOn = true;
    Radio.Rx(0);
  }
}
