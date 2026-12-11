import os
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "systemd" / "commandos-heartbeat.service"
TIMER = ROOT / "systemd" / "commandos-heartbeat.timer"


@unittest.skipUnless(sys.platform == "linux", "real systemd is available only on Linux")
class HeartbeatSystemdTests(unittest.TestCase):
    def test_production_units_parse_and_preserve_five_minute_rate_budget(self):
        service = SERVICE.read_text(encoding="utf-8")
        timer = TIMER.read_text(encoding="utf-8")
        self.assertIn("StartLimitIntervalSec=20min", service)
        self.assertIn("StartLimitBurst=6", service)
        self.assertIn("Restart=no", service)
        self.assertIn("OnCalendar=*:0/5", timer)
        self.assertIn("Persistent=true", timer)
        interval_minutes = 20
        cadence_minutes = 5
        self.assertLess(math.ceil(interval_minutes / cadence_minutes) + 1, 6,
                        "Configured start burst must exceed timer starts per interval, including a boundary slot")
        if shutil.which("systemd-analyze"):
            subprocess.run(["systemd-analyze", "verify", str(SERVICE), str(TIMER)],
                           check=True, timeout=30, capture_output=True, text=True)
        else:
            self.skipTest("systemd-analyze is not installed on this Linux host")

    def test_real_manager_rate_limit_failure_recovery_and_no_restart(self):
        if not shutil.which("sudo") or not shutil.which("systemctl"):
            self.skipTest("systemd manager tools are unavailable")
        manager = subprocess.run(["sudo", "systemctl", "is-system-running"],
                                 capture_output=True, text=True, timeout=10)
        if manager.stdout.strip() not in ("running", "degraded", "maintenance", "starting", "stopping"):
            self.skipTest("this Linux host has no reachable systemd system manager")

        unit = f"commandos-ci-rate-probe-{os.getpid()}"
        service_path = Path("/run/systemd/system") / f"{unit}.service"
        with tempfile.TemporaryDirectory(prefix="commandos-systemd-") as temporary:
            folder = Path(temporary)
            fail_marker, run_log, probe = folder / "fail", folder / "runs.log", folder / "probe.py"
            fail_marker.write_text("fail\n", encoding="ascii")
            probe.write_text(
                "import pathlib, sys, time\n"
                "marker, log = map(pathlib.Path, sys.argv[1:])\n"
                "failed = marker.exists()\n"
                "label = 'fail' if failed else 'ok'\n"
                "with log.open('a', encoding='ascii') as stream:\n"
                "    stream.write(f'{time.monotonic_ns()} {label}\\n')\n"
                "raise SystemExit(1 if failed else 0)\n",
                encoding="utf-8",
            )
            contents = (
                "[Unit]\nDescription=Disposable CommandOS systemd rate-limit test\n"
                "StartLimitIntervalSec=4s\nStartLimitBurst=6\n\n"
                "[Service]\nType=oneshot\nRestart=no\n"
                f"ExecStart=/usr/bin/python3 -B {probe} {fail_marker} {run_log}\n"
            )
            local_unit = folder / f"{unit}.service"
            local_unit.write_text(contents, encoding="utf-8")
            try:
                subprocess.run(["sudo", "install", "-m", "644", str(local_unit), str(service_path)],
                               check=True, timeout=10)
                subprocess.run(["sudo", "systemctl", "daemon-reload"], check=True, timeout=10)
                for _ in range(6):
                    result = subprocess.run(["sudo", "systemctl", "start", f"{unit}.service"],
                                            capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                lines = run_log.read_text(encoding="ascii").splitlines()
                self.assertEqual(len(lines), 6, "Restart=no must produce one run per explicit start")
                times = [int(line.split()[0]) for line in lines]
                self.assertTrue(all(right - left > 200_000_000 for left, right in zip(times, times[1:])),
                                "A rapid restart loop occurred")

                limited = subprocess.run(["sudo", "systemctl", "start", f"{unit}.service"],
                                         capture_output=True, text=True, timeout=10)
                self.assertNotEqual(limited.returncode, 0, "The seventh start should hit the test rate limit")
                self.assertEqual(len(run_log.read_text(encoding="ascii").splitlines()), 6,
                                 "A rate-limited start must not execute the service")

                time.sleep(4.5)
                fail_marker.unlink()
                recovered = subprocess.run(["sudo", "systemctl", "start", f"{unit}.service"],
                                           capture_output=True, text=True, timeout=10)
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                self.assertEqual(run_log.read_text(encoding="ascii").splitlines()[-1].split()[1], "ok")
                restarts = subprocess.run(["sudo", "systemctl", "show", f"{unit}.service",
                                           "--property=NRestarts", "--value"],
                                          check=True, capture_output=True, text=True, timeout=10)
                self.assertEqual(restarts.stdout.strip(), "0")
            finally:
                subprocess.run(["sudo", "systemctl", "stop", f"{unit}.service"],
                               capture_output=True, timeout=10)
                subprocess.run(["sudo", "systemctl", "reset-failed", f"{unit}.service"],
                               capture_output=True, timeout=10)
                subprocess.run(["sudo", "rm", "-f", str(service_path)], check=False, timeout=10)
                subprocess.run(["sudo", "systemctl", "daemon-reload"], check=False, timeout=10)


if __name__ == "__main__":
    unittest.main()
