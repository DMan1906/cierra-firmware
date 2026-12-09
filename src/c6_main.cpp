#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <Update.h>
#include <esp_wifi.h>
#include <esp_now.h>
#include <esp_ota_ops.h>
#include <SHA2Builder.h>
#include <ArduinoJson.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <stdio.h>
#include <string.h>

// --- VERSIUNE FIRMWARE HUB C6 (pregătit OTA 1.96 MB pentru viitor suport Zigbee / Matter / Thread) ---
constexpr const char* FW_VERSION = "1.1.0";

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

// Cerere OTA primită pe UART de la XIAO S3 (executată curat în loop())
struct PendingC6Ota {
  bool   active = false;
  String ssid;
  String pass;
  String url;
  String sha256;
  String version;
};
PendingC6Ota pendingOta;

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
void sendToS3(const char* event, const char* device, int value, const char* macStr = nullptr, bool includeFw = false) {
  JsonDocument doc;
  doc["event"] = event;
  doc["device"] = device;
  doc["val"] = value;
  if (macStr && macStr[0] != '\0') {
    doc["mac"] = macStr;
  }
  if (includeFw) {
    doc["fw"] = FW_VERSION;
  }
  serializeJson(doc, S3Serial);
  S3Serial.println();
}

void sendOtaStatusToS3(const char* status, int pct, const char* msg = nullptr, const char* ver = nullptr) {
  JsonDocument doc;
  doc["event"] = "ota_status";
  doc["target"] = "c6";
  doc["device"] = "c6";
  doc["status"] = status;
  doc["pct"] = pct;
  doc["fw"] = FW_VERSION;
  if (ver && ver[0] != '\0') doc["version"] = ver;
  if (msg && msg[0] != '\0') doc["msg"] = msg;
  serializeJson(doc, S3Serial);
  S3Serial.println();
  Serial.printf("[C6 OTA] status=%s pct=%d msg=%s\n", status, pct, msg ? msg : "");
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

bool initEspNowHub() {
  WiFi.disconnect(true, false);
  WiFi.mode(WIFI_STA);
  esp_wifi_set_channel(ESPNOW_CHANNEL, WIFI_SECOND_CHAN_NONE);

  if (esp_now_init() != ESP_OK) {
    Serial.println("[ESP-NOW] Eroare inițializare!");
    return false;
  }

  esp_now_register_recv_cb(onEspNowRecv);

  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, broadcastMac, 6);
  peer.channel = ESPNOW_CHANNEL;
  peer.encrypt = false;
  esp_now_add_peer(&peer);
  return true;
}

// --- TRANSMISIE COMANDĂ ESP-NOW BROADCAST SPRE NODURI ---
void broadcastEspNow(const char* device, const char* event, int value, int repeats = 1) {
  CierraPacket pkt = {};
  strncpy(pkt.device, device, sizeof(pkt.device) - 1);
  strncpy(pkt.event, (event && event[0] != '\0') ? event : "set", sizeof(pkt.event) - 1);
  pkt.value = value;

  esp_err_t res = ESP_OK;
  for (int i = 0; i < repeats; i++) {
    res = esp_now_send(broadcastMac, (uint8_t*)&pkt, sizeof(pkt));
    if (i + 1 < repeats) delay(20);
  }
  Serial.printf("[ESP-NOW -> ALL x%d] Device=%s Event=%s Val=%d Status=%s\n",
                repeats, pkt.device, pkt.event, value, (res == ESP_OK) ? "OK" : "ERR");
}

// --- TRANSMISIE COMANDĂ ESP-NOW UNICAST (ACK hardware Wi-Fi MAC + retry) ---
void sendEspNowUnicast(const uint8_t mac[6], const char* device, const char* event, int value, int repeats = 2) {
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

  esp_err_t res = ESP_OK;
  for (int i = 0; i < repeats; i++) {
    res = esp_now_send(mac, (uint8_t*)&pkt, sizeof(pkt));
    delay(22);
  }

  if (addedTempPeer) {
    esp_now_del_peer(mac);
  }

  char macBuf[18];
  formatMac(mac, macBuf);
  Serial.printf("[ESP-NOW -> %s x%d] Device=%s Event=%s Val=%d Status=%s\n",
                macBuf, repeats, pkt.device, pkt.event, value, (res == ESP_OK) ? "OK" : "ERR");
}

