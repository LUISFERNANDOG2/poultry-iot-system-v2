from werkzeug.exceptions import HTTPException
import click
from flask import Flask, request, jsonify, Response
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
from functools import wraps
import hashlib
from io import BytesIO
import math
import os
import re
import jwt
import hmac
import secrets
from datetime import datetime, timedelta, timezone
import requests
import logging
import sys
import time

from api_avicola.mfa_security import (
    MFAConfigurationError,
    MFASecretError,
    MFAService,
)

TELEGRAM_TOKEN   = os.getenv('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')

def send_telegram_alert(message: str) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            params={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"},
            timeout=5
        )
    except Exception as exc:
        logger.warning(
            "event=telegram_alert_failed error_type=%s",
            type(exc).__name__,
        )


from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

load_dotenv()


class UTCLogFormatter(logging.Formatter):
    """Formatear logs de aplicación en UTC para correlacionarlos con Docker."""
    converter = time.gmtime


def configure_component_logger(name):
    log = logging.getLogger(name)

    if not log.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            UTCLogFormatter(
                "%(asctime)sZ %(levelname)s %(name)s %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
        )
        log.addHandler(handler)

    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    log.setLevel(getattr(logging, level_name, logging.INFO))
    log.propagate = False
    return log


logger = configure_component_logger("avicola.api")
logger.info(
    "event=logging_initialized component=api level=%s",
    logging.getLevelName(logger.level),
)


def safe_log_value(value, fallback="-", limit=100):
    """Reducir valores externos a una forma segura para logs key=value."""
    if value is None:
        return fallback

    normalized = " ".join(str(value).split()).replace("=", "_")
    return normalized[:limit] or fallback


def request_source_ip():
    """Registrar la IP observada por Flask sin alterar la configuración del proxy."""
    return safe_log_value(request.remote_addr, limit=64)


def internal_error_response(message="Error interno del servidor."):
    """Registrar la excepción activa sin exponer detalles en la respuesta HTTP."""
    logger.exception(
        "event=request_processing_failed endpoint=%s method=%s source_ip=%s",
        safe_log_value(request.endpoint, limit=80),
        safe_log_value(request.method, limit=16),
        request_source_ip(),
    )
    return jsonify({"error": message}), 500


def utc_iso(value):
    """Fecha guardada en UTC sin zona -> ISO 8601 con 'Z'.

    Sin la 'Z' el navegador interpreta la hora como local y en Querétaro la
    muestra 6 horas adelantada.
    """
    if value is None:
        return None
    if isinstance(value, str):  # SQLite devuelve MAX(fecha) como texto
        value = datetime.fromisoformat(value)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat(timespec="milliseconds") + "Z"


def parse_client_datetime(value):
    """ISO 8601 del cliente -> datetime UTC sin zona, como se guarda en la base.

    Una fecha sin zona se toma como UTC; el tablero envía siempre la hora con 'Z'.
    """
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace(" ", "T"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


app = Flask(__name__)
# Variables con umbral configurable. La velocidad del aire todavía no tiene
# umbral (ver "Design decisions" en CLAUDE.md).
ALLOWED_UMBRAL_VARIABLES = {
    'temperatura', 'humedad', 'co', 'co2', 'amoniaco', 'oxigeno',
}
# Variables cuyo riesgo está en el valor BAJO (deficiencia de O2 por debajo
# de 19.5 % vol.). Sus umbrales van en orden descendente (medio > alto > grave)
# y alertan cuando la lectura cae a o por debajo de ellos; el resto alerta al
# subir (medio < alto < grave).
UMBRAL_LOWER_IS_WORSE = {'oxigeno'}

DEFAULT_UMBRALES = [
    {'variable': 'temperatura', 'valor_medio': 25.0, 'valor_alto': 30.0, 'valor_grave': 35.0},
    {'variable': 'humedad', 'valor_medio': 60.0, 'valor_alto': 75.0, 'valor_grave': 85.0},
    {'variable': 'amoniaco', 'valor_medio': 10.0, 'valor_alto': 20.0, 'valor_grave': 25.0},
    {'variable': 'co2', 'valor_medio': 2500.0, 'valor_alto': 3000.0, 'valor_grave': 4000.0},
    {'variable': 'co', 'valor_medio': 10.0, 'valor_alto': 20.0, 'valor_grave': 30.0},
    {'variable': 'oxigeno', 'valor_medio': 19.5, 'valor_alto': 19.0, 'valor_grave': 18.0},
]


def umbral_direction(variable):
    """'baja' si el riesgo está en el valor bajo, 'sube' en otro caso."""
    return 'baja' if variable in UMBRAL_LOWER_IS_WORSE else 'sube'


def umbral_reached(variable, valor, limite):
    """True si `valor` alcanzó el límite en la dirección de riesgo de la variable."""
    if variable in UMBRAL_LOWER_IS_WORSE:
        return valor <= limite
    return valor >= limite
ALLOWED_ALERT_STATES = {'active', 'acknowledged', 'resolved'}


# Nginx es el unico proxy de confianza delante de la API. Con x_for=1 se toma
# solo el ultimo valor de X-Forwarded-For, que es el que escribe Nginx.
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

environment = os.getenv("FLASK_ENV", "production").lower()

# Prefijos de los valores de ejemplo de .env.example: un despliegue que los
# copie tal cual no arranca aunque tengan 32 caracteres o más.
PLACEHOLDER_SECRET_PREFIXES = ("generar", "change_me", "changeme", "replace_me")


def is_placeholder_secret(value):
    return value.strip().lower().startswith(PLACEHOLDER_SECRET_PREFIXES)


def require_secret(name):
    value = os.getenv(name)
    if not value or len(value) < 32:
        raise RuntimeError(f"{name} no definida o demasiado corta. Debe tener al menos 32 caracteres.")
    if is_placeholder_secret(value):
        raise RuntimeError(f"{name} conserva el valor de ejemplo de .env.example. Genera uno nuevo.")
    return value


secret_key = require_secret("SECRET_KEY")
ingest_api_key = require_secret("INGEST_API_KEY")

# Huellas SHA-256 de secretos que estuvieron publicados en el historial del
# repositorio. Un despliegue que todavía los use no arranca: obliga a rotarlos.
# LEAKED_SECRET_SHA256 (separadas por coma) agrega huellas de llaves retiradas.
KNOWN_LEAKED_SECRET_SHA256 = {
    # INGEST_API_KEY publicada en .env.example (junio de 2026)
    "54d6c557aa9769e898c60aa31265bf6da277298cf27196378763d795ae3240c3",
} | {
    digest.strip().lower()
    for digest in os.getenv("LEAKED_SECRET_SHA256", "").split(",")
    if digest.strip()
}


def is_known_leaked_secret(value):
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return digest in KNOWN_LEAKED_SECRET_SHA256


if is_known_leaked_secret(ingest_api_key):
    raise RuntimeError(
        "INGEST_API_KEY coincide con una llave publicada en el historial del "
        "repositorio. Genera una nueva y actualízala en la API y el suscriptor."
    )

security_events_api_key = require_secret("SECURITY_EVENTS_API_KEY")
dashboard_proxy_key = require_secret("DASHBOARD_PROXY_KEY")
jwt_secret_key = require_secret("JWT_SECRET_KEY")

jwt_access_token_expires_minutes = int(os.getenv("JWT_ACCESS_TOKEN_EXPIRES_MINUTES", "60"))


def read_positive_security_int(name, default, minimum=1, maximum=1440):
    """Leer enteros de configuración con límites seguros."""
    raw_value = os.getenv(name, str(default))

    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        logger.warning(
            "event=security_config_invalid setting=%s fallback=%s",
            name,
            default,
        )
        return default

    if not minimum <= value <= maximum:
        logger.warning(
            "event=security_config_out_of_range setting=%s fallback=%s",
            name,
            default,
        )
        return default

    return value


login_max_failures = read_positive_security_int(
    "LOGIN_MAX_FAILURES",
    5,
    minimum=1,
    maximum=20,
)
login_failure_window_minutes = read_positive_security_int(
    "LOGIN_FAILURE_WINDOW_MINUTES",
    15,
)
login_lockout_minutes = read_positive_security_int(
    "LOGIN_LOCKOUT_MINUTES",
    15,
)
mfa_challenge_expires_minutes = read_positive_security_int(
    "MFA_CHALLENGE_EXPIRES_MINUTES",
    5,
    minimum=1,
    maximum=15,
)

login_failure_window = timedelta(minutes=login_failure_window_minutes)
login_lockout_duration = timedelta(minutes=login_lockout_minutes)
mfa_challenge_duration = timedelta(minutes=mfa_challenge_expires_minutes)

try:
    mfa_service = MFAService(
        encryption_key=os.getenv("MFA_ENCRYPTION_KEY"),
        issuer_name=os.getenv("MFA_ISSUER", "Poultry IoT System"),
        valid_window=1,
    )
except MFAConfigurationError as exc:
    raise RuntimeError("Configuración MFA inválida.") from exc

app.config.update(
    SECRET_KEY=secret_key,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(environment == "production"),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)

cors_origins_raw = os.getenv("CORS_ORIGINS", "http://localhost:5001")
cors_origins = [origin.strip() for origin in cors_origins_raw.split(",") if origin.strip()]

CORS(
    app,
    resources={
        r"/api/*": {"origins": cors_origins},
        r"/lecturas": {"origins": cors_origins},
    },
    supports_credentials=True
)

# Security: Rate Limiting
# We set a generous global limit but strict limits on sensitive endpoints (login/register)
TELEMETRY_INGEST_RATE_LIMIT = "600 per minute"
LIVE_DATA_RATE_LIMIT = "120 per minute"
HISTORICAL_DATA_RATE_LIMIT = "30 per minute"
ALERT_QUERY_RATE_LIMIT = "60 per minute"
PARVADA_QUERY_RATE_LIMIT = "60 per minute"
SECURITY_EVENTS_INGEST_RATE_LIMIT = os.getenv(
    "SECURITY_EVENTS_INGEST_RATE_LIMIT",
    "30 per minute",
)
SECURITY_EVENTS_RETENTION_DAYS = int(os.getenv("SECURITY_EVENTS_RETENTION_DAYS", "90"))

def rate_limit_client_key():
    """Contar por cliente real: IP delegada por el dashboard o vista via Nginx."""
    if validate_dashboard_proxy_key():
        delegated_ip = request.headers.get("X-Dashboard-Source-IP", "").strip()
        if delegated_ip:
            return delegated_ip[:64]
    return get_remote_address()


limiter = Limiter(
    rate_limit_client_key,
    app=app,
    default_limits=["10000 per day", "2000 per hour"],
    storage_uri="memory://"
)

@app.after_request
def add_security_headers(response):
    """Add security headers to every response"""
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-XSS-Protection'] = '1; mode=block'

    if request.path in ("/api/login", "/api/mfa/verify"):
        response.headers["Cache-Control"] = "no-store"

    return response

# DB PostgreSQL configuration
app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)


@app.get('/api/health')
@limiter.exempt
def health_check():
    """Comprobar que la API puede ejecutar una consulta mínima en PostgreSQL."""
    try:
        db.session.execute(text("SELECT 1"))
        return jsonify({'status': 'ok'}), 200
    except Exception as exc:
        db.session.rollback()
        logger.error(
            "event=health_check_failed component=api dependency=database "
            "error_type=%s",
            type(exc).__name__,
        )
        return jsonify({'status': 'unavailable'}), 503

PASSWORD_HASH_METHOD = "scrypt"
MIN_PASSWORD_LENGTH = 12
# Validación de forma, no de existencia: basta para detectar errores de
# captura sin rechazar direcciones válidas poco comunes.
EMAIL_PATTERN = re.compile(r"[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}")
PHONE_PATTERN = re.compile(r"[0-9+()\-\s]{7,32}")
PASSWORD_HASH_SALT_LENGTH = 16
CURRENT_PASSWORD_HASH_PREFIX = "scrypt:"
SUPPORTED_PASSWORD_HASH_PREFIXES = ("scrypt:", "pbkdf2:")
CANONICAL_ROLES = ("admin", "operador", "visor")
DEFAULT_USER_ROLE = "visor"
MFA_REQUIRED_ROLES = {"admin"}
MFA_CHALLENGE_PURPOSES = {"enroll", "verify"}
MFA_CHALLENGE_TOKEN_TYPE = "mfa_challenge"
ACCESS_TOKEN_TYPE = "access"
ROLE_ALIASES = {
    "admin": "admin",
    "administrator": "admin",
    "administrador": "admin",
    "operador": "operador",
    "operator": "operador",
    "visor": "visor",
    "viewer": "visor",
    "user": "visor",
    "usuario": "visor",
}


def generate_secure_password_hash(password):
    """Generar hashes nuevos con un metodo fuerte y explicito."""
    return generate_password_hash(
        password,
        method=PASSWORD_HASH_METHOD,
        salt_length=PASSWORD_HASH_SALT_LENGTH,
    )


def password_hash_scheme(password_hash):
    """Identificar el esquema sin exponer el hash completo."""
    if not isinstance(password_hash, str) or not password_hash:
        return "missing"

    return password_hash.split("$", 1)[0]


def is_supported_password_hash(password_hash):
    """Aceptar solo formatos de Werkzeug, nunca texto plano."""
    if not isinstance(password_hash, str):
        return False

    if password_hash != password_hash.strip() or any(
        char.isspace()
        for char in password_hash
    ):
        return False

    if not password_hash.startswith(SUPPORTED_PASSWORD_HASH_PREFIXES):
        return False

    return password_hash.count("$") >= 2


def verify_password_hash(password_hash, password):
    """Verificar solo hashes reconocidos para evitar aceptar texto plano."""
    if not is_supported_password_hash(password_hash):
        return False

    try:
        return check_password_hash(password_hash, password)
    except (TypeError, ValueError):
        return False


def canonicalize_role(role, default=DEFAULT_USER_ROLE):
    """Normalizar roles legados al modelo admin/operador/visor."""
    raw_role = (role or "").strip().casefold()

    if not raw_role:
        return default

    return ROLE_ALIASES.get(raw_role, default)


class Lectura(db.Model):
    __tablename__ = 'lecturas'
    id_lectura = db.Column(db.String, primary_key=True)
    modulo = db.Column(db.String, index=True)
    hora   = db.Column(db.DateTime, index=True)
    temperatura = db.Column(db.Float)
    humedad = db.Column(db.Float)
    co = db.Column(db.Float)
    co2 = db.Column(db.Float)
    amoniaco = db.Column(db.Float)
    oxigeno = db.Column(db.Float)
    velocidad_aire = db.Column(db.Float)

class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(512), nullable=False)
    full_name = db.Column(db.String(120))
    role = db.Column(
        db.String(20),
        nullable=False,
        default=DEFAULT_USER_ROLE,
    )
    initials = db.Column(db.String(10))
    profile_image_url = db.Column(db.String(500))
    email = db.Column(db.String(254))
    phone = db.Column(db.String(32))
    # Foto ya procesada (ver process_avatar_image); diferida para no cargar
    # los bytes en cada consulta de usuario.
    avatar = db.deferred(db.Column(db.LargeBinary))
    avatar_mime = db.Column(db.String(32))
    avatar_updated_at = db.Column(db.DateTime)
    password_changed_at = db.Column(db.DateTime)
    last_login_at = db.Column(db.DateTime)
    # Una cuenta desactivada no inicia sesión ni usa tokens ya emitidos.
    is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    mfa_enabled = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
    )
    mfa_secret_encrypted = db.Column(db.String(512))
    mfa_enrolled_at = db.Column(db.DateTime)
    mfa_last_verified_at = db.Column(db.DateTime)
    session_epoch = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    
    def set_password(self, password):
        """Hash the password and store it."""
        self.password_hash = generate_secure_password_hash(password)
    
    def check_password(self, password):
        """Check if the provided password matches a supported hash."""
        return verify_password_hash(self.password_hash, password)

    def has_supported_password_hash(self):
        return is_supported_password_hash(self.password_hash)

    def password_hash_needs_migration(self):
        return (
            self.has_supported_password_hash()
            and not self.password_hash.startswith(CURRENT_PASSWORD_HASH_PREFIX)
        )

    def password_hash_scheme(self):
        return password_hash_scheme(self.password_hash)

    def set_mfa_secret(self, secret):
        self.mfa_secret_encrypted = mfa_service.encrypt_secret(secret)

    def get_mfa_secret(self):
        return mfa_service.decrypt_secret(self.mfa_secret_encrypted)

    def has_complete_mfa_enrollment(self):
        return bool(
            self.mfa_enabled
            and self.mfa_secret_encrypted
            and self.mfa_enrolled_at
        )


