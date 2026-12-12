"""Execute one restricted cPanel maintenance operation from the Semaphore runner."""
import base64
import hashlib
import fcntl
import json
from datetime import datetime, timedelta, timezone
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

from mail_window import WAIT, received

op, host, port, host_key, collection, preview = sys.argv[1:]
vps_round = op == "fleet-vps-reboot"
fleet_round = vps_round or op == "fleet-reboot"
if fleet_round:
    op = "reboot"
automatic = op == "auto-update"
if automatic:
    op = "update"
install = op in ("update", "jetbackup")
if install:
    pins = json.loads(pathlib.Path(__file__).with_name("approved-targets.json").read_text())
    identity = hashlib.sha256(host.encode()).hexdigest()
    if identity not in pins.values() or automatic != (identity == pins["fresh"]):
        sys.exit("Destino o modalidad de actualización no habilitados")
    if not automatic and preview != "yes" and os.environ.get("SEMAPHORE_WORKFLOW_ID") != "1":
        sys.exit("La actualización requiere el workflow aprobado de cPanel")
    if not automatic and preview != "yes" and not re.fullmatch(r"[1-9][0-9]*", os.environ.get("SEMAPHORE_WORKFLOW_RUN_ID", "")):
        sys.exit("Falta el identificador de ejecución del workflow")
if preview not in ("yes", "no"):
    sys.exit("Modo de ejecución inválido")
city_reboot = op == "reboot" and host == "cloud.ciudad-muebles.com.ar"
if (automatic or vps_round) and not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host):
    sys.exit("Dominio de VPS inválido")
if not (install or city_reboot or vps_round) and (op not in ("update", "reboot") or not re.fullmatch(r"[a-z0-9-]+\.duplika\.com", host)):
    sys.exit("Destino u operación inválidos")
if not re.fullmatch(r"t[0-9]+_[a-z0-9_]+_logs", collection):
    sys.exit("Colección inválida")

def https():
    with urllib.request.urlopen("https://" + host + "/", timeout=12) as response:
        if not 200 <= response.status < 400:
            raise RuntimeError("HTTPS no disponible")

def fetch(query):
    auth = os.environ["BETTERSTACK_SQL_USER"] + ":" + os.environ["BETTERSTACK_SQL_PASSWORD"]
    req = urllib.request.Request("https://us-west-2a-connect.betterstackdata.com/", query.encode(),
        headers={"Authorization": "Basic " + base64.b64encode(auth.encode()).decode(), "Content-Type": "text/plain"})
    with urllib.request.urlopen(req, timeout=20) as response:
        return response.read(64)

def last_event():
    if op == "reboot" or automatic:
        table = collection[:-5] + "_metrics" if host == "cloud.ciudad-muebles.com.ar" or vps_round or automatic else collection
        metric_filter = " AND name = 'uptime'" if host == "cloud.ciudad-muebles.com.ar" or vps_round or automatic else ""
        query = ("SELECT toUnixTimestamp(max(dt)) FROM remote(" + table + ") "
                 "WHERE dt BETWEEN now() - INTERVAL 30 MINUTE AND now()" + metric_filter + " FORMAT TabSeparated")
    else:
        table = collection[:-5] + "_metrics"
        signals = ["uptime"]
        if host not in {"cloud.ciudad-muebles.com.ar", "cloud.distribuidorafresh.com.ar"}:
            signals.append("duplika_collector_heartbeat")
        timestamps = ", ".join("toUnixTimestamp(maxIf(dt, name = '" + n + "'))" for n in signals)
        query = ("SELECT least(" + timestamps + ", toUnixTimestamp(now())) FROM remote(" + table + ") "
                 "WHERE dt BETWEEN now() - INTERVAL 30 MINUTE AND now() AND metrics_count > 0 "
                 "AND name IN ('uptime','duplika_collector_heartbeat') FORMAT TabSeparated")
    return int(fetch(query).strip())

