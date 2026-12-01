"""Configuracion del Edge. Todo por variables de entorno."""
import os

DB_PATH = os.getenv("EDGE_DB", "edge.db")
HOST = os.getenv("EDGE_HOST", "0.0.0.0")
PORT = int(os.getenv("EDGE_PORT", "5000"))

# A donde sube el Edge los agregados por minuto.
# Aqui apunta el Spring Boot del equipo. Si no responde, se encolan.
CLOUD_URL = os.getenv("CLOUD_URL", "http://127.0.0.1:8080/api/v1/readings")
CLOUD_API_KEY = os.getenv("CLOUD_API_KEY", "")
CLOUD_TIMEOUT = float(os.getenv("CLOUD_TIMEOUT", "5"))
UPLOAD_BATCH = int(os.getenv("UPLOAD_BATCH", "60"))   # cuantos minutos por POST

# A donde sube las alertas que abre y cierra. Misma credencial que las lecturas,
# que en el Cloud necesita ademas el permiso alerts:write.
ALERTS_URL = os.getenv("ALERTS_URL", "http://127.0.0.1:8080/api/v1/alerts/events")

# Hilos del servidor. Con 20 salas entra un lote cada medio segundo, asi que
# ocho sobran; subirlo solo aumentaria la contencion sobre SQLite.
SERVER_THREADS = int(os.getenv("SERVER_THREADS", "8"))

AGG_INTERVAL_S = int(os.getenv("AGG_INTERVAL_S", "10"))
RAW_RETENTION_DAYS = int(os.getenv("RAW_RETENTION_DAYS", "14"))
PURGE_INTERVAL_S = int(os.getenv("PURGE_INTERVAL_S", "3600"))

# De donde bajan los umbrales configurados en el cloud. Se piden aparte de la
# subida: un lote rechazado no debe dejar ademas al Edge sin configuracion.
THRESHOLDS_URL = os.getenv(
    "THRESHOLDS_URL", "http://127.0.0.1:8080/api/v1/room-thresholds")
THRESHOLDS_REFRESH_S = int(os.getenv("THRESHOLDS_REFRESH_S", "60"))

HEARTBEAT_URL = os.getenv(
    "HEARTBEAT_URL", "http://127.0.0.1:8080/api/v1/edges/heartbeat")
HEARTBEAT_S = int(os.getenv("HEARTBEAT_S", "60"))

# Muestras en vivo (ver live.py): por defecto, la misma ruta de CLOUD_URL con
# /live-samples en vez de /readings, asi no hace falta configurar otra URL.
LIVE_ENABLED = os.getenv("LIVE_ENABLED", "true").strip().lower() not in ("0", "false", "no")
LIVE_URL = os.getenv("LIVE_URL", CLOUD_URL.rsplit("/readings", 1)[0] + "/live-samples")
LIVE_S = max(1, int(os.getenv("LIVE_S", "5")))
LIVE_MAX_AGE_S = int(os.getenv("LIVE_MAX_AGE_S", "30"))
EDGE_CODE = os.getenv("EDGE_CODE", "edge-1")
EDGE_VERSION = "0.1.0"

# Umbrales por defecto. Se aplican a la sala que todavia no tiene los suyos:
# una sala recien descubierta nunca se queda sin vigilancia.
NOISE_LIMIT_DBA = float(os.getenv("NOISE_LIMIT_DBA", "65"))
NOISE_LIMIT_MINUTES = int(os.getenv("NOISE_LIMIT_MINUTES", "2"))
PPD_LIMIT_PCT = float(os.getenv("PPD_LIMIT_PCT", "20"))

# El montaje USB no tiene microfono: el potenciometro (ADC 0..4095) simula el
# ruido de la sala. Se convierte a dB con la misma escala lineal del firmware
# para que el ruido, sus umbrales y sus alertas funcionen. POT_AS_NOISE=false
# vuelve a enviar el minuto sin datos acusticos.
POT_AS_NOISE = os.getenv("POT_AS_NOISE", "true").strip().lower() not in ("0", "false", "no")
POT_NOISE_MIN_DB = float(os.getenv("POT_NOISE_MIN_DB", "30"))
POT_NOISE_MAX_DB = float(os.getenv("POT_NOISE_MAX_DB", "99.9"))

# Minutos normales CONSECUTIVOS que hacen falta para cerrar una alerta abierta.
# Sin la variable (None), cada sala cierra con la ventana de su umbral
# (sustained_minutes) o, si no tiene umbral propio, con NOISE_LIMIT_MINUTES.
# Con la variable, ese valor manda en todas las salas y reglas.
_close_minutes = os.getenv("ALERT_CLOSE_MINUTES", "").strip()
ALERT_CLOSE_MINUTES = int(_close_minutes) if _close_minutes else None

# Limite de temperatura que se le ordena al dispositivo cuando su sala no tiene
# umbral de temperatura propio, y rango que el firmware acepta (fuera de el
# ignora la orden). El valor por defecto es el de fabrica del firmware.
TEMP_LIMIT_DEFAULT_C = float(os.getenv("TEMP_LIMIT_DEFAULT_C", "25"))
TEMP_LIMIT_MIN_C = float(os.getenv("TEMP_LIMIT_MIN_C", "18"))
TEMP_LIMIT_MAX_C = float(os.getenv("TEMP_LIMIT_MAX_C", "30"))

# Asunciones del modelo de confort (ver comfort.ASSUMPTIONS)
CLO = float(os.getenv("CLO", "0.6"))
MET = float(os.getenv("MET", "1.2"))
AIR_VEL = float(os.getenv("AIR_VEL", "0.1"))

# --- MQTT: el salto ESP32 -> Edge ---------------------------------------
# El broker (Mosquitto) corre en la misma maquina que este Edge.
MQTT_ENABLED = os.getenv("MQTT_ENABLED", "true").lower() == "true"
MQTT_HOST = os.getenv("MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USERNAME = os.getenv("MQTT_USERNAME", "")
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", "")
MQTT_CLIENT_ID = os.getenv("MQTT_CLIENT_ID", "edge-api")
# El broker da por muerto al cliente si no oye nada en 1.5x este tiempo,
# y entonces ejecuta su testamento.
MQTT_KEEPALIVE_S = int(os.getenv("MQTT_KEEPALIVE_S", "30"))

MQTT_PREFIX = os.getenv("MQTT_PREFIX", "comfort")
SITE_CODE = os.getenv("SITE_CODE", "site-1")
