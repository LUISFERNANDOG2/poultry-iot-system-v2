// Copia este archivo como config.h (ignorado por git) y llena los valores.
// Ningún valor real debe subirse al repositorio.
#pragma once

// ---------- Módulo ----------
// Número de módulo: publica en sensor/modulo<N>/{data,status,heartbeat}
// y la API lo guarda como M<N>.
#define MODULE_NUMBER 1

// ---------- Wi-Fi ----------
#define WIFI_SSID     "CHANGE_ME_SSID"
#define WIFI_PASSWORD "CHANGE_ME_WIFI_PASSWORD"

// ---------- MQTT sobre TLS ----------
// Nombre o IP con el que se emitió el certificado del broker
// (scripts/generate_mqtt_tls_certs.sh con MQTT_TLS_DNS / MQTT_TLS_IPS).
#define MQTT_HOST     "10.42.0.1"   // IP del AP de Modulos_IoT/localap (NetworkManager "shared")
#define MQTT_PORT     8883
// Opcional: localizar el broker por mDNS (<nombre>.local) en vez de por IP,
// útil cuando la red cambia (hotspot del celular, escuela). El certificado se
// valida entonces contra MQTT_TLS_NAME, que debe estar en el SAN del broker
// ("mqtt" lo incluye siempre scripts/generate_mqtt_tls_certs.sh).
// #define MQTT_MDNS_HOST "workstation"
// #define MQTT_TLS_NAME  "mqtt"
// Usuario del archivo passwd de Mosquitto con permiso de escritura en sensor/+/...
#define MQTT_USERNAME "CHANGE_ME_MQTT_USER"
#define MQTT_PASSWORD "CHANGE_ME_MQTT_PASSWORD"

// Contenido de mosquitto/certs/broker/ca.crt (la CA, no la llave).
static const char MQTT_CA_CERT[] = R"PEM(
-----BEGIN CERTIFICATE-----
PASTE_THE_CA_CERTIFICATE_HERE
-----END CERTIFICATE-----
)PEM";

// ---------- Hora ----------
// La API rechaza lecturas con más de 24 h de antigüedad o 5 min en el futuro,
// y el certificado TLS se valida contra la fecha. Si la red de la granja no
// tiene Internet, apunta NTP_SERVER_1 al servidor local (p. ej. chrony).
#define NTP_SERVER_1 "pool.ntp.org"
#define NTP_SERVER_2 "time.nist.gov"

// ---------- Intervalos ----------
#define TELEMETRY_INTERVAL_MS 10000UL
#define HEARTBEAT_INTERVAL_MS 30000UL

// ---------- Pines ----------
// No usar los GPIO 0, 2, 5, 12 ni 15 (pines de arranque del ESP32).
#define I2C_SDA        21   // bus compartido: SHT31 + SEN0469
#define I2C_SCL        22
#define SHT31_I2C_ADDR 0x44
#define NH3_I2C_ADDR   0x74 // SEN0469 con el selector en I2C
#define CO2_RX_PIN     16   // MH-Z19C TX -> GPIO16 (UART2)
#define CO2_TX_PIN     17   // MH-Z19C RX <- GPIO17; HD sin conectar
#define CO_RX_PIN      25   // ZE07-CO T -> GPIO25 (UART1)
#define CO_TX_PIN      26   // ZE07-CO R <- GPIO26
#define O2_PIN         34   // Grove O2 (ME2-O2), opcional
#define WIND_PIN       35   // Anemómetro analógico, opcional

// Sensores opcionales presentes en este nodo (0 = se envía null).
#define HAS_CO     1   // ZE07-CO
#define HAS_NH3    1   // SEN0469
#define HAS_O2     0
#define HAS_WIND   0

// MH-Z19C: precalentado tras recibir corriente. Mientras dura, el sensor da
// un valor fijo, y como co2 es obligatorio no se publica telemetría.
#define CO2_WARMUP_MS 180000UL

// Grove O2: tensión de salida en aire limpio (20.9 % vol.), en mV.
#define O2_AIR_MV           0.0f      // TODO calibrar

// Anemómetro tipo Adafruit 1733: 0.4 V = 0 m/s, 2.0 V = 32.4 m/s.
#define WIND_MIN_MV         400.0f
#define WIND_MAX_MV         2000.0f
#define WIND_MAX_MS         32.4f
