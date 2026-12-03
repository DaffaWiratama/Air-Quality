/*
  nafas_node.ino -- air-quality node firmware (ESP32 + PMS5003 + MQ-135 + DHT11)

  What it does
    Every POST_INTERVAL_MS it reads the three sensors and POSTs one small JSON
    document to the dashboard's /api/ingest endpoint. If the network is down it
    keeps retrying with backoff and buffers nothing (see "Buffer or not?" below).

  Wiring (ESP32 DevKit v1, 3.3 V logic)
    PMS5003  VCC -> 5V (it needs 5 V; it will not run reliably on 3.3 V)
             GND -> GND
             TX  -> GPIO 16 (RX2)
             RX  -> GPIO 17 (TX2)
             SET/RESET -> 3V3 (leave the sensor in continuous mode)
    MQ-135   VCC -> 5V
             GND -> GND
             AO  -> GPIO 34 (ADC1, input-only -- do NOT use ADC2 pins, they
                   are unusable while WiFi is on)
    DHT11    VCC -> 3V3
             GND -> GND
             DATA -> GPIO 4 (with a 10k pull-up to 3V3)
             If you have a DHT22 instead, set DHT_TYPE to DHT22 below.

  Libraries (Arduino IDE -> Library Manager)
    "DHT sensor library" by Adafruit       (+ "Adafruit Unified Sensor")
    PMS5003 needs no library: it is read here over Serial2 directly, because the
    frame format is 32 bytes and the libraries mostly add a failure mode.

  Board settings
    Board: "ESP32 Dev Module"   Upload speed: 921600
    Partition: default is fine (this sketch is ~900 kB)

  Two things that matter more than the code
    1. BURN-IN. A new MQ-135 needs 24-48 hours of continuous power before its
       output is stable. Readings taken in the first hours drift downwards and
       are not usable. Run the sensor for two days, then note the ADC value in
       clean air (the baseline); that number goes into the server's config so
       the gas reading can be shown as a multiple of "normal".
    2. PCM/PM2.5 ARE NOT COMPARABLE TO A REGULATOR'S MONITOR. PMS5003 reports
       the mass of particles it counts by laser scattering. The number responds
       to humidity (the server de-humidifies it) and is not a reference-grade
       measurement. Compare trends and relative differences, not absolute
       values against an official station.

  Secrets
    Copy config.example.h to config.h and fill it in. config.h is gitignored.
*/

#include <WiFi.h>
#include <HTTPClient.h>
#include <DHT.h>

#include "config.h"          // WIFI_SSID, WIFI_PASS, INGEST_URL, NODE_ID, NODE_TOKEN

// ------------------------------------------------------------------ pin map
static const int PIN_PMS_RX = 16;      // ESP32 RX2 <- PMS5003 TX
static const int PIN_PMS_TX = 17;      // ESP32 TX2 -> PMS5003 RX
static const int PIN_MQ135  = 34;      // ADC1 channel 6, input only
static const int PIN_DHT    = 4;
#define DHT_TYPE DHT11                 // DHT22 if that is what you have

// ------------------------------------------------------------------ timing
static const uint32_t POST_INTERVAL_MS = 2UL * 60UL * 1000UL;   // every 2 min
static const uint32_t PMS_WARMUP_MS    = 30UL * 1000UL;         // fan spin-up
static const uint8_t  MQ_SAMPLES       = 16;   // averaged to damp ADC noise

DHT dht(PIN_DHT, DHT_TYPE);

// ------------------------------------------------------------ PMS5003 frame
// 32-byte frame: 0x42 0x4D, 2 length bytes, 2x13 data words, 2 checksum bytes.
// Data word 0 = PM1.0, 1 = PM2.5, 2 = PM10 (all "atmospheric", ug/m3).
struct Pms {
  bool  ok = false;
  float pm1_0 = NAN, pm2_5 = NAN, pm10 = NAN;
};

static uint16_t pmsWord(const uint8_t *b, int i) {
  return (uint16_t)(b[i] << 8) | b[i + 1];
}

Pms readPms() {
  Pms out;
  uint8_t buf[32];
  // flush whatever is pending so we start on a frame boundary
  while (Serial2.available()) Serial2.read();

  uint32_t deadline = millis() + 2000;
  int n = 0;
  while (millis() < deadline && n < 32) {
    if (!Serial2.available()) { delay(2); continue; }
    uint8_t c = Serial2.read();
    if (n == 0 && c != 0x42) continue;          // hunt for the header
    if (n == 1 && c != 0x4D) { n = 0; continue; }
    buf[n++] = c;
  }
  if (n < 32) return out;                        // timeout: sensor absent

  uint16_t len = pmsWord(buf, 2);
  if (len != 28) return out;                     // not a data frame
  uint16_t sum = 0;
  for (int i = 0; i < 30; i++) sum += buf[i];
  if (sum != pmsWord(buf, 30)) return out;        // checksum: drop the frame

  out.pm1_0 = pmsWord(buf, 4);                    // word 10 of the frame
  out.pm2_5 = pmsWord(buf, 6);
  out.pm10  = pmsWord(buf, 8);
  out.ok = true;
  return out;
}

