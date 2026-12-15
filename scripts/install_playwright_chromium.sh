#!/bin/sh
# Install headless Chromium for the web adapter in the Nexus owner's virtual environment.
set -eu
umask 077
web_venv="$HOME/commandos/venvs/web"
web_python="$web_venv/bin/python"
export PLAYWRIGHT_BROWSERS_PATH="$web_venv/browsers"

blocked() {
  echo "BLOCKED: playwright chromium is not installed ($1)" >&2
  exit 1
}

mkdir -p "$HOME/commandos/venvs"
if [ ! -e "$web_venv" ]; then
  python3 -m venv "$web_venv" || blocked "Python venv support is unavailable"
fi
if [ -L "$web_venv" ] || [ ! -f "$web_venv/pyvenv.cfg" ] || [ ! -x "$web_python" ]; then
  blocked "the existing web venv is unusable"
fi
"$web_python" -I -m pip --isolated install --disable-pip-version-check \
  --index-url https://pypi.org/simple --only-binary=:all: playwright \
  || blocked "Playwright package installation failed"
unset PLAYWRIGHT_DOWNLOAD_HOST PLAYWRIGHT_CHROMIUM_DOWNLOAD_HOST
"$web_python" -I -m playwright install --only-shell chromium \
  || blocked "headless Chromium download failed"
timeout 30 "$web_python" -I - <<'PY' || blocked "Chromium failed to start; check the installed system libraries"
from playwright.sync_api import sync_playwright

with sync_playwright() as playwright:
    browser = playwright.chromium.launch(headless=True)
    try:
        page = browser.new_page()
        assert page.evaluate("6 * 7") == 42
    finally:
        browser.close()
PY
echo "Playwright headless Chromium launched successfully from the owner web venv."
