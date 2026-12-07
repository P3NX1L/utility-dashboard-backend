import hashlib
import tempfile
import unittest
from pathlib import Path
from send import check

class Validation(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p=Path(tmp.name)/'letter.pdf'
        data=b'%PDF-1.4\n%%EOF'
        p.write_bytes(data)
        self.host='example.appfolio.com'
        self.j=dict(tenant_url='https://example.appfolio.com/tenants/1',tenant='Example',unit='1',email='example@example.com',pdf=str(p),sha256=hashlib.sha256(data).hexdigest())
    def test_key_stable(self):
        self.assertEqual(check(self.j,self.host),check(self.j,self.host))
    def test_wrong_host(self):
        with self.assertRaises(ValueError): check(self.j,'other.appfolio.com')
    def test_substitution(self):
        self.j['sha256']='0'*64
        with self.assertRaises(ValueError): check(self.j,self.host)
    def test_missing_unit(self):
        self.j['unit']=' '
        with self.assertRaises(ValueError): check(self.j,self.host)