class LoginLockout(db.Model):
    """Estado persistente de fallos y bloqueos temporales por usuario."""

    __tablename__ = "login_lockouts"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), nullable=False, unique=True)
    failed_attempts = db.Column(db.Integer, nullable=False, default=0)
    window_started_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
    )
    last_failed_at = db.Column(db.DateTime)
    locked_until = db.Column(db.DateTime, index=True)
    last_source_ip = db.Column(db.String(64))
    created_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
    )
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
    )

def serialize_user(user):
    """Return safe user data for API responses."""
    return {
        "id": user.id,
        "username": user.username,
        "full_name": user.full_name,
        "role": normalize_role(user.role),
        "initials": user.initials,
        "profile_image_url": user.profile_image_url,
        "email": user.email,
        "phone": user.phone,
        "mfa_enabled": bool(user.mfa_enabled),
        "mfa_enrolled": user.has_complete_mfa_enrollment(),
        "mfa_last_verified_at": utc_iso(user.mfa_last_verified_at),
        "password_changed_at": utc_iso(user.password_changed_at),
        "last_login_at": utc_iso(user.last_login_at),
        "is_active": user.is_active is not False,
    }


def generate_jwt_token(user, mfa_verified=False):
    """Generate signed JWT access token for authenticated API users."""
    now = datetime.utcnow()
    expires_at = now + timedelta(minutes=jwt_access_token_expires_minutes)

    payload = {
        "sub": str(user.id),
        "username": user.username,
        "role": normalize_role(user.role),
        "type": ACCESS_TOKEN_TYPE,
        "mfa_verified": bool(mfa_verified),
        # Época de sesión: cambiar la contraseña la incrementa y revoca los
        # tokens emitidos antes (igual que las cookies del dashboard).
        "sep": int(user.session_epoch or 0),
        "iat": now,
        "exp": expires_at,
    }

    return jwt.encode(payload, jwt_secret_key, algorithm="HS256")


def decode_jwt_token(token):
    """Decode and validate JWT access token."""
    return jwt.decode(
        token,
        jwt_secret_key,
        algorithms=["HS256"],
        options={
            "require": [
                "sub",
                "type",
                "mfa_verified",
                "iat",
                "exp",
            ]
        },
    )


def get_bearer_token():
    """Extract Bearer token from Authorization header."""
    auth_header = request.headers.get("Authorization", "")

    if not auth_header.startswith("Bearer "):
        return None

    return auth_header.split(" ", 1)[1].strip()

def validate_dashboard_proxy_key():
    """Validar la llave interna usada por el dashboard dentro de Docker."""
    provided_key = request.headers.get("X-Dashboard-Proxy-Key", "")

    if not dashboard_proxy_key or not provided_key:
        return False

    return hmac.compare_digest(provided_key, dashboard_proxy_key)


def get_dashboard_proxy_user():
    """Obtener el usuario real delegado por el dashboard autenticado."""
    if not validate_dashboard_proxy_key():
        return None

    raw_user_id = request.headers.get("X-Dashboard-User-Id", "").strip()

    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError):
        return None

    if user_id <= 0:
        return None

    user = db.session.get(User, user_id)
    if user is not None and user.is_active is False:
        return None
    return user


def request_audit_source_ip():
    """Obtener IP del cliente delegada por dashboard solo si la llave es válida."""
    if validate_dashboard_proxy_key():
        forwarded_ip = request.headers.get("X-Dashboard-Source-IP", "").strip()

        if forwarded_ip:
            return safe_log_value(forwarded_ip, limit=64)

    return request_source_ip()


def get_current_user_from_token():
    """Retornar usuario autenticado por JWT o por proxy interno del dashboard."""
    dashboard_user = get_dashboard_proxy_user()

    if dashboard_user:
        return dashboard_user, None

    token = get_bearer_token()

    if not token:
        return None, (jsonify({
            "error": "Token requerido.",
            "details": ["Usa el header Authorization: Bearer <token>."]
        }), 401)

    try:
        payload = decode_jwt_token(token)
        user = User.query.get(int(payload["sub"]))

        if not user:
            return None, (jsonify({
                "error": "Usuario no encontrado."
            }), 401)

        if payload.get("type") != ACCESS_TOKEN_TYPE:
            return None, (jsonify({
                "error": "Token de acceso inválido."
            }), 401)

        if user.is_active is False:
            return None, (jsonify({
                "error": "Cuenta desactivada."
            }), 401)

        if int(payload.get("sep", 0)) != int(user.session_epoch or 0):
            return None, (jsonify({
                "error": "Sesión revocada. Inicia sesión de nuevo."
            }), 401)

        if user_requires_mfa(user):
            if not user.has_complete_mfa_enrollment():
                return None, (jsonify({
                    "error": "Configuración MFA requerida."
                }), 401)

            if payload.get("mfa_verified") is not True:
                return None, (jsonify({
                    "error": "Verificación MFA requerida."
                }), 401)

        return user, None

    except jwt.ExpiredSignatureError:
        return None, (jsonify({
            "error": "Token expirado."
        }), 401)

    except jwt.InvalidTokenError:
        return None, (jsonify({
            "error": "Token inválido."
        }), 401)


def normalize_role(role):
    """Normalize role names for RBAC checks."""
    return canonicalize_role(role)


def auth_required(roles=None):
    """Require valid JWT and optionally one of the allowed roles."""
    allowed_roles = [normalize_role(role) for role in roles] if roles else None

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            current_user, error_response = get_current_user_from_token()

            if error_response:
                return error_response

            if allowed_roles and normalize_role(current_user.role) not in allowed_roles:
                return jsonify({
                    "error": "Permisos insuficientes.",
                    "details": ["El usuario autenticado no tiene rol autorizado para esta acción."]
                }), 403

            request.current_user = current_user
            return fn(*args, **kwargs)

        return wrapper

    return decorator
        
class Umbral(db.Model):
    __tablename__ = 'umbrales'
    id = db.Column(db.Integer, primary_key=True)
    variable = db.Column(db.String(50), unique=True, nullable=False)
    valor_medio = db.Column(db.Float, nullable=False)
    valor_alto = db.Column(db.Float, nullable=False)
    valor_grave = db.Column(db.Float, nullable=False)

class Alerta(db.Model):
    __tablename__ = 'alertas'
    id = db.Column(db.Integer, primary_key=True)
    tipo = db.Column(db.String(50), nullable=False)  # temperature, humidity, co, co2, amoniaco
    prioridad = db.Column(db.String(20), nullable=False)  # critical, warning, info
    mensaje = db.Column(db.Text, nullable=False)
    modulo = db.Column(db.String(50), nullable=False)
    valor_actual = db.Column(db.Float)
    umbral = db.Column(db.Float)
    estado = db.Column(db.String(20), default='active')  # active, acknowledged, resolved
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)
    timestamp_resuelto = db.Column(db.DateTime)
    sensor = db.Column(db.String(100))

class SecurityEvent(db.Model):
    """Evento de seguridad persistente y consultable."""

    __tablename__ = "security_events"

    id = db.Column(db.Integer, primary_key=True)
    event_type = db.Column(db.String(100), nullable=False, index=True)
    severity = db.Column(db.String(20), nullable=False, default="warning")
    source = db.Column(db.String(50), nullable=False, index=True)
    module = db.Column(db.String(50), index=True)
    source_ip = db.Column(db.String(64))
    actor_username = db.Column(db.String(80))
    details = db.Column(db.JSON, nullable=False, default=dict)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


SECURITY_EVENT_SEVERITIES = {"info", "warning", "error", "critical"}
SENSITIVE_EVENT_DETAIL_MARKERS = (
    "password",
    "token",
    "secret",
    "key",
    "authorization",
    "credential",
    "certificate",
    "payload",
)


def sanitize_security_event_details(details):
    """Conservar solo metadatos seguros y legibles para auditoría."""

    sanitized = {}

    for raw_key, raw_value in details.items():
        key = safe_log_value(raw_key, limit=64).lower()

        if any(marker in key for marker in SENSITIVE_EVENT_DETAIL_MARKERS):
            continue

        sanitized[key] = safe_log_value(raw_value, limit=160)

    return sanitized


def record_security_event(
    event_type,
    severity="warning",
    source="api",
    module=None,
    source_ip=None,
    actor_username=None,
    **details,
):
    """Guardar un evento sin alterar la respuesta principal del flujo."""

    normalized_severity = safe_log_value(severity, limit=20).lower()
    if normalized_severity not in SECURITY_EVENT_SEVERITIES:
        normalized_severity = "warning"

    try:
        security_event = SecurityEvent(
            event_type=safe_log_value(event_type, limit=100),
            severity=normalized_severity,
            source=safe_log_value(source, limit=50),
            module=safe_log_value(module, limit=50) if module else None,
            source_ip=safe_log_value(source_ip, limit=64) if source_ip else None,
            actor_username=(
                safe_log_value(actor_username, limit=80)
                if actor_username
                else None
            ),
            details=sanitize_security_event_details(details),
        )

        db.session.add(security_event)
        db.session.commit()

        logger.info(
            "event=security_event_persisted security_event_type=%s "
            "severity=%s source=%s security_event_id=%s",
            security_event.event_type,
            security_event.severity,
            security_event.source,
            security_event.id,
        )

        return security_event

    except Exception:
        db.session.rollback()
        logger.exception(
            "event=security_event_persist_failed security_event_type=%s source=%s",
            safe_log_value(event_type, limit=100),
            safe_log_value(source, limit=50),
        )
        return None


def validate_security_events_key():
    """Validar la llave técnica usada por servicios internos."""

    provided_key = request.headers.get("X-Security-Events-Key", "")

    if not security_events_api_key or not provided_key:
        return False

    return hmac.compare_digest(provided_key, security_events_api_key)


def serialize_security_event(security_event):
    """Convertir un evento persistido a una respuesta segura de API."""

    return {
        "id": security_event.id,
        "event_type": security_event.event_type,
        "severity": security_event.severity,
        "source": security_event.source,
        "module": security_event.module,
        "source_ip": security_event.source_ip,
        "actor_username": security_event.actor_username,
        "details": security_event.details or {},
        "created_at": utc_iso(security_event.created_at),
    }


def record_privileged_action(
    action,
    resource_type,
    resource_id=None,
    changed_fields=None,
    affected_count=None,
    **metadata,
):
    """Registrar una acción administrativa exitosa sin guardar payloads."""
    actor = getattr(request, "current_user", None)

    if not actor:
        logger.error(
            "event=privileged_audit_missing_actor action=%s resource_type=%s",
            safe_log_value(action, limit=80),
            safe_log_value(resource_type, limit=50),
        )
        return None

    normalized_fields = []

    if changed_fields:
        normalized_fields = sorted({
            safe_log_value(field, limit=64)
            for field in changed_fields
            if field
        })

    details = {
        "action": safe_log_value(action, limit=80),
        "resource_type": safe_log_value(resource_type, limit=50),
        "resource_id": (
            safe_log_value(resource_id, limit=80)
            if resource_id is not None
            else "none"
        ),
        "actor_user_id": actor.id,
        "actor_role": safe_log_value(normalize_role(actor.role), limit=32),
        "outcome": "success",
        "http_method": request.method,
        "route": safe_log_value(request.path, limit=120),
    }

    if normalized_fields:
        details["changed_fields"] = ",".join(normalized_fields)

    if affected_count is not None:
        details["affected_count"] = affected_count

    details.update(metadata)

    security_event = record_security_event(
        event_type="privileged_action",
        severity="info",
        source="api",
        source_ip=request_audit_source_ip(),
        actor_username=actor.username,
        **details,
    )

    if security_event:
        logger.info(
            "event=privileged_action_audited action=%s resource_type=%s "
            "resource_id=%s actor_user_id=%s actor_role=%s",
            details["action"],
            details["resource_type"],
            details["resource_id"],
            actor.id,
            details["actor_role"],
        )

    return security_event


def migrate_user_password_hash_if_needed(user, password, source_ip):
    """Rehashear hashes soportados pero antiguos tras un login valido."""
    if not user.password_hash_needs_migration():
        return False

    old_scheme = safe_log_value(user.password_hash_scheme(), limit=64)
    user.set_password(password)
    db.session.commit()

    logger.info(
        "event=password_hash_migrated user_id=%s old_hash_scheme=%s "
        "new_hash_scheme=%s source_ip=%s",
        user.id,
        old_scheme,
        PASSWORD_HASH_METHOD,
        source_ip,
    )
    record_security_event(
        event_type="password_hash_migrated",
        severity="info",
        source="api",
        source_ip=source_ip,
        actor_username=user.username,
        old_hash_scheme=old_scheme,
        new_hash_scheme=PASSWORD_HASH_METHOD,
    )
    return True


def normalize_login_username(username):
    """Normalizar el identificador usado para contar fallos."""
    return (username or "").strip().casefold()


def get_active_login_lockout(username, now=None):
    """Obtener un bloqueo todavía vigente para el usuario indicado."""
    now = now or datetime.utcnow()

    lockout = LoginLockout.query.filter_by(username=username).first()

    if lockout and lockout.locked_until and lockout.locked_until > now:
        return lockout

    return None


def get_login_lockout_retry_after_seconds(lockout, now=None):
    """Calcular segundos restantes para el header Retry-After."""
    now = now or datetime.utcnow()

    if not lockout or not lockout.locked_until:
        return 1

    remaining_seconds = (lockout.locked_until - now).total_seconds()
    return max(1, int(remaining_seconds + 0.999))


def register_login_failure(username, source_ip, now=None):
    """Registrar un fallo y bloquear temporalmente si alcanza el límite."""
    now = now or datetime.utcnow()

    lockout = LoginLockout.query.filter_by(username=username).first()

    if lockout is None:
        lockout = LoginLockout(
            username=username,
            failed_attempts=0,
            window_started_at=now,
            last_source_ip=source_ip,
        )
        db.session.add(lockout)

    window_expired = (
        not lockout.window_started_at
        or now - lockout.window_started_at >= login_failure_window
    )
    previous_lock_expired = (
        lockout.locked_until is not None
        and lockout.locked_until <= now
    )

    if window_expired or previous_lock_expired:
        lockout.failed_attempts = 0
        lockout.window_started_at = now
        lockout.locked_until = None

    lockout.failed_attempts += 1
    lockout.last_failed_at = now
    lockout.last_source_ip = source_ip
    lockout.updated_at = now

    lockout_triggered = lockout.failed_attempts >= login_max_failures

    if lockout_triggered:
        lockout.locked_until = now + login_lockout_duration

    db.session.commit()

    return lockout, lockout_triggered


def clear_login_lockout(username, commit=True):
    """Eliminar el contador después de un inicio de sesión válido."""
    lockout = LoginLockout.query.filter_by(username=username).first()

    if not lockout:
        return False

    db.session.delete(lockout)

    if commit:
        db.session.commit()
        logger.info(
            "event=login_lockout_cleared username=%s",
            safe_log_value(username, limit=64),
        )

    return True


def build_login_lockout_response(retry_after_seconds):
    """Responder sin revelar detalles sensibles sobre la cuenta."""
    response = jsonify({
        "error": "Cuenta bloqueada temporalmente. Intenta de nuevo más tarde.",
        "retry_after_seconds": retry_after_seconds,
    })
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after_seconds)
    response.headers["Cache-Control"] = "no-store"
    return response


def user_requires_mfa(user):
    return normalize_role(user.role) in MFA_REQUIRED_ROLES


