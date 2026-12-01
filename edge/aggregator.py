"""
Agregacion por minuto + cola de subida al cloud.

Corre en un hilo aparte del API. Cada AGG_INTERVAL_S:
  1. busca minutos completos sin agregar y los agrega
  2. evalua reglas de alerta
  3. intenta subir al cloud lo que este pendiente (minutos y alertas)
  4. purga lotes crudos vencidos
"""
import datetime
import json
import threading
import time

import requests
from peewee import fn

import config
import events
import thresholds
from acoustics import leq, merge_hists, percentile_level, leq_from_hist
from comfort import pmv_ppd, verdict, ASSUMPTIONS
from models import Alert, Device, ForecastEvent, MinuteAggregate, RawBatch, TelemetryBatch, db
from telemetry import aggregate_values as telemetry_values, latest_sensors


def minute_key_of(dt):
    return dt.strftime("%Y-%m-%dT%H:%M")


def aggregate_pending():
    """
    Agrega todo minuto que ya cerro y todavia no tiene registro.

    Un minuto se considera cerrado cuando se cumple UNA de dos condiciones:

      a) ya llegaron datos de un minuto POSTERIOR para esa sala (marca de agua)
      b) ese minuto quedo atras segun el reloj del Edge

    La (a) es la que manda. Depender solo del reloj de pared rompe en cuanto el
    reloj del dispositivo no coincide con el del Edge -- que es justo lo que
    pasa con el simulador acelerado, y lo que pasara en produccion si un ESP32
    arranca antes de sincronizar por NTP.
    """
    now_key = minute_key_of(datetime.datetime.utcnow())

    # marca de agua por sala: el ultimo minuto del que hemos visto datos
    watermarks = {
        row.room_id: row.max_key
        for row in (RawBatch
                    .select(RawBatch.room_id,
                            fn.MAX(RawBatch.minute_key).alias("max_key"))
                    .group_by(RawBatch.room_id))
    }

    keys = {(row.room_id, row.minute_key) for row in RawBatch.select(
        RawBatch.room_id, RawBatch.minute_key).distinct()}
    keys.update((row.room_id, row.minute_key) for row in TelemetryBatch.select(
        TelemetryBatch.room_id, TelemetryBatch.minute_key).distinct())
    for room_id, minute_key in keys:
        watermarks[room_id] = max(watermarks.get(room_id, ""), minute_key)

    processed = []
    for room_id, minute_key in sorted(keys):
        closed = (minute_key < watermarks.get(room_id, "")
                  or minute_key < now_key)
        if not closed:
            continue
        exists = MinuteAggregate.get_or_none(
            (MinuteAggregate.room_id == room_id)
            & (MinuteAggregate.minute_key == minute_key))
        if exists and not exists.dirty:
            continue
        try:
            result = aggregate_minute(room_id, minute_key)
        except Exception as exc:
            events.record("minute.failed", room_id, minute_key,
                          cause="{}: {}".format(type(exc).__name__, exc))
            raise
        if result:
            processed.append((room_id, minute_key))
    # El exito se registra al final: si un minuto falla, la transaccion deshace
    # tambien los anteriores y no deben figurar como procesados.
    for room_id, minute_key in processed:
        events.record("minute.processed", room_id, minute_key)
    return len(processed)