// --- ACTUALIZARE FIRMWARE OTA HTTPS PENTRU XIAO ESP32-C6 HUB ---
void performC6Ota() {
  String ssid    = pendingOta.ssid;
  String pass    = pendingOta.pass;
  String url     = pendingOta.url;
  String shaExp  = pendingOta.sha256;
  String version = pendingOta.version;
  pendingOta.active = false;
  shaExp.toLowerCase();

  auto failAndRestore = [&](const char* msg) {
    Update.abort();
    WiFi.disconnect(true, false);
    delay(100);
    initEspNowHub();
    sendOtaStatusToS3("error", 0, msg, version.c_str());
  };

  if (ssid.isEmpty() || url.isEmpty()) {
    sendOtaStatusToS3("error", 0, "Lipsesc datele Wi-Fi sau URL-ul de update.", version.c_str());
    return;
  }

  sendOtaStatusToS3("wifi_connecting", 5, "Conectare C6 la Wi-Fi pentru update...", version.c_str());
  esp_now_deinit();
  WiFi.disconnect(true, false);
  delay(80);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(ssid.c_str(), pass.c_str());

  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && (millis() - t0) < 20000) {
    delay(150);
  }
  if (WiFi.status() != WL_CONNECTED) {
    failAndRestore("C6 nu s-a putut conecta la Wi-Fi.");
    return;
  }

  sendOtaStatusToS3("downloading", 10, "Descărcare firmware C6...", version.c_str());

  HTTPClient http;
  WiFiClientSecure tlsClient;
  WiFiClient plainClient;
  bool isHttps = url.startsWith("https://");
  bool began = false;

  if (isHttps) {
    tlsClient.setInsecure();
    tlsClient.setTimeout(15000);
    began = http.begin(tlsClient, url);
  } else {
    plainClient.setTimeout(15000);
    began = http.begin(plainClient, url);
  }

  if (!began) {
    failAndRestore("URL update C6 invalid.");
    return;
  }

  http.setTimeout(15000);
  http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);
  int httpCode = http.GET();
  if (httpCode != HTTP_CODE_OK) {
    String err = String("Serverul a răspuns HTTP ") + httpCode;
    http.end();
    failAndRestore(err.c_str());
    return;
  }

  int contentLen = http.getSize();
  if (contentLen <= 65536) {
    http.end();
    failAndRestore("Fișier firmware C6 invalid sau prea mic.");
    return;
  }

  if (!Update.begin((size_t)contentLen, U_FLASH)) {
    String err = String("Update.begin eșuat: ") + Update.errorString();
    http.end();
    failAndRestore(err.c_str());
    return;
  }

  SHA256Builder sha;
  sha.begin();

  WiFiClient* stream = http.getStreamPtr();
  uint8_t buf[2048];
  size_t written = 0;
  int lastPct = 10;
  uint32_t lastDataMs = millis();

  while (written < (size_t)contentLen) {
    int avail = stream->available();
    if (avail > 0) {
      size_t toRead = ((size_t)avail > sizeof(buf)) ? sizeof(buf) : (size_t)avail;
      size_t rem = (size_t)contentLen - written;
      if (toRead > rem) toRead = rem;
      int n = stream->readBytes(buf, toRead);
      if (n > 0) {
        lastDataMs = millis();
        if (Update.write(buf, (size_t)n) != (size_t)n) {
          http.end();
          failAndRestore("Eroare scriere Flash pe C6.");
          return;
        }
        sha.add(buf, (size_t)n);
        written += (size_t)n;
        int pct = 10 + (int)((written * 85ULL) / (size_t)contentLen);
        if (pct >= lastPct + 10 || written == (size_t)contentLen) {
          lastPct = pct;
          sendOtaStatusToS3("downloading", pct, "Instalare firmware C6...", version.c_str());
        }
      }
    } else {
      if (!http.connected() || (millis() - lastDataMs) > 15000) {
        http.end();
        failAndRestore("Descărcare întreruptă (timeout Wi-Fi).");
        return;
      }
      delay(5);
    }
  }

  http.end();

  sha.calculate();
  String shaHex = sha.toString();
  shaHex.toLowerCase();

  if (!shaExp.isEmpty() && shaExp != shaHex) {
    failAndRestore("Verificare SHA-256 eșuată (fișier corupt).");
    return;
  }

  if (!Update.end(true)) {
    String err = String("Finalizare OTA C6 eșuată: ") + Update.errorString();
    failAndRestore(err.c_str());
    return;
  }

  sendOtaStatusToS3("rebooting", 100, "C6 actualizat! Repornire...", version.c_str());
  S3Serial.flush();
  delay(450);
  ESP.restart();
}

