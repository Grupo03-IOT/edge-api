"""Lee el Serial Monitor original y entrega cada bloque completo al Edge local."""
import argparse
from collections import deque
import datetime
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import uuid

import requests


class SensorParser:
    """Un bloque solo es valido si contiene exactamente todas las lecturas."""
    def __init__(self):
        self.values = {}

    def feed(self, line):
        line = line.strip()
        if line.startswith("---"):
            self.values = {}
            return None
        if ":" not in line:
            return None
        label, value = (item.strip() for item in line.split(":", 1))
        try:
            if label in ("Temperatura", "Humedad", "Distancia"):
                match = re.fullmatch(r"(-?\d+(?:[.,]\d+)?)\s*(?:C|%|cm)?", value)
                if match is None and value not in ("Error", "Sin lectura"):
                    self.values = {}
                    return None
                number = float(match[1].replace(",", ".")) if match else None
                if number is not None and not math.isfinite(number):
                    number = None
                self.values[label] = number if label != "Distancia" or number is None or number >= 0 else None
            elif label == "Movimiento":
                if value not in ("SI", "NO"):
                    self.values = {}
                    return None
                self.values[label] = value == "SI"
            elif label == "Potenciometro":
                self.values[label] = int(value)
            elif label == "Botones":
                if not re.fullmatch(r"[01]\s*\|\s*[01]\s*\|\s*[01]", value):
                    self.values = {}
                    return None
                self.values[label] = [part.strip() == "1" for part in value.split("|")]
                if set(self.values) != {"Temperatura", "Humedad", "Movimiento", "Distancia", "Potenciometro", "Botones"}:
                    self.values = {}
                    return None
                v, self.values = self.values, {}
                if not 0 <= v["Potenciometro"] <= 4095:
                    return None
                return {"climate": {"temp_c": v["Temperatura"], "rh_pct": v["Humedad"]},
                        "sensors": {"movement": v["Movimiento"], "distance_cm": v["Distancia"],
                                    "potentiometer": v["Potenciometro"],
                                    **{f"button{i + 1}": pressed for i, pressed in enumerate(v["Botones"])}}}
        except ValueError:
            self.values = {}
        return None


# Colores ANSI para --echo: el semáforo del firmware se ve como una barra de color.
# Solo caracteres ASCII: la consola de Windows puede no tener los símbolos Unicode.
_ESC = "\x1b["
_RESET = _ESC + "0m"
_LED = {"VERDE": _ESC + "1;97;42m", "AMARILLO": _ESC + "1;30;43m", "ROJO": _ESC + "1;97;41m"}
_WORD = {"VERDE": _ESC + "1;32m", "AMARILLO": _ESC + "1;33m", "ROJO": _ESC + "1;31m"}


def colorize(line):
    """Pinta las líneas del semáforo, el detalle por parámetro y el buzzer."""
    match = re.match(r"LED (VERDE|AMARILLO|ROJO)\b", line)
    if match:
        return f"{_LED[match[1]]}   {line}   {_RESET}"
    if line.startswith("ESTADO: SIN DATOS"):
        return f"{_ESC}1;97;100m   {line}   {_RESET}"
    if line.startswith("Detalle:"):
        return re.sub(r"\b(VERDE|AMARILLO|ROJO)\b", lambda m: f"{_WORD[m[1]]}{m[1]}{_RESET}", line)
    if line.startswith("Buzzer"):
        return f"{_ESC}1;35m{line}{_RESET}"
    return line


def enable_colors():
    """Activa los códigos ANSI en la consola de Windows (sin efecto si no es una consola)."""
    if not sys.stdout.isatty():
        return False
    if os.name == "nt":
        os.system("")  # habilita el modo de terminal virtual de la consola
    return True


# Metricas del cloud que el ESP32 aplica en su semaforo y su buzzer.
DEVICE_METRICS = ("temp_c", "rh_pct", "laeq")


