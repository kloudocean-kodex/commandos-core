"""Fetch HTML or JSON, and optionally render with headless Playwright Chromium."""
import hashlib
import json
import re
from urllib.parse import urlsplit
import urllib.request

from adapter_credentials import blocked

TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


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
    parts = urlsplit(url)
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
    if runner is None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return blocked("playwright chromium is not installed")
        runner = playwright_render
    try:
        text = runner(url, timeout)
    except (OSError, RuntimeError):
        return blocked("playwright chromium is not installed")
    if not isinstance(text, str):
        return {"status": "failed", "reason": "renderer returned no text"}
    return {"status": "ok", "kind": "render", "text": " ".join(text.split())[:200]}


def playwright_render(url, timeout):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(url, timeout=timeout * 1000)
            return page.inner_text("body")
        finally:
            browser.close()
