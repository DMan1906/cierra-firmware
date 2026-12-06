#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <WiFiUdp.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <LittleFS.h>
#include <math.h>
#include <string.h>

// --- CONFIGURARE REȚEA, CLOUD DOKPLOY, MQTT & UDP ---
const char* WIFI_SSID   = "DIGI-H5FA";
const char* WIFI_PASS   = "As6hfz7Yub";

// Lasă CLOUD_HOST gol ("") pentru mod doar LAN, sau pune domeniul tău Dokploy (ex. "cierra.domeniul-tau.ro")
const char*        CLOUD_HOST = "";
constexpr uint16_t CLOUD_PORT = 443;   // 443 pentru Dokploy HTTPS (wss://), 8000 pentru test local ws://
constexpr bool     CLOUD_TLS  = true;  // true = wss:// (Dokploy), false = ws://

const char* MQTT_BROKER = "192.168.1.100"; // IP server Mosquitto / FastAPI (opțional)
constexpr int      MQTT_PORT      = 1883;
constexpr uint16_t UDP_AUDIO_PORT = 4444;  // Receptor streaming PCM 24 kHz stereo 16-bit + discovery
constexpr uint16_t UDP_CMD_PORT   = 4445;  // Receptor comenzi JSON directe din WebApp

// --- PINOUT XIAO ESP32-S3 (conform Schema 1 & Schema 2) ---
constexpr int PIN_AUDIO_L = 1;   // D0 -> R1(220) / R2(47) / C1(0.47uF) / C2(2.2uF) -> PAM8403 L
constexpr int PIN_AUDIO_R = 2;   // D1 -> R1(220) / R2(47) / C1(0.47uF) / C2(2.2uF) -> PAM8403 B (R)
constexpr int PIN_UART_TX = 43;  // D6 -> XIAO C6 D7 (RX)
constexpr int PIN_UART_RX = 44;  // D7 -> XIAO C6 D6 (TX)

// --- PARAMETRI AUDIO PWM (10-bit @ 78.125 kHz pe APB 80 MHz) ---
constexpr uint32_t PWM_FREQ_HZ        = 78125;
constexpr uint8_t  PWM_RES_BITS       = 10;
constexpr int      PWM_MID            = 512;   // Punct median 1.65V
constexpr int32_t  PWM_MAX_AMP        = 500;   // Rezoluție completă 10-bit (după atenuatorul hardware 220/47 ohm)
constexpr uint32_t SAMPLE_RATE        = 24000; // Streaming UDP: 24 kHz stereo 16-bit
constexpr uint32_t TONE_FADE_MS       = 5;     // Rampă fade-in/fade-out 5 ms anti-clic

// --- RING BUFFER LOCK-FREE PENTRU STREAMING UDP (32 KB = ~340 ms) ---
constexpr uint32_t RING_SIZE       = 32768; // Putere a lui 2
constexpr uint32_t RING_MASK       = RING_SIZE - 1;
constexpr uint32_t START_THRESHOLD = 8192;  // Pre-buffer ~85 ms

uint8_t ringBuf[RING_SIZE];
volatile uint32_t writePos = 0;
volatile uint32_t readPos  = 0;

// --- STARE GLOBALĂ & COMENZI AUDIO ---
enum ToneType { TONE_NONE, TONE_STARTUP_TEST, TONE_NOTIFY, TONE_ALERT };

char deviceUuid[40] = {0};
char pendingWavPath[64] = {0};

volatile ToneType pendingTone      = TONE_STARTUP_TEST;
volatile bool     pendingWavFlag   = false;
volatile bool     audioReady       = false;
volatile bool     littleFsReady    = false;
volatile bool     c6Online         = false;
volatile bool     isPlayingUdp     = false;
volatile int32_t  volumePercent    = 100;  // 0..100% -> 0..PWM_MAX_AMP
volatile uint32_t pwmActualFreq    = 0;
volatile uint32_t udpPacketsRx     = 0;
volatile uint32_t udpBytesRx       = 0;
volatile uint32_t udpBytesDrop     = 0;
volatile uint32_t audioUnderruns   = 0;

HardwareSerial C6Serial(1);
WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);
WiFiUDP udpAudio;
WiFiUDP udpCmd;

// Client WebSocket outbound către serverul Dokploy (fără librării externe)
WiFiClientSecure wsTlsClient;
WiFiClient       wsPlainClient;
Client*          wsClient         = nullptr;
volatile bool    cloudWsConnected = false;

IPAddress lastControllerIp(0, 0, 0, 0);
uint16_t  lastControllerEventPort = 4446;

void enqueueAudioPcm(const uint8_t* data, size_t len) {
  len &= ~3U; // Aliniere la frame-uri stereo 16-bit (4 bytes)
  if (len == 0) return;

  uint32_t used = writePos - readPos;
  if ((RING_SIZE - used) >= (uint32_t)len) {
    uint32_t pos = writePos & RING_MASK;
    uint32_t tailSpace = RING_SIZE - pos;
    uint32_t firstPart = ((uint32_t)len < tailSpace) ? (uint32_t)len : tailSpace;
    memcpy(ringBuf + pos, data, firstPart);
    if ((uint32_t)len > firstPart) {
      memcpy(ringBuf, data + firstPart, (uint32_t)len - firstPart);
    }
    __sync_synchronize();
    writePos += (uint32_t)len;
    udpPacketsRx = udpPacketsRx + 1;
    udpBytesRx += (uint32_t)len;
  } else {
    udpBytesDrop += (uint32_t)len;
  }
}

