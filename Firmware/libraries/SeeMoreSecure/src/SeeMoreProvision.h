#pragma once

#include "SeeMoreSecure.h"
#include <Arduino.h>
#include <esp_mac.h>
#include <esp_random.h>
#include <mbedtls/platform_util.h>

// USB-only service interface. Neither radio handler calls this parser.
class SeeMoreProvision {
 public:
  // Returns one complete ordinary command. Service lines never leave this class.
  bool poll(SeeMoreSecure &link, const char *role, char *command, size_t capacity) {
    if (armed_ && millis() - armedAt_ >= 30000) disarm();
    while (Serial.available()) {
      int c = Serial.read();
      if (c < 0) break;
      if (c == '\r') continue;
      if (c != '\n') {
        if (length_ + 1 >= sizeof line_ || c < 32 || c > 126) discard_ = true;
        if (!discard_) line_[length_++] = (char)c;
        continue;
      }
      line_[length_] = 0;
      bool ordinary = false;
      if (discard_) {
        Serial.println("! invalid USB line");
      } else if (line_[0] == '!') {
        service(link, role);
      } else if (length_ && capacity > length_ && !armed_) {
        memcpy(command, line_, length_ + 1);
        ordinary = true;
      } else if (length_ && !armed_ && capacity) {
        Serial.println("! USB command too long");
      }
      mbedtls_platform_zeroize(line_, length_);
      length_ = 0;
      discard_ = false;
      if (ordinary) return true;
    }
    return false;
  }

 private:
  static int nibble(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
  }

  void disarm() {
    armed_ = false;
    replace_ = false;
    mbedtls_platform_zeroize(challenge_, sizeof challenge_);
  }

  void service(SeeMoreSecure &link, const char *role) {
    if (!strcmp(line_, "!SM STATUS")) {
      uint8_t mac[6];
      if (esp_read_mac(mac, ESP_MAC_WIFI_STA) != ESP_OK) {
        Serial.println("!SM ID ERROR");
        return;
      }
      Serial.printf("!SM1 %s %s %02X%02X%02X%02X%02X%02X\n", role,
                    link.provisioned() ? "paired" : "empty",
                    mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    } else if (!strcmp(line_, "!SM ARM") || !strcmp(line_, "!SM ARM REPLACE")) {
      disarm();
      replace_ = !strcmp(line_, "!SM ARM REPLACE");
      if (link.provisioned() && !replace_) {
        Serial.println("!SM ALREADY PAIRED");
        return;
      }
      // A freshness token binds the next USB write to this prompt. The laptop
      // independently generates all *secret* key material with its OS RNG.
      uint8_t token[16];
      esp_fill_random(token, sizeof token);
      for (size_t i = 0; i < sizeof token; ++i)
        snprintf(challenge_ + 2*i, 3, "%02x", token[i]);
      armed_ = true;
      armedAt_ = millis();
      Serial.printf("!SM READY %s\n", challenge_);
    } else if (!strncmp(line_, "!SM KEY ", 8)) {
      uint8_t key[16] = {};
      bool valid = armed_ && length_ == 73 && line_[40] == ' ' &&
                   !memcmp(line_ + 8, challenge_, 32);
      for (size_t i = 0; valid && i < sizeof key; ++i) {
        int high = nibble(line_[41 + 2*i]);
        int low = nibble(line_[42 + 2*i]);
        valid = high >= 0 && low >= 0;
        if (valid) key[i] = (uint8_t)((high << 4) | low);
      }
      const bool saved = valid && link.provision(key, replace_);
      mbedtls_platform_zeroize(key, sizeof key);
      disarm();
      Serial.println(saved ? "!SM SAVED" : "!SM REJECTED");
    } else if (!strcmp(role, "base") &&
               (!strcmp(line_, "!SM MODE") || !strcmp(line_, "!SM MODE ON") ||
                !strcmp(line_, "!SM MODE OFF"))) {
      if (!link.provisioned()) {
        Serial.println("!SM UNPAIRED");
        return;
      }
      if (!strcmp(line_, "!SM MODE ON")) link.setEncrypted(true);
      if (!strcmp(line_, "!SM MODE OFF")) link.setEncrypted(false);
      Serial.printf("!SM MODE %s %s\n", link.encrypted() ? "ON" : "OFF",
                    link.ready() ? "READY" : "WAIT");
    } else {
      Serial.println("!SM UNKNOWN");
    }
  }

  char line_[256] = {};
  char challenge_[33] = {};
  size_t length_ = 0;
  uint32_t armedAt_ = 0;
  bool discard_ = false, armed_ = false, replace_ = false;
};
