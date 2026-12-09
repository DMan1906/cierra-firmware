#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <Update.h>
#include <WiFiUdp.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <BLE.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <LittleFS.h>
#include <esp_ota_ops.h>
#include <SHA2Builder.h>
#include <soc/ledc_struct.h>
#include <math.h>
#include <string.h>

constexpr const char* FW_VERSION = "1.1.0";

// --- CONFIGURARE IMPLICITĂ (folosită doar dacă NVS este gol; altfel se încarcă din NVS) ---
const char* DEFAULT_WIFI_SSID   = ""; // Lasă gol ca să intre direct în Setup Mode (BLE + SoftAP) la prima pornire
const char* DEFAULT_WIFI_PASS   = "";
const char* DEFAULT_CLOUD_HOST  = ""; // Completat automat din WebApp prin Bluetooth/Setup
constexpr uint16_t DEFAULT_CLOUD_PORT = 443;
constexpr bool     DEFAULT_CLOUD_TLS  = true;

const char* MQTT_BROKER = ""; // Opțional: IP server Mosquitto (lăsat gol ca să nu blocheze rețeaua în căutare)
constexpr int      MQTT_PORT          = 1883;
constexpr uint16_t UDP_AUDIO_PORT     = 4444; // Receptor streaming PCM 24 kHz stereo 16-bit + discovery
constexpr uint16_t UDP_CMD_PORT       = 4445; // Receptor comenzi JSON directe LAN
constexpr uint32_t WIFI_FAIL_SETUP_MS = 25000; // După 25s fără Wi-Fi -> intră automat în Setup Mode

// --- PINOUT XIAO ESP32-S3 (conform Schema 1 & Schema 2) ---
constexpr int PIN_AUDIO_L  = 1;   // D0 -> R1(220) / R2(47) / C1(0.47uF) / C2(2.2uF) -> PAM8403 L
constexpr int PIN_AUDIO_R  = 2;   // D1 -> R1(220) / R2(47) / C1(0.47uF) / C2(2.2uF) -> PAM8403 B (R)
constexpr int PIN_UART_TX  = 43;  // D6 -> XIAO C6 D7 (RX)
constexpr int PIN_UART_RX  = 44;  // D7 -> XIAO C6 D6 (TX)
constexpr int PIN_SETUP_BTN = 0;  // Buton BOOT de pe XIAO S3 (ținut 3s -> Setup Mode / Re-pair)

// --- BLE GATT UUIDs PENTRU SETUP ZERO-UUID (Web Bluetooth Android) ---
static const BLEUUID CIERRA_BLE_SVC_UUID("c1e44a00-0001-4000-8000-00805f9b34fb");
static const BLEUUID CIERRA_BLE_INFO_UUID("c1e44a00-0002-4000-8000-00805f9b34fb");
static const BLEUUID CIERRA_BLE_SCAN_UUID("c1e44a00-0003-4000-8000-00805f9b34fb");
static const BLEUUID CIERRA_BLE_CFG_UUID("c1e44a00-0004-4000-8000-00805f9b34fb");
static const BLEUUID CIERRA_BLE_STAT_UUID("c1e44a00-0005-4000-8000-00805f9b34fb");

// --- PARAMETRI AUDIO PWM (10-bit @ 78.125 kHz pe APB 80 MHz) ---
constexpr uint32_t PWM_FREQ_HZ  = 78125;
constexpr uint8_t  PWM_RES_BITS = 10;
constexpr int      PWM_MID      = 512;   // Punct median 1.65V
constexpr int32_t  PWM_MAX_AMP  = 500;   // Rezoluție completă 10-bit (după atenuatorul hardware 220/47 ohm)
constexpr uint32_t SAMPLE_RATE  = 24000; // Streaming UDP/WSS: 24 kHz stereo 16-bit
constexpr uint32_t TONE_FADE_MS = 5;     // Rampă fade-in/fade-out 5 ms anti-clic

// --- STAGE 1: RING BUFFER MARE ÎN PSRAM (1 MB = ~10.9 secunde la 24 kHz stereo 16-bit) ---
constexpr uint32_t RING_SIZE_PSRAM       = 1048576; // 1 MB în PSRAM (8 MB disponibili) — absoarbe orice jitter Internet/Wi-Fi
constexpr uint32_t RING_SIZE_FALLBACK    = 65536;   // 64 KB fallback în RAM intern
constexpr uint32_t START_THRESHOLD_CLOUD = 147456;  // ~1.53 s pre-buffer stereo (cu ADPCM 4x se descarcă în ~0.18 s!)
constexpr uint32_t START_THRESHOLD_UDP   = 16384;   // ~170 ms pre-buffer pentru LAN UDP (stream_to_cierra.py)

enum StreamCodec : uint8_t {
  CODEC_PCM16_STEREO     = 0,
  CODEC_PCM16_MONO       = 1,
  CODEC_ADPCM_IMA_STEREO = 2,
};

uint8_t*             ringBuf            = nullptr;
uint32_t             ringSize           = 0;
uint32_t             ringMask           = 0;
volatile uint32_t    writePos           = 0;
volatile uint32_t    readPos            = 0;
volatile uint32_t    lastAudioRxMs      = 0;
volatile bool        lastAudioFromCloud = false;
volatile bool        ttsHolding         = false;
volatile bool        ttsReadyToPlay     = false;
volatile uint32_t    ttsHoldSinceMs     = 0;
volatile uint32_t    audioFlushGen      = 0;
volatile StreamCodec cloudStreamCodec   = CODEC_PCM16_STEREO;

// --- STAGE 2: FIFO MIC ÎN SRAM INTERN + TIMER HARDWARE EXACT 24.000 Hz (ZERO JITTER) ---
constexpr uint32_t ISR_FIFO_FRAMES = 1024; // 1024 frame-uri stereo (~42.67 ms) exclusiv în DRAM intern
constexpr uint32_t ISR_FIFO_MASK   = ISR_FIFO_FRAMES - 1;

static int16_t  DRAM_ATTR isrFifoL[ISR_FIFO_FRAMES];
static int16_t  DRAM_ATTR isrFifoR[ISR_FIFO_FRAMES];
static volatile uint32_t DRAM_ATTR isrWriteFrame = 0;
static volatile uint32_t DRAM_ATTR isrReadFrame  = 0;
static volatile int32_t  DRAM_ATTR isrLastDutyL  = PWM_MID;
static volatile int32_t  DRAM_ATTR isrLastDutyR  = PWM_MID;
static volatile int32_t  DRAM_ATTR isrAmpCache   = PWM_MAX_AMP;
static hw_timer_t* audioTimer = nullptr;

// --- CONFIGURAȚIE PERSISTENTĂ DIN NVS ---
struct CierraConfig {
  String   wifiSsid;
  String   wifiPass;
  String   cloudHost;
  uint16_t cloudPort = DEFAULT_CLOUD_PORT;
  bool     cloudTls  = DEFAULT_CLOUD_TLS;
  String   claimCode;
};

CierraConfig cfg;
Preferences  prefs;

// --- STARE GLOBALĂ ---
enum ToneType { TONE_NONE, TONE_STARTUP_TEST, TONE_NOTIFY, TONE_ALERT };

char deviceUuid[40]     = {0};
char deviceShortId[8]   = {0};
char pendingWavPath[64] = {0};
char c6FwVersion[24]    = {0};

struct PendingS3Ota {
  bool   active = false;
  String url;
  String sha256;
  String version;
};
PendingS3Ota pendingS3Ota;
bool         otaAppMarkedValid = false;

volatile ToneType pendingTone         = TONE_NONE;
volatile bool     pendingWavFlag      = false;
volatile bool     audioReady          = false;
volatile bool     littleFsReady       = false;
volatile bool     c6Online            = false;
volatile bool     isPlayingUdp        = false;
volatile bool     setupModeActive     = false;
volatile bool     requestReboot       = false;
volatile bool     requestFactoryReset = false;
volatile int32_t  volumePercent       = 80;
volatile uint32_t pwmActualFreq       = 0;
volatile uint32_t udpPacketsRx        = 0;
volatile uint32_t udpBytesRx          = 0;
volatile uint32_t udpBytesDrop        = 0;
volatile uint32_t audioUnderruns      = 0;

HardwareSerial   C6Serial(1);
WiFiClient       wifiClient;
PubSubClient     mqtt(wifiClient);
WiFiUDP          udpAudio;
WiFiUDP          udpCmd;
WiFiClientSecure wsTlsClient;
WiFiClient       wsPlainClient;
Client*          wsClient         = nullptr;
volatile bool    cloudWsConnected = false;

IPAddress lastControllerIp(0, 0, 0, 0);
uint16_t  lastControllerEventPort = 4446;

// --- OBIECTE SETUP MODE (BLE + SoftAP Captive Portal) ---
WebServer         setupHttp(80);
DNSServer         setupDns;
BLECharacteristic bleStatChr;
String            scannedNetworksJson = "[]";
String            bleRxAccum          = "";
volatile bool     pendingBleConfig    = false;
String            pendingBlePayload   = "";