bool wsSendFrame(uint8_t opcode, const uint8_t* payload, size_t len) {
  if (!cloudWsConnected || !wsClient || !wsClient->connected()) return false;
  if (len > 1024) len = 1024;

  uint8_t header[8];
  size_t hlen = 0;
  header[hlen++] = (uint8_t)(0x80 | (opcode & 0x0F));
  if (len < 126) {
    header[hlen++] = (uint8_t)(0x80 | len);
  } else {
    header[hlen++] = (uint8_t)(0x80 | 126);
    header[hlen++] = (uint8_t)((len >> 8) & 0xFF);
    header[hlen++] = (uint8_t)(len & 0xFF);
  }
  const uint8_t mask[4] = {0x5A, 0xC3, 0x3C, 0xA5};
  memcpy(header + hlen, mask, 4);
  hlen += 4;

  if (wsClient->write(header, hlen) != hlen) return false;
  if (len > 0 && payload) {
    uint8_t masked[1024];
    for (size_t i = 0; i < len; i++) {
      masked[i] = payload[i] ^ mask[i & 3U];
    }
    if (wsClient->write(masked, len) != len) return false;
  }
  return true;
}

bool wsSendText(const char* text) {
  if (!text) return false;
  return wsSendFrame(0x01, (const uint8_t*)text, strlen(text));
}

bool wsReadExact(uint8_t* dst, size_t len, uint32_t timeoutMs = 250) {
  size_t got = 0;
  uint32_t t0 = millis();
  while (got < len) {
    if (!wsClient || !wsClient->connected()) return false;
    int avail = wsClient->available();
    if (avail > 0) {
      int n = wsClient->read(dst + got, len - got);
      if (n > 0) got += (size_t)n;
    } else {
      if (millis() - t0 > timeoutMs) return false;
      vTaskDelay(pdMS_TO_TICKS(1));
    }
  }
  return true;
}

void wsDisconnect() {
  if (wsClient) wsClient->stop();
  cloudWsConnected = false;
}

// --- GENERARE UUID UNIC DIN EFUSE MAC ---
void initDeviceUuid() {
  uint64_t mac = ESP.getEfuseMac();
  uint32_t low = (uint32_t)(mac & 0xFFFFFFFFULL);
  uint16_t hi  = (uint16_t)((mac >> 32) & 0xFFFFULL);
  // Format UUID determinist (stabil între reboot-uri, unic per placă)
  snprintf(deviceUuid, sizeof(deviceUuid),
           "c1e44a00-%04x-4%03x-8%03x-%08lx%04x",
           (unsigned)hi,
           (unsigned)((low >> 20) & 0x0FFFU),
           (unsigned)((low >> 8) & 0x0FFFU),
           (unsigned long)low,
           (unsigned)hi);
}

inline int32_t currentAmplitude() {
  int32_t v = volumePercent;
  if (v < 0) v = 0;
  if (v > 100) v = 100;
  return (PWM_MAX_AMP * v) / 100;
}

inline int clampPwmDuty(int val) {
  if (val < 0) return 0;
  if (val > 1023) return 1023;
  return val;
}

// --- TRIMITERE COMANDĂ JSON CĂTRE XIAO C6 PRIN UART ---
void sendToC6(const char* cmd, const char* target, int value, const char* event = nullptr) {
  JsonDocument doc;
  doc["cmd"] = cmd;
  doc["target"] = target;
  doc["val"] = value;
  if (event && event[0] != '\0') {
    doc["event"] = event;
  }
  serializeJson(doc, C6Serial);
  C6Serial.println();
}

// --- GENERARE TON STEREO PWM CU RAMPĂ FADE-IN / FADE-OUT DE 5 MS ---
// channel: 0 = Left, 1 = Right, 2 = Both
void playTonePWM(float freqHz, uint32_t durationMs, uint8_t channel) {
  if (!audioReady || durationMs == 0) return;

  const uint32_t totalSamples = (SAMPLE_RATE * durationMs) / 1000;
  uint32_t fadeSamples = (SAMPLE_RATE * TONE_FADE_MS) / 1000;
  if (fadeSamples * 2 > totalSamples) fadeSamples = totalSamples / 2;

  const float phaseInc = (2.0f * (float)M_PI * freqHz) / (float)SAMPLE_RATE;
  float phase = 0.0f;
  int64_t startUs = esp_timer_get_time();

  for (uint32_t i = 0; i < totalSamples; i++) {
    float env = 1.0f;
    if (fadeSamples > 0) {
      if (i < fadeSamples) {
        env = (float)i / (float)fadeSamples;
      } else if (i >= totalSamples - fadeSamples) {
        env = (float)(totalSamples - 1 - i) / (float)fadeSamples;
      }
    }

    float amp = (float)currentAmplitude() * env;
    int sample = clampPwmDuty(PWM_MID + (int)(sinf(phase) * amp));

    ledcWrite(PIN_AUDIO_L, (channel == 0 || channel == 2) ? sample : PWM_MID);
    ledcWrite(PIN_AUDIO_R, (channel == 1 || channel == 2) ? sample : PWM_MID);

    phase += phaseInc;
    if (phase >= 2.0f * (float)M_PI) phase -= 2.0f * (float)M_PI;

    int64_t targetUs = startUs + ((int64_t)(i + 1) * 1000000LL) / SAMPLE_RATE;
    while (esp_timer_get_time() < targetUs) {}

    if ((i & 511U) == 0) taskYIELD();
  }

  ledcWrite(PIN_AUDIO_L, PWM_MID);
  ledcWrite(PIN_AUDIO_R, PWM_MID);
}

