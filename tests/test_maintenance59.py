import json
from pathlib import Path
import tempfile
import unittest
from subprocess import CompletedProcess
import health


class MaintenanceTests(unittest.TestCase):
    def test_whm_reasons_and_invalid_responses(self):
        def probe(flag, meta=1, details=None):
            data = {'data': {'needs_reboot': flag, 'details': details}, 'metadata': {'result': meta}}
            return health.whm_reboot(lambda args, timeout: CompletedProcess(args, 0, json.dumps(data), ''), str)
        result = probe(1, details={'kernel': {'boot_version': 'one'}, 'updates': {'systemd': 'two'}})
        self.assertEqual(result['reason'], 'whm_kernel_updates')
        self.assertEqual(result['packages'], ['systemd'])
        self.assertIs(probe(0)['reboot_recommended'], False)
        self.assertIsNone(probe(0, 0)['reboot_recommended'])
        self.assertIsNone(probe(None)['reboot_recommended'])

    def test_failure_survives_completion_and_previous_success_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            clean = '[date] Pre Maintenance completed successfully\n[date] cPanel update completed\n'
            previous = here / 'update.100.log'
            current = here / 'update.12.34.200.log'
            previous.write_text(clean)
            current.write_text('[date] E [/usr/local/cpanel/scripts/update-packages] failed\n' + clean)
            (here / 'last').symlink_to(current.name)
            now = int(previous.stat().st_mtime) + 37 * 3600
            result = health.cpanel_maintenance(here, {}, now)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['task'], 'update-packages')
            self.assertTrue(result['success_overdue'])
            current.write_text('[date] 100% complete\n')
            self.assertEqual(health.cpanel_maintenance(here, {}, now)['status'], 'incomplete')

    def test_missing_observation_ages_into_overdue(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = health.cpanel_maintenance(Path(tmp), {'maintenance_first_seen': 100}, 140000)
            self.assertEqual(result['status'], 'unknown')
            self.assertTrue(result['success_overdue'])

    def test_account_quota_is_local_only_for_a_completed_run(self):
        prefix = '[date]   [/usr/local/cpanel/scripts/updatenow] '
        quota = prefix + '[123] Could not generate new API permissions cache file for “example” because disk quota exceeded.\n'
        cleanup = '[date] E Post-sync cleanup has ended, however it did not exit cleanly. Please check the logs for an indication of what happened\n'
        wrapper = prefix + 'The “/usr/local/cpanel/scripts/updatenow” command failed with exit code 1.\n'
        complete = '[date] Post Maintenance completed successfully\n[date] Completed all updates\n'
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory / 'update.123.log'
            (directory / 'last').symlink_to(path.name)
            for body, expected in [
                (quota + wrapper + cleanup + complete, 'ok'),
                (quota + wrapper + cleanup, 'incomplete'),
                (wrapper + cleanup + complete, 'failed'),
                (quota.replace('disk quota exceeded', 'permission denied') + cleanup + complete, 'failed'),
                (quota + wrapper + '[date] W Failed to perform repair_roundcube_sqlite_17\n' + cleanup + complete, 'failed'),
                (quota + cleanup + '[date] E [/usr/local/cpanel/scripts/update-packages] failed\n' + complete, 'failed'),
                (quota + prefix + '[123] E Another script failed\n' + cleanup + complete, 'failed'),
            ]:
                with self.subTest(expected=expected, body=body):
                    path.write_text(body)
                    now = path.stat().st_mtime
                    result = health.cpanel_maintenance(directory, {'last_success': now - 40 * 3600}, now)
                    self.assertEqual(result['status'], expected)
                    self.assertEqual(result['success_overdue'], expected != 'ok')
                    if expected == 'ok':
                        self.assertEqual(result['quota_accounts'], ['example'])
                    if 'update-packages' in body:
                        self.assertEqual(result['task'], 'update-packages')

    def test_roundcube_already_performed(self):
        start = '[Starting repair_roundcube_sqlite_17]\nAlready performed.\n'
        close = '[Finished repair_roundcube_sqlite_17 (0.000 seconds)]\n'
        end = '[date]   100% complete\n[Starting post]\n[Finished post (0.000 seconds)]\n'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'taskrun.log'
            for body, expected in [
                (start + close + end, (set(), None, True)),
                (start + close, (set(), None, False)),
                (start + 'SQLITE_ERROR\n' + close + end, (set(), 'taskrun', False)),
            ]:
                path.write_text(body)
                self.assertEqual(health.taskrun_outcome(path), expected)

    def test_mailbox_io_requires_quota_for_the_same_account(self):
        db = '/home/example/etc/example.test/mail.rcube.db'
        error = (f'{db}: Cpanel::Exception::Database::Error/(XID abc123) The system received '
                 f'an error from the “SQLite” database “{db}”: SQLITE_IOERR (disk I/O error)')
        quota = '[date] warn [taskrun] /home/example/.cpanel/email_accounts.json.lock: Disk quota exceeded'
        end = ['[Finished repair_roundcube_sqlite_17 (1.000 seconds)]', '[date]   100% complete',
               '[Starting post]', '[Finished post (0.000 seconds)]']
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'taskrun.log'
            for messages, ok in [([error, quota], True), ([error], False),
                                 ([quota.replace('/example/', '/other/'), error], False),
                                 ([error, quota, 'SQLITE_CORRUPT'], False)]:
                path.write_text('\n'.join(['[Starting repair_roundcube_sqlite_17]', *messages, *end]))
                self.assertEqual(health.taskrun_outcome(path)[2], ok)
