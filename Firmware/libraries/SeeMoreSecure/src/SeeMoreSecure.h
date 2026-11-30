#pragma once

#include <stddef.h>
#include <stdint.h>
#include <nvs.h>

// One instance per board. Call serially from the main loop, outside IRQ callbacks.
class SeeMoreSecure {
 public:
  enum class Role : uint8_t { Base = 1, Camera = 2 };
  enum class Result { Drop, Handshake, Data };
  static constexpr size_t MaxFrame = 255;
  static constexpr size_t MaxPlain = 231;

  SeeMoreSecure() = default;
  ~SeeMoreSecure();
  SeeMoreSecure(const SeeMoreSecure&) = delete;
  SeeMoreSecure& operator=(const SeeMoreSecure&) = delete;

  bool begin(Role role);
  bool provision(const uint8_t key[16], bool replace = false);
  bool provisioned() const { return healthy_ && record_.local != 0; }
  bool ready() const { return provisioned() && paired_; }
  uint32_t generation() const { return generation_; }
  bool encrypted() const { return encrypted_; }
  void setEncrypted(bool enabled);

  // poll/seal require MaxFrame output space. Send their nonzero return length.
  // receive requires MaxPlain output space. Input and output must be disjoint.
  size_t poll(uint32_t nowMs, uint8_t* frame);
  size_t seal(const uint8_t* plain, size_t plainLen, uint8_t* frame);
  Result receive(const uint8_t* frame, size_t frameLen, uint8_t* plain, size_t& plainLen);

 private:
  struct Record {
    uint32_t marker, local, peer;
    uint8_t key[16], role, reserved[3];
  } record_{};
  struct Keys {
    uint8_t aes[16], hello[32], clear[32];
  } tx_{}, rx_{};
  nvs_handle_t store_ = 0;
  Role role_ = Role::Base;
  bool healthy_ = false, paired_ = false, encrypted_ = true;
  bool replyDue_ = false, sentHello_ = false;
  uint32_t txSeq_ = 0, rxSeq_ = 0, generation_ = 0, lastHello_ = 0;

  Role peerRole() const;
  void closeStore();
  void fail();
  bool save();
  bool deriveKeys();
  bool deriveRole(Role role, Keys& keys);
  void newSession(bool resetTx);
  void nonce(Role sender, uint32_t seq, uint8_t out[13]) const;
  bool acceptHello(const uint8_t* frame, bool reply);
};