// --- REDARE FIȘIER .WAV (PCM 8/16-BIT) DIN LITTLEFS ÎNCĂRCAT ÎN PSRAM ---
void playWavFromLittleFS(const char* path) {
  if (!audioReady || !littleFsReady || !path || path[0] == '\0') {
    Serial.println("[WAV] LittleFS sau audio indisponibil.");
    return;
  }

  File f = LittleFS.open(path, "r");
  if (!f || f.isDirectory()) {
    Serial.printf("[WAV] Fișierul nu există în LittleFS: %s\n", path);
    return;
  }

  size_t fileSize = f.size();
  if (fileSize < 44) {
    Serial.println("[WAV] Fișier prea mic pentru header WAV.");
    f.close();
    return;
  }

  uint8_t* buf = (uint8_t*)ps_malloc(fileSize);
  bool usedPsram = (buf != nullptr);
  if (!buf) {
    buf = (uint8_t*)malloc(fileSize);
  }
  if (!buf) {
    Serial.printf("[WAV] Memorie insuficientă pentru %u bytes.\n", (unsigned)fileSize);
    f.close();
    return;
  }

  size_t bytesRead = f.read(buf, fileSize);
  f.close();
  if (bytesRead < 44 || memcmp(buf, "RIFF", 4) != 0 || memcmp(buf + 8, "WAVE", 4) != 0) {
    Serial.println("[WAV] Header RIFF/WAVE invalid.");
    free(buf);
    return;
  }

  uint16_t audioFormat = 0;
  uint16_t numChannels = 0;
  uint32_t wavSampleRate = 0;
  uint16_t bitsPerSample = 0;
  const uint8_t* dataPtr = nullptr;
  uint32_t dataSize = 0;

  size_t pos = 12;
  while (pos + 8 <= bytesRead) {
    uint32_t chunkSize = (uint32_t)buf[pos + 4] |
                         ((uint32_t)buf[pos + 5] << 8) |
                         ((uint32_t)buf[pos + 6] << 16) |
                         ((uint32_t)buf[pos + 7] << 24);
    if (pos + 8 + chunkSize > bytesRead) break;

    if (memcmp(buf + pos, "fmt ", 4) == 0 && chunkSize >= 16) {
      audioFormat   = (uint16_t)buf[pos + 8] | ((uint16_t)buf[pos + 9] << 8);
      numChannels   = (uint16_t)buf[pos + 10] | ((uint16_t)buf[pos + 11] << 8);
      wavSampleRate = (uint32_t)buf[pos + 12] |
                      ((uint32_t)buf[pos + 13] << 8) |
                      ((uint32_t)buf[pos + 14] << 16) |
                      ((uint32_t)buf[pos + 15] << 24);
      bitsPerSample = (uint16_t)buf[pos + 22] | ((uint16_t)buf[pos + 23] << 8);
    } else if (memcmp(buf + pos, "data", 4) == 0) {
      dataPtr = buf + pos + 8;
      dataSize = chunkSize;
      break;
    }

    pos += 8 + chunkSize + (chunkSize & 1U);
  }

  if (audioFormat != 1 || !dataPtr || dataSize == 0 || wavSampleRate == 0 ||
      (numChannels != 1 && numChannels != 2) ||
      (bitsPerSample != 8 && bitsPerSample != 16)) {
    Serial.printf("[WAV] Format nesuportat (fmt=%u ch=%u sr=%lu bits=%u)\n",
                  audioFormat, numChannels, (unsigned long)wavSampleRate, bitsPerSample);
    free(buf);
    return;
  }

  uint32_t bytesPerFrame = (uint32_t)numChannels * (bitsPerSample / 8U);
  uint32_t totalFrames = dataSize / bytesPerFrame;
  uint32_t fadeFrames = (wavSampleRate * TONE_FADE_MS) / 1000;
  if (fadeFrames * 2 > totalFrames) fadeFrames = totalFrames / 2;

  Serial.printf("[WAV] Redare %s din %s (%u ch, %lu Hz, %u-bit, %lu frames)\n",
                path, usedPsram ? "PSRAM" : "RAM",
                numChannels, (unsigned long)wavSampleRate, bitsPerSample, (unsigned long)totalFrames);

  int64_t startUs = esp_timer_get_time();
  for (uint32_t i = 0; i < totalFrames; i++) {
    const uint8_t* frame = dataPtr + (size_t)i * bytesPerFrame;
    int32_t sL = 0;
    int32_t sR = 0;

    if (bitsPerSample == 8) {
      sL = ((int32_t)frame[0] - 128) << 8;
      sR = (numChannels == 2) ? (((int32_t)frame[1] - 128) << 8) : sL;
    } else {
      int16_t vL = 0, vR = 0;
      memcpy(&vL, frame, 2);
      if (numChannels == 2) memcpy(&vR, frame + 2, 2);
      else vR = vL;
      sL = vL;
      sR = vR;
    }

    int32_t amp = currentAmplitude();
    if (fadeFrames > 0) {
      if (i < fadeFrames) {
        amp = (amp * (int32_t)i) / (int32_t)fadeFrames;
      } else if (i >= totalFrames - fadeFrames) {
        amp = (amp * (int32_t)(totalFrames - 1 - i)) / (int32_t)fadeFrames;
      }
    }

    int outL = clampPwmDuty(PWM_MID + ((sL * amp) >> 15));
    int outR = clampPwmDuty(PWM_MID + ((sR * amp) >> 15));
    ledcWrite(PIN_AUDIO_L, outL);
    ledcWrite(PIN_AUDIO_R, outR);

    int64_t targetUs = startUs + ((int64_t)(i + 1) * 1000000LL) / (int64_t)wavSampleRate;
    while (esp_timer_get_time() < targetUs) {}

    if ((i & 511U) == 0) taskYIELD();
  }

  ledcWrite(PIN_AUDIO_L, PWM_MID);
  ledcWrite(PIN_AUDIO_R, PWM_MID);
  free(buf);
}

