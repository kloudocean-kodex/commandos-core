"""Fetch HTML or JSON, and optionally render with headless Playwright Chromium."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit
import urllib.request

from adapter_credentials import blocked

TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
RENDER_URLS = {"https://example.com", "https://example.com/"}
MISSING_CHROMIUM = "playwright chromium is not installed"


def describe():
    return {"name": "adapter_web", "kind": "http-and-playwright", "network": True,
            "renderer": "playwright-chromium"}


def run(params=None):
    params = params or {}
    mode = params.get("mode", "offline")
    if mode == "offline":
        return {"status": "offline", "html": True, "json": True, "renderer": "playwright-chromium"}
    url = params.get("url", "")
    kind = params.get("kind", "html")
    timeout = params.get("timeout", 10)
    if kind == "render":
        return render(url, timeout)
    fetched = fetch(url, timeout, kind=kind)
    if fetched.get("status") != "ok":
        return fetched
    return summary(fetched)


def allowed_url(url):
    if not isinstance(url, str) or len(url) > 200 or any(ord(ch) < 33 or ch in "\r\n" for ch in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or parts.username or parts.password or not parts.hostname:
        return False
    return True


def fetch(url, timeout, kind="html", opener=None):
    if not allowed_url(url):
        return {"status": "rejected", "reason": "url is not allowed"}
    if type(timeout) is not int or not 1 <= timeout <= 20:
        return {"status": "rejected", "reason": "timeout out of bounds"}
    if kind not in ("html", "json"):
        return {"status": "rejected", "reason": "unknown fetch kind"}
    request = urllib.request.Request(url, headers={"User-Agent": "CommandOS-Nexus/1b"})
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=timeout) as response:
            raw = response.read(65536)
            content_type = response.headers.get("Content-Type", "")
            status = getattr(response, "status", 200)
    except (OSError, urllib.error.URLError):
        return {"status": "failed", "reason": "fetch failed"}
    if kind == "json":
        try:
            payload = json.loads(raw.decode())
        except (UnicodeError, json.JSONDecodeError):
            return {"status": "failed", "reason": "json decode failed"}
        if not isinstance(payload, dict):
            return {"status": "failed", "reason": "json object required"}
        return {"status": "ok", "kind": "json", "bytes": len(raw), "http_status": status, "json": payload}
    title = ""
    match = TITLE.search(raw.decode("utf-8", "replace"))
    if match:
        title = " ".join(match.group(1).split())[:120]
    return {"status": "ok", "kind": "html", "bytes": len(raw), "http_status": status,
            "content_type": content_type.split(";")[0][:80], "title": title,
            "sha256": hashlib.sha256(raw).hexdigest(), "body": raw.decode("utf-8", "replace")}


def summary(fetched):
    item = {key: fetched.get(key) for key in ("status", "kind", "bytes", "http_status", "title", "sha256")}
    if fetched.get("kind") == "json":
        item["keys"] = sorted(fetched.get("json", {}))[:20]
    return item


def render(url, timeout=10, runner=None):
    if not allowed_url(url):
        return {"status": "rejected", "reason": "url is not allowed"}
    if type(timeout) is not int or not 1 <= timeout <= 20:
        return {"status": "rejected", "reason": "timeout out of bounds"}
    if runner is None:
        if url not in RENDER_URLS:
            return {"status": "rejected", "reason": "render URL is not allow-listed"}
        return _render_installed(url, timeout)
    try:
        text = runner(url, timeout)
    except (OSError, RuntimeError):
        return blocked(MISSING_CHROMIUM)
    return _rendered(text)


def _rendered(text):
    if not isinstance(text, str):
        return {"status": "failed", "reason": "renderer returned no text"}
    return {"status": "ok", "kind": "render", "text": " ".join(text.split())[:200]}


def _render_installed(url, timeout):
    home = Path.home()
    venv = home / "commandos" / "venvs" / "web"
    python = venv / "bin" / "python"
    if not python.is_file() or not (venv / "pyvenv.cfg").is_file():
        return blocked(MISSING_CHROMIUM)
    try:
        process = subprocess.run(
            [str(python), "-B", "-E", "-s", str(Path(__file__).resolve()), "--render-child", url, str(timeout)],
            capture_output=True, text=True, encoding="utf-8", timeout=timeout + 10, check=False,
            env={"PATH": os.defpath, "HOME": str(home), "LANG": "C.UTF-8",
                 "PLAYWRIGHT_BROWSERS_PATH": str(venv / "browsers")},
        )
    except subprocess.TimeoutExpired:
        return {"status": "failed", "reason": "chromium render timed out"}
    except (OSError, UnicodeError):
        return blocked(MISSING_CHROMIUM)
    if process.returncode == 2:
        return blocked(MISSING_CHROMIUM)
    if process.returncode != 0 or len(process.stdout) > 1000:
        return {"status": "failed", "reason": "chromium render failed"}
    try:
        body = json.loads(process.stdout)
    except json.JSONDecodeError:
        return {"status": "failed", "reason": "chromium render output invalid"}
    observed = _rendered(body)
    if observed["status"] == "ok":
        observed["javascript_verified"] = True
    return observed


def playwright_render(url, timeout):
    if url not in RENDER_URLS or type(timeout) is not int or not 1 <= timeout <= 20:
        raise ValueError("invalid renderer parameters")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            def route_example(route):
                if route.request.method != "GET" or route.request.url not in RENDER_URLS:
                    route.abort()
                    return
                response = route.fetch(max_redirects=0, timeout=timeout * 1000)
                if 300 <= response.status < 400:
                    route.abort()
                    return
                route.fulfill(response=response)

            context = browser.new_context(service_workers="block")
            context.route("**/*", route_example)
            page = context.new_page()
            response = page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
            if response is None or not response.ok or page.url not in RENDER_URLS:
                raise RuntimeError("public example navigation failed")
            observed = page.evaluate("() => ({text: document.body.innerText, calculated: 6 * 7})")
            if observed["calculated"] != 42 or not isinstance(observed["text"], str):
                raise RuntimeError("javascript proof unavailable")
            return " ".join(observed["text"].split())[:200]
        finally:
            browser.close()


def _main(args):
    if args == ["--render-example"]:
        outcome = render("https://example.com", 15)
        print(json.dumps(outcome))
        return 0 if outcome["status"] == "ok" else 1
    if len(args) != 3 or args[0] != "--render-child" or args[1] not in RENDER_URLS:
        return 1
    try:
        timeout = int(args[2])
        value = playwright_render(args[1], timeout)
    except ImportError:
        return 2
    except Exception as exc:
        if "Executable doesn't exist" in str(exc) or "missing dependencies" in str(exc):
            return 2
        return 1
    print(json.dumps(value))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
