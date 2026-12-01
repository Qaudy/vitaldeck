import base64
import importlib.util
import json
import os
import pathlib
import re
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

import server


class ImportIsolationTests(unittest.TestCase):
    def test_module_import_has_no_running_sampler_by_default(self):
        """Importing server.py directly must not crash on unittest argv."""
        self.assertIsInstance(server.PORT, int)


class MetricsAndParserTests(unittest.TestCase):
    def test_net_bytes_prefers_pid1_net_dev_over_container_self(self):
        with tempfile.TemporaryDirectory() as proc_dir:
            self_net = pathlib.Path(proc_dir, "net")
            pid1_net = pathlib.Path(proc_dir, "1/net")
            self_net.mkdir(parents=True)
            pid1_net.mkdir(parents=True)
            (self_net / "dev").write_text(
                "Inter-|\n face |\n"
                "  eth0: 100 1 0 0 0 0 0 0 200 1 0 0 0 0 0 0\n"
            )
            (pid1_net / "dev").write_text(
                "Inter-|\n face |\n"
                "    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0\n"
                "  eth0: 50000 10 0 0 0 0 0 0 90000 20 0 0 0 0 0 0\n"
                "tailscale0: 1234 5 0 0 0 0 0 0 5678 9 0 0 0 0 0 0\n"
                "vethabc: 111 1 0 0 0 0 0 0 222 1 0 0 0 0 0 0\n"
            )
            with patch.object(server, "PROC", proc_dir):
                res = server.net_bytes()
            self.assertEqual(res, {"eth0": (50000, 90000), "tailscale0": (1234, 5678)})

    def test_cpu_temp_missing_positive_negative_and_invalid(self):
        with tempfile.TemporaryDirectory() as sys_dir, patch.object(server, "SYS", sys_dir):
            self.assertIsNone(server.cpu_temp_c())
            tz = pathlib.Path(sys_dir, "class/thermal/thermal_zone0")
            tz.mkdir(parents=True)
            (tz / "temp").write_text("58400\n")
            self.assertEqual(server.cpu_temp_c(), 58.4)
            (tz / "temp").write_text("-5000\n")
            self.assertEqual(server.cpu_temp_c(), -5.0)
            (tz / "temp").write_text("not_a_number\n")
            self.assertIsNone(server.cpu_temp_c())

    def test_disks_respects_zero_min_gb_skips_loop_squashfs_and_unescapes_spaces(self):
        mounts_txt = (
            "/dev/mmcblk0p1 /boot/firmware vfat rw 0 0\n"
            "/dev/loop0 /snap/core22/100 squashfs ro 0 0\n"
            "/dev/sda1 /mnt/My\\040Drive ext4 rw 0 0\n"
            "/dev/sda1 /mnt/bind_dup ext4 rw 0 0\n"
        )
        stat_512m = os.statvfs_result((4096, 4096, 131072, 100000, 100000, 0, 0, 0, 0, 255))
        stat_2g = os.statvfs_result((4096, 4096, 524288, 262144, 262144, 0, 0, 0, 0, 255))

        def fake_statvfs(path):
            if path == "/boot/firmware":
                return stat_512m
            if path == "/mnt/My Drive":
                return stat_2g
            raise AssertionError(f"unexpected statvfs path: {path!r}")

        with tempfile.TemporaryDirectory() as proc_dir:
            p1 = pathlib.Path(proc_dir, "1")
            p1.mkdir()
            (p1 / "mounts").write_text(mounts_txt)
            with patch.object(server, "PROC", proc_dir), \
                 patch.object(server, "HOST_ROOT", ""), \
                 patch("os.statvfs", side_effect=fake_statvfs):
                default_disks = server.disks()
                self.assertEqual([d["mount"] for d in default_disks], ["/mnt/My Drive"])
                all_disks = server.disks(min_gb=0)
                self.assertEqual([d["mount"] for d in all_disks], ["/boot/firmware", "/mnt/My Drive"])

    def test_cpu_times_and_meminfo(self):
        with tempfile.TemporaryDirectory() as proc_dir, patch.object(server, "PROC", proc_dir):
            pathlib.Path(proc_dir, "stat").write_text(
                "cpu  100 0 50 850 0 0 0 0\n"
                "cpu0 60 0 30 400 10 0 0 0\n"
                "cpu1 40 0 20 420 20 0 0 0\n"
            )
            pathlib.Path(proc_dir, "meminfo").write_text(
                "MemTotal:        8000000 kB\n"
                "MemAvailable:    6000000 kB\n"
                "SwapTotal:       2000000 kB\n"
                "SwapFree:        1500000 kB\n"
            )
            self.assertEqual(server.cpu_times(), {"cpu0": (90, 500), "cpu1": (60, 500)})
            mi = server.meminfo()
            self.assertEqual(mi["MemTotal"], 8000000 * 1024)
            self.assertEqual(mi["MemAvailable"], 6000000 * 1024)

    def test_smart_probe_nvme_and_ata(self):
        nvme_json = json.dumps({
            "model_name": "Samsung SSD 980",
            "smart_status": {"passed": True},
            "temperature": {"current": 41},
            "power_on_time": {"hours": 1200},
            "nvme_smart_health_information_log": {"percentage_used": 85, "media_errors": 0},
        })
        ata_json = json.dumps({
            "model_name": "WD Red",
            "smart_status": {"passed": True},
            "temperature": {"current": 34},
            "power_on_time": {"hours": 9000},
            "ata_smart_attributes": {
                "table": [{"name": "Reallocated_Sector_Ct", "raw": {"value": 3}}]
            },
        })
        with patch("subprocess.run", return_value=MagicMock(stdout=nvme_json)):
            res = server._smart_probe("/dev/nvme0n1")
            self.assertEqual(res["health"], "PASSED")
            self.assertTrue(res["warn"])
            self.assertEqual(res["detail"], "85% life used")
        with patch("subprocess.run", return_value=MagicMock(stdout=ata_json)):
            res = server._smart_probe("/dev/sda")
            self.assertTrue(res["warn"])
            self.assertEqual(res["detail"], "3 reallocated sectors")


class SanitizerAndAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_patch = patch.object(server, "DATA", self.tmp.name)
        self.data_patch.start()
        server.seed_data()

    def tearDown(self):
        self.data_patch.stop()
        self.tmp.cleanup()

    def test_sanitize_config_rejects_nan_infinity_and_bools(self):
        for field in ("temp_throttle_c", "disk_warn_pct", "tick_seconds", "disk_min_gb"):
            for bad in (float("nan"), float("inf"), float("-inf"), True):
                cfg, err = server.sanitize_config({field: bad})
                self.assertIsNone(cfg, f"{field}={bad!r} should fail")
                self.assertIsNotNone(err)

    def test_sanitize_config_rejects_warn_greater_than_crit(self):
        cfg, err = server.sanitize_config({"alerts": {"temp": {"warn": 90, "crit": 80}}})
        self.assertIsNone(cfg)
        self.assertIn("warn must not exceed crit", err)
        # Also catches partial update where warn exceeds default crit (85)
        cfg2, err2 = server.sanitize_config({"alerts": {"temp": {"warn": 90}}})
        self.assertIsNone(cfg2)
        self.assertIn("warn must not exceed crit", err2)
        # Disabling crit with None is still allowed
        cfg3, err3 = server.sanitize_config({"alerts": {"temp": {"warn": 90, "crit": None}}})
        self.assertIsNone(err3)
        self.assertIsNone(cfg3["alerts"]["temp"]["crit"])

    def test_sanitize_config_validates_webhook_url_against_ssrf(self):
        for bad_url in (
            "file:///etc/passwd",
            "http://discord.com/api/webhooks/123/abc",
            "https://127.0.0.1/hook",
            "https://localhost:8080/hook",
            "https://169.254.169.254/latest/meta-data",
        ):
            cfg, err = server.sanitize_config({"alerts": {"webhook": {"discord_url": bad_url}}})
            self.assertIsNone(cfg, f"{bad_url} should be rejected")
            self.assertIn("discord_url", err)

        for ok_url in ("", "https://discord.com/api/webhooks/123456/token"):
            cfg, err = server.sanitize_config({"alerts": {"webhook": {"discord_url": ok_url}}})
            self.assertIsNone(err)
            self.assertEqual(cfg["alerts"]["webhook"]["discord_url"], ok_url)

    def test_sanitize_links_and_categories(self):
        links, err = server.sanitize_links([
            {"name": " Safe ", "url": "https://example.com", "desc": "ok", "icon": ""},
            {"name": "XSS", "url": "javascript:alert(1)"},
            {"name": "   "},  # blank row dropped
        ])
        self.assertIsNone(err)
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0]["icon"], "🔗")
        self.assertEqual(links[1]["url"], "#")

        cats, err = server.sanitize_categories({
            "categories": ["Media", "Media", "  Tools "],
            "rules": [{"name": "Media", "path": "/srv/media"}],
            "overrides": {"jellyfin": "Media"},
        })
        self.assertIsNone(err)
        self.assertEqual(cats["categories"], ["Media", "Tools"])
        self.assertEqual(server.categorize("/srv/media/jellyfin", "other", cats["rules"], {}), "Media")
        self.assertIsNone(server.categorize("/srv/media2", "other", cats["rules"], {}))
        self.assertEqual(server.categorize("", "jellyfin", cats["rules"], cats["overrides"]), "Media")

    def test_telegram_html_escaping_and_alert_transitions(self):
        ev = {
            "metric": "cpu",
            "kind": "breach",
            "severity": "crit",
            "value": 96.4,
            "crit": 95,
            "host": "R&D <Pi>",
        }
        tg = server.format_alert_telegram(ev)
        self.assertIn("R&amp;D &lt;Pi&gt;", tg)
        self.assertNotIn("<Pi>", tg)

        ctr_tg = server.format_container_telegram({"kind": "ctr_stop", "name": "a<b>&c"}, "lab<1>")
        self.assertIn("lab&lt;1&gt;", ctr_tg)
        self.assertIn("a&lt;b&gt;&amp;c", ctr_tg)

        state = {}
        self.assertIsNone(server.step_alert("temp", "warn", "crit", state))
        self.assertEqual(server.step_alert("temp", "crit", "crit", state)["kind"], "breach")
        self.assertIsNone(server.step_alert("temp", "warn", "crit", state))
        self.assertEqual(server.step_alert("temp", "none", "crit", state)["kind"], "recovery")

    def test_container_events(self):
        state = {"plex": True, "sonarr": False}
        self.assertEqual(server.container_events(None, state), [])
        evs = server.container_events(
            [{"name": "sonarr", "state": "running"}, {"name": "radarr", "state": "running"}],
            state,
        )
        self.assertEqual(
            evs,
            [
                {"kind": "ctr_start", "name": "sonarr"},
                {"kind": "ctr_start", "name": "radarr"},
                {"kind": "ctr_stop", "name": "plex"},
            ],
        )


class AuthAndHttpServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_patch = patch.object(server, "DATA", self.tmp.name)
        self.data_patch.start()
        server._login_attempts.clear()
        server.seed_data()

        self.fake_sampler = MagicMock()
        self.fake_sampler.get.return_value = {
            "t": time.time(),
            "host": "pi5",
            "uptime": 3600.0,
            "load": [0.1, 0.2, 0.3],
            "cpu": {"cores": [10.0, 20.0], "avg": 15.0, "freq_mhz": 2400},
            "fan": {"rpm": 3200, "power_pct": 40},
            "temp_c": 52.0,
            "mem": {"total": 8 << 30, "used": 2 << 30, "swap_total": 0, "swap_used": 0},
            "disks": [],
            "net": {},
            "docker": [],
            "smart": None,
        }
        self.sampler_patch = patch.object(server, "SAMPLER", self.fake_sampler)
        self.sampler_patch.start()

        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.sampler_patch.stop()
        self.data_patch.stop()
        self.tmp.cleanup()

    def _req(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=hdrs, method=method)
        return self.opener.open(req, timeout=3)

    def test_end_to_end_auth_csrf_config_sse_and_test_alert(self):
        # Public endpoints
        with self._req("GET", "/api/health") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(json.loads(r.read()), {"ok": True})

        with self._req("GET", "/api/auth/status") as r:
            self.assertEqual(json.loads(r.read()), {"configured": False, "authed": False})

        # Unauthenticated data access rejected
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("GET", "/api/stats")
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        # Cross-port Origin POST blocked with 403
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req(
                "POST",
                "/api/setup",
                {"user": "admin", "password": "strongpassword"},
                headers={"Origin": "http://127.0.0.1:9999"},
            )
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        # Setup admin with matching Origin succeeds
        with self._req(
            "POST",
            "/api/setup",
            {"user": "admin", "password": "strongpassword"},
            headers={"Origin": f"http://127.0.0.1:{self.port}"},
        ) as r:
            self.assertEqual(r.status, 200)
            cookie = r.headers.get("Set-Cookie").split(";")[0]

        # Non-standard NaN JSON rejected with 400
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("POST", "/api/config", b'{"disk_min_gb": NaN}', headers={"Cookie": cookie})
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

        # Test alert endpoint validates and invokes urllib.request.urlopen
        with patch("urllib.request.urlopen") as mock_urlopen:
            with self._req(
                "POST",
                "/api/alerts/test",
                {"discord_url": "https://discord.com/api/webhooks/1/abc"},
                headers={"Cookie": cookie},
            ) as r:
                self.assertEqual(r.status, 200)
            self.assertEqual(mock_urlopen.call_count, 1)

        # SSE emits snapshot and enforces MAX_SSE
        with self._req("GET", "/events", headers={"Cookie": cookie}) as r:
            line = r.readline().decode()
            self.assertTrue(line.startswith("data: "))
            self.assertEqual(json.loads(line[6:])["host"], "pi5")

        with patch.object(server, "_sse_count", server.MAX_SSE):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._req("GET", "/events", headers={"Cookie": cookie})
            self.assertEqual(ctx.exception.code, 503)
            ctx.exception.close()

        # Password rotation invalidates old cookie and issues a working new cookie
        with self._req(
            "POST",
            "/api/auth/change-password",
            {"current_password": "strongpassword", "new_password": "evenstrongerpassword"},
            headers={"Cookie": cookie},
        ) as r:
            new_cookie = r.headers.get("Set-Cookie").split(";")[0]

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("GET", "/api/stats", headers={"Cookie": cookie})
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        with self._req("GET", "/api/stats", headers={"Cookie": new_cookie}) as r:
            self.assertEqual(r.status, 200)

    def test_rate_limiter_lockout_and_stale_eviction(self):
        ip = "198.51.100.7"
        for _ in range(server.RATE_MAX):
            server._rate_fail(ip)
        allowed, retry = server._rate_check(ip)
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry, 1)
        # Sub-second remaining lockout still reports >= 1s
        server._login_attempts[ip] = (server.RATE_MAX, time.time() + 0.2, time.time())
        allowed, retry = server._rate_check(ip)
        self.assertFalse(allowed)
        self.assertEqual(retry, 1)
        # Stale pre-lockout attempts evict after RATE_LOCK
        server._login_attempts["198.51.100.8"] = (2, 0, time.time() - server.RATE_LOCK - 5)
        self.assertEqual(server._rate_check("198.51.100.8"), (True, 0))
        self.assertNotIn("198.51.100.8", server._login_attempts)


class FrontendStaticContractTests(unittest.TestCase):
    def test_dom_ids_and_ui_contracts(self):
        html_path = pathlib.Path(server.BASE, "static", "index.html")
        text = html_path.read_text(encoding="utf-8")
        dom_ids = set(re.findall(r'id="([^"]+)"', text))
        js_refs = set(re.findall(r'\$\("([^"]+)"\)', text))
        self.assertEqual(js_refs - dom_ids, set())
        self.assertIn("prefers-reduced-motion: reduce", text)
        self.assertIn("function renderFan(fan) {", text)
        self.assertIn('api("POST", "/api/alerts/test"', text)


if __name__ == "__main__":
    unittest.main()