// --- CORE 1: TASK AUDIO DEDICAT (PWM 10-bit @ 78.125 kHz) ---
void audioTask(void* pvParameters) {
  // Core 3.x/4.x folosește implicit XTAL 40 MHz pe ESP32-S3 (max ~39 kHz @ 10-bit).
  // Comutăm pe APB 80 MHz pentru a obține exact 78.125 kHz @ 10-bit.
  bool clkOk = ledcSetClockSource(LEDC_USE_APB_CLK);
  const uint32_t candidateFreqs[] = {PWM_FREQ_HZ, 78000, 62500};
  bool attached = false;

  for (size_t idx = 0; idx < 3 && !attached; idx++) {
    uint32_t f = candidateFreqs[idx];
    bool okL = ledcAttach(PIN_AUDIO_L, f, PWM_RES_BITS);
    bool okR = okL && ledcAttach(PIN_AUDIO_R, f, PWM_RES_BITS);
    if (okL && okR) {
      ledcWrite(PIN_AUDIO_L, PWM_MID);
      ledcWrite(PIN_AUDIO_R, PWM_MID);
      pwmActualFreq = ledcReadFreq(PIN_AUDIO_L);
      attached = true;
    } else {
      if (okL) ledcDetach(PIN_AUDIO_L);
      if (okR) ledcDetach(PIN_AUDIO_R);
    }
  }

  audioReady = attached;
  if (audioReady) {
    Serial.printf("[AUDIO] PWM 10-bit OK (APB 80MHz): freq=%lu Hz, mid=%d, maxAmp=%ld\n",
                  (unsigned long)pwmActualFreq, PWM_MID, (long)PWM_MAX_AMP);
  } else {
    Serial.printf("[AUDIO] EROARE init PWM! clkOk=%d\n", clkOk);
    for (;;) {
      vTaskDelay(pdMS_TO_TICKS(1000));
    }
  }

  bool playingUdp = false;
  int64_t startUs = 0;
  uint64_t framesPlayed = 0;

  for (;;) {
    // 1. Prioritate pentru redare fișier WAV din LittleFS/PSRAM
    if (pendingWavFlag) {
      pendingWavFlag = false;
      playingUdp = false;
      isPlayingUdp = false;
      char pathCopy[64];
      strncpy(pathCopy, pendingWavPath, sizeof(pathCopy) - 1);
      pathCopy[sizeof(pathCopy) - 1] = '\0';
      playWavFromLittleFS(pathCopy);
      continue;
    }

    // 2. Tonuri locale (startup / notify / alert) cu fade 5 ms
    ToneType job = pendingTone;
    if (job != TONE_NONE) {
      pendingTone = TONE_NONE;
      playingUdp = false;
      isPlayingUdp = false;

      if (job == TONE_STARTUP_TEST) {
        Serial.println("[AUDIO] Startup test: Stanga (440Hz) -> Dreapta (554Hz) -> Ambele (659Hz)");
        playTonePWM(440.0f, 300, 0);
        vTaskDelay(pdMS_TO_TICKS(100));
        playTonePWM(554.37f, 300, 1);
        vTaskDelay(pdMS_TO_TICKS(100));
        playTonePWM(659.25f, 400, 2);
      } else if (job == TONE_NOTIFY) {
        playTonePWM(587.33f, 150, 2);
        vTaskDelay(pdMS_TO_TICKS(50));
        playTonePWM(880.0f, 200, 2);
      } else if (job == TONE_ALERT) {
        for (int k = 0; k < 2; k++) {
          playTonePWM(1000.0f, 180, 2);
          vTaskDelay(pdMS_TO_TICKS(100));
        }
      }
      continue;
    }

    // 3. Streaming live UDP (24 kHz stereo 16-bit PCM)
    uint32_t available = writePos - readPos;
    if (!playingUdp) {
      if (available >= START_THRESHOLD) {
        playingUdp = true;
        isPlayingUdp = true;
        startUs = esp_timer_get_time();
        framesPlayed = 0;
      } else {
        vTaskDelay(pdMS_TO_TICKS(5));
        continue;
      }
    }

    if (available < 4) {
      playingUdp = false;
      isPlayingUdp = false;
      audioUnderruns = audioUnderruns + 1;
      ledcWrite(PIN_AUDIO_L, PWM_MID);
      ledcWrite(PIN_AUDIO_R, PWM_MID);
      vTaskDelay(pdMS_TO_TICKS(5));
      continue;
    }

    uint32_t idx = readPos & RING_MASK;
    int16_t sL = 0, sR = 0;
    memcpy(&sL, ringBuf + idx, 2);
    memcpy(&sR, ringBuf + idx + 2, 2);
    __sync_synchronize();
    readPos += 4;

    int32_t amp = currentAmplitude();
    int outL = clampPwmDuty(PWM_MID + (((int32_t)sL * amp) >> 15));
    int outR = clampPwmDuty(PWM_MID + (((int32_t)sR * amp) >> 15));
    ledcWrite(PIN_AUDIO_L, outL);
    ledcWrite(PIN_AUDIO_R, outR);

    framesPlayed++;
    if ((framesPlayed & 1U) == 0) {
      uint32_t curAvail = writePos - readPos;
      if (curAvail > 24576) startUs -= 1;      // >75% plin: accelerează ușor (~1.2%)
      else if (curAvail < 3072) startUs += 1;  // <10% plin: încetinește ușor (~1.2%)
    }

    int64_t targetUs = startUs + ((int64_t)framesPlayed * 1000000LL) / SAMPLE_RATE;
    int64_t nowUs = esp_timer_get_time();
    if (nowUs - targetUs > 50000) {
      startUs = nowUs;
      framesPlayed = 0;
    } else {
      while (esp_timer_get_time() < targetUs) {}
    }

    if ((framesPlayed & 511U) == 0) taskYIELD();
  }
}

