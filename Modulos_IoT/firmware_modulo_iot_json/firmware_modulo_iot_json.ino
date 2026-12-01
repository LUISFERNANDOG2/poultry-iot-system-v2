/* ============================================================================
 * Firmware del nodo ambiental (ESP32) — contrato de telemetría v1
 * Autores: Luis Fernando González González, Isaac Castro Islas
 *
 * Nodo v1 (dic 2026):
 *   SHT31    I2C 0x44 (SDA/SCL compartidos)     temp °C, hum %
 *   SEN0469  I2C 0x74, modo pasivo             nh3 ppm (DFRobot, electroquímico)
 *   MH-Z19C  UART2 9600                         co2 ppm (NDIR, sin calibraciones)
 *   ZE07-CO  UART1 9600, tramas automáticas     co ppm (electroquímico)
 *   Opcionales analógicos: O2 (Grove ME2-O2) y anemómetro.
 *
 * Publica en MQTT sobre TLS (8883) con usuario y contraseña:
 *   sensor/modulo<N>/data       JSON con id_lectura, hora (UTC) y variables
 *   sensor/modulo<N>/status     "online"/"offline" retenido (LWT)
 *   sensor/modulo<N>/heartbeat  {"timestamp","uptime_seconds","rssi_dbm"}
 *
 * Contrato (CLAUDE.md, "Telemetry contract"):
 *   temp °C, hum %, co2 ppm son obligatorios; co, nh3 (ppm), o2 (% vol.)
 *   y vel (m/s) son opcionales y se envían null si no hay sensor, si no
 *   responden o si salen del rango del contrato. Un valor opcional fuera de
 *   rango haría que el suscriptor descarte toda la lectura, por eso se
 *   anula aquí.
 *
 * Configuración: copiar config.example.h como config.h.
 * Bibliotecas: Adafruit SHT31, PubSubClient, ArduinoJson 7.
 * DFRobot_MultiGasSensor va incluida en src/ (no está en el gestor de Arduino).
 * ============================================================================
 */

#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <ESPmDNS.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <Adafruit_SHT31.h>
#include <math.h>
#include <time.h>
#include "src/DFRobot_MultiGasSensor/DFRobot_MultiGasSensor.h"

#include "config.h"

// ---------- Tópicos ----------
static char topicData[48];
static char topicStatus[48];
static char topicHeartbeat[48];
static char clientId[40];

// ---------- Límites del contrato ----------
struct Range { float minV; float maxV; };
static const Range R_TEMP = {-40.0f, 125.0f};
static const Range R_HUM  = {0.0f, 100.0f};
static const Range R_CO2  = {400.0f, 5000.0f};
static const Range R_CO   = {0.0f, 500.0f};
static const Range R_NH3  = {0.0f, 100.0f};
static const Range R_O2   = {0.0f, 25.0f};
static const Range R_VEL  = {0.0f, 30.0f};

// ---------- Hardware ----------
Adafruit_SHT31 sht;
DFRobot_GAS_I2C nh3Sensor(&Wire, NH3_I2C_ADDR);
HardwareSerial co2Serial(2);
HardwareSerial coSerial(1);
bool shtReady = false;
bool nh3Ready = false;

#ifdef MQTT_MDNS_HOST
// El broker se localiza por mDNS (su IP cambia según la red), así que el
// certificado se valida contra un nombre fijo y no contra la IP descubierta.
class NamedTlsClient : public WiFiClientSecure {
public:
    using WiFiClientSecure::connect;
    int connect(IPAddress ip, uint16_t port) override {
        return WiFiClientSecure::connect(ip, port, MQTT_TLS_NAME, MQTT_CA_CERT, nullptr, nullptr);
    }
};
NamedTlsClient tlsClient;
#else
WiFiClientSecure tlsClient;
#endif
PubSubClient mqtt(tlsClient);

unsigned long lastTelemetry = 0;
unsigned long lastHeartbeat = 0;
unsigned long lastMqttAttempt = 0;
uint32_t sequence = 0;

// ============================================================================
// Utilidades
// ============================================================================
static bool inRange(float v, const Range& r) {
    return isfinite(v) && v >= r.minV && v <= r.maxV;
}

static void setOptional(JsonDocument& doc, const char* key, float v, const Range& r, int decimals) {
    if (inRange(v, r)) {
        float p = powf(10.0f, decimals);
        doc[key] = roundf(v * p) / p;
    } else {
        doc[key] = nullptr;
    }
}

