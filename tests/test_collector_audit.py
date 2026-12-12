import unittest
import time
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'maintenance'/'operations'))
import collectors


class Audit(unittest.TestCase):
    def setUp(self):
        self.item = ('one.example.org',[1,'t1_sample'])
        now = int(time.time())
        self.row = dict(up=now,heartbeat=now,source='1',seen=now,points=20,ver='v1',
                        vector_ver='0.1',policy='example',profile='observer-v4',swap_n=30,oom_n=30,
                        healthy='true',services='true',drift='false',version_state='matches_reviewed_baseline')

    def test_ok(self):
        self.assertTrue(collectors.review(self.item,lambda sql:self.row)[0])

    def test_degraded(self):
        for field,value in [('heartbeat',0),('up',0),('source','2'),('drift','true'),
                            ('healthy','false'),('swap_n',60),('oom_n',0),('seen',0)]:
            self.assertFalse(collectors.review(self.item,lambda sql:dict(self.row,**{field:value}))[0])

    def test_invalid(self):
        self.assertFalse(collectors.review(('bad host',[1,'t1_sample']),lambda sql:self.row)[0])

    def test_no_sensitive_diagnostics(self):
        def error(sql):
            raise ValueError('example private contents')
        ok,line = collectors.review(self.item,error)
        self.assertFalse(ok)
        self.assertNotIn('private',line)

    def test_serialized_id(self):
        for value in ('1',1):
            self.assertTrue(collectors.review(('one.example.org',[value,'t1_sample']),lambda sql:self.row)[0])
        for value in (True,'-1','1.0','01','1 bad'):
            self.assertFalse(collectors.review(('one.example.org',[value,'t1_sample']),lambda sql:self.row)[0])