// --- PROCESARE COMANDĂ JSON (comună pentru MQTT și UDP 4445) ---
void handleJsonCommand(const JsonDocument& doc, JsonDocument* ackOut = nullptr) {
  const char* action = doc["action"] | "";
  Serial.printf("[CMD] Acțiune primită: %s\n", action);

  if (ackOut) {
    (*ackOut)["ok"] = true;
    (*ackOut)["uuid"] = deviceUuid;
    (*ackOut)["action"] = action;
  }

  if (strcmp(action, "test_audio") == 0) {
    pendingTone = TONE_STARTUP_TEST;
  } else if (strcmp(action, "notify") == 0) {
    pendingTone = TONE_NOTIFY;
  } else if (strcmp(action, "alert") == 0) {
    pendingTone = TONE_ALERT;
  } else if (strcmp(action, "relay") == 0 || strcmp(action, "device") == 0) {
    int state = doc["state"].is<int>() ? (int)doc["state"] : (int)(doc["val"] | 0);
    const char* dev = doc["device"] | "lampa";
    const char* ev  = doc["event"]  | "set";
    bool silent = doc["silent"] | false;
    sendToC6("espnow_send", dev, state, ev);
    if (!silent) pendingTone = TONE_NOTIFY;
    if (ackOut) {
      (*ackOut)["device"] = dev;
      (*ackOut)["state"] = state;
    }
  } else if (strcmp(action, "register_device") == 0) {
    const char* dev = doc["device"] | "";
    if (dev[0] != '\0') {
      sendToC6("register", dev, 1);
    }
    if (ackOut) (*ackOut)["device"] = dev;
  } else if (strcmp(action, "play_wav") == 0) {
    const char* file = doc["file"] | "/test.wav";
    strncpy(pendingWavPath, file, sizeof(pendingWavPath) - 1);
    pendingWavPath[sizeof(pendingWavPath) - 1] = '\0';
    pendingWavFlag = true;
  } else if (strcmp(action, "volume") == 0) {
    int vol = doc["val"].is<int>() ? (int)doc["val"] : (int)(doc["volume"] | 100);
    if (vol < 0) vol = 0;
    if (vol > 100) vol = 100;
    volumePercent = vol;
    if (ackOut) (*ackOut)["volume"] = vol;
  } else if (strcmp(action, "ping_c6") == 0) {
    sendToC6("ping", "c6", 1);
  } else if (strcmp(action, "ping") == 0) {
    if (ackOut) {
      (*ackOut)["ip"] = WiFi.localIP().toString();
      (*ackOut)["c6_online"] = c6Online;
      (*ackOut)["volume"] = (int)volumePercent;
      (*ackOut)["playing"] = isPlayingUdp;
    }
  }
}

void onMqttMessage(char* topic, byte* payload, unsigned int length) {
  JsonDocument doc;
  if (deserializeJson(doc, payload, length)) return;
  handleJsonCommand(doc);
}

