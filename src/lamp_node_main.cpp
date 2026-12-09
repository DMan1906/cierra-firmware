#include <Arduino.h>
#include <WiFi.h>
#include <Preferences.h>
#include <esp_wifi.h>
#include <esp_now.h>
#include <esp_system.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <string.h>
#include <ctype.h>

// --- CONFIGURARE NOD ANEXĂ (Lampă inteligentă XIAO ESP32-C6) ---
constexpr const char* FW_VERSION          = "1.1.0";
// Slug implicit înainte de asocierea din aplicația Cierra (se salvează automat în NVS la pairing)
constexpr const char* DEFAULT_DEVICE_SLUG = "lampa";

// Dacă modulul tău releu se aprinde pe LOW (active-LOW), schimbă pe true
constexpr bool RELAY_ACTIVE_LOW = false;

constexpr int PIN_RF_PWR     = 3;   // LOW = activează switch RF
constexpr int PIN_RF_ANT     = 14;  // LOW = antenă ceramică internă | HIGH = U.FL externă
constexpr int PIN_RELAY      = D0;  // D0 (GPIO0) -> pin semnal releu lampă
constexpr int PIN_MANUAL_BTN = D1;  // D1 (GPIO1) -> buton fizic opțional (către GND, active-LOW)
constexpr int PIN_LED        = 15;  // LED intern XIAO ESP32-C6 (active-LOW)
constexpr int PIN_BOOT_BTN   = 9;   // Buton BOOT pe XIAO ESP32-C6 (scurt = toggle, 3s = reset pairing)

constexpr uint8_t  ESPNOW_CHANNEL       = 1;
constexpr uint32_t ANNOUNCE_INTERVAL_MS = 3000;
constexpr uint32_t RESET_HOLD_MS        = 3000;
constexpr uint32_t BTN_DEBOUNCE_MS      = 45;

uint8_t broadcastMac[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

typedef struct __attribute__((packed)) {
  char device[16];
  char event[16];
  int32_t value;
} CierraPacket;

Preferences   prefs;
QueueHandle_t rxQueue = nullptr;

char     deviceSlug[16] = "lampa";
bool     isPaired       = false;
bool     lampState      = false;
uint32_t lastAnnounceMs = 0;

void sanitizeSlug(const char* raw, char* out, size_t outSize) {
  if (!out || outSize == 0) return;
  size_t pos = 0;
  if (raw) {
    for (size_t i = 0; raw[i] != '\0' && pos < outSize - 1; i++) {
      unsigned char ch = (unsigned char)raw[i];
      if (isalnum(ch)) {
        out[pos++] = (char)tolower(ch);
      } else if (ch == '_' || ch == '-' || ch == ' ') {
        char sep = (ch == '-') ? '-' : '_';
        if (pos > 0 && out[pos - 1] != sep) {
          out[pos++] = sep;
        }
      }
    }
  }
  while (pos > 0 && (out[pos - 1] == '_' || out[pos - 1] == '-')) {
    pos--;
  }
  out[pos] = '\0';
  if (pos == 0) {
    strncpy(out, DEFAULT_DEVICE_SLUG, outSize - 1);
    out[outSize - 1] = '\0';
  }
}

void loadConfigFromNvs() {
  prefs.begin("lamp", true);
  String savedSlug = prefs.getString("slug", DEFAULT_DEVICE_SLUG);
  isPaired = prefs.getBool("paired", false);
  prefs.end();
  sanitizeSlug(savedSlug.c_str(), deviceSlug, sizeof(deviceSlug));
}

void saveConfigToNvs(const char* slug, bool paired) {
  sanitizeSlug(slug, deviceSlug, sizeof(deviceSlug));
  isPaired = paired;
  prefs.begin("lamp", false);
  prefs.putString("slug", deviceSlug);
  prefs.putBool("paired", isPaired);
  prefs.end();
}

void applyLampOutputs(bool on) {
  int relayLevel = RELAY_ACTIVE_LOW ? (on ? LOW : HIGH) : (on ? HIGH : LOW);
  digitalWrite(PIN_RELAY, relayLevel);
  digitalWrite(PIN_LED, on ? LOW : HIGH); // LED_BUILTIN pe XIAO C6 este active-LOW
}

void blinkLedOnly(int times, uint32_t onMs = 90, uint32_t offMs = 90) {
  for (int i = 0; i < times; i++) {
    digitalWrite(PIN_LED, LOW);
    delay(onMs);
    digitalWrite(PIN_LED, HIGH);
    if (i + 1 < times) delay(offMs);
  }
  digitalWrite(PIN_LED, lampState ? LOW : HIGH);
}

void sendPacketToHub(const char* event, int32_t value, int repeats = 1) {
  CierraPacket resp = {};
  strncpy(resp.device, deviceSlug, sizeof(resp.device) - 1);
  strncpy(resp.event, event, sizeof(resp.event) - 1);
  resp.value = value;
  for (int i = 0; i < repeats; i++) {
    esp_now_send(broadcastMac, (uint8_t*)&resp, sizeof(resp));
    if (i + 1 < repeats) delay(15);
  }
  Serial.printf("[LAMP -> HUB] device=%s event=%s val=%ld\n",
                deviceSlug, event, (long)value);
}

void sendStateToHub(int repeats = 2) {
  sendPacketToHub("state", lampState ? 1 : 0, repeats);
}

void sendAnnounceToHub() {
  sendPacketToHub("announce", lampState ? 1 : 0, 1);
}

void toggleLampManual(const char* source) {
  lampState = !lampState;
  applyLampOutputs(lampState);
  Serial.printf("[LAMP] Comutare manuală (%s) -> %s\n",
                source, lampState ? "ON (APRINS)" : "OFF (STINS)");
  sendStateToHub(2);
}

void resetPairingMode() {
  saveConfigToNvs(DEFAULT_DEVICE_SLUG, false);
  lastAnnounceMs = 0;
  Serial.println("[LAMP] Pairing resetat -> mod descoperire activ (slug='lampa').");
  blinkLedOnly(3, 80, 80);
  sendAnnounceToHub();
}

void onEspNowRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  (void)info;
  if (len != (int)sizeof(CierraPacket) || !rxQueue) return;

  CierraPacket pkt;
  memcpy(&pkt, data, sizeof(pkt));
  pkt.device[15] = '\0';
  pkt.event[15] = '\0';
  xQueueSend(rxQueue, &pkt, 0);
}