def mfa_challenge_state(user):
    """Vincular el reto al estado actual de contraseña y MFA del usuario."""
    state_parts = (
        str(user.id),
        user.password_hash or "",
        user.mfa_secret_encrypted or "",
        "1" if user.mfa_enabled else "0",
        user.mfa_enrolled_at.isoformat() if user.mfa_enrolled_at else "",
        (
            user.mfa_last_verified_at.isoformat()
            if user.mfa_last_verified_at
            else ""
        ),
    )
    state_value = "\x1f".join(state_parts).encode("utf-8")
    return hmac.new(
        jwt_secret_key.encode("utf-8"),
        state_value,
        hashlib.sha256,
    ).hexdigest()


def generate_mfa_challenge_token(user, purpose):
    if purpose not in MFA_CHALLENGE_PURPOSES:
        raise ValueError("Propósito de reto MFA inválido.")

    now = datetime.utcnow()
    payload = {
        "sub": str(user.id),
        "username": user.username,
        "type": MFA_CHALLENGE_TOKEN_TYPE,
        "purpose": purpose,
        "challenge_state": mfa_challenge_state(user),
        "jti": secrets.token_urlsafe(16),
        "iat": now,
        "exp": now + mfa_challenge_duration,
    }
    return jwt.encode(payload, jwt_secret_key, algorithm="HS256")


def decode_mfa_challenge_token(token):
    payload = jwt.decode(
        token,
        jwt_secret_key,
        algorithms=["HS256"],
        options={
            "require": [
                "sub",
                "type",
                "purpose",
                "challenge_state",
                "jti",
                "iat",
                "exp",
            ]
        },
    )

    if payload.get("type") != MFA_CHALLENGE_TOKEN_TYPE:
        raise jwt.InvalidTokenError("Tipo de token inválido.")

    if payload.get("purpose") not in MFA_CHALLENGE_PURPOSES:
        raise jwt.InvalidTokenError("Propósito de token inválido.")

    return payload


def ensure_admin_mfa_secret(user, source_ip):
    user = db.session.execute(
        select(User)
        .where(User.id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()

    if user.mfa_secret_encrypted:
        return user.get_mfa_secret()

    secret = mfa_service.generate_secret()
    user.set_mfa_secret(secret)
    db.session.commit()

    logger.info(
        "event=mfa_enrollment_started user_id=%s username=%s source_ip=%s",
        user.id,
        safe_log_value(user.username, limit=64),
        source_ip,
    )
    record_security_event(
        event_type="mfa_enrollment_started",
        severity="info",
        source="api",
        source_ip=source_ip,
        actor_username=user.username,
        user_id=user.id,
        role=normalize_role(user.role),
    )
    return secret


def build_mfa_challenge_response(
    user,
    setup_required,
    source_ip,
    error=None,
    status_code=202,
):
    purpose = "enroll" if setup_required else "verify"
    payload = {
        "msg": (
            "MFA enrollment required"
            if setup_required
            else "MFA verification required"
        ),
        "mfa_required": True,
        "mfa_setup_required": setup_required,
        "challenge_expires_in": mfa_challenge_expires_minutes * 60,
        "user": serialize_user(user),
    }

    if error:
        payload["error"] = error

    if setup_required:
        secret = ensure_admin_mfa_secret(user, source_ip)
        payload["provisioning_uri"] = mfa_service.provisioning_uri(
            secret,
            user.username,
        )
        payload["manual_entry_key"] = secret

    payload["challenge_token"] = generate_mfa_challenge_token(user, purpose)

    response = jsonify(payload)
    response.status_code = status_code
    response.headers["Cache-Control"] = "no-store"
    return response


def build_authenticated_login_response(user, source_ip, mfa_verified=False):
    # Último acceso visible en "Mi cuenta". El acceso con MFA ya deja su
    # propio evento (mfa_login_succeeded); el acceso sin MFA se guarda aquí
    # para que el usuario vea sus accesos recientes.
    user.last_login_at = datetime.utcnow()
    db.session.commit()
    if not mfa_verified:
        record_security_event(
            event_type="login_succeeded",
            severity="info",
            source="api",
            source_ip=source_ip,
            actor_username=user.username,
            user_id=user.id,
            role=normalize_role(user.role),
        )

    access_token = generate_jwt_token(
        user,
        mfa_verified=mfa_verified,
    )
    logger.info(
        "event=login_succeeded user_id=%s username=%s role=%s mfa=%s "
        "source_ip=%s",
        user.id,
        safe_log_value(user.username, limit=64),
        safe_log_value(normalize_role(user.role), limit=32),
        str(bool(mfa_verified)).lower(),
        source_ip,
    )

    response = jsonify({
        "msg": "Login successful",
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": jwt_access_token_expires_minutes * 60,
        "mfa_verified": bool(mfa_verified),
        "user": serialize_user(user),
    })
    response.headers["Cache-Control"] = "no-store"
    return response, 200


class Granja(db.Model):
    __tablename__ = 'granjas'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), unique=True, nullable=False)
    ubicacion = db.Column(db.String(200))
    naves = db.relationship('Nave', backref='granja', lazy=True)

class Nave(db.Model):
    __tablename__ = 'naves'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    fecha_inicio_parvada = db.Column(db.Date, nullable=True)
    granja_id = db.Column(db.Integer, db.ForeignKey('granjas.id'), nullable=False)
    modulos = db.relationship('Modulo', backref='nave', lazy=True)

class Modulo(db.Model):
    __tablename__ = 'modulos'
    id = db.Column(db.Integer, primary_key=True)
    codigo = db.Column(db.String(20), unique=True, nullable=False)
    nombre = db.Column(db.String(100))
    nave_id = db.Column(db.Integer, db.ForeignKey('naves.id'), nullable=True)
    # Salud (migración 011): último status LWT y último heartbeat recibidos.
    estado = db.Column(db.String(16))          # 'online' / 'offline'
    estado_desde = db.Column(db.DateTime)
    ultimo_latido = db.Column(db.DateTime)
    uptime_s = db.Column(db.Integer)
    rssi_dbm = db.Column(db.Integer)

# Create tables and indexes if they don't exist
with app.app_context():
    db.create_all()
    with db.engine.connect() as conn:
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_lecturas_modulo ON lecturas(modulo)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_lecturas_hora ON lecturas(hora)"
        ))
        conn.commit()

from datetime import date as date_type

