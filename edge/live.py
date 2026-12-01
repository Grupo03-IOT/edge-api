"""
Muestras en vivo: la ultima lectura de cada sala, enviada al cloud cada LIVE_S segundos.

Los minutos agregados tardan hasta un minuto en subir porque se cierran al terminar.
Para que la pagina muestre el valor actual, este hilo envia aparte la ultima muestra
del puente USB de cada sala. Solo vive en memoria: si se pierde una, la siguiente la
reemplaza, y los historicos, las alertas y los reportes siguen saliendo de los minutos.
"""
import datetime
import threading

import requests

import config

_lock = threading.Lock()
_latest = {}   # sala -> muestra mas reciente
_sent = {}     # sala -> ts de la ultima muestra enviada


def _round(value, digits=1):
    return None if value is None else round(float(value), digits)


def record_telemetry(body, ts):
    """Guarda la muestra del puente USB si es mas reciente que la que habia para su sala."""
    from telemetry import potentiometer_db

    climate, sensors = body.get("climate") or {}, body.get("sensors") or {}
    adc = sensors.get("potentiometer")
    sample = {
        "room_code": body["room_id"],
        "ts": ts,
        "laeq": _round(potentiometer_db(adc)) if config.POT_AS_NOISE and adc is not None else None,
        "temp_c": _round(climate.get("temp_c")),
        "rh_pct": _round(climate.get("rh_pct")),
        "movement": sensors.get("movement"),
        "distance_cm": _round(sensors.get("distance_cm"), 2),
    }
    with _lock:
        current = _latest.get(sample["room_code"])
        if current is None or ts >= current["ts"]:
            _latest[sample["room_code"]] = sample


def pending(now=None):
    """Muestras que aun no se enviaron y no son viejas (un puente parado no debe parecer en vivo)."""
    now = now or datetime.datetime.utcnow()
    limit = datetime.timedelta(seconds=config.LIVE_MAX_AGE_S)
    with _lock:
        return [dict(sample) for room, sample in _latest.items()
                if _sent.get(room) != sample["ts"] and now - sample["ts"] <= limit]


def send(log=print, now=None):
    samples = pending(now)
    if not samples:
        return 0
    headers = {"X-API-Key": config.CLOUD_API_KEY} if config.CLOUD_API_KEY else {}
    body = {"site_code": config.SITE_CODE, "samples": [
        {**sample, "ts": sample["ts"].strftime("%Y-%m-%dT%H:%M:%SZ")} for sample in samples]}
    try:
        r = requests.post(config.LIVE_URL, json=body, headers=headers, timeout=config.CLOUD_TIMEOUT)
        r.raise_for_status()
    except Exception as ex:
        log("En vivo: no se pudo enviar ({})".format(ex))
        return 0
    with _lock:
        for sample in samples:
            _sent[sample["room_code"]] = sample["ts"]
    return len(samples)


def _worker(stop_event, log):
    while not stop_event.is_set():
        send(log)
        stop_event.wait(config.LIVE_S)


def start(log=print):
    stop_event = threading.Event()
    t = threading.Thread(target=_worker, args=(stop_event, log), daemon=True)
    t.start()
    return stop_event, t


def reset():
    """Solo para pruebas."""
    with _lock:
        _latest.clear()
        _sent.clear()
