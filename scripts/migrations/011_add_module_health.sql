-- Salud de cada módulo, a partir de los mensajes MQTT status (LWT) y
-- heartbeat que el suscriptor reenvía a la API. Solo el último valor: no es
-- un histórico.
BEGIN;

ALTER TABLE modulos ADD COLUMN IF NOT EXISTS estado VARCHAR(16);
ALTER TABLE modulos ADD COLUMN IF NOT EXISTS estado_desde TIMESTAMP;
ALTER TABLE modulos ADD COLUMN IF NOT EXISTS ultimo_latido TIMESTAMP;
ALTER TABLE modulos ADD COLUMN IF NOT EXISTS uptime_s INTEGER;
ALTER TABLE modulos ADD COLUMN IF NOT EXISTS rssi_dbm INTEGER;

COMMIT;