void publishMqttStatus() {
  if (!mqtt.connected()) return;
  JsonDocument doc;
  doc["online"] = true;
  doc["uuid"] = deviceUuid;
  doc["ip"] = WiFi.localIP().toString();
  doc["audio_port"] = UDP_AUDIO_PORT;
  doc["cmd_port"] = UDP_CMD_PORT;
  doc["volume"] = (int)volumePercent;
  doc["c6_online"] = c6Online;
  char out[256];
  serializeJson(doc, out, sizeof(out));
  mqtt.publish("cierra/status", out, true);
}

void ensureMqttConnection() {
  if (WiFi.status() != WL_CONNECTED || mqtt.connected()) return;
  static uint32_t lastAttempt = 0;
  uint32_t now = millis();
  if (now - lastAttempt < 10000) return;
  lastAttempt = now;

  String clientId = String("cierra-s3-") + String(deviceUuid).substring(24);
  if (mqtt.connect(clientId.c_str())) {
    Serial.println("[MQTT] Conectat!");
    mqtt.subscribe("cierra/cmd");
    String uuidTopic = String("cierra/") + deviceUuid + "/cmd";
    mqtt.subscribe(uuidTopic.c_str());
    publishMqttStatus();
  }
}

// --- CITIRE NON-BLOCANTĂ EVENIMENTE DE LA XIAO C6 PRIN UART ---
void pollC6Uart() {
  static char lineBuf[256];
  static size_t linePos = 0;

  while (C6Serial.available()) {
    char c = (char)C6Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      lineBuf[linePos] = '\0';
      linePos = 0;
      if (lineBuf[0] == '\0') continue;

      Serial.printf("[UART <- C6] %s\n", lineBuf);
      JsonDocument doc;
      if (!deserializeJson(doc, lineBuf)) {
        const char* event = doc["event"] | "";
        if (strcmp(event, "boot_ok") == 0 || strcmp(event, "pong") == 0) {
          c6Online = true;
        } else if (strcmp(event, "motion") == 0) {
          pendingTone = TONE_ALERT;
        }
        if (mqtt.connected()) {
          mqtt.publish("cierra/events", lineBuf);
        }
        if (lastControllerIp != IPAddress(0, 0, 0, 0)) {
          udpCmd.beginPacket(lastControllerIp, lastControllerEventPort);
          udpCmd.write((const uint8_t*)lineBuf, strlen(lineBuf));
          udpCmd.endPacket();
        }
        if (cloudWsConnected) {
          wsSendText(lineBuf);
        }
      }
    } else if (linePos < sizeof(lineBuf) - 1) {
      lineBuf[linePos++] = c;
    } else {
      linePos = 0;
    }
  }
}

void pollUdpAudio() {
  uint8_t pkt[1460];
  int packetSize = udpAudio.parsePacket();
  while (packetSize > 0) {
    int len = udpAudio.read(pkt, sizeof(pkt));
    if (len == 15 && memcmp(pkt, "CIERRA_DISCOVER", 15) == 0) {
      JsonDocument resp;
      resp["type"] = "CIERRA_S3";
      resp["uuid"] = deviceUuid;
      resp["ip"] = WiFi.localIP().toString();
      resp["audio_port"] = UDP_AUDIO_PORT;
      resp["cmd_port"] = UDP_CMD_PORT;
      resp["volume"] = (int)volumePercent;
      resp["c6_online"] = c6Online;
      char out[256];
      size_t n = serializeJson(resp, out, sizeof(out));
      udpAudio.beginPacket(udpAudio.remoteIP(), udpAudio.remotePort());
      udpAudio.write((const uint8_t*)out, n);
      udpAudio.endPacket();
      packetSize = udpAudio.parsePacket();
      continue;
    }

    if (len > 0) {
      enqueueAudioPcm(pkt, (size_t)len);
    }
    packetSize = udpAudio.parsePacket();
  }
}

