#!/usr/bin/env python3
"""Read-only CloudLinux/cPanel observer. No application files or SQL text are read."""
import collections
import datetime as dt
import fcntl
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import time

BASE = Path('/etc/duplika-betterstack-cloudlinux')
ROOT = Path('/var/lib/duplika-betterstack-cloudlinux')
STATE = ROOT / 'private'
SPOOL = ROOT / 'spool'
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_CYCLE_BYTES = 8 * 1024 * 1024
ACCESS = re.compile(r'^\S+\s+\S+\s+\S+\s+\[[^\]]+\]\s+"(?P<method>[A-Z]+)\s+(?P<url>[^\s"]+)\s+HTTP/[^"\s]+"\s+(?P<status>\d{3})\s+(?P<bytes>\d+|-)(?:\s+"[^"\n]*"\s+"(?P<ua>[^"\n]*)")?')
DOMAIN = re.compile(r'^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$')
USER = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')
TEMPLATE_VERSION = 4
COLLECTOR_RELEASE = '4.0.0-rc73'


SAMPLE_INTERVAL_SECONDS = 300
INCIDENT_REMINDER_SECONDS = 900


class LogPolicy:
    """Metric-backed resources log only metadata changes and pressure transitions."""
    def __init__(self, state, now):
        self.now = now
        self.entries = state.setdefault('resource_events_v16', {})
        for key, entry in list(self.entries.items()):
            if now - entry.get('seen_at', 0) > 86400:
                del self.entries[key]

    def decision(self, kind, fields):
        if kind not in ('account_resources', 'lve_usage', 'isolated_domain_usage'):
            return 'unfiltered'
        key = kind + ':' + str(fields.get('user', ''))
        if kind == 'isolated_domain_usage':
            key += ':' + str(fields.get('site', ''))
        if kind == 'account_resources':
            metadata = None
            pressure = (fields.get('blocked_processes') or 0) > 0
        else:
            usage, limits = fields.get('usage') or {}, fields.get('limits') or {}
            metadata = {k: fields.get(k) for k in ('lve_id', 'limits', 'mysql_governor')}
            ratios = [float(usage[k]) / float(limit) for k, limit in limits.items()
                      if number(limit) is not None and float(limit) > 0 and number(usage.get(k)) is not None]
            pressure = any(value >= 0.8 for value in ratios) if ratios else None
        old = self.entries.get(key)
        if pressure is None:
            # Missing usage/limits is not evidence that a prior incident recovered.
            pressure = old['pressure'] if old else False
            pressure_observed = False
        else:
            pressure_observed = True
        reason = None
        if pressure_observed and old and pressure != old['pressure']:
            reason = 'pressure_started' if pressure else 'pressure_recovered'
        elif pressure_observed and pressure and (not old or self.now < old['emitted_at'] or
                           self.now - old['emitted_at'] >= INCIDENT_REMINDER_SECONDS):
            reason = 'pressure_started' if not old else 'pressure_reminder'
        elif metadata is not None and (not old or metadata != old['metadata']):
            reason = 'limits_or_capability_changed'
        self.entries[key] = {'seen_at': self.now, 'pressure': pressure, 'metadata': metadata,
                            'emitted_at': self.now if reason else (old or {}).get('emitted_at', self.now)}
        return reason


def sampled_component(out, state, name, function, now):
    """Run expensive snapshots at most every five minutes; never replay old values."""
    samples = state.setdefault('resource_samples_v16', {})
    entry = samples.setdefault(name, {})
    due = 'attempted_at' not in entry or now < entry['attempted_at'] or now - entry['attempted_at'] >= SAMPLE_INTERVAL_SECONDS
    if due:
        entry['attempted_at'] = now
        try:
            entry['result'] = function()
            entry['succeeded_at'] = now
        except Exception as error:
            entry['result'] = 'failed'
            out.log('collector_error', component=name, **error_diagnostic(error), level='warning')
    successful = entry.get('succeeded_at')
    if successful is not None and now >= successful:
        out.metric('duplika_' + name + '_sample_age_seconds', now - successful)
    out.metric('duplika_' + name + '_sample_interval_seconds', SAMPLE_INTERVAL_SECONDS)
    out.metric('duplika_' + name + '_sample_failed', int(entry.get('result') == 'failed'))
    return entry.get('result', 'failed')


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def atomic_json(path, value):
    temp = path.with_suffix('.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, separators=(',', ':'))
    os.replace(temp, path)


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


class CommandFailure(RuntimeError):
    """Only fixed classifications and numeric codes may leave the command boundary."""
    def __init__(self, reason, tool, timeout, exit_code=None, errno=None, stderr_category=None):
        super().__init__(reason)
        self.diagnostic = {'reason': reason, 'tool': tool, 'timeout_seconds': timeout}
        for name, value in (('exit_code', exit_code), ('errno', errno), ('stderr_category', stderr_category)):
            if value is not None:
                self.diagnostic[name] = value


def error_diagnostic(error):
    fields = {'error_class': type(error).__name__}
    if isinstance(error, CommandFailure):
        fields.update(error.diagnostic)
    elif isinstance(error, json.JSONDecodeError):
        fields['reason'] = 'invalid_json'
    elif isinstance(error, OSError):
        fields['reason'] = 'os_error'
        if error.errno is not None:
            fields['errno'] = error.errno
    # Arbitrary exception text may contain account data, SQL, URLs or credentials.
    elif str(error) in ('cloudlinux_top_invalid_response', 'diskstats_invalid',
                         'diskstats_empty', 'diskstats_limit', 'pressure:invalid_response',
                         'pressure:tool_unavailable', 'pressure:unsafe_executable',
                         'pressure:missing_faults', 'pressure:unsupported_fault_schema',
                         'pressure:invalid_fault_schema', 'pressure:invalid_fault_count',
                         'pressure:invalid_resource_schema', 'pressure:account_identity_unavailable',
                         'pressure:duplicate_account', 'pressure:result_limit'):
        fields['reason'] = str(error)
    else:
        fields['reason'] = 'internal_error'
    return fields


def command(args, timeout=8, utc=False):
    # No shell, fixed root-owned executables, stdout never included in failure events.
    environment = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'}
    if utc:
        environment['TZ'] = 'UTC'
    tool = Path(args[0]).name
    # These are fixed internal commands, never user-selected executables.
    tool = tool if tool in ('cloudlinux-top', 'cloudlinux-statistics', 'journalctl') else 'other'
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=environment)
    except subprocess.TimeoutExpired:
        raise CommandFailure('timeout', tool, timeout) from None
    except OSError as error:
        raise CommandFailure('execution_failed', tool, timeout, errno=error.errno) from None
    if result.returncode:
        category = 'unclassified' if result.stderr.strip() else 'empty'
        for pattern, name in ((r'(?i)(permission denied|operation not permitted)', 'permission_denied'),
                              (r'(?i)(ModuleNotFoundError|ImportError)', 'dependency_missing'),
                              (r'(?i)(read.only file system)', 'readonly_filesystem'),
                              (r'(?i)(database is locked|database.*busy)', 'database_busy')):
            if re.search(pattern, result.stderr):
                category = name
                break
        raise CommandFailure('command_failed', tool, timeout, exit_code=result.returncode,
                             stderr_category=category)
    if len(result.stdout) > 8 * 1024 * 1024:
        raise CommandFailure('command_output_too_large', tool, timeout)
    return result.stdout


def read_diskstats(path=Path('/proc/diskstats')):
    """Linux sectors are 512 bytes regardless of physical/logical sector size.

    Preserve Vector 0.60 disk counter names and device labels. Layered MD/device
    counters must be viewed per device, never summed as physical disk traffic.
    """
    with path.open() as stream:
        text = stream.read(1024 * 1024 + 1)
    if len(text) > 1024 * 1024:
        raise RuntimeError('diskstats_limit')
    rows = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 14 or not re.fullmatch(r'[A-Za-z0-9_.!+-]{1,128}', fields[2]):
            raise RuntimeError('diskstats_invalid')
        if not all(value.isascii() and value.isdigit() for value in fields[:2] + fields[3:14]):
            raise RuntimeError('diskstats_invalid')
        device = fields[2]
        if device in rows or len(rows) >= 4096:
            raise RuntimeError('diskstats_limit')
        rows[device] = {'disk_read_bytes_total': int(fields[5]) * 512,
                        'disk_reads_completed_total': int(fields[3]),
                        'disk_written_bytes_total': int(fields[9]) * 512,
                        'disk_writes_completed_total': int(fields[7])}
    if not rows:
        raise RuntimeError('diskstats_empty')
    return rows