def config_line(items):
    """
    Linea CFG para el ESP32 con los umbrales de la sala, o None si no hay.

    Formato: "CFG temp_c=26:28 laeq=55:60" (advertencia:critico). Sin nivel
    critico se envia solo la advertencia y el firmware deduce el rojo.
    """
    parts = []
    for item in sorted(items, key=lambda t: t.get("metric", "")):
        metric, warn = item.get("metric"), item.get("warn_value")
        if metric not in DEVICE_METRICS or warn is None:
            continue
        critical = item.get("critical_value")
        value = f"{float(warn):g}" if critical is None else f"{float(warn):g}:{float(critical):g}"
        parts.append(f"{metric}={value}")
    return "CFG " + " ".join(parts) if parts else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="Puerto USB, por ejemplo COM5")
    parser.add_argument("--list-ports", action="store_true")
    parser.add_argument("--edge-url", default="http://127.0.0.1:5000/api/v1/telemetry")
    parser.add_argument("--room", default="sala-01")
    parser.add_argument("--device", default="esp32-sala-01")
    parser.add_argument("--window-s", type=int, choices=range(1, 61), default=2, metavar="1..60")
    parser.add_argument("--outbox", type=Path, default=Path("serial-outbox.json"),
                        help="Cola local persistente para reintentar si Edge se desconecta")
    parser.add_argument("--thresholds-every", type=int, default=30, metavar="S",
                        help="Cada cuantos segundos se piden al Edge los umbrales de la sala "
                             "para enviarlos al ESP32 (0 desactiva)")
    parser.add_argument("--echo", action="store_true",
                        help="Muestra cada linea del ESP32, como el Serial Monitor")
    args = parser.parse_args()
    colors = args.echo and enable_colors()
    try:
        import serial
        from serial.tools import list_ports
    except ImportError:
        parser.exit(1, "Falta pyserial. Ejecuta: python -m pip install -r requirements.txt\n")
    ports = list(list_ports.comports())
    if args.list_ports:
        for port in ports:
            print(f"{port.device}: {port.description}")
        if not ports:
            print("No hay puertos seriales. Conecta el ESP32 por USB.")
        return
    port = args.port or (ports[0].device if len(ports) == 1 else None)
    if not port:
        parser.error("indica --port COMx; usa --list-ports para consultar los puertos")

    # Cada lectura conserva identidad y fecha al reintentarse, incluso tras reiniciar.
    pending = deque()
    if args.outbox.exists():
        pending.extend(json.loads(args.outbox.read_text(encoding="utf-8")))

    def save():
        temporary = args.outbox.with_suffix(args.outbox.suffix + ".tmp")
        temporary.write_text(json.dumps(list(pending)), encoding="utf-8")
        # Windows puede bloquear el archivo un instante (antivirus, indexador).
        for attempt in range(5):
            try:
                temporary.replace(args.outbox)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1)

    boot_id, seq, next_retry, last_warning = str(uuid.uuid4()), 0, 0.0, 0.0
    # Umbrales del cloud hacia el ESP32: se piden al Edge y se escriben por USB
    # solo cuando cambian, o de nuevo si el ESP32 se reinicia.
    edge_base = args.edge_url.split("/api/")[0]
    thresholds_url = f"{edge_base}/api/v1/rooms/{args.room}/thresholds"
    next_thresholds, last_config = 0.0, None
    sensor_parser = SensorParser()
    print(f"USB {port} a 115200 -> {args.edge_url} | sala {args.room}", flush=True)
    print("Cierra Serial Monitor/Serial Plotter: el puerto solo admite un lector.", flush=True)
    try:
        # DTR/RTS se conectan al circuito de arranque del ESP32. Dejarlos
        # desactivados evita mantener ciertas placas en reset al abrir USB.
        connection = serial.Serial(baudrate=115200, timeout=0.25)
        connection.dtr = False
        connection.rts = False
        connection.port = port
        connection.open()
        with connection, requests.Session() as http:
            # Limita el tiempo HTTP para seguir vaciando el buffer serial cada 2 s.
            while True:
                line = connection.readline().decode("utf-8", errors="replace")
                if args.echo and line.strip():
                    print(colorize(line.rstrip()) if colors else line.rstrip(), flush=True)
                if "Prueba integral iniciada" in line:
                    # El ESP32 arranco con sus valores de fabrica: hay que reenviarlos.
                    last_config, next_thresholds = None, 0.0
                if args.thresholds_every > 0 and time.monotonic() >= next_thresholds:
                    next_thresholds = time.monotonic() + args.thresholds_every
                    try:
                        reply = http.get(thresholds_url, timeout=(0.4, 0.8))
                        reply.raise_for_status()
                        command = config_line(reply.json().get("thresholds", []))
                        if command and command != last_config:
                            connection.write((command + "\n").encode("ascii"))
                            last_config = command
                            print(f"Umbrales -> ESP32: {command}", flush=True)
                    except (requests.RequestException, ValueError) as exc:
                        if time.monotonic() - last_warning > 10:
                            print(f"Umbrales: no se pudieron consultar al Edge: {exc}",
                                  file=sys.stderr, flush=True)
                            last_warning = time.monotonic()
                data = sensor_parser.feed(line)
                if data:
                    seq += 1
                    pending.append({"device_id": args.device, "room_id": args.room,
                                    "boot_id": boot_id, "seq": seq,
                                    "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    "window_s": args.window_s, **data})
                    save()
                    print(f"USB #{seq}: {data['climate']} | {data['sensors']}", flush=True)
                if pending and time.monotonic() >= next_retry:
                    try:
                        reply = http.post(args.edge_url, json=pending[0], timeout=(0.4, 0.8))
                        if reply.status_code not in (200, 201):
                            raise RuntimeError(f"Edge HTTP {reply.status_code}: {reply.text[:300]}")
                        pending.popleft()
                        save()
                        next_retry = time.monotonic()
                    except (requests.RequestException, RuntimeError) as exc:
                        next_retry = time.monotonic() + 3
                        if time.monotonic() - last_warning > 10:
                            print(f"Pendientes {len(pending)} en {args.outbox}: {exc}", file=sys.stderr, flush=True)
                            last_warning = time.monotonic()
    except serial.SerialException as exc:
        parser.exit(1, f"No se pudo leer {port}: {exc}. Revisa USB y cierra Serial Monitor.\n")
    except KeyboardInterrupt:
        print(f"Puente detenido. Lecturas pendientes guardadas: {len(pending)}")


if __name__ == "__main__":
    main()