// --- GENERARE UUID UNIC DIN EFUSE MAC ---
void initDeviceUuid() {
  uint64_t mac = ESP.getEfuseMac();
  uint32_t low = (uint32_t)(mac & 0xFFFFFFFFULL);
  uint16_t hi  = (uint16_t)((mac >> 32) & 0xFFFFULL);
  snprintf(deviceUuid, sizeof(deviceUuid),
           "c1e44a00-%04x-4%03x-8%03x-%08lx%04x",
           (unsigned)hi,
           (unsigned)((low >> 20) & 0x0FFFU),
           (unsigned)((low >> 8) & 0x0FFFU),
           (unsigned long)low,
           (unsigned)hi);
  snprintf(deviceShortId, sizeof(deviceShortId), "%04X", (unsigned)(low & 0xFFFFU));
}

// --- PERSISTENȚĂ NVS (Preferences) ---
void loadConfigFromNvs() {
  prefs.begin("cierra", true);
  cfg.wifiSsid  = prefs.getString("ssid", DEFAULT_WIFI_SSID);
  cfg.wifiPass  = prefs.getString("pass", DEFAULT_WIFI_PASS);
  cfg.cloudHost = prefs.getString("chost", DEFAULT_CLOUD_HOST);
  cfg.cloudPort = prefs.getUShort("cport", DEFAULT_CLOUD_PORT);
  cfg.cloudTls  = prefs.getBool("ctls", DEFAULT_CLOUD_TLS);
  cfg.claimCode = prefs.getString("claim", "");
  int32_t savedVol = prefs.getInt("vol", 80);
  prefs.end();
  if (savedVol < 0) savedVol = 0;
  if (savedVol > 100) savedVol = 100;
  volumePercent = savedVol;
}

void saveVolumeToNvs(int32_t vol) {
  if (vol < 0) vol = 0;
  if (vol > 100) vol = 100;
  static int32_t lastSavedVol = -1;
  if (vol == lastSavedVol) return;
  lastSavedVol = vol;
  prefs.begin("cierra", false);
  prefs.putInt("vol", vol);
  prefs.end();
}

void saveConfigToNvs(const String& ssid, const String& pass, const String& host,
                     uint16_t port, bool tls, const String& claim) {
  prefs.begin("cierra", false);
  prefs.putString("ssid", ssid);
  prefs.putString("pass", pass);
  prefs.putString("chost", host);
  prefs.putUShort("cport", port);
  prefs.putBool("ctls", tls);
  prefs.putString("claim", claim);
  prefs.end();
}

void clearClaimCodeInNvs() {
  if (cfg.claimCode.isEmpty()) return;
  cfg.claimCode = "";
  prefs.begin("cierra", false);
  prefs.putString("claim", "");
  prefs.end();
}

