"""Offline Phase 1B adapter tests. Live provider calls stay on Nexus."""
from contextlib import closing, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import adapter_ai as ai
import adapter_cloudflare as cf
import adapter_dispatch as dispatch
import adapter_drive as drive
import adapter_email as mail
import adapter_inventory as inventory
import adapter_live as live
import adapter_registry
import adapter_web as web
import nexus_worker
import private_task_ledger as ledger
import stage_release

RELEASE_PACKAGE = json.loads((Path(__file__).resolve().parents[1] / "release-package.json").read_text(encoding="utf-8"))


def owner_file(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)


class Phase1B(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name) / "config"
        self.config.mkdir()
        self.previous = os.environ.get("COMMANDOS_CONFIG")
        os.environ["COMMANDOS_CONFIG"] = str(self.config)
        self.addCleanup(self.restore_env)

    def restore_env(self):
        if self.previous is None:
            os.environ.pop("COMMANDOS_CONFIG", None)
        else:
            os.environ["COMMANDOS_CONFIG"] = self.previous

    def test_registry_loads_without_editing_dispatcher(self):
        self.assertNotIn("adapter_cloudflare", Path(dispatch.__file__).read_text(encoding="utf-8"))
        loaded = dispatch.load(Path(dispatch.__file__).resolve().parent, dispatch.default_names())
        self.assertEqual(set(loaded), set(adapter_registry.ADAPTERS))
        for name in adapter_registry.ADAPTERS:
            result = dispatch.run(loaded, name, {})
            self.assertIsInstance(result, dict)
            self.assertIn("scripts/" + name + ".py", RELEASE_PACKAGE["runtime"])
        self.assertIn("systemd/commandos-heartbeat.service", RELEASE_PACKAGE["heartbeat_units"])
        service = Path(__file__).resolve().parents[1] / "systemd" / "commandos-heartbeat.service"
        service_text = service.read_text(encoding="utf-8")
        self.assertIn("Restart=no", service_text)
        self.assertIn("StartLimitIntervalSec=20min", service_text)
        self.assertIn("StartLimitBurst=6", service_text)
        self.assertNotIn("RestartSec=30s", service_text)
        self.assertIn('"spend_usd": None', Path(nexus_worker.__file__).read_text(encoding="utf-8"))
        self.assertIn("lease_token=?", Path(ledger.__file__).read_text(encoding="utf-8"))

    def test_cloudflare_kv_rehearsal_and_missing_token(self):
        seen = []

        def transport(method, path, body, token):
            seen.append((method, path))
            self.assertEqual(token, "cf-test-token")
            self.assertNotIn("dns", path)
            if (method, path) == ("GET", "/accounts"):
                return 200, {"success": True, "result": [{"id": "a" * 32}]}
            if method == "GET" and path == "/accounts/" + "a" * 32:
                return 200, {"success": True, "result": {"id": "a" * 32}}
            if method == "GET" and path == "/zones?account.id=" + "a" * 32:
                return 200, {"success": True, "result": [{"account": {"id": "a" * 32}}] * 2}
            if method == "POST" and path.endswith("/storage/kv/namespaces"):
                self.assertTrue(body["title"].startswith("commandos-l1-04-test-"))
                return 200, {"success": True, "result": {"id": "b" * 32, "title": body["title"]}}
            if method == "PUT" and path.endswith("/values/l1-04"):
                self.assertEqual(body, b"ok")
                return 200, {"success": True}
            if method == "GET" and path.endswith("/values/l1-04"):
                return 200, b"ok"
            if method == "DELETE":
                return 200, {"success": True}
            if method == "GET":
                return 404, {"success": False, "errors": [{"code": 10013}]}
            raise AssertionError(method + " " + path)

        result = cf.rehearse("cf-test-token", transport, 1700000000)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["zones"], 2)
        self.assertEqual(result["cleanup"], "ok")
        self.assertIsNone(result["leftover_id"])
        self.assertTrue(result["kv_deleted"])
        self.assertEqual(result["zone_writes"], 0)
        self.assertFalse(any(path.startswith("/zones/") or "dns" in path for _, path in seen))
        self.assertNotIn("cf-test-token", json.dumps(result))
        again = []

        def second(method, path, body, token):
            again.append((method, path, body if isinstance(body, dict) else None))
            return transport(method, path, body, token)

        other = cf.rehearse("cf-test-token", second, 1700000000)
        self.assertEqual(other["cleanup"], "ok")
        posted = [body["title"] for method, path, body in again if method == "POST" and isinstance(body, dict)]
        self.assertEqual(len(posted), 1)
        self.assertNotEqual(posted[0], "commandos-l1-04-test-1700000000")
        self.assertTrue(posted[0].startswith("commandos-l1-04-test-1700000000-"))
        self.assertNotIn("cf-test-token", json.dumps(other))
        missing = cf.run({"mode": "live"})
        self.assertEqual(missing, {"status": "BLOCKED", "reason": "cloudflare token file is missing"})
        owner_file(self.config / "cloudflare.token", "super-secret-token", 0o644)
        denied = cf.run({"mode": "live"})
        self.assertEqual(denied["status"], "BLOCKED")
        self.assertNotIn("super-secret-token", json.dumps(denied))

    def test_email_is_dry_run_and_allow_listed(self):
        self.assertEqual(set(mail.PROVIDERS), {"gmail", "zoho", "icloud"})
        self.assertEqual(mail.PROVIDERS["gmail"]["smtp"], ("smtp.gmail.com", 587))
        self.assertEqual(mail.PROVIDERS["zoho"]["imap"][1], 993)
        self.assertEqual(mail.PROVIDERS["icloud"]["smtp"][0], "smtp.mail.me.com")
        self.assertEqual(mail.run({})["status"], "BLOCKED")
        owner_file(self.config / "email-allowlist", "owner@example.com\n")
        dry = mail.prepare_send("gmail", "owner@example.com", "dry-run")
        self.assertEqual(dry["status"], "dry-run")
        self.assertFalse(dry["sent"])
        self.assertEqual(mail.prepare_send("gmail", "other@example.com", "dry-run")["status"], "rejected")
        self.assertEqual(mail.prepare_send("gmail", "owner@example.com", "live")["status"], "BLOCKED")
        self.assertEqual(mail.prepare_send("gmail", None, "dry-run")["status"], "rejected")
        self.assertEqual(mail.prepare_send("gmail", " Owner@Example.com ", "dry-run")["to"], "owner@example.com")
        self.assertEqual(mail.prepare_send("gmail", ["owner@example.com"], "dry-run")["status"], "rejected")
        self.assertEqual(mail.prepare_send("gmail", "owner@example.com,evil@example.com", "live")["status"], "rejected")
        self.assertEqual(mail.prepare_send("gmail", "owner@example.com\r\nBcc: evil@example.com", "live")["sent"], False)
        self.assertEqual(mail.send_live("gmail", "owner@example.com", "Hello\r\nBcc: evil@example.com")["status"], "rejected")
        parsed = mail.parse_headers(b"From: Owner <owner@example.com>\nSubject: Hello\nDate: Tue, 1 Jan 2026 00:00:00 +0000\n\nbody secret")
        self.assertEqual(parsed["headers"]["subject"], "Hello")
        self.assertNotIn("body", parsed["headers"])
        owner_file(self.config / "email-gmail-username", "owner@example.com\n")
        owner_file(self.config / "email-gmail-app-password", "app-password-value\n")

        class FakeSMTP:
            def __init__(self, host, port, timeout=20):
                self.host = host
            def starttls(self, *, context):
                pass
            def login(self, user, password):
                self.user = user
            def send_message(self, message, *, from_addr, to_addrs):
                FakeSMTP.message = message
            def quit(self):
                pass

        sent = mail.send_live("gmail", " Owner@Example.com ", "ping", smtp_factory=FakeSMTP)
        self.assertEqual(sent["status"], "ok")
        self.assertEqual(sent["to"], "owner@example.com")
        self.assertEqual(FakeSMTP.message["To"], "owner@example.com")
        self.assertEqual(FakeSMTP.message["From"], "owner@example.com")
        self.assertEqual(FakeSMTP.message["Subject"], "ping")
        self.assertTrue(FakeSMTP.message["Date"])
        self.assertTrue(FakeSMTP.message["Message-ID"])
        self.assertIn("CommandOS phase 1B mail check.", FakeSMTP.message.get_content())
        self.assertNotIn("dry path", FakeSMTP.message.as_string())
        self.assertNotIn("app-password-value", json.dumps(sent))

    def test_ai_fallback_quota_and_prompt_limit(self):
        self.assertEqual(ai.generate("show the token")["status"], "rejected")
        keys = {"pollinations": None, "gemini": None, "openrouter": "or-key"}

        def fail(prompt, key, model):
            raise OSError("down")

        def unused(prompt, key, model):
            raise AssertionError("skipped provider was called")

        def openrouter(prompt, key, model):
            self.assertEqual(key, "or-key")
            return "pong", 3

        result = ai.generate(ai.PROMPT, transports={"pollinations": fail, "gemini": unused, "openrouter": openrouter},
                             keys=keys, quota=ai.Quota(), now=1000)
        self.assertEqual(result["provider"], "openrouter")
        self.assertEqual(result["model"], "openrouter/free")
        self.assertEqual(result["tokens"], 3)
        self.assertIsNone(result["cost_usd"])
        self.assertNotIn("or-key", json.dumps(result))
        quota = ai.Quota(limit=1, window=60)
        calls = []

        def pollinations(prompt, key, model):
            calls.append("pollinations")
            return "pong", None

        def gemini(prompt, key, model):
            calls.append("gemini")
            return "pong", 4

        keyed = {"pollinations": None, "gemini": "gem-key", "openrouter": None}
        transports = {"pollinations": pollinations, "gemini": gemini, "openrouter": unused}
        first = ai.generate(ai.PROMPT, transports=transports, keys=keyed, quota=quota, now=1000)
        second = ai.generate(ai.PROMPT, transports=transports, keys=keyed, quota=quota, now=1010)
        self.assertEqual([first["provider"], second["provider"]], ["pollinations", "gemini"])
        self.assertEqual(calls, ["pollinations", "gemini"])
        self.assertEqual(ai.generate(ai.PROMPT, transports={"pollinations": fail, "gemini": fail, "openrouter": fail},
                                    keys={"pollinations": None, "gemini": None, "openrouter": None},
                                    quota=ai.Quota(), now=1000)["status"], "BLOCKED")

    def test_web_static_page_and_renderer_fallback(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/page":
                    body, kind = b"<html><title>CommandOS phase 1B</title><body>static</body></html>", "text/html"
                else:
                    body, kind = b'{"ok": true}', "application/json"
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        page = web.fetch(f"http://127.0.0.1:{port}/page", 2, "html")
        payload = web.fetch(f"http://127.0.0.1:{port}/data", 2, "json")
        self.assertEqual(page["title"], "CommandOS phase 1B")
        self.assertEqual(payload["json"], {"ok": True})
        rendered = web.render(f"http://127.0.0.1:{port}/page", runner=lambda url, timeout: "rendered marker")
        self.assertEqual(rendered["text"], "rendered marker")
        blocked = web.render(f"http://127.0.0.1:{port}/page", runner=lambda url, timeout: (_ for _ in ()).throw(RuntimeError("missing")))
        self.assertEqual(blocked["reason"], "playwright chromium is not installed")

    def test_drive_metadata_id_and_quota_without_token_output(self):
        config = self.config / "rclone.conf"
        owner_file(config, "[commandos-drive]\ntype = drive\nscope = drive.readonly\ntoken = fake-token\n")
        seen = []

        def runner(argv, **_kwargs):
            seen.append(argv)
            self.assertNotIn("fake-token", " ".join(argv))
            if "about" in argv:
                return subprocess.CompletedProcess(argv, 0, '{"total": 9, "used": 4, "free": 5}', "")
            if any("root_folder_id=" in arg for arg in argv):
                return subprocess.CompletedProcess(argv, 0, '[{"Size": 12}]', "")
            return subprocess.CompletedProcess(argv, 0, '[{"IsDir": false}, {"IsDir": true}]', "")

        meta = drive.metadata(runner, config)
        ident = drive.read_id("1a1CMMbU5e1Fxtk0bWbTtW55qxZbfea-O", runner, config)
        usage = drive.quota(runner, config)
        self.assertEqual(meta["files"], 1)
        self.assertEqual(ident["size"], 12)
        self.assertEqual(usage["free"], 5)
        self.assertNotIn("fake-token", json.dumps([meta, ident, usage]))
        self.assertTrue(any("1a1CMMbU5e1Fxtk0bWbTtW55qxZbfea-O" in arg for arg in seen[1]))
        missing = drive.metadata(runner, self.config / "missing.conf")
        self.assertEqual(missing["status"], "BLOCKED")

    def test_inventory_lists_size_and_path_and_export_stays_dry_run(self):
        repo = Path(self.tmp.name) / "repo"
        (repo / "systemd").mkdir(parents=True)
        (repo / "systemd" / "commandos-heartbeat.timer").write_text("OnCalendar=*:0/5\n", encoding="utf-8")
        (repo / "sample-repo").mkdir()
        sources = Path(self.tmp.name) / "sources"
        sources.mkdir()
        (sources / "notes.txt").write_text("TOP-SECRET-BYTES", encoding="utf-8")
        destination = Path(self.tmp.name) / "private" / "inventory.json"
        inventory.write_inventory(destination, repo=repo, sources=sources,
                                 drive_quota={"status": "BLOCKED", "reason": "rclone config file is missing"})
        text = destination.read_text(encoding="utf-8")
        self.assertNotIn("TOP-SECRET-BYTES", text)
        self.assertIn("notes.txt", text)
        self.assertIn("commandos-heartbeat.timer", text)
        self.assertIn("sample-repo", text)
        plan = inventory.export_plan(size=1000, disk_free=10000)
        self.assertEqual(plan["status"], "dry-run")
        self.assertEqual(plan["file_id"], inventory.EXPORT_FILE_ID)
        self.assertEqual(plan["original"], "read-only")
        self.assertFalse(plan["copy_executed"])
        self.assertEqual(plan["need_bytes"], 2500)
        blocked = inventory.export_plan(size=1000, disk_free=100)
        self.assertEqual(blocked["status"], "BLOCKED")
        self.assertEqual(inventory.export_plan(size=1000, disk_free=10000, dry_run=False)["status"], "BLOCKED")
        archive = Path(self.tmp.name) / "sample.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("hello.txt", "hello")
        manifest = inventory.member_manifest(archive)
        self.assertEqual(manifest[0]["name"], "hello.txt")
        self.assertEqual(manifest[0]["size"], 5)
        self.assertEqual(len(manifest[0]["sha256"]), 64)

    def test_live_check_records_blocked_result(self):
        output = Path(self.tmp.name) / "outputs"
        database = Path(self.tmp.name) / "worker.sqlite3"
        with closing(sqlite3.connect(database)) as db, db:
            ledger.initialize(db)
            result = live.record(db, output, "adapter_cloudflare", {"mode": "live"}, 1_800_000_000,
                                 key="l1b-cloudflare-live", deadline=1_800_003_600)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["adapter_status"], "BLOCKED")
        self.assertEqual(result["attempt"], 1)
        payload = json.loads((output / (result["exec_id"] + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "BLOCKED")
        with closing(sqlite3.connect(database)) as db, db:
            ledger.initialize(db)
            row = ledger.get_execution(db, tenant="nexus", exec_id=result["exec_id"])
            again = live.record(db, output, "adapter_cloudflare", {"mode": "live"}, 1_800_000_100,
                                key="l1b-cloudflare-live", deadline=1_800_003_600)
            history = ledger.execution_history(
                db, tenant="nexus", employee="nexus-adapter", operation="adapter_cloudflare",
                task_id=result["task_id"])
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_type"], "Blocked")
        self.assertEqual(row["error_detail"], payload["reason"])
        self.assertEqual(again["status"], "failed")
        self.assertEqual(len(history), 1)

    def test_cloudflare_deletes_namespace_when_put_fails(self):
        deleted = []

        def transport(method, path, body, token):
            if method == "GET" and path == "/accounts":
                return 200, {"success": True, "result": [{"id": "c" * 32}]}
            if method == "GET" and path == "/accounts/" + "c" * 32:
                return 200, {"success": True, "result": {"id": "c" * 32}}
            if method == "GET" and path == "/zones?account.id=" + "c" * 32:
                return 200, {"success": True, "result": []}
            if method == "POST":
                return 200, {"success": True, "result": {"id": "d" * 32, "title": body["title"]}}
            if method == "PUT":
                return 500, {}
            if method == "DELETE":
                deleted.append(path)
                return 200, {"success": True}
            if method == "GET":
                return 404, {"success": False, "errors": [{"code": 10013}]}
            raise AssertionError(path)

        result = cf.rehearse("cf-test-token", transport, 42)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["cleanup"], "ok")
        self.assertIsNone(result["leftover_id"])
        self.assertTrue(deleted)
        self.assertNotIn("cf-test-token", json.dumps(result))

        def stuck(method, path, body, token):
            if method == "GET" and path == "/accounts":
                return 200, {"success": True, "result": [{"id": "c" * 32}]}
            if method == "GET" and path == "/accounts/" + "c" * 32:
                return 200, {"success": True, "result": {"id": "c" * 32}}
            if method == "GET" and path == "/zones?account.id=" + "c" * 32:
                return 200, {"success": True, "result": []}
            if method == "POST":
                return 200, {"success": True, "result": {"id": "e" * 32, "title": body["title"]}}
            if method == "PUT":
                return 500, {}
            if method == "DELETE":
                return 500, {}
            if method == "GET":
                return 200, {"success": True, "result": {"id": "e" * 32}}
            raise AssertionError(path)

        failed = cf.rehearse("cf-test-token", stuck, 43)
        self.assertEqual(failed["cleanup"], "failed")
        self.assertEqual(failed["leftover_id"], "e" * 32)
        self.assertNotIn("cf-test-token", json.dumps(failed))

    def test_live_retry_is_idempotent_and_keeps_attempt_numbers(self):
        output = Path(self.tmp.name) / "retry-outputs"
        database = Path(self.tmp.name) / "retry.sqlite3"
        calls = {"n": 0}

        def invoke(_params):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"status": "failed", "reason": "temporary lookup failure", "retry": True}
            return {"status": "ok", "text": "pong"}

        with closing(sqlite3.connect(database)) as db, db:
            ledger.initialize(db)
            first = live.record(db, output, "adapter_ai", {"mode": "live"}, 5000, key="l1b-retry",
                                deadline=9000, invoke=invoke)
            self.assertEqual(first["status"], "queued")
            self.assertEqual(first["attempt"], 1)
            waiting = live.record(db, output, "adapter_ai", {"mode": "live"}, 5029, key="l1b-retry",
                                  deadline=9000, invoke=invoke)
            self.assertEqual(waiting["status"], "waiting")
            second = live.record(db, output, "adapter_ai", {"mode": "live"}, 5030, key="l1b-retry",
                                 deadline=9000, invoke=invoke)
            self.assertEqual(second["status"], "succeeded")
            self.assertEqual(second["attempt"], 2)
            third = live.record(db, output, "adapter_ai", {"mode": "live"}, 5100, key="l1b-retry",
                                deadline=9000, invoke=invoke)
            history = ledger.execution_history(
                db, tenant="nexus", employee="nexus-adapter", operation="adapter_ai", task_id=first["task_id"])
        self.assertTrue(third.get("duplicate"))
        self.assertEqual([row["attempt"] for row in history], [1, 2])
        self.assertEqual(history[0]["status"], "failed")
        self.assertEqual(history[0]["error_type"], "Failed")
        self.assertEqual(history[0]["error_detail"], "temporary lookup failure")
        self.assertEqual(history[1]["status"], "succeeded")
        saved = json.loads((output / (first["exec_id"] + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(saved["reason"], "temporary lookup failure")

    def test_cli_mail_actions_and_provider_keys_use_the_real_entry_point(self):
        root = Path(self.tmp.name) / "home"
        calls = []

        def invoke(_loaded, name, values):
            self.assertEqual(name, "adapter_email")
            calls.append(values)
            return {"status": "ok"}

        def run(*options):
            with redirect_stdout(io.StringIO()) as output:
                status = live.main(["--adapter", "adapter_email", "--mode", "live", *options])
            self.assertEqual(status, 0)
            return json.loads(output.getvalue())

        with patch.object(Path, "home", return_value=root), patch.object(
            live.dispatch, "run", side_effect=invoke
        ), patch.object(live.heartbeat, "utc_now", side_effect=(5000, 5010, 5020, 5030)):
            gmail = run("--provider", "gmail", "--action", "headers")
            zoho = run("--provider", "zoho", "--action", "headers")
            send = run("--provider", "gmail", "--to", "Owner+test@example.com")
            replay = run("--action", "send", "--to", "owner+test@example.com")
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2]["to"], "owner+test@example.com")
        self.assertEqual(replay["task_id"], send["task_id"])
        self.assertEqual(len({gmail["task_id"], zoho["task_id"], send["task_id"]}), 3)

    def test_cli_retry_preserves_deadline_and_uses_observed_completion_time(self):
        root = Path(self.tmp.name) / "retry-home"
        calls = []

        def invoke(_loaded, _operation, params):
            calls.append(params)
            if len(calls) == 1:
                return {"status": "failed", "reason": "temporary", "retry": True}
            return {"status": "ok"}

        def run():
            with redirect_stdout(io.StringIO()) as output:
                code = live.main(["--adapter", "adapter_ai", "--mode", "live", "--run-id", "retry-check"])
            return code, json.loads(output.getvalue())

        with patch.object(Path, "home", return_value=root), patch.object(
            live.dispatch, "run", side_effect=invoke
        ), patch.object(live.heartbeat, "utc_now", side_effect=(5000, 5036, 5037)), patch.object(
            live.time, "monotonic", side_effect=(10, 17, 20, 30, 34)
        ):
            first_code, first = run()
            waiting_code, waiting = run()
            final_code, final = run()
        self.assertEqual((first_code, waiting_code, final_code), (75, 75, 0))
        self.assertEqual(waiting["status"], "waiting")
        self.assertEqual(first["task_id"], final["task_id"])
        self.assertEqual(final["attempt"], 2)
        with closing(sqlite3.connect(root / "commandos" / "state" / "worker.sqlite3")) as db, db:
            deadline = db.execute("SELECT deadline FROM private_tasks").fetchone()[0]
            row = ledger.get_execution(db, tenant="nexus", exec_id=first["exec_id"])
            last = ledger.get_execution(db, tenant="nexus", exec_id=final["exec_id"])
        self.assertEqual(deadline, 8600)
        self.assertEqual((row["ended_at"], last["ended_at"]), (5007, 5041))

    def test_unverified_usage_and_interrupted_smtp_do_not_pass_or_retry(self):
        directory = Path(self.tmp.name) / "outputs"
        with closing(sqlite3.connect(":memory:")) as db, db:
            ledger.initialize(db)
            unknown = live.record(
                db, directory, "adapter_oci_usage", {"mode": "live"}, 5000,
                invoke=lambda _: {"status": "unknown", "reason": "no provider proof"})
            self.assertEqual(unknown["status"], "failed")
            self.assertEqual(ledger.get_execution(db, tenant="nexus", exec_id=unknown["exec_id"])
                             ["error_type"], "Unavailable")
            params = {"mode": "live", "to": "owner@example.com"}

            def interrupted(_):
                raise SystemExit("simulated process interruption")

            with self.assertRaises(SystemExit):
                live.record(db, directory, "adapter_email", params, 6000, invoke=interrupted)
            resumed = live.record(db, directory, "adapter_email", params, 6301, invoke=interrupted)
            self.assertEqual(resumed["status"], "failed")
            self.assertEqual(resumed["attempt"], 1)


if __name__ == "__main__":
    unittest.main()