static bool clockIsValid() {
    return time(nullptr) > 1704067200;  // 2024-01-01T00:00:00Z
}

static void isoUtcNow(char* out, size_t len) {
    time_t now = time(nullptr);
    struct tm t;
    gmtime_r(&now, &t);
    strftime(out, len, "%Y-%m-%dT%H:%M:%SZ", &t);
}

// ============================================================================
// Red
// ============================================================================
static void ensureWifi() {
    if (WiFi.status() == WL_CONNECTED) return;

    Serial.printf("[WIFI] Conectando a %s", WIFI_SSID);
    WiFi.mode(WIFI_STA);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    unsigned long start = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - start < 30000UL) {
        delay(500);
        Serial.print('.');
    }
    if (WiFi.status() == WL_CONNECTED) {
        Serial.printf("\n[WIFI] IP %s RSSI %d dBm\n",
                      WiFi.localIP().toString().c_str(), WiFi.RSSI());
    } else {
        Serial.println("\n[WIFI] Sin conexión; se reintenta en el siguiente ciclo");
    }
}

static void ensureClock() {
    if (clockIsValid()) return;

    configTime(0, 0, NTP_SERVER_1, NTP_SERVER_2);
    Serial.print("[NTP] Sincronizando");
    unsigned long start = millis();
    while (!clockIsValid() && millis() - start < 20000UL) {
        delay(500);
        Serial.print('.');
    }
    Serial.println(clockIsValid() ? " ok" : " sin hora; no se publicará telemetría");
}

static void ensureMqtt() {
    if (mqtt.connected()) return;
    if (WiFi.status() != WL_CONNECTED || !clockIsValid()) return;
    if (millis() - lastMqttAttempt < 5000UL) return;
    lastMqttAttempt = millis();

#ifdef MQTT_MDNS_HOST
    static bool mdnsStarted = false;
    if (!mdnsStarted) mdnsStarted = MDNS.begin(clientId);
    IPAddress brokerIp = MDNS.queryHost(MQTT_MDNS_HOST);
    if (brokerIp == IPAddress()) {
        Serial.printf("[MQTT] %s.local no responde por mDNS\n", MQTT_MDNS_HOST);
        return;
    }
    mqtt.setServer(brokerIp, MQTT_PORT);
    Serial.printf("[MQTT] Conectando a %s.local (%s):%d como %s... ", MQTT_MDNS_HOST,
                  brokerIp.toString().c_str(), MQTT_PORT, clientId);
#else
    Serial.printf("[MQTT] Conectando a %s:%d como %s... ", MQTT_HOST, MQTT_PORT, clientId);
#endif
    bool ok = mqtt.connect(
        clientId,
        MQTT_USERNAME, MQTT_PASSWORD,
        topicStatus, 1, true, "offline",   // LWT retenido
        true);                              // clean session
    if (ok) {
        Serial.println("ok");
        mqtt.publish(topicStatus, "online", true);
    } else {
        // -2: TCP/TLS (CA, nombre del certificado o puerto); 4/5: usuario o ACL.
        Serial.printf("error rc=%d\n", mqtt.state());
    }
}

// ============================================================================
// Sensores
// ============================================================================
// Suma de verificación Winsen (MH-Z19C y ZE07-CO): (~(b1+...+b7)) + 1.
static uint8_t winsenChecksum(const uint8_t* p) {
    uint8_t s = 0;
    for (int i = 1; i < 8; i++) s += p[i];
    return (uint8_t)(~s + 1);
}

// ---------- SHT31: temperatura y humedad ----------
// La biblioteca valida el CRC y devuelve NAN si falla; se reintenta begin()
// en el siguiente ciclo por si el sensor se desconectó.
static bool readSht(float& temp, float& hum) {
    if (!shtReady) shtReady = sht.begin(SHT31_I2C_ADDR);
    if (!shtReady) return false;
    temp = sht.readTemperature();
    hum = sht.readHumidity();
    if (!isfinite(temp) || !isfinite(hum)) {
        shtReady = false;
        return false;
    }
    return true;
}

