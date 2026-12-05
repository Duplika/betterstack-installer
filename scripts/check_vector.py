#!/usr/bin/env python3
"""Native regression checks using a synthetic profile and no production data."""
import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import context_cleanup
import error_aggregation
import threading
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
import config as observer_config
import exporter_memory
import legacy_essential
import filesystem_aliases
import minimal_host
import base_monitoring


def check_aliases(vector):
    host = 'cloud.example.net'
    base = {'sources': {}, 'transforms': {'base_cpu_route': {}},
            'sinks': {'duplika_metrics': {'inputs': []}}}
    spec = filesystem_aliases.prepare(base, ['/home'], host)
    graph = {'sources': {'samples': {'type':'stdin', 'decoding':{'codec':'json'}}},
             'transforms': {k:v for k,v in spec['transforms'].items() if k.startswith('filesystem_')},
             'sinks': {'out': {'type':'console', 'target':'stdout', 'inputs':['filesystem_emit','filesystem_route._unmatched'],
                               'encoding':{'codec':'json'}}}}
    graph['transforms']['filesystem_route']['inputs'] = ['samples']
    rows = []
    for stamp, mount, device, value in [(1,'/','a',10),(1,'/home','a',10),(1,'/tmp','b',20),
            (2,'/','a',10),(2,'/home','a',11),(3,'/home','a',10),(4,'/','a',10),(4,'/home','b',10)]:
        rows.append({'dt': '2026-01-01T00:00:%02dZ' % (stamp*10), 'tags': {'device':device,'filesystem':'ext4','mountpoint':mount,'host':host},
                     'name':'filesystem_total_bytes','gauge':{'value':value}})
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)/'aliases.json'
        path.write_text(json.dumps(graph))
        result = subprocess.run([vector,'--config-json',str(path)], input=''.join(json.dumps(row)+'\n' for row in rows),
                                text=True, capture_output=True, check=True, timeout=15)
    observed = [{k:v for k,v in json.loads(line).items() if k in rows[0]} for line in result.stdout.splitlines()]
    expected = [row for index,row in enumerate(rows) if index != 1]
    assert sorted(json.dumps(row, sort_keys=True) for row in observed) == sorted(
        json.dumps(row, sort_keys=True) for row in expected), observed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--vector', required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location('context_reference', root / 'src/legacy/legacy_context_reference.py')
    reference = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reference)
    profile = {'host': 'cloud.example.net', 'site': 'example.net', 'docroot': '/home/account/public_html',
               'since': '2026-01-01T00:00:00+00:00', 'context_since': '2026-01-01T00:00:00+00:00', 'interval': 60}
    config = context_cleanup.prepare(reference.make_config(profile, 'TEST_SECRET', 's1234568.us-west-2a.betterstackdata.com'))
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'vector.json'; path.write_text(json.dumps(config))
        subprocess.run([args.vector, 'test', '--config-json', str(path)], check=True, timeout=120)
        subprocess.run([args.vector, 'validate', '--no-environment', '--config-json', str(path)], check=True, timeout=120)
    aggregation = error_aggregation.prepare(config)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'aggregate.json'; path.write_text(json.dumps(aggregation))
        subprocess.run([args.vector, 'validate', '--no-environment', '--config-json', str(path)], check=True, timeout=120)
    check_aggregation(args.vector, aggregation)
    check_aggregation(args.vector, aggregation, native_dates=True)
    check_reader_aggregation(args.vector, aggregation)
    check_event_time_bound(args.vector, aggregation)
    # Both inherited transports retain their complete WordPress/error graphs.
    spec = importlib.util.spec_from_file_location('alma_reference', root/'src/legacy/legacy_alma_profile.py')
    alma = importlib.util.module_from_spec(spec); spec.loader.exec_module(alma)
    legacy_bases = [aggregation, alma.make_config(profile, 'TEST_SECRET', 's1234568.us-west-2a.betterstackdata.com')]
    for base in legacy_bases:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'legacy-essential.json'
            path.write_text(json.dumps(legacy_essential.prepare(base)))
            minimal = minimal_host.prepare(legacy_essential.prepare(base))
            minimal_path = Path(folder)/'host-only.json'
            minimal_path.write_text(json.dumps(minimal))
            common_path=Path(folder)/'common-base.json'
            common_path.write_text(json.dumps(base_monitoring.cpu_graph(minimal,'legacy_host_essential','duplika_metrics')))
            alias_path = Path(folder)/'aliases.json'
            alias_path.write_text(json.dumps(filesystem_aliases.prepare(json.loads(common_path.read_text()), ['/home'], profile['host'])))
            subprocess.run([args.vector, 'validate', '--no-environment', '--config-json', str(alias_path)], check=True, timeout=120)
            subprocess.run([args.vector,'test','--config-json',str(common_path)],check=True,timeout=120)
            subprocess.run([args.vector,'validate','--no-environment','--config-json',str(common_path)],check=True,timeout=120)
            subprocess.run([args.vector, 'test', '--config-json', str(minimal_path)], check=True, timeout=120)
            subprocess.run([args.vector, 'validate', '--no-environment', '--config-json', str(minimal_path)], check=True, timeout=120)
            subprocess.run([args.vector, 'test', '--config-json', str(path)], check=True, timeout=120)
            subprocess.run([args.vector, 'validate', '--no-environment', '--config-json', str(path)], check=True, timeout=120)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)/'host-probe.json'
        data = Path(folder)/'data'; data.mkdir()
        path.write_text(json.dumps(legacy_essential.probe_config(aggregation, data)))
        sample = subprocess.run(['timeout', '--kill-after=2s', '--signal=INT', '3s',
                                 args.vector, '--config-json', str(path)],
                                capture_output=True, text=True, timeout=10)
        assert sample.returncode in (0, 124), 'Native local-only host probe failed'
        legacy_essential.coverage(sample.stdout)
    print('Legacy essential: both native WordPress graphs and local-only host probe passed.')
    essential = observer_config.make_config({'host': 'cloud.example.net', 'server_ip': '203.0.113.20',
        'monitoring_policy': 'essential-v1', 'disk_io_observer': True}, 'TEST_SECRET', 's1234568.us-west-2a.betterstackdata.com')
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'essential.json'; path.write_text(json.dumps(essential))
        subprocess.run([args.vector, 'test', '--config-json', str(path)], check=True, timeout=120)
        subprocess.run([args.vector, 'validate', '--no-environment', '--config-json', str(path)], check=True, timeout=120)
    check_aliases(args.vector)
    check_base_cpu(args.vector)
    common_observer=observer_config.make_config({'host':'cloud.example.net','server_ip':'203.0.113.20',
        'monitoring_policy':'essential-v1','disk_io_observer':True,'base_monitoring':True},'TEST_SECRET','s1234568.us-west-2a.betterstackdata.com')
    with tempfile.TemporaryDirectory() as folder:
        path=Path(folder)/'common-observer.json';path.write_text(json.dumps(common_observer))
        subprocess.run([args.vector,'test','--config-json',str(path)],check=True,timeout=120)
        subprocess.run([args.vector,'validate','--no-environment','--config-json',str(path)],check=True,timeout=120)
    check_proc_memory(args.vector, common_observer)
    check_exporter_memory(args.vector, common_observer)
    print('Synthetic context cleanup: ' + str(len(config['tests'])) + ' native Vector cases passed.')



