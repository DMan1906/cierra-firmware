#include <Arduino.h>
#include <WiFi.h>
#include <esp_wifi.h>
#include <esp_now.h>
#include <string.h>

// --- CONFIGURARE NOD ANEXĂ (Lampă inteligentă XIAO ESP32-C6) ---
// Schimbă DEVICE_SLUG ca să corespundă cu slug-ul dispozitivului adăugat în aplicația web Cierra
constexpr const char* DEVICE_SLUG = "lampa";

constexpr int PIN_RF_PWR = 3;   // LOW = activează switch RF
constexpr int PIN_RF_ANT = 14;  // LOW = antenă ceramică internă | HIGH = U.FL externă
constexpr int PIN_RELAY  = 0;   // D0 -> pin comandă releu / MOSFET lampă (HIGH = aprins)
constexpr int PIN_LED    = 15;  // LED intern XIAO ESP32-C6 (active-LOW)

constexpr uint8_t ESPNOW_CHANNEL = 1;
uint8_t broadcastMac[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

typedef struct __attribute__((packed)) {
  char device[16];
  char event[16];
  int32_t value;
} CierraPacket;

volatile bool lampState   = false;
volatile bool stateDirty  = false;

void applyLampOutputs(bool on) {
  digitalWrite(PIN_RELAY, on ? HIGH : LOW);
  digitalWrite(PIN_LED, on ? LOW : HIGH); // LED_BUILTIN pe XIAO C6 este active-LOW
}

void sendStateToHub(bool on) {
  CierraPacket resp = {};
  strncpy(resp.device, DEVICE_SLUG, sizeof(resp.device) - 1);
  strncpy(resp.event, "state", sizeof(resp.event) - 1);
  resp.value = on ? 1 : 0;
  esp_now_send(broadcastMac, (uint8_t*)&resp, sizeof(resp));
  Serial.printf("[LAMP -> HUB] device=%s state=%d\n", DEVICE_SLUG, (int)resp.value);
}

void onEspNowRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  if (len != (int)sizeof(CierraPacket)) return;

  CierraPacket pkt;
  memcpy(&pkt, data, sizeof(pkt));
  pkt.device[15] = '\0';
  pkt.event[15] = '\0';

  if (strcasecmp(pkt.device, DEVICE_SLUG) != 0 && strcasecmp(pkt.device, "all") != 0) {
    return;
  }

  if (strcmp(pkt.event, "set") == 0) {
    lampState = (pkt.value != 0);
    stateDirty = true;
  } else if (strcmp(pkt.event, "toggle") == 0) {
    lampState = !lampState;
    stateDirty = true;
  } else if (strcmp(pkt.event, "sync") == 0) {
    stateDirty = true;
  }
}

void setup() {
  Serial.begin(115200);
  delay(800);
  Serial.printf("\n=== Cierra Smart Lamp Node (%s) Boot ===\n", DEVICE_SLUG);

  pinMode(PIN_RELAY, OUTPUT);
  pinMode(PIN_LED, OUTPUT);
  applyLampOutputs(false);

  // Activare antenă ceramică internă pe XIAO ESP32-C6
  pinMode(PIN_RF_PWR, OUTPUT);
  digitalWrite(PIN_RF_PWR, LOW);
  delay(50);
  pinMode(PIN_RF_ANT, OUTPUT);
  digitalWrite(PIN_RF_ANT, LOW);

  WiFi.mode(WIFI_STA);
  esp_wifi_set_channel(ESPNOW_CHANNEL, WIFI_SECOND_CHAN_NONE);
  Serial.printf("[LAMP] MAC: %s | Channel: %u\n", WiFi.macAddress().c_str(), ESPNOW_CHANNEL);

  if (esp_now_init() != ESP_OK) {
    Serial.println("[ESP-NOW] Eroare inițializare!");
    return;
  }

  esp_now_register_recv_cb(onEspNowRecv);

  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, broadcastMac, 6);
  peer.channel = ESPNOW_CHANNEL;
  peer.encrypt = false;
  esp_now_add_peer(&peer);

  sendStateToHub(false);
}

void loop() {
  if (stateDirty) {
    stateDirty = false;
    bool on = lampState;
    applyLampOutputs(on);
    Serial.printf("[LAMP] Stare actualizată: %s\n", on ? "ON (APRINS)" : "OFF (STINS)");
    sendStateToHub(on);
  }
  delay(10);
}
