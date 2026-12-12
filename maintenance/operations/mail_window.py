"""Read-only prerequisite for shared maintenance, candidate mail-window-rc2."""
from datetime import datetime, timezone
import re

WAIT = "DIFERIDO: falta el cierre de correo de la hora actual"


def closure_query(host, collection, opening):
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", host):
        raise ValueError("Invalid host")
    if not re.fullmatch(r"t[0-9]+_[a-z0-9_]+_logs", collection):
        raise ValueError("Invalid log collection")
    if opening.tzinfo is None or opening.utcoffset() is None:
        raise ValueError("Time zone required")
    hour = opening.astimezone(timezone.utc)
    if hour.minute or hour.second or hour.microsecond:
        raise ValueError("Expected UTC hour boundary")
    # A live collector or another host's event is not proof of this close.
    return (
        f"SELECT 1 FROM remote({collection}) "
        f"WHERE dt BETWEEN toDateTime({int(hour.timestamp())}, 'UTC') AND now() "
        "AND JSONExtractString(raw,'event_kind')='outbound_mail_hour' "
        f"AND JSONExtractString(raw,'host')='{host}' "
        f"AND JSONExtractString(raw,'window_end')='{hour.isoformat()}' "
        "LIMIT 1 FORMAT TabSeparated"
    )


def received(host, collection, opening, fetch):
    payload = fetch(closure_query(host, collection, opening))
    if payload == b"1\n":
        return True
    if payload == b"":
        return False
    raise ValueError("Respuesta de cobertura de correo inválida")
