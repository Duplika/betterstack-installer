"""Offline coverage for recognized health and memory profiles."""
import copy
import hashlib
import json
import unittest
from unittest.mock import patch
import installer as api
import collector


class Profiles(unittest.TestCase):
    def setUp(self):
        self.meta = {
            'agent_version': '4.0.0-rc67', 'pipeline_variant': 'observer-v4',
            'monitoring_policy': 'essential-base-v1',
            'baseline': {str(api.BASE/'health.py'): api.EVIDENCE_HEALTH,
                         str(api.BASE/'identity.py'): api.EVIDENCE_IDENTITY}}

    def test_reviewed_pair(self):
        self.assertTrue(api.evidence_profile(self.meta))
        for name in ('health.py', 'identity.py'):
            bad = copy.deepcopy(self.meta)
            bad['baseline'][str(api.BASE/name)] = 'a'*64
            self.assertFalse(api.evidence_profile(bad))

    def test_wrong_profile_or_version(self):
        for key,value in [('pipeline_variant','unknown'),('monitoring_policy','dedicated-host-v1'),
                          ('agent_version','4.0.0-rc70'),('agent_version',api.VERSION)]:
            self.assertFalse(api.evidence_profile(dict(self.meta, **{key:value})))
        self.assertTrue(api.evidence_profile(dict(self.meta,agent_version=api.VERSION,
                                                health_profile=api.EVIDENCE_PROFILE)))

    def test_file_drift(self):
        with patch.object(api.identity,'read',return_value=b'changed'):
            with self.assertRaisesRegex(RuntimeError, 'evidence_module_changed'):
                api.verify_evidence_module()

    def test_reviewed_upgrade(self):
        files=json.loads((api.HERE/'upgrade_rc71.json').read_text())
        self.assertEqual(files['identity.py'],api.EVIDENCE_IDENTITY)
        self.assertNotEqual(files['health.py'],api.EVIDENCE_HEALTH)

    def test_memory_filter_is_idempotent(self):
        old = {'config_path':'example','vector_binary':'vector'}
        source = dict(sources={key:{} for key in ('host','host_slow','observer_metrics','observer_logs')},
                      transforms={'host_essential':dict(type='filter',inputs=['host_format'],condition='true')},
                      sinks={'metrics':dict(inputs=['metrics_json'])})
        with patch.object(api,'load',return_value=source), patch.object(collector,'read_swap'), \
             patch.object(collector,'read_oom_kill',return_value=1) as oom, \
             patch.object(api.context_cleanup,'validate') as validate:
            self.assertIs(api.dedicated_memory_plan(old),source)
            self.assertIsNone(api.dedicated_memory_plan(old,True))
            self.assertEqual(source['transforms']['host_essential']['condition'].count('!includes'),1)
            self.assertEqual(validate.call_count,2)
            oom.return_value=None
            with self.assertRaisesRegex(RuntimeError,'oom_counter_missing'):
                api.dedicated_memory_plan(old,True)

    def test_no_generic_approval_by_version_label(self):
        for text in (b'duplika-lve-daily-1.4.1',b'unknown duplika-lve-daily-1.4.1'):
            with self.assertRaisesRegex(RuntimeError,'unreviewed_reseller'):
                api.reviewed_daily_publisher(text)
        self.assertFalse(api.reviewed_reseller_retry(b'duplika-lve-daily-1.4'))

    def test_retry_publisher_identity_and_tampering(self):
        original = b"release = 'duplika-lve-daily-1.4.1'"
        self.assertEqual(len(api.RESELLER_PUBLISHERS), 3)
        for digest in api.RESELLER_PUBLISHERS:
            self.assertRegex(digest, r'^[0-9a-f]{64}$')
        with patch.object(api,'RESELLER_PUBLISHERS',{hashlib.sha256(original).hexdigest()}):
            self.assertIs(api.reviewed_daily_publisher(original), original)
            with self.assertRaisesRegex(RuntimeError, 'unreviewed_reseller'):
                api.reviewed_daily_publisher(original + b' ')
        invalid = original + b'\n('
        with patch.object(api,'RESELLER_PUBLISHERS',{hashlib.sha256(invalid).hexdigest()}):
            with self.assertRaises(SyntaxError):
                api.reviewed_daily_publisher(invalid)

    def test_preserve_prior_evidence_only_if_marked(self):
        for version in ('4.0.0-rc73', '4.0.0-rc75'):
            self.assertFalse(api.evidence_profile(dict(self.meta, agent_version=version)))
            self.assertTrue(api.evidence_profile(dict(self.meta, agent_version=version,
                                                       health_profile=api.EVIDENCE_PROFILE)))