def check_proc_memory(vector, original):
    target = {'host': 'cloud.example.net', 'server_ip': '203.0.113.20'}
    config = observer_config.proc_memory_config(copy.deepcopy(original), target)
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        config['data_dir'] = str(folder)
        path = folder / 'memory.json'
        path.write_text(json.dumps(config))
        subprocess.run([vector, 'validate', '--no-environment', '--config-json', str(path)],
                       check=True, timeout=30)
        meminfo = folder / 'meminfo'
        meminfo.write_text('MemTotal: 100 kB\nMemAvailable: 50 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n')
        source = config['sources']['proc_memory']
        source['command'] = [*source['command'][:-1], str(meminfo)]
        source['scheduled']['exec_interval_secs'] = 1
        parser = config['transforms']['proc_memory_json']
        essential = config['transforms']['host_essential']
        essential['inputs'] = ['proc_memory_json']
        local = {'data_dir': str(folder), 'sources': {'proc_memory': source},
                 'transforms': {'proc_memory_json': parser, 'host_essential': essential},
                 'sinks': {'capture': {'type': 'console', 'inputs': ['host_essential'],
                                       'encoding': {'codec': 'json'}}}}
        path.write_text(json.dumps(local))
        sample = subprocess.run(['timeout', '--kill-after=2s', '--signal=INT', '3s',
                                 vector, '--config-json', str(path)],
                                capture_output=True, text=True, timeout=10)
        assert sample.returncode in (0, 124), 'Native procfs probe failed'
        assert 'duplika_proc_memory_sample host=cloud.example.net' in sample.stderr
        rows = {row['name']: row for row in map(json.loads, sample.stdout.splitlines())}
        for name in ('memory_swap_used_bytes', 'memory_swap_total_bytes'):
            assert rows[name]['gauge']['value'] == 0 and rows[name]['tags'] == target and rows[name]['dt']


