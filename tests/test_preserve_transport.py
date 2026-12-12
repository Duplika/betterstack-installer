"""Validate supported profiles and fail closed on near matches."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import base_monitoring
import error_aggregation
import collector
import config
import installer
import legacy_essential
import legacy_upgrade
import minimal_host


class TransportTests(unittest.TestCase):
    def test_legacy_requires_reviewed_markers(self):
        review = dict(minimal_host=minimal_host.MARKER,
                      essential_host_sampling=legacy_essential.MARKER,
                      base_monitoring=base_monitoring.MARKER,
                      filesystem_aliases=[], live_mount_flags=True)
        meta = dict(migration_review=review, agent_version='4.0.0-rc70',
                    monitoring_policy=base_monitoring.POLICY,
                    base_template_id=base_monitoring.TEMPLATE)
        self.assertTrue(legacy_upgrade.reviewed_minimal_base(meta))
        for k in review:
            other = review.copy()
            del other[k]
            self.assertFalse(legacy_upgrade.reviewed_minimal_base(dict(meta, migration_review=other)))
        for k in ['agent_version', 'monitoring_policy', 'base_template_id']:
            self.assertFalse(legacy_upgrade.reviewed_minimal_base(dict(meta, **{k:'other'})))

        no_aliases = review.copy()
        del no_aliases['filesystem_aliases'], no_aliases['live_mount_flags']
        no_aliases['error_aggregation'] = error_aggregation.MARKER
        clean = dict(meta, migration_review=no_aliases,
                     pipeline_variant='almalinux-wordpress-minimal-v4')
        self.assertTrue(legacy_upgrade.reviewed_minimal_base(clean))
        self.assertFalse(legacy_upgrade.reviewed_minimal_base(dict(
            clean, pipeline_variant='almalinux-wordpress-v2')))
        for key in ('filesystem_aliases', 'live_mount_flags'):
            partial = dict(no_aliases, **{key:review[key]})
            self.assertFalse(legacy_upgrade.reviewed_minimal_base(dict(
                clean, migration_review=partial)))
        del no_aliases['error_aggregation']
        self.assertFalse(legacy_upgrade.reviewed_minimal_base(clean))

    def test_keep_only_identical_graph_with_same_owner(self):
        target = dict(host='vps.example.org',server_ip='192.0.2.4')
        meta = dict(agent_version='4.0.0-rc70',pipeline_variant='observer-v4',
                    migration_review={'base_monitoring':base_monitoring.MARKER},
                    target=target,config_path='config',vector_binary='vector',
                    oom_counter_source='observer',monitoring_policy='dedicated-host-v1')
        graph = config.proc_memory_config(dict(
            sources=dict(host=dict(collectors=['memory'], scrape_interval_secs=60)),
            transforms=dict(host_format=dict(inputs=[]),host_essential=dict(inputs=[])),
            tests=[]),target,observer_oom=True)
        profile = dict(oom_counter_observer=True)
        samples = [dict(name=k, gauge=dict(value=1)) for k in installer.PROC_MEMORY_METRICS]
        with patch.object(installer,'load',side_effect=lambda p: graph if p=='config' else profile), \
             patch.object(installer,'run',return_value=SimpleNamespace(returncode=23)), \
             patch.object(installer,'execute',return_value=SimpleNamespace(stdout=json.dumps(samples))), \
             patch.object(collector,'read_oom_kill',return_value=0), \
             patch.object(installer.context_cleanup,'validate') as validate:
            proposal, result = installer.proc_memory_plan(meta)
            self.assertIsNone(proposal)
            self.assertTrue(result['preserve_transport'])
            self.assertEqual(validate.call_count,1)
            profile['oom_counter_observer']=False
            self.assertIsNotNone(installer.proc_memory_plan(meta)[0])
            profile['oom_counter_observer']=True
            graph['sources']['proc_memory']['include_stderr']=True
            self.assertIsNotNone(installer.proc_memory_plan(meta)[0])
            self.assertTrue(graph['sources']['proc_memory']['include_stderr'])
