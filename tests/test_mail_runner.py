"""Isolated runner test. No network calls, SSH, real clocks or system files."""
from contextlib import redirect_stdout
import datetime as dt
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

OPS = Path(__file__).resolve().parents[1] / 'maintenance' / 'operations'
sys.path.insert(0, str(OPS))
START = dt.datetime(2026,1,1,8,tzinfo=dt.timezone.utc)


class Clock(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return START.astimezone(tz)


class Runner(unittest.TestCase):
    def simulate(self, payload, check='APTO_PARA_REINICIO', op='fleet-reboot', preview='no', minute=0, after_wait=None, oversleep=0):
        with tempfile.TemporaryDirectory() as d:
            script = (OPS/'run.py').read_text()
            # Isolate the production state path and domain. Use the actual rest of the runner.
            before=script
            script=script.replace('/var/lib/semaphore/cpanel-reboot',d).replace(
                r'duplika\.com',r'example\.org')
            self.assertNotEqual(before,script)
            self.assertNotIn('/var/lib/semaphore/cpanel-reboot',script)
            args=['run.py',op,'one.example.org','22','example','t1_sample_logs',preview]
            commands=[]
            moment = [START + dt.timedelta(minutes=minute)]
            def sleep(seconds):
                self.assertGreater(seconds, 0)
                self.assertLessEqual(seconds, 60)
                self.assertEqual(moment[0].minute,25)
                moment[0] += dt.timedelta(seconds=seconds+oversleep)
            def ssh(argv,**kw):
                action=argv[-1]
                commands.append(action)
                value={'health': 'SALUD_OK '+'0'*36+' 1\nPOLITICA_RESPALDO_V2',
                       'check-reboot':check,'reboot':'SIN_REINICIO'}[action]
                return subprocess.CompletedProcess(argv,0,value)
            def query(req,**kw):
                res=MagicMock()
                res.__enter__.return_value.status=200
                if not isinstance(req,str):
                    answer = after_wait if after_wait is not None and moment[0].minute >= 26 else payload
                    res.__enter__.return_value.read.return_value=answer if b'window_end' in req.data else str(int(START.timestamp())).encode()
                return res
            env=dict(CPANEL_ROUND_START=str(int(START.timestamp())),CPANEL_OP_KEY='ZGVtbw==',
                     BETTERSTACK_SQL_USER='demo',BETTERSTACK_SQL_PASSWORD='demo')
            scope={'__file__':str(OPS/'run.py')}
            code=0
            with patch.object(Clock,'now',lambda tz=None:moment[0].astimezone(tz)), patch('time.sleep',side_effect=sleep), patch.dict(os.environ,env,clear=True),patch.object(sys,'argv',args),patch('datetime.datetime',Clock),patch('time.time',return_value=START.timestamp()),patch('subprocess.run',side_effect=ssh),patch('urllib.request.urlopen',side_effect=query),redirect_stdout(StringIO()):
                try:
                    exec(compile(script, 'run.py', 'exec'),scope)
                except SystemExit as exc:
                    code=exc.code
                finally:
                    if 'lock' in scope:
                        scope['lock'].close()
            self.assertFalse((Path(d)/'pending.json').exists())
            return code,commands

    def test_defer(self):
        self.assertEqual(self.simulate(b''),(75,['health','check-reboot']))

    def test_no_reboot(self):
        self.assertEqual(self.simulate(b'','SIN_REINICIO'),(0,['health','check-reboot']))

    def test_confirmed(self):
        self.assertEqual(self.simulate(b'1\n'),(0,['health','reboot']))

    def test_ambiguous_response_blocks(self):
        for check in ('', 'unknown', 'SIN_REINICIO\nAPTO_PARA_REINICIO'):
            code, commands = self.simulate(b'', check)
            self.assertNotEqual(code, 0)
            self.assertEqual(commands, ['health','check-reboot'])

    def test_bad_payload_blocks(self):
        with self.assertRaises(ValueError):
            self.simulate(b'1\ntruncated')

    def test_vps_independent(self):
        self.assertEqual(self.simulate(b'',op='fleet-vps-reboot'),(0,['health','reboot']))

    def test_simulation(self):
        self.assertEqual(self.simulate(b'',preview='yes'),(0,['health','check-reboot']))

    def test_final_slot_rechecks_health_and_close(self):
        code, commands = self.simulate(b'',minute=25,after_wait=b'1\n')
        self.assertEqual((code,commands),(0,['health','check-reboot','health','reboot']))

    def test_final_slot_still_missing(self):
        code, commands = self.simulate(b'',minute=25)
        self.assertEqual((code,commands),(75,['health','check-reboot']*2))

    def test_final_slot_no_extension(self):
        code, commands = self.simulate(b'',minute=25,after_wait=b'1\n',oversleep=240)
        self.assertNotEqual(code,0)
        self.assertNotIn('reboot',commands)

    def test_final_slot_already_received_or_unneeded(self):
        self.assertEqual(self.simulate(b'1\n',minute=25),(0,['health','reboot']))
        self.assertEqual(self.simulate(b'',check='SIN_REINICIO',minute=25),(0,['health','check-reboot']))
        self.assertEqual(self.simulate(b'',minute=26),(75,['health','check-reboot']))
