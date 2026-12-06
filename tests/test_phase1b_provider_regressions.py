import imaplib
from pathlib import Path
import smtplib
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import adapter_cloudflare as cloudflare
import adapter_email as mail
import adapter_web as web


ACCOUNT = "a" * 32
OTHER_ACCOUNT = "b" * 32
NAMESPACE_ID = "c" * 32
NAMESPACES = f"/accounts/{ACCOUNT}/storage/kv/namespaces"
NAMESPACE_PATH = f"{NAMESPACES}/{NAMESPACE_ID}"
RECIPIENT = "owner@example.invalid"
SENDER = "sender@example.invalid"
ALIAS = "team@business.example"


def ok(result=None):
    return 200, {"success": True, "result": result}


def missing():
    return 404, {"success": False, "errors": [{"code": 10013}]}


class KVFixture:
    def __init__(self):
        self.calls = []
        self.visible_accounts = [ACCOUNT]
        self.zone_account = ACCOUNT
        self.title = None
        self.created = False
        self.lose_create_response = False
        self.reject_value = False
        self.lose_delete_response = False
        self.still_present = False

    def __call__(self, method, path, body, token):
        self.calls.append((method, path))
        if (method, path) == ("GET", "/accounts"):
            return ok([{"id": account} for account in self.visible_accounts])
        if (method, path) == ("GET", f"/accounts/{ACCOUNT}"):
            return ok({"id": ACCOUNT})
        if (method, path) == ("GET", f"/zones?account.id={ACCOUNT}"):
            return ok([{"account": {"id": self.zone_account}}])
        if (method, path) == ("POST", NAMESPACES):
            self.title = body["title"]
            self.created = True
            if self.lose_create_response:
                raise urllib.error.URLError("simulated response loss")
            return ok({"id": NAMESPACE_ID, "title": self.title})
        if method == "GET" and path.startswith(NAMESPACES + "?"):
            return ok([{"id": NAMESPACE_ID, "title": self.title}] if self.created else [])
        if path == NAMESPACE_PATH + "/values/l1-04":
            if method == "PUT":
                self.assert_value(body)
                return (200, {"success": False, "errors": [{"code": 1000}]}) if self.reject_value else ok()
            if method == "GET":
                return 200, b"ok"
        if (method, path) == ("DELETE", NAMESPACE_PATH):
            if self.lose_delete_response:
                raise urllib.error.URLError("simulated cleanup loss")
            self.created = self.still_present
            return ok()
        if (method, path) == ("GET", NAMESPACE_PATH):
            return ok({"id": NAMESPACE_ID, "title": self.title}) if self.created else missing()
        raise AssertionError((method, path))

    @staticmethod
    def assert_value(body):
        if body != b"ok":
            raise AssertionError("unexpected fixture value")


class CloudflareProviderRegressionTests(unittest.TestCase):
    def rehearse(self, fixture, **kwargs):
        return cloudflare.rehearse("synthetic-token", fixture, 42, **kwargs)

    def test_ambiguous_accounts_fail_closed_and_explicit_scope_is_verified(self):
        fixture = KVFixture()
        fixture.visible_accounts = [OTHER_ACCOUNT, ACCOUNT]
        outcome = self.rehearse(fixture)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(fixture.calls, [("GET", "/accounts")])

        fixture.calls.clear()
        outcome = self.rehearse(fixture, account_id=ACCOUNT)
        self.assertEqual((outcome["status"], outcome["cleanup"]), ("ok", "ok"))
        self.assertEqual(fixture.calls[:2], [
            ("GET", f"/accounts/{ACCOUNT}"), ("GET", f"/zones?account.id={ACCOUNT}"),
        ])

        fixture = KVFixture()
        fixture.zone_account = OTHER_ACCOUNT
        outcome = self.rehearse(fixture, account_id=ACCOUNT)
        self.assertEqual(outcome["status"], "failed")
        self.assertTrue(all(method == "GET" for method, _ in fixture.calls))

    def test_provider_error_envelope_fails_value_check_with_verified_cleanup(self):
        fixture = KVFixture()
        fixture.reject_value = True
        outcome = self.rehearse(fixture)
        self.assertEqual((outcome["status"], outcome["cleanup"]), ("failed", "ok"))
        self.assertNotIn(("GET", NAMESPACE_PATH + "/values/l1-04"), fixture.calls)

    def test_missing_delete_proof_keeps_exact_namespace_and_never_succeeds(self):
        for field in ("still_present", "lose_delete_response"):
            with self.subTest(field=field):
                fixture = KVFixture()
                setattr(fixture, field, True)
                outcome = self.rehearse(fixture)
                self.assertEqual((outcome["status"], outcome["cleanup"]), ("failed", "failed"))
                self.assertEqual(outcome["leftover_id"], NAMESPACE_ID)
                self.assertEqual(outcome["namespace_title"], fixture.title)
                self.assertEqual(fixture.calls[-1], ("GET", NAMESPACE_PATH))

    def test_lost_create_response_reconciles_only_exact_title_and_never_reposts(self):
        fixture = KVFixture()
        fixture.lose_create_response = True
        outcome = self.rehearse(fixture)
        self.assertEqual((outcome["status"], outcome["cleanup"]), ("failed", "ok"))
        self.assertEqual(fixture.calls.count(("POST", NAMESPACES)), 1)
        self.assertNotIn(("PUT", NAMESPACE_PATH + "/values/l1-04"), fixture.calls)
        self.assertFalse(fixture.created)


