#!/bin/sh
# Install headless Chromium for the web adapter. Failure leaves a documented BLOCKED reason.
set -eu
umask 077
echo "Installing Playwright Chromium for this machine, including ARM64 when that is the host."
if ! python3 -m pip install --user --disable-pip-version-check playwright; then
  echo "BLOCKED: playwright chromium is not installed" >&2
  echo "pip could not install the playwright package. No browser was changed." >&2
  exit 1
fi
if ! python3 -m playwright install --with-deps chromium; then
  echo "BLOCKED: playwright chromium is not installed" >&2
  echo "The Playwright package is present, but Chromium or its operating-system libraries did not install." >&2
  echo "On Nexus, install the distro libraries Playwright documents for Chromium, then rerun this script." >&2
  echo "Use the Chromium build that matches the host architecture. Do not copy an x64 browser onto ARM64." >&2
  exit 1
fi
echo "Playwright Chromium is installed for python3."
