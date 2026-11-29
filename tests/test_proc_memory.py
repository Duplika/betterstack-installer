"""Verify native Linux samples, permission fallback and current-version rollout."""
from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import collector
import config
import installer
from test_upgrade_rc15 import TARGET


def graph():
    profile = dict(TARGET, monitoring_policy='essential-v1', base_monitoring=True)
    return config.make_config(profile, 'TEST_SECRET', TARGET['ingesting_host'])


class ProcMemoryTests(unittest.TestCase):
    def setUp(self):
        self.meta = {'agent_version': installer.VERSION, 'pipeline_variant': 'observer-v4',
                     'config_path': 'vector.json', 'target': TARGET, 'vector_binary': '/usr/bin/vector',
                     'migration_review': {'base_monitoring': True}}

    def test_permission_denied_enables_procfs_and_keeps_zero_swap(self):
        with tempfile.TemporaryDirectory() as folder:
            meminfo = Path(folder) / 'meminfo'
            meminfo.write_text('MemTotal: 100 kB\nMemAvailable: 50 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n')
            sample = subprocess.run([*config.PROC_MEMORY_COMMAND[:-1], str(meminfo)],
                                    check=True, capture_output=True, text=True)
        self.assertEqual([row['gauge']['value'] for row in json.loads(sample.stdout) if 'swap' in row['name']], [0, 0])
        with patch.object(installer, 'load', return_value=graph()), \
                patch.object(installer, 'run', return_value=subprocess.CompletedProcess([], 23)), \
                patch.object(installer, 'execute', return_value=sample), \
                patch.object(installer.context_cleanup, 'validate') as validate:
            proposed, report = installer.proc_memory_plan(self.meta)
        validate.assert_called_once()
        self.assertEqual(report['memory_reason'], 'proc_swaps_denied')
        self.assertFalse(report['swap_configured'])
        self.assertNotIn('memory', proposed['sources']['host']['collectors'])
        self.assertIn('proc_memory_json', proposed['transforms']['host_essential']['inputs'])

    def test_oom_fallback_keeps_zero_and_has_a_single_publisher(self):
        with tempfile.TemporaryDirectory() as folder:
            vmstat = Path(folder) / 'vmstat'
            vmstat.write_text('unrelated 12\noom_kill 0\n')
            self.assertEqual(collector.read_oom_kill(vmstat), 0)
            vmstat.write_text('unrelated 12\n')
            self.assertIsNone(collector.read_oom_kill(vmstat))
        gauges = [{'name': name, 'gauge': {'value': 1024 if name == 'memory_total_bytes' else 0}}
                  for name in installer.PROC_MEMORY_METRICS]
        with patch.object(installer, 'load', return_value=graph()), \
                patch.object(installer, 'run', return_value=subprocess.CompletedProcess([], 23)), \
                patch.object(installer, 'execute', return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps(gauges))), \
                patch.object(installer.context_cleanup, 'validate'), \
                patch.object(collector, 'read_oom_kill', return_value=0):
            proposed, report = installer.proc_memory_plan(self.meta)
        self.assertEqual(report['oom_counter_source'], 'observer')
        command = proposed['sources']['proc_memory']['command']
        rows = json.loads(subprocess.check_output(command, text=True))
        self.assertNotIn('memory_oom_kill_events_total', {row['name'] for row in rows})

    def test_readable_swaps_keep_native_vector_collection(self):
        with patch.object(installer, 'load', return_value=graph()), \
                patch.object(installer, 'run', return_value=subprocess.CompletedProcess([], 0)), \
                patch.object(installer, 'execute') as execute:
            proposed, report = installer.proc_memory_plan(self.meta)
        self.assertIsNone(proposed)
        self.assertEqual(report['memory_source'], 'vector_host_metrics')
        execute.assert_not_called()

    def test_current_version_activates_and_checks_first_sample_before_rebaseline(self):
        current = graph()
        proposed = config.proc_memory_config(graph(), TARGET)
        config_path = self.meta['config_path']
        self.meta.update(baseline={config_path: 'hash'}, profile_path='profile.json',
                         services=[], oneshots=[], storage_observer=True)
        with patch.object(installer, 'load', side_effect=[self.meta, self.meta, current]), \
                patch.object(installer, 'validate_current') as validate, \
                patch.object(installer, 'validate_v4_upgrade') as migrate, \
                patch.object(installer, 'external_lve_cron', return_value=None), \
                patch.object(installer, 'upgrade_transaction', return_value=nullcontext()), \
                patch.object(Path, 'stat', return_value=type('Stat', (), {'st_mode': 0o640})()), \
                patch.object(installer.identity, 'snapshot', return_value={config_path: 'hash'}), \
                patch.object(installer, 'execute'), patch.object(installer, 'trusted_executable', return_value=None), \
                patch.object(installer, 'write') as write, patch.object(installer, 'activate') as activate, \
                patch.object(installer, 'wait_proc_memory_sample', side_effect=RuntimeError('live_sample_missing')):
            with self.assertRaisesRegex(RuntimeError, 'live_sample_missing'):
                installer.upgrade_v4(TARGET, {}, memory_config=proposed)
        validate.assert_called_once()
        migrate.assert_not_called()
        write.assert_called_once()
        activate.assert_not_called()
