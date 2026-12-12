import unittest, tempfile, datetime, os, json, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src/agent'))
import collector as c

class DailyWeb(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)/'example.org-ssl_log'
        self.line = b'192.0.2.25 - - [11/Dec/2026:03:22:02 -0300] "GET /wp-cron.php?secret=yes HTTP/1.1" 200 51 "-" "TestBot"\n'
        self.path.write_bytes(self.line)
        self.row = dict(domain='example.org', resources={'cpu':{'faults':3}})

    def sample(self, budget=2):
        real_stat, real_fstat = os.stat, os.fstat
        def simulated(s):
            import stat
            values=list(s)
            if stat.S_ISDIR(s.st_mode):
                values[4]=0
                values[0] &= ~0o022
            else:
                values[4]=getattr(self,'uid',0)
            return os.stat_result(values)
        with patch('os.stat',side_effect=lambda *a,**k: simulated(real_stat(*a,**k))), \
             patch('os.fstat',side_effect=lambda fd: simulated(real_fstat(fd))):
            return c.daily_web_samples([self.row], datetime.date(2026,12,11), budget, self.directory.name)

    def test_safe_and_redacted(self):
        import pwd
        for uid in [0,pwd.getpwnam('nobody').pw_uid]:
            self.uid=uid
            self.assertEqual(self.sample()['with_hits'],1)
            result = self.row['web_sample']
            self.assertTrue(result['partial'])
            self.assertEqual(result['bots'],1)
            self.assertEqual(result['paths'],{'/wp-cron.php':1})
            for forbidden in ('secret','192.0','TestBot'):
                self.assertNotIn(forbidden,json.dumps(result))

    def test_reject(self):
        self.uid=12345
        self.assertEqual(self.sample()['statuses'],{'unsafe':1})
        self.path.unlink()
        self.path.symlink_to('/dev/null')
        self.assertEqual(self.sample()['statuses'],{'unsafe':1})
        self.path.unlink()
        os.mkfifo(self.path)
        self.assertEqual(self.sample()['statuses'],{'unsafe':1})
        self.path.unlink()
        self.path.write_bytes(self.line)
        self.uid=0
        self.path.chmod(0o666)
        self.assertEqual(self.sample()['statuses'],{'unsafe':1})

    def test_limits(self):
        self.path.write_bytes(self.line*1000)
        self.assertEqual(self.sample()['bytes_read'],65536)
        self.assertEqual(self.sample(0)['statuses'],{'budget':1})
        self.path.write_bytes(self.line.replace(b'11/Dec',b'10/Dec'))
        self.assertEqual(self.sample()['statuses'],{'no_matching_entries':1})
        self.row['domain']='../test'
        self.assertEqual(self.sample()['statuses'],{'invalid_domain':1})

    def test_failure_is_optional(self):
        with patch('os.open',side_effect=PermissionError):
            self.assertEqual(self.sample()['statuses'],{'directory_error':1})

if __name__ == '__main__':
    unittest.main()