// ---------- MH-Z19C: CO2 (pregunta y lee) ----------
// Nunca se le envía calibración (ni ABC ni cero). Durante el precalentado
// (~3 min desde que recibe corriente) devuelve un valor fijo que no es real,
// así que en ese tiempo se trata como "sin dato".
static float readCo2() {
    if (millis() < CO2_WARMUP_MS) return NAN;
    static const uint8_t CMD[9] = {0xFF, 0x01, 0x86, 0, 0, 0, 0, 0, 0x79};
    while (co2Serial.available()) co2Serial.read();
    co2Serial.write(CMD, sizeof(CMD));
    uint8_t r[9];
    if (co2Serial.readBytes(r, 9) != 9) return NAN;
    if (r[0] != 0xFF || r[1] != 0x86 || winsenChecksum(r) != r[8]) return NAN;
    return (float)((r[2] << 8) | r[3]);
}

// ---------- ZE07-CO: CO (escucha continua) ----------
// En su modo por defecto envía una trama por segundo: FF 04 03 01 H L 13 88 CS.
// Se escucha en cada vuelta del loop y se guarda la última trama válida.
static float coLast = NAN;
static unsigned long coLastAt = 0;

static void pollCo() {
    static uint8_t buf[9];
    static int idx = 0;
    while (coSerial.available()) {
        uint8_t b = coSerial.read();
        if (idx == 0 && b != 0xFF) continue;
        buf[idx++] = b;
        if (idx == 9) {
            idx = 0;
            if (buf[1] == 0x04 && winsenChecksum(buf) == buf[8]) {
                coLast = ((buf[4] << 8) | buf[5]) * 0.1f;
                coLastAt = millis();
            }
        }
    }
}

static float readCo() {
    if (!isfinite(coLast) || millis() - coLastAt > 3000UL) return NAN;  // sin trama reciente
    return coLast;
}

// ---------- SEN0469: NH3 (modo pasivo) ----------
// readGasConcentrationPPM() devuelve 0.0 si falla el checksum, lo que se
// confundiría con aire limpio; por eso antes se confirma que el sensor
// responde y se identifica como NH3.
static float readNh3() {
    if (!nh3Ready) {
        nh3Ready = nh3Sensor.begin() && nh3Sensor.changeAcquireMode(nh3Sensor.PASSIVITY);
        if (!nh3Ready) return NAN;
        delay(100);
    }
    if (nh3Sensor.queryGasType() != "NH3") {
        nh3Ready = false;
        return NAN;
    }
    return nh3Sensor.readGasConcentrationPPM();
}

static float readMilliVolts(int pin) {
    uint32_t sum = 0;
    for (int i = 0; i < 16; i++) {
        sum += analogReadMilliVolts(pin);
        delay(2);
    }
    return sum / 16.0f;
}

static float readO2Percent() {
    if (O2_AIR_MV <= 0.0f) return NAN;  // sin calibrar: null
    return readMilliVolts(O2_PIN) * 20.9f / O2_AIR_MV;
}

static float readWindMs() {
    float mv = readMilliVolts(WIND_PIN);
    if (mv < WIND_MIN_MV * 0.9f) return NAN;  // sensor desconectado
    float ms = (mv - WIND_MIN_MV) * WIND_MAX_MS / (WIND_MAX_MV - WIND_MIN_MV);
    return ms < 0.0f ? 0.0f : ms;
}

// ============================================================================
// Publicación
// ============================================================================
static void publishTelemetry() {
    float temp = NAN, hum = NAN;
    readSht(temp, hum);
    float co2 = readCo2();

    // Obligatorios: sin ellos el suscriptor rechaza la lectura, así que no se envía.
    if (!inRange(temp, R_TEMP) || !inRange(hum, R_HUM) || !inRange(co2, R_CO2)) {
        Serial.printf("[DATA] Lectura omitida: temp=%.1f hum=%.1f co2=%.0f%s\n", temp, hum, co2,
                      millis() < CO2_WARMUP_MS ? " (CO2 precalentando)" : "");
        return;
    }

    char hora[25];
    isoUtcNow(hora, sizeof(hora));

    char idLectura[64];
    snprintf(idLectura, sizeof(idLectura), "M%d-%lu-%lu",
             MODULE_NUMBER, (unsigned long)time(nullptr), (unsigned long)sequence++);

    JsonDocument doc;
    doc["id_lectura"] = idLectura;
    doc["hora"] = hora;
    doc["temp"] = roundf(temp * 10.0f) / 10.0f;
    doc["hum"] = roundf(hum * 10.0f) / 10.0f;
    doc["co2"] = roundf(co2);

    setOptional(doc, "co",  HAS_CO  ? readCo()  : NAN, R_CO, 1);
    setOptional(doc, "nh3", HAS_NH3 ? readNh3() : NAN, R_NH3, 2);
    setOptional(doc, "o2",  HAS_O2    ? readO2Percent() : NAN, R_O2, 1);
    setOptional(doc, "vel", HAS_WIND  ? readWindMs() : NAN, R_VEL, 2);

    char payload[320];
    size_t n = serializeJson(doc, payload, sizeof(payload));
    if (n == 0 || n >= sizeof(payload)) {
        Serial.println("[DATA] JSON demasiado grande");
        return;
    }

    bool ok = mqtt.publish(topicData, payload);
    Serial.printf("[DATA] %s %s\n", ok ? "enviado" : "ERROR", payload);
}