def collect_disk_io(out, state, now, boot_id, generation=None):
    entry = state.setdefault('disk_io_v28', {})
    if entry.get('boot_id') != boot_id or entry.get('generation') != generation:
        entry.clear()
        entry['boot_id'] = boot_id
        entry['generation'] = generation
    attempted = entry.get('attempted_at')
    if attempted is None or now < attempted or now - attempted >= 300:
        entry['attempted_at'] = now
        out.metric('duplika_disk_io_sample_interval_seconds', 300)
        try:
            rows = read_diskstats()
            for device, counters in rows.items():
                for name, value in counters.items():
                    out.counter(name, value, device=device)
            out.metric('duplika_disk_io_devices_observed', len(rows))
            entry.update(succeeded_at=now, failed=False, devices=len(rows))
        except Exception as error:
            entry.update(failed=True)
            out.log('collector_error', component='disk_io', **error_diagnostic(error), level='warning')
    if 'succeeded_at' in entry and now >= entry['succeeded_at']:
        out.metric('duplika_disk_io_sample_age_seconds', now - entry['succeeded_at'])
    out.metric('duplika_disk_io_sample_failed', int(entry.get('failed', True)))
    return 'failed' if entry.get('failed', True) else 'available'


def inventory():
    domains = {}
    for line in Path('/etc/userdomains').read_text().splitlines():
        domain, sep, user = line.partition(':')
        domain, user = domain.strip().lower(), user.strip()
        if sep and DOMAIN.fullmatch(domain) and USER.fullmatch(user):
            domains[domain] = user
    accounts = set(domains.values())
    users = {p.pw_uid: p.pw_name for p in pwd.getpwall()}
    return domains, accounts, users


def proc_snapshot(proc=Path('/proc')):
    result = {}
    ticks = os.sysconf('SC_CLK_TCK')
    pages = os.sysconf('SC_PAGE_SIZE')
    for path in proc.iterdir():
        if not path.name.isdigit():
            continue
        try:
            raw = (path / 'stat').read_text()
            left, right = raw.index('('), raw.rindex(')')
            fields = raw[right + 2:].split()
            uid = int(re.search(r'^Uid:\s+\d+\s+(\d+)', (path / 'status').read_text(), re.M)[1])
            io = {}
            try:
                io = dict(line.split(':', 1) for line in (path / 'io').read_text().splitlines())
            except OSError:
                pass
            # comm only: never capture command arguments, environment or /proc/*/cmdline.
            comm = re.sub(r'[^A-Za-z0-9_.:+ -]', '?', raw[left + 1:right])[:80]
            result[path.name] = {'pid': int(path.name), 'uid': uid, 'command': comm,
                                'state': fields[0], 'ppid': int(fields[1]),
                                'ticks': int(fields[11]) + int(fields[12]),
                                'start_ticks': int(fields[19]),
                                'rss_bytes': max(0, int(fields[21])) * pages,
                                'read_bytes': int(io['read_bytes']) if 'read_bytes' in io else None,
                                'write_bytes': int(io['write_bytes']) if 'write_bytes' in io else None}
        except (OSError, ValueError, IndexError, TypeError):
            continue  # Processes may exit between procfs reads.
    return result, ticks


def process_deltas(current, previous, elapsed, hz, old_uptime):
    rows = []
    for pid, item in current.items():
        row = dict(item)
        old = previous.get(pid)
        same = old and old['start_ticks'] == item['start_ticks'] and old['uid'] == item['uid']
        new = old_uptime is not None and item['start_ticks'] / hz >= old_uptime
        valid = elapsed > 0 and (same or new)
        for dest, src, scale in [('cpu_percent', 'ticks', 100.0 / hz),
                                 ('read_bytes_per_second', 'read_bytes', 1),
                                 ('write_bytes_per_second', 'write_bytes', 1)]:
            baseline = old.get(src) if same else 0
            row[dest] = (max(0, item[src] - baseline) * scale / elapsed
                         if valid and item[src] is not None and baseline is not None else None)
        rows.append(row)
    return rows


class Output:
    def __init__(self, profile, state=None, now=None):
        self.profile = profile
        self.logs, self.metrics = [], []
        self.at = timestamp()
        self.policy = LogPolicy(state if state is not None else {}, time.time() if now is None else now)
        self.suppressed = collections.Counter()
        self.state = state if state is not None else {}
        self.now = time.time() if now is None else now
    def log(self, kind, **fields):
        if kind == 'process_sample':
            # Metrics retain all sampled resources. Detail is incident-only and
            # keyed by account/reason, never by short-lived PID.
            reason = ('blocked_process' if fields.get('state') == 'D' else
                      'high_cpu_process' if (number(fields.get('cpu_percent')) or 0) >= 80 else None)
            entries = self.state.setdefault('process_detail_v21', {})
            for key, entry in list(entries.items()):
                if self.now < entry or self.now - entry >= 86400:
                    del entries[key]
            key = str(fields.get('uid', '')) + ':' + str(fields.get('user', '')) + ':' + str(reason)
            if reason is None or (key in entries and self.now - entries[key] < INCIDENT_REMINDER_SECONDS):
                self.suppressed[kind] += 1
                return
            if len(entries) >= 1024:
                del entries[min(entries, key=entries.get)]
            entries[key] = self.now
            fields['log_reason'] = reason
            fields['level'] = 'warning'
        if kind == 'access_log_coverage':
            # A recovery log requires three consecutive complete core cycles.
            # Per-cycle metrics remain immediate, including every partial cycle.
            entry = self.state.setdefault('coverage_stability_v21', {})
            gap = self.now - entry.get('at', self.now)
            streak = entry.get('full_cycles', 0) if 0 < gap <= 120 else 0
            streak = streak + 1 if fields.get('coverage_complete') else 0
            entry.update(at=self.now, full_cycles=min(streak, 3))
            if fields.get('coverage_complete') and streak < 3:
                self.suppressed[kind] += 1
                return
        if kind == 'site_traffic':
            # Healthy traffic stays in metrics. Only incident windows retain breakdowns.
            pending = self.state.setdefault('traffic_incidents_v16', {})
            key = fields['site']
            item = pending.get(key)
            errors = fields.get('errors_5xx', 0)
            if item is None and not errors:
                self.suppressed[kind] += 1
                return
            first = item is None
            if first:
                item = pending[key] = {'counts': {}, 'breakdown': {}, 'seconds': 0,
                                       'complete': True, 'emitted_at': self.now}
            for name in ('requests', 'response_bytes', 'errors_5xx', 'errors_4xx', 'post_requests', 'dynamic_requests'):
                item['counts'][name] = item['counts'].get(name, 0) + fields.get(name, 0)
            for name, count in fields.get('breakdown', {}).items():
                item['breakdown'][name] = item['breakdown'].get(name, 0) + count
            item['seconds'] += fields['interval_seconds']
            item['complete'] = item['complete'] and fields['coverage_complete']
            recovered = not errors and fields['coverage_complete']
            due = first or recovered or self.now < item['emitted_at'] or self.now - item['emitted_at'] >= INCIDENT_REMINDER_SECONDS
            if not due:
                self.suppressed[kind] += 1
                return
            fields.update(item['counts'], breakdown=item['breakdown'], interval_seconds=round(item['seconds'], 3),
                          coverage_complete=item['complete'],
                          level='info' if recovered else 'warning',
                          log_reason='http_5xx_started' if first else ('http_5xx_recovered' if recovered else 'http_5xx_reminder'))
            if recovered:
                del pending[key]
            else:
                item.update(counts={}, breakdown={}, seconds=0, complete=True, emitted_at=self.now)
        if kind in ('collector_heartbeat', 'access_log_coverage', 'collector_unavailable', 'collector_error'):
            if kind == 'collector_heartbeat':
                signature = {'accounts': fields.get('accounts'), 'domains': fields.get('domains'),
                             'components': {k: ('failed' if v == 'failed' else 'available' if v is True or isinstance(v, (int, dict)) else v)
                                            for k, v in fields.get('components', {}).items()}}
                interval = 86400
            else:
                keys = {'access_log_coverage': ('coverage_complete',),
                        'collector_unavailable': ('component', 'path'),
                        'collector_error': ('component', 'error_class', 'reason', 'exit_code', 'stderr_category', 'errno')}[kind]
                signature = {key: fields.get(key) for key in keys}
                interval = INCIDENT_REMINDER_SECONDS if kind != 'access_log_coverage' or not fields.get('coverage_complete') else 86400
            key = kind + ':' + str(fields.get('component', '')) + ':' + str(fields.get('path', ''))
            entries = self.state.setdefault('event_policy_v16', {})
            old = entries.get(key, {})
            if old.get('signature') == signature and 0 <= self.now - old.get('at', 0) < interval:
                self.suppressed[kind] += 1
                return
            entries[key] = {'signature': signature, 'at': self.now}
        reason = self.policy.decision(kind, fields)
        if reason is None:
            self.suppressed[kind] += 1
            return
        if reason != 'unfiltered':
            fields['log_reason'] = reason
        self.logs.append(dict(dt=self.at, host=self.profile['host'],
                              server_ip=self.profile['server_ip'], event_kind=kind,
                              service='cloudlinux_observer', template_version=TEMPLATE_VERSION,
                              collector_release=COLLECTOR_RELEASE,
                              level=fields.pop('level', 'info'), **fields))

    def metric(self, name, value, **labels):
        value = number(value)
        if value is None:
            return
        self.metrics.append({'dt': self.at, 'name': name, 'gauge': {'value': value},
                             'tags': dict(host=self.profile['host'], server_ip=self.profile['server_ip'],
                                          **{k: str(v) for k, v in labels.items()})})

    def counter(self, name, value, **labels):
        self.metrics.append({'dt': self.at, 'name': name, 'counter': {'value': value},
                             'tags': dict(host=self.profile['host'], server_ip=self.profile['server_ip'],
                                          **{k: str(v) for k, v in labels.items()})})

    def flush(self):
        # Bounded local retention: current + 2 rotated files, 16 MiB each, per stream.
        for filename, rows in [('events.jsonl', self.logs), ('metrics.jsonl', self.metrics)]:
            path = SPOOL / filename
            if path.exists() and path.stat().st_size > 16 * 1024 * 1024:
                for i in (2, 1):
                    previous = path.with_name(filename + '.' + str(i))
                    if i == 2:
                        previous.unlink(missing_ok=True)
                    else:
                        if previous.exists():
                            previous.rename(path.with_name(filename + '.2'))
                path.rename(path.with_name(filename + '.1'))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o640)
            os.fchown(fd, 0, self.profile['reader_gid'])
            os.fchmod(fd, 0o640)
            with os.fdopen(fd, 'a') as stream:
                for row in rows:
                    stream.write(json.dumps(row, separators=(',', ':')) + '\n')