def aggregate_minute(room_id, minute_key):
    batches = list(RawBatch
                   .select()
                   .where((RawBatch.room_id == room_id)
                          & (RawBatch.minute_key == minute_key))
                   .order_by(RawBatch.ts))
    if not batches:
        values = telemetry_values(room_id, minute_key)
        return _save_aggregate(values) if values else None

    # --- acustica ---
    # Leq del minuto = energetico sobre TODOS los valores de 1 s. Nunca la media
    # aritmetica de los Leq de cada lote.
    all_1s = []
    for b in batches:
        all_1s.extend(b.laeq_1s)
    hist = merge_hists([b.hist for b in batches])

    laeq = leq(all_1s) if all_1s else leq_from_hist(hist)

    # --- clima: aqui SI es media aritmetica, la temperatura no es logaritmica ---
    temp = sum(b.temp_c for b in batches) / len(batches)
    rh = sum(b.rh_pct for b in batches) / len(batches)

    pmv, ppd = pmv_ppd(temp, rh, vel=config.AIR_VEL, met=config.MET, clo=config.CLO)

    # --- ocupacion ---
    occupied_s = sum(b.occupied_s for b in batches)
    expected_s = len(batches) * 10.0
    occupied_pct = 100.0 * occupied_s / expected_s if expected_s else 0.0

    forecast = (ForecastEvent
                .select()
                .where((ForecastEvent.room_id == room_id)
                       & (ForecastEvent.minute_key == minute_key))
                .order_by(ForecastEvent.generated_at.desc())
                .first())

    values = dict(
        room_id=room_id,
        minute_key=minute_key,
        ts=datetime.datetime.strptime(minute_key, "%Y-%m-%dT%H:%M"),
        laeq=round(laeq, 1) if laeq is not None else None,
        l10=percentile_level(hist, 10),
        l50=percentile_level(hist, 50),
        l90=percentile_level(hist, 90),
        lmax=round(max(b.lmax for b in batches), 1),
        lmin=round(min(b.lmin for b in batches), 1),
        temp_c=round(temp, 2),
        rh_pct=round(rh, 1),
        pmv=pmv,
        ppd=ppd,
        thermal_verdict=verdict(pmv),
        occupied_pct=round(occupied_pct, 1),
        transitions=sum(b.transitions for b in batches),
        batches=len(batches),
        expected=6,
        forecast_probability=forecast.probability if forecast else None,
        forecast_horizon_min=forecast.horizon_min if forecast else None,
        forecast_temperature_limit_c=forecast.temperature_limit_c if forecast else None,
        forecast_model_version=forecast.model_version if forecast else None,
        forecast_generated_at=forecast.generated_at if forecast else None,
        sensors_json=latest_sensors(room_id, minute_key),
    )
    return _save_aggregate(values)


def _save_aggregate(values):
    room_id, minute_key = values["room_id"], values["minute_key"]
    agg = MinuteAggregate.get_or_none(
        (MinuteAggregate.room_id == room_id)
        & (MinuteAggregate.minute_key == minute_key))
    if agg is None:
        agg = MinuteAggregate.create(**values)
    else:
        for name, value in values.items():
            setattr(agg, name, value)
        agg.revision += 1
        agg.dirty = False
        agg.uploaded = False
        agg.save()
    # Una correccion historica no debe abrir/cerrar alertas como si fuera actual.
    latest = (MinuteAggregate.select().where(MinuteAggregate.room_id == room_id)
              .order_by(MinuteAggregate.ts.desc()).first())
    evaluate_rules(latest)
    return agg


def evaluate_rules(agg):
    """Alertas locales. Se resuelven en el Edge para responder sin internet."""
    _rule_sustained_noise(agg)
    _rule_discomfort(agg)
    _rule_high_humidity(agg)


def _rule_sustained_noise(agg):
    """
    Ruido por encima del limite durante varios minutos seguidos.

    Lo de "seguidos" no es prudencia tecnica: un portazo son 75 dB durante medio
    segundo y no es un problema de nadie. Lo que molesta es el ruido sostenido.
    Se cierra con la misma exigencia: tantos minutos normales consecutivos como
    pide la apertura en esa sala (ver _close_window).
    """
    limite, minutos = _limit(agg.room_id, "laeq",
                             config.NOISE_LIMIT_DBA, config.NOISE_LIMIT_MINUTES)
    recent = _recent_consecutive(agg, minutos)
    over = (len(recent) >= minutos
            and all(m.laeq is not None and m.laeq > limite for m in recent))
    closing = _close_window(agg, minutos,
                            lambda m: m.laeq is not None and m.laeq <= limite)
    _toggle(agg, "sustained_noise", over,
            "Noise above {:.0f} dBA for {} min".format(limite, minutos),
            agg.laeq, closing)


def _rule_discomfort(agg):
    # La apertura es inmediata; minutos solo fija la ventana de cierre.
    limite, minutos = _limit(agg.room_id, "ppd",
                             config.PPD_LIMIT_PCT, config.NOISE_LIMIT_MINUTES)
    over = agg.ppd is not None and agg.ppd > limite
    closing = _close_window(agg, minutos,
                            lambda m: m.ppd is not None and m.ppd <= limite)
    _toggle(agg, "thermal_discomfort", over,
            "Thermal discomfort: PPD {:.0f}% ({})".format(
                agg.ppd or 0, agg.thermal_verdict),
            agg.ppd, closing)