// --- CITIRE NON-BLOCANTĂ COMENZI DE LA XIAO S3 PRIN UART ---
void pollS3Uart() {
  static char lineBuf[640];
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
        sendToS3("pong", "c6", 1, nullptr, true);
      } else if (strcmp(cmd, "espnow_send") == 0) {
        rememberDevice(target);
        bool isIdempotent = (strcmp(event, "set") == 0 || strcmp(event, "sync") == 0);
        uint8_t targetMac[6] = {0};
        if (strcasecmp(target, "all") != 0 && parseMac(macStr, targetMac)) {
          sendEspNowUnicast(targetMac, target, event, val, isIdempotent ? 2 : 1);
          if (isIdempotent) {
            broadcastEspNow(target, event, val, 1);
          }
        } else {
          // 3 pachete la 20 ms pentru comenzile idempotente 'set' -> 99.9% livrare chiar lângă traficul Wi-Fi al S3!
          broadcastEspNow(target, event, val, isIdempotent ? 3 : 1);
        }
      } else if (strcmp(cmd, "register") == 0) {
        rememberDevice(target);
        broadcastEspNow(target, "sync", 1, 2);
        sendToS3("registered", target, 1);
      } else if (strcmp(cmd, "discover") == 0) {
        broadcastEspNow("all", "discover", 1, 2);
      } else if (strcmp(cmd, "pair") == 0) {
        rememberDevice(target);
        uint8_t targetMac[6] = {0};
        if (parseMac(macStr, targetMac)) {
          sendEspNowUnicast(targetMac, target, "pair", 1, 2);
        } else {
          broadcastEspNow(target, "pair", 1, 2);
        }
      } else if (strcmp(cmd, "ota_start") == 0) {
        pendingOta.ssid    = String(doc["ssid"]    | "");
        pendingOta.pass    = String(doc["pass"]    | "");
        pendingOta.url     = String(doc["url"]     | "");
        pendingOta.sha256  = String(doc["sha256"]  | "");
        pendingOta.version = String(doc["version"] | "");
        pendingOta.active  = true;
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
  Serial.printf("\n=== Cierra XIAO ESP32-C6 IoT Hub v%s Boot ===\n", FW_VERSION);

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
  if (initEspNowHub()) {
    Serial.printf("[C6] MAC Address: %s (Channel %u, Ceramic Antenna)\n",
                  WiFi.macAddress().c_str(), ESPNOW_CHANNEL);
    // Confirmă imaginea OTA ca validă (dacă un viitor firmware crash-uiește înainte de aici, revine automat la versiunea veche!)
    esp_ota_mark_app_valid_cancel_rollback();
  }

  sendToS3("boot_ok", "c6", 1, nullptr, true);
}

void loop() {
  pollS3Uart();
  if (pendingOta.active) {
    performC6Ota();
  }
  drainEspNowQueue();
  delay(2);
}
