"""Offline Phase 1B adapter tests. Live provider calls stay on Nexus."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import adapter_ai as ai
import adapter_cloudflare as cf
import adapter_dispatch as dispatch
import adapter_drive as drive
import dashboard_snapshot
import adapter_email as mail
import adapter_inventory as inventory
import adapter_live as live
import adapter_oci_usage as oci
import adapter_registry
import adapter_web as web
import nexus_worker
import private_task_ledger as ledger
import stage_release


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
            self.assertIn(name + ".py", stage_release.RUNTIME)
        self.assertIn("systemd/commandos-heartbeat.service", stage_release.FILES)
        service = Path(__file__).resolve().parents[1] / "systemd" / "commandos-heartbeat.service"
        self.assertIn("Restart=on-failure", service.read_text(encoding="utf-8"))
        self.assertIn('"spend_usd": None', Path(nexus_worker.__file__).read_text(encoding="utf-8"))
        self.assertIn("lease_token=?", Path(ledger.__file__).read_text(encoding="utf-8"))

    def test_cloudflare_kv_rehearsal_and_missing_token(self):
        seen = []

        def transport(method, path, body, token):
            seen.append((method, path))
            self.assertEqual(token, "cf-test-token")
            self.assertNotIn("dns", path)
            if (method, path) == ("GET", "/accounts"):
                return 200, {"result": [{"id": "a" * 32}]}
            if (method, path) == ("GET", "/zones"):
                return 200, {"result": [{}, {}]}
            if method == "POST" and path.endswith("/storage/kv/namespaces"):
                self.assertTrue(body["title"].startswith("commandos-l1-04-test-"))
                return 200, {"result": {"id": "b" * 32}}
            if method == "PUT" and path.endswith("/values/l1-04"):
                self.assertEqual(body, b"ok")
                return 200, {}
            if method == "GET" and path.endswith("/values/l1-04"):
                return 200, b"ok"
            if method == "DELETE":
                return 200, {}
            if method == "GET":
                return 404, {}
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
            def starttls(self):
                pass
            def login(self, user, password):
                self.user = user
            def send_message(self, message):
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
        self.assertEqual(result["cost_usd"], 0)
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

    def test_oci_usage_reports_not_authorized(self):
        offline = oci.run({})
        self.assertEqual(offline["reason"], "unknown: not authorized")
        self.assertFalse(offline["applied"])
        self.assertIsNone(offline["spend_usd"])
        self.assertIn("read usage-reports in tenancy", " ".join(oci.POLICY))

        def unauthorized():
            return subprocess.CompletedProcess([], 1, "", "NotAuthorizedOrNotFound")

        live_result = oci.query(unauthorized)
        self.assertEqual(live_result["reason"], "unknown: not authorized")
        self.assertFalse(live_result["applied"])

    def test_live_check_records_blocked_result(self):
        output = Path(self.tmp.name) / "outputs"
        database = Path(self.tmp.name) / "worker.sqlite3"
        with sqlite3.connect(database) as db:
            ledger.initialize(db)
            result = live.record(db, output, "adapter_cloudflare", {"mode": "live"}, 1_800_000_000,
                                 key="l1b-cloudflare-live", deadline=1_800_003_600)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["adapter_status"], "BLOCKED")
        self.assertEqual(result["attempt"], 1)
        payload = json.loads((output / (result["exec_id"] + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "BLOCKED")
        with sqlite3.connect(database) as db:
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
                return 200, {"result": [{"id": "c" * 32}]}
            if method == "GET" and path == "/zones":
                return 200, {"result": []}
            if method == "POST":
                return 200, {"result": {"id": "d" * 32}}
            if method == "PUT":
                return 500, {}
            if method == "DELETE":
                deleted.append(path)
                return 200, {}
            if method == "GET":
                return 404, {}
            raise AssertionError(path)

        result = cf.rehearse("cf-test-token", transport, 42)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["cleanup"], "ok")
        self.assertIsNone(result["leftover_id"])
        self.assertTrue(deleted)
        self.assertNotIn("cf-test-token", json.dumps(result))

        def stuck(method, path, body, token):
            if method == "GET" and path == "/accounts":
                return 200, {"result": [{"id": "c" * 32}]}
            if method == "GET" and path == "/zones":
                return 200, {"result": []}
            if method == "POST":
                return 200, {"result": {"id": "e" * 32}}
            if method == "PUT":
                return 500, {}
            if method == "DELETE":
                return 500, {}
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

        with sqlite3.connect(database) as db:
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

    def test_oci_success_keeps_currency_and_null_usd(self):
        payload = {"data": {"items": [{
            "computedAmount": 0.0, "currency": "SGD",
            "timeUsageStarted": "2026-12-05T00:00:00.000Z",
            "timeUsageEnded": "2026-12-06T00:00:00.000Z"}]}}
        parsed = oci.parse_usage(payload, "2026-12-06T12:00:00Z")
        self.assertEqual(parsed["currency"], "SGD")
        self.assertEqual(parsed["amount"], 0.0)
        self.assertEqual(parsed["period_start"], "2026-12-05T00:00:00Z")
        self.assertEqual(parsed["period_end"], "2026-12-06T00:00:00Z")
        self.assertIsNone(parsed["spend_usd"])
        self.assertIn("48 hours", parsed["freshness"])
        usd = oci.parse_usage({"data": {"items": [{
            "computedAmount": 1.5, "currency": "USD",
            "timeUsageStarted": "2026-12-05T00:00:00Z",
            "timeUsageEnded": "2026-12-06T00:00:00Z"}]}}, "2026-12-06T12:00:00Z")
        self.assertEqual(usd["spend_usd"], 1.5)
        denied = oci.query(lambda: subprocess.CompletedProcess([], 404, "", "NotAuthorizedOrNotFound"))
        self.assertEqual(denied["reason"], "unknown: not authorized")
        self.assertIsNone(denied["spend_usd"])

    def test_dashboard_snapshot_is_private_and_marks_stale_heartbeats(self):
        root = Path(self.tmp.name) / "commandos"
        (root / "runtime").mkdir(parents=True)
        (root / "runtime" / "installed-commit").write_text("ab" * 20 + "\n", encoding="utf-8")
        database = root / "state" / "worker.sqlite3"
        database.parent.mkdir(parents=True)
        now = 2_000_000_000
        with sqlite3.connect(database) as db:
            ledger.initialize(db)
            db.execute(
                """INSERT INTO private_tasks
                   (task_id, tenant, employee, operation, idempotency_key, input_sha256, deadline,
                    max_attempts, status, attempts, available_at)
                   VALUES ('taskheartbeat', 'nexus', 'nexus-timer', 'nexus.heartbeat', 'beat', ?, 9000, 1,
                           'completed', 1, 1000)""",
                ("a" * 64,))
            db.execute(
                """INSERT INTO private_tasks
                   (task_id, tenant, employee, operation, idempotency_key, input_sha256, deadline,
                    max_attempts, status, attempts, available_at)
                   VALUES ('taskadapter', 'nexus', 'nexus-adapter', 'adapter_cloudflare', 'cf', ?, 9000, 1,
                           'failed', 1, 1000)""",
                ("b" * 64,))
            db.execute(
                """INSERT INTO execution_records
                   (exec_id, tenant, task_id, operation, attempt, status, started_at, ended_at, error_type, error_detail)
                   VALUES ('11111111111111111111111111111111', 'nexus', 'taskheartbeat', 'nexus.heartbeat', 1, 'succeeded', ?, ?, NULL, NULL)""",
                (now - 20, now - 10))
            db.execute(
                """INSERT INTO execution_records
                   (exec_id, tenant, task_id, operation, attempt, status, started_at, ended_at, error_type, error_detail)
                   VALUES ('22222222222222222222222222222222', 'nexus', 'taskadapter', 'adapter_cloudflare', 1, 'failed', ?, ?, 'Blocked',
                           'cloudflare token file is missing')""",
                (now - 20, now - 10))
            db.commit()
        usage = {"status": "ok", "currency": "SGD", "period_start": "2026-12-05T00:00:00Z",
                 "period_end": "2026-12-06T00:00:00Z", "amount": 0.0, "spend_usd": None,
                 "freshness": "OCI billing can lag up to 48 hours", "reason": None}
        fresh = dashboard_snapshot.write_snapshot(
            root, now=now, usage=usage, timer_runner=lambda unit: "active")
        path = root / "state" / "dashboard-snapshot.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(fresh["stale"])
        body = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(body["installed_commit"], "ab" * 20)
        self.assertEqual(body["timers"]["commandos-heartbeat.timer"], "active")
        self.assertEqual(body["oci_usage"]["currency"], "SGD")
        self.assertIsNone(body["oci_usage"]["spend_usd"])
        self.assertEqual(body["adapters"][0]["blocked_reason"], "cloudflare token file is missing")
        self.assertNotIn("TOP-SECRET", path.read_text(encoding="utf-8"))
        stale = dashboard_snapshot.write_snapshot(
            root, now=now + 1000, usage=usage, timer_runner=lambda unit: "active")
        self.assertTrue(stale["stale"])
        self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["heartbeat"]["stale"])


if __name__ == "__main__":
    unittest.main()
