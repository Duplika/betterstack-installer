"""Hourly maintenance observations; never patch, reboot or change services."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import re
import tempfile
import time
from capabilities import run, trusted_executable


WHM = Path('/usr/local/cpanel/bin/whmapi1')
UPDATE_NAME = re.compile(r'update(?:\.[0-9]+){1,3}\.log')
UPDATE_LOGS = Path('/var/cpanel/updatelogs')


def whm_reboot(runner, finder):
    failed = dict(reboot_recommended=None, reboot_status='unknown', reason='whm_probe_failed')
    try:
        executable = finder(str(WHM))
        if not executable:
            return failed
        proc = runner([executable, '--output=json', 'system_needs_reboot'], timeout=75)
        if proc.returncode:
            return failed
        response = json.loads(proc.stdout)
        data = response['data']
        flag = data['needs_reboot']
        if response['metadata']['result'] != 1 or type(flag) is not int or flag not in (0, 1):
            return failed
        details = data.get('details') or {}
        reasons = [k for k in ('kernel', 'updates', 'quotas') if details.get(k)]
        if any(v for k, v in details.items() if k not in reasons):
            reasons.append('other')
        result = dict(reboot_recommended=bool(flag), reboot_status='indicated' if flag else 'not_indicated',
                      reason=('whm_' + '_'.join(reasons or ['unspecified'])) if flag else 'whm_no_hint')
        updates = details.get('updates')
        if isinstance(updates, dict):
            result['packages'] = sorted(k for k in updates if re.fullmatch(r'[a-zA-Z0-9_.+-]{1,80}', k))[:32]
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return failed


ROUNDCUBE_TASK = 'repair_roundcube_sqlite_17'
QUOTA_PATH = re.compile(r'/home\d*/([A-Za-z0-9_-]{1,32})/(?:\.cpanel/|etc/)')


# A generic IOERR alone is ambiguous. Require the same database in both
# positions of cPanel's exception and EDQUOT for its owner in this run.
MAILBOX_IO = re.compile(
    r'(?P<db>/home\d*/(?P<account>[a-z][a-z0-9_-]{0,31})/etc/'
    r'(?:[\w.-]+/)?[\w.+-]+\.rcube\.db): Cpanel::Exception::Database::Error/'
    r'\(XID [a-z0-9]+\) The system received an error from the “SQLite” database '
    r'“(?P=db)”: (?:SQLITE_IOERR \(disk I/O error\)|SQLITE_CANTOPEN \(unable to open database file\))'
)


def taskrun_outcome(path):
    """Only positively identified quota errors can excuse a failed Roundcube task."""
    accounts = set()
    mailbox_accounts = set()
    failures = []
    roundcube = False
    unexplained = False
    finished = False
    reached_end = False
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        if before.st_size > 32 * 1024 * 1024:
            return accounts, 'taskrun', False
        for raw in stream:
            if len(raw) > 65536:
                unexplained = True
                continue
            line = raw.decode('utf-8', errors='replace').rstrip()
            if not line:
                continue
            if line.startswith('[Starting '):
                roundcube = line == f'[Starting {ROUNDCUBE_TASK}]'
            failed = re.fullmatch(r'\[[^\]]+\]\s+W Failed to perform ([\w-]+)', line)
            if failed:
                failures.append(failed[1])
                continue
            if roundcube and 'Disk quota exceeded' in line and not line.startswith((' ', '\t')):
                account = QUOTA_PATH.search(line)
                if account and re.search(r'(?:because of an error: |: )Disk quota exceeded\.?$', line):
                    accounts.add(account[1])
                    continue
            mailbox = MAILBOX_IO.fullmatch(line) if roundcube else None
            if mailbox:
                mailbox_accounts.add(mailbox['account'])
                continue
            if re.match(r'^\[[^\]]+\]\s+100% complete$', line):
                reached_end = True
            finished = bool(re.fullmatch(r'\[Finished post \([\d.]+ seconds\)\]', line))
            if roundcube and (line.startswith('[Finished ') or '[Finished '+ROUNDCUBE_TASK+']' in line):
                roundcube = False
            # Perl stack frames are continuations. The exception itself is on the
            # unindented line, which must be accounted for independently.
            if re.match(r'^\s+(?:at /|[\w:]+\(.*\) called at /|eval \{\.\.\.\} called at /)', line):
                continue
            if line == 'Roundcube SQLite recovery did not finish. See the mailbox errors in the update log.':
                continue
            if line == f'Failed to perform.[Finished {ROUNDCUBE_TASK}]':
                continue
            if re.fullmatch(r'\[[^\]]+\]\s+W post relies on '+ROUNDCUBE_TASK+r'\. However, '+ROUNDCUBE_TASK+r' has not run, and the upgrade process is past the point of no return\. The upgrade will continue\.',line):
                continue
            if re.fullmatch(r'\[[^\]]+\]\s+The Administrator will be notified to review this output when this script completes', line):
                continue
            if roundcube and not (
                line == "Already performed." or
                line == f'[Starting {ROUNDCUBE_TASK}]'
                or re.fullmatch(r'(?:Running|Completed) Task: .{0,2}'+ROUNDCUBE_TASK+r'.{0,2}(?: in [\d.]+ second\(s\))?\.', line)
            ):
                unexplained = True
            if re.search(r'Exception::|SQLITE_[A-Z]+|\b(?:error|fatal|failed|unable|denied)\b|^\[[^\]]+\]\s+[EFW]\s', line, re.I):
                unexplained = True
        after = os.fstat(stream.fileno())
    stable = (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    completed = reached_end and finished and stable
    other = next((name for name in failures if name != ROUNDCUBE_TASK), None)
    if other:
        return accounts, other, False
    if mailbox_accounts - accounts:
        return accounts, 'roundcube_sqlite_unconfirmed', False
    if unexplained or (failures and not accounts):
        return accounts, (failures or ['taskrun'])[0], False
    return accounts, None, completed


def companion_taskrun(directory, sanity_time):
    # cPanel launches taskrun from its final sanity-check step. Only pair a
    # unique timestamped file at that boundary, never the newest arbitrary log.
    if not sanity_time:
        return None
    stamp = datetime.strptime(sanity_time, '%Y-%m-%d %H:%M:%S %z').astimezone(timezone.utc)
    paths = [directory / (stamp + timedelta(seconds=i)).strftime('taskrun-%Y%m%d%H%M%S.log') for i in range(3)]
    found = [path for path in paths if path.is_file() and not path.is_symlink()]
    return found[0] if len(found) == 1 else None


def maintenance_run(path):
    # A bounded scan must never certify a partial log as successful.
    flags = set()
    task = None
    quota_accounts = set()
    quota_cleanup = False
    sanity_time = None
    with path.open('rb') as stream:
        stat = os.fstat(stream.fileno())
        if stat.st_size > 32 * 1024 * 1024:
            return {'status': 'unknown', 'at': int(stat.st_mtime)}
        for raw in stream:
            line = raw[:16384].decode('utf-8', errors='replace')
            sanity = re.fullmatch(r'\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{4})\]\s+Running sanity check scripts\s*', line)
            if sanity:
                sanity_time = sanity[1]
            # Only the explicit account cache EDQUOT and its own cleanup summary
            # are recoverable. A separate error in the same run still wins.
            nested = re.match(r'^\[[^\]]+\]\s+\[/usr/local/cpanel/scripts/updatenow\]\s+\[\d+\]\s+(?:([WEF])\s+)?(.*)', line)
            if nested:
                severity, message = nested.groups()
                quota = re.fullmatch(r'Could not generate new API permissions cache file for [“"]([a-zA-Z0-9_-]{1,32})[”"] because .*\bdisk quota exceeded[”".\s]*', message, re.I)
                if severity in (None, 'W') and quota:
                    quota_accounts.add(quota[1])
                elif severity in ('E', 'F') or re.match(r'(?:Could not|Failed to|Unable to)\b', message, re.I):
                    flags.add('error')
            if re.fullmatch(r'\[[^\]]+\]\s+\[/usr/local/cpanel/scripts/updatenow\]\s+The [“"]/usr/local/cpanel/scripts/updatenow[”"] command failed with exit code 1\.\s*', line):
                quota_cleanup = bool(quota_accounts)
            failed_task = re.match(r'^\[[^\]]+\]\s+W Failed to perform ([a-zA-Z0-9_-]{1,80})\s*$', line)
            if failed_task:
                flags.add('error')
                task = task or failed_task[1]
            if quota_cleanup and re.fullmatch(r'\[[^\]]+\] E Post-sync cleanup has ended, however it did not exit cleanly\. Please check the logs for an indication of what happened\s*', line):
                quota_cleanup = False
                continue
            if re.match(r'^\[[^\]]+\]\s+(?:E\s|W\s+\[FATAL\])', line) or 'did not exit cleanly' in line:
                flags.add('error')
                match = re.search(r'(?:\[/usr/local/cpanel/scripts/|[“"]scripts/)([a-zA-Z0-9_-]{1,80})', line)
                if match and not task:
                    task = match[1]
            if re.match(r'^\[[^\]]+\]\s+(?:Pre |Post )?Maintenance completed successfully\s*$', line, re.I):
                flags.add('clean')
            if re.match(r'^\[[^\]]+\]\s+(?:cPanel update completed|Completed all updates)\s*$', line):
                flags.add('complete')
        changed = stat.st_size != os.fstat(stream.fileno()).st_size
    companion = companion_taskrun(path.parent, sanity_time)
    if companion:
        accounts, failure, completed = taskrun_outcome(companion)
        quota_accounts.update(accounts)
        if failure:
            flags.add('error')
            task = task or failure
        elif completed and not changed:
            flags.add('complete')
        else:
            flags.discard('complete')
    status = 'incomplete'
    if 'error' in flags:
        status = 'failed'
    elif not changed and {'clean', 'complete'} <= flags:
        status = 'ok'
    result = {'status': status, 'at': int(stat.st_mtime)}
    if quota_accounts:
        result['quota_accounts'] = sorted(quota_accounts)
    if task:
        result['task'] = task
    return result


def cpanel_maintenance(directory, previous, now):
    result = {'status': 'unknown', 'last_success': previous.get('last_success')}
    try:
        path = (directory / 'last').resolve(strict=True)
        if path.parent != directory or not UPDATE_NAME.fullmatch(path.name) or not path.is_file():
            raise ValueError('unexpected_update_log')
        result.update(maintenance_run(path), run=path.stem)
        if result['status'] == 'ok':
            result['last_success'] = result['at']
        elif result['last_success'] is None:
            # Bootstrap from recent completed runs after an installation or upgrade.
            candidates = sorted((p for p in directory.glob('update.*.log') if UPDATE_NAME.fullmatch(p.name)),
                                key=lambda p: p.lstat().st_mtime, reverse=True)
            for old in candidates[:5]:
                if old != path and not old.is_symlink() and UPDATE_NAME.fullmatch(old.name):
                    record = maintenance_run(old)
                    if record['status'] == 'ok':
                        result['last_success'] = record['at']
                        break
    except (OSError, ValueError, RuntimeError):
        pass
    first_seen = previous.get('maintenance_first_seen') or int(now)
    result['first_seen'] = first_seen
    stamp = result['last_success'] or first_seen
    result['success_overdue'] = now - stamp > 36 * 3600
    if result['last_success'] is None and not result['success_overdue']:
        result['success_overdue'] = None
    return result


# /run is cleared at boot and read-only in the publishing service.
REBOOT_FILE = Path('/run/duplika-betterstack-whm-reboot.json')


def record_whm_reboot(path=REBOOT_FILE):
    observation = whm_reboot(run, trusted_executable)
    record = {'observed_at': int(time.time()), 'observation': observation}
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(record, stream)
            stream.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def observe(path=REBOOT_FILE, now=None):
    unknown = {'reboot_recommended': None, 'reboot_status': 'unknown', 'reason': 'whm_cache_unavailable'}
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
            return unknown
        record = json.loads(path.read_bytes())
        age = (time.time() if now is None else now) - record['observed_at']
        if not 0 <= age <= 7200:
            return dict(unknown, reason='whm_cache_expired')
        result = record['observation']
        if not isinstance(result, dict) or result.get('reboot_status') not in ('unknown', 'indicated', 'not_indicated'):
            return unknown
        return result
    except (OSError, ValueError, KeyError, TypeError):
        return unknown


MAINTENANCE_SCHEMA = 4


# Daily, read-only LiteSpeed maintenance. No vendor shell scripts are executed.
# Keep this in the existing integrity-checked runtime so old transports do not change.
def numeric_version(value):
    import re
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}', value):
        raise ValueError('invalid_version')
    return tuple(map(int, value.split('.'))) + (0,) * (4 - len(value.split('.')))


def maintenance_text(path, reader, limit=16384):
    value = reader(Path(path))
    if len(value) > limit:
        raise ValueError('metadata_too_large')
    return value.decode('ascii').strip()


def catalog_text(url):
    """Fixed HTTPS origins, no redirects/proxies/curlrc, bounded body/time."""
    allowed = ('https://update.litespeedtech.com/ws/latest.php',
               'https://pecl.php.net/rest/r/timezonedb/stable.txt')
    if url not in allowed:
        raise ValueError('catalog_not_allowed')
    curl = trusted_executable('curl')
    if not curl:
        raise RuntimeError('curl_unavailable')
    result = run([curl, '-q', '--fail', '--silent', '--show-error',
        '--proto', '=https', '--tlsv1.2', '--connect-timeout', '3', '--max-time', '6',
        '--max-filesize', '16384', '--noproxy', '*', url], timeout=8)
    if result.returncode or result.stderr.strip() or len(result.stdout) > 16384:
        raise RuntimeError('catalog_failed')
    return result.stdout.strip()


def litespeed_home(reader):
    import re
    config = Path('/usr/local/cpanel/whostmgr/docroot/cgi/lsws/LSWS_HOME.config')
    home = Path('/usr/local/lsws')
    if config.exists() or config.is_symlink():
        # Unlike the vendor updater, do not silently fall back after bad config.
        text = maintenance_text(config, reader)
        lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith('#')]
        if not lines or not lines[0].startswith('LSWS_HOME='):
            raise ValueError('home_config_invalid')
        value = lines[0].split('=', 1)[1]
        if not re.fullmatch(r'/[A-Za-z0-9/._-]+', value) or '..' in value:
            raise ValueError('home_config_invalid')
        home = Path(value)
    # No runtime process scan, binaries, network, PHP or catalogs on absent hosts.
    if not (home / 'bin/lshttpd').exists():
        return None
    if not trusted_executable(str(home / 'bin/lshttpd')):
        raise ValueError('binary_untrusted')
    return home


def vendor_release(home):
    """Read only the vendor's lsadm-owned edition marker, never executable code.

    Open relative to a pinned directory fd; forbid symlinks, special files,
    writable-by-other metadata and unexpected owners. No trust is inherited by
    binaries, INI, modules, credentials or agent integrity files.
    """
    import os
    import pwd
    import stat
    owners = {0}
    try:
        owners.add(pwd.getpwnam('lsadm').pw_uid)
    except KeyError:
        pass
    directory = os.open(str(home / 'autoupdate'), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent = os.fstat(directory)
        if parent.st_uid not in owners or parent.st_mode & 0o022:
            raise ValueError('vendor_directory_unsafe')
        fd = os.open('release', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid not in owners
                    or info.st_mode & 0o022 or info.st_size > 256):
                raise ValueError('vendor_release_unsafe')
            value = os.read(fd, 257)
            if len(value) > 256:
                raise ValueError('vendor_release_too_large')
            return value.decode('ascii').strip()
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def ea_ini_text(path, base):
    """Read EA4 INI as data; allow group-write only on a root:root file.

    Never pass these INI to PHP. Executables/modules and all directory paths
    retain the strict root-only, no group/world-write trust policy.
    """
    import os
    import stat
    for item in (path, *path.parents):
        info = item.lstat()
        regular_data = item == path and stat.S_ISREG(info.st_mode)
        forbidden = 0o002 if regular_data and info.st_gid == 0 else 0o022
        if info.st_uid != 0 or (not item.is_symlink() and info.st_mode & forbidden):
            raise ValueError('ini_path_untrusted')
    resolved = path.resolve(strict=True)
    resolved.relative_to(base.resolve(strict=True))
    for item in resolved.parents:
        info = item.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('ini_parent_untrusted')
    fd = os.open(str(resolved), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        forbidden = 0o002 if info.st_gid == 0 else 0o022
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                info.st_mode & forbidden or info.st_size > 262144):
            raise ValueError('ini_file_untrusted')
        value = os.read(fd, 262145)
        if len(value) > 262144:
            raise ValueError('ini_limit')
    finally:
        os.close(fd)
    # Comments need not be ASCII. Only ASCII extension declarations are matched.
    return value.decode('utf-8', errors='replace')


def timezone_observations(reader, fetch=catalog_text, finder=trusted_executable,
                          runner=run, php_root=Path('/opt/cpanel')):
    """Probe only EA4 runtimes with -n; no site/config code is executed."""
    import re
    roots = sorted(php_root.glob('ea-php[0-9][0-9]'))
    roots = [p for p in roots if (p / 'root/usr/bin/php').exists()]
    if len(roots) > 12:
        return {'status': 'unknown', 'reason': 'php_limit', 'php': []}
    if not roots:
        return {'status': 'not_applicable', 'php': []}
    try:
        latest = fetch('https://pecl.php.net/rest/r/timezonedb/stable.txt')
        numeric_version(latest)
    except Exception:
        latest = None
    rows = []
    for root in roots:
        row = {'php': root.name[6:], 'status': 'unknown'}
        rows.append(row)
        stage = 'module_security'
        try:
            base = root / 'root'
            module = base / 'usr/lib64/php/modules/timezonedb.so'
            if not module.exists():
                row.update(status='missing', reason='extension_missing')
                continue
            # Validate ownership of binary/module and every resolved parent.
            path = module.resolve()
            for item in (module, *module.parents, path, *path.parents):
                st = item.stat()
                if st.st_uid != 0 or st.st_mode & 0o022:
                    raise ValueError('untrusted_module')
            if not path.is_file():
                raise ValueError('untrusted_module')
            ini_paths = [base / 'etc/php.ini', *sorted((base / 'etc/php.d').glob('*.ini'))]
            if len(ini_paths) > 128:
                raise ValueError('ini_limit')
            stage = 'ini_read'
            enabled = False
            for ini in ini_paths:
                if not ini.exists():
                    continue
                text = ea_ini_text(ini, base)
                for line in text.splitlines():
                    match = re.fullmatch(r'\s*extension\s*=\s*[\"\']?([^\"\';\s]+)[\"\']?\s*(?:;.*)?', line, re.I)
                    if match and match[1] in ('timezonedb', 'timezonedb.so', str(module)):
                        enabled = True
            if not enabled:
                row.update(status='missing', reason='extension_not_enabled')
                continue
            stage = 'php_binary'
            php = finder(str(base / 'usr/bin/php'))
            if not php:
                raise ValueError('php_untrusted')
            stage = 'php_execution'
            response = runner([php, '-n', '-d', 'extension=' + str(module), '-r',
                'echo extension_loaded("timezonedb") ? timezone_version_get() : "";'], timeout=3)
            installed = response.stdout.strip()
            if response.returncode or response.stderr.strip():
                raise ValueError('php_probe_failed')
            stage = 'version_parse'
            numeric_version(installed)
            row['installed'] = installed
            if latest is None:
                row['reason'] = 'catalog_failed'
            else:
                row.update(available=latest, status='update_available' if
                    numeric_version(installed) < numeric_version(latest) else 'current')
        except Exception as error:
            row.update(status='unknown', reason='local_probe_failed', stage=stage,
                failure_kind='permission_denied' if isinstance(error, PermissionError) else
                    'missing' if isinstance(error, FileNotFoundError) else
                    'invalid_metadata' if isinstance(error, ValueError) else 'local_probe_failed')
    statuses = {row['status'] for row in rows}
    status = next((s for s in ('missing', 'update_available', 'unknown') if s in statuses), 'current')
    return {'status': status, 'php': rows, **({'available': latest} if latest else {})}


def probe_litespeed(reader, fetch=catalog_text):
    import re
    result = {'status': 'unknown', 'server': {'status': 'unknown'},
              'timezonedb': {'status': 'unknown', 'php': []}}
    stage = 'installation_detection'
    try:
        home = litespeed_home(reader)
        if home is None:
            return {'status': 'not_applicable', 'server': {'status': 'not_applicable'},
                    'timezonedb': {'status': 'not_applicable', 'php': []}}
        result['status'] = 'installed'
        stage = 'installed_version'
        installed = maintenance_text(home / 'VERSION', reader)
        numeric_version(installed)
        # lsup uses BUILD.<VERSION>; fall back to documented BUILD only if absent.
        stage = 'installed_build'
        build_path = home / ('BUILD.' + installed)
        build = maintenance_text(build_path if build_path.exists() else home / 'BUILD', reader)
        if not re.fullmatch(r'[0-9]{1,8}', build):
            raise ValueError('invalid_build')
        result['server'].update(installed=installed, installed_build=int(build))
        stage = 'enterprise_marker'
        release = vendor_release(home)
        if not re.fullmatch(r'[0-9]+(?:\.[0-9]+){1,3}-ent', release):
            result['reason'] = 'enterprise_not_confirmed'
            return result
        result['server'].update(installed=installed, installed_build=int(build))
    except Exception as error:
        result['stage'] = stage
        result['failure_kind'] = ('missing' if isinstance(error, FileNotFoundError) else
            'permission_denied' if isinstance(error, PermissionError) else
            'invalid_metadata' if isinstance(error, ValueError) else 'local_read_failed')
        result['reason'] = 'installation_probe_failed'
        return result
    try:
        catalog = fetch('https://update.litespeedtech.com/ws/latest.php')
        matches = re.findall(r'^LSWS_STABLE=([0-9]+(?:\.[0-9]+){1,3}) BUILD ([0-9]{1,8})\s*$', catalog, re.M)
        if len(matches) != 1:
            raise ValueError('invalid_stable_catalog')
        version, build = matches[0]
        remote, local = numeric_version(version), numeric_version(installed)
        state = 'version_available' if remote > local else (
            'build_available' if remote == local and int(build) > result['server']['installed_build'] else (
            'ahead_of_stable' if remote < local or int(build) < result['server']['installed_build'] else 'current'))
        result['server'].update(status=state, available=version, available_build=int(build), channel='stable')
    except Exception:
        result['server']['reason'] = 'catalog_failed'
    result['timezonedb'] = timezone_observations(reader, fetch)
    return result


def daily_litespeed(state, reader, writer, now, online=False):
    """Single daily attempt, errors included. Verification never triggers network."""
    import json
    import math
    path = Path(state) / 'litespeed-maintenance.json'
    old = {}
    try:
        old = json.loads(reader(path))
        checked = old.get('checked_at')
        valid = (old.get('probe_schema') == MAINTENANCE_SCHEMA and isinstance(checked, (int, float)) and not isinstance(checked, bool)
                 and math.isfinite(checked) and isinstance(old.get('observation'), dict))
        if valid and 0 <= now - checked < 86400:
            return old
    except Exception:
        pass
    if not online:
        return {'checked_at': None, 'observation': {'status': 'not_checked'}}
    observed = probe_litespeed(reader)
    result = {'probe_schema': MAINTENANCE_SCHEMA, 'checked_at': now, 'observation': observed}
    writer(path, result)
    return result


def maintenance_metrics(record, target):
    import datetime
    observation = record['observation']
    if record.get('checked_at') is None:
        return []
    at = datetime.datetime.fromtimestamp(record['checked_at'], datetime.timezone.utc).isoformat()
    common = {'host': target['host'], 'server_ip': target['server_ip']}
    rows = []
    def add(name, state, tags=None):
        codes = {'not_applicable': -2, 'not_checked': -1, 'unknown': -1, 'current': 0,
                 'ahead_of_stable': 0, 'version_available': 1, 'build_available': 1,
                 'update_available': 1, 'missing': 2}
        rows.append({'dt': at, 'name': name, 'gauge': {'value': codes.get(state, -1)},
                     'tags': dict(common, status=state, **(tags or {}))})
    server = observation.get('server', {'status': 'unknown'})
    add('duplika_litespeed_update_state', server['status'], {
        key: str(server.get(key, '')) for key in ('installed', 'installed_build', 'available', 'available_build')})
    tz = observation.get('timezonedb', {'status': 'unknown', 'php': []})
    add('duplika_timezonedb_update_state', tz['status'])
    for php in tz.get('php', []):
        add('duplika_timezonedb_php_update_state', php['status'], {
            key: str(php.get(key, '')) for key in ('php', 'installed', 'available')})
    return rows


def reboot_metrics(observation, target, now):
    """A local recommendation, not security urgency or a live-patch assessment."""
    import datetime
    state = observation.get('reboot_status', 'unknown')
    value = {'indicated': 1, 'not_indicated': 0}.get(state, -1)
    return [{'dt': datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(),
        'name': 'duplika_reboot_recommended', 'gauge': {'value': value},
        'tags': {'host': target['host'], 'server_ip': target['server_ip'],
                 'status': state, 'reason': observation.get('reason', 'reboot_probe_unavailable')}}]


def proc_memory_sample(target, since, runner=run):
    """Read the most recent validated sample emitted by Vector in this boot."""
    import datetime
    import json
    import re

    pattern = ('duplika_(?:proc|exporter)_memory_sample host=' + re.escape(target['host'])
               + ' ip=' + re.escape(target['server_ip']) + ' oom=(true|false)')
    try:
        result = runner(['journalctl', '-b', '-u', 'duplika-betterstack-cloudlinux.service',
                         '--since', '@' + str(int(since)), '--no-pager', '-n', '1',
                         '--output=json', '--grep', pattern])
        if result.returncode:
            return None
        entry = json.loads(result.stdout)
        match = re.search(pattern, entry['MESSAGE'])
        stamp = int(entry['__REALTIME_TIMESTAMP']) / 1_000_000
        if match and stamp >= since:
            return {'last_sample_at': datetime.datetime.fromtimestamp(
                stamp, datetime.timezone.utc).isoformat(), 'oom_counter_available': match[1] == 'true'}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


if __name__ == '__main__':
    import sys
    if sys.argv[1:] != ['--record-whm-reboot']:
        raise SystemExit(2)
    record_whm_reboot()