def check_exporter_memory(vector, original):
    target = {'host': 'cloud.example.net', 'server_ip': '203.0.113.20'}
    original = observer_config.proc_memory_config(copy.deepcopy(original), target, observer_oom=True)
    configuration = exporter_memory.prepare(original, observer_oom=True)
    source = configuration['sources']['memory_exporter']
    fixture = {'MemTotal': 1024, 'MemAvailable': 512, 'SwapTotal': 256, 'SwapFree': 192}

    class Exporter(BaseHTTPRequestHandler):
        def do_GET(self):
            if parse_qs(urlsplit(self.path).query) != {'collect[]': ['meminfo']}:
                self.send_error(400)
                return
            self.send_response(200)
            self.end_headers()
            for name, value in fixture.items():
                metric = 'node_memory_' + name + '_bytes'
                self.wfile.write(f'# TYPE {metric} gauge\n{metric} {value}\n'.encode())

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Exporter) as server, tempfile.TemporaryDirectory() as folder:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            source.update(endpoints=[f'http://127.0.0.1:{server.server_port}/metrics'],
                          scrape_interval_secs=2, scrape_timeout_secs=1)
            graph = {'data_dir': folder, 'sources': {'memory_exporter': source},
                     'transforms': {name: transform for name, transform in configuration['transforms'].items()
                                    if name.startswith('memory_exporter_')}}
            graph['sinks'] = {'capture': {'type': 'console', 'inputs': ['memory_exporter_format'],
                                         'encoding': {'codec': 'json'}}}
            path = Path(folder) / 'exporter.json'
            path.write_text(json.dumps(graph))
            sample = subprocess.run(['timeout', '--kill-after=2s', '--signal=INT', '4s',
                                     vector, '--config-json', str(path)],
                                    capture_output=True, text=True, timeout=10)
            assert sample.returncode in (0, 124), sample.stderr
            assert 'duplika_exporter_memory_sample host=cloud.example.net' in sample.stderr
            rows = {row['name']: row for row in map(json.loads, sample.stdout.splitlines())}
            assert {name: row['gauge']['value'] for name, row in rows.items()} == {
                'memory_total_bytes': 1024, 'memory_available_bytes': 512,
                'memory_swap_total_bytes': 256, 'memory_swap_used_bytes': 64,
            }
            assert all(row['tags'] == target and row['dt'] for row in rows.values())
            assert 'proc_memory' not in configuration['sources']
        finally:
            server.shutdown()
            thread.join(timeout=2)