def _rule_high_humidity(agg):
    """
    Humedad por encima del limite durante varios minutos seguidos.

    Solo se vigila si el administrador configuro un umbral de humedad: sin el,
    el Edge no inventa un limite propio y la sala no abre alertas de humedad.
    """
    t = thresholds.for_room(agg.room_id, "rh_pct")
    if t is None:
        return
    limite, minutos = t.warn_value, max(1, t.sustained_minutes)
    recent = _recent_consecutive(agg, minutos)
    over = (len(recent) >= minutos
            and all(m.rh_pct is not None and m.rh_pct > limite for m in recent))
    closing = _close_window(agg, minutos,
                            lambda m: m.rh_pct is not None and m.rh_pct <= limite)
    _toggle(agg, "high_humidity", over,
            "Humidity above {:.0f}% for {} min".format(limite, minutos),
            agg.rh_pct, closing)


def _recent_consecutive(agg, n):
    """Hasta n minutos que terminan en agg, cortando en el primer hueco."""
    rows = list(MinuteAggregate
                .select()
                .where((MinuteAggregate.room_id == agg.room_id)
                       & (MinuteAggregate.ts <= agg.ts))
                .order_by(MinuteAggregate.ts.desc())
                .limit(n))
    out = rows[:1]
    for row in rows[1:]:
        if (out[-1].ts - row.ts).total_seconds() != 60:
            break
        out.append(row)
    return out


def _close_window(agg, minutes, is_normal):
    """
    Fin del ultimo minuto de la ventana normal, o None si la ventana no esta
    completa: `minutes` minutos consecutivos, todos normales. ALERT_CLOSE_MINUTES,
    si esta definida, sustituye a `minutes`.
    """
    if config.ALERT_CLOSE_MINUTES is not None:
        minutes = config.ALERT_CLOSE_MINUTES
    n = max(1, minutes)
    window = _recent_consecutive(agg, n)
    if len(window) < n or not all(is_normal(m) for m in window):
        return None
    return agg.ts + datetime.timedelta(minutes=1)


def _limit(room_id, metric, por_defecto, minutos_por_defecto):
    """
    El umbral configurado para esa sala, o el valor por defecto.

    Una sala recien auto-registrada todavia no esta clasificada y no tiene
    umbral propio. Sigue vigilada con la regla generica: dejar de vigilarla
    hasta que alguien la clasifique seria el peor comportamiento posible.
    """
    t = thresholds.for_room(room_id, metric)
    if t is None:
        return por_defecto, minutos_por_defecto
    return t.warn_value, max(1, t.sustained_minutes)


_NOW = object()


def _toggle(agg, rule, condition, message, value, close_at=_NOW):
    """
    Abre la alerta si no estaba abierta; la cierra cuando deja de cumplirse.

    La condicion en falso no basta para cerrar: el llamador entrega close_at
    (fin del ultimo minuto de la ventana normal) cuando la ventana esta completa.
    close_at=None significa ventana incompleta: la alerta sigue abierta. Sin
    close_at (llamada directa) se cierra de inmediato con la hora actual.
    """
    open_alert = Alert.get_or_none(
        (Alert.room_id == agg.room_id) & (Alert.rule == rule)
        & (Alert.closed_at.is_null(True)))
    if condition and not open_alert:
        Alert.create(room_id=agg.room_id, rule=rule, message=message, value=value)
    elif not condition and open_alert:
        if close_at is _NOW:
            close_at = datetime.datetime.utcnow()
        if close_at is not None:
            # opened_at es hora del Edge y close_at hora de la medicion. Con
            # atraso o reloj desviado el cierre quedaria antes de la apertura,
            # y el Cloud rechaza esa alerta para siempre.
            if open_alert.opened_at:
                close_at = max(close_at, open_alert.opened_at)
            open_alert.closed_at = close_at
            open_alert.save()


# ---------------------------------------------------------------- cloud ----

def _device_state(room_id):
    """
    Estado del modulo que reporta por esta sala, para que el cloud pueda saber
    si un sensor se cayo.

    El cloud NO puede deducir lotes perdidos por su cuenta: solo ve un resumen
    por minuto, no la secuencia completa. Por eso el Edge -- que si la ve --
    manda la cuenta ya hecha y el cloud la refleja tal cual.
    """
    device = (Device
              .select()
              .where(Device.room_id == room_id)
              .order_by(Device.last_seen.desc())
              .first())
    if not device:
        return None
    return {
        "code": device.device_id,
        "fw_version": device.fw_version,
        "last_seq": device.last_seq,
        "lost_batches": device.lost_batches,
        "last_seen": (device.last_seen.strftime("%Y-%m-%dT%H:%M:%SZ")
                      if device.last_seen else None),
    }