class MailProviderRegressionTests(unittest.TestCase):
    def setUp(self):
        allow = patch.object(mail, "allow_list", return_value=RECIPIENT)
        credentials = patch.object(mail, "_mail_credentials", return_value=(SENDER, "synthetic", None))
        sender_config = patch.object(mail, "read_owner_file", return_value=None)
        allow.start()
        self.credentials = credentials.start()
        self.sender_config = sender_config.start()
        self.addCleanup(allow.stop)
        self.addCleanup(credentials.stop)
        self.addCleanup(sender_config.stop)

    def send(self, client):
        outcome = mail.send_live("gmail", RECIPIENT, smtp_factory=lambda *args, **kwargs: client)
        context = client.starttls.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        return outcome

    def test_quit_failure_preserves_confirmed_smtp_acceptance(self):
        client = unittest.mock.Mock(spec=smtplib.SMTP)
        client.send_message.return_value = {}
        client.quit.side_effect = smtplib.SMTPServerDisconnected("fixture")
        outcome = self.send(client)
        self.assertEqual((outcome["status"], outcome["delivery_state"]), ("ok", "accepted_by_server"))
        self.assertTrue(outcome["sent"])
        self.assertEqual(client.send_message.call_args.kwargs, {"from_addr": SENDER, "to_addrs": [RECIPIENT]})
        client.close.assert_called_once()

    def test_ambiguous_smtp_delivery_is_not_reported_unsent_or_marked_retryable(self):
        client = unittest.mock.Mock(spec=smtplib.SMTP)
        client.send_message.side_effect = smtplib.SMTPServerDisconnected("fixture")
        outcome = self.send(client)
        self.assertEqual((outcome["status"], outcome["delivery_state"]), ("failed", "unknown"))
        self.assertIsNone(outcome["sent"])
        self.assertNotIn("retry", outcome)
        client.send_message.assert_called_once()

    def test_tls_verification_failure_occurs_before_smtp_authentication(self):
        client = unittest.mock.Mock(spec=smtplib.SMTP)
        client.starttls.side_effect = ssl.SSLCertVerificationError("fixture")
        outcome = self.send(client)
        self.assertEqual(outcome["delivery_state"], "not_attempted")
        client.login.assert_not_called()
        client.send_message.assert_not_called()

    def test_icloud_sender_alias_changes_envelope_and_header_without_changing_login(self):
        self.sender_config.return_value = ALIAS
        client = unittest.mock.Mock(spec=smtplib.SMTP)
        client.send_message.return_value = {}

        planned = mail.prepare_send("icloud", RECIPIENT, "dry-run")
        self.assertEqual(planned["sender"], ALIAS)
        self.credentials.assert_not_called()
        outcome = mail.send_live("icloud", RECIPIENT, smtp_factory=lambda *args, **kwargs: client)

        self.assertEqual(outcome["delivery_state"], "accepted_by_server")
        self.assertEqual(self.sender_config.call_args.args[0].name, "email-icloud-sender")
        client.login.assert_called_once_with(SENDER, "synthetic")
        message = client.send_message.call_args.args[0]
        self.assertEqual((message["From"], message["To"]), (ALIAS, RECIPIENT))
        self.assertEqual(client.send_message.call_args.kwargs, {"from_addr": ALIAS, "to_addrs": [RECIPIENT]})

    def test_invalid_alias_and_untrusted_sender_override_are_blocked(self):
        client = unittest.mock.Mock(spec=smtplib.SMTP)
        for value in ("DENIED", f"{ALIAS}, extra@business.example", f"{ALIAS}\nBcc: extra@business.example"):
            with self.subTest(value=value):
                self.sender_config.return_value = value
                planned = mail.send_live("icloud", RECIPIENT, smtp_factory=lambda *args, **kwargs: client)
                self.assertEqual(planned["status"], "BLOCKED")
        for mode in ("dry-run", "live"):
            outcome = mail.run({"provider": "icloud", "mode": mode, "to": RECIPIENT, "sender": ALIAS})
            self.assertEqual(outcome["status"], "rejected")
        self.credentials.assert_not_called()
        self.assertEqual(client.mock_calls, [])

    def test_imap_uses_verified_tls_and_read_only_inbox(self):
        client = unittest.mock.Mock(spec=imaplib.IMAP4_SSL)
        client.search.return_value = ("OK", [b""])
        with patch.object(mail.imaplib, "IMAP4_SSL", return_value=client) as connection:
            self.assertEqual(mail.imap_fetch("gmail", SENDER, "synthetic"), b"")
        context = connection.call_args.kwargs["ssl_context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        client.select.assert_called_once_with("INBOX", readonly=True)


class WebProviderRegressionTests(unittest.TestCase):
    def test_real_render_uses_the_fixed_venv_and_example_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            venv = home / "commandos" / "venvs" / "web"
            python = venv / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.touch()
            (venv / "pyvenv.cfg").touch()
            with patch.object(web.Path, "home", return_value=home), patch.object(web.subprocess, "run") as child:
                self.assertEqual(web.render("http://127.0.0.1/example")["status"], "rejected")
                self.assertEqual(web.render("https://example.com", 21)["status"], "rejected")
                child.assert_not_called()
                child.return_value = subprocess.CompletedProcess([], 0, stdout='"Example Domain"')
                result = web.render("https://example.com", 12)
            self.assertEqual(result, {"status": "ok", "kind": "render", "text": "Example Domain",
                                      "javascript_verified": True})
            self.assertEqual(child.call_args.args[0], [
                str(python), "-B", "-E", "-s", str(Path(web.__file__).resolve()),
                "--render-child", "https://example.com", "12",
            ])
            self.assertEqual(child.call_args.kwargs["timeout"], 22)
            self.assertEqual(child.call_args.kwargs["env"]["PLAYWRIGHT_BROWSERS_PATH"], str(venv / "browsers"))


if __name__ == "__main__":
    unittest.main()
