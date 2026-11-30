#include "SeeMoreSecure.h"

#include <string.h>
#include <mbedtls/ccm.h>
// The Heltec SDK's constant_time.h omits the C++ linkage guard.
extern "C" {
#include <mbedtls/constant_time.h>
}
#include <mbedtls/md.h>
#include <mbedtls/platform_util.h>

constexpr size_t SeeMoreSecure::MaxFrame;
constexpr size_t SeeMoreSecure::MaxPlain;

namespace {
constexpr uint32_t RecordMarker = 0x534d4b31;  // SMK1
constexpr size_t Header = 8, Tag = 16, HelloBody = 12;
constexpr uint8_t Request = 0x10, Response = 0x20, Cipher = 0x30, Clear = 0x40;

void put32(uint8_t* p, uint32_t v) {
  p[0] = v >> 24;
  p[1] = v >> 16;
  p[2] = v >> 8;
  p[3] = v;
}

uint32_t get32(const uint8_t* p) {
  return (uint32_t(p[0]) << 24) | (uint32_t(p[1]) << 16) |
         (uint32_t(p[2]) << 8) | uint32_t(p[3]);
}

void header(uint8_t* p, uint8_t kind, SeeMoreSecure::Role sender, uint32_t seq) {
  p[0] = 'S';
  p[1] = 'M';
  p[2] = 1;
  p[3] = kind | static_cast<uint8_t>(sender);
  put32(p + 4, seq);
}

bool mac(const uint8_t* key, size_t keyLen, const uint8_t* data, size_t len, uint8_t out[32]) {
  const auto* info = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
  return info && mbedtls_md_hmac(info, key, keyLen, data, len, out) == 0;
}

bool derive(const uint8_t root[16], const char* label, uint8_t* out, size_t len) {
  uint8_t full[32];
  bool ok = mac(root, 16, reinterpret_cast<const uint8_t*>(label), strlen(label), full);
  if (ok) memcpy(out, full, len);
  mbedtls_platform_zeroize(full, sizeof(full));
  return ok;
}

// CCM authenticates the complete 8-byte outer header as associated data.
bool ccm(bool encrypt, const uint8_t key[16], const uint8_t nonce[13],
         const uint8_t* outer, const uint8_t* in, size_t size, uint8_t* out,
         const uint8_t* tagIn, uint8_t* tagOut) {
  mbedtls_ccm_context ctx;
  mbedtls_ccm_init(&ctx);
  int rc = mbedtls_ccm_setkey(&ctx, MBEDTLS_CIPHER_ID_AES, key, 128);
  if (!rc && encrypt) {
    rc = mbedtls_ccm_encrypt_and_tag(&ctx, size, nonce, 13, outer, Header, in, out, tagOut, Tag);
  } else if (!rc) {
    rc = mbedtls_ccm_auth_decrypt(&ctx, size, nonce, 13, outer, Header, in, out, tagIn, Tag);
  }
  mbedtls_ccm_free(&ctx);
  return rc == 0;
}

bool clearMac(const uint8_t key[32], const uint8_t nonce[13], const uint8_t* frame,
              size_t signedSize, uint8_t tag[32]) {
  uint8_t input[13 + Header + SeeMoreSecure::MaxPlain];
  memcpy(input, nonce, 13);
  memcpy(input + 13, frame, signedSize);
  bool ok = mac(key, 32, input, 13 + signedSize, tag);
  mbedtls_platform_zeroize(input, 13 + signedSize);
  return ok;
}
}  // namespace

SeeMoreSecure::~SeeMoreSecure() {
  closeStore();
  fail();
}

void SeeMoreSecure::closeStore() {
  if (store_) nvs_close(store_);
  store_ = 0;
}

void SeeMoreSecure::fail() {
  healthy_ = paired_ = replyDue_ = false;
  ++generation_;
  mbedtls_platform_zeroize(&record_, sizeof(record_));
  mbedtls_platform_zeroize(&tx_, sizeof(tx_));
  mbedtls_platform_zeroize(&rx_, sizeof(rx_));
}

SeeMoreSecure::Role SeeMoreSecure::peerRole() const {
  return role_ == Role::Base ? Role::Camera : Role::Base;
}