static void publishHeartbeat() {
    char ts[25];
    isoUtcNow(ts, sizeof(ts));

    JsonDocument doc;
    doc["timestamp"] = ts;
    doc["uptime_seconds"] = millis() / 1000UL;
    // Señal Wi-Fi para la ficha de salud del módulo en el tablero.
    int rssi = WiFi.RSSI();
    if (rssi < 0 && rssi >= -127) doc["rssi_dbm"] = rssi;

    char payload[96];
    serializeJson(doc, payload, sizeof(payload));
    mqtt.publish(topicHeartbeat, payload);
}

// ============================================================================
// Arduino
// ============================================================================
void setup() {
    Serial.begin(115200);
    delay(200);

    snprintf(topicData, sizeof(topicData), "sensor/modulo%d/data", MODULE_NUMBER);
    snprintf(topicStatus, sizeof(topicStatus), "sensor/modulo%d/status", MODULE_NUMBER);
    snprintf(topicHeartbeat, sizeof(topicHeartbeat), "sensor/modulo%d/heartbeat", MODULE_NUMBER);
    snprintf(clientId, sizeof(clientId), "esp32-modulo%d-%06llX",
             MODULE_NUMBER, (unsigned long long)(ESP.getEfuseMac() & 0xFFFFFF));

    Serial.printf("=== Nodo modulo%d (contrato v1, MQTTS) ===\n", MODULE_NUMBER);

    analogReadResolution(12);
    analogSetAttenuation(ADC_11db);  // hasta ~3.1 V en la entrada del ADC

    Wire.begin(I2C_SDA, I2C_SCL);
    co2Serial.begin(9600, SERIAL_8N1, CO2_RX_PIN, CO2_TX_PIN);
    co2Serial.setTimeout(300);
    coSerial.setRxBufferSize(512);  // el Wi-Fi puede bloquear el loop ~30 s
    coSerial.begin(9600, SERIAL_8N1, CO_RX_PIN, CO_TX_PIN);

    shtReady = sht.begin(SHT31_I2C_ADDR);
    Serial.println(shtReady ? "[SHT31] listo" : "[SHT31] no responde; no se publicará telemetría");
    if (HAS_NH3) {
        nh3Ready = nh3Sensor.begin() && nh3Sensor.changeAcquireMode(nh3Sensor.PASSIVITY);
        Serial.println(nh3Ready ? "[SEN0469] listo (NH3)" : "[SEN0469] no responde; nh3 = null hasta que responda");
    }
    Serial.printf("[MH-Z19C] precalentando %lu s; hasta entonces no se publica telemetría\n",
                  CO2_WARMUP_MS / 1000UL);
    if (!HAS_O2 || O2_AIR_MV <= 0.0f)        Serial.println("[O2] sin sensor o sin calibrar: o2 = null");

    tlsClient.setCACert(MQTT_CA_CERT);  // valida la cadena y el nombre del broker
    mqtt.setServer(MQTT_HOST, MQTT_PORT);
    mqtt.setBufferSize(512);
    mqtt.setKeepAlive(30);

    ensureWifi();
    ensureClock();
}

void loop() {
    pollCo();  // el ZE07-CO manda una trama por segundo aunque no haya red
    ensureWifi();
    ensureClock();
    ensureMqtt();
    mqtt.loop();

    if (!mqtt.connected()) {
        delay(50);
        return;
    }

    unsigned long now = millis();
    if (now - lastHeartbeat >= HEARTBEAT_INTERVAL_MS || lastHeartbeat == 0) {
        publishHeartbeat();
        lastHeartbeat = now;
    }
    if (now - lastTelemetry >= TELEMETRY_INTERVAL_MS || lastTelemetry == 0) {
        publishTelemetry();
        lastTelemetry = now;
    }
    delay(50);
}