def collect_processes(out, state, domains, accounts, users, selected_users=None):
    current, hz = proc_snapshot()
    uptime = float(Path('/proc/uptime').read_text().split()[0])
    old_uptime = state.get('proc_uptime')
    elapsed = uptime - old_uptime if old_uptime is not None else 0
    previous = state.get('proc', {}) if 0 < elapsed < 600 else {}
    rows = process_deltas(current, previous, elapsed, hz, old_uptime if previous else None)
    if selected_users is not None:
        rows = [row for row in rows if users.get(row['uid']) in selected_users]
    grouped = collections.defaultdict(lambda: {'cpu_percent': 0, 'cpu_observed': False,
        'rss_bytes': 0, 'process_count': 0, 'blocked_processes': 0, 'running_processes': 0,
        'read_bytes_per_second': 0, 'write_bytes_per_second': 0, 'io_observed': False})
    for row in rows:
        row['user'] = users.get(row['uid'], 'uid-' + str(row['uid']))
        g = grouped[row['user']]
        g['process_count'] += 1
        g['rss_bytes'] += row['rss_bytes']
        g['blocked_processes'] += row['state'] == 'D'
        g['running_processes'] += row['state'] == 'R'
        if row['cpu_percent'] is not None:
            g['cpu_percent'] += row['cpu_percent']
            g['cpu_observed'] = True
        if row['read_bytes_per_second'] is not None:
            g['io_observed'] = True
            for name in ('read_bytes_per_second', 'write_bytes_per_second'):
                g[name] += row[name] or 0
    for user, g in grouped.items():
        is_account = user in accounts
        if not g['cpu_observed']:
            g['cpu_percent'] = None
        if not g['io_observed']:
            g['read_bytes_per_second'] = g['write_bytes_per_second'] = None
        out.log('account_resources', user=user, cpanel_account=is_account,
                interval_seconds=round(elapsed, 3), measurement='sampled_live_processes', **g)
        for key in ('cpu_percent', 'rss_bytes', 'process_count', 'blocked_processes',
                    'read_bytes_per_second', 'write_bytes_per_second'):
            out.metric('duplika_account_' + key, g[key], user=user, cpanel_account=str(is_account).lower())
    # Union of leaders: disk-bound processes are retained even with little CPU.
    selected = {}
    for key in ('cpu_percent', 'rss_bytes', 'read_bytes_per_second', 'write_bytes_per_second'):
        for row in sorted(rows, key=lambda p: p[key] or 0, reverse=True)[:10]:
            selected[row['pid']] = row
    for row in [p for p in rows if p['state'] == 'D'][:20]:
        selected[row['pid']] = row
    for row in selected.values():
        data = {k: row[k] for k in ('pid', 'ppid', 'uid', 'user', 'command', 'state', 'rss_bytes',
                                    'cpu_percent', 'read_bytes_per_second', 'write_bytes_per_second')}
        out.log('process_sample', interval_seconds=round(elapsed, 3), **data)
    out.metric('duplika_processes_blocked', sum(r['state'] == 'D' for r in rows))
    out.metric('duplika_processes_running', sum(r['state'] == 'R' for r in rows))
    state['proc'], state['proc_uptime'] = current, uptime
    return len(rows)


def lve_values(record, section):
    value = record.get(section) or {}
    result = {'cpu_percent': number((value.get('cpu') or {}).get('all')),
              'io_bytes_per_second': number((value.get('io') or {}).get('all')),
              'iops': number(value.get('iops')), 'memory_bytes': number(value.get('mem')),
              'entry_processes': number(value.get('ep')), 'processes': number(value.get('pno'))}
    return {k: v for k, v in result.items() if v is not None}


def collect_lve(out, profile, selected_users=None):
    if profile.get("capabilities", {}).get("lve_status") in ("not_supported", "not_applicable", "unavailable"):
        return "not_supported"
    command_path = profile.get('cloudlinux_top')
    if not command_path:
        out.log('collector_unavailable', component='cloudlinux_top', level='warning')
        raise CommandFailure('tool_unavailable', 'cloudlinux-top', 40)
    args = [command_path, '--json', '--order-by=cpu', '--max=10000']
    if profile.get('isolates_supported'):
        args.append('--domains')
    data = json.loads(command(args, timeout=40))
    if not isinstance(data, dict) or data.get('result') != 'success' or not isinstance(data.get('users'), list):
        raise RuntimeError('cloudlinux_top_invalid_response')
    observed_accounts = 0
    for record in data['users']:
        user = str(record.get('username') or record.get('id'))[:64]
        if selected_users is not None and user not in selected_users:
            continue
        observed_accounts += 1
        usage, limits = lve_values(record, 'usage'), lve_values(record, 'limit')
        mysql = {}
        if data.get('mySqlGov') == 'enabled':
            for key, unit in [('cpu', 'cpu_percent'), ('io', 'io_bytes_per_second')]:
                value = number(((record.get('usage') or {}).get(key) or {}).get('mysql'))
                if value is not None:
                    mysql[unit] = value
                    out.metric('duplika_mysql_' + unit, value, user=user)
        out.log('lve_usage', user=user, lve_id=record.get('id'), usage=usage, limits=limits,
                mysql= mysql, mysql_governor=data.get('mySqlGov', 'unavailable'))
        for key, value in usage.items():
            out.metric('duplika_lve_' + key, value, user=user)
        for key, value in limits.items():
            if value > 0 and key in usage:
                out.metric('duplika_lve_limit_ratio', usage[key] / value, user=user, resource=key)
        for domain in record.get('domains') or []:
            site = domain.get('name')
            if site and DOMAIN.fullmatch(site):
                usage = lve_values(domain, 'usage')
                out.log('isolated_domain_usage', user=user, site=site, usage=usage,
                        limits=lve_values(domain, 'limit'))
                for key, value in usage.items():
                    out.metric('duplika_isolated_domain_' + key, value, user=user, site=site)
    out.metric('duplika_lve_accounts_observed', observed_accounts)
    return True


def route_group(url):
    # Query strings, credentials and literal user-specific paths never leave the host.
    path = url.split('?', 1)[0].split('#', 1)[0].lower()
    if path == '/':
        return 'home'
    if re.search(r'\.(?:css|js|png|jpg|jpeg|webp|gif|ico|svg|woff2?|ttf|mp4|pdf)$', path):
        return 'static'
    if path == '/wp-login.php': return 'login'
    if path == '/xmlrpc.php': return 'xmlrpc'
    if path == '/wp-cron.php': return 'cron'
    if path == '/wp-admin/admin-ajax.php': return 'ajax'
    if path.startswith(('/wp-json/', '/api/')): return 'api'
    if path.startswith(('/categoria-producto/', '/product-category/', '/tienda', '/shop')): return 'catalog'
    if path.startswith(('/carrito', '/cart', '/checkout', '/finalizar-compra')): return 'checkout'
    if path.endswith('.php'): return 'other_php'
    return 'other_dynamic'


def agent_group(ua):
    lower = ua.lower()
    for name in ('googlebot', 'bingbot', 'bytespider', 'meta-webindexer', 'claudebot',
                 'gptbot', 'ahrefsbot', 'semrushbot', 'python', 'curl', 'wget'):
        if name in lower:
            return name
    chrome = re.search(r'Chrome/(\d{1,3})\.', ua)
    if chrome:
        return ('mac_chrome_' if 'Macintosh' in ua else 'chrome_') + chrome[1]
    return 'other'


