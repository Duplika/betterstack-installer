from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock
from types import SimpleNamespace

OPS = Path(__file__).resolve().parents[1] / 'maintenance' / 'operations'
sys.path.insert(0, str(OPS))
import fleet
import mail_window

HOST = 'one.example.org'
COL = 't1_sample_logs'
OPEN = datetime(2026, 1, 1, 5, tzinfo=timezone(timedelta(hours=-3)))


class Window(unittest.TestCase):
    def test_exact_hour(self):
        for offset, hour, expected in [(-3, 5, 8), (1, 4, 3), (2, 4, 2)]:
            at = datetime(2026, 1, 1, hour, tzinfo=timezone(timedelta(hours=offset)))
            query = mail_window.closure_query(HOST, COL, at)
            self.assertIn("remote(t1_sample_logs)", query)
            self.assertIn("'host')='one.example.org'", query)
            self.assertIn("'event_kind')='outbound_mail_hour'", query)
            self.assertIn("'window_end')='2026-01-01T%02d:00:00+00:00'" % expected, query)
            self.assertIn(str(int(at.timestamp())), query)

    def test_fail_closed(self):
        for value in (b'0', b'1\nException', b'1\n1\n', b'error'):
            with self.assertRaises(ValueError):
                mail_window.received(HOST, COL, OPEN, lambda q: value)
        with self.assertRaises(TimeoutError):
            mail_window.received(HOST, COL, OPEN, Mock(side_effect=TimeoutError))
        self.assertFalse(mail_window.received(HOST, COL, OPEN, lambda q: b''))
        self.assertTrue(mail_window.received(HOST, COL, OPEN, lambda q: b'1\n'))

    def test_validation(self):
        for args in [(HOST, COL+'!', OPEN), (HOST+"'", COL, OPEN),
                     (HOST, COL, OPEN.replace(tzinfo=None)), (HOST, COL, OPEN.replace(minute=1))]:
            with self.assertRaises(ValueError):
                mail_window.closure_query(*args)

    def test_same_slots(self):
        for ready, expected in [(10,[0,10]),(25,[0,10,20,25]),(60,[0,10,20,25])]:
            calls = []
            clock = [OPEN]
            def sleep(seconds):
                clock[0] += timedelta(seconds=seconds)
            def run(*args, **kw):
                minute = clock[0].minute
                calls.append(minute)
                self.assertEqual(kw['env']['CPANEL_ROUND_START'],str(int(OPEN.timestamp())))
                if minute < ready:
                    return SimpleNamespace(returncode=75, stdout=mail_window.WAIT, stderr='')
                return SimpleNamespace(returncode=0, stdout='SIN_REINICIO',stderr='')
            fleet.execute([dict(host=HOST, real=True, enrolled=True, port=22, key='demo',collection=COL)],
                          False, now=lambda:clock[0], sleep=sleep,run=run)
            self.assertEqual(calls, expected)