void handleIncomingPacket(const CierraPacket& pkt) {
  // 1. Cerere de descoperire din aplicația Cierra -> răspunde cu announce (inclusiv dacă e deja asociată)
  if (strcmp(pkt.event, "discover") == 0) {
    delay(20 + (esp_random() % 80));
    sendAnnounceToHub();
    return;
  }

  // 2. Cerere de asociere din aplicația Cierra -> salvează slug-ul nou în NVS
  if (strcmp(pkt.event, "pair") == 0) {
    const char* nextSlug = (pkt.device[0] != '\0') ? pkt.device : deviceSlug;
    saveConfigToNvs(nextSlug, true);
    Serial.printf("[LAMP] Asociată cu succes în Cierra! Slug salvat în NVS: '%s'\n", deviceSlug);
    blinkLedOnly(2, 100, 90);
    sendPacketToHub("paired", lampState ? 1 : 0, 2);
    delay(20);
    sendStateToHub(1);
    return;
  }

  // 3. Comenzi normale: acceptă slug-ul propriu sau "all"
  if (strcasecmp(pkt.device, deviceSlug) != 0 && strcasecmp(pkt.device, "all") != 0) {
    return;
  }

  if (strcmp(pkt.event, "set") == 0) {
    bool targetState = (pkt.value != 0);
    bool changed = (lampState != targetState);
    lampState = targetState;
    applyLampOutputs(lampState);
    if (changed) {
      Serial.printf("[LAMP] Comandă SET -> %s\n", lampState ? "ON (APRINS)" : "OFF (STINS)");
      sendStateToHub(2);
    }
  } else if (strcmp(pkt.event, "toggle") == 0) {
    lampState = !lampState;
    applyLampOutputs(lampState);
    Serial.printf("[LAMP] Comandă TOGGLE -> %s\n", lampState ? "ON (APRINS)" : "OFF (STINS)");
    sendStateToHub(2);
  } else if (strcmp(pkt.event, "sync") == 0) {
    sendStateToHub(1);
  }
}

void pollButtons() {
  // 1. Buton BOOT integrat (GPIO9): apăsare scurtă = ON/OFF manual, apăsare lungă 3s = reset pairing
  static uint32_t bootDownMs = 0;
  static bool     bootLongHandled = false;
  bool bootPressed = (digitalRead(PIN_BOOT_BTN) == LOW);
  uint32_t now = millis();

  if (bootPressed) {
    if (bootDownMs == 0) {
      bootDownMs = now;
      bootLongHandled = false;
    } else if (!bootLongHandled && (now - bootDownMs >= RESET_HOLD_MS)) {
      bootLongHandled = true;
      resetPairingMode();
    }
  } else if (bootDownMs != 0) {
    uint32_t heldMs = now - bootDownMs;
    bootDownMs = 0;
    if (!bootLongHandled && heldMs >= BTN_DEBOUNCE_MS) {
      toggleLampManual("BOOT");
    }
    bootLongHandled = false;
  }

  // 2. Buton fizic extern opțional pe D1 (GPIO1 -> GND, INPUT_PULLUP)
  static bool     lastManState = HIGH;
  static uint32_t lastManChangeMs = 0;
  bool curMan = digitalRead(PIN_MANUAL_BTN);
  if (curMan != lastManState && (now - lastManChangeMs >= BTN_DEBOUNCE_MS)) {
    lastManChangeMs = now;
    lastManState = curMan;
    if (curMan == LOW) {
      toggleLampManual("D1");
    }
  }
}

