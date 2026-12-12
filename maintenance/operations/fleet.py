"""One daily cPanel reboot round, with explicit per-host enrollment."""
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from zoneinfo import ZoneInfo
from pathlib import Path
import subprocess
import sys
import time

from mail_window import WAIT

ARGENTINA = timezone(timedelta(hours=-3))
SLOTS = (0, 10, 20, 25)


def execute(hosts, simulate, now=lambda: datetime.now(ARGENTINA), sleep=time.sleep, run=subprocess.run):
    unique = {h["host"] for h in hosts}
    if len(unique) != len(hosts):
        raise ValueError("Destino duplicado")
    moment = now()
    windows = {}
    for h in hosts:
        zone = h.get("zone", "America/Argentina/Buenos_Aires")
        hour = h.get("hour", 5)
        if zone not in {"America/Argentina/Buenos_Aires", "Europe/Madrid"} or type(hour) is not int or not 0 <= hour <= 23:
            raise ValueError("Ventana de mantenimiento inválida")
        start = moment.astimezone(ZoneInfo(zone)).replace(hour=hour, minute=0, second=0, microsecond=0)
        if simulate or start <= moment < start + timedelta(minutes=30):
            windows[h["host"]] = start
    hosts = [h for h in hosts if h["host"] in windows]
    if not hosts:
        print("Fuera de las ventanas configuradas")
        return
    start = windows[hosts[0]["host"]]
    end = start + timedelta(minutes=30)
    today = start.date().isoformat()
    queue = sorted(hosts, key=lambda h: (h.get("priority_date") != today, h["host"]))
    incomplete = []
    retry = []
    for slot in SLOTS:
        if slot:
            if simulate or not retry:
                break
            at = start + timedelta(minutes=slot)
            if now() >= at:
                continue
            sleep((at - now()).total_seconds())
            queue, retry = retry, []
        for host in queue:
            if not simulate and now() >= end:
                print("Ventana cerrada. Los pendientes se revisan mañana.")
                return
            name = host["host"]
            if not host["enrolled"]:
                print(name, "SIN HABILITAR", flush=True)
                continue
            real = not simulate and host.get("real") is True
            day = host.get("only_date")
            if real and day and day != today:
                print(name, "FUERA DE FECHA", flush=True)
                continue
            args = [sys.executable, str(Path(__file__).with_name("run.py")), "fleet-vps-reboot" if host.get("vps") is True else "fleet-reboot",
                    name, str(host["port"]), host["key"], host["collection"], "no" if real else "yes"]
            window = windows[name]
            env = dict(os.environ, CPANEL_ROUND_START=str(int(window.timestamp())))
            result = run(args, capture_output=True, text=True, env=env)
            print(name, result.stdout, result.stderr, flush=True)
            if result.returncode == 75:
                expected_defer = (
                    "DIFERIDO: JetBackup tiene trabajo activo o pendiente",
                    "DIFERIDO: el respaldo diario aún no terminó hoy",
                    "DIFERIDO: otra tarea de mantenimiento",
                    "DIFERIDO: actualización de cPanel",
                    "DIFERIDO: yum en ejecución", "DIFERIDO: dnf en ejecución",
                    "DIFERIDO: rpm en ejecución", "DIFERIDO: upcp en ejecución",
                )
                if simulate and not any(reason in result.stdout for reason in expected_defer):
                    incomplete.append(name)
                    print(name, "SIN VERIFICAR", flush=True)
                if real and any(reason in result.stdout for reason in (
                    WAIT,
                    "DIFERIDO: JetBackup tiene trabajo activo o pendiente",
                    "DIFERIDO: el respaldo diario aún no terminó hoy",
                )):
                    retry.append(host)
                continue
            if result.returncode:
                if simulate:
                    incomplete.append(name)
                    print(name, "SIN VERIFICAR", flush=True)
                    continue
                raise RuntimeError("Ronda detenida. Revisar " + name)
    if incomplete:
        raise RuntimeError("Simulación incompleta: " + ", ".join(incomplete))
    for host in retry:
        print(host["host"], "DIFERIDO hasta la siguiente ventana")


if __name__ == "__main__":
    if sys.argv[1:] not in (["simulate"], ["apply"]):
        raise SystemExit("Modo inválido")
    if sys.argv[1] == "apply":
        directory = Path("/var/lib/semaphore/cpanel-reboot")
        directory.mkdir(mode=0o700, exist_ok=True)
        lock = (directory / "round.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    execute(json.load(sys.stdin), sys.argv[1] == "simulate")