def to_cloud_payload(agg):
    """Contrato Edge -> Cloud. Esto es lo que debe aceptar el Spring Boot."""
    payload = {
        "room_id": agg.room_id,
        "device": _device_state(agg.room_id),
        "ts": agg.ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "period_s": 60,
        "acoustic": {
            "laeq": agg.laeq, "l10": agg.l10, "l50": agg.l50,
            "l90": agg.l90, "lmax": agg.lmax, "lmin": agg.lmin,
        },
        "climate": {"temp_c": agg.temp_c, "rh_pct": agg.rh_pct},
        "comfort": {
            "pmv": agg.pmv, "ppd": agg.ppd, "verdict": agg.thermal_verdict,
            "assumptions": ASSUMPTIONS,
        },
        "occupancy": {
            "occupied_pct": agg.occupied_pct,
            "transitions": agg.transitions,
        },
        "quality": {"batches": agg.batches, "expected": agg.expected},
    }
    if agg.forecast_probability is not None:
        payload["forecast"] = {
            "probability": agg.forecast_probability,
            "horizon_min": agg.forecast_horizon_min,
            "temperature_limit_c": agg.forecast_temperature_limit_c,
            "model_version": agg.forecast_model_version,
            "generated_at": agg.forecast_generated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    if agg.sensors_json:
        payload["sensors"] = json.loads(agg.sensors_json)
    return payload


def upload_pending():
    """
    Sube al cloud lo pendiente. Si falla, NO se pierde: queda uploaded=False
    y se reintenta en la siguiente vuelta. Esa cola es la resiliencia ante
    caidas de internet.
    """
    pending = list(MinuteAggregate
                   .select()
                   .where((MinuteAggregate.uploaded == False)  # noqa: E712
                          & (MinuteAggregate.dirty == False))  # noqa: E712
                   .order_by(MinuteAggregate.ts)
                   .limit(config.UPLOAD_BATCH))
    if not pending:
        return 0, 0

    payload = {"site_code": config.SITE_CODE,
               "readings": [to_cloud_payload(a) for a in pending]}
    headers = {"Content-Type": "application/json"}
    if config.CLOUD_API_KEY:
        headers["X-API-Key"] = config.CLOUD_API_KEY

    try:
        r = requests.post(config.CLOUD_URL, json=payload,
                          headers=headers, timeout=config.CLOUD_TIMEOUT)
        if 200 <= r.status_code < 300:
            with db.atomic("IMMEDIATE"):
                for agg in pending:
                    # Durante la llamada HTTP puede haber llegado otro lote.
                    # Solo confirmar la revision que efectivamente se envio.
                    MinuteAggregate.update(uploaded=True).where(
                        (MinuteAggregate.id == agg.id)
                        & (MinuteAggregate.revision == agg.revision)
                        & (MinuteAggregate.dirty == False)).execute()  # noqa: E712
            return len(pending), 0
        raise RuntimeError("HTTP {}".format(r.status_code))
    except Exception:
        with db.atomic("IMMEDIATE"):
            MinuteAggregate.update(
                upload_attempts=MinuteAggregate.upload_attempts + 1
            ).where(MinuteAggregate.id.in_([a.id for a in pending])).execute()
        return 0, len(pending)


# --------------------------------------------------------------- alertas ----

# Rechazos del Cloud que reintentar no arregla: la alerta se marca fallida y sale
# de la cola. 404 de sala desconocida y cualquier 400 (lote vacio, severidad o
# regla invalidas, cierre anterior a la apertura). Un 404 con otro codigo, un
# 401/403 o un 5xx si se reintentan: son configuracion o caidas, no la alerta.
ROOM_NOT_FOUND = "MONITORING_ROOM_NOT_FOUND"


def _is_permanent(status, code):
    return status == 400 or (status == 404 and code == ROOM_NOT_FOUND)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def alert_event(alert):
    """Contrato Edge -> Cloud de POST /api/v1/alerts/events, un evento."""
    return {
        "source_key": alert.source_key,
        "room_id": alert.room_id,
        "rule": alert.rule,
        "severity": alert.severity,
        "message": alert.message,
        "value": alert.value,
        "opened_at": _iso(alert.opened_at),
        "closed_at": _iso(alert.closed_at),
    }


def pending_alerts_query():
    """Alertas que el Cloud aun no conoce, o cuyo cierre aun no conoce."""
    return (Alert.select()
            .where(Alert.upload_error.is_null(True)
                   & ((Alert.uploaded == False)  # noqa: E712
                      | (Alert.closed_at.is_null(False)
                         & (Alert.closure_uploaded == False))))  # noqa: E712
            .order_by(Alert.id))


def upload_alerts():
    """
    Sube las alertas abiertas y cerradas que el Cloud no tiene.

    Mismo patron que upload_pending: si la red falla o el Cloud no responde 2xx,
    nada se marca y la siguiente vuelta lo reintenta. Reenviar es seguro porque
    el Cloud usa source_key como clave de idempotencia: un evento repetido
    actualiza, no duplica.

    Devuelve (subidas, en_cola, fallidas).
    """
    pending = list(pending_alerts_query().limit(config.UPLOAD_BATCH))
    if not pending:
        return 0, 0, 0
    return _send_alerts(pending)


def _send_alerts(alerts):
    events = [alert_event(a) for a in alerts]
    headers = {"Content-Type": "application/json"}
    if config.CLOUD_API_KEY:
        headers["X-API-Key"] = config.CLOUD_API_KEY
    try:
        r = requests.post(config.ALERTS_URL,
                          json={"site_code": config.SITE_CODE, "events": events},
                          headers=headers, timeout=config.CLOUD_TIMEOUT)
    except Exception:
        return 0, len(alerts), 0

    if 200 <= r.status_code < 300:
        _mark_uploaded(list(zip(alerts, events)))
        return len(alerts), 0, 0

    code = _json_or_empty(r).get("code") or "HTTP_{}".format(r.status_code)
    if not _is_permanent(r.status_code, code):
        return 0, len(alerts), 0
    if len(alerts) == 1:
        _mark_failed(alerts[0], code)
        return 0, 0, 1
    # El Cloud rechaza el lote ENTERO sin decir que evento fallo (no guarda
    # nada). Se manda uno por uno: el culpable queda fallido y el resto sube.
    totals = [0, 0, 0]
    for alert in alerts:
        for i, n in enumerate(_send_alerts([alert])):
            totals[i] += n
    return tuple(totals)


def _json_or_empty(response):
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _mark_uploaded(sent):
    """
    Confirma lo enviado. El cierre solo se confirma si el evento ya lo llevaba:
    una alerta que se cerro durante la llamada HTTP sigue en la cola.
    """
    with db.atomic("IMMEDIATE"):
        for alert, event in sent:
            changes = {Alert.uploaded: True}
            if event["closed_at"] is not None:
                changes[Alert.closure_uploaded] = True
            Alert.update(changes).where(Alert.id == alert.id).execute()


def _mark_failed(alert, code):
    with db.atomic("IMMEDIATE"):
        Alert.update(upload_error=str(code)[:120]).where(
            Alert.id == alert.id).execute()


def purge_old_raw():
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(
        days=config.RAW_RETENTION_DAYS)
    return (RawBatch.delete().where(RawBatch.received_at < cutoff).execute()
            + TelemetryBatch.delete().where(TelemetryBatch.received_at < cutoff).execute())


# ----------------------------------------------------------------- loop ----

def worker(stop_event, log=print):
    last_purge = [time.monotonic()]
    while not stop_event.is_set():
        try:
            with db.connection_context():
                # IMMEDIATE y no la transaccion normal: una que empieza leyendo
                # y luego escribe NO espera su turno --falla en el acto si otro
                # escribio mientras tanto, por mucho busy_timeout que haya--.
                # Pidiendo el lock de escritura desde el principio, si esta
                # ocupado se espera en vez de reventar.
                with db.atomic("IMMEDIATE"):
                    made = aggregate_pending()

                # La subida va FUERA de la transaccion: dentro tendria el lock
                # tomado durante una llamada de red.
                sent, queued = upload_pending()
                if made or sent or queued:
                    log("[agg] +{} minutos | subidos {} | en cola {}".format(
                        made, sent, queued))
                a_sent, a_queued, a_failed = upload_alerts()
                if a_sent or a_queued or a_failed:
                    log("[alertas] subidas {} | en cola {} | rechazadas {}".format(
                        a_sent, a_queued, a_failed))

                # La purga es retencion de 14 dias, no trabajo de cada ciclo:
                # borrar por fecha bloquea la escritura, y hacerlo seis veces
                # por minuto dejaba fuera al resto de hilos.
                if time.monotonic() - last_purge[0] > config.PURGE_INTERVAL_S:
                    last_purge[0] = time.monotonic()
                    with db.atomic("IMMEDIATE"):
                        borrados = purge_old_raw()
                    if borrados:
                        log("[agg] purgados {} lotes crudos".format(borrados))
        except Exception as exc:                       # el hilo no debe morir
            log("[agg] error: {}".format(exc))
        stop_event.wait(config.AGG_INTERVAL_S)


def start(log=print):
    stop_event = threading.Event()
    t = threading.Thread(target=worker, args=(stop_event, log), daemon=True)
    t.start()
    return stop_event, t