def read_tail(path, previous, allowance):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError('not_regular_file')
        identity = [info.st_dev, info.st_ino]
        if previous is None:
            return [], {'inode': identity, 'offset': info.st_size}, {'initialized': True, 'bytes_read': 0, 'skipped_bytes': 0}
        rotated = previous.get('inode') != identity or previous['offset'] > info.st_size
        offset = 0 if rotated else previous['offset']
        amount = max(0, min(MAX_FILE_BYTES, allowance))
        skipped = max(0, info.st_size - offset - amount)
        offset += skipped
        stream.seek(offset)
        data = stream.read(min(amount, info.st_size - offset))
        end = data.rfind(b'\n')
        if end < 0:
            # An oversized unterminated line must not consume each future cycle.
            advance = len(data) if len(data) >= MAX_FILE_BYTES else 0
            lines = []
            skipped += advance
        else:
            advance = end + 1
            lines = data[:advance].splitlines()
            if skipped and lines:
                lines = lines[1:]  # The bounded tail may start mid-line.
        return lines, {'inode': identity, 'offset': offset + advance}, {
            'rotated': rotated, 'bytes_read': len(data), 'skipped_bytes': skipped}


def access_allowances(demands, budget):
    """Max-min allocation: satisfy small tails before dividing scarce bytes."""
    result = [0] * len(demands)
    active = sorted((min(MAX_FILE_BYTES, max(0, need)), index)
                    for index, need in enumerate(demands) if need > 0)
    remaining = len(active)
    for need, index in active:
        grant = min(need, max(0, budget) // remaining)
        result[index] = grant
        budget -= grant
        remaining -= 1
    return result


def collect_access(out, state, domains, profile):
    old = state.get('access_files', {})
    new, seen, coverage = {}, set(), collections.Counter()
    sites = collections.defaultdict(collections.Counter)
    groups = collections.defaultdict(collections.Counter)
    budget = MAX_CYCLE_BYTES
    pending = state.get('traffic_incidents_v16', {})
    for site in list(pending):
        if site not in domains:
            del pending[site]
    candidates = []
    # Discover once, then share the existing budget across files with new data.
    # Scan only canonical top-level cPanel domlogs, never /home/virtfs or user symlinks.
    for root in profile['domlog_roots']:
        for path in sorted(Path(root).iterdir()):
            site = path.name.removesuffix('-ssl_log')
            if site not in domains or path.is_symlink() or not path.is_file():
                continue
            try:
                info = path.stat()
                key = (info.st_dev, info.st_ino)
                if key in seen:
                    continue
                seen.add(key)
                previous = old.get(str(path))
                offset = info.st_size if previous is None else previous['offset']
                if previous is not None and (previous.get('inode') != list(key) or offset > info.st_size):
                    offset = 0
                candidates.append((path, site, max(0, info.st_size - offset)))
            except (OSError, ValueError, RuntimeError):
                coverage['unreadable_files'] += 1
    # Rotation makes rounding and unused budget favor a different file each cycle.
    if candidates:
        start = state.get('access_round_robin', 0) % len(candidates)
        candidates = candidates[start:] + candidates[:start]
        state['access_round_robin'] = (start + 1) % len(candidates)
    demands = [need for _, _, need in candidates]
    allowances = access_allowances(demands, budget)
    reserved = sum(allowances)
    remaining = sum(need > 0 for need in demands)
    for index, (path, site, backlog) in enumerate(candidates):
        planned = allowances[index]
        # Unused capacity is available immediately. Growth after discovery may
        # share reserved bytes too, without starving the known remaining tails.
        free = max(0, budget - reserved)
        if backlog:
            share = planned * min(budget, reserved) // max(1, reserved)
            remaining -= 1
        else:
            share = min(budget, reserved) // max(1, remaining + 1)
        allowance = min(MAX_FILE_BYTES, free + share)
        reserved -= planned
        try:
            lines, position, quality = read_tail(path, old.get(str(path)), allowance)
            new[str(path)] = position
            budget -= quality['bytes_read']
            coverage.update(quality)
            coverage['files'] += 1
            for line in lines:
                if len(line) > 16384:
                    coverage['oversized_lines'] += 1
                    continue
                match = ACCESS.match(line.decode('utf-8', errors='replace'))
                if not match:
                    coverage['unparsed_lines'] += 1
                    continue
                values = match.groupdict()
                group = sites[site]
                group['requests'] += 1
                group['response_bytes'] += int(values['bytes']) if values['bytes'].isdigit() else 0
                group['errors_5xx'] += values['status'].startswith('5')
                group['errors_4xx'] += values['status'].startswith('4')
                group['post_requests'] += values['method'] == 'POST'
                route = route_group(values['url'])
                group['dynamic_requests'] += route != 'static'
                groups[site]['route:' + route] += 1
                groups[site]['agent:' + agent_group(values.get('ua') or '')] += 1
                groups[site]['status:' + values['status']] += 1
        except (OSError, ValueError, RuntimeError):
            coverage['unreadable_files'] += 1
    complete = not any(coverage[k] for k in ('skipped_bytes', 'rotated', 'initialized', 'unparsed_lines', 'unreadable_files', 'oversized_lines'))
    elapsed = max(1, time.time() - state.get('access_at', time.time()))
    for pending_site in state.get('traffic_incidents_v16', {}):
        if pending_site in domains:
            sites.setdefault(pending_site, collections.Counter())
    for site, counts in sites.items():
        out.log('site_traffic', site=site, user=domains[site], interval_seconds=round(elapsed, 3),
                coverage_complete=complete, breakdown=dict(groups[site]), **counts)
        for key in ('requests', 'dynamic_requests', 'errors_5xx', 'errors_4xx', 'response_bytes'):
            out.metric('duplika_site_' + key + '_per_second', counts[key] / elapsed,
                       site=site, user=domains[site])
    out.log('access_log_coverage', coverage_complete=complete, **dict(coverage))
    out.metric('duplika_access_skipped_bytes', coverage['skipped_bytes'])
    out.metric('duplika_access_read_bytes', coverage['bytes_read'])
    out.metric('duplika_access_max_file_backlog_bytes', max(demands, default=0))
    out.metric('duplika_access_parse_failures', coverage['unparsed_lines'])
    out.metric('duplika_access_coverage_complete', int(complete))
    state['access_files'], state['access_at'] = new, time.time()
    return dict(coverage)


def collect_errors(out, state, domains, profile):
    positions = state.get('error_files', {})
    observed_at = int(out.now)
    abort_slot = observed_at // 900
    aborts = state.setdefault('lsapi_aborts_v1', {'slot': abort_slot, 'accounts': {}})
    if aborts['slot'] != abort_slot:
        start = aborts['slot'] * 900
        for user, item in aborts['accounts'].items():
            out.log('web_error_summary', error_type='lsapi_abort', user=user, level='warning',
                    window_start=dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat(),
                    window_end=dt.datetime.fromtimestamp(start + 900, dt.timezone.utc).isoformat(),
                    first_observed_at=dt.datetime.fromtimestamp(item['first'], dt.timezone.utc).isoformat(),
                    last_observed_at=dt.datetime.fromtimestamp(item['last'], dt.timezone.utc).isoformat(),
                    **{key: item[key] for key in ('site', 'count', 'sample_pid', 'coverage')})
        aborts = state['lsapi_aborts_v1'] = {'slot': abort_slot, 'accounts': {}}
    for path_text in profile['error_logs']:
        try:
            lines, pos, quality = read_tail(Path(path_text), positions.get(path_text), 1024 * 1024)
            positions[path_text] = pos
            counts = collections.Counter()
            examples = {}
            for line in lines:
                msg = line[:16384].decode('utf-8', errors='replace')
                kind = None
                if re.search(r'(?i)(out of memory|cannot allocate memory)', msg): kind = 'memory_allocation_failure'
                elif re.search(r'(?i)(segfault|segmentation fault|corrupt|double free)', msg): kind = 'native_crash'
                elif re.search(r'(?i)(max.?children|max.?connections|reached.*max)', msg): kind = 'worker_limit'
                elif re.search(r'(?i)(timed out|timeout)', msg): kind = 'timeout'
                elif re.search(r'(?i)(fatal|uncaught)', msg): kind = 'php_fatal'
                elif re.search(r'(?i)Abort request processing by PID', msg): kind = 'lsapi_abort'
                if not kind:
                    continue
                match = re.search(r'#APVH_([^:\]\s]+)', msg)
                site = match[1].lower() if match and match[1].lower() in domains else ''
                key = (kind, site)
                counts[key] += 1
                pid = re.search(r'(?:processing by PID:|\bpid[=: ]+)\s*(\d+)', msg, re.I)
                if pid:
                    examples[key] = int(pid[1])
            abort_users = set()
            for (kind, site), count in counts.items():
                user = domains.get(site, '')
                pid = examples.get((kind, site))
                if kind != 'lsapi_abort' or not user:
                    out.log('web_error_summary', error_type=kind, site=site, user=user, count=count,
                            sample_pid=pid, coverage=quality, level='warning')
                    continue
                item = aborts['accounts'].setdefault(user, {'site': site, 'count': 0, 'sample_pid': None,
                                                            'first': observed_at, 'coverage': {}})
                if item['site'] != site:
                    item['site'] = ''
                item['count'] += count
                item['last'] = observed_at
                if pid is not None:
                    item['sample_pid'] = pid
                abort_users.add(user)
            for user in abort_users:
                coverage = aborts['accounts'][user]['coverage']
                for key, value in quality.items():
                    coverage[key] = (coverage.get(key, False) or value) if isinstance(value, bool) else coverage.get(key, 0) + value
        except OSError:
            out.log('collector_unavailable', component='global_error_log', path=path_text, level='warning')
    state['error_files'] = positions


KERNEL_OOM_WINDOW = 300
KERNEL_OOM_GRACE = 60
RESELLER_LVE_OFFSET = 1000000000
CPANEL_RESELLERS = Path('/var/cpanel/resellers')


def oom_identity(lve_id, accounts, users):
    if lve_id < RESELLER_LVE_OFFSET:
        user = users.get(lve_id)
        if user in accounts:
            return {'identity_scope': 'account', 'user': user}
    else:
        reseller = users.get(lve_id - RESELLER_LVE_OFFSET)
        if reseller and USER.fullmatch(reseller):
            try:
                with CPANEL_RESELLERS.open() as registry:
                    if any(line.partition(':')[0].strip() == reseller and ':' in line for line in registry):
                        return {'identity_scope': 'reseller', 'reseller': reseller}
            except OSError:
                pass
    return {'identity_scope': 'unknown'}


def record_kernel_event(out, state, record, now):
    message = record.get('MESSAGE', '')
    if not isinstance(message, str):
        return
    if re.search(r'(?i)(segfault|general protection fault)', message):
        out.log('kernel_event', error_type='native_crash', level='error')
        return
    if re.search(r'(?i)(I/O error|blk_update_request|blocked for more than)', message):
        out.log('kernel_event', error_type='disk_or_kernel_stall', level='error')
        return

    try:
        at = int(record.get('__REALTIME_TIMESTAMP', '')) // 1000000
    except (TypeError, ValueError):
        at = now
    memory = state.setdefault('kernel_oom_v1', {'windows': {}, 'victims': {}})
    victims = memory['victims']
    primary = re.search(r'\boom-kill:constraint=([A-Z_]+)', message)
    killed = re.search(r'\bkilled process\s+(\d+)\s+\(([^)]+)\)', message, re.I)
    group = task = pid = None
    if primary:
        group = re.search(r'(?:^|,)oom_memcg=([^,]+)', message)
        task = re.search(r'(?:^|,)task=([^,]+)', message)
        pid = re.search(r'(?:^|,)pid=(\d+)(?:,|$)', message)
        lves = re.findall(r'(?:^|/)lve(\d+)(?=/|$)', group[1]) if group else []
        if primary[1] != 'CONSTRAINT_MEMCG' or not lves:
            out.log('kernel_event', error_type='oom', oom_events=1, killed_processes=0,
                    identity_scope='server' if primary[1] == 'CONSTRAINT_NONE' else 'unknown',
                    oom_constraint=primary[1], level='error')
            return
        # For nested reseller and account cgroups, the last LVE is the constrained group.
        lve_id = int(lves[-1])
        process = task[1][:64] if task else 'unknown'
        window = at - at % KERNEL_OOM_WINDOW
        key = f'{window}:{lve_id}:{process}'
        limits = memory['windows'].setdefault(key, {
            'window_start': window, 'lve_id': lve_id, 'process': process,
            'oom_events': 0, 'killed_processes': 0, 'first_seen': at, 'last_seen': at,
        })
        limits['oom_events'] += 1
        limits['first_seen'] = min(limits['first_seen'], at)
        limits['last_seen'] = max(limits['last_seen'], at)
        if pid:
            victims[pid[1]] = [key, at]
    elif killed:
        previous = victims.pop(killed[1], None)
        if previous and 0 <= at - previous[1] <= KERNEL_OOM_GRACE and previous[0] in memory['windows']:
            limits = memory['windows'][previous[0]]
            limits['killed_processes'] += 1
            limits['last_seen'] = max(limits['last_seen'], at)
        else:
            out.log('kernel_event', error_type='oom', oom_events=0, killed_processes=1,
                    process=killed[2][:64], identity_scope='unknown', level='error')
    elif re.search(r'(?i)out of memory', message):
        out.log('kernel_event', error_type='oom', oom_context=True, level='error')


def flush_kernel_oom(out, state, now, accounts, users):
    memory = state.get('kernel_oom_v1')
    if not memory:
        return
    windows = memory['windows']
    for key, summary in list(windows.items()):
        if now >= summary['window_start'] + KERNEL_OOM_WINDOW + KERNEL_OOM_GRACE:
            identity = oom_identity(summary['lve_id'], accounts, users)
            out.log('kernel_event', error_type='oom', **summary, **identity, level='error')
            del windows[key]
    for pid, (key, at) in list(memory['victims'].items()):
        if key not in windows or now - at > KERNEL_OOM_GRACE:
            del memory['victims'][pid]


KERNEL_JOURNAL_BATCH = 500


def read_kernel_batch(args):
    # systemd 239 can stream forward from a cursor without a tail limit.
    with subprocess.Popen(args, stdout=subprocess.PIPE) as journal:
        try:
            with subprocess.Popen(['/usr/bin/head', '-n', str(KERNEL_JOURNAL_BATCH + 1)],
                                  stdin=journal.stdout, stdout=subprocess.PIPE) as head:
                journal.stdout.close()
                try:
                    raw, _ = head.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    head.kill()
                    raise
                if head.returncode:
                    raise subprocess.CalledProcessError(head.returncode, head.args)
            lines = raw.splitlines()
            if len(lines) > KERNEL_JOURNAL_BATCH:
                return lines[:KERNEL_JOURNAL_BATCH], True
            result = journal.wait(timeout=1)
            if result:
                raise subprocess.CalledProcessError(result, args)
            return lines, False
        finally:
            if journal.poll() is None:
                journal.kill()


def collect_kernel(out, state, accounts, users):
    now = int(time.time())
    since = max(now - 120, int(state.get('journal_at', now - 60)))
    previous_cursor = state.get('journal_cursor')
    args = ['/usr/bin/journalctl', '--no-pager', '-k', '-o', 'json',
            '--output-fields=MESSAGE', '--until', '@' + str(now)]
    args += ['--after-cursor', previous_cursor] if previous_cursor else ['--since', '@' + str(since)]
    lines, backlog = read_kernel_batch(args)
    watermark = since
    for line in lines:
        record = json.loads(line)
        cursor = record.get('__CURSOR')
        if not cursor or cursor == previous_cursor:
            continue
        record_kernel_event(out, state, record, now)
        state['journal_cursor'] = cursor
        try:
            watermark = int(record['__REALTIME_TIMESTAMP']) // 1000000
        except (KeyError, TypeError, ValueError):
            pass
    # Keep windows open while more entries from the same time can still arrive.
    flush_kernel_oom(out, state, watermark if backlog else now, accounts, users)
    state['journal_at'] = now


def collect_wordpress(out, state, profile):
    positions = state.setdefault('wordpress_files_v4', {})
    budget = 1024 * 1024
    for site in profile.get('wordpress', []):
        expiry = dt.datetime.fromisoformat(site['expires_at']).timestamp()
        if time.time() >= expiry:
            continue
        root = Path(site['docroot'])
        if root.is_symlink() or root.resolve() != root:
            raise RuntimeError('wordpress_docroot_changed')
        for path in (root / 'error_log', root / 'wp-content' / 'debug.log'):
            if not path.exists():
                continue
            if path.is_symlink() or path.resolve() != path:
                raise RuntimeError('wordpress_log_redirected')
            lines, position, quality = read_tail(path, positions.get(str(path)), budget)
            positions[str(path)] = position
            budget -= quality['bytes_read']
            counts = collections.Counter()
            for line in lines:
                if re.search(rb'(?i)(fatal error|uncaught)', line):
                    counts['fatal'] += 1
                elif re.search(rb'(?i)(out of memory|allowed memory size)', line):
                    counts['memory'] += 1
                elif re.search(rb'(?i)(timed out|timeout)', line):
                    counts['timeout'] += 1
            if counts or quality.get('skipped_bytes') or quality.get('rotated') or quality.get('initialized'):
                out.log('wordpress_error_summary', site=site['domain'], user=site['user'],
                        counts=dict(counts), coverage=quality, level='warning' if counts else 'info')
    return 'enabled' if profile.get('wordpress') else 'disabled'

PRESSURE_INTERVAL = 900
PRESSURE_THRESHOLD = 10
PRESSURE_RESOURCES = ('cpu', 'pmem', 'io', 'iops', 'ep', 'nproc')
ESSENTIAL_POLICY = 'essential-v1'


def pressure_window(now):
    # Closed UTC windows, with one minute for the local statistics writer.
    end = (int(now) - 60) // PRESSURE_INTERVAL * PRESSURE_INTERVAL
    return end - PRESSURE_INTERVAL, end


def pressure_rows(data):
    """Reject ambiguous schemas; never classify a failed query as no pressure."""
    if not isinstance(data, dict) or data.get('result') != 'success' or not isinstance(data.get('users'), list):
        raise RuntimeError('pressure:invalid_response')
    if len(data['users']) > 50000:
        raise RuntimeError('pressure:result_limit')
    result, seen = [], set()
    for row in data['users']:
        if not isinstance(row, dict) or not isinstance(row.get('faults'), dict):
            raise RuntimeError('pressure:missing_faults')
        if not set(row['faults']) & set(PRESSURE_RESOURCES + ('vmem',)):
            raise RuntimeError('pressure:unsupported_fault_schema')
        affected = {}
        for resource in PRESSURE_RESOURCES:
            section = row['faults'].get(resource)
            if section is None:
                continue  # Not supported/exposed is not zero faults.
            if not isinstance(section, dict) or 'lve' not in section:
                raise RuntimeError('pressure:invalid_fault_schema')
            faults = section['lve']
            if isinstance(faults, bool) or not isinstance(faults, (int, float)) or not math.isfinite(faults) or faults < 0 or int(faults) != faults:
                raise RuntimeError('pressure:invalid_fault_count')
            if faults <= PRESSURE_THRESHOLD:
                continue
            detail = {'faults': int(faults)}
            for source, dest in (('usage', 'usage_average'), ('limits', 'limit')):
                value = (row.get(source) or {}).get(resource, {})
                if not isinstance(value, dict):
                    raise RuntimeError('pressure:invalid_resource_schema')
                observed = number(value.get('lve'))
                if observed is not None:
                    detail[dest] = observed
            affected[resource] = detail
        if affected:
            user = row.get('username')
            if not isinstance(user, str) or not USER.fullmatch(user):
                raise RuntimeError('pressure:account_identity_unavailable')
            if user in seen:
                raise RuntimeError('pressure:duplicate_account')
            seen.add(user)
            mysql = {}
            for resource in ('cpu', 'io'):
                value = number(((row.get('usage') or {}).get(resource) or {}).get('mysql'))
                if value is not None:
                    mysql[resource + '_average'] = value
            result.append({'user': user, 'resources': affected, 'mysql': mysql})
    return result


def statistics_executable():
    tool = shutil.which('cloudlinux-statistics', path='/usr/sbin:/usr/bin:/sbin:/bin')
    if not tool:
        raise RuntimeError('pressure:tool_unavailable')
    resolved = Path(tool).resolve()
    for item in (Path(tool), resolved, *resolved.parents):
        info = item.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('pressure:unsafe_executable')
    return tool


def query_pressure(profile, now):
    if profile.get('capabilities', {}).get('lve_status') in ('not_supported', 'not_applicable', 'unavailable'):
        return None
    tool = statistics_executable()
    start, end = pressure_window(now)
    stamp = lambda value: dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime('%Y-%m-%d %H:%M')
    args = [tool, '--json', '--from', stamp(start), '--to', stamp(end),
            '--by-fault=any', '--threshold=10', '--limit=0']
    rows = pressure_rows(json.loads(command(args, timeout=40, utc=True)))
    return start, end, rows


DAILY_LVE_RESOURCES = PRESSURE_RESOURCES + ('vmem',)
DAILY_LVE_ZONE = dt.timezone(dt.timedelta(hours=-3))
DAILY_LVE_TIMEOUT_SECONDS = 45
DAILY_LVE_FAULT_THRESHOLD = 0
DAILY_LVE_START_BUDGET_SECONDS = 8


def reseller_summary(rows, keys):
    if not isinstance(rows, list):
        return None
    summary = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        name = row.get('name')
        if not isinstance(name, str) or not USER.fullmatch(name) or name in summary:
            return None
        faults, limits = row.get('faults'), row.get('limits')
        if not isinstance(faults, dict) or not isinstance(limits, dict):
            return None
        resources = {}
        for key in keys:
            if key not in faults or key not in limits:
                continue
            count, limit = faults[key], limits[key]
            if isinstance(count, dict):
                count = count.get('lve')
            if isinstance(limit, dict):
                limit = limit.get('lve')
            if (type(count) not in (int, float) or not 0 <= count <= 1000000000 or int(count) != count
                    or type(limit) not in (int, float) or not math.isfinite(limit) or limit < 0):
                return None
            resources[key] = {'faults': int(count), 'limit': limit}
        if not resources:
            return None
        summary[name] = resources
    return summary


def daily_lve_rows(data):
    if not isinstance(data, dict) or data.get('result') != 'success' or not isinstance(data.get('users'), list):
        raise RuntimeError('lve_daily:invalid_response')
    if len(data['users']) > 10000:
        raise RuntimeError('lve_daily:result_limit')
    accounts, skipped = {}, 0
    for row in data['users']:
        user = row.get('username') if isinstance(row, dict) else None
        if user == 'N/A':
            skipped += 1
            continue
        if not isinstance(user, str) or not USER.fullmatch(user) or user.lower() in accounts:
            raise RuntimeError('lve_daily:invalid_account')
        faults = row.get('faults')
        if not isinstance(faults, dict):
            raise RuntimeError('lve_daily:missing_faults')
        resources = {}
        for resource in DAILY_LVE_RESOURCES:
            section = faults.get(resource)
            if section is None:
                continue
            value = section.get('lve') if isinstance(section, dict) else None
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or int(value) != value:
                raise RuntimeError('lve_daily:invalid_fault')
            detail = {'faults': int(value)}
            for source, dest in (('usage', 'usage_average'), ('limits', 'limit')):
                values = row.get(source) or {}
                metric = values.get(resource) if isinstance(values, dict) else None
                measured = number(metric.get('lve')) if isinstance(metric, dict) else None
                if measured is not None and measured >= 0:
                    detail[dest] = measured
            resources[resource] = detail
        if not resources:
            raise RuntimeError('lve_daily:missing_resources')
        domain, owner = row.get('domain'), row.get('reseller')
        accounts[user.lower()] = {
            'user': user,
            'domain': domain if isinstance(domain, str) and len(domain) <= 253 and DOMAIN.fullmatch(domain.lower()) else '',
            'owner': owner if isinstance(owner, str) and USER.fullmatch(owner) else '',
            'resources': resources,
        }
    return [accounts[key] for key in sorted(accounts)], skipped


def daily_web_samples(rows, day, seconds, directory='/etc/apache2/logs/domlogs'):
    """Optional bounded main-domain evidence. Never emit peers, URLs or raw errors."""
    import collections
    import ipaddress
    import os
    import pwd
    import re
    import stat
    import time
    started, cpu = time.monotonic(), time.process_time()
    deadline = started + seconds
    stats = dict(version=2, bytes_read=0, eligible=len(rows), with_hits=0)
    reasons = collections.Counter()
    # Month abbreviations in Apache logs are English even under a Spanish locale.
    stamp = ('[%02d/%s/%04d:' % (day.day, 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()[day.month-1], day.year)).encode()
    allowed = {0}
    try:
        uid = pwd.getpwnam('nobody').pw_uid
        if uid > 0:
            allowed.add(uid)
    except (KeyError, OSError):
        pass
    def safe_dir():
        # Traverse only root-controlled directories, pin the final directory.
        path = os.path.realpath(directory)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open('/', flags)
        try:
            for part in path.split('/'):
                if not part:
                    continue
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
                s = os.fstat(fd)
                if s.st_uid or s.st_mode & 0o022:
                    raise PermissionError()
            return fd
        except Exception:
            os.close(fd)
            raise
    def sample(domain, fd):
        if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', domain) or '..' in domain:
            return dict(status='invalid_domain')
        paths, peers, hours = (collections.Counter() for _ in range(3))
        hits = bots = 0
        status = 'missing'
        for suffix in ('-ssl_log', ''):
            if time.monotonic() >= deadline:
                status = 'budget'
                break
            try:
                name = domain + suffix
                before = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(before.st_mode) or before.st_uid not in allowed or before.st_mode & 0o022:
                    status = 'unsafe'
                    continue
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as f:
                    s = os.fstat(f.fileno())
                    if not os.path.samestat(before, s) or not stat.S_ISREG(s.st_mode) or s.st_uid not in allowed or s.st_mode & 0o022:
                        status = 'unsafe'
                        continue
                    offset = max(0, s.st_size - 65536)
                    f.seek(offset)
                    data = f.read(65536)
                    stats['bytes_read'] += len(data)
            except FileNotFoundError:
                continue
            except OSError:
                status = 'read_error'
                continue
            if status == 'missing':
                status = 'no_matching_entries' if data else 'empty'
            elif data and status == 'empty':
                status = 'no_matching_entries'
            if offset:
                data = data.partition(b'\n')[2]
            for i, line in enumerate(data.splitlines()):
                if i % 16 == 0 and time.monotonic() >= deadline:
                    status = 'budget'
                    break
                if stamp not in line:
                    continue
                parts = line[:2048].split(b'"', 6)
                if len(parts) < 3 or stamp not in parts[0]:
                    continue
                hour = parts[0].partition(stamp)[2][:2]
                req = parts[1].split()
                if len(req) < 2 or len(hour) != 2 or not hour.isdigit() or int(hour) > 23:
                    continue
                try:
                    peer = ipaddress.ip_address(parts[0].split()[0].decode('ascii'))
                except (IndexError, ValueError):
                    continue
                path = req[1].partition(b'?')[0].lower()
                if path.startswith(b'/wp-json/'):
                    key = '/wp-json/*'
                elif path in (b'/wp-cron.php', b'/wp-admin/admin-ajax.php', b'/xmlrpc.php', b'/wp-login.php'):
                    key = path.decode('ascii')
                elif path.endswith((b'.jpg', b'.png', b'.webp', b'.js', b'.css', b'.woff2', b'.svg', b'.ico')):
                    key = 'static'
                else:
                    key = 'other'
                paths[key] += 1
                peers[peer] += 1
                hours[hour.decode('ascii')] += 1
                hits += 1
                if len(parts) > 5 and re.search(br'bot|crawl|spider|slurp', parts[5], re.I):
                    bots += 1
        if not hits:
            return dict(status=status)
        return dict(status='sampled' if status not in ('budget', 'read_error', 'unsafe') else status,
                    hits=hits, bots=bots, peak=hours.most_common(1)[0][0],
                    top_ip_hits=max(peers.values()), paths=dict(paths))
    fd = None
    try:
        if rows:
            fd = safe_dir()
        for row in sorted(rows, key=lambda r: -sum(v['faults'] for v in r['resources'].values())):
            if time.monotonic() >= deadline:
                result = dict(status='budget')
            else:
                try:
                    result = sample(row.get('domain', '').lower(), fd)
                except Exception:
                    result = dict(status='error')
            row['web_sample'] = dict(result, partial=True, scope='main_domain_tail')
    except Exception:
        for row in rows:
            row.setdefault('web_sample', dict(status='directory_error', partial=True))
    finally:
        if fd is not None:
            os.close(fd)
    for row in rows:
        result = row['web_sample']
        reasons[result['status']] += 1
        stats['with_hits'] += int(bool(result.get('hits')))
    stats.update(statuses=dict(reasons), elapsed_ms=int((time.monotonic()-started)*1000),
                 cpu_ms=int((time.process_time()-cpu)*1000))
    return stats


def collect_daily_lve(out, state, profile, now):
    if profile.get('capabilities', {}).get('lve_status') != 'available':
        return 'not_supported'
    local = dt.datetime.fromtimestamp(now, DAILY_LVE_ZONE)
    today = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if local - today < dt.timedelta(minutes=20):
        return 'waiting'
    start = today - dt.timedelta(days=1)
    day = start.date().isoformat()
    entry = state.setdefault('daily_lve_v38', {})
    if entry.get('day', '') >= day:
        return 'available'
    if 0 <= now - entry.get('attempt_at', 0) < 900:
        return 'retry_pending'
    entry['attempt_at'] = now
    try:
        tool = statistics_executable()
        args = [tool, '--json', '--from', start.astimezone(dt.timezone.utc).strftime('%Y-%m-%d %H:%M'),
                '--to', today.astimezone(dt.timezone.utc).strftime('%Y-%m-%d %H:%M'), '--limit=0', '--show', 'all']
        statistics = json.loads(command(args, timeout=DAILY_LVE_TIMEOUT_SECONDS, utc=True))
        rows, skipped = daily_lve_rows(statistics)
        resellers = reseller_summary(statistics.get('resellers'), DAILY_LVE_RESOURCES)
        report_id = str(int(now * 1000000))
        report = dict(report_date=day, report_id=report_id, report_schema=1,
                      window_start=int(start.timestamp()), window_end=int(today.timestamp()))
        published = 0
        if socket.getfqdn().lower().endswith('.duplika.com'):
            eligible = [r for r in rows if sum(v['faults'] for v in r['resources'].values()) > DAILY_LVE_FAULT_THRESHOLD]
            try:
                web_stats = daily_web_samples(eligible, start.date(), 3)
            except Exception:
                web_stats = {'version': 2, 'error': True}
        else:
            web_stats = None
        for row in rows:
            faults = sum(resource['faults'] for resource in row['resources'].values())
            if faults > DAILY_LVE_FAULT_THRESHOLD:
                out.log('account_resource_daily', **report, **row)
                published += 1
        out.log('account_resource_daily_complete', publisher='cloudlinux_observer', **report, account_count=published,
                evaluated_account_count=len(rows), **({'web_coverage': web_stats} if web_stats is not None else {}), fault_threshold=DAILY_LVE_FAULT_THRESHOLD,
                skipped_placeholders=skipped, **({'reseller_resources': resellers} if resellers is not None else {}))
        entry['day'] = day
        return 'available'
    except Exception as error:
        diagnostic = error_diagnostic(error)
        if str(error) in ('lve_daily:invalid_response', 'lve_daily:result_limit', 'lve_daily:invalid_account',
                          'lve_daily:missing_faults', 'lve_daily:invalid_fault', 'lve_daily:missing_resources'):
            diagnostic['reason'] = str(error)
        out.log('collector_error', component='lve_daily', **diagnostic, level='warning')
        # Keep the other readers running while the daily report awaits retry.
        return 'retry_pending'


def scheduled_daily_lve(out, state, profile, now, elapsed):
    if profile.get('capabilities', {}).get('lve_status') in ('not_supported', 'not_applicable', 'unavailable'):
        return None
    if profile.get('daily_lve_external') and Path('/etc/cron.d/duplika-lve-daily').is_file():
        return 'external_cron'
    entry = state.setdefault('daily_lve_v38', {})
    if elapsed < DAILY_LVE_START_BUDGET_SECONDS:
        entry['status'] = collect_daily_lve(out, state, profile, now)
    # Skipping a busy cycle does not represent a state change.
    return entry.get('status')


def essential_inventory(state):
    paths = (Path('/etc/userdomains'), Path('/etc/passwd'))
    fingerprint = []
    for path in paths:
        info = path.stat()
        fingerprint.append([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns])
    cached = state.get('inventory_v27')
    if cached is None or cached.get('fingerprint') != fingerprint:
        domains, accounts, users = inventory()
        # Never persist passwd records, only the uid/name mapping needed by diagnostics.
        cached = {'fingerprint': fingerprint, 'domains': domains, 'accounts': sorted(accounts),
                  'users': {str(k): v for k, v in users.items()}}
        state['inventory_v27'] = cached
    return cached['domains'], set(cached['accounts']), {int(k): v for k, v in cached['users'].items()}


def active_diagnostic(now, accounts):
    path = STATE / 'diagnostic.json'
    if not path.exists():
        return None
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise RuntimeError('diagnostic:unsafe_selection')
    item = json.loads(path.read_text())
    if not isinstance(item, dict) or any(isinstance(item.get(key), bool) or not isinstance(item.get(key), (int, float)) or not math.isfinite(item[key]) for key in ('expires_at', 'created_at')):
        raise RuntimeError('diagnostic:invalid_selection')
    if item['expires_at'] <= now:
        return None
    if not 0 <= now - item.get('created_at', 0) < 3600 or item['expires_at'] - item['created_at'] > 3600:
        raise RuntimeError('diagnostic:invalid_lifetime')
    if item.get('user') not in accounts or not isinstance(item.get('readers'), list) or not set(item['readers']) <= {'access', 'processes', 'lve', 'wordpress'}:
        raise RuntimeError('diagnostic:invalid_scope')
    return item


def main_essential(profile, state, out, started):
    now = time.time()
    domains, accounts, users = essential_inventory(state)
    components = {'processes': 'disabled', 'access': 'disabled', 'wordpress': 'disabled'}
    if profile.get('disk_io_observer'):
        components['disk_io'] = collect_disk_io(out, state, now, state['boot_id'], profile.get('disk_io_generation'))
    components['lve'] = 'daily_only' if profile.get('capabilities', {}).get('lve_status') == 'available' else 'not_supported'
    components['errors'] = 'disabled'
    readers = [('kernel', lambda: collect_kernel(out, state, accounts, users))]
    if not profile.get('base_monitoring') or profile.get('capabilities', {}).get('os_id') == 'cloudlinux':
        readers.append(('errors', lambda: collect_errors(out, state, domains, profile)))
    for name, function in readers:
        try:
            components[name] = function()
        except Exception as error:
            components[name] = 'failed'
            out.log('collector_error', component=name, **error_diagnostic(error), level='warning')
    diagnostic = None
    try:
        diagnostic = active_diagnostic(now, accounts)
        if diagnostic:
            selected = {k: v for k, v in domains.items() if v == diagnostic['user']}
            scope = state.setdefault('diagnostic_v27', {})
            if scope.get('selection_at') != diagnostic['created_at']:
                scope = {'selection_at': diagnostic['created_at']}
                state['diagnostic_v27'] = scope
            if 'access' in diagnostic['readers']:
                components['access'] = collect_access(out, scope, selected, profile)
            if 'processes' in diagnostic['readers']:
                components['processes'] = collect_processes(out, scope, selected, {diagnostic['user']}, users, {diagnostic['user']})
            if 'lve' in diagnostic['readers']:
                components['diagnostic_lve'] = collect_lve(out, profile, {diagnostic['user']})
            if 'wordpress' in diagnostic['readers']:
                scoped_profile = dict(profile, wordpress=[site for site in profile.get('wordpress', [])
                    if site['user'] == diagnostic['user'] and site['domain'] in selected])
                components['wordpress'] = collect_wordpress(out, scope, scoped_profile)
        else:
            state.pop('diagnostic_v27', None)
    except Exception as error:
        components['diagnostic'] = 'failed'
        out.log('collector_error', component='diagnostic', **error_diagnostic(error), level='warning')
    if not 0 <= now - state.get('inventory_sent_at_v27', 0) < 43200:
        out.metric('duplika_cpanel_accounts', len(accounts))
        out.metric('duplika_cpanel_domains', len(domains))
        state['inventory_sent_at_v27'] = now
    # Defer the daily query when other readers already used the cycle budget.
    daily_status = scheduled_daily_lve(out, state, profile, now, time.monotonic() - started)
    if daily_status is not None:
        components['lve_daily'] = 'failed' if daily_status == 'retry_pending' else daily_status
    finish_essential(out, state, started, now, components, diagnostic, ESSENTIAL_POLICY,
                     accounts=len(accounts), domains=len(domains))


def read_swap(path=Path('/proc/meminfo')):
    fields = {}
    for line in path.read_text().splitlines():
        key, _, rest = line.partition(':')
        if key in ('SwapTotal', 'SwapFree'):
            parts = rest.split()
            if len(parts) != 2 or parts[1] != 'kB' or not parts[0].isascii() or not parts[0].isdigit():
                raise ValueError('invalid_swap_field')
            fields[key] = int(parts[0]) * 1024
    if len(fields) != 2 or fields['SwapFree'] > fields['SwapTotal']:
        raise ValueError('invalid_swap_sample')
    return fields['SwapTotal'], fields['SwapTotal'] - fields['SwapFree']


def main_dedicated(profile, state, out, started):
    now = time.time()
    components = dict.fromkeys(('processes', 'lve', 'access', 'wordpress', 'kernel', 'errors'), 'disabled')
    if profile.get('disk_io_observer'):
        components['disk_io'] = collect_disk_io(out, state, now, state['boot_id'], profile.get('disk_io_generation'))
    if profile.get('swap_counter_observer'):
        try:
            total, used = read_swap()
        except (OSError, ValueError):
            components['swap'] = 'failed'
        else:
            out.metric('memory_swap_total_bytes', total)
            out.metric('memory_swap_used_bytes', used)
            components['swap'] = 'available'
    finish_essential(out, state, started, now, components, None, 'dedicated-host-v1')


def read_oom_kill(path=Path('/proc/vmstat')):
    with path.open() as rows:
        for row in rows:
            fields = row.split()
            if fields and fields[0] == 'oom_kill':
                if len(fields) == 2 and fields[1].isascii() and fields[1].isdigit():
                    return int(fields[1])
                break
    return None


def finish_essential(out, state, started, now, components, diagnostic, policy, **inventory_counts):
    import resource
    if out.profile.get('oom_counter_observer'):
        try:
            count = read_oom_kill()
        except OSError:
            count = None
        if count is None:
            components['oom_counter'] = 'failed'
        else:
            out.counter('memory_oom_kill_events_total', count)
            components['oom_counter'] = 'available'
    usage, children = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    duration = time.monotonic() - started
    out.metric('duplika_collector_cpu_with_children_seconds', usage.ru_utime + usage.ru_stime + children.ru_utime + children.ru_stime)
    out.metric('duplika_collector_peak_rss_bytes', usage.ru_maxrss * 1024)
    out.metric('duplika_collector_duration_seconds', duration)
    out.metric('duplika_collector_heartbeat', 1)
    failed = [name for name, value in components.items() if value == 'failed' or value is False]
    status = 'degraded' if failed else 'ok'
    out.metric('duplika_collector_failed_components', len(failed))
    if policy != 'dedicated-host-v1':
        out.metric('duplika_monitoring_policy_essential', 1)
        out.metric('duplika_monitoring_diagnostic_active', int(bool(diagnostic)))
    out.log('collector_heartbeat', status=status, components=components, **inventory_counts)
    out.flush()
    atomic_json(STATE / 'collector-health.json', {'at': time.time(), 'started_at': now,
        'agent_version': COLLECTOR_RELEASE, 'monitoring_policy': policy, 'components': components,
        'status': status, 'boot_id': state['boot_id']})
    atomic_json(STATE / 'state.json', state)
    print(json.dumps({'status': status, 'policy': policy, 'components': components,
                      'logs': len(out.logs), 'metrics': len(out.metrics)}))


def main():
    if os.geteuid() != 0:
        raise RuntimeError('collector_requires_root')
    profile = read_json(BASE / 'profile.json', {})
    with open(STATE / 'collector.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = read_json(STATE / 'state.json', {})
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        if state.get('boot_id') != boot:
            state.pop('resource_samples_v16', None)
            state.pop('proc', None)
            state.pop('proc_uptime', None)
            state.pop('log_policy_v2', None)
        state['boot_id'] = boot
        for obsolete in ('traffic_pending_v4', 'event_policy_v4', 'log_policy_v2'):
            state.pop(obsolete, None)
        if profile.get('monitoring_policy') == ESSENTIAL_POLICY:
            # Retain reader offsets for rollback, not unused PID snapshots/traffic state.
            for obsolete in ('proc', 'proc_uptime', 'resource_samples_v16', 'traffic_incidents_v16', 'process_detail_v21'):
                state.pop(obsolete, None)
        out = Output(profile, state)
        started = time.monotonic()
        if profile.get('monitoring_policy') == ESSENTIAL_POLICY:
            if profile.get('dedicated_host'):
                return main_dedicated(profile, state, out, started)
            return main_essential(profile, state, out, started)
        domains, accounts, users = inventory()
        components = {}
        started_wall = time.time()
        for name, fn in [
            ('processes', lambda: sampled_component(out, state, 'processes',
                lambda: collect_processes(out, state, domains, accounts, users), started_wall)),
            ('lve', lambda: sampled_component(out, state, 'lve',
                lambda: collect_lve(out, profile), started_wall)),
            ('access', lambda: collect_access(out, state, domains, profile)),
            ('errors', lambda: collect_errors(out, state, domains, profile)),
            ('kernel', lambda: collect_kernel(out, state, accounts, users)),
            ('wordpress', lambda: collect_wordpress(out, state, profile))]:
            try:
                components[name] = fn()
            except Exception as error:
                components[name] = 'failed'
                out.log('collector_error', component=name, **error_diagnostic(error), level='warning')
        duration = time.monotonic() - started
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF)
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        out.metric('duplika_collector_cpu_seconds', usage.ru_utime + usage.ru_stime)
        out.metric('duplika_collector_peak_rss_bytes', usage.ru_maxrss * 1024)
        out.metric('duplika_collector_cpu_with_children_seconds',
                   usage.ru_utime + usage.ru_stime + children.ru_utime + children.ru_stime)
        # Largest child RSS, not simultaneous total memory. Cgroup accounting measures the unit.
        out.metric('duplika_collector_children_peak_rss_bytes', children.ru_maxrss * 1024)
        out.metric('duplika_cpanel_accounts', len(accounts))
        out.metric('duplika_cpanel_domains', len(domains))
        failed = [name for name, value in components.items() if value == 'failed' or value is False]
        status = 'degraded' if failed else 'ok'
        out.log('collector_heartbeat', status=status, duration_seconds=round(duration, 3), accounts=len(accounts),
                domains=len(domains), components=components, installation_id=profile['installation_id'],
                suppressed_summary_logs=dict(out.suppressed))
        out.metric('duplika_collector_duration_seconds', duration)
        out.metric('duplika_collector_heartbeat', 1)
        out.metric('duplika_collector_failed_components', len(failed))
        out.flush()
        atomic_json(STATE / 'collector-health.json', {'at': time.time(), 'started_at': started_wall,
            'agent_version': COLLECTOR_RELEASE, 'components': components, 'status': status, 'boot_id': boot})
        atomic_json(STATE / 'state.json', state)
        print(json.dumps({'status': status, 'duration_seconds': round(duration, 3),
                          'components': components, 'logs': len(out.logs), 'metrics': len(out.metrics)}))


if __name__ == '__main__':
    main()
