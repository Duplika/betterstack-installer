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
