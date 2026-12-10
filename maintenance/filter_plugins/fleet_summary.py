"""Summarize the restricted host audit without interpreting a missing signal as healthy."""
import re


def jetbackup_report(lines):
    # JetBackup RELEASE changelog, 2026-12-09 (JB5-Base #2810).
    # The cPanel integration has its own build, independent of Base.
    pattern = (r"^JetBackup - Base (\d+\.\d+\.\d+\.\d+)\s*\|\s*cPanel Panel "
               r"(\d+\.\d+\.\d+\.\d+)\s*\(Current Tier ([A-Za-z]+)\)")
    for line in lines:
        match = re.match(pattern, line, re.I)
        if match:
            base, panel, tier = match.groups()
            release = tuple(map(int, base.split(".")))
            cp = tuple(map(int, panel.split(".")))
            status = "Sin verificar"
            if release[:3] == cp[:3] == (5, 4, 2) and tier.upper() in ("RELEASE", "STABLE"):
                status = "Cumple referencia" if release[-1] >= 10 and cp[-1] >= 8 else "Pendiente"
            return f"{base} / cPanel {panel} / {tier.upper()} / {status}"
    return "Sin verificar"


def fleet_row(host, audit, telemetry, error):
    lines = (audit or {}).get("stdout_lines", [])
    packages = "Sin verificar"
    if "Paquetes al día" in lines:
        packages = "Al día"
    elif "Hay actualizaciones disponibles" in lines:
        packages = "Pendientes"
    reboot = next((s[9:] for s in lines if s.startswith("Reinicio: ")), "Sin verificar")
    version = next((s.split()[1] for s in lines if re.match(r"^vector \S+", s)), "")
    active = any(s.endswith(".service activo") for s in lines)
    return dict(servidor=host, paquetes=packages, reinicio=reboot,
                jetbackup=jetbackup_report(lines),
                vector=(version + " activo" if active and version else "Sin verificar"),
                telemetria=telemetry or "Sin verificar", error=error or "")


class FilterModule:
    def filters(self):
        return {"fleet_row": fleet_row}