def check_aggregation(vector, config, native_dates=False):
    # Run the actual route/remap/reduce graph. Only timers are shortened;
    # production five-minute settings are validated above with the full graph.
    transforms = {k:copy.deepcopy(v) for k,v in config['transforms'].items() if k.startswith('repeat_')}
    transforms['repeat_route']['inputs'] = ['input']
    if native_dates:
        transforms['native_dates'] = {'type': 'remap', 'inputs': ['input'],
                                      'source': '.dt = parse_timestamp(to_string(.dt) ?? "", format: "%+") ?? .dt'}
        transforms['repeat_route']['inputs'] = ['native_dates']
    transforms['repeat_reduce'].update(expire_after_ms=100, end_every_period_ms=100, flush_period_ms=20)
    graph = {'sources': {'input': {'type':'stdin','decoding':{'codec':'json'}}},
             'transforms':transforms,
             'sinks':{'output':{'type':'console','inputs':['repeat_dates','repeat_route._unmatched'],
                                'encoding':{'codec':'json'},'target':'stdout'}}}
    def row(kind, level='warning', site='example.net', at='2026-01-01T00:00:00Z'):
        return {'dt':at,'host':'cloud.example.net','service':'application',
                'site':site,'event_kind':kind,'level':level,'message':'PRIVATE_SQL_DIAGNOSTIC'}
    with tempfile.TemporaryDirectory() as folder:
        path=Path(folder)/'config.json';path.write_text(json.dumps(graph))
        proc=subprocess.Popen([vector,'--config-json',str(path)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        for event in [row('lsapi_abort', at='2026-01-01T00:00:02.123456Z'),
                      row('lsapi_abort', at='2025-12-31T21:00:01.123456-03:00'),
                      row('lsapi_abort', at='2026-01-01T00:00:03.123456Z')]+[row('sql_commands_out_of_sync')]*2+[row('lsapi_abort',site='other.example.net'),row('native_crash','critical'),row('lsapi_abort','critical'),row('lsapi_abort',at='invalid timestamp'),row('sql_commands_out_of_sync',at=None)]:
            proc.stdin.write(json.dumps(event)+'\n')
        proc.stdin.flush()
        rows=[]; expired=threading.Event()
        def read_output():
            for line in proc.stdout:
                rows.append(json.loads(line))
                if len(rows) >= 7:expired.set()
        reader=threading.Thread(target=read_output,daemon=True);reader.start()
        try:
            assert expired.wait(10), 'Native timer did not flush while input remained open'
            proc.stdin.write(json.dumps(row('lsapi_abort'))+'\n');proc.stdin.flush()
            proc.stdin.close();proc.wait(timeout=15);reader.join(timeout=2)
            stderr=proc.stderr.read()
            if proc.returncode:raise RuntimeError('native aggregation failed: '+stderr[-2000:])
        finally:
            if proc.poll() is None:proc.kill();proc.wait()
        summaries=[r for r in rows if 'occurrences' in r]
        assert sorted(r['occurrences'] for r in summaries)==[1,1,2,3], rows
        assert sum(r['occurrences'] for r in summaries)==7
        assert len([r for r in rows if r['level']=='critical'])==2
        assert all('PRIVATE_SQL_DIAGNOSTIC' not in json.dumps(r) for r in summaries)
        assert all(r['aggregation_seconds']==300 for r in summaries)
        for expected in (row('lsapi_abort', at='invalid timestamp'), row('sql_commands_out_of_sync', at=None)):
            assert any(all(actual.get(k) == v for k, v in expected.items())
                       and 'occurrences' not in actual for actual in rows), rows
        for row_ in summaries:
            assert row_['dt'] == row_['first_seen'], row_
            assert row_['first_seen'] <= row_['last_seen'], row_
            assert 'first_seen_us' not in row_ and 'last_seen_us' not in row_, row_
        combined = next(r for r in summaries if r['occurrences'] == 3)
        assert combined['first_seen'] == '2026-01-01T00:00:01.123456Z', combined
        assert combined['last_seen'] == '2026-01-01T00:00:03.123456Z', combined
        assert 'Failed to create value merger' not in stderr, stderr
    print('Native aggregation: exact event dates, out-of-order/offset input, counts, grouping, timer flush, critical bypass and payload minimization passed.')


def check_reader_aggregation(vector, config):
    # Exercise the real released reader normalization and filtering, which
    # produce VRL timestamps rather than JSON strings. No production logs.
    names = {'normalize_errors', 'useful_errors'}
    transforms = {k:copy.deepcopy(v) for k,v in config['transforms'].items()
                  if k.startswith('repeat_') or k in names}
    transforms['normalize_errors']['inputs'] = ['input']
    transforms['repeat_reduce'].update(expire_after_ms=100, end_every_period_ms=100, flush_period_ms=20)
    graph = {'sources': {'input': {'type': 'stdin', 'decoding': {'codec': 'json'}}},
             'transforms': transforms,
             'sinks': {'output': {'type': 'console', 'inputs': ['repeat_dates', 'repeat_route._unmatched'],
                                  'encoding': {'codec': 'json'}, 'target': 'stdout'}}}
    def ls(at, suffix=''):
        return {'host': 'cloud.example.net', 'service': 'litespeed',
                'message': at + ' [WARN] [APVH_example.invalid] Abort request processing by PID: 12345, kill: 1 ' + suffix}
    def sql(at):
        return {'host': 'cloud.example.net', 'service': 'wordpress', 'site': 'example.net',
                'message': '[' + at + ' UTC] WordPress database error Commands out of sync; PRIVATE_SQL_DIAGNOSTIC'}
    critical = ls('2026-01-01T00:00:05Z', 'SIGKILL')
    unknown = ls('unparsed time')
    events = [ls('2026-01-01T00:00:03.123456Z'), ls('2026-01-01T00:00:01.123456Z'),
              ls('2025-12-31T21:00:02.123456-03:00'), sql('01-Jan-2026 00:00:04'),
              sql('01-Jan-2026 00:00:02'), critical, unknown]
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'reader.json'; path.write_text(json.dumps(graph))
        result = subprocess.run([vector, '--config-json', str(path)],
                                input=''.join(json.dumps(r) + '\n' for r in events),
                                capture_output=True, text=True, timeout=20, check=True)
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    summaries = {r['event_kind']: r for r in rows if 'occurrences' in r}
    assert set(summaries) == {'lsapi_abort', 'sql_commands_out_of_sync'}, rows
    assert summaries['lsapi_abort']['occurrences'] == 3, rows
    assert summaries['lsapi_abort']['first_seen'] == '2026-01-01T00:00:01.123456Z', rows
    assert summaries['lsapi_abort']['last_seen'] == '2026-01-01T00:00:03.123456Z', rows
    assert summaries['sql_commands_out_of_sync']['occurrences'] == 2, rows
    assert summaries['sql_commands_out_of_sync']['first_seen'] == '2026-01-01T00:00:02Z', rows
    assert summaries['sql_commands_out_of_sync']['last_seen'] == '2026-01-01T00:00:04Z', rows
    assert all(r['dt'] == r['first_seen'] for r in summaries.values()), rows
    assert all('PRIVATE_SQL_DIAGNOSTIC' not in json.dumps(r) for r in summaries.values()), rows
    assert any(r.get('level') == 'critical' and r['message'] == critical['message']
               and 'occurrences' not in r for r in rows), rows
    assert any(r.get('timestamp_unparsed') is True and r['message'] == unknown['message']
               and 'occurrences' not in r for r in rows), rows
    for warning in ('Mapping failed', 'Failed to create value merger', 'expected string', 'error[E'):
        assert warning not in result.stderr, result.stderr
    print('Native reader-to-summary: actual parser/filter, typed dates, exact counts/dates and unparsed/critical bypass passed.')


def check_event_time_bound(vector, config):
    # Drive the real reader with a ten-minute source-time span delivered as one
    # burst. Arrival timers cannot enforce this bound; event-time groups must.
    names = {'normalize_errors', 'useful_errors'}
    transforms = {k: copy.deepcopy(v) for k, v in config['transforms'].items()
                  if k.startswith('repeat_') or k in names}
    transforms['normalize_errors']['inputs'] = ['input']
    graph = {'sources': {'input': {'type': 'stdin', 'decoding': {'codec': 'json'}}},
             'transforms': transforms,
             'sinks': {'output': {'type': 'console', 'inputs': ['repeat_dates', 'repeat_route._unmatched'],
                                  'encoding': {'codec': 'json'}, 'target': 'stdout'}}}
    def ls(at):
        return {'host': 'cloud.example.net', 'service': 'litespeed',
                'message': at + ' [WARN] Abort request processing by PID: 12345, kill: 1'}
    events = [ls(at) for at in (
        '2026-01-01T00:05:09.148854Z', '2026-01-01T00:00:00Z',
        '2026-01-01T00:04:59.999999Z', '2026-01-01T00:05:00Z',
        '2026-01-01T00:10:00Z', '2026-01-01T00:04:59Z',
        '2025-12-31T21:05:00.000001-03:00')]
    # Both application categories must obey the same microsecond boundary.
    events += [{'host': 'cloud.example.net', 'service': 'wordpress', 'site': 'example.net',
                'message': at + ' WordPress database error Commands out of sync; PRIVATE_SQL_DIAGNOSTIC'}
               for at in ('2026-01-01T00:04:59.999999Z', '2026-01-01T00:05:00Z')]
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'boundary.json'; path.write_text(json.dumps(graph))
        result = subprocess.run([vector, '--config-json', str(path)],
                                input=''.join(json.dumps(r) + '\n' for r in events),
                                capture_output=True, text=True, timeout=20, check=True)
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    from datetime import datetime
    def instant(value):
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    assert sum(r['occurrences'] for r in rows) == len(events), rows
    assert len(rows) == 5, rows
    ls_rows = sorted((r for r in rows if r['event_kind'] == 'lsapi_abort'), key=lambda r: r['dt'])
    assert [r['occurrences'] for r in ls_rows] == [3, 3, 1], rows
    assert ls_rows[0]['last_seen'] == '2026-01-01T00:04:59.999999Z', rows
    assert ls_rows[1]['first_seen'] == '2026-01-01T00:05:00Z', rows
    for row in rows:
        first, last = instant(row['first_seen']), instant(row['last_seen'])
        assert 0 <= (last - first).total_seconds() < 300, row
        assert int(first.timestamp()) // 300 == int(last.timestamp()) // 300, row
        assert row['dt'] == row['first_seen'], row
        assert not any(k in row for k in ('aggregation_bucket', 'first_seen_us', 'last_seen_us')), row
    for warning in ('Mapping failed', 'Failed to create value merger', 'error[E'):
        assert warning not in result.stderr, result.stderr
    print('Native event-time bounds: delayed burst, out-of-order/offset dates, SQL/LSAPI, exact boundary and counts passed.')


def check_base_cpu(vector):
    import base_monitoring
    original = {'transforms': {}, 'sinks': {'metrics': {'inputs': ['input']}}}
    prepared = base_monitoring.cpu_graph(original, 'input', 'metrics')
    transforms = prepared['transforms']
    transforms['base_cpu_reduce'].update(expire_after_ms=100, flush_period_ms=20)
    graph = {'sources': {'input': {'type':'stdin','decoding':{'codec':'json'}}},
        'transforms': transforms,
        'sinks': {'output': {'type':'console','inputs':prepared['sinks']['metrics']['inputs'],
            'target':'stdout','encoding':{'codec':'json'}}}}
    rows=[]
    # Two scrapes, two modes, two hosts, a reset and a CPU-count change.
    for host in ('first.example.net','second.example.net'):
        for second,cores in ((0,2),(1,3)):
            for mode in ('idle','io_wait'):
                for core in range(cores):
                    rows.append({'dt':f'2026-01-01T00:00:0{second}Z','name':'cpu_seconds_total',
                        'counter':{'value':float(core+1 if second else (core+1)*100)},
                        'tags':{'host':host,'cpu':str(core),'mode':mode}})
    rows.append({'dt':'2026-01-01T00:00:00Z','name':'load1',
                 'gauge':{'value':2},'tags':{'host':'first.example.net'}})
    with tempfile.TemporaryDirectory() as folder:
        path=Path(folder)/'cpu.json';path.write_text(json.dumps(graph))
        result=subprocess.run([vector,'--config-json',str(path)],
            input=''.join(json.dumps(x)+'\n' for x in rows),capture_output=True,text=True,timeout=15)
    assert result.returncode==0,result.stderr
    output=[json.loads(x) for x in result.stdout.splitlines()]
    assert len(output)==9,output
    assert len([x for x in output if x['name']=='load1'])==1,output
    for row in output:
        if row['name']=='load1':continue
        assert row['name']=='duplika_cpu_seconds_total',row
        assert 'cpu' not in row['tags'],row
        second=int(row['dt'][18]);assert second in (0,1),row
        assert row['tags']['logical_cpus']==str(2 if second==0 else 3),row
        assert row['counter']['value']==(300 if second==0 else 6),row
        assert row['tags']['mode'] in ('idle','io_wait'),row
    assert 'Mapping failed' not in result.stderr,result.stderr
    print('Native CPU totals: exact scrape/host/mode isolation, reset, core-count change and passthrough passed.')


if __name__ == '__main__':
    main()