def calcular_semana_parvada(fecha_inicio):
    if fecha_inicio is None:
        return None
    today = date_type.today()
    days = (today - fecha_inicio).days
    if days < 0:
        return None
    return {'semana': (days // 7) + 1, 'dia_semana': (days % 7) + 1, 'dias_totales': days}

# Function to check and create alerts
def check_and_create_alerts():
    """Check latest readings and create alerts if thresholds are exceeded"""
    umbrales = {u.variable: u for u in Umbral.query.all()}
    
    # Get latest reading for each module
    latest_readings = {}
    for lectura in Lectura.query.order_by(Lectura.hora.desc()).limit(100).all():
        if lectura.modulo not in latest_readings:
            latest_readings[lectura.modulo] = lectura
    
    for modulo, lectura in latest_readings.items():
        # Nombres legibles para mensajes
        nombres_variable = {
            'temperatura': 'Temperatura',
            'humedad': 'Humedad',
            'co': 'CO',
            'co2': 'CO₂',
            'amoniaco': 'Amoniaco',
            'oxigeno': 'Oxígeno',
            'velocidad_aire': 'Velocidad del aire',
        }

        # Check each parameter
        checks = [
            ('temperatura', lectura.temperatura, '°C'),
            ('humedad', lectura.humedad, '%'),
            ('co', lectura.co, 'ppm'),
            ('co2', lectura.co2, 'ppm'),
            ('amoniaco', lectura.amoniaco, 'ppm'),
            ('oxigeno', lectura.oxigeno, '% vol.'),
            ('velocidad_aire', lectura.velocidad_aire, 'm/s'),
        ]
        
        for variable, valor, unidad in checks:
            if valor is None:
                continue
                
            umbral = umbrales.get(variable)
            if not umbral:
                continue
            
            # Check for recent alerts (Throttling / Debounce)
            # Avoid creating a new alert if one was created recently for the same module/variable
            last_alert = Alerta.query.filter_by(
                tipo=variable,
                modulo=modulo
            ).order_by(Alerta.timestamp.desc()).first()
            
            if last_alert:
                # Calculate time difference
                time_diff = datetime.utcnow() - last_alert.timestamp
                # If less than 60 seconds has passed, skip creating a new alert
                if time_diff.total_seconds() < 60:
                    logger.debug(
                    "event=alert_skipped_recent variable=%s module=%s elapsed_seconds=%s",
                    safe_log_value(variable, limit=64),
                    safe_log_value(modulo, limit=32),
                    int(time_diff.total_seconds()),
                    )
                    continue

            # Determine priority and create alert
            nombre_legible = nombres_variable.get(variable, variable.title())

            verbo = 'bajó del' if variable in UMBRAL_LOWER_IS_WORSE else 'superó el'
            if umbral_reached(variable, valor, umbral.valor_grave):
                prioridad = 'critical'
                mensaje = (
                    f"{nombre_legible} en {modulo} {verbo} umbral CRÍTICO: "
                    f"{valor:.2f} {unidad} (umbral {umbral.valor_grave:.2f} {unidad})"
                )
            elif umbral_reached(variable, valor, umbral.valor_alto):
                prioridad = 'warning'
                mensaje = (
                    f"{nombre_legible} en {modulo} {verbo} umbral ALTO: "
                    f"{valor:.2f} {unidad} (umbral {umbral.valor_alto:.2f} {unidad})"
                )
            else:
                continue
            
            nueva_alerta = Alerta(
                tipo=variable,
                prioridad=prioridad,
                mensaje=mensaje,
                modulo=modulo,
                valor_actual=valor,
                umbral=umbral.valor_alto if prioridad == 'warning' else umbral.valor_grave,
                sensor=f"{variable.title()} Sensor #{modulo}"
            )
            db.session.add(nueva_alerta)

            if prioridad == 'critical':
                ts = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
                send_telegram_alert(
                    f"🚨 <b>ALERTA CRÍTICA — {modulo}</b>\n"
                    f"<b>{nombre_legible}:</b> {valor:.2f} {unidad}\n"
                    f"<b>Umbral crítico:</b> {umbral.valor_grave:.2f} {unidad}\n"
                    f"🕐 {ts}"
                )

    db.session.commit()

# MQTT endpoint
SENSOR_LIMITS = {
    "temperatura": (-40.0, 125.0),
    "humedad": (0.0, 100.0),
    "co": (0.0, 500.0),
    "co2": (400.0, 5000.0),
    "amoniaco": (0.0, 100.0),
    "oxigeno": (0.0, 25.0),
    "velocidad_aire": (0.0, 30.0),
}

# Variables que no todos los nodos miden. Si faltan o vienen en null se
# guardan como NULL; si vienen, se validan igual que las obligatorias.
OPTIONAL_SENSOR_FIELDS = {"co", "amoniaco", "oxigeno", "velocidad_aire"}

TELEMETRY_MAX_FUTURE_SKEW = timedelta(minutes=5)
TELEMETRY_MAX_AGE = timedelta(
    hours=read_positive_security_int(
        "TELEMETRY_MAX_AGE_HOURS", 24, minimum=1, maximum=720,
    )
)

REQUIRED_LECTURA_FIELDS = [
    "id_lectura",
    "modulo",
    "hora",
    "temperatura",
    "humedad",
    "co2",
]


def _parse_sensor_float(value, field_name, errors):
    """Convertir valores de sensores a float y rechazar tipos inválidos."""
    if isinstance(value, bool):
        errors.append(f"'{field_name}' debe ser numérico, no booleano.")
        return None

    try:
        number = float(value)
    except (TypeError, ValueError):
        errors.append(f"'{field_name}' debe ser un valor numérico.")
        return None

    if not math.isfinite(number):
        errors.append(f"'{field_name}' debe ser un número finito.")
        return None

    return number


def _parse_iso_datetime(value, errors):
    """Validar fecha/hora en formato ISO 8601."""
    if not isinstance(value, str) or not value.strip():
        errors.append("'hora' debe ser una fecha/hora en formato ISO 8601.")
        return None

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        errors.append("'hora' debe tener formato ISO 8601 válido.")
        return None


def validate_lectura_payload(data):
    """Validar y normalizar payload de lectura de sensores."""
    errors = []

    if not isinstance(data, dict):
        return None, ["El cuerpo de la solicitud debe ser un objeto JSON."]

    missing_fields = [field for field in REQUIRED_LECTURA_FIELDS if field not in data]
    if missing_fields:
        errors.append(f"Campos requeridos faltantes: {', '.join(missing_fields)}.")

    id_lectura = data.get("id_lectura")
    if not isinstance(id_lectura, str) or not id_lectura.strip():
        errors.append("'id_lectura' debe ser texto no vacío.")
    elif len(id_lectura.strip()) > 100:
        errors.append("'id_lectura' no debe exceder 100 caracteres.")

    modulo = data.get("modulo")
    if not isinstance(modulo, str) or not modulo.strip():
        errors.append("'modulo' debe ser texto no vacío.")
    elif not re.match(r"^[A-Za-z0-9_-]{1,50}$", modulo.strip()):
        errors.append("'modulo' solo puede contener letras, números, guion y guion bajo; máximo 50 caracteres.")

    hora = _parse_iso_datetime(data.get("hora"), errors)

    if hora is not None:
        # Normalizar a UTC sin zona y exigir una ventana de frescura.
        if hora.tzinfo is not None:
            hora = hora.astimezone(timezone.utc).replace(tzinfo=None)

        now = datetime.utcnow()
        if hora > now + TELEMETRY_MAX_FUTURE_SKEW:
            errors.append("'hora' está en el futuro respecto al servidor.")
        elif hora < now - TELEMETRY_MAX_AGE:
            errors.append("'hora' es más antigua que la ventana permitida.")

    normalized = {
        "id_lectura": id_lectura.strip() if isinstance(id_lectura, str) else id_lectura,
        "modulo": modulo.strip() if isinstance(modulo, str) else modulo,
        "hora": hora,
    }

    for field_name, (min_value, max_value) in SENSOR_LIMITS.items():
        if field_name in OPTIONAL_SENSOR_FIELDS and data.get(field_name) is None:
            normalized[field_name] = None
            continue

        numeric_value = _parse_sensor_float(data.get(field_name), field_name, errors)

        if numeric_value is not None:
            if numeric_value < min_value or numeric_value > max_value:
                errors.append(
                    f"'{field_name}' fuera de rango permitido ({min_value} a {max_value})."
                )

        normalized[field_name] = numeric_value

    if errors:
        return None, errors

    return normalized, []

def validate_ingest_key():
    """Validate X-Ingest-Key header for sensor ingestion."""
    expected_key = os.getenv("INGEST_API_KEY")
    provided_key = request.headers.get("X-Ingest-Key", "")

    if not expected_key or not provided_key:
        return False

    return hmac.compare_digest(provided_key, expected_key)

@app.route('/lecturas', methods=['POST'])
@limiter.limit(TELEMETRY_INGEST_RATE_LIMIT)
def insert_lectura():
    """Endpoint MQTT insertions with input validation."""
    try:
        if not validate_ingest_key():
            logger.warning(
                "event=telemetry_ingest_unauthorized source_ip=%s",
                request_source_ip(),
            )
            record_security_event(
                event_type="telemetry_ingest_unauthorized",
                severity="warning",
                source="api",
                source_ip=request_source_ip(),
                reason="invalid_or_missing_ingest_key",
            )
            return jsonify({
                "error": "No autorizado.",
                "details": ["Se requiere una llave de ingestión válida."]
            }), 401
        data = request.get_json(silent=True)

        if data is None:
            logger.warning(
                "event=telemetry_rejected reason=json_missing source_ip=%s",
                request_source_ip(),
            )
            record_security_event(
                event_type="telemetry_rejected",
                severity="warning",
                source="api",
                source_ip=request_source_ip(),
                reason="json_missing",
            )
            return jsonify({
                "error": "JSON inválido o ausente.",
                "details": ["La solicitud debe incluir un cuerpo JSON válido."]
            }), 400

        validated_data, validation_errors = validate_lectura_payload(data)

        if validation_errors:
            raw_module = data.get("modulo") if isinstance(data, dict) else None
            logger.warning(
                "event=telemetry_rejected reason=validation_failed module=%s "
                "error_count=%s source_ip=%s",
                safe_log_value(raw_module, limit=32),
                len(validation_errors),
                request_source_ip(),
            )
            record_security_event(
                event_type="telemetry_rejected",
                severity="warning",
                source="api",
                module=raw_module,
                source_ip=request_source_ip(),
                reason="validation_failed",
                error_count=len(validation_errors),
            )
            return jsonify({
                "error": "Validación fallida.",
                "details": validation_errors
            }), 422

        logger.info(
            "event=telemetry_validated module=%s reading_id=%s source_ip=%s",
            safe_log_value(validated_data["modulo"], limit=32),
            safe_log_value(validated_data["id_lectura"]),
            request_source_ip(),
        )

        nueva_lectura = Lectura(
            id_lectura=validated_data['id_lectura'],
            modulo=validated_data['modulo'],
            hora=validated_data['hora'],
            temperatura=validated_data['temperatura'],
            humedad=validated_data['humedad'],
            co=validated_data['co'],
            co2=validated_data['co2'],
            amoniaco=validated_data['amoniaco'],
            oxigeno=validated_data["oxigeno"],
            velocidad_aire=validated_data["velocidad_aire"],
        )

        db.session.add(nueva_lectura)
        db.session.commit()

        try:
            check_and_create_alerts()
        except Exception:
            logger.exception(
                "event=alert_creation_failed module=%s reading_id=%s",
                safe_log_value(validated_data["modulo"], limit=32),
                safe_log_value(validated_data["id_lectura"]),
            )

        logger.info(
            "event=telemetry_inserted module=%s reading_id=%s",
            safe_log_value(validated_data["modulo"], limit=32),
            safe_log_value(validated_data["id_lectura"]),
        )

        return jsonify({
            "msg": "Record inserted successfully MQTT - DB",
            "id_lectura": validated_data["id_lectura"]
        }), 201

    except IntegrityError:
        db.session.rollback()
        logger.warning(
            "event=telemetry_insert_rejected reason=duplicate source_ip=%s",
            request_source_ip(),
        )
        return jsonify({
            "error": "Registro duplicado.",
            "details": ["Ya existe una lectura con el mismo id_lectura."]
        }), 409

    except Exception:
        db.session.rollback()
        logger.exception(
            "event=telemetry_insert_failed source_ip=%s",
            request_source_ip(),
        )
        return jsonify({
            "error": "Error interno al insertar lectura."
        }), 500


# ENDPINT to get the last record  
@app.route('/lecturas', methods=['GET'])
@limiter.limit(LIVE_DATA_RATE_LIMIT)
@auth_required()
def get_lecturas():
    """Endpoint para obtener lecturas (formato array)"""
    try:
        # Get module parameter, default to M1
        modulo = request.args.get('modulo', 'M1')
        lectura = db.session.query(Lectura).where(Lectura.modulo == modulo).order_by(Lectura.hora.desc()).first()
        if not lectura:
            return jsonify([])

        lista = [{
            'id_lectura': lectura.id_lectura,
            'modulo': lectura.modulo,
            'timestamp': utc_iso(lectura.hora),
            'temperatura': lectura.temperatura,
            'humedad': lectura.humedad,
            'co': lectura.co,
            'co2': lectura.co2,
            'amoniaco': lectura.amoniaco,
            'oxigeno': lectura.oxigeno,
            'velocidad_aire': lectura.velocidad_aire,
            'tvoc': 0,  # TVOC no está en la BD, valor por defecto
            'sync_time': utc_iso(datetime.utcnow())
        }]
        return jsonify(lista)
    except Exception as e:
        logger.exception(
        "event=latest_record_query_failed module=%s source_ip=%s",
        safe_log_value(locals().get("modulo"), limit=32),
        request_source_ip(),
        )
        return internal_error_response()

# Live data endpoint for dashboard
@app.route('/api/live-data', methods=['GET'])
@limiter.limit(LIVE_DATA_RATE_LIMIT)
@auth_required()
def get_live_data():
    """Endpoint para obtener datos en tiempo real (formato objeto)"""
    try:
        modulo = request.args.get('modulo')
        if not modulo:
            return jsonify({}), 200
        lectura = db.session.query(Lectura).where(Lectura.modulo == modulo).order_by(Lectura.hora.desc()).first()
        if not lectura:
            return jsonify({})

        data = {
            'id_lectura': lectura.id_lectura,
            'modulo': lectura.modulo,
            'timestamp': utc_iso(lectura.hora),
            'temperatura': lectura.temperatura,
            'humedad': lectura.humedad,
            'co': lectura.co,
            'co2': lectura.co2,
            'amoniaco': lectura.amoniaco,
            'oxigeno': lectura.oxigeno,
            'velocidad_aire': lectura.velocidad_aire,
            'tvoc': 0,  # TVOC no está en la BD, valor por defecto
            'sync_time': utc_iso(datetime.utcnow())
        }
        return jsonify(data)
    except Exception as e:
        logger.exception(
        "event=live_data_query_failed module=%s source_ip=%s",
        safe_log_value(locals().get("modulo"), limit=32),
        request_source_ip(),
        )
        return internal_error_response()



@app.route('/api/historical')
@limiter.limit(HISTORICAL_DATA_RATE_LIMIT)
@auth_required()
def historical_data():
    try:
        from datetime import datetime, timedelta
        
        range_param = request.args.get('range', '24h')
        from_date = request.args.get('from')
        to_date = request.args.get('to')
        house_param = request.args.get('modulo')
        
        # Calcular el tiempo límite según el rango
        now = datetime.utcnow()  # las lecturas se guardan en UTC
        if range_param == '1m':
            limit_time = now - timedelta(minutes=1)
        elif range_param == '10m':
            limit_time = now - timedelta(minutes=10)
        elif range_param == '30m':
            limit_time = now - timedelta(minutes=30)
        elif range_param == '1h':
            limit_time = now - timedelta(hours=1)
        elif range_param == '2h':
            limit_time = now - timedelta(hours=2)
        elif range_param == '12h':
            limit_time = now - timedelta(hours=12)
        elif range_param == '24h':
            limit_time = now - timedelta(hours=24)
        elif range_param == '3d':
            limit_time = now - timedelta(days=3)
        elif range_param == '7d':
            limit_time = now - timedelta(days=7)
        elif range_param == '30d':
            limit_time = now - timedelta(days=30)
        elif range_param == '90d':
            limit_time = now - timedelta(days=90)
        elif range_param == 'custom' and from_date and to_date:
            # El tablero envía el rango en UTC con 'Z'
            limit_time = parse_client_datetime(from_date)
            to_time = parse_client_datetime(to_date)
            query = Lectura.query.filter(
                Lectura.hora >= limit_time,
                Lectura.hora <= to_time
            )
        else:
            # Por defecto últimas 24 horas
            limit_time = now - timedelta(hours=24)
            query = Lectura.query.filter(Lectura.hora >= limit_time)

        # Si no es custom, inicializar query con el filtro de tiempo
        if range_param != 'custom':
            query = Lectura.query.filter(Lectura.hora >= limit_time)
            
        # Aplicar filtro de casa si existe
        if house_param and house_param != 'all':
            query = query.filter(Lectura.modulo == house_param)
            
        # Downsample en SQL: nunca se cargan a memoria mas de ~MAX_POINTS filas.
        MAX_POINTS = 1500
        total = query.count()
        if total > MAX_POINTS:
            step = math.ceil(total / MAX_POINTS)
            numbered = query.with_entities(
                Lectura.id_lectura.label("id_lectura"),
                db.func.row_number().over(order_by=Lectura.hora).label("rn"),
            ).subquery()
            sampled_ids = db.session.query(numbered.c.id_lectura).filter(
                numbered.c.rn % step == 0
            )
            lecturas = Lectura.query.filter(
                Lectura.id_lectura.in_(sampled_ids)
            ).order_by(Lectura.hora).all()
        else:
            lecturas = query.order_by(Lectura.hora).all()

        logger.debug(
        "event=historical_query_completed range=%s module=%s record_count=%s",
        safe_log_value(range_param, limit=32),
        safe_log_value(house_param, limit=32),
        len(lecturas),
        )
        
        if not lecturas:
            logger.debug(
            "event=historical_query_empty range=%s module=%s",
            safe_log_value(range_param, limit=32),
            safe_log_value(house_param, limit=32),
            )
            return jsonify({
                "timestamps": [],
                "house": [],
                "temperature": [],
                "humidity": [],
                "ammonia": [],
                "co": [],
                "co2": [],
                "oxygen": [],
                "air_velocity": [],
            })
        
        data = {
            "timestamps": [utc_iso(l.hora) for l in lecturas],
            "house": [l.modulo for l in lecturas],
            "temperature": [l.temperatura for l in lecturas],
            "humidity": [l.humedad for l in lecturas],
            "ammonia": [l.amoniaco for l in lecturas],
            "co": [l.co for l in lecturas],
            "co2": [l.co2 for l in lecturas],
            "oxygen": [l.oxigeno for l in lecturas],
            "air_velocity": [l.velocidad_aire for l in lecturas],
        }
        return jsonify(data)
    except Exception as e:
        logger.exception(
        "event=historical_query_failed range=%s module=%s source_ip=%s",
        safe_log_value(locals().get("range_param"), limit=32),
        safe_log_value(locals().get("house_param"), limit=32),
        request_source_ip(),
        )
        return internal_error_response()

# User Management Endpoints
@app.route('/api/register', methods=['POST'])
@limiter.limit("5 per hour")  # Restrict registration to prevent spam
@auth_required(roles=["admin"])
def register_user():
    try:
        data = request.get_json(silent=True)

        if not isinstance(data, dict):
            return jsonify({'error': 'JSON inválido o ausente.'}), 400

        username = str(data.get('username', '')).strip()
        password = data.get('password')

        if not username or not isinstance(password, str) or not password:
            return jsonify({
                'error': 'username y password son requeridos.'
            }), 400

        if len(password) < MIN_PASSWORD_LENGTH or password.casefold() == username.casefold():
            return jsonify({
                'error': f'La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres y ser distinta del usuario.'
            }), 400

        if User.query.filter_by(username=username).first():
            return jsonify({'error': 'Username already exists'}), 400

        requested_role = canonicalize_role(data.get('role'))
        
        user = User(
            username=username,
            full_name=data.get('full_name', ''),
            role=requested_role,
            initials=data.get('initials', ''),
            profile_image_url=data.get('profile_image_url', '')
        )
        user.set_password(password)
        db.session.add(user)
        db.session.commit()

        record_privileged_action(
            action='user_created',
            resource_type='user',
            resource_id=user.id,
            changed_fields=['username', 'full_name', 'role', 'initials'],
            assigned_role=requested_role,
        )

        return jsonify({'msg': 'User registered successfully'}), 201
    except IntegrityError:
        db.session.rollback()
        logger.warning(
            "event=user_registration_rejected reason=integrity_error source_ip=%s",
            request_audit_source_ip(),
        )
        return jsonify({'error': 'No fue posible registrar el usuario.'}), 409
    except Exception:
        db.session.rollback()
        return internal_error_response()

@app.route('/api/login', methods=['POST'])
@limiter.limit("10 per minute")  # Protección complementaria por IP
def login_user():
    try:
        data = request.get_json(silent=True)

        if not isinstance(data, dict):
            return jsonify({
                "error": "JSON inválido o ausente."
            }), 400

        username = data.get("username", "").strip()
        password = data.get("password", "")

        if not username or not password:
            return jsonify({
                "error": "Usuario y contraseña son requeridos."
            }), 400

        if len(username) > 80:
            return jsonify({
                "error": "Usuario inválido."
            }), 400

        lockout_username = normalize_login_username(username)
        source_ip = request_audit_source_ip()
        now = datetime.utcnow()

        active_lockout = get_active_login_lockout(lockout_username, now)

        if active_lockout:
            retry_after_seconds = get_login_lockout_retry_after_seconds(
                active_lockout,
                now,
            )

            logger.warning(
                "event=login_blocked username=%s source_ip=%s retry_after_seconds=%s",
                safe_log_value(username, limit=64),
                source_ip,
                retry_after_seconds,
            )
            record_security_event(
                event_type="login_blocked",
                severity="warning",
                source="api",
                source_ip=source_ip,
                actor_username=username,
                reason="lockout_active",
                retry_after_seconds=retry_after_seconds,
            )
            return build_login_lockout_response(retry_after_seconds)

        user = User.query.filter_by(username=username).first()

        if user and not user.has_supported_password_hash():
            logger.error(
                "event=password_hash_unsupported user_id=%s "
                "hash_scheme=%s source_ip=%s",
                user.id,
                safe_log_value(user.password_hash_scheme(), limit=64),
                source_ip,
            )
            record_security_event(
                event_type="password_hash_unsupported",
                severity="error",
                source="api",
                source_ip=source_ip,
                actor_username=username,
                reason="unsupported_hash_scheme",
                hash_scheme=user.password_hash_scheme(),
            )

        if user and user.check_password(password):
            migrate_user_password_hash_if_needed(user, password, source_ip)

            if user.is_active is False:
                record_security_event(
                    event_type="login_blocked",
                    severity="warning",
                    source="api",
                    source_ip=source_ip,
                    actor_username=user.username,
                    user_id=user.id,
                    reason="account_disabled",
                )
                return jsonify({
                    "error": "Cuenta desactivada. Contacta a un administrador."
                }), 403

            if user_requires_mfa(user):
                setup_required = not bool(user.mfa_enabled)

                if not setup_required and not user.has_complete_mfa_enrollment():
                    logger.error(
                        "event=mfa_state_invalid user_id=%s username=%s "
                        "source_ip=%s",
                        user.id,
                        safe_log_value(user.username, limit=64),
                        source_ip,
                    )
                    record_security_event(
                        event_type="mfa_state_invalid",
                        severity="error",
                        source="api",
                        source_ip=source_ip,
                        actor_username=user.username,
                        user_id=user.id,
                        role=normalize_role(user.role),
                    )
                    return jsonify({
                        "error": "Configuración MFA inválida."
                    }), 500

                logger.info(
                    "event=mfa_challenge_issued user_id=%s username=%s "
                    "purpose=%s source_ip=%s",
                    user.id,
                    safe_log_value(user.username, limit=64),
                    "enroll" if setup_required else "verify",
                    source_ip,
                )
                return build_mfa_challenge_response(
                    user,
                    setup_required=setup_required,
                    source_ip=source_ip,
                )

            clear_login_lockout(lockout_username)
            return build_authenticated_login_response(
                user,
                source_ip=source_ip,
                mfa_verified=False,
            )

        lockout, lockout_triggered = register_login_failure(
            lockout_username,
            source_ip,
            now,
        )

        logger.warning(
            "event=login_failed username=%s source_ip=%s failed_attempts=%s",
            safe_log_value(username, limit=64),
            source_ip,
            lockout.failed_attempts,
        )
        record_security_event(
            event_type="login_failed",
            severity="warning",
            source="api",
            source_ip=source_ip,
            actor_username=username,
            reason="invalid_credentials",
            failed_attempts=lockout.failed_attempts,
        )

        if lockout_triggered:
            retry_after_seconds = get_login_lockout_retry_after_seconds(
                lockout,
                now,
            )

            logger.warning(
                "event=login_lockout_triggered username=%s source_ip=%s "
                "failed_attempts=%s retry_after_seconds=%s",
                safe_log_value(username, limit=64),
                source_ip,
                lockout.failed_attempts,
                retry_after_seconds,
            )
            record_security_event(
                event_type="login_lockout_triggered",
                severity="warning",
                source="api",
                source_ip=source_ip,
                actor_username=username,
                reason="max_failed_attempts_reached",
                failed_attempts=lockout.failed_attempts,
                retry_after_seconds=retry_after_seconds,
            )
            return build_login_lockout_response(retry_after_seconds)

        return jsonify({"error": "Invalid credentials"}), 401

    except Exception:
        logger.exception(
            "event=login_processing_failed source_ip=%s",
            request_source_ip(),
        )
        return jsonify({"error": "Error interno durante login."}), 500


@app.route('/api/mfa/verify', methods=['POST'])
@limiter.limit("10 per minute")
def verify_mfa_challenge():
    source_ip = request_audit_source_ip()

    try:
        data = request.get_json(silent=True)

        if not isinstance(data, dict):
            return jsonify({"error": "JSON inválido o ausente."}), 400

        challenge_token = data.get("challenge_token", "").strip()
        code = data.get("code", "").strip()

        if not challenge_token or not code:
            return jsonify({
                "error": "Reto MFA y código son requeridos."
            }), 400

        if len(challenge_token) > 4096 or len(code) > 12:
            return jsonify({"error": "Solicitud MFA inválida."}), 400

        try:
            challenge = decode_mfa_challenge_token(challenge_token)
        except jwt.ExpiredSignatureError:
            return jsonify({
                "error": "El reto MFA expiró. Inicia sesión nuevamente."
            }), 401
        except (jwt.InvalidTokenError, ValueError, TypeError):
            return jsonify({
                "error": "Reto MFA inválido. Inicia sesión nuevamente."
            }), 401

        try:
            user_id = int(challenge["sub"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Reto MFA inválido."}), 401

        user = db.session.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if not user or not user_requires_mfa(user) or user.is_active is False:
            return jsonify({"error": "Reto MFA inválido."}), 401

        provided_state = str(challenge.get("challenge_state", ""))
        if not hmac.compare_digest(
            provided_state,
            mfa_challenge_state(user),
        ):
            return jsonify({
                "error": "El estado MFA cambió. Inicia sesión nuevamente."
            }), 401

        purpose = challenge["purpose"]
        setup_required = purpose == "enroll"

        if setup_required == bool(user.mfa_enabled):
            return jsonify({
                "error": "El estado MFA cambió. Inicia sesión nuevamente."
            }), 401

        lockout_username = normalize_login_username(user.username)
        now = datetime.utcnow()
        active_lockout = get_active_login_lockout(lockout_username, now)

        if active_lockout:
            return build_login_lockout_response(
                get_login_lockout_retry_after_seconds(active_lockout, now)
            )

        try:
            secret = user.get_mfa_secret()
        except MFASecretError:
            logger.exception(
                "event=mfa_secret_unavailable user_id=%s username=%s "
                "source_ip=%s",
                user.id,
                safe_log_value(user.username, limit=64),
                source_ip,
            )
            record_security_event(
                event_type="mfa_secret_unavailable",
                severity="error",
                source="api",
                source_ip=source_ip,
                actor_username=user.username,
                user_id=user.id,
            )
            return jsonify({
                "error": "No fue posible validar MFA."
            }), 500

        matched_step = mfa_service.verify_code(
            secret,
            code,
            now=now,
            last_verified_at=user.mfa_last_verified_at,
        )

        if matched_step is None:
            lockout, lockout_triggered = register_login_failure(
                lockout_username,
                source_ip,
                now,
            )
            logger.warning(
                "event=mfa_verification_failed user_id=%s username=%s "
                "purpose=%s failed_attempts=%s source_ip=%s",
                user.id,
                safe_log_value(user.username, limit=64),
                purpose,
                lockout.failed_attempts,
                source_ip,
            )
            record_security_event(
                event_type="mfa_verification_failed",
                severity="warning",
                source="api",
                source_ip=source_ip,
                actor_username=user.username,
                purpose=purpose,
                failed_attempts=lockout.failed_attempts,
            )

            if lockout_triggered:
                retry_after_seconds = get_login_lockout_retry_after_seconds(
                    lockout,
                    now,
                )
                record_security_event(
                    event_type="mfa_lockout_triggered",
                    severity="warning",
                    source="api",
                    source_ip=source_ip,
                    actor_username=user.username,
                    failed_attempts=lockout.failed_attempts,
                    retry_after_seconds=retry_after_seconds,
                )
                return build_login_lockout_response(retry_after_seconds)

            return build_mfa_challenge_response(
                user,
                setup_required=setup_required,
                source_ip=source_ip,
                error="Código MFA inválido o ya utilizado.",
                status_code=401,
            )

        if setup_required:
            user.mfa_enabled = True
            user.mfa_enrolled_at = now
            event_type = "mfa_enrollment_completed"
        else:
            event_type = "mfa_login_succeeded"

        user.mfa_last_verified_at = matched_step
        lockout_cleared = clear_login_lockout(
            lockout_username,
            commit=False,
        )
        db.session.commit()

        if lockout_cleared:
            logger.info(
                "event=login_lockout_cleared username=%s",
                safe_log_value(lockout_username, limit=64),
            )

        record_security_event(
            event_type=event_type,
            severity="info",
            source="api",
            source_ip=source_ip,
            actor_username=user.username,
            user_id=user.id,
            role=normalize_role(user.role),
        )

        return build_authenticated_login_response(
            user,
            source_ip=source_ip,
            mfa_verified=True,
        )

    except Exception:
        db.session.rollback()
        logger.exception(
            "event=mfa_processing_failed source_ip=%s",
            source_ip,
        )
        return jsonify({"error": "Error interno durante MFA."}), 500


@app.route('/api/auth/verify', methods=['GET'])
def verify_auth_token():
    token = get_bearer_token()

    if not token:
        return jsonify({
            "error": "Token requerido.",
            "details": ["Usa el header Authorization: Bearer <token>."]
        }), 401

    try:
        payload = decode_jwt_token(token)
        user = User.query.get(int(payload["sub"]))

        if not user:
            return jsonify({"error": "Usuario no encontrado."}), 401

        if payload.get("type") != ACCESS_TOKEN_TYPE:
            return jsonify({"error": "Token de acceso inválido."}), 401

        if user_requires_mfa(user):
            if not user.has_complete_mfa_enrollment():
                return jsonify({"error": "Configuración MFA requerida."}), 401

            if payload.get("mfa_verified") is not True:
                return jsonify({"error": "Verificación MFA requerida."}), 401

        return jsonify({
            "valid": True,
            "user": serialize_user(user)
        }), 200

    except jwt.ExpiredSignatureError:
        return jsonify({"error": "Token expirado."}), 401

    except jwt.InvalidTokenError:
        return jsonify({"error": "Token inválido."}), 401

@app.route('/api/user/<int:user_id>', methods=['GET', 'PUT'])
@auth_required()
def user_detail(user_id):
    try:
        actor = request.current_user
        actor_role = normalize_role(actor.role)
        is_self_update = actor.id == user_id

        # Un usuario solo ve su propio perfil; el admin ve cualquiera.
        if not is_self_update and actor_role != 'admin':
            return jsonify({'error': 'Permisos insuficientes.'}), 403

        user = User.query.get(user_id)

        if not user:
            return jsonify({'error': 'User not found'}), 404

        if request.method == 'GET':
            return jsonify(serialize_user(user))

        if not is_self_update and actor_role != 'admin':
            return jsonify({
                'error': 'Permisos insuficientes.',
                'details': [
                    'Solo un administrador puede modificar otros usuarios.'
                ]
            }), 403

        data = request.get_json(silent=True) or {}

        if not isinstance(data, dict):
            return jsonify({
                'error': 'Datos de usuario inválidos'
            }), 400

        # profile_image_url ya no se edita a mano: lo fija la subida de foto
        # (PUT /api/user/<id>/avatar), así nunca apunta a un sitio externo.
        allowed_fields = {
            'full_name',
            'initials',
            'email',
            'phone',
            'role',
        }

        invalid_fields = set(data) - allowed_fields
        if invalid_fields:
            return jsonify({
                'error': 'Solicitud contiene campos no permitidos.'
            }), 400

        changed_fields = []

        for field, max_length in (
            ('full_name', 120),
            ('initials', 10),
            ('email', 254),
            ('phone', 32),
        ):
            if field not in data:
                continue

            value = data[field]

            if not isinstance(value, str):
                return jsonify({
                    'error': f'El campo {field} debe ser texto.'
                }), 400

            value = value.strip()

            if len(value) > max_length:
                return jsonify({
                    'error': f'El campo {field} excede la longitud permitida.'
                }), 400

            if field == 'email' and value and not EMAIL_PATTERN.fullmatch(value):
                return jsonify({'error': 'El correo no tiene un formato válido.'}), 400

            if field == 'phone' and value and not PHONE_PATTERN.fullmatch(value):
                return jsonify({'error': 'El teléfono solo puede tener números, espacios, +, - y paréntesis.'}), 400

            if field in ('email', 'phone') and not value:
                value = None

            if getattr(user, field) != value:
                setattr(user, field, value)
                changed_fields.append(field)

        if 'role' in data:
            if actor_role != 'admin':
                return jsonify({
                    'error': 'Permisos insuficientes.',
                    'details': [
                        'Solo un administrador puede cambiar roles.'
                    ]
                }), 403

            if is_self_update:
                return jsonify({
                    'error': 'No puedes cambiar tu propio rol desde el perfil.'
                }), 403

            requested_role = canonicalize_role(data['role'], default=None)

            if requested_role not in CANONICAL_ROLES:
                return jsonify({
                    'error': 'Rol inválido.'
                }), 400

            new_role = requested_role

            if user.role != new_role:
                user.role = new_role
                changed_fields.append('role')

        if not changed_fields:
            return jsonify({
                'msg': 'No changes detected'
            }), 200

        db.session.commit()

        record_privileged_action(
            action='user_updated',
            resource_type='user',
            resource_id=user.id,
            changed_fields=changed_fields,
            target_username=safe_log_value(
                user.username,
                limit=80,
            ),
        )

        return jsonify({
            'msg': 'User updated successfully'
        })

    except Exception:
        db.session.rollback()
        logger.exception(
            'event=user_update_failed user_id=%s source_ip=%s',
            user_id,
            request_audit_source_ip(),
        )
        return jsonify({
            'error': 'Error interno al actualizar usuario.'
        }), 500

# ---------------------------------------------------------------------------
# Mi cuenta: foto de perfil, contraseña y actividad reciente
# ---------------------------------------------------------------------------
AVATAR_MAX_UPLOAD_BYTES = 5 * 1024 * 1024
AVATAR_MAX_PIXELS = 40_000_000           # evita "bombas" de descompresión
AVATAR_SIZE_PX = 256
AVATAR_ALLOWED_FORMATS = {'JPEG', 'PNG', 'WEBP'}
ACCOUNT_ACTIVITY_EVENTS = (
    'login_succeeded', 'mfa_login_succeeded', 'mfa_enrollment_completed',
    'login_failed', 'login_blocked', 'login_lockout_triggered',
    'mfa_verification_failed', 'mfa_lockout_triggered',
    'password_changed', 'password_change_failed',
)


class AvatarImageError(ValueError):
    """La imagen subida no se puede usar como foto de perfil."""


def process_avatar_image(raw):
    """Valida y normaliza una foto: cuadrada, 256 px, JPEG, sin metadatos.

    Se decodifica con Pillow (no se confía en la extensión ni en el
    Content-Type), se corrige la orientación EXIF, se recorta al centro y se
    vuelve a codificar desde los píxeles: el archivo guardado no conserva
    EXIF (GPS, cámara) ni nada que no sea la imagen.
    """
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(BytesIO(raw)) as probe:
            if probe.format not in AVATAR_ALLOWED_FORMATS:
                raise AvatarImageError('Formato no permitido. Usa JPG, PNG o WebP.')
            width, height = probe.size
            if width * height > AVATAR_MAX_PIXELS:
                raise AvatarImageError('La imagen es demasiado grande.')
            if min(width, height) < 64:
                raise AvatarImageError('La imagen es demasiado pequeña (mínimo 64 px).')
            probe.verify()

        with Image.open(BytesIO(raw)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ('RGBA', 'LA', 'P'):
                img = img.convert('RGBA')
                background = Image.new('RGB', img.size, (255, 255, 255))
                background.paste(img, mask=img.split()[-1])
                img = background
            else:
                img = img.convert('RGB')
            img = ImageOps.fit(img, (AVATAR_SIZE_PX, AVATAR_SIZE_PX), method=Image.LANCZOS)
            out = BytesIO()
            img.save(out, format='JPEG', quality=88, optimize=True, progressive=True)
            return out.getvalue()
    except AvatarImageError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise AvatarImageError('El archivo no es una imagen válida.')


def avatar_url_for(user):
    """URL versionada: cambia con cada foto, así el navegador no usa la vieja."""
    if not user.avatar_updated_at:
        return None
    version = int(user.avatar_updated_at.replace(tzinfo=timezone.utc).timestamp())
    return f"/api/user/{user.id}/avatar?v={version}"


def own_account_or_403(user_id):
    """El usuario actual, si `user_id` es su propia cuenta; si no, None."""
    actor = request.current_user
    return actor if actor.id == user_id else None


@app.route('/api/user/<int:user_id>/avatar', methods=['GET'])
@auth_required()
def get_user_avatar(user_id):
    # Cualquier usuario autenticado puede ver fotos (lista de usuarios,
    # autor de una acción); solo el dueño puede cambiarlas.
    user = db.session.get(User, user_id)
    if not user or not user.avatar_updated_at:
        return jsonify({'error': 'Sin foto de perfil.'}), 404
    data = db.session.execute(
        select(User.avatar).where(User.id == user_id)
    ).scalar_one_or_none()
    if not data:
        return jsonify({'error': 'Sin foto de perfil.'}), 404
    response = Response(data, mimetype=user.avatar_mime or 'image/jpeg')
    response.headers['Cache-Control'] = 'private, max-age=86400'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Content-Security-Policy'] = "default-src 'none'"
    return response


@app.route('/api/user/<int:user_id>/avatar', methods=['PUT', 'DELETE'])
@limiter.limit("20 per hour")
@auth_required()
def update_user_avatar(user_id):
    user = own_account_or_403(user_id)
    if user is None:
        return jsonify({'error': 'Solo puedes cambiar tu propia foto.'}), 403

    try:
        if request.method == 'DELETE':
            if not user.avatar_updated_at:
                return jsonify({'msg': 'Sin foto de perfil.', 'profile_image_url': None})
            user.avatar = None
            user.avatar_mime = None
            user.avatar_updated_at = None
            user.profile_image_url = None
            db.session.commit()
            record_privileged_action(
                action='profile_avatar_removed', resource_type='user',
                resource_id=user.id, changed_fields=['avatar'],
            )
            return jsonify({'msg': 'Foto eliminada.', 'profile_image_url': None})

        if request.content_length and request.content_length > AVATAR_MAX_UPLOAD_BYTES + 4096:
            return jsonify({'error': 'La imagen pesa más de 5 MB.'}), 413
        upload = request.files.get('avatar')
        if upload is None:
            return jsonify({'error': 'Falta el archivo "avatar".'}), 400
        raw = upload.stream.read(AVATAR_MAX_UPLOAD_BYTES + 1)
        if len(raw) > AVATAR_MAX_UPLOAD_BYTES:
            return jsonify({'error': 'La imagen pesa más de 5 MB.'}), 413

        try:
            processed = process_avatar_image(raw)
        except AvatarImageError as exc:
            return jsonify({'error': str(exc)}), 400

        user.avatar = processed
        user.avatar_mime = 'image/jpeg'
        user.avatar_updated_at = datetime.utcnow().replace(microsecond=0)
        user.profile_image_url = avatar_url_for(user)
        db.session.commit()
        record_privileged_action(
            action='profile_avatar_updated', resource_type='user',
            resource_id=user.id, changed_fields=['avatar'],
        )
        return jsonify({'msg': 'Foto actualizada.', 'profile_image_url': user.profile_image_url})
    except Exception:
        db.session.rollback()
        logger.exception('event=avatar_update_failed user_id=%s', user_id)
        return jsonify({'error': 'Error interno al guardar la foto.'}), 500


@app.route('/api/user/<int:user_id>/password', methods=['PUT'])
@limiter.limit("5 per 15 minutes")
@auth_required()
def change_own_password(user_id):
    user = own_account_or_403(user_id)
    if user is None:
        return jsonify({'error': 'Solo puedes cambiar tu propia contraseña.'}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'JSON inválido o ausente.'}), 400
    current = data.get('current_password')
    new = data.get('new_password')
    if not isinstance(current, str) or not isinstance(new, str) or not current or not new:
        return jsonify({'error': 'Escribe tu contraseña actual y la nueva.'}), 400

    try:
        if not user.check_password(current):
            record_security_event(
                event_type='password_change_failed', severity='warning', source='api',
                source_ip=request_audit_source_ip(), actor_username=user.username,
                user_id=user.id, reason='wrong_current_password',
            )
            return jsonify({'error': 'La contraseña actual no es correcta.'}), 400
        if len(new) < MIN_PASSWORD_LENGTH or new.casefold() == user.username.casefold():
            return jsonify({
                'error': f'La contraseña nueva debe tener al menos {MIN_PASSWORD_LENGTH} '
                         'caracteres y ser distinta del usuario.'
            }), 400
        if len(new) > 256:
            return jsonify({'error': 'La contraseña nueva es demasiado larga.'}), 400
        if new == current:
            return jsonify({'error': 'La contraseña nueva debe ser distinta de la actual.'}), 400

        user.set_password(new)
        user.password_changed_at = datetime.utcnow()
        # Cierra todas las sesiones abiertas con la contraseña anterior,
        # incluida la actual: se vuelve a entrar con la nueva.
        user.session_epoch = (user.session_epoch or 0) + 1
        db.session.commit()
        record_security_event(
            event_type='password_changed', severity='info', source='api',
            source_ip=request_audit_source_ip(), actor_username=user.username,
            user_id=user.id,
        )
        return jsonify({'msg': 'Contraseña actualizada.', 'reauth_required': True})
    except Exception:
        db.session.rollback()
        logger.exception('event=password_change_failed user_id=%s', user_id)
        return jsonify({'error': 'Error interno al cambiar la contraseña.'}), 500


@app.route('/api/user/<int:user_id>/activity', methods=['GET'])
@auth_required()
def own_account_activity(user_id):
    actor = request.current_user
    if actor.id != user_id and normalize_role(actor.role) != 'admin':
        return jsonify({'error': 'Permisos insuficientes.'}), 403
    user = db.session.get(User, user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404
    events = (
        SecurityEvent.query
        .filter(SecurityEvent.actor_username == user.username)
        .filter(SecurityEvent.event_type.in_(ACCOUNT_ACTIVITY_EVENTS))
        .order_by(SecurityEvent.created_at.desc())
        .limit(15)
        .all()
    )
    return jsonify([{
        'event_type': e.event_type,
        'severity': e.severity,
        'source_ip': e.source_ip,
        'created_at': utc_iso(e.created_at),
    } for e in events])


# ---------------------------------------------------------------------------
# Administración de usuarios (solo admin; cada acción queda auditada)
# ---------------------------------------------------------------------------
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9._-]{3,80}")


def generate_temporary_password():
    """Contraseña temporal legible (sin 0/O/1/l), 16 caracteres."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(16))


def serialize_user_admin(user):
    data = serialize_user(user)
    data["mfa_required"] = normalize_role(user.role) == "admin"
    return data


def admin_target_or_error(user_id, allow_self=False):
    """(usuario, None) o (None, respuesta de error) para acciones de admin."""
    actor = request.current_user
    if not allow_self and actor.id == user_id:
        return None, (jsonify({'error': 'Esta acción no se puede aplicar a tu propia cuenta.'}), 400)
    user = db.session.get(User, user_id)
    if not user:
        return None, (jsonify({'error': 'Usuario no encontrado.'}), 404)
    return user, None


@app.route('/api/users', methods=['GET'])
@auth_required(roles=["admin"])
def list_users():
    users = User.query.order_by(db.func.lower(User.username)).all()
    return jsonify([serialize_user_admin(u) for u in users])


@app.route('/api/users', methods=['POST'])
@limiter.limit("30 per hour")
@auth_required(roles=["admin"])
def create_user_admin():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'JSON inválido o ausente.'}), 400
    username = str(data.get('username', '')).strip()
    full_name = str(data.get('full_name', '')).strip()
    email = str(data.get('email', '') or '').strip()
    role = canonicalize_role(str(data.get('role') or ''), default=None)

    if not USERNAME_PATTERN.fullmatch(username):
        return jsonify({'error': 'El usuario debe tener de 3 a 80 caracteres: letras, números, punto, guion o guion bajo.'}), 400
    if role not in CANONICAL_ROLES:
        return jsonify({'error': 'Rol inválido.'}), 400
    if len(full_name) > 120:
        return jsonify({'error': 'El nombre excede la longitud permitida.'}), 400
    if email and (len(email) > 254 or not EMAIL_PATTERN.fullmatch(email)):
        return jsonify({'error': 'El correo no tiene un formato válido.'}), 400
    if User.query.filter(db.func.lower(User.username) == username.casefold()).first():
        return jsonify({'error': 'Ese usuario ya existe.'}), 409

    password = generate_temporary_password()
    try:
        user = User(
            username=username,
            full_name=full_name or username,
            role=role,
            email=email or None,
            initials=(full_name or username)[:2].upper(),
        )
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('event=user_create_failed')
        return jsonify({'error': 'Error interno al crear el usuario.'}), 500

    record_privileged_action(
        action='user_created', resource_type='user', resource_id=user.id,
        changed_fields=['username', 'role'], target_username=safe_log_value(username, limit=80),
        target_role=role,
    )
    # La contraseña temporal se devuelve una sola vez; no se guarda en claro.
    return jsonify({'user': serialize_user_admin(user), 'temporary_password': password}), 201


@app.route('/api/user/<int:user_id>/status', methods=['PUT'])
@auth_required(roles=["admin"])
def set_user_active(user_id):
    user, error = admin_target_or_error(user_id)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('active'), bool):
        return jsonify({'error': 'Indica "active": true o false.'}), 400
    active = data['active']
    if user.is_active is not False and active:
        return jsonify({'msg': 'Sin cambios.', 'user': serialize_user_admin(user)})
    if user.is_active is False and not active:
        return jsonify({'msg': 'Sin cambios.', 'user': serialize_user_admin(user)})
    user.is_active = active
    if not active:
        user.session_epoch = (user.session_epoch or 0) + 1   # cierra sus sesiones
    db.session.commit()
    record_privileged_action(
        action='user_activated' if active else 'user_deactivated', resource_type='user',
        resource_id=user.id, changed_fields=['is_active'],
        target_username=safe_log_value(user.username, limit=80),
    )
    return jsonify({'msg': 'Cuenta actualizada.', 'user': serialize_user_admin(user)})


@app.route('/api/user/<int:user_id>/reset-password', methods=['POST'])
@limiter.limit("20 per hour")
@auth_required(roles=["admin"])
def admin_reset_password(user_id):
    user, error = admin_target_or_error(user_id)
    if error:
        return error
    password = generate_temporary_password()
    user.set_password(password)
    user.password_changed_at = None   # pendiente de que el usuario elija la suya
    user.session_epoch = (user.session_epoch or 0) + 1
    db.session.commit()
    record_privileged_action(
        action='user_password_reset', resource_type='user', resource_id=user.id,
        changed_fields=['password'], target_username=safe_log_value(user.username, limit=80),
    )
    return jsonify({'msg': 'Contraseña restablecida.', 'temporary_password': password})


@app.route('/api/user/<int:user_id>/reset-mfa', methods=['POST'])
@limiter.limit("20 per hour")
@auth_required(roles=["admin"])
def admin_reset_mfa(user_id):
    user, error = admin_target_or_error(user_id)
    if error:
        return error
    user.mfa_enabled = False
    user.mfa_secret_encrypted = None
    user.mfa_enrolled_at = None
    user.mfa_last_verified_at = None
    user.session_epoch = (user.session_epoch or 0) + 1
    db.session.commit()
    record_privileged_action(
        action='user_mfa_reset', resource_type='user', resource_id=user.id,
        changed_fields=['mfa'], target_username=safe_log_value(user.username, limit=80),
    )
    return jsonify({'msg': 'Verificación en dos pasos restablecida.', 'user': serialize_user_admin(user)})


# ---------------------------------------------------------------------------
# Reporte: estadísticas sobre TODAS las lecturas del periodo (sin muestreo)
# ---------------------------------------------------------------------------
REPORT_RANGES = {'24h': timedelta(hours=24), '7d': timedelta(days=7), '30d': timedelta(days=30)}
REPORT_VARIABLES = (
    # (clave del reporte, columna, variable de umbral)
    ('temperatura', 'temperatura', 'temperatura'),
    ('humedad', 'humedad', 'humedad'),
    ('amoniaco', 'amoniaco', 'amoniaco'),
    ('co', 'co', 'co'),
    ('co2', 'co2', 'co2'),
    ('oxigeno', 'oxigeno', 'oxigeno'),
    ('velocidad_aire', 'velocidad_aire', None),
)


@app.route('/api/report/summary', methods=['GET'])
@limiter.limit(ALERT_QUERY_RATE_LIMIT)
@auth_required()
def report_summary():
    range_param = request.args.get('range', '24h')
    module = request.args.get('house', 'all')
    now = datetime.utcnow()
    if range_param == 'custom':
        try:
            start = parse_client_datetime(request.args.get('from', ''))
            end = parse_client_datetime(request.args.get('to', ''))
        except (TypeError, ValueError):
            return jsonify({'error': 'Rango personalizado inválido.'}), 400
        if end <= start or end - start > timedelta(days=366):
            return jsonify({'error': 'El rango debe ser de hasta un año.'}), 400
    elif range_param in REPORT_RANGES:
        start, end = now - REPORT_RANGES[range_param], now
    else:
        return jsonify({'error': 'Rango no permitido.'}), 400

    base = Lectura.query.filter(Lectura.hora >= start, Lectura.hora <= end)
    if module and module != 'all':
        base = base.filter(Lectura.modulo == module)

    thresholds = {u.variable: u for u in Umbral.query.all()}
    variables = {}
    for key, column_name, threshold_var in REPORT_VARIABLES:
        col = getattr(Lectura, column_name)
        stats = [db.func.count(col), db.func.min(col), db.func.avg(col), db.func.max(col)]
        u = thresholds.get(threshold_var) if threshold_var else None
        if u is not None:
            lower = threshold_var in UMBRAL_LOWER_IS_WORSE
            reached = (lambda lim: col <= lim) if lower else (lambda lim: col >= lim)
            case = lambda cond: db.func.sum(db.case((cond, 1), else_=0))
            stats += [
                case(db.and_(col.isnot(None), db.not_(reached(u.valor_medio)))),
                case(db.and_(reached(u.valor_medio), db.not_(reached(u.valor_alto)))),
                case(db.and_(reached(u.valor_alto), db.not_(reached(u.valor_grave)))),
                case(reached(u.valor_grave)),
            ]
        row = base.with_entities(*stats).one()
        n = int(row[0] or 0)
        entry = {
            'n': n,
            'min': float(row[1]) if row[1] is not None else None,
            'avg': float(row[2]) if row[2] is not None else None,
            'max': float(row[3]) if row[3] is not None else None,
            'states': None,
        }
        if u is not None and n:
            entry['states'] = {
                'ok': int(row[4] or 0), 'warn': int(row[5] or 0),
                'serious': int(row[6] or 0), 'crit': int(row[7] or 0),
            }
            entry['thresholds'] = {
                'medio': u.valor_medio, 'alto': u.valor_alto, 'grave': u.valor_grave,
                'direccion': umbral_direction(threshold_var),
            }
        variables[key] = entry

    first_last = base.with_entities(db.func.min(Lectura.hora), db.func.max(Lectura.hora), db.func.count()).one()
    alerts = Alerta.query.filter(Alerta.timestamp >= start, Alerta.timestamp <= end)
    if module and module != 'all':
        alerts = alerts.filter(Alerta.modulo == module)
    alert_counts = dict(
        alerts.with_entities(Alerta.prioridad, db.func.count()).group_by(Alerta.prioridad).all()
    )
    return jsonify({
        'range': {'start': utc_iso(start), 'end': utc_iso(end)},
        'module': module or 'all',
        'readings': int(first_last[2] or 0),
        'first_reading': utc_iso(first_last[0]),
        'last_reading': utc_iso(first_last[1]),
        'variables': variables,
        'alerts': {'critical': int(alert_counts.get('critical', 0)), 'warning': int(alert_counts.get('warning', 0))},
    })


# Thresholds Endpoints
@app.route('/api/umbrales', methods=['GET'])
@auth_required()
def get_umbrales():
    try:
        umbrales = Umbral.query.all()
        result = []
        for u in umbrales:
            result.append({
                'variable': u.variable,
                'valor_medio': u.valor_medio,
                'valor_alto': u.valor_alto,
                'valor_grave': u.valor_grave,
                'direccion': umbral_direction(u.variable),
            })
        return jsonify(result)
    except Exception as e:
        return internal_error_response()

@app.route('/api/umbrales', methods=['POST'])
@auth_required(roles=["admin", "operador"])
def update_umbrales():
    try:
        data = request.get_json(silent=True)

        if not isinstance(data, list) or not data:
            return jsonify({
                'error': 'Se requiere una lista de umbrales.'
            }), 400

        updated_variables = []

        for item in data:
            if not isinstance(item, dict):
                return jsonify({
                    'error': 'Cada umbral debe ser un objeto válido.'
                }), 400

            try:
                variable = str(item['variable']).strip()
                valor_medio = float(item['valor_medio'])
                valor_alto = float(item['valor_alto'])
                valor_grave = float(item['valor_grave'])
            except (KeyError, TypeError, ValueError):
                return jsonify({
                    'error': 'Datos de umbral inválidos.'
                }), 400

            if not variable:
                return jsonify({
                    'error': 'La variable del umbral es requerida.'
                }), 400

            if variable not in ALLOWED_UMBRAL_VARIABLES:
                return jsonify({
                    'error': f"Variable de umbral no permitida. Valores permitidos: {', '.join(sorted(ALLOWED_UMBRAL_VARIABLES))}"
                }), 400

            if not all(map(math.isfinite, (valor_medio, valor_alto, valor_grave))):
                return jsonify({'error': 'Los umbrales deben ser números finitos.'}), 400

            if variable in UMBRAL_LOWER_IS_WORSE:
                if not (valor_medio > valor_alto > valor_grave):
                    return jsonify({
                        'error': (
                            f"Umbrales inválidos para '{variable}' (el riesgo es que baje): "
                            f"debe cumplirse medio ({valor_medio}) > "
                            f"alto ({valor_alto}) > grave ({valor_grave})"
                        )
                    }), 400
            elif not (valor_medio < valor_alto < valor_grave):
                return jsonify({
                    'error': (
                        f"Umbrales inválidos para '{variable}': "
                        f"debe cumplirse medio ({valor_medio}) < "
                        f"alto ({valor_alto}) < grave ({valor_grave})"
                    )
                }), 400

            umbral = Umbral.query.filter_by(variable=variable).first()

            if umbral:
                prev_medio = umbral.valor_medio
                prev_alto = umbral.valor_alto
                prev_grave = umbral.valor_grave
                umbral.valor_medio = valor_medio
                umbral.valor_alto = valor_alto
                umbral.valor_grave = valor_grave
            else:
                prev_medio = prev_alto = prev_grave = None
                umbral = Umbral(
                    variable=variable,
                    valor_medio=valor_medio,
                    valor_alto=valor_alto,
                    valor_grave=valor_grave,
                )
                db.session.add(umbral)

            updated_variables.append({
                'variable': variable,
                'prev': f"{prev_medio}/{prev_alto}/{prev_grave}" if prev_medio is not None else "none",
                'new': f"{valor_medio}/{valor_alto}/{valor_grave}",
            })

        db.session.commit()

        diff_summary = ";".join([
            f"{item['variable']}:{item['prev']}->{item['new']}"
            for item in updated_variables
        ])

        logger.info(
            "event=thresholds_updated actor_user_id=%s actor_role=%s "
            "updated_count=%s source_ip=%s changes=%s",
            request.current_user.id,
            safe_log_value(normalize_role(request.current_user.role), limit=32),
            len(updated_variables),
            request_audit_source_ip(),
            safe_log_value(diff_summary, limit=160),
        )

        record_privileged_action(
            action='thresholds_updated',
            resource_type='threshold_set',
            resource_id='global',
            changed_fields=[
                'valor_medio',
                'valor_alto',
                'valor_grave',
            ],
            affected_count=len(updated_variables),
            variables=','.join(sorted({
                safe_log_value(item['variable'], limit=50)
                for item in updated_variables
            })),
            threshold_changes=safe_log_value(diff_summary, limit=160),
        )

        return jsonify({
            'message': 'Thresholds updated successfully'
        }), 200

    except Exception:
        db.session.rollback()
        logger.exception(
            "event=thresholds_update_failed actor_user_id=%s source_ip=%s",
            getattr(getattr(request, "current_user", None), "id", "-"),
            request_audit_source_ip(),
        )
        return jsonify({
            'error': 'Error interno al actualizar umbrales.'
        }), 500

@app.route('/api/umbrales/init', methods=['POST'])
@auth_required(roles=["admin"])
def init_umbrales():
    """Inicializar umbrales predeterminados solo cuando no existen."""
    try:
        existing_count = Umbral.query.count()

        if existing_count > 0:
            return jsonify({
                'message': f'Thresholds already exist ({existing_count} records)',
                'action': 'none'
            }), 200

        default_umbrales = DEFAULT_UMBRALES

        for item in default_umbrales:
            db.session.add(Umbral(
                variable=item['variable'],
                valor_medio=item['valor_medio'],
                valor_alto=item['valor_alto'],
                valor_grave=item['valor_grave'],
            ))

        db.session.commit()

        record_privileged_action(
            action='thresholds_initialized',
            resource_type='threshold_set',
            resource_id='global',
            changed_fields=[
                'valor_medio',
                'valor_alto',
                'valor_grave',
            ],
            affected_count=len(default_umbrales),
            initialization='default_values',
            variables=','.join(
                item['variable']
                for item in default_umbrales
            ),
        )

        return jsonify({
            'message': f'Default thresholds created ({len(default_umbrales)} records)',
            'action': 'created',
            'count': len(default_umbrales)
        }), 201

    except Exception:
        db.session.rollback()
        logger.exception(
            "event=thresholds_initialization_failed actor_user_id=%s source_ip=%s",
            getattr(getattr(request, "current_user", None), "id", "-"),
            request_audit_source_ip(),
        )
        return jsonify({
            'error': 'Error interno al inicializar umbrales.'
        }), 500



def get_historical_data(range, from_date=None, to_date=None):
    """Obtiene datos históricos desde la API"""
    try:
        url = f"http://localhost:5000/api/historical?range={range}"
        if from_date and to_date:
            url += f"&from={from_date}&to={to_date}"
        response = requests.get(url, timeout=5)
        if response.status_code == 200:
            data = response.json()
            return data
        else:
            logger.warning(
            "event=historical_proxy_http_error http_status=%s range=%s",
            response.status_code,
            safe_log_value(range, limit=32),
            )
            return None
    except Exception as e:
        logger.exception(
        "event=historical_proxy_request_failed range=%s",
        safe_log_value(range, limit=32),
        )
        return None

# Alerts API endpoints
@app.route('/api/alerts', methods=['GET'])
@limiter.limit(ALERT_QUERY_RATE_LIMIT)
@auth_required()
def get_alerts():
    """Get all alerts with filtering options"""
    try:
        priority = request.args.get('priority', 'all')
        status = request.args.get('status', 'all')
        modulo = request.args.get('modulo', 'all')
        limit = request.args.get('limit', 100, type=int)
        limit = max(1, min(limit or 100, 500))

        query = Alerta.query
        
        if priority != 'all':
            query = query.filter_by(prioridad=priority)
        if status != 'all':
            query = query.filter_by(estado=status)
        if modulo != 'all':
            query = query.filter_by(modulo=modulo)
        
        alerts = query.order_by(Alerta.timestamp.desc()).limit(limit).all()

        # Devolver claves tanto en inglés como en español para compatibilidad
        result = []
        for alert in alerts:
            item = {
                # Identificador
                'id': alert.id,

                # Campos en inglés (usados por algunos clientes)
                'priority': alert.prioridad,
                'type': alert.tipo,
                'message': alert.mensaje,
                'house': alert.modulo,
                'timestamp': utc_iso(alert.timestamp),
                'status': alert.estado,
                'value': alert.valor_actual,
                'threshold': alert.umbral,
                'sensor': alert.sensor,
                'resolved_at': utc_iso(alert.timestamp_resuelto),

                # Alias en español para el dashboard actual
                'prioridad': alert.prioridad,
                'tipo': alert.tipo,
                'mensaje': alert.mensaje,
                'modulo': alert.modulo,
                'estado': alert.estado,
                'valor_actual': alert.valor_actual,
                'umbral': alert.umbral,
                'timestamp_resuelto': utc_iso(alert.timestamp_resuelto),
            }
            result.append(item)

        return jsonify(result)
    except Exception as e:
        logger.exception(
        "event=alerts_query_failed priority=%s status=%s module=%s source_ip=%s",
        safe_log_value(locals().get("priority"), limit=32),
        safe_log_value(locals().get("status"), limit=32),
        safe_log_value(locals().get("modulo"), limit=32),
        request_source_ip(),
        )
        return internal_error_response()

@app.route('/api/alerts/<int:alert_id>', methods=['PUT'])
@auth_required(roles=["admin", "operador"])
def update_alert(alert_id):
    try:
        alert = Alerta.query.get_or_404(alert_id)
        data = request.get_json(silent=True) or {}

        if not isinstance(data, dict):
            return jsonify({
                'error': 'Datos de alerta inválidos.'
            }), 400

        changed_fields = []

        if 'estado' in data:
            nuevo_estado = str(data['estado']).strip()
            if nuevo_estado not in ALLOWED_ALERT_STATES:
                return jsonify({
                    'error': f"Estado inválido. Valores permitidos: {', '.join(sorted(ALLOWED_ALERT_STATES))}"
                }), 400
            alert.estado = nuevo_estado
            changed_fields.append('estado')

            if data['estado'] == 'resolved':
                alert.timestamp_resuelto = datetime.utcnow()
                changed_fields.append('timestamp_resuelto')

        db.session.commit()

        if changed_fields:
            record_privileged_action(
                action='alert_updated',
                resource_type='alert',
                resource_id=alert.id,
                changed_fields=changed_fields,
            )

        return jsonify({'message': 'Alert updated successfully'})

    except Exception:
        db.session.rollback()
        logger.exception(
            "event=alert_update_failed alert_id=%s source_ip=%s",
            alert_id,
            request_audit_source_ip(),
        )
        return jsonify({
            'error': 'Error interno al actualizar alerta.'
        }), 500


@app.route('/api/alerts/stats', methods=['GET'])
@limiter.limit(ALERT_QUERY_RATE_LIMIT)
@auth_required()
def get_alert_stats():
    """Get alert statistics"""
    try:
        critical = Alerta.query.filter_by(prioridad='critical', estado='active').count()
        warning = Alerta.query.filter_by(prioridad='warning', estado='active').count()
        info = Alerta.query.filter_by(prioridad='info', estado='active').count()
        resolved = Alerta.query.filter_by(estado='resolved').count()
        
        return jsonify({
            'critical': critical,
            'warning': warning,
            'info': info,
            'resolved': resolved
        })
    except Exception as e:
        logger.exception(
        "event=alert_stats_query_failed source_ip=%s",
        request_source_ip(),
        )
        return internal_error_response()

@app.route('/api/alerts/mark-all', methods=['PUT'])
@auth_required(roles=["admin", "operador"])
def mark_all_alerts():
    try:
        alerts = Alerta.query.filter_by(estado='active').all()

        for alert in alerts:
            alert.estado = 'acknowledged'

        db.session.commit()

        record_privileged_action(
            action='alerts_acknowledged_bulk',
            resource_type='alert',
            resource_id='all_active',
            changed_fields=['estado'],
            affected_count=len(alerts),
        )

        return jsonify({
            'message': f'Marked {len(alerts)} alerts as acknowledged'
        })

    except Exception:
        db.session.rollback()
        logger.exception(
            "event=alerts_mark_all_failed source_ip=%s",
            request_audit_source_ip(),
        )
        return jsonify({
            'error': 'Error interno al reconocer alertas.'
        }), 500


@app.route('/api/alerts/all', methods=['DELETE'])
@auth_required(roles=["admin"])
def delete_all_alerts():
    try:
        num_deleted = db.session.query(Alerta).delete()
        db.session.commit()

        record_privileged_action(
            action='alerts_deleted_bulk',
            resource_type='alert',
            resource_id='all',
            affected_count=num_deleted,
        )

        return jsonify({
            'message': f'Se eliminaron {num_deleted} alertas correctamente'
        })

    except Exception:
        db.session.rollback()
        logger.exception(
            "event=alerts_delete_all_failed source_ip=%s",
            request_audit_source_ip(),
        )
        return jsonify({
            'error': 'Error interno al eliminar alertas.'
        }), 500


@app.route('/api/alerts/check', methods=['POST'])
@auth_required(roles=["admin", "operador"])
def trigger_alert_check():
    try:
        check_and_create_alerts()

        record_privileged_action(
            action='alerts_check_triggered',
            resource_type='alert_engine',
            resource_id='manual_check',
        )

        return jsonify({
            'message': 'Alert check completed successfully'
        })

    except Exception:
        db.session.rollback()
        logger.exception(
            "event=alerts_check_failed source_ip=%s",
            request_audit_source_ip(),
        )
        return jsonify({
            'error': 'Error interno al ejecutar revisión de alertas.'
        }), 500


# -------------------------------------------------------
# Eventos de seguridad
# -------------------------------------------------------
@app.route("/api/security-events", methods=["GET"])
@auth_required(roles=["admin", "operador"])
def get_security_events():
    """Consultar eventos persistentes para análisis operativo."""

    severity = request.args.get("severity", "all").strip().lower()
    source = request.args.get("source", "all").strip().lower()
    module = request.args.get("module", "all").strip()
    limit = request.args.get("limit", 100, type=int)
    limit = max(1, min(limit, 200))

    query = SecurityEvent.query

    if severity != "all":
        query = query.filter(SecurityEvent.severity == severity)

    if source != "all":
        query = query.filter(SecurityEvent.source == source)

    if module != "all":
        query = query.filter(SecurityEvent.module == module)

    events = query.order_by(SecurityEvent.created_at.desc()).limit(limit).all()

    return jsonify({
        "count": len(events),
        "events": [
            serialize_security_event(event)
            for event in events
        ],
    }), 200


@app.route("/api/security-events/ingest", methods=["POST"])
@limiter.limit(SECURITY_EVENTS_INGEST_RATE_LIMIT)
def ingest_security_event():
    """Recibir eventos técnicos desde mqtt_subscriber con llave propia."""

    if not validate_security_events_key():
        logger.warning(
            "event=security_events_ingest_unauthorized source_ip=%s",
            request_source_ip(),
        )
        return jsonify({"error": "No autorizado."}), 401

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "JSON inválido o ausente."}), 400

    event_type = data.get("event_type", "")
    severity = data.get("severity", "warning")
    module = data.get("module")
    reason = data.get("reason")
    topic = data.get("topic")

    if not isinstance(event_type, str) or not re.fullmatch(
        r"[a-z][a-z0-9_]{2,99}",
        event_type,
    ):
        return jsonify({"error": "event_type inválido."}), 422

    normalized_severity = safe_log_value(severity, limit=20).lower()

    if normalized_severity not in SECURITY_EVENT_SEVERITIES:
        return jsonify({"error": "severity inválida."}), 422

    if module is not None and (
        not isinstance(module, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", module)
    ):
        return jsonify({"error": "module inválido."}), 422

    security_event = record_security_event(
        event_type=event_type,
        severity=normalized_severity,
        source="mqtt_subscriber",
        module=module,
        source_ip=request_source_ip(),
        reason=reason,
        topic=topic,
    )

    if not security_event:
        return jsonify({
            "error": "No fue posible guardar el evento."
        }), 500

    return jsonify({
        "msg": "Security event recorded.",
        "id": security_event.id,
    }), 201


# -------------------------------------------------------
# Granjas CRUD
# -------------------------------------------------------

@app.route('/api/granjas', methods=['GET'])
@auth_required()
def get_granjas():
    try:
        granjas = Granja.query.all()
        result = []
        for g in granjas:
            result.append({
                'id': g.id,
                'nombre': g.nombre,
                'ubicacion': g.ubicacion,
                'naves': [{'id': n.id, 'nombre': n.nombre} for n in g.naves]
            })
        return jsonify(result)
    except Exception as e:
        return internal_error_response()

@app.route('/api/granjas', methods=['POST'])
@auth_required(roles=["admin"])
def create_granja():
    try:
        data = request.get_json(silent=True) or {}

        if not isinstance(data, dict) or not data.get('nombre'):
            return jsonify({'error': 'nombre is required'}), 400

        granja = Granja(
            nombre=data['nombre'],
            ubicacion=data.get('ubicacion'),
        )
        db.session.add(granja)
        db.session.commit()

        changed_fields = ['nombre']

        if 'ubicacion' in data:
            changed_fields.append('ubicacion')

        record_privileged_action(
            action='farm_created',
            resource_type='farm',
            resource_id=granja.id,
            changed_fields=changed_fields,
        )

        return jsonify({
            'id': granja.id,
            'nombre': granja.nombre
        }), 201

    except HTTPException:
        raise
    except Exception as e:
        db.session.rollback()
        return internal_error_response()


@app.route('/api/granjas/<int:granja_id>', methods=['PUT'])
@auth_required(roles=["admin"])
def update_granja(granja_id):
    try:
        granja = Granja.query.get_or_404(granja_id)
        data = request.get_json(silent=True) or {}

        if not isinstance(data, dict):
            return jsonify({'error': 'Datos de granja inválidos'}), 400

        changed_fields = []

        if 'nombre' in data:
            granja.nombre = data['nombre']
            changed_fields.append('nombre')

        if 'ubicacion' in data:
            granja.ubicacion = data['ubicacion']
            changed_fields.append('ubicacion')

        db.session.commit()

        if changed_fields:
            record_privileged_action(
                action='farm_updated',
                resource_type='farm',
                resource_id=granja.id,
                changed_fields=changed_fields,
            )

        return jsonify({'msg': 'Granja actualizada'})

    except HTTPException:
        raise
    except Exception as e:
        db.session.rollback()
        return internal_error_response()


@app.route('/api/granjas/<int:granja_id>', methods=['DELETE'])
@auth_required(roles=["admin"])
def delete_granja(granja_id):
    try:
        granja = Granja.query.get_or_404(granja_id)

        if granja.naves:
            return jsonify({
                'error': 'No se puede eliminar: tiene naves asociadas'
            }), 409

        deleted_id = granja.id
        db.session.delete(granja)
        db.session.commit()

        record_privileged_action(
            action='farm_deleted',
            resource_type='farm',
            resource_id=deleted_id,
        )

        return jsonify({'msg': 'Granja eliminada'})

    except HTTPException:
        raise
    except Exception as e:
        db.session.rollback()
        return internal_error_response()


# -------------------------------------------------------
# Naves CRUD
# -------------------------------------------------------

@app.route('/api/naves', methods=['GET'])
@auth_required()
def get_naves():
    try:
        granja_id = request.args.get('granja_id', type=int)
        query = Nave.query
        if granja_id:
            query = query.filter_by(granja_id=granja_id)
        naves = query.all()
        result = []
        for n in naves:
            parvada = calcular_semana_parvada(n.fecha_inicio_parvada)
            result.append({
                'id': n.id,
                'nombre': n.nombre,
                'granja_id': n.granja_id,
                'granja_nombre': n.granja.nombre if n.granja else None,
                'fecha_inicio_parvada': n.fecha_inicio_parvada.isoformat() if n.fecha_inicio_parvada else None,
                'parvada': parvada,
                'modulos': [{'id': m.id, 'codigo': m.codigo} for m in n.modulos]
            })
        return jsonify(result)
    except Exception as e:
        return internal_error_response()

@app.route('/api/naves', methods=['POST'])
@auth_required(roles=["admin"])
def create_nave():
    try:
        data = request.get_json(silent=True) or {}

        if (
            not isinstance(data, dict)
            or not data.get('nombre')
            or not data.get('granja_id')
        ):
            return jsonify({
                'error': 'nombre y granja_id son requeridos'
            }), 400

        fecha = None

        if data.get('fecha_inicio_parvada'):
            from datetime import date as date_type
            fecha = date_type.fromisoformat(data['fecha_inicio_parvada'])

        nave = Nave(
            nombre=data['nombre'],
            granja_id=data['granja_id'],
            fecha_inicio_parvada=fecha,
        )
        db.session.add(nave)
        db.session.commit()

        changed_fields = ['nombre', 'granja_id']

        if 'fecha_inicio_parvada' in data:
            changed_fields.append('fecha_inicio_parvada')

        record_privileged_action(
            action='house_created',
            resource_type='house',
            resource_id=nave.id,
            changed_fields=changed_fields,
            parent_farm_id=nave.granja_id,
        )

        return jsonify({
            'id': nave.id,
            'nombre': nave.nombre
        }), 201

    except HTTPException:
        raise
    except Exception as e:
        db.session.rollback()
        return internal_error_response()


@app.route('/api/naves/<int:nave_id>', methods=['PUT'])
@auth_required(roles=["admin"])
def update_nave(nave_id):
    try:
        nave = Nave.query.get_or_404(nave_id)
        data = request.get_json(silent=True) or {}

        if not isinstance(data, dict):
            return jsonify({'error': 'Datos de nave inválidos'}), 400

        changed_fields = []

        if 'nombre' in data:
            nave.nombre = data['nombre']
            changed_fields.append('nombre')

        if 'granja_id' in data:
            nave.granja_id = data['granja_id']
            changed_fields.append('granja_id')

        if 'fecha_inicio_parvada' in data:
            from datetime import date as date_type

            nave.fecha_inicio_parvada = (
                date_type.fromisoformat(data['fecha_inicio_parvada'])
                if data['fecha_inicio_parvada']
                else None
            )
            changed_fields.append('fecha_inicio_parvada')

        db.session.commit()

        if changed_fields:
            record_privileged_action(
                action='house_updated',
                resource_type='house',
                resource_id=nave.id,
                changed_fields=changed_fields,
                parent_farm_id=nave.granja_id,
            )

        return jsonify({'msg': 'Nave actualizada'})

    except HTTPException:
        raise
    except Exception as e:
        db.session.rollback()
        return internal_error_response()


@app.route('/api/naves/<int:nave_id>', methods=['DELETE'])
@auth_required(roles=["admin"])
def delete_nave(nave_id):
    try:
        nave = Nave.query.get_or_404(nave_id)

        if nave.modulos:
            return jsonify({
                'error': 'No se puede eliminar: tiene módulos asociados'
            }), 409

        deleted_id = nave.id
        parent_farm_id = nave.granja_id

        db.session.delete(nave)
        db.session.commit()

        record_privileged_action(
            action='house_deleted',
            resource_type='house',
            resource_id=deleted_id,
            parent_farm_id=parent_farm_id,
        )

        return jsonify({'msg': 'Nave eliminada'})

    except HTTPException:
        raise
    except Exception as e:
        db.session.rollback()
        return internal_error_response()


# -------------------------------------------------------
# Módulos registry
# -------------------------------------------------------

@app.route('/api/modulos', methods=['GET'])
@auth_required()
def get_modulos():
    try:
        # Módulos registrados en la tabla
        registered = {m.codigo: m for m in Modulo.query.all()}
        # Módulos vistos en lecturas + su última lectura
        seen_rows = db.session.query(
            Lectura.modulo,
            db.func.max(Lectura.hora).label('ultima')
        ).group_by(Lectura.modulo).all()
        seen_codigos = {row.modulo: row.ultima for row in seen_rows}
        # Unión de ambos
        all_codigos = set(registered.keys()) | set(seen_codigos.keys())
        result = []
        for codigo in sorted(all_codigos):
            m = registered.get(codigo)
            nave = None
            granja = None
            if m and m.nave_id:
                n = Nave.query.get(m.nave_id)
                if n:
                    nave = {'id': n.id, 'nombre': n.nombre}
                    granja = {'id': n.granja.id, 'nombre': n.granja.nombre} if n.granja else None
            ultima = seen_codigos.get(codigo)
            result.append({
                'codigo': codigo,
                'nombre': m.nombre if m else None,
                'nave_id': m.nave_id if m else None,
                'nave': nave,
                'granja': granja,
                'ultima_lectura': utc_iso(ultima),
                'salud': {
                    'estado': m.estado if m else None,
                    'estado_desde': utc_iso(m.estado_desde) if m else None,
                    'ultimo_latido': utc_iso(m.ultimo_latido) if m else None,
                    'uptime_s': m.uptime_s if m else None,
                    'rssi_dbm': m.rssi_dbm if m else None,
                },
            })
        return jsonify(result)
    except Exception as e:
        return internal_error_response()

MODULE_CODE_PATTERN = re.compile(r"M[1-9][0-9]{0,5}")


@app.route('/api/modulos/<string:codigo>/salud', methods=['POST'])
@limiter.limit(TELEMETRY_INGEST_RATE_LIMIT)
def report_module_health(codigo):
    """Salud de un nodo, reenviada por el suscriptor MQTT (llave de ingesta).

    Cuerpo: {"status": "online"|"offline"} y/o
            {"uptime_seconds": n, "rssi_dbm": n}  (heartbeat)
    """
    if not validate_ingest_key():
        return jsonify({'error': 'No autorizado.'}), 401
    if not MODULE_CODE_PATTERN.fullmatch(codigo or ''):
        return jsonify({'error': 'Código de módulo inválido.'}), 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({'error': 'JSON inválido o vacío.'}), 400

    status = data.get('status')
    if status is not None and status not in ('online', 'offline'):
        return jsonify({'error': 'status debe ser online u offline.'}), 400
    uptime = data.get('uptime_seconds')
    if uptime is not None and (isinstance(uptime, bool) or not isinstance(uptime, (int, float))
                               or not math.isfinite(uptime) or not 0 <= uptime <= 10 * 365 * 86400):
        return jsonify({'error': 'uptime_seconds inválido.'}), 400
    rssi = data.get('rssi_dbm')
    if rssi is not None and (isinstance(rssi, bool) or not isinstance(rssi, int) or not -127 <= rssi <= 0):
        return jsonify({'error': 'rssi_dbm debe ser un entero entre -127 y 0.'}), 400
    if status is None and uptime is None and rssi is None:
        return jsonify({'error': 'Sin datos de salud.'}), 400

    try:
        now = datetime.utcnow()
        modulo = Modulo.query.filter_by(codigo=codigo).first()
        if modulo is None:
            modulo = Modulo(codigo=codigo)
            db.session.add(modulo)
        if status is not None and status != modulo.estado:
            modulo.estado = status
            modulo.estado_desde = now
        if uptime is not None or rssi is not None:
            # Un heartbeat implica que el nodo está en línea.
            modulo.ultimo_latido = now
            if modulo.estado != 'online':
                modulo.estado = 'online'
                modulo.estado_desde = now
        if uptime is not None:
            modulo.uptime_s = int(uptime)
        if rssi is not None:
            modulo.rssi_dbm = rssi
        db.session.commit()
        return jsonify({'msg': 'ok'}), 200
    except Exception:
        db.session.rollback()
        logger.exception('event=module_health_failed module=%s', safe_log_value(codigo, limit=20))
        return internal_error_response()


@app.route('/api/modulos/<string:codigo>', methods=['PUT'])
@auth_required(roles=["admin", "operador"])
def update_modulo(codigo):
    try:
        data = request.get_json(silent=True) or {}

        if not isinstance(data, dict):
            return jsonify({'error': 'Datos de módulo inválidos'}), 400

        modulo = Modulo.query.filter_by(codigo=codigo).first()
        created = modulo is None

        if created:
            modulo = Modulo(codigo=codigo)
            db.session.add(modulo)

        changed_fields = ['codigo'] if created else []

        if 'nave_id' in data:
            modulo.nave_id = data['nave_id']
            changed_fields.append('nave_id')

        if 'nombre' in data:
            modulo.nombre = data['nombre']
            changed_fields.append('nombre')

        db.session.commit()

        if changed_fields:
            record_privileged_action(
                action='module_created' if created else 'module_updated',
                resource_type='module',
                resource_id=codigo,
                changed_fields=changed_fields,
                parent_house_id=modulo.nave_id,
            )

        return jsonify({
            'msg': 'Módulo actualizado',
            'codigo': codigo
        })

    except HTTPException:
        raise
    except Exception as e:
        db.session.rollback()
        return internal_error_response()


# -------------------------------------------------------
# Parvada lookup
# -------------------------------------------------------

@app.route('/api/parvada/<string:modulo_codigo>', methods=['GET'])
@limiter.limit(PARVADA_QUERY_RATE_LIMIT)
@auth_required()
def get_parvada(modulo_codigo):
    try:
        m = Modulo.query.filter_by(codigo=modulo_codigo).first()
        if not m or not m.nave_id:
            return jsonify({'parvada': None, 'nave': None, 'granja': None})
        nave = Nave.query.get(m.nave_id)
        if not nave:
            return jsonify({'parvada': None, 'nave': None, 'granja': None})
        parvada = calcular_semana_parvada(nave.fecha_inicio_parvada)
        granja_data = None
        if nave.granja:
            granja_data = {'id': nave.granja.id, 'nombre': nave.granja.nombre, 'ubicacion': nave.granja.ubicacion}
        return jsonify({
            'parvada': parvada,
            'nave': {'id': nave.id, 'nombre': nave.nombre},
            'granja': granja_data
        })
    except Exception as e:
        return internal_error_response()


def purge_old_security_events(retention_days=SECURITY_EVENTS_RETENTION_DAYS):
    """Eliminar eventos de seguridad con antiguedad mayor al periodo de retencion."""
    if retention_days < 1:
        raise ValueError("retention_days debe ser mayor a 0")

    cutoff_date = datetime.utcnow() - timedelta(days=retention_days)
    deleted_count = SecurityEvent.query.filter(
        SecurityEvent.created_at < cutoff_date
    ).delete(synchronize_session=False)

    db.session.commit()

    logger.info(
        "event=security_events_purged retention_days=%s deleted_count=%s cutoff=%s",
        retention_days,
        deleted_count,
        cutoff_date.isoformat(),
    )
    return deleted_count


@app.cli.command("purge-security-events")
def purge_security_events_command():
    """Comando CLI para depurar registros antiguos de auditoria y eventos de seguridad."""
    try:
        deleted = purge_old_security_events(retention_days=SECURITY_EVENTS_RETENTION_DAYS)
        print(f"Depuracion completada: {deleted} eventos anteriores a {SECURITY_EVENTS_RETENTION_DAYS} dias eliminados.")
    except Exception as e:
        print(f"Error durante la depuracion de eventos: {e}")


def bootstrap_first_admin(username, password, full_name=""):
    """Crear el primer administrador de una instalación nueva.

    Solo funciona mientras no exista ningún administrador: después, las
    cuentas se crean con `flask create-user` o desde /api/register por un
    admin con MFA. El admin
    creado aquí debe enrolar TOTP en su primer inicio de sesión.
    """
    username = (username or "").strip()
    if not username or not isinstance(password, str):
        raise ValueError("Se requieren usuario y contraseña.")
    if len(password) < MIN_PASSWORD_LENGTH or password.casefold() == username.casefold():
        raise ValueError(
            f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres "
            "y ser distinta del usuario."
        )
    if User.query.filter_by(role="admin").first():
        raise ValueError("Ya existe un administrador; usa create-user.")
    if User.query.filter_by(username=username).first():
        raise ValueError("El usuario ya existe.")

    user = User(
        username=username,
        full_name=full_name or username,
        role="admin",
        initials=(full_name or username)[:2].upper(),
    )
    user.set_password(password)
    db.session.add(user)
    db.session.commit()

    logger.warning(
        "event=first_admin_bootstrapped user_id=%s username=%s",
        user.id,
        safe_log_value(username, limit=80),
    )
    record_security_event(
        event_type="first_admin_bootstrapped",
        severity="warning",
        source="api_cli",
        actor_username=username,
        reason="initial_setup",
    )
    return user


@app.cli.command("create-admin")
@click.option("--username", required=True, help="Nombre de usuario del primer admin.")
@click.option("--full-name", default="", help="Nombre visible.")
@click.password_option(help="Contraseña (mínimo 12 caracteres).")
def create_admin_command(username, full_name, password):
    """Crear el primer administrador (solo si aún no hay ninguno)."""
    try:
        user = bootstrap_first_admin(username, password, full_name)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    click.echo(
        f"Administrador '{user.username}' creado. Debe enrolar MFA (TOTP) "
        "en su primer inicio de sesión."
    )


CLI_ASSIGNABLE_ROLES = ("admin", "operador", "visor")


def create_user_from_cli(username, password, role, full_name=""):
    """Dar de alta un usuario desde el servidor.

    El tablero no tiene pantalla de altas y el registro web está cerrado, así
    que las cuentas se crean aquí (o con POST /api/register y un admin con MFA).
    Quien ejecuta el comando ya tiene acceso al servidor; la alta queda en los
    eventos de seguridad.
    """
    username = (username or "").strip()
    role = (role or "").strip().casefold()
    if role not in CLI_ASSIGNABLE_ROLES:
        raise ValueError(f"Rol inválido. Usa uno de: {', '.join(CLI_ASSIGNABLE_ROLES)}.")
    if not username or not isinstance(password, str):
        raise ValueError("Se requieren usuario y contraseña.")
    if len(username) > 80:
        raise ValueError("El usuario no debe exceder 80 caracteres.")
    if len(password) < MIN_PASSWORD_LENGTH or password.casefold() == username.casefold():
        raise ValueError(
            f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres "
            "y ser distinta del usuario."
        )
    if User.query.filter(db.func.lower(User.username) == username.casefold()).first():
        raise ValueError("El usuario ya existe.")

    user = User(
        username=username,
        full_name=full_name or username,
        role=role,
        initials=(full_name or username)[:2].upper(),
    )
    user.set_password(password)
    db.session.add(user)
    db.session.commit()

    record_security_event(
        event_type="user_created",
        severity="warning" if role == "admin" else "info",
        source="api_cli",
        actor_username=username,
        reason=f"role={role}",
    )
    return user


@app.cli.command("create-user")
@click.option("--username", required=True, help="Nombre de usuario.")
@click.option(
    "--role",
    required=True,
    type=click.Choice(CLI_ASSIGNABLE_ROLES, case_sensitive=False),
    help="admin, operador o visor.",
)
@click.option("--full-name", default="", help="Nombre visible.")
@click.password_option(help="Contraseña (mínimo 12 caracteres).")
def create_user_command(username, role, full_name, password):
    """Crear un usuario adicional (operador, visor u otro admin)."""
    try:
        user = create_user_from_cli(username, password, role, full_name)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    message = f"Usuario '{user.username}' creado con rol {user.role}."
    if user.role == "admin":
        message += " Debe enrolar MFA (TOTP) en su primer inicio de sesión."
    click.echo(message)


def start(port=5000, host='127.0.0.1'):
    debug_mode = os.getenv("FLASK_ENV", "production").lower() == "development"
    app.run(debug=debug_mode, port=port, host=host, use_reloader=False)

if __name__ == '__main__':
    start()