void pollCloudWebSocket() {
  if (!CLOUD_HOST || CLOUD_HOST[0] == '\0') return;

  static uint32_t lastReconnectMs = 0;
  static uint32_t lastPingMs = 0;

  if (!cloudWsConnected || !wsClient || !wsClient->connected()) {
    if (cloudWsConnected) {
      Serial.println("[CLOUD] WebSocket deconectat.");
      wsDisconnect();
    }
    if (millis() - lastReconnectMs < 5000) return;
    lastReconnectMs = millis();

    if (CLOUD_TLS) {
      wsTlsClient.setInsecure();
      wsTlsClient.setTimeout(3);
      wsClient = &wsTlsClient;
    } else {
      wsPlainClient.setTimeout(3);
      wsClient = &wsPlainClient;
    }

    Serial.printf("[CLOUD] Conectare %s://%s:%u/ws/speaker/%s ...\n",
                  CLOUD_TLS ? "wss" : "ws", CLOUD_HOST, CLOUD_PORT, deviceUuid);
    if (!wsClient->connect(CLOUD_HOST, CLOUD_PORT)) {
      Serial.println("[CLOUD] Conexiune TCP eșuată.");
      return;
    }

    char req[384];
    snprintf(req, sizeof(req),
             "GET /ws/speaker/%s HTTP/1.1\r\n"
             "Host: %s\r\n"
             "Upgrade: websocket\r\n"
             "Connection: Upgrade\r\n"
             "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
             "Sec-WebSocket-Version: 13\r\n\r\n",
             deviceUuid, CLOUD_HOST);
    wsClient->write((const uint8_t*)req, strlen(req));

    String respHeaders;
    uint32_t t0 = millis();
    while (millis() - t0 < 3000) {
      while (wsClient->available()) {
        respHeaders += (char)wsClient->read();
        if (respHeaders.endsWith("\r\n\r\n")) break;
      }
      if (respHeaders.endsWith("\r\n\r\n")) break;
      vTaskDelay(pdMS_TO_TICKS(5));
    }

    if (respHeaders.indexOf(" 101 ") < 0) {
      Serial.println("[CLOUD] Handshake WebSocket respins.");
      wsDisconnect();
      return;
    }

    cloudWsConnected = true;
    lastPingMs = millis();
    Serial.println("[CLOUD] WebSocket conectat la Dokploy!");

    JsonDocument hello;
    hello["type"] = "hello";
    hello["uuid"] = deviceUuid;
    hello["ip"] = WiFi.localIP().toString();
    hello["volume"] = (int)volumePercent;
    hello["c6_online"] = c6Online;
    char out[256];
    serializeJson(hello, out, sizeof(out));
    wsSendText(out);
    return;
  }

  // Keepalive ping la 20s pentru Traefik/Dokploy
  if (millis() - lastPingMs >= 20000) {
    lastPingMs = millis();
    wsSendFrame(0x09, nullptr, 0);
  }

  // Citire frame-uri primite de la serverul Dokploy (binary = PCM audio, text = comenzi JSON)
  static uint8_t wsBuf[1536];
  while (wsClient->available() >= 2) {
    uint8_t hdr[2];
    if (!wsReadExact(hdr, 2, 100)) {
      wsDisconnect();
      return;
    }
    uint8_t opcode = hdr[0] & 0x0F;
    bool masked = (hdr[1] & 0x80) != 0;
    size_t payLen = hdr[1] & 0x7F;

    if (payLen == 126) {
      uint8_t ext[2];
      if (!wsReadExact(ext, 2, 100)) { wsDisconnect(); return; }
      payLen = ((size_t)ext[0] << 8) | ext[1];
    } else if (payLen == 127) {
      wsDisconnect();
      return;
    }

    uint8_t maskKey[4] = {0, 0, 0, 0};
    if (masked && !wsReadExact(maskKey, 4, 100)) {
      wsDisconnect();
      return;
    }

    if (payLen > sizeof(wsBuf) - 1) {
      // Sare peste frame-uri prea mari fără să rupă sincronizarea
      size_t rem = payLen;
      while (rem > 0) {
        size_t chunk = (rem < sizeof(wsBuf)) ? rem : sizeof(wsBuf);
        if (!wsReadExact(wsBuf, chunk, 250)) { wsDisconnect(); return; }
        rem -= chunk;
      }
      continue;
    }

    if (payLen > 0 && !wsReadExact(wsBuf, payLen, 250)) {
      wsDisconnect();
      return;
    }
    if (masked) {
      for (size_t i = 0; i < payLen; i++) wsBuf[i] ^= maskKey[i & 3U];
    }

    if (opcode == 0x02) {
      // Binary frame: 24 kHz stereo 16-bit PCM (YouTube Music / Groq TTS)
      enqueueAudioPcm(wsBuf, payLen);
    } else if (opcode == 0x01) {
      // Text frame: comandă JSON
      wsBuf[payLen] = '\0';
      JsonDocument doc;
      if (!deserializeJson(doc, (const char*)wsBuf)) {
        JsonDocument ack;
        handleJsonCommand(doc, &ack);
        char out[256];
        serializeJson(ack, out, sizeof(out));
        wsSendText(out);
      }
    } else if (opcode == 0x09) {
      wsSendFrame(0x0A, wsBuf, payLen); // Pong
    } else if (opcode == 0x08) {
      wsDisconnect();
      return;
    }
  }
}

void pollUdpCommands() {
  char buf[512];
  int packetSize = udpCmd.parsePacket();
  while (packetSize > 0) {
    int len = udpCmd.read((uint8_t*)buf, sizeof(buf) - 1);
    if (len > 0) {
      buf[len] = '\0';
      lastControllerIp = udpCmd.remoteIP();
      JsonDocument doc;
      if (!deserializeJson(doc, buf)) {
        JsonDocument ack;
        handleJsonCommand(doc, &ack);
        char out[256];
        size_t n = serializeJson(ack, out, sizeof(out));
        udpCmd.beginPacket(udpCmd.remoteIP(), udpCmd.remotePort());
        udpCmd.write((const uint8_t*)out, n);
        udpCmd.endPacket();
      }
    }
    packetSize = udpCmd.parsePacket();
  }
}