void pollSerialCommands() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r' || c == '\n' || c == ' ') continue;
    if (c == '1') {
      lampState = true;
      applyLampOutputs(true);
      Serial.println("[LAMP] Manual Serial -> ON (APRINS)");
      sendStateToHub(2);
    } else if (c == '0') {
      lampState = false;
      applyLampOutputs(false);
      Serial.println("[LAMP] Manual Serial -> OFF (STINS)");
      sendStateToHub(2);
    } else if (c == 'r' || c == 'R') {
      resetPairingMode();
    } else if (c == 'a' || c == 'A') {
      sendAnnounceToHub();
    } else if (c == 's' || c == 'S') {
      Serial.printf("[STATUS] FW=%s | MAC=%s | slug='%s' | paired=%s | state=%s | relay=D0(GPIO%d)\n",
                    FW_VERSION,
                    WiFi.macAddress().c_str(),
                    deviceSlug,
                    isPaired ? "DA" : "NU",
                    lampState ? "ON" : "OFF",
                    PIN_RELAY);
    }
  }
}

void setup() {
  Serial.begin(115200);
  delay(800);

  pinMode(PIN_RELAY, OUTPUT);
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_BOOT_BTN, INPUT_PULLUP);
  pinMode(PIN_MANUAL_BTN, INPUT_PULLUP);

  // Pornește întotdeauna cu releul OPRIT
  lampState = false;
  applyLampOutputs(false);

  loadConfigFromNvs();

  Serial.printf("\n=== Cierra Smart Lamp Node v%s (XIAO ESP32-C6) ===\n", FW_VERSION);
  Serial.printf("[LAMP] Slug NVS: '%s' | Paired: %s | Releu: D0 (GPIO%d, Active-%s) | Buton extern: D1\n",
                deviceSlug, isPaired ? "DA" : "NU", PIN_RELAY, RELAY_ACTIVE_LOW ? "LOW" : "HIGH");
  Serial.println("[LAMP] Buton BOOT: scurt=ON/OFF, 3s=reset pairing | Serial: 1=ON, 0=OFF, a=announce, r=reset, s=status");

  // Activare antenă ceramică internă pe XIAO ESP32-C6
  pinMode(PIN_RF_PWR, OUTPUT);
  digitalWrite(PIN_RF_PWR, LOW);
  delay(50);
  pinMode(PIN_RF_ANT, OUTPUT);
  digitalWrite(PIN_RF_ANT, LOW);

  rxQueue = xQueueCreate(8, sizeof(CierraPacket));

  WiFi.mode(WIFI_STA);
  esp_wifi_set_channel(ESPNOW_CHANNEL, WIFI_SECOND_CHAN_NONE);
  Serial.printf("[LAMP] MAC: %s | Channel: %u\n", WiFi.macAddress().c_str(), ESPNOW_CHANNEL);

  if (esp_now_init() != ESP_OK) {
    Serial.println("[ESP-NOW] Eroare inițializare!");
  } else {
    esp_now_register_recv_cb(onEspNowRecv);

    esp_now_peer_info_t peer = {};
    memcpy(peer.peer_addr, broadcastMac, 6);
    peer.channel = ESPNOW_CHANNEL;
    peer.encrypt = false;
    esp_now_add_peer(&peer);
  }

  // Trimite anunț inițial la pornire ca aplicația Cierra să o vadă imediat la scanare
  sendAnnounceToHub();
  delay(20);
  sendStateToHub(1);
  lastAnnounceMs = millis();
}

void loop() {
  pollSerialCommands();
  pollButtons();

  if (rxQueue) {
    CierraPacket pkt;
    while (xQueueReceive(rxQueue, &pkt, 0) == pdTRUE) {
      handleIncomingPacket(pkt);
    }
  }

  // Cât timp lampa nu este încă asociată în aplicație, anunță prezența la fiecare 3s
  if (!isPaired && (millis() - lastAnnounceMs >= ANNOUNCE_INTERVAL_MS)) {
    lastAnnounceMs = millis();
    sendAnnounceToHub();
    if (!lampState) {
      blinkLedOnly(1, 50, 0); // Pulse scurt doar pe LED-ul intern (NU pe releu)
    }
  }

  delay(5);
}
