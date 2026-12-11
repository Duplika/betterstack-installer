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


def jetapps_update(lines):
    fields = {}
    for line in lines:
        if line.startswith("JetApps "):
            key, sep, value = line[8:].partition(": ")
            if not sep or key in fields:
                return "Sin verificar"
            fields[key] = value.strip()
    if fields.get("Package") != "jetbackup5-cpanel":
        return "Sin verificar"
    tier = fields.get("Current Tier", "")
    version = r"\d+(?:\.\d+){3}"
    installed = re.fullmatch(f"({version})(?:-[0-9A-Za-z._]+)?", fields.get("Installed Version", ""))
    offers = re.findall(rf"(?:^|\s){re.escape(tier)}[-=]({version})(?=\s|$)", fields.get("Available Tiers", ""))
    if not tier.isalpha() or not installed or len(offers) != 1:
        return "Sin verificar"
    current = tuple(map(int, installed[1].split(".")))
    available = tuple(map(int, offers[0].split(".")))
    if current < available:
        return f"Disponible {offers[0]} ({tier})"
    if current == available:
        return f"Al día {offers[0]} ({tier})"
    return f"Sin verificar (instalada superior a {offers[0]} en {tier})"


def fleet_row(host, audit, telemetry, error, backup_contract=""):
    lines = (audit or {}).get("stdout_lines", [])
    packages = "Sin verificar"
    if "Paquetes al día" in lines:
        packages = "Al día"
    elif "Hay actualizaciones disponibles" in lines:
        packages = "Pendientes"
    reboot = next((s[9:] for s in lines if s.startswith("Reinicio: ")), "Sin verificar")
    version = next((s.split()[1] for s in lines if re.match(r"^vector \S+", s)), "")
    active = any(s.endswith(".service activo") for s in lines)
    backup = jetbackup_report(lines)
    offer = jetapps_update(lines)
    if backup_contract == "none" and not error and not any(
        line.startswith(("JetBackup - Base ", "JetApps ")) for line in lines
    ):
        backup = "Sin respaldo contratado"
        offer = "No aplica"
    return dict(servidor=host, paquetes=packages, reinicio=reboot,
                jetbackup=backup, jetbackup_actualizacion=offer,
                vector=(version + " activo" if active and version else "Sin verificar"),
                telemetria=telemetry or "Sin verificar", error=error or "")


class FilterModule:
    def filters(self):
        return {"fleet_row": fleet_row}