void clearWifiAndEnterSetup() {
  Serial.println("[SETUP] Resetare Wi-Fi din NVS și repornire în Setup Mode...");
  prefs.begin("cierra", false);
  prefs.putString("ssid", "");
  prefs.putString("pass", "");
  prefs.putString("claim", "");
  prefs.end();
  delay(250);
  ESP.restart();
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

// --- SCRIERE DIRECTĂ LEDC ÎN IRAM + ISR TIMER HARDWARE 24 kHz ---
static inline void IRAM_ATTR fastPwmWrite(uint8_t ch, uint32_t duty) {
  LEDC.channel_group[0].channel[ch].duty.duty = duty << 4;
  LEDC.channel_group[0].channel[ch].conf1.duty_start = 1;
  LEDC.channel_group[0].channel[ch].conf0.low_speed_update = 1;
}

void IRAM_ATTR onAudioTimerIsr() {
  uint32_t r = isrReadFrame;
  uint32_t w = isrWriteFrame;
  int32_t dL, dR;

  if (w != r) {
    uint32_t idx = r & ISR_FIFO_MASK;
    int32_t amp = isrAmpCache;
    dL = PWM_MID + (((int32_t)isrFifoL[idx] * amp) >> 15);
    dR = PWM_MID + (((int32_t)isrFifoR[idx] * amp) >> 15);
    isrReadFrame = r + 1;
    if (dL < 0) dL = 0;
    else if (dL > 1023) dL = 1023;
    if (dR < 0) dR = 0;
    else if (dR > 1023) dR = 1023;
    isrLastDutyL = dL;
    isrLastDutyR = dR;
  } else {
    // Rampă lină înapoi la 512 (1.65V) fără pocnituri/clicuri pe tăcere sau underrun
    dL = isrLastDutyL;
    dR = isrLastDutyR;
    if (dL > PWM_MID) { dL -= 2; if (dL < PWM_MID) dL = PWM_MID; }
    else if (dL < PWM_MID) { dL += 2; if (dL > PWM_MID) dL = PWM_MID; }
    if (dR > PWM_MID) { dR -= 2; if (dR < PWM_MID) dR = PWM_MID; }
    else if (dR < PWM_MID) { dR += 2; if (dR > PWM_MID) dR = PWM_MID; }
    isrLastDutyL = dL;
    isrLastDutyR = dR;
  }

  fastPwmWrite(0, (uint32_t)dL);
  fastPwmWrite(1, (uint32_t)dR);
}

static inline uint32_t isrFreeFrames() {
  return ISR_FIFO_FRAMES - (isrWriteFrame - isrReadFrame);
}

static inline void pushIsrFrameBlocking(int16_t sL, int16_t sR) {
  while (isrFreeFrames() == 0) {
    vTaskDelay(pdMS_TO_TICKS(1));
  }
  uint32_t w = isrWriteFrame;
  uint32_t idx = w & ISR_FIFO_MASK;
  isrFifoL[idx] = sL;
  isrFifoR[idx] = sR;
  __sync_synchronize();
  isrWriteFrame = w + 1;
}

static inline uint32_t ringUsedBytes() {
  return writePos - readPos;
}

static inline uint32_t ringFreeBytes() {
  return (ringSize > 0) ? (ringSize - (writePos - readPos)) : 0;
}

// Buffer rezidual 0..3 bytes pentru PCM și bloc 1024 B pentru decodorul IMA ADPCM stereo (compresie 4x)
static uint8_t wsPcmCarry[4]       = {0, 0, 0, 0};
static size_t  wsPcmCarryLen       = 0;
static uint8_t adpcmBlockBuf[1024];
static size_t  adpcmBlockFill      = 0;

static const int8_t IMA_IDX_TABLE[16] = {
  -1, -1, -1, -1, 2, 4, 6, 8,
  -1, -1, -1, -1, 2, 4, 6, 8
};

static const int16_t IMA_STEP_TABLE[89] = {
  7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
  50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
  253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
  1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
  3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487,
  12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767
};

static inline int16_t imaStepNibble(uint8_t nib, int32_t& pred, int32_t& idx) {
  int32_t step = IMA_STEP_TABLE[idx];
  int32_t diff = step >> 3;
  if (nib & 1U) diff += step >> 2;
  if (nib & 2U) diff += step >> 1;
  if (nib & 4U) diff += step;
  if (nib & 8U) pred -= diff;
  else pred += diff;
  if (pred > 32767) pred = 32767;
  else if (pred < -32768) pred = -32768;
  idx += IMA_IDX_TABLE[nib & 0x0FU];
  if (idx < 0) idx = 0;
  else if (idx > 88) idx = 88;
  return (int16_t)pred;
}

static void writeRingAligned(const uint8_t* data, size_t len) {
  len &= ~3U;
  if (len == 0) return;

  uint32_t used = writePos - readPos;
  if ((ringSize - used) >= (uint32_t)len) {
    uint32_t pos = writePos & ringMask;
    uint32_t tailSpace = ringSize - pos;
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

// Decodare bloc Microsoft IMA ADPCM stereo (1024 B -> 1017 frame-uri stereo = 4068 B PCM în ~0.15 ms)
static void decodeImaAdpcmStereoBlock(const uint8_t* blk, size_t blkLen) {
  if (blkLen < 16) return;
  int16_t pL16 = 0, pR16 = 0;
  memcpy(&pL16, blk + 0, 2);
  memcpy(&pR16, blk + 4, 2);
  int32_t predL = pL16;
  int32_t predR = pR16;
  int32_t idxL = blk[2];
  int32_t idxR = blk[6];
  if (idxL > 88) idxL = 88;
  if (idxR > 88) idxR = 88;

  static int16_t pcmOut[2048]; // 1024 frame-uri stereo (4096 bytes)
  size_t outSamples = 0;
  pcmOut[outSamples++] = (int16_t)predL;
  pcmOut[outSamples++] = (int16_t)predR;

  for (size_t g = 8; g + 8 <= blkLen; g += 8) {
    int16_t ls[8];
    int16_t rs[8];
    for (int k = 0; k < 4; k++) {
      uint8_t bL = blk[g + k];
      ls[k * 2]     = imaStepNibble(bL & 0x0FU, predL, idxL);
      ls[k * 2 + 1] = imaStepNibble((bL >> 4) & 0x0FU, predL, idxL);
      uint8_t bR = blk[g + 4 + k];
      rs[k * 2]     = imaStepNibble(bR & 0x0FU, predR, idxR);
      rs[k * 2 + 1] = imaStepNibble((bR >> 4) & 0x0FU, predR, idxR);
    }
    for (int k = 0; k < 8; k++) {
      pcmOut[outSamples++] = ls[k];
      pcmOut[outSamples++] = rs[k];
    }
  }
  writeRingAligned((const uint8_t*)pcmOut, outSamples * sizeof(int16_t));
}

void flushAudioBuffersNow() {
  ttsHolding = false;
  ttsReadyToPlay = false;
  isPlayingUdp = false;
  wsPcmCarryLen = 0;
  adpcmBlockFill = 0;
  readPos = writePos;
  isrReadFrame = isrWriteFrame;
  __sync_synchronize();
  audioFlushGen = audioFlushGen + 1;
}

// --- RING BUFFER & WEBSOCKET HELPERS ---
void enqueueAudioPcm(const uint8_t* data, size_t len, bool fromCloud) {
  if (!ringBuf || ringSize == 0 || !data || len == 0) return;

  lastAudioRxMs = millis();
  lastAudioFromCloud = fromCloud;

  if (fromCloud && cloudStreamCodec == CODEC_ADPCM_IMA_STEREO) {
    size_t pos = 0;
    while (pos < len) {
      size_t take = 1024 - adpcmBlockFill;
      if (take > (len - pos)) take = len - pos;
      memcpy(adpcmBlockBuf + adpcmBlockFill, data + pos, take);
      adpcmBlockFill += take;
      pos += take;
      if (adpcmBlockFill == 1024) {
        decodeImaAdpcmStereoBlock(adpcmBlockBuf, 1024);
        adpcmBlockFill = 0;
      }
    }
    return;
  }

  if (fromCloud && cloudStreamCodec == CODEC_PCM16_MONO) {
    // Expandare mono 16-bit (2 B/sample -> 4 B/frame stereo L=R): jumătate din traficul de rețea!
    uint8_t stereoOut[1024];
    size_t outPos = 0;
    size_t i = 0;

    if (wsPcmCarryLen == 1) {
      uint8_t b0 = wsPcmCarry[0];
      uint8_t b1 = data[0];
      wsPcmCarryLen = 0;
      i = 1;
      stereoOut[0] = b0; stereoOut[1] = b1;
      stereoOut[2] = b0; stereoOut[3] = b1;
      outPos = 4;
    }

    while (i + 1 < len) {
      uint8_t b0 = data[i];
      uint8_t b1 = data[i + 1];
      stereoOut[outPos++] = b0;
      stereoOut[outPos++] = b1;
      stereoOut[outPos++] = b0;
      stereoOut[outPos++] = b1;
      i += 2;
      if (outPos >= sizeof(stereoOut)) {
        writeRingAligned(stereoOut, outPos);
        outPos = 0;
      }
    }
    if (outPos > 0) writeRingAligned(stereoOut, outPos);
    if (i < len) {
      wsPcmCarry[0] = data[i];
      wsPcmCarryLen = 1;
    }
    return;
  }

  if (fromCloud) {
    // Reasamblează orice rest 1..3 bytes din frame-ul WebSocket stereo anterior
    if (wsPcmCarryLen > 0) {
      size_t need = 4 - wsPcmCarryLen;
      if (len < need) {
        memcpy(wsPcmCarry + wsPcmCarryLen, data, len);
        wsPcmCarryLen += len;
        return;
      }
      memcpy(wsPcmCarry + wsPcmCarryLen, data, need);
      wsPcmCarryLen = 0;
      writeRingAligned(wsPcmCarry, 4);
      data += need;
      len -= need;
    }
    size_t rem = len & 3U;
    if (rem > 0) {
      memcpy(wsPcmCarry, data + (len - rem), rem);
      wsPcmCarryLen = rem;
      len -= rem;
    }
    if (len == 0) return;
  }

  writeRingAligned(data, len);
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

bool wsReadExact(uint8_t* dst, size_t len, uint32_t timeoutMs = 4000) {
  size_t got = 0;
  uint32_t t0 = millis();
  while (got < len) {
    if (!wsClient || !wsClient->connected()) return false;
    int avail = wsClient->available();
    if (avail > 0) {
      int n = wsClient->read(dst + got, len - got);
      if (n > 0) {
        got += (size_t)n;
        t0 = millis(); // Resetează timeout-ul cât timp curg date
      }
    } else {
      if (millis() - t0 > timeoutMs) return false;
      vTaskDelay(pdMS_TO_TICKS(1));
    }
  }
  return true;
}

void wsDisconnect(const char* reason = nullptr) {
  if (reason && cloudWsConnected) {
    Serial.printf("[CLOUD] WebSocket închis (%s)\n", reason);
  }
  if (wsClient) wsClient->stop();
  cloudWsConnected = false;
  wsPcmCarryLen = 0;
  adpcmBlockFill = 0;
  ttsHolding = false;
  cloudStreamCodec = CODEC_PCM16_STEREO;
}

// --- TRIMITERE COMANDĂ JSON CĂTRE XIAO C6 PRIN UART ---
void sendToC6(const char* cmd, const char* target, int value, const char* event = nullptr, const char* mac = nullptr) {
  JsonDocument doc;
  doc["cmd"] = cmd;
  doc["target"] = target;
  doc["val"] = value;
  if (event && event[0] != '\0') {
    doc["event"] = event;
  }
  if (mac && mac[0] != '\0') {
    doc["mac"] = mac;
  }
  serializeJson(doc, C6Serial);
  C6Serial.println();
}

// --- GENERARE TON STEREO PWM CU RAMPĂ FADE-IN / FADE-OUT DE 5 MS (PRIN TIMER HARDWARE 24 kHz) ---
void playTonePWM(float freqHz, uint32_t durationMs, uint8_t channel) {
  if (!audioReady || durationMs == 0) return;

  const uint32_t totalSamples = (SAMPLE_RATE * durationMs) / 1000;
  uint32_t fadeSamples = (SAMPLE_RATE * TONE_FADE_MS) / 1000;
  if (fadeSamples * 2 > totalSamples) fadeSamples = totalSamples / 2;

  const float phaseInc = (2.0f * (float)M_PI * freqHz) / (float)SAMPLE_RATE;
  float phase = 0.0f;

  for (uint32_t i = 0; i < totalSamples; i++) {
    isrAmpCache = currentAmplitude();
    float env = 1.0f;
    if (fadeSamples > 0) {
      if (i < fadeSamples) {
        env = (float)i / (float)fadeSamples;
      } else if (i >= totalSamples - fadeSamples) {
        env = (float)(totalSamples - 1 - i) / (float)fadeSamples;
      }
    }

    int16_t s = (int16_t)(sinf(phase) * env * 30000.0f);
    int16_t sL = (channel == 0 || channel == 2) ? s : 0;
    int16_t sR = (channel == 1 || channel == 2) ? s : 0;
    pushIsrFrameBlocking(sL, sR);

    phase += phaseInc;
    if (phase >= 2.0f * (float)M_PI) phase -= 2.0f * (float)M_PI;
  }

  // Așteaptă golirea FIFO-ului ISR ca să termine tonul curat
  while ((isrWriteFrame - isrReadFrame) > 0) {
    vTaskDelay(pdMS_TO_TICKS(2));
  }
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
    f.close();
    return;
  }

  uint8_t* buf = (uint8_t*)ps_malloc(fileSize);
  bool usedPsram = (buf != nullptr);
  if (!buf) buf = (uint8_t*)malloc(fileSize);
  if (!buf) {
    f.close();
    return;
  }

  size_t bytesRead = f.read(buf, fileSize);
  f.close();
  if (bytesRead < 44 || memcmp(buf, "RIFF", 4) != 0 || memcmp(buf + 8, "WAVE", 4) != 0) {
    free(buf);
    return;
  }

  uint16_t audioFormat = 0, numChannels = 0, bitsPerSample = 0;
  uint32_t wavSampleRate = 0, dataSize = 0;
  const uint8_t* dataPtr = nullptr;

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
    free(buf);
    return;
  }

  uint32_t bytesPerFrame = (uint32_t)numChannels * (bitsPerSample / 8U);
  uint32_t totalFrames = dataSize / bytesPerFrame;
  uint32_t outFrames = (uint32_t)(((uint64_t)totalFrames * SAMPLE_RATE) / wavSampleRate);
  if (outFrames == 0) {
    free(buf);
    return;
  }
  uint32_t fadeFrames = (SAMPLE_RATE * TONE_FADE_MS) / 1000;
  if (fadeFrames * 2 > outFrames) fadeFrames = outFrames / 2;

  Serial.printf("[WAV] Redare %s din %s (%u ch, %lu Hz -> 24 kHz HW timer, %u-bit)\n",
                path, usedPsram ? "PSRAM" : "RAM",
                numChannels, (unsigned long)wavSampleRate, bitsPerSample);

  auto readSrcSample = [&](uint32_t idx, int32_t& outL, int32_t& outR) {
    if (idx >= totalFrames) idx = totalFrames - 1;
    const uint8_t* frame = dataPtr + (size_t)idx * bytesPerFrame;
    if (bitsPerSample == 8) {
      outL = ((int32_t)frame[0] - 128) << 8;
      outR = (numChannels == 2) ? (((int32_t)frame[1] - 128) << 8) : outL;
    } else {
      int16_t vL = 0, vR = 0;
      memcpy(&vL, frame, 2);
      if (numChannels == 2) memcpy(&vR, frame + 2, 2);
      else vR = vL;
      outL = vL;
      outR = vR;
    }
  };

  for (uint32_t oi = 0; oi < outFrames; oi++) {
    isrAmpCache = currentAmplitude();
    uint64_t posFixed = ((uint64_t)oi * wavSampleRate * 256ULL) / SAMPLE_RATE;
    uint32_t idx0 = (uint32_t)(posFixed >> 8);
    int32_t frac = (int32_t)(posFixed & 0xFFU);

    int32_t l0 = 0, r0 = 0, l1 = 0, r1 = 0;
    readSrcSample(idx0, l0, r0);
    readSrcSample(idx0 + 1, l1, r1);
    int32_t sL = l0 + (((l1 - l0) * frac) >> 8);
    int32_t sR = r0 + (((r1 - r0) * frac) >> 8);

    if (fadeFrames > 0) {
      if (oi < fadeFrames) {
        sL = (sL * (int32_t)oi) / (int32_t)fadeFrames;
        sR = (sR * (int32_t)oi) / (int32_t)fadeFrames;
      } else if (oi >= outFrames - fadeFrames) {
        int32_t rem = (int32_t)(outFrames - 1 - oi);
        sL = (sL * rem) / (int32_t)fadeFrames;
        sR = (sR * rem) / (int32_t)fadeFrames;
      }
    }

    pushIsrFrameBlocking((int16_t)sL, (int16_t)sR);
  }

  while ((isrWriteFrame - isrReadFrame) > 0) {
    vTaskDelay(pdMS_TO_TICKS(2));
  }
  free(buf);
}

// --- CORE 1: TASK AUDIO DEDICAT (PWM 10-bit @ 78.125 kHz + TIMER HARDWARE EXACT 24 kHz) ---
void audioTask(void* pvParameters) {
  bool clkOk = ledcSetClockSource(LEDC_USE_APB_CLK);
  const uint32_t candidateFreqs[] = {PWM_FREQ_HZ, 78000, 62500};
  bool attached = false;

  for (size_t idx = 0; idx < 3 && !attached; idx++) {
    uint32_t f = candidateFreqs[idx];
    // Atașare explicită pe canalele hardware 0 (Stânga) și 1 (Dreapta) pentru scriere directă în ISR
    bool okL = ledcAttachChannel(PIN_AUDIO_L, f, PWM_RES_BITS, 0);
    bool okR = okL && ledcAttachChannel(PIN_AUDIO_R, f, PWM_RES_BITS, 1);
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

  if (attached) {
    // Timer hardware la 20 MHz (divizor exact pe APB 80 MHz și XTAL 40 MHz) / 833 = 24.009,6 Hz (0.04% eroare, 0 jitter)
    audioTimer = timerBegin(20000000);
    if (audioTimer) {
      timerAttachInterrupt(audioTimer, &onAudioTimerIsr);
      timerAlarm(audioTimer, 833, true, 0);
    } else {
      audioTimer = timerBegin(1000000);
      if (audioTimer) {
        timerAttachInterrupt(audioTimer, &onAudioTimerIsr);
        timerAlarm(audioTimer, 42, true, 0);
      } else {
        attached = false;
      }
    }
  }

  audioReady = attached;
  if (audioReady) {
    Serial.printf("[AUDIO] PWM 10-bit HW-Timer OK (APB 80MHz): pwm=%lu Hz, fs=24000 Hz, ring=%lu KB, maxAmp=%ld\n",
                  (unsigned long)pwmActualFreq, (unsigned long)(ringSize / 1024), (long)PWM_MAX_AMP);
  } else {
    Serial.printf("[AUDIO] EROARE init PWM/Timer! clkOk=%d\n", clkOk);
    for (;;) vTaskDelay(pdMS_TO_TICKS(1000));
  }

  bool playingStream = false;
  uint32_t lastDiagMs = 0;
  uint32_t seenFlushGen = audioFlushGen;

  for (;;) {
    isrAmpCache = currentAmplitude();

    uint32_t curGen = audioFlushGen;
    if (curGen != seenFlushGen) {
      seenFlushGen = curGen;
      playingStream = false;
      isPlayingUdp = false;
      isrReadFrame = isrWriteFrame;
      continue;
    }

    if (pendingWavFlag) {
      pendingWavFlag = false;
      playingStream = false;
      isPlayingUdp = false;
      char pathCopy[64];
      strncpy(pathCopy, pendingWavPath, sizeof(pathCopy) - 1);
      pathCopy[sizeof(pathCopy) - 1] = '\0';
      playWavFromLittleFS(pathCopy);
      continue;
    }

    ToneType job = pendingTone;
    if (job != TONE_NONE) {
      pendingTone = TONE_NONE;
      playingStream = false;
      isPlayingUdp = false;

      if (job == TONE_STARTUP_TEST) {
        playTonePWM(440.0f, 260, 0);
        vTaskDelay(pdMS_TO_TICKS(90));
        playTonePWM(554.37f, 260, 1);
        vTaskDelay(pdMS_TO_TICKS(90));
        playTonePWM(659.25f, 340, 2);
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

    uint32_t available = ringUsedBytes();
    if (!playingStream) {
      // Dacă descărcăm un clip TTS în PSRAM, așteptăm până sosește tot (tts_end) — ZERO întreruperi!
      if (ttsHolding) {
        bool bufferNearlyFull = (ringSize > 0) && (available >= (ringSize * 3U) / 4U);
        bool holdTimedOut = (millis() - ttsHoldSinceMs) > 6000;
        bool rxStalled = (available >= 1024) && ((millis() - lastAudioRxMs) > 1200);
        if (bufferNearlyFull || holdTimedOut || rxStalled) {
          ttsHolding = false;
        } else {
          vTaskDelay(pdMS_TO_TICKS(5));
          continue;
        }
      }

      uint32_t thresh = lastAudioFromCloud ? START_THRESHOLD_CLOUD : START_THRESHOLD_UDP;
      bool shortClipFlush = (available >= 1024) && ((millis() - lastAudioRxMs) >= 300);
      bool ttsDoneFlush = ttsReadyToPlay && (available >= 4);
      if (available >= thresh || shortClipFlush || ttsDoneFlush) {
        ttsReadyToPlay = false;
        playingStream = true;
        isPlayingUdp = true;
      } else {
        vTaskDelay(pdMS_TO_TICKS(5));
        continue;
      }
    }

    // Alimentează FIFO-ul ISR din ring buffer-ul mare (PSRAM -> DRAM intern) în calupuri rapide
    uint32_t freeFrames = isrFreeFrames();
    uint32_t availFrames = available >> 2;
    uint32_t toCopy = (freeFrames < availFrames) ? freeFrames : availFrames;
    if (toCopy > 256) toCopy = 256;

    if (toCopy > 0) {
      uint32_t rPos = readPos;
      uint32_t wF = isrWriteFrame;
      for (uint32_t n = 0; n < toCopy; n++) {
        uint32_t rIdx = rPos & ringMask;
        int16_t sL = 0, sR = 0;
        memcpy(&sL, ringBuf + rIdx, 2);
        memcpy(&sR, ringBuf + rIdx + 2, 2);
        rPos += 4;

        uint32_t fIdx = wF & ISR_FIFO_MASK;
        isrFifoL[fIdx] = sL;
        isrFifoR[fIdx] = sR;
        wF++;
      }
      __sync_synchronize();
      readPos = rPos;
      isrWriteFrame = wF;
    }

    // Diagnostic periodic în Serial Monitor în timpul redării
    uint32_t nowMs = millis();
    if (nowMs - lastDiagMs >= 5000) {
      lastDiagMs = nowMs;
      Serial.printf("[AUDIO] stream=%s rxPkts=%lu rxKB=%lu bufKB=%lu/%lu dropB=%lu underruns=%lu\n",
                    lastAudioFromCloud ? "CLOUD_WS" : "LAN_UDP",
                    (unsigned long)udpPacketsRx,
                    (unsigned long)(udpBytesRx / 1024),
                    (unsigned long)(ringUsedBytes() / 1024),
                    (unsigned long)(ringSize / 1024),
                    (unsigned long)udpBytesDrop,
                    (unsigned long)audioUnderruns);
    }

    // Declară underrun doar când s-au golit complet AMBELE buffere (PSRAM + FIFO ISR)
    if (ringUsedBytes() < 4 && (isrWriteFrame - isrReadFrame) == 0) {
      playingStream = false;
      isPlayingUdp = false;
      if ((millis() - lastAudioRxMs) < 1500) {
        audioUnderruns = audioUnderruns + 1;
      }
      vTaskDelay(pdMS_TO_TICKS(5));
      continue;
    }

    // Când FIFO-ul ISR e bine umplut (>50%), dormim 4 ms (0% busy-wait, 0 jitter)
    if (isrFreeFrames() < (ISR_FIFO_FRAMES / 2)) {
      vTaskDelay(pdMS_TO_TICKS(4));
    } else {
      vTaskDelay(pdMS_TO_TICKS(1));
    }
  }
}

// =========================================================================
// SETUP MODE: BLE GATT (Web Bluetooth Android) + SoftAP (iPhone Fallback)
// =========================================================================
void scanNearbyWifiNetworks() {
  WiFi.mode(WIFI_AP_STA);
  int n = WiFi.scanNetworks(false, false);
  JsonDocument arr;
  JsonArray list = arr.to<JsonArray>();
  int added = 0;

  for (int i = 0; i < n && added < 8; i++) {
    String s = WiFi.SSID(i);
    if (s.isEmpty() || s.length() > 32) continue;
    bool dup = false;
    for (JsonVariant v : list) {
      if (strcmp(v.as<const char*>(), s.c_str()) == 0) {
        dup = true;
        break;
      }
    }
    if (!dup) {
      list.add(s);
      added++;
    }
  }
  WiFi.scanDelete();
  scannedNetworksJson = "";
  serializeJson(arr, scannedNetworksJson);
  Serial.printf("[SETUP] Rețele Wi-Fi găsite: %s\n", scannedNetworksJson.c_str());
}

bool applySetupJsonPayload(const String& jsonStr) {
  JsonDocument doc;
  if (deserializeJson(doc, jsonStr)) {
    Serial.println("[SETUP] JSON invalid primit.");
    return false;
  }

  String ssid  = doc["ssid"]       | "";
  String pass  = doc["pass"]       | "";
  String host  = doc["cloud_host"] | "";
  uint16_t port = doc["cloud_port"] | (uint16_t)443;
  bool tls      = doc["cloud_tls"].is<bool>() ? doc["cloud_tls"].as<bool>() : (port == 443);
  String claim  = doc["claim_code"] | "";

  ssid.trim();
  host.trim();
  claim.trim();
  if (ssid.isEmpty()) {
    Serial.println("[SETUP] Lipsește SSID Wi-Fi.");
    return false;
  }

  saveConfigToNvs(ssid, pass, host, port, tls, claim);
  Serial.printf("[SETUP] Salvat în NVS! SSID='%s' Cloud='%s:%u' (%s) Claim='%s'\n",
                ssid.c_str(), host.c_str(), port, tls ? "wss" : "ws", claim.c_str());

  if (bleStatChr) {
    bleStatChr.setValue("SAVED_REBOOT");
    bleStatChr.notify();
  }
  pendingTone = TONE_NOTIFY;
  requestReboot = true;
  return true;
}

String buildSoftApHtml() {
  String options;
  JsonDocument doc;
  if (!deserializeJson(doc, scannedNetworksJson)) {
    for (JsonVariant v : doc.as<JsonArray>()) {
      String s = v.as<const char*>();
      options += "<option value='" + s + "'>" + s + "</option>";
    }
  }

  String html =
      "<!DOCTYPE html><html lang='ro'><head><meta charset='UTF-8'>"
      "<meta name='viewport' content='width=device-width,initial-scale=1'>"
      "<title>Configurare Cierra</title>"
      "<style>body{margin:0;font-family:-apple-system,sans-serif;background:#090d16;color:#f3f6fc;padding:20px;}"
      ".card{max-width:420px;margin:0 auto;background:#121826;border:1px solid #26314a;border-radius:18px;padding:18px;}"
      "h2{margin:0 0 6px}p{color:#8b96b0;font-size:14px;margin:0 0 16px}"
      "label{display:block;font-size:13px;color:#8b96b0;margin:10px 0 5px}"
      "input,select{width:100%;box-sizing:border-box;padding:11px;border-radius:10px;border:1px solid #26314a;background:#090d16;color:#fff;font-size:15px}"
      "button{margin-top:16px;width:100%;padding:13px;border:0;border-radius:12px;background:#38bdf8;color:#06101f;font-weight:700;font-size:16px}</style>"
      "</head><body><div class='card'><h2>Configurare Boxă Cierra</h2>"
      "<p>Conectează boxa la Wi-Fi-ul casei și la contul tău (fără UUID manual).</p>"
      "<form method='POST' action='/save'>"
      "<label>Rețea Wi-Fi (2.4 GHz)</label><select onchange=\"document.getElementById('ssid').value=this.value\">"
      "<option value=''>-- Alege din listă sau scrie mai jos --</option>" + options + "</select>"
      "<input id='ssid' name='ssid' placeholder='Numele rețelei Wi-Fi' required style='margin-top:8px'>"
      "<label>Parolă Wi-Fi</label><input name='pass' type='password' placeholder='Parola Wi-Fi'>"
      "<label>Server Dokploy (fără https://)</label><input name='host' placeholder='ex. cierra.domeniul-tau.ro' value='" + cfg.cloudHost + "'>"
      "<label>Cod de asociere (6 cifre din aplicație)</label><input name='claim' placeholder='ex. 482917' maxlength='12'>"
      "<button type='submit'>Salvează și Conectează</button></form></div></body></html>";
  return html;
}

void startSetupMode() {
  setupModeActive = true;
  String bleName = String("Cierra-") + deviceShortId;
  String apName  = String("Cierra-Setup-") + deviceShortId;

  Serial.println("\n==========================================");
  Serial.printf("[SETUP] INTRARE ÎN SETUP MODE!\n");
  Serial.printf("[SETUP] Bluetooth (Android): %s\n", bleName.c_str());
  Serial.printf("[SETUP] Wi-Fi Hotspot (iOS): %s -> http://192.168.4.1\n", apName.c_str());
  Serial.println("==========================================\n");

  // 1. Scanare rețele Wi-Fi 2.4 GHz înainte de a porni AP + BLE
  scanNearbyWifiNetworks();

  // 2. Pornire SoftAP + Captive Portal DNS (fallback universal pentru iPhone Safari)
  WiFi.softAP(apName.c_str());
  IPAddress apIp = WiFi.softAPIP();
  setupDns.start(53, "*", apIp);

  setupHttp.on("/", HTTP_GET, []() {
    setupHttp.send(200, "text/html", buildSoftApHtml());
  });
  setupHttp.on("/save", HTTP_POST, []() {
    String ssid  = setupHttp.arg("ssid");
    String pass  = setupHttp.arg("pass");
    String host  = setupHttp.arg("host");
    String claim = setupHttp.arg("claim");
    host.replace("https://", "");
    host.replace("http://", "");
    int slash = host.indexOf('/');
    if (slash > 0) host = host.substring(0, slash);

    JsonDocument doc;
    doc["ssid"] = ssid;
    doc["pass"] = pass;
    doc["cloud_host"] = host;
    doc["cloud_port"] = 443;
    doc["cloud_tls"] = true;
    doc["claim_code"] = claim;
    String jsonStr;
    serializeJson(doc, jsonStr);

    if (applySetupJsonPayload(jsonStr)) {
      setupHttp.send(200, "text/html",
                     "<html><body style='font-family:sans-serif;background:#090d16;color:#34d399;text-align:center;padding:40px'>"
                     "<h2>Salvat!</h2><p style='color:#f3f6fc'>Boxa Cierra repornește și se conectează automat la Wi-Fi și la contul tău.</p></body></html>");
    } else {
      setupHttp.send(400, "text/plain", "Date invalide (SSID obligatoriu).");
    }
  });
  setupHttp.onNotFound([]() {
    setupHttp.sendHeader("Location", "http://192.168.4.1/", true);
    setupHttp.send(302, "text/plain", "");
  });
  setupHttp.begin();

  // 3. Pornire BLE GATT Server (Arduino Core 4.0 BLE.h — Web Bluetooth nativ pe Android)
  BTStatus st = BLE.begin(bleName);
  if (st) {
    BLE.setMTU(256);
    BLEServer server = BLE.createServer();
    server.onConnect([](BLEServer srv, const BLEConnInfo& conn) {
      Serial.printf("[BLE] Telefon conectat: %s (MTU %d)\n", conn.getAddress().toString().c_str(), conn.getMTU());
      bleRxAccum = "";
    });
    server.onDisconnect([](BLEServer srv, const BLEConnInfo& conn, uint8_t reason) {
      Serial.printf("[BLE] Telefon deconectat (0x%02X), repornire advertising...\n", reason);
      srv.startAdvertising();
    });

    BLEService svc = server.createService(CIERRA_BLE_SVC_UUID);

    BLECharacteristic infoChr = svc.createCharacteristic(
        CIERRA_BLE_INFO_UUID, BLEProperty::Read, BLEPermission::ReadOpen);
    JsonDocument infoDoc;
    infoDoc["uuid"] = deviceUuid;
    infoDoc["name"] = bleName;
    String infoJson;
    serializeJson(infoDoc, infoJson);
    infoChr.setValue(infoJson);

    BLECharacteristic scanChr = svc.createCharacteristic(
        CIERRA_BLE_SCAN_UUID, BLEProperty::Read, BLEPermission::ReadOpen);
    scanChr.setValue(scannedNetworksJson);

    bleStatChr = svc.createCharacteristic(
        CIERRA_BLE_STAT_UUID, BLEProperty::Read | BLEProperty::Notify, BLEPermission::ReadOpen);
    bleStatChr.setValue("READY");

    BLECharacteristic cfgChr = svc.createCharacteristic(
        CIERRA_BLE_CFG_UUID, BLEProperty::Write, BLEPermission::WriteOpen);
    cfgChr.onWrite([](BLECharacteristic c, const BLEConnInfo& conn) {
      String chunk = c.getStringValue();
      if (chunk.isEmpty()) return;
      if (chunk.startsWith("{") && chunk.endsWith("}")) {
        pendingBlePayload = chunk;
        pendingBleConfig = true;
        return;
      }
      bleRxAccum += chunk;
      int nl = bleRxAccum.indexOf('\n');
      if (nl >= 0) {
        pendingBlePayload = bleRxAccum.substring(0, nl);
        bleRxAccum = "";
        pendingBleConfig = true;
      } else if (bleRxAccum.startsWith("{") && bleRxAccum.endsWith("}")) {
        pendingBlePayload = bleRxAccum;
        bleRxAccum = "";
        pendingBleConfig = true;
      } else if (bleRxAccum.length() > 512) {
        bleRxAccum = "";
      }
    });

    server.start();
    BLEAdvertising adv = BLE.getAdvertising();
    adv.setName(bleName);
    adv.setScanResponse(true);
    adv.addServiceUUID(CIERRA_BLE_SVC_UUID);
    adv.start();
    Serial.println("[BLE] GATT Server activ și vizibil pentru Web Bluetooth!");
  } else {
    Serial.printf("[BLE] Nu a pornit (%s) — rămâne activ SoftAP 192.168.4.1\n", st.toString());
  }

  pendingTone = TONE_NOTIFY;
}

// =========================================================================
// MOD NORMAL: WI-FI + CLOUD WEBSOCKET + MQTT + UDP + UART C6
// =========================================================================
void handleJsonCommand(const JsonDocument& doc, JsonDocument* ackOut = nullptr) {
  const char* action = doc["action"] | "";
  const char* msgType = doc["type"] | "";

  // Confirmare asociere automată din Dokploy după claim_code
  if (strcmp(msgType, "claimed") == 0) {
    clearClaimCodeInNvs();
    pendingTone = TONE_NOTIFY;
    Serial.println("[CLOUD] Boxa a fost asociată automat în cont!");
    return;
  }

  if (action[0] == '\0') return;

  // Control oprire/pauză instant (<50 ms) și mod codec stream (ADPCM 4x / TTS mono)
  if (strcmp(action, "audio_stop") == 0 || strcmp(action, "audio_pause") == 0) {
    flushAudioBuffersNow();
    cloudStreamCodec = CODEC_PCM16_STEREO;
    return;
  }
  if (strcmp(action, "stream_begin") == 0) {
    flushAudioBuffersNow();
    const char* codec = doc["codec"] | "pcm16";
    if (strcmp(codec, "adpcm_ima") == 0) cloudStreamCodec = CODEC_ADPCM_IMA_STEREO;
    else if (strcmp(codec, "pcm_mono") == 0) cloudStreamCodec = CODEC_PCM16_MONO;
    else cloudStreamCodec = CODEC_PCM16_STEREO;
    return;
  }
  if (strcmp(action, "tts_begin") == 0) {
    cloudStreamCodec = ((doc["channels"] | 2) == 1) ? CODEC_PCM16_MONO : CODEC_PCM16_STEREO;
    wsPcmCarryLen = 0;
    adpcmBlockFill = 0;
    ttsReadyToPlay = false;
    ttsHoldSinceMs = millis();
    ttsHolding = true;
    return;
  }
  if (strcmp(action, "tts_end") == 0) {
    cloudStreamCodec = CODEC_PCM16_STEREO;
    wsPcmCarryLen = 0;
    adpcmBlockFill = 0;
    ttsHolding = false;
    ttsReadyToPlay = true;
    return;
  }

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
    const char* mac = doc["mac"]    | "";
    bool silent = doc["silent"] | false;
    sendToC6("espnow_send", dev, state, ev, mac);
    if (!silent) pendingTone = TONE_NOTIFY;
    if (ackOut) {
      (*ackOut)["device"] = dev;
      (*ackOut)["state"] = state;
    }
  } else if (strcmp(action, "register_device") == 0) {
    const char* dev = doc["device"] | "";
    if (dev[0] != '\0') sendToC6("register", dev, 1);
    if (ackOut) (*ackOut)["device"] = dev;
  } else if (strcmp(action, "discover_devices") == 0) {
    sendToC6("discover", "all", 1);
  } else if (strcmp(action, "pair_device") == 0) {
    const char* dev = doc["device"] | "lampa";
    const char* mac = doc["mac"] | "";
    sendToC6("pair", dev, 1, nullptr, mac);
    if (ackOut) {
      (*ackOut)["device"] = dev;
      (*ackOut)["mac"] = mac;
    }
  } else if (strcmp(action, "ota_update") == 0) {
    const char* target  = doc["target"]  | "s3";
    const char* url     = doc["url"]     | "";
    const char* sha256  = doc["sha256"]  | "";
    const char* version = doc["version"] | "";
    if (strcmp(target, "c6") == 0) {
      JsonDocument otaDoc;
      otaDoc["cmd"] = "ota_start";
      otaDoc["ssid"] = cfg.wifiSsid;
      otaDoc["pass"] = cfg.wifiPass;
      otaDoc["url"] = url;
      otaDoc["sha256"] = sha256;
      otaDoc["version"] = version;
      serializeJson(otaDoc, C6Serial);
      C6Serial.println();
      Serial.printf("[OTA] Comandă OTA transmisă pe UART către C6 Hub (v%s)\n", version);
    } else {
      pendingS3Ota.url     = String(url);
      pendingS3Ota.sha256  = String(sha256);
      pendingS3Ota.version = String(version);
      pendingS3Ota.active  = true;
      Serial.printf("[OTA] Update S3 programat (v%s): %s\n", version, url);
    }
    if (ackOut) {
      (*ackOut)["target"] = target;
      (*ackOut)["version"] = version;
    }
  } else if (strcmp(action, "play_wav") == 0) {
    const char* file = doc["file"] | "/test.wav";
    strncpy(pendingWavPath, file, sizeof(pendingWavPath) - 1);
    pendingWavPath[sizeof(pendingWavPath) - 1] = '\0';
    pendingWavFlag = true;
  } else if (strcmp(action, "volume") == 0) {
    int vol = doc["val"].is<int>() ? (int)doc["val"] : (int)(doc["volume"] | 80);
    if (vol < 0) vol = 0;
    if (vol > 100) vol = 100;
    volumePercent = vol;
    saveVolumeToNvs(vol);
    if (ackOut) (*ackOut)["volume"] = vol;
  } else if (strcmp(action, "setup_mode") == 0) {
    requestFactoryReset = true;
  } else if (strcmp(action, "ping_c6") == 0) {
    sendToC6("ping", "c6", 1);
  } else if (strcmp(action, "ping") == 0) {
    if (ackOut) {
      (*ackOut)["ip"] = WiFi.localIP().toString();
      (*ackOut)["c6_online"] = c6Online;
      (*ackOut)["volume"] = (int)volumePercent;
      (*ackOut)["playing"] = isPlayingUdp;
      (*ackOut)["fw_version"] = FW_VERSION;
      if (c6FwVersion[0] != '\0') (*ackOut)["c6_fw_version"] = c6FwVersion;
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
  if (!MQTT_BROKER || MQTT_BROKER[0] == '\0') return;
  if (WiFi.status() != WL_CONNECTED || mqtt.connected() || isPlayingUdp) return;
  static uint32_t lastAttempt = 0;
  uint32_t now = millis();
  if (now - lastAttempt < 30000) return;
  lastAttempt = now;

  wifiClient.setTimeout(2000);
  String clientId = String("cierra-s3-") + deviceShortId;
  if (mqtt.connect(clientId.c_str())) {
    Serial.println("[MQTT] Conectat!");
    mqtt.subscribe("cierra/cmd");
    String uuidTopic = String("cierra/") + deviceUuid + "/cmd";
    mqtt.subscribe(uuidTopic.c_str());
    publishMqttStatus();
  }
}

void pollC6Uart() {
  static char lineBuf[512];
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
        c6Online = true;
        const char* event = doc["event"] | "";
        const char* fw = doc["fw"] | "";
        if (fw[0] != '\0') {
          strncpy(c6FwVersion, fw, sizeof(c6FwVersion) - 1);
          c6FwVersion[sizeof(c6FwVersion) - 1] = '\0';
        }
        if (strcmp(event, "motion") == 0) pendingTone = TONE_ALERT;

        if (mqtt.connected()) mqtt.publish("cierra/events", lineBuf);
        if (lastControllerIp != IPAddress(0, 0, 0, 0)) {
          udpCmd.beginPacket(lastControllerIp, lastControllerEventPort);
          udpCmd.write((const uint8_t*)lineBuf, strlen(lineBuf));
          udpCmd.endPacket();
        }
        if (cloudWsConnected) wsSendText(lineBuf);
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
    if (len > 0) enqueueAudioPcm(pkt, (size_t)len, false);
    packetSize = udpAudio.parsePacket();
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

void pollCloudWebSocket() {
  if (cfg.cloudHost.isEmpty()) return;

  static uint32_t lastReconnectMs = 0;
  static uint32_t lastPingMs = 0;

  if (!cloudWsConnected || !wsClient || !wsClient->connected()) {
    if (cloudWsConnected) {
      wsDisconnect("conexiune pierdută");
    }
    if (millis() - lastReconnectMs < 2000) return;
    lastReconnectMs = millis();

    // IMPORTANT în Arduino Core 3.x/4.0: setTimeout() primește MILISECUNDE (nu secunde)!
    if (cfg.cloudTls) {
      wsTlsClient.setInsecure();
      wsTlsClient.setTimeout(10000);
      wsTlsClient.setNoDelay(true);
      wsClient = &wsTlsClient;
    } else {
      wsPlainClient.setTimeout(10000);
      wsPlainClient.setNoDelay(true);
      wsClient = &wsPlainClient;
    }

    String wsPath = String("/ws/speaker/") + deviceUuid;
    if (!cfg.claimCode.isEmpty()) {
      wsPath += "?claim=" + cfg.claimCode;
    }

    Serial.printf("[CLOUD] Conectare %s://%s:%u%s ...\n",
                  cfg.cloudTls ? "wss" : "ws", cfg.cloudHost.c_str(), cfg.cloudPort, wsPath.c_str());
    if (!wsClient->connect(cfg.cloudHost.c_str(), cfg.cloudPort)) {
      Serial.println("[CLOUD] Conexiune TCP eșuată.");
      return;
    }

    char req[448];
    snprintf(req, sizeof(req),
             "GET %s HTTP/1.1\r\n"
             "Host: %s\r\n"
             "Upgrade: websocket\r\n"
             "Connection: Upgrade\r\n"
             "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
             "Sec-WebSocket-Version: 13\r\n\r\n",
             wsPath.c_str(), cfg.cloudHost.c_str());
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
    hello["tts_mono"] = true;
    hello["adpcm"] = true;
    hello["fw_version"] = FW_VERSION;
    if (c6FwVersion[0] != '\0') hello["c6_fw_version"] = c6FwVersion;
    if (!cfg.claimCode.isEmpty()) hello["claim_code"] = cfg.claimCode;
    char out[384];
    serializeJson(hello, out, sizeof(out));
    wsSendText(out);

    // Odată conectată curat la Cloud WebSocket, confirmăm imaginea OTA (anulează rollback-ul automat)
    if (!otaAppMarkedValid) {
      esp_ota_mark_app_valid_cancel_rollback();
      otaAppMarkedValid = true;
    }
    return;
  }

  if (millis() - lastPingMs >= 20000) {
    lastPingMs = millis();
    wsSendFrame(0x09, nullptr, 0);
  }

  // Telemetrie ușoară nivel buffer PSRAM la fiecare 500 ms în timpul redării -> flow control în buclă închisă pe server
  static uint32_t lastBufReportMs = 0;
  if ((isPlayingUdp || ringUsedBytes() > 0) && (millis() - lastBufReportMs >= 500)) {
    lastBufReportMs = millis();
    uint32_t bufMs = (uint32_t)(((uint64_t)ringUsedBytes() * 1000ULL) / (SAMPLE_RATE * 4ULL));
    char bufMsg[48];
    snprintf(bufMsg, sizeof(bufMsg), "{\"type\":\"buf\",\"ms\":%lu}", (unsigned long)bufMs);
    wsSendText(bufMsg);
  }

  static uint8_t wsBuf[8192];
  static uint8_t wsFragOpcode = 0x02;
  int framesHandled = 0;
  while (wsClient->available() >= 2 && framesHandled < 16) {
    // Păstrează 64 KB liber în PSRAM (un cadru ADPCM de 4 KB se expandează în ~16 KB PCM)
    if (ringFreeBytes() < 65536) break;
    framesHandled++;

    uint8_t hdr[2];
    if (!wsReadExact(hdr, 2, 4000)) { wsDisconnect("timeout header"); return; }
    uint8_t opcode = hdr[0] & 0x0F;
    bool masked = (hdr[1] & 0x80) != 0;
    size_t payLen = hdr[1] & 0x7F;

    if (opcode == 0x01 || opcode == 0x02) {
      wsFragOpcode = opcode;
    }
    uint8_t effectiveOpcode = (opcode == 0x00) ? wsFragOpcode : opcode;

    if (payLen == 126) {
      uint8_t ext[2];
      if (!wsReadExact(ext, 2, 4000)) { wsDisconnect("timeout len16"); return; }
      payLen = ((size_t)ext[0] << 8) | ext[1];
    } else if (payLen == 127) {
      wsDisconnect("frame 64-bit nesuportat");
      return;
    }

    uint8_t maskKey[4] = {0, 0, 0, 0};
    if (masked && !wsReadExact(maskKey, 4, 4000)) { wsDisconnect("timeout mask"); return; }

    if (payLen > sizeof(wsBuf) - 1) {
      size_t rem = payLen;
      while (rem > 0) {
        size_t chunk = (rem < sizeof(wsBuf)) ? rem : sizeof(wsBuf);
        if (!wsReadExact(wsBuf, chunk, 4000)) { wsDisconnect("timeout payload mare"); return; }
        if (effectiveOpcode == 0x02 && !masked) enqueueAudioPcm(wsBuf, chunk, true);
        rem -= chunk;
      }
      continue;
    }

    if (payLen > 0 && !wsReadExact(wsBuf, payLen, 4000)) { wsDisconnect("timeout payload"); return; }
    if (masked) {
      for (size_t i = 0; i < payLen; i++) wsBuf[i] ^= maskKey[i & 3U];
    }

    if (effectiveOpcode == 0x02) {
      enqueueAudioPcm(wsBuf, payLen, true);
    } else if (effectiveOpcode == 0x01) {
      wsBuf[payLen] = '\0';
      JsonDocument doc;
      if (!deserializeJson(doc, (const char*)wsBuf)) {
        JsonDocument ack;
        handleJsonCommand(doc, &ack);
        if (!ack.isNull()) {
          char out[256];
          serializeJson(ack, out, sizeof(out));
          wsSendText(out);
        }
      }
    } else if (opcode == 0x09) {
      wsSendFrame(0x0A, wsBuf, payLen);
    } else if (opcode == 0x08) {
      wsDisconnect("close de la server");
      return;
    }
  }
}

// --- ACTUALIZARE FIRMWARE OTA HTTPS PENTRU XIAO ESP32-S3 (CU SHA-256 + ROLLBACK AUTOMAT) ---
void sendS3OtaStatus(const char* status, int pct, const char* msg = nullptr, const char* ver = nullptr) {
  JsonDocument doc;
  doc["type"] = "ota_status";
  doc["target"] = "s3";
  doc["status"] = status;
  doc["pct"] = pct;
  doc["fw"] = FW_VERSION;
  if (ver && ver[0] != '\0') doc["version"] = ver;
  if (msg && msg[0] != '\0') doc["msg"] = msg;
  char out[320];
  serializeJson(doc, out, sizeof(out));
  wsSendText(out);
  Serial.printf("[S3 OTA] status=%s pct=%d msg=%s\n", status, pct, msg ? msg : "");
}

void performS3Ota() {
  String url     = pendingS3Ota.url;
  String shaExp  = pendingS3Ota.sha256;
  String version = pendingS3Ota.version;
  pendingS3Ota.active = false;
  shaExp.toLowerCase();

  if (url.isEmpty()) {
    sendS3OtaStatus("error", 0, "URL firmware lipsă.", version.c_str());
    return;
  }

  flushAudioBuffersNow();
  if (audioTimer) timerStop(audioTimer);
  sendS3OtaStatus("downloading", 5, "Descărcare firmware S3...", version.c_str());

  auto failAndResume = [&](const char* msg) {
    Update.abort();
    if (audioTimer) timerStart(audioTimer);
    sendS3OtaStatus("error", 0, msg, version.c_str());
  };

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
    failAndResume("URL update S3 invalid.");
    return;
  }

  http.setTimeout(15000);
  http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);
  int httpCode = http.GET();
  if (httpCode != HTTP_CODE_OK) {
    String err = String("Serverul a răspuns HTTP ") + httpCode;
    http.end();
    failAndResume(err.c_str());
    return;
  }

  int contentLen = http.getSize();
  if (contentLen <= 65536) {
    http.end();
    failAndResume("Fișier firmware S3 invalid sau prea mic.");
    return;
  }

  if (!Update.begin((size_t)contentLen, U_FLASH)) {
    String err = String("Update.begin eșuat: ") + Update.errorString();
    http.end();
    failAndResume(err.c_str());
    return;
  }

  uint8_t* buf = (uint8_t*)malloc(2048);
  if (!buf) {
    http.end();
    failAndResume("Memorie insuficientă pentru OTA.");
    return;
  }

  SHA256Builder sha;
  sha.begin();

  WiFiClient* stream = http.getStreamPtr();
  size_t written = 0;
  int lastPct = 5;
  uint32_t lastDataMs = millis();

  while (written < (size_t)contentLen) {
    int avail = stream->available();
    if (avail > 0) {
      size_t toRead = ((size_t)avail > 2048) ? 2048 : (size_t)avail;
      size_t rem = (size_t)contentLen - written;
      if (toRead > rem) toRead = rem;
      int n = stream->readBytes(buf, toRead);
      if (n > 0) {
        lastDataMs = millis();
        if (Update.write(buf, (size_t)n) != (size_t)n) {
          free(buf);
          http.end();
          failAndResume("Eroare scriere Flash pe S3.");
          return;
        }
        sha.add(buf, (size_t)n);
        written += (size_t)n;
        int pct = 5 + (int)((written * 90ULL) / (size_t)contentLen);
        if (pct >= lastPct + 10 || written == (size_t)contentLen) {
          lastPct = pct;
          sendS3OtaStatus("downloading", pct, "Instalare firmware S3...", version.c_str());
        }
      }
    } else {
      if (!http.connected() || (millis() - lastDataMs) > 15000) {
        free(buf);
        http.end();
        failAndResume("Descărcare întreruptă (timeout).");
        return;
      }
      vTaskDelay(pdMS_TO_TICKS(5));
    }
  }

  free(buf);
  http.end();

  sha.calculate();
  String shaHex = sha.toString();
  shaHex.toLowerCase();

  if (!shaExp.isEmpty() && shaExp != shaHex) {
    failAndResume("Verificare SHA-256 eșuată (fișier corupt).");
    return;
  }

  if (!Update.end(true)) {
    String err = String("Finalizare OTA S3 eșuată: ") + Update.errorString();
    failAndResume(err.c_str());
    return;
  }

  sendS3OtaStatus("rebooting", 100, "Boxa S3 actualizată! Repornire...", version.c_str());
  vTaskDelay(pdMS_TO_TICKS(450));
  ESP.restart();
}

// --- CORE 0: TASK REȚEA NORMAL (Wi-Fi + Cloud WSS + MQTT + UDP + UART C6) ---
void netTask(void* pvParameters) {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setTxPower(WIFI_POWER_11dBm);
  WiFi.begin(cfg.wifiSsid.c_str(), cfg.wifiPass.c_str());

  mqtt.setServer(MQTT_BROKER, MQTT_PORT);
  mqtt.setCallback(onMqttMessage);

  bool netStarted = false;
  bool everConnected = false;
  uint32_t connectStartMs = millis();
  uint32_t lastWifiDot = 0;
  Serial.printf("[WIFI] Conectare la '%s'", cfg.wifiSsid.c_str());

  for (;;) {
    pollC6Uart();

    if (WiFi.status() == WL_CONNECTED) {
      if (!netStarted) {
        netStarted = true;
        everConnected = true;
        Serial.printf("\n[WIFI] Conectat! IP=%s | UDP Audio=%u | UDP Cmd=%u\n",
                      WiFi.localIP().toString().c_str(), UDP_AUDIO_PORT, UDP_CMD_PORT);
        Serial.printf("[CIERRA] Device UUID: %s | FW: v%s\n", deviceUuid, FW_VERSION);
        udpAudio.begin(UDP_AUDIO_PORT);
        udpCmd.begin(UDP_CMD_PORT);
        sendToC6("ping", "c6", 1);
      }
      pollUdpAudio();
      pollUdpCommands();
      pollCloudWebSocket();
      if (pendingS3Ota.active) {
        performS3Ota();
      }
      ensureMqttConnection();
      mqtt.loop();
    } else {
      if (netStarted) {
        netStarted = false;
        wsDisconnect();
        Serial.println("[WIFI] Deconectat, reconectare...");
      }
      if (!everConnected && (millis() - connectStartMs >= WIFI_FAIL_SETUP_MS)) {
        // Dacă rulează un firmware OTA nou neverificat, revenim automat la versiunea anterioară fără să ștergem Wi-Fi!
        esp_ota_img_states_t otaState = ESP_OTA_IMG_UNDEFINED;
        const esp_partition_t* running = esp_ota_get_running_partition();
        if (running && esp_ota_get_state_partition(running, &otaState) == ESP_OK &&
            otaState == ESP_OTA_IMG_PENDING_VERIFY) {
          Serial.println("\n[OTA] Firmware nou nu a putut intra pe Wi-Fi -> ROLLBACK AUTOMAT la versiunea anterioară!");
          esp_ota_mark_app_invalid_rollback_and_reboot();
        }
        Serial.println("\n[WIFI] Conectare eșuată după 25s -> trecere automată în Setup Mode (BLE + SoftAP)!");
        requestFactoryReset = true;
        vTaskDelay(pdMS_TO_TICKS(1000));
        continue;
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
  uint32_t bufBytes = ringUsedBytes();
  Serial.printf("[STATUS] mode=%s uuid=%s ssid=%s cloudHost=%s cloud=%d ip=%s pwm=%luHz vol=%ld%% c6=%d pkts=%lu buf=%lu/%luKB dropB=%lu underruns=%lu\n",
                setupModeActive ? "SETUP_BLE_AP" : "NORMAL",
                deviceUuid,
                cfg.wifiSsid.c_str(),
                cfg.cloudHost.c_str(),
                cloudWsConnected,
                WiFi.localIP().toString().c_str(),
                (unsigned long)pwmActualFreq,
                (long)volumePercent,
                c6Online,
                (unsigned long)udpPacketsRx,
                (unsigned long)(bufBytes / 1024),
                (unsigned long)(ringSize / 1024),
                (unsigned long)udpBytesDrop,
                (unsigned long)audioUnderruns);
}

void pollUsbSerial() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r' || c == '\n' || c == ' ') continue;

    if (c == 't' || c == 'T') pendingTone = TONE_STARTUP_TEST;
    else if (c == 'n' || c == 'N') pendingTone = TONE_NOTIFY;
    else if (c == 'a' || c == 'A') pendingTone = TONE_ALERT;
    else if (c == 'w' || c == 'W') {
      strncpy(pendingWavPath, "/test.wav", sizeof(pendingWavPath) - 1);
      pendingWavFlag = true;
    } else if (c == 'p' || c == 'P') sendToC6("ping", "c6", 1);
    else if (c == 'r' || c == 'R') requestFactoryReset = true;
    else if (c == '+') {
      int32_t next = volumePercent + 10;
      if (next > 100) next = 100;
      volumePercent = next;
      saveVolumeToNvs(next);
      Serial.printf("[AUDIO] Volum: %ld%%\n", (long)volumePercent);
    } else if (c == '-') {
      int32_t next = volumePercent - 10;
      if (next < 0) next = 0;
      volumePercent = next;
      saveVolumeToNvs(next);
      Serial.printf("[AUDIO] Volum: %ld%%\n", (long)volumePercent);
    } else if (c == 's' || c == 'S') printStatus();
    else if (c == 'h' || c == '?') {
      Serial.println("[CIERRA] Serial: t=test, n=notify, a=alert, w=wav, p=ping C6, r=reset Setup Mode, +/-=volum, s=status");
    }
  }
}

void pollSetupButton() {
  static uint32_t pressedSince = 0;
  if (digitalRead(PIN_SETUP_BTN) == LOW) {
    if (pressedSince == 0) pressedSince = millis();
    else if (millis() - pressedSince >= 3000) {
      pressedSince = 0;
      requestFactoryReset = true;
    }
  } else {
    pressedSince = 0;
  }
}

void setup() {
  Serial.begin(115200);
  delay(800);

  pinMode(PIN_SETUP_BTN, INPUT_PULLUP);
  initDeviceUuid();
  loadConfigFromNvs();

  Serial.println("\n=== Cierra XIAO ESP32-S3 Smart Speaker Boot ===");
  Serial.printf("[CIERRA] Device UUID: %s | BLE Name: Cierra-%s\n", deviceUuid, deviceShortId);
  Serial.println("[CIERRA] Ține butonul BOOT (GPIO0) 3s sau apasă 'r' în Serial pentru Setup Mode (BLE + Wi-Fi).");

  // Alocare ring buffer mare de 512 KB în PSRAM (fallback 64 KB RAM intern)
  ringBuf = (uint8_t*)ps_malloc(RING_SIZE_PSRAM);
  if (ringBuf) {
    ringSize = RING_SIZE_PSRAM;
  } else {
    ringBuf = (uint8_t*)malloc(RING_SIZE_FALLBACK);
    ringSize = ringBuf ? RING_SIZE_FALLBACK : 0;
  }
  ringMask = (ringSize > 0) ? (ringSize - 1) : 0;
  Serial.printf("[MEM] Audio Ring Buffer: %lu KB (%s)\n",
                (unsigned long)(ringSize / 1024),
                (ringSize == RING_SIZE_PSRAM) ? "PSRAM 8MB" : "RAM intern");

  littleFsReady = LittleFS.begin(true);
  C6Serial.begin(115200, SERIAL_8N1, PIN_UART_RX, PIN_UART_TX);
  sendToC6("ping", "c6", 1);

  // Task Audio dedicat pe Core 1 la prioritate 2 (peste loopTask) — alimentează timer-ul HW 24 kHz
  xTaskCreatePinnedToCore(audioTask, "AudioPWM", 6144, nullptr, 2, nullptr, 1);

  if (cfg.wifiSsid.isEmpty()) {
    startSetupMode();
  } else {
    // Mod normal: BLE NU este pornit deloc -> 100% RAM și radio 2.4 GHz pentru Wi-Fi + Audio + OTA
    xTaskCreatePinnedToCore(netTask, "NetBridge", 14336, nullptr, 2, nullptr, 0);
  }
}

void loop() {
  pollUsbSerial();
  pollSetupButton();

  if (requestFactoryReset) {
    requestFactoryReset = false;
    clearWifiAndEnterSetup();
  }

  if (setupModeActive) {
    setupDns.processNextRequest();
    setupHttp.handleClient();
    pollC6Uart();
    if (pendingBleConfig) {
      pendingBleConfig = false;
      String payload = pendingBlePayload;
      pendingBlePayload = "";
      applySetupJsonPayload(payload);
    }
  }

  if (requestReboot) {
    requestReboot = false;
    delay(550);
    ESP.restart();
  }

  vTaskDelay(pdMS_TO_TICKS(15));
}
