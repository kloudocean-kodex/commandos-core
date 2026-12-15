import json
import sys
import unittest
from email.message import Message
from unittest.mock import patch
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


class EvidenceTests(unittest.TestCase):
    def observe(self, html, *, url=a.URL, robots=(), status=200, content_type="text/html",
                declared_length=None):
        with patch.object(a.urllib.request, "build_opener") as build:
            opener = build.return_value
            res = opener.open.return_value.__enter__.return_value
            res.geturl.return_value = url
            res.read.return_value = html.encode()
            res.status = status
            res.headers = Message()
            res.headers["Content-Type"] = content_type
            if declared_length is not None:
                res.headers["Content-Length"] = str(declared_length)
            for value in robots:
                res.headers["X-Robots-Tag"] = value
            result = a.audit()
            opener.open.assert_called_once()
            self.assertEqual(opener.open.call_args.args[0].full_url, a.URL)
            return result

    def test_blank_href_is_not_a_canonical(self):
        result = self.observe('<link rel="canonical" href="  ">')
        self.assertFalse(result["signals"]["canonical"])
        self.assertEqual(result["evidence"]["canonical_status"], "invalid")

    def test_final_url_relative_and_duplicate_canonical(self):
        html = ('<link rel="alternate CANONICAL" href="./">'
                '<link rel="canonical" href="https://WWW.PRODDYG.COM:443/news/">')
        result = self.observe(html, url="https://www.proddyg.com/news/")
        self.assertEqual(result["evidence"]["canonical_count"], 2)
        self.assertEqual(result["evidence"]["canonical_status"], "matches_final")

    def test_first_base_href_affects_relative_target(self):
        html = '<link rel="canonical" href="./"><base href="/news/"><base href="/">'
        self.assertEqual(self.observe(html)["evidence"]["canonical_status"], "different")

    def test_conflict_without_exposing_or_fetching_targets(self):
        html = ('<link rel="canonical" href="/">'
                '<link rel="canonical" href="https://other.invalid/news?ref=PRIVATE">')
        result = self.observe(html)
        self.assertEqual(result["evidence"]["canonical_status"], "conflict")
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertNotIn("other.invalid", json.dumps(result))

    def test_absent_and_invalid_are_distinct(self):
        self.assertEqual(self.observe("<html></html>")["evidence"]["canonical_status"], "absent")
        for target in ("https://[malformed", "https://", "mailto:x@example.invalid", "#fragment",
                       "https://name:password@proddyg.com/", "https://proddyg.com:bad/"):
            with self.subTest(target=target):
                html = f'<link rel="canonical" href="{target}">'
                self.assertEqual(self.observe(html)["evidence"]["canonical_status"], "invalid")

    def test_template_markup_does_not_affect_observed_page(self):
        html = ('<template><link rel="canonical" href="/unused"><h1>Demo</h1>'
                '<meta name="robots" content="none"></template>')
        result = self.observe(html)
        self.assertFalse(result["signals"]["noindex"])
        self.assertEqual(result["signals"]["h1"], 0)
        self.assertEqual(result["evidence"]["canonical_count"], 0)

    def test_meta_none_and_repeated_header_scopes(self):
        html = '<meta name="Googlebot" content="NoNe"><meta name="robots" content="index">'
        result = self.observe(html, robots=["OtherBot: none, noindex", "max-snippet: 0"])
        self.assertTrue(result["signals"]["noindex"])
        self.assertFalse(result["evidence"]["header_noindex"])
        for value in ("NONE", "Googlebot: nofollow, NOINDEX", "max-snippet: 0, noindex"):
            with self.subTest(value=value):
                result = self.observe("<html></html>", robots=["OtherBot: index", value])
                self.assertFalse(result["signals"]["noindex"])
                self.assertTrue(result["evidence"]["header_noindex"])

    def test_incomplete_or_unusable_response_is_unverified(self):
        self.assertEqual(self.observe("  ")["reason"], "incomplete_html")
        for options in ({"status": 206}, {"declared_length": 500}, {"content_type": "application/json"},
                        {"content_type": "text/html; charset=not-a-real-encoding"}):
            with self.subTest(options=options):
                result = self.observe("<title>Sample</title>", **options)
                self.assertEqual(result["status"], "unverified")
                self.assertNotIn("signals", result)
                self.assertNotIn("evidence", result)
