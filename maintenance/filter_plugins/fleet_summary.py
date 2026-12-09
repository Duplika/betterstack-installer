"""Summarize the restricted host audit without interpreting a missing signal as healthy."""
import re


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
                vector=(version + " activo" if active and version else "Sin verificar"),
                telemetria=telemetry or "Sin verificar", error=error or "")


class FilterModule:
    def filters(self):
        return {"fleet_row": fleet_row}
