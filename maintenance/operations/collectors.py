"""Read-only fleet snapshot. No SSH, packages or access to tenant logs in the runner."""
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import sys
import time
import urllib.request

IDENTITY = """SELECT toUnixTimestamp(dt) AS seen,
JSONExtractString(raw,'agent_version') AS ver, JSONExtractString(raw,'monitoring_policy') AS policy,
JSONExtractString(raw,'pipeline_variant') AS profile,
JSONExtractRaw(raw,'collector_healthy') AS healthy,
JSONExtractRaw(raw,'services_healthy') AS services, JSONExtractRaw(raw,'drift_detected') AS drift,
JSONExtractString(raw,'version_status') AS version_state, splitByChar(' ',
JSONExtractString(raw,'vector_version'))[2] AS vector_ver, toString(JSONExtractRaw(raw,'source_id')) AS source FROM (SELECT dt,raw FROM remote({table}_logs) WHERE dt BETWEEN now()-INTERVAL 27 HOUR AND now() AND JSONExtractString(raw,'event_kind')='collector_identity' AND JSONExtractString(raw,'host')='{host}'
UNION ALL SELECT dt,raw FROM s3Cluster(primary, {table}_s3) WHERE _row_type=1 AND dt BETWEEN now()-INTERVAL 27 HOUR AND now() AND JSONExtractString(raw,'event_kind')='collector_identity' AND JSONExtractString(raw,'host')='{host}') ORDER BY dt DESC LIMIT 1"""
METRICS = """SELECT sum(metrics_count) AS points,
maxIf(toUnixTimestamp(dt),name='uptime') AS up,
maxIf(toUnixTimestamp(dt),name='duplika_collector_heartbeat') AS heartbeat,
sumIf(metrics_count,name='memory_swap_used_bytes') AS swap_n,
sumIf(metrics_count,name='memory_oom_kill_events_total') AS oom_n
FROM remote({table}_metrics)
WHERE dt BETWEEN now() - INTERVAL 30 MINUTE AND now() AND metrics_count > 0"""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(sql):
    auth = os.environ['BETTERSTACK_SQL_USER'] + ':' + os.environ['BETTERSTACK_SQL_PASSWORD']
    request = urllib.request.Request('https://us-west-2a-connect.betterstackdata.com/',
        (sql+' FORMAT JSON').encode(), headers={'Content-Type':'text/plain',
        'Authorization':'Basic '+base64.b64encode(auth.encode()).decode()})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
        rows = json.loads(response.read(32768))['data']
    if len(rows) != 1:
        raise ValueError('expected a single aggregate')
    return rows[0]


def review(item, query=fetch):
    host,(source,table) = item
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]+',host):
        return False, 'Nombre inválido en el inventario'
    if not re.fullmatch(r't[0-9]+_[a-z0-9_]+',str(table)):
        return False, host+' | colección inválida'
    if not re.fullmatch(r'[1-9][0-9]{0,15}',str(source)):
        return False, host+' | identificador inválido'
    source = int(source)
    try:
        metrics = query(METRICS.format(table=table))
        row = query(IDENTITY.format(host=host,table=table))
        if int(str(row['source']).strip('"')) != source:
            return False, host+' | revisar asociación con la fuente'
        now = time.time()
        flags = []
        if not 0 <= now-int(row['seen']) < 27*3600:
            flags.append('identidad vencida')
        if not -60 <= now-int(metrics['up']) < 1200:
            flags.append('sin uptime reciente')
        if row['profile']=='observer-v4' and not -60 <= now-int(metrics['heartbeat']) < 1200:
            flags.append('sin latido reciente')
        if (row['healthy'],row['services'],row['drift'],row['version_state']) != ('true','true','false','matches_reviewed_baseline'):
            flags.append('revisar integridad y servicios')
        for field in ('swap_n','oom_n'):
            count=int(metrics[field])
            if count < 20 or count > 35:
                flags.append(field+'='+str(count))
        values=[row[k] for k in ('ver','vector_ver','policy','profile')]
        if any(not re.fullmatch(r'[a-zA-Z0-9._-]{1,64}',v) for v in values):
            raise ValueError('invalid labels')
        return not flags,' | '.join([host,*values,str(int(metrics['points'])),', '.join(flags) or 'OK'])
    except Exception as exc:
        return False,host+' | sin verificar ('+type(exc).__name__+')'


def main():
    fleet=json.load(sys.stdin)
    if not isinstance(fleet,dict) or not fleet or len({str(v[0]) for v in fleet.values()})!=len(fleet) or len({v[1] for v in fleet.values()})!=len(fleet):
        sys.exit('Inventario vacío o duplicado')
    with ThreadPoolExecutor(max_workers=3) as pool:
        rows=list(pool.map(review,sorted(fleet.items())))
    print('Servidor | Agente | Vector | Política | Perfil | Puntos 30 min | Resultado')
    for _,line in rows:
        print(line)
    print('Verificados',sum(ok for ok,_ in rows),'de',len(rows))
    return int(any(not ok for ok,_ in rows))


if __name__=='__main__':
    sys.exit(main())
