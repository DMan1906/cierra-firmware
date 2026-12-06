#include <Arduino.h>
#include <WiFi.h>
#include <esp_wifi.h>
#include <esp_now.h>
#include <ArduinoJson.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <stdio.h>

// --- PINOUT XIAO ESP32-C6 ---
constexpr int PIN_RF_PWR  = 3;   // LOW = activează alimentarea switch-ului RF
constexpr int PIN_RF_ANT  = 14;  // LOW = antenă ceramică internă | HIGH = antenă externă U.FL
constexpr int PIN_UART_TX = 16;  // D6 -> XIAO S3 D7 (RX)
constexpr int PIN_UART_RX = 17;  // D7 -> XIAO S3 D6 (TX)

constexpr uint8_t ESPNOW_CHANNEL = 1;
constexpr size_t  MAX_DEVICES    = 16;

uint8_t broadcastMac[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

HardwareSerial S3Serial(1);
QueueHandle_t  rxQueue = nullptr;

// Structură comună pentru pachetele ESP-NOW (C6 Hub <-> Noduri Releu / Lampă / Senzori)
typedef struct __attribute__((packed)) {
  char device[16];
  char event[16];
  int32_t value;
} CierraPacket;

struct RxItem {
  CierraPacket pkt;
  uint8_t mac[6];
};

// Registru local al dispozitivelor anexe sincronizate din WebApp -> S3 -> C6
char registeredDevices[MAX_DEVICES][16] = {};
size_t registeredCount = 0;

void formatMac(const uint8_t mac[6], char out[18]) {
  snprintf(out, 18, "%02X:%02X:%02X:%02X:%02X:%02X",
           mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

bool parseMac(const char* str, uint8_t out[6]) {
  if (!str || str[0] == '\0') return false;
  unsigned int b[6] = {0};
  int parsed = sscanf(str, "%2x:%2x:%2x:%2x:%2x:%2x",
                      &b[0], &b[1], &b[2], &b[3], &b[4], &b[5]);
  if (parsed != 6) {
    parsed = sscanf(str, "%2x-%2x-%2x-%2x-%2x-%2x",
                    &b[0], &b[1], &b[2], &b[3], &b[4], &b[5]);
  }
  if (parsed != 6) return false;
  for (int i = 0; i < 6; i++) {
    out[i] = (uint8_t)(b[i] & 0xFFU);
  }
  return true;
}

void rememberDevice(const char* name) {
  if (!name || name[0] == '\0') return;
  for (size_t i = 0; i < registeredCount; i++) {
    if (strncmp(registeredDevices[i], name, 15) == 0) return;
  }
  if (registeredCount < MAX_DEVICES) {
    strncpy(registeredDevices[registeredCount], name, 15);
    registeredDevices[registeredCount][15] = '\0';
    registeredCount++;
    Serial.printf("[C6] Dispozitiv înregistrat (%u): %s\n", (unsigned)registeredCount, name);
  }
}

// --- TRIMITERE EVENIMENT JSON SPRE XIAO S3 ---
void sendToS3(const char* event, const char* device, int value, const char* macStr = nullptr) {
  JsonDocument doc;
  doc["event"] = event;
  doc["device"] = device;
  doc["val"] = value;
  if (macStr && macStr[0] != '\0') {
    doc["mac"] = macStr;
  }
  serializeJson(doc, S3Serial);
  S3Serial.println();
}

// --- RECEPȚIE PACHETE ESP-NOW (callback rapid, fără alocare JSON sau UART) ---
void onEspNowRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  if (len != (int)sizeof(CierraPacket) || !rxQueue) return;

  RxItem item = {};
  memcpy(&item.pkt, data, sizeof(item.pkt));
  item.pkt.device[15] = '\0';
  item.pkt.event[15] = '\0';
  if (info && info->src_addr) {
    memcpy(item.mac, info->src_addr, 6);
  }
  xQueueSend(rxQueue, &item, 0);
}

// --- TRANSMISIE COMANDĂ ESP-NOW BROADCAST SPRE NODURI ---
void broadcastEspNow(const char* device, const char* event, int value) {
  CierraPacket pkt = {};
  strncpy(pkt.device, device, sizeof(pkt.device) - 1);
  strncpy(pkt.event, (event && event[0] != '\0') ? event : "set", sizeof(pkt.event) - 1);
  pkt.value = value;

  esp_err_t res = esp_now_send(broadcastMac, (uint8_t*)&pkt, sizeof(pkt));
  Serial.printf("[ESP-NOW -> ALL] Device=%s Event=%s Val=%d Status=%s\n",
                pkt.device, pkt.event, value, (res == ESP_OK) ? "OK" : "ERR");
}

// --- TRANSMISIE COMANDĂ ESP-NOW UNICAST (pentru pairing direct pe MAC) ---
void sendEspNowUnicast(const uint8_t mac[6], const char* device, const char* event, int value) {
  CierraPacket pkt = {};
  strncpy(pkt.device, device, sizeof(pkt.device) - 1);
  strncpy(pkt.event, (event && event[0] != '\0') ? event : "pair", sizeof(pkt.event) - 1);
  pkt.value = value;

  bool addedTempPeer = false;
  if (!esp_now_is_peer_exist(mac)) {
    esp_now_peer_info_t peer = {};
    memcpy(peer.peer_addr, mac, 6);
    peer.channel = ESPNOW_CHANNEL;
    peer.encrypt = false;
    if (esp_now_add_peer(&peer) == ESP_OK) {
      addedTempPeer = true;
    }
  }

  esp_err_t res = esp_now_send(mac, (uint8_t*)&pkt, sizeof(pkt));
  delay(25);
  // Retransmite o dată pentru fiabilitate sporită în banda 2.4 GHz
  esp_now_send(mac, (uint8_t*)&pkt, sizeof(pkt));
  delay(15);

  if (addedTempPeer) {
    esp_now_del_peer(mac);
  }

  char macBuf[18];
  formatMac(mac, macBuf);
  Serial.printf("[ESP-NOW -> %s] Device=%s Event=%s Val=%d Status=%s\n",
                macBuf, pkt.device, pkt.event, value, (res == ESP_OK) ? "OK" : "ERR");
}

// --- CITIRE NON-BLOCANTĂ COMENZI DE LA XIAO S3 PRIN UART ---
void pollS3Uart() {
  static char lineBuf[256];
  static size_t linePos = 0;

  while (S3Serial.available()) {
    char c = (char)S3Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      lineBuf[linePos] = '\0';
      linePos = 0;
      if (lineBuf[0] == '\0') continue;

      Serial.printf("[UART <- S3] %s\n", lineBuf);
      JsonDocument doc;
      if (deserializeJson(doc, lineBuf)) continue;

      const char* cmd    = doc["cmd"]    | "";
      const char* target = doc["target"] | "";
      const char* event  = doc["event"]  | "set";
      const char* macStr = doc["mac"]    | "";
      int val            = doc["val"]    | 0;

      if (strcmp(cmd, "ping") == 0) {
        sendToS3("pong", "c6", 1);
      } else if (strcmp(cmd, "espnow_send") == 0) {
        rememberDevice(target);
        broadcastEspNow(target, event, val);
      } else if (strcmp(cmd, "register") == 0) {
        rememberDevice(target);
        broadcastEspNow(target, "sync", 1);
        sendToS3("registered", target, 1);
      } else if (strcmp(cmd, "discover") == 0) {
        broadcastEspNow("all", "discover", 1);
      } else if (strcmp(cmd, "pair") == 0) {
        rememberDevice(target);
        uint8_t targetMac[6] = {0};
        if (parseMac(macStr, targetMac)) {
          sendEspNowUnicast(targetMac, target, "pair", 1);
        } else {
          broadcastEspNow(target, "pair", 1);
        }
      }
    } else if (linePos < sizeof(lineBuf) - 1) {
      lineBuf[linePos++] = c;
    } else {
      linePos = 0;
    }
  }
}

void drainEspNowQueue() {
  if (!rxQueue) return;
  RxItem item;
  while (xQueueReceive(rxQueue, &item, 0) == pdTRUE) {
    char macBuf[18];
    formatMac(item.mac, macBuf);
    Serial.printf("[ESP-NOW <- %s] Device=%s Event=%s Val=%ld\n",
                  macBuf, item.pkt.device, item.pkt.event, (long)item.pkt.value);
    rememberDevice(item.pkt.device);
    sendToS3(item.pkt.event, item.pkt.device, (int)item.pkt.value, macBuf);
  }
}

void setup() {
  Serial.begin(115200);
  delay(800);
  Serial.println("\n=== Cierra XIAO ESP32-C6 IoT Hub Boot ===");

  // 1. Activare switch RF -> antenă ceramică internă (LOW; HIGH pentru U.FL externă)
  pinMode(PIN_RF_PWR, OUTPUT);
  digitalWrite(PIN_RF_PWR, LOW);
  delay(50);
  pinMode(PIN_RF_ANT, OUTPUT);
  digitalWrite(PIN_RF_ANT, LOW);

  // 2. Pornire UART către XIAO S3 (115200 baud)
  S3Serial.begin(115200, SERIAL_8N1, PIN_UART_RX, PIN_UART_TX);

  // 3. Coadă sigură pentru pachetele ESP-NOW primite (cu tot cu MAC-ul nodului)
  rxQueue = xQueueCreate(16, sizeof(RxItem));

  // 4. Inițializare Wi-Fi STA + ESP-NOW pe canalul 1
  WiFi.mode(WIFI_STA);
  esp_wifi_set_channel(ESPNOW_CHANNEL, WIFI_SECOND_CHAN_NONE);
  Serial.printf("[C6] MAC Address: %s (Channel %u, Ceramic Antenna)\n",
                WiFi.macAddress().c_str(), ESPNOW_CHANNEL);

  if (esp_now_init() != ESP_OK) {
    Serial.println("[ESP-NOW] Eroare inițializare!");
    return;
  }

  esp_now_register_recv_cb(onEspNowRecv);

  // Înregistrare peer Broadcast pentru trimiterea comenzilor către noduri
  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, broadcastMac, 6);
  peer.channel = ESPNOW_CHANNEL;
  peer.encrypt = false;
  esp_now_add_peer(&peer);

  sendToS3("boot_ok", "c6", 1);
}

void loop() {
  pollS3Uart();
  drainEspNowQueue();
  delay(2);
}