# All real reboots on the shared runner use the same persistent volume.
if op == "reboot" and preview == "no":
    state = pathlib.Path("/var/lib/semaphore/cpanel-reboot")
    state.mkdir(mode=0o700, exist_ok=True)
    lock = (state / "lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Otro reinicio está en curso")
    pending = state / "pending.json"
    if pending.exists():
        sys.exit("Hay un reinicio anterior sin recuperación confirmada. Revisar " + str(pending))

with tempfile.TemporaryDirectory() as tmp:
    key = pathlib.Path(tmp, "key")
    key.write_bytes(base64.b64decode(os.environ["CPANEL_OP_KEY"], validate=True))
    key.chmod(0o600)
    known = pathlib.Path(tmp, "known_hosts")
    known.write_text((host if port == "22" else "[" + host + "]:" + port) + " " + host_key + "\n")
    ssh = ["ssh", "-F", "/dev/null", "-T", "-i", str(key), "-p", port, "-o", "BatchMode=yes",
           "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=20",
           "-o", "ServerAliveCountMax=3", "-o", "StrictHostKeyChecking=yes", "-o",
           "GlobalKnownHostsFile=/dev/null", "-o", "UserKnownHostsFile=" + str(known),
           ("sem_update" if install else "sem_reboot") + "@" + host]
    def remote(cmd):
        return subprocess.run(ssh + [cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    def inspect(result):
        if result.returncode:
            print(result.stdout[-6000:], flush=True)
            sys.exit(result.returncode)
        return result.stdout
    def boot_info(output):
        found = re.search(r"^SALUD_OK ([a-f0-9-]{36}) (\d+)$", output, re.M)
        if not found:
            raise ValueError("Falta el identificador de arranque")
        return found.group(1), int(found.group(2))

    action = "check-reboot" if op == "reboot" and preview == "yes" else op

    # The host still enforces and consumes its dated one-time grant.
    # These slots only govern retries for the early-morning pilots.
    argentina = timezone(timedelta(hours=-3))
    started = datetime.now(argentina)
    opening = started.replace(hour=5, minute=0, second=0, microsecond=0)
    if fleet_round and action == "reboot":
        stamp = os.environ.get("CPANEL_ROUND_START", "")
        if not re.fullmatch(r"[0-9]{10}", stamp):
            sys.exit("Falta la ventana calculada por la ronda")
        opening = datetime.fromtimestamp(int(stamp), argentina)
    closing = opening + timedelta(minutes=30)
    retry_backup = (not fleet_round and (city_reboot or host == "benita.duplika.com") and action == "reboot"
                    and opening <= started < closing)
    slots = [opening + timedelta(minutes=m) for m in (10, 20, 25)]
    waited_for_mail = False
    while True:
        if retry_backup and datetime.now(argentina) >= closing:
            sys.exit("DIFERIDO: terminó la ventana de reinicio")
        health_status = inspect(remote("health"))
        old_boot, _ = boot_info(health_status)
        if automatic and f"MANTENIMIENTO_SIN_RESPALDO {host}" not in health_status.splitlines():
            sys.exit("Falta la autorización local de mantenimiento sin respaldo")
        if install and "ACTUALIZACION_CON_RESPALDO_V1" not in health_status.splitlines():
            sys.exit("El control local de actualización requiere verificar el respaldo diario")
        if fleet_round and "POLITICA_RESPALDO_V2" not in health_status.splitlines():
            sys.exit("Control local de respaldo pendiente")
        https()
        if last_event() < time.time() - 1200:
            sys.exit("Telemetría previa fuera del umbral de 20 minutos")
        if action == "reboot" and not (vps_round or city_reboot):
            # Do not create a pending marker or consume the local grant while waiting.
            if not opening <= datetime.now(argentina) < closing:
                sys.exit("DIFERIDO: fuera de la ventana de correo")
            if not received(host, collection, opening, fetch):
                check = inspect(remote("check-reboot"))
                states = [s for s in check.splitlines() if s in ("SIN_REINICIO", "APTO_PARA_REINICIO")]
                if len(states) != 1:
                    sys.exit("No se pudo confirmar la necesidad de reinicio")
                if states == ["SIN_REINICIO"]:
                    print("SIN_REINICIO")
                    sys.exit(0)
                # mail-window-rc3: the final publisher may start at minute 25.
                # Wait at most once, then recheck every prerequisite from scratch.
                remaining = (opening + timedelta(minutes=26) - datetime.now(argentina)).total_seconds()
                if fleet_round and not waited_for_mail and 0 < remaining <= 60:
                    waited_for_mail = True
                    time.sleep(remaining)
                    continue
                print(WAIT, flush=True)
                sys.exit(75)
        if install and preview == "yes":
            print("ACCESO_VERIFICADO", host, "· salud, HTTPS y telemetría")
            sys.exit(0)
        if retry_backup and datetime.now(argentina) >= closing:
            sys.exit("DIFERIDO: terminó la ventana de reinicio")
        if action == "reboot":
            if fleet_round and not opening <= datetime.now(argentina) < closing:
                sys.exit("DIFERIDO: fuera de la ventana de flota")
            # A killed runner or a broken SSH session must halt further reboots.
            with pending.open("x") as marker:
                json.dump({"host": host, "boot": old_boot}, marker)
                marker.flush()
                os.fsync(marker.fileno())
        command = action
        if install and not automatic and "SOLO_LOTE_APROBADO_V1" in health_status.splitlines():
            command = "approved-1:" + os.environ["SEMAPHORE_WORKFLOW_RUN_ID"] + ":" + action
        result = remote(command)
        if action == "reboot":
            deferred = result.returncode == 75 and any(line.startswith("DIFERIDO: ") for line in result.stdout.splitlines())
            if deferred or (result.returncode == 0 and "SIN_REINICIO" in result.stdout.splitlines()):
                pending.unlink()
            elif result.returncode == 0 and "REINICIO_PROGRAMADO" not in result.stdout.splitlines():
                sys.exit("Respuesta de reinicio indeterminada; revisar el servidor")

        busy = re.search(r"^DIFERIDO: JetBackup tiene trabajo activo o pendiente \(\d+\)$",
                         result.stdout, re.M)
        if not (retry_backup and result.returncode == 75 and busy):
            output = inspect(result)
            break
        now = datetime.now(argentina)
        next_slot = next((slot for slot in slots if slot > now), None)
        if next_slot is None:
            print(busy.group(), "Sin más intentos en esta ventana.", flush=True)
            sys.exit(0)
        print(busy.group(), "Próxima consulta:", next_slot.strftime("%H:%M Argentina"), flush=True)
        time.sleep((next_slot - now).total_seconds())

    print(output, flush=True)
    if "REINICIO_PROGRAMADO" in output.splitlines():
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            time.sleep(15)
            result = remote("health")
            if result.returncode == 0:
                new_boot, boot_time = boot_info(result.stdout)
                if new_boot != old_boot:
                    break
        else:
            sys.exit("No se confirmó un nuevo arranque con servicios activos")
        https()
        deadline = time.monotonic() + 1200
        while time.monotonic() < deadline:
            if last_event() > boot_time:
                break
            time.sleep(30)
        else:
            sys.exit("Falta un evento de Better Stack posterior al arranque")
        pending.unlink()
        print("REINICIO_VERIFICADO", new_boot, flush=True)
    elif install:
        if not {"ACTUALIZADO", "AL_DIA"}.intersection(output.splitlines()):
            sys.exit("El servidor no confirmó el resultado de la instalación")
        boot_info(inspect(remote("health")))
        https()
        if last_event() < time.time() - 1200:
            sys.exit("Telemetría posterior fuera del umbral")
