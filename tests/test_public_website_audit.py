import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import public_website_audit as a

class AuditTests(unittest.TestCase):
    def test_signals(self):
        p=a.Signals()
        p.feed('<html lang="en"><title>Test</title><meta name="description" content="x"><meta name="viewport" content="width=device-width"><link rel="canonical" href="/"><h1>Test</h1></html>')
        self.assertEqual(p.result(),dict(title=True,description=True,viewport=True,canonical=True,h1=1,noindex=False,lang=True))
    def test_empty_and_noindex(self):
        p=a.Signals()
        p.feed('<title> </title><meta name="robots" content="NOINDEX, follow"><meta name="description" content="">')
        self.assertFalse(p.title)
        self.assertFalse(p.description)
        self.assertTrue(p.noindex)
    def test_redirect_denied(self):
        with self.assertRaises(ValueError):
            a.SameSite().redirect_request(None,None,302,"",{},"http://127.0.0.1/")
