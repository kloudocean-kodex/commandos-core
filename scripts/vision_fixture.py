"""Offline browser evidence smoke test. No external navigation or real account data."""
import argparse
import hashlib
import json
from pathlib import Path

HTML = """<!doctype html><html lang="en"><meta charset="utf-8"><title>CommandOS synthetic dashboard</title><body><h1>CommandOS synthetic dashboard</h1><p role="status">Pending</p><button id="verify">Verify fixture</button><script>document.getElementById('verify').onclick=()=>document.querySelector('[role=status]').textContent='Verified';</script></body></html>"""


def capture(output, executable=None):
    from playwright.sync_api import sync_playwright, expect
    output = Path(output)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=executable, headless=True)
        try:
            context = browser.new_context(offline=True, service_workers="block", viewport={"width": 800, "height": 500})
            context.route("**/*", lambda route: route.abort())
            page = context.new_page()
            page.set_content(HTML, wait_until="domcontentloaded", timeout=10000)
            expect(page.get_by_role("status")).to_have_text("Pending")
            page.get_by_role("button", name="Verify fixture").click(timeout=10000)
            expect(page.get_by_role("status")).to_have_text("Verified")
            (output / "text.txt").write_text(page.locator("body").inner_text(), encoding="utf-8")
            (output / "accessibility.txt").write_text(page.locator("body").aria_snapshot(), encoding="utf-8")
            (output / "page.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(output / "screenshot.png"), timeout=10000)
            result = {"schema": 1, "fixture": True, "verified": True, "title": page.title(), "status": page.get_by_role("status").inner_text(), "browser_version": browser.version}
            (output / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        finally:
            browser.close()
    manifest = {"schema": 1, "files": {f.name: {"sha256": hashlib.sha256(f.read_bytes()).hexdigest(), "bytes": f.stat().st_size} for f in sorted(output.iterdir())}}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--executable")
    args = parser.parse_args()
    print(json.dumps(capture(args.output, args.executable)))