// --- CORE 0: TASK REȚEA (Wi-Fi + MQTT + UDP Audio/Cmd + UART C6) ---
void netTask(void* pvParameters) {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);              // Elimină ticăitul de modem-sleep
  WiFi.setTxPower(WIFI_POWER_11dBm); // Reduce vârfurile de curent pe linia de 5V
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  mqtt.setServer(MQTT_BROKER, MQTT_PORT);
  mqtt.setCallback(onMqttMessage);

  bool netStarted = false;
  uint32_t lastWifiDot = 0;
  Serial.print("[WIFI] Conectare");

  for (;;) {
    pollC6Uart();

    if (WiFi.status() == WL_CONNECTED) {
      if (!netStarted) {
        netStarted = true;
        Serial.printf("\n[WIFI] Conectat! IP=%s | UDP Audio=%u | UDP Cmd=%u\n",
                      WiFi.localIP().toString().c_str(), UDP_AUDIO_PORT, UDP_CMD_PORT);
        Serial.printf("[CIERRA] Device UUID: %s\n", deviceUuid);
        udpAudio.begin(UDP_AUDIO_PORT);
        udpCmd.begin(UDP_CMD_PORT);
      }
      pollUdpAudio();
      pollUdpCommands();
      pollCloudWebSocket();
      ensureMqttConnection();
      mqtt.loop();
    } else {
      if (netStarted) {
        netStarted = false;
        wsDisconnect();
        Serial.println("[WIFI] Deconectat, reconectare...");
      }
      if (millis() - lastWifiDot >= 500) {
        lastWifiDot = millis();
        Serial.print(".");
      }
    }

    vTaskDelay(pdMS_TO_TICKS(1));
  }
}

void printStatus() {
  uint32_t bufBytes = writePos - readPos;
  Serial.printf("[STATUS] uuid=%s ip=%s cloud=%d pwm=%luHz vol=%ld%% c6=%d mqtt=%d psram=%luKB lfs=%d udpPkts=%lu drop=%lu buf=%lu underrun=%lu\n",
                deviceUuid,
                WiFi.localIP().toString().c_str(),
                cloudWsConnected,
                (unsigned long)pwmActualFreq,
                (long)volumePercent,
                c6Online,
                mqtt.connected(),
                (unsigned long)(ESP.getPsramSize() / 1024),
                littleFsReady,
                (unsigned long)udpPacketsRx,
                (unsigned long)udpBytesDrop,
                (unsigned long)bufBytes,
                (unsigned long)audioUnderruns);
}

void pollUsbSerial() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r' || c == '\n' || c == ' ') continue;

    if (c == 't' || c == 'T') {
      pendingTone = TONE_STARTUP_TEST;
    } else if (c == 'n' || c == 'N') {
      pendingTone = TONE_NOTIFY;
    } else if (c == 'a' || c == 'A') {
      pendingTone = TONE_ALERT;
    } else if (c == 'w' || c == 'W') {
      strncpy(pendingWavPath, "/test.wav", sizeof(pendingWavPath) - 1);
      pendingWavFlag = true;
    } else if (c == 'p' || c == 'P') {
      sendToC6("ping", "c6", 1);
    } else if (c == '+') {
      int32_t next = volumePercent + 10;
      if (next > 100) next = 100;
      volumePercent = next;
      Serial.printf("[AUDIO] Volum: %ld%%\n", (long)volumePercent);
    } else if (c == '-') {
      int32_t next = volumePercent - 10;
      if (next < 0) next = 0;
      volumePercent = next;
      Serial.printf("[AUDIO] Volum: %ld%%\n", (long)volumePercent);
    } else if (c == 's' || c == 'S') {
      printStatus();
    } else if (c == 'h' || c == '?') {
      Serial.println("[CIERRA] Serial: t=test L/R, n=notify, a=alert, w=wav(/test.wav), p=ping C6, +/-=volum, s=status+UUID");
    }
  }
}

void setup() {
  Serial.begin(115200);
  delay(800);

  initDeviceUuid();
  Serial.println("\n=== Cierra XIAO ESP32-S3 Smart Speaker Boot ===");
  Serial.printf("[CIERRA] Device UUID: %s\n", deviceUuid);
  Serial.printf("[MEM] PSRAM total: %lu KB | Free: %lu KB\n",
                (unsigned long)(ESP.getPsramSize() / 1024),
                (unsigned long)(ESP.getFreePsram() / 1024));
  Serial.println("[CIERRA] Serial: t=test L/R, n=notify, a=alert, w=wav(/test.wav), p=ping C6, +/-=volum, s=status+UUID");

  // 1. Montare LittleFS pentru redare fișiere .wav locale
  littleFsReady = LittleFS.begin(true);
  Serial.printf("[LittleFS] %s\n", littleFsReady ? "Montat OK" : "Eroare montare");

  // 2. Pornire UART către XIAO ESP32-C6 (D6 TX / D7 RX)
  C6Serial.begin(115200, SERIAL_8N1, PIN_UART_RX, PIN_UART_TX);
  sendToC6("ping", "c6", 1);

  // 3. Task Audio izolat pe Core 1
  xTaskCreatePinnedToCore(audioTask, "AudioPWM", 6144, nullptr, tskIDLE_PRIORITY, nullptr, 1);

  // 4. Task Rețea (Wi-Fi + Cloud WSS + MQTT + UDP + UART C6) izolat pe Core 0
  xTaskCreatePinnedToCore(netTask, "NetBridge", 10240, nullptr, 2, nullptr, 0);
}

void loop() {
  pollUsbSerial();
  vTaskDelay(pdMS_TO_TICKS(25));
}