bool SeeMoreSecure::deriveRole(Role role, Keys& keys) {
  bool base = role == Role::Base;
  return derive(record_.key, base ? "SeeMore/v1/base/ccm" : "SeeMore/v1/camera/ccm",
                keys.aes, sizeof(keys.aes)) &&
         derive(record_.key, base ? "SeeMore/v1/base/hello" : "SeeMore/v1/camera/hello",
                keys.hello, sizeof(keys.hello)) &&
         derive(record_.key, base ? "SeeMore/v1/base/clear" : "SeeMore/v1/camera/clear",
                keys.clear, sizeof(keys.clear));
}

bool SeeMoreSecure::deriveKeys() {
  if (deriveRole(role_, tx_) && deriveRole(peerRole(), rx_)) return true;
  fail();
  return false;
}

bool SeeMoreSecure::save() {
  if (nvs_set_blob(store_, "pair", &record_, sizeof(record_)) == ESP_OK &&
      nvs_commit(store_) == ESP_OK) return true;
  fail();  // Never send until the epoch/key record is durable.
  return false;
}

void SeeMoreSecure::newSession(bool resetTx) {
  ++generation_;
  if (resetTx) txSeq_ = 0;
  rxSeq_ = 0;
  paired_ = sentHello_ = replyDue_ = false;
  if (role_ == Role::Camera) encrypted_ = true;
}

bool SeeMoreSecure::begin(Role role) {
  closeStore();
  fail();
  if (role != Role::Base && role != Role::Camera) return false;
  role_ = role;
  encrypted_ = true;
  if (nvs_open("seemore_sec", NVS_READWRITE, &store_) != ESP_OK) return false;
  size_t len = sizeof(record_);
  esp_err_t rc = nvs_get_blob(store_, "pair", &record_, &len);
  if (rc == ESP_ERR_NVS_NOT_FOUND) {
    healthy_ = true;
    newSession(true);
    return true;
  }
  if (rc != ESP_OK || len != sizeof(record_) || record_.marker != RecordMarker ||
      record_.role != static_cast<uint8_t>(role_) || !record_.local || record_.local == UINT32_MAX) {
    fail();
    return false;
  }
  ++record_.local;
  if (!save() || !deriveKeys()) return false;
  newSession(true);
  healthy_ = true;
  return true;
}

bool SeeMoreSecure::provision(const uint8_t key[16], bool replace) {
  if (!healthy_ || !key) return false;
  if (provisioned()) {
    if (mbedtls_ct_memcmp(record_.key, key, 16) == 0) return true;
    if (!replace || record_.local == UINT32_MAX) return false;
  }
  record_.marker = RecordMarker;
  record_.role = static_cast<uint8_t>(role_);
  ++record_.local;  // Preserve monotonicity across rotation, including old-key reinstallation.
  record_.peer = 0;  // New pairing can be with a peer that has a different epoch history.
  memcpy(record_.key, key, 16);
  if (!save() || !deriveKeys()) return false;
  encrypted_ = true;
  newSession(true);
  return true;
}

void SeeMoreSecure::setEncrypted(bool enabled) {
  if (role_ == Role::Base) encrypted_ = enabled;
}

void SeeMoreSecure::nonce(Role sender, uint32_t seq, uint8_t out[13]) const {
  out[0] = static_cast<uint8_t>(sender);
  put32(out + 1, role_ == Role::Base ? record_.local : record_.peer);
  put32(out + 5, role_ == Role::Camera ? record_.local : record_.peer);
  put32(out + 9, seq);
}

size_t SeeMoreSecure::poll(uint32_t nowMs, uint8_t* frame) {
  if (!frame || !provisioned()) return 0;
  const uint32_t elapsed = nowMs - lastHello_;
  if (replyDue_) {
    if (sentHello_ && elapsed < 125) return 0;
  } else {
    if (paired_ || (sentHello_ && elapsed < (role_ == Role::Base ? 1150u : 1850u))) return 0;
  }
  header(frame, replyDue_ ? Response : Request, role_, record_.local);
  put32(frame + Header, record_.peer);
  uint8_t tag[32];
  bool ok = mac(tx_.hello, sizeof(tx_.hello), frame, HelloBody, tag);
  if (ok) memcpy(frame + HelloBody, tag, Tag);
  mbedtls_platform_zeroize(tag, sizeof(tag));
  if (!ok) { fail(); return 0; }
  replyDue_ = false;
  sentHello_ = true;
  lastHello_ = nowMs;
  return HelloBody + Tag;
}

