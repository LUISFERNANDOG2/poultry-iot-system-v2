-- Página "Mi cuenta": datos de contacto, foto de perfil y fechas de
-- seguridad visibles para el propio usuario.
--   avatar             imagen ya procesada por la API (recortada, 256 px,
--                      sin metadatos EXIF); nunca el archivo original.
--   password_changed_at y last_login_at se muestran en "Seguridad".
BEGIN;

ALTER TABLE users ADD COLUMN IF NOT EXISTS email VARCHAR(254);
ALTER TABLE users ADD COLUMN IF NOT EXISTS phone VARCHAR(32);
ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar BYTEA;
ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_mime VARCHAR(32);
ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_updated_at TIMESTAMP;
ALTER TABLE users ADD COLUMN IF NOT EXISTS password_changed_at TIMESTAMP;
ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMP;

COMMIT;