// ------------------------------------------------------------------- MQ-135
// Averaged raw ADC. The sensor is not linear and not selective, so the firmware
// forwards the raw count and the server turns it into a ratio against the
// calibrated clean-air baseline. Doing the curve fitting on the server means the
// calibration can be corrected without reflashing every node.
float readMq135() {
  uint32_t acc = 0;
  for (uint8_t i = 0; i < MQ_SAMPLES; i++) {
    acc += analogRead(PIN_MQ135);
    delay(10);
  }
  return (float)acc / MQ_SAMPLES;
}

// -------------------------------------------------------------------- WiFi
void ensureWifi() {
  if (WiFi.status() == WL_CONNECTED) return;
  Serial.printf("[wifi] connecting to %s", WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  uint32_t deadline = millis() + 20000;
  while (WiFi.status() != WL_CONNECTED && millis() < deadline) {
    delay(400);
    Serial.print('.');
  }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf(" ok, ip %s rssi %d\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
  } else {
    Serial.println(" failed; will retry next cycle");
  }
}

// ---------------------------------------------------------------- ingestion
// A node that cannot reach the server keeps measuring and drops the sample.
// Buffering looks attractive but a 30-minute-old PM reading is worse than no
// reading on a map that claims to be live, and the SPIFFS ring buffer is one
// more thing to corrupt after a power cut.
bool post(const Pms &pms, float mq, float t, float rh) {
  if (WiFi.status() != WL_CONNECTED) return false;

  String body = "{";
  body += "\"uptime_s\":" + String(millis() / 1000UL);
  body += ",\"rssi\":" + String(WiFi.RSSI());
  if (pms.ok) {
    if (!isnan(pms.pm1_0)) body += ",\"pm1_0\":" + String(pms.pm1_0, 1);
    if (!isnan(pms.pm2_5)) body += ",\"pm2_5\":" + String(pms.pm2_5, 1);
    if (!isnan(pms.pm10))  body += ",\"pm10\":"  + String(pms.pm10, 1);
  }
  if (!isnan(mq)) body += ",\"mq135_raw\":" + String(mq, 0);
  if (!isnan(t))  body += ",\"temp_c\":"    + String(t, 1);
  if (!isnan(rh)) body += ",\"rh_pct\":"    + String(rh, 1);
  body += "}";

  HTTPClient http;
  http.setTimeout(8000);
  http.begin(INGEST_URL);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Node-Id", NODE_ID);
  http.addHeader("X-Node-Token", NODE_TOKEN);

  int code = http.POST(body);
  if (code > 0) {
    Serial.printf("[post] %d %s\n", code, http.getString().c_str());
  } else {
    Serial.printf("[post] failed: %s\n", http.errorToString(code).c_str());
  }
  http.end();
  return code == 200;
}

// -------------------------------------------------------------------- setup
void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println("\nnafas node booting");

  Serial2.begin(9600, SERIAL_8N1, PIN_PMS_RX, PIN_PMS_TX);   // PMS5003 is 9600
  analogReadResolution(12);                                   // 0..4095
  dht.begin();

  // the fan in a PMS5003 needs to run before the first reading means anything
  Serial.printf("[pms] warm-up %lu s\n", PMS_WARMUP_MS / 1000);
  uint32_t t0 = millis();
  while (millis() - t0 < PMS_WARMUP_MS) {
    if (Serial2.available()) Serial2.read();
    delay(100);
  }

  ensureWifi();
}

// --------------------------------------------------------------------- loop
void loop() {
  ensureWifi();

  Pms pms = readPms();
  if (!pms.ok) Serial.println("[pms] no frame (check wiring / 5V supply)");

  float mq = readMq135();
  float t  = dht.readTemperature();
  float rh = dht.readHumidity();
  if (isnan(t) || isnan(rh)) Serial.println("[dht] read failed (checksum)");

  Serial.printf("[data] pm2.5=%.1f pm10=%.1f mq=%.0f t=%.1f rh=%.1f\n",
                pms.pm2_5, pms.pm10, mq, t, rh);

  post(pms, mq, t, rh);

  // Sleep between samples instead of delay(): the WiFi stack keeps its
  // association alive, so the next POST does not pay for a reconnect.
  uint32_t until = millis() + POST_INTERVAL_MS;
  while (millis() < until) delay(1000);
}