bool SeeMoreSecure::acceptHello(const uint8_t* frame, bool reply) {
  uint8_t tag[32];
  bool valid = mac(rx_.hello, sizeof(rx_.hello), frame, HelloBody, tag) &&
               mbedtls_ct_memcmp(tag, frame + HelloBody, Tag) == 0;
  mbedtls_platform_zeroize(tag, sizeof(tag));
  if (!valid) return false;
  const uint32_t sender = get32(frame + 4), target = get32(frame + Header);
  if (!sender || sender < record_.peer || target > record_.local ||
      (reply && target != record_.local)) return false;
  if (sender > record_.peer) {
    record_.peer = sender;
    if (!save()) return false;
    newSession(false);
  }
  if (target == record_.local) paired_ = true;
  if (!reply) replyDue_ = true;
  return true;
}

size_t SeeMoreSecure::seal(const uint8_t* plain, size_t len, uint8_t* frame) {
  if (!ready() || !plain || !frame || !len || len > MaxPlain) return 0;
  if (txSeq_ == UINT32_MAX) {
    if (record_.local == UINT32_MAX) { fail(); return 0; }
    ++record_.local;
    if (save()) newSession(true);
    return 0;
  }
  const uint32_t seq = ++txSeq_;
  header(frame, encrypted_ ? Cipher : Clear, role_, seq);
  uint8_t iv[13];
  nonce(role_, seq, iv);
  uint8_t* payload = frame + Header;
  bool ok;
  if (encrypted_) {
    ok = ccm(true, tx_.aes, iv, frame, plain, len, payload, nullptr, payload + len);
  } else {
    uint8_t tag[32];
    memcpy(payload, plain, len);
    ok = clearMac(tx_.clear, iv, frame, Header + len, tag);
    if (ok) memcpy(payload + len, tag, Tag);
    mbedtls_platform_zeroize(tag, sizeof(tag));
  }
  if (!ok) {
    mbedtls_platform_zeroize(frame, Header + len + Tag);
    fail();
    return 0;
  }
  return Header + len + Tag;
}

SeeMoreSecure::Result SeeMoreSecure::receive(const uint8_t* frame, size_t len,
                                             uint8_t* plain, size_t& plainLen) {
  plainLen = 0;
  if (!provisioned() || !frame || len < Header + Tag || len > MaxFrame ||
      frame[0] != 'S' || frame[1] != 'M' || frame[2] != 1 ||
      (frame[3] & 15) != static_cast<uint8_t>(peerRole())) return Result::Drop;
  const uint8_t kind = frame[3] & 0xf0;
  if (kind == Request || kind == Response)
    return len == HelloBody + Tag && acceptHello(frame, kind == Response) ? Result::Handshake : Result::Drop;
  const bool cipher = kind == Cipher;
  const uint32_t seq = get32(frame + 4);
  if ((!cipher && kind != Clear) || !plain || len == Header + Tag || !record_.peer ||
      seq <= rxSeq_ || (role_ == Role::Base && cipher != encrypted_)) return Result::Drop;
  uint8_t iv[13];
  nonce(peerRole(), seq, iv);
  const size_t size = len - Header - Tag;
  const uint8_t* payload = frame + Header;
  bool ok;
  if (cipher) {
    ok = ccm(false, rx_.aes, iv, frame, payload, size, plain, payload + size, nullptr);
  } else {
    uint8_t tag[32];
    ok = clearMac(rx_.clear, iv, frame, Header + size, tag) &&
         mbedtls_ct_memcmp(tag, payload + size, Tag) == 0;
    if (ok) memcpy(plain, payload, size);
    mbedtls_platform_zeroize(tag, sizeof(tag));
  }
  if (!ok) {
    mbedtls_platform_zeroize(plain, size);
    return Result::Drop;
  }
  rxSeq_ = seq;
  paired_ = true;  // Authentication proves the peer already knows this boot epoch.
  if (role_ == Role::Camera) encrypted_ = cipher;
  plainLen = size;
  return Result::Data;
}
