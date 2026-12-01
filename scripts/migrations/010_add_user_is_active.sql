-- Administración de usuarios desde el tablero: una cuenta se desactiva en
-- lugar de borrarse, para que su historial de auditoría siga teniendo autor.
BEGIN;

ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;

COMMIT;
