import http.client
import json
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402

TOKEN = "token-de-teste"


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.scan_calls = 0
        self.release = threading.Event()
        self.release.set()  # por padrão o scan falso termina na hora

        def fake_scan():
            self.scan_calls += 1
            self.release.wait(timeout=5)
            return 0

        self.runner = server.ScanRunner(scan_fn=fake_scan)
        handler = server.make_handler(self.runner, token_getter=lambda: TOKEN)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()

    def request(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = json.loads(resp.read().decode() or "{}")
        conn.close()
        return resp.status, body

    def wait_idle(self):
        for _ in range(100):
            _, status = self.request("GET", "/status")
            if status["state"] == "idle" and status["last_result"] is not None:
                return status
            time.sleep(0.05)
        self.fail("scan não terminou")

    def test_health_ok_without_sensitive_data(self):
        code, body = self.request("GET", "/health")
        self.assertEqual(code, 200)
        self.assertEqual(body, {"status": "ok"})

    def test_run_without_or_wrong_token_is_401(self):
        self.assertEqual(self.request("POST", "/run")[0], 401)
        code, _ = self.request("POST", "/run", {"X-Run-Token": "errado"})
        self.assertEqual(code, 401)
        self.assertEqual(self.scan_calls, 0)

    def test_run_with_token_starts_and_status_is_redacted(self):
        code, body = self.request("POST", "/run", {"X-Run-Token": TOKEN})
        self.assertEqual(code, 202)
        self.assertEqual(body["status"], "started")
        status = self.wait_idle()
        self.assertEqual(self.scan_calls, 1)
        self.assertTrue(status["last_result"]["ok"])
        self.assertEqual(status["last_result"]["outcome"], "ok")
        self.assertIsNotNone(status["last_started_at"])
        self.assertIsNotNone(status["last_finished_at"])
        self.assertNotIn(TOKEN, json.dumps(status))

    def test_second_run_while_running_is_409(self):
        self.release.clear()  # segura o scan falso rodando
        code, _ = self.request("POST", "/run", {"X-Run-Token": TOKEN})
        self.assertEqual(code, 202)
        for _ in range(100):
            if self.runner.status()["state"] == "running":
                break
            time.sleep(0.02)
        code, body = self.request("POST", "/run", {"X-Run-Token": TOKEN})
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "already_running")
        self.release.set()
        self.wait_idle()
        self.assertEqual(self.scan_calls, 1)

    def test_unknown_path_404(self):
        self.assertEqual(self.request("GET", "/nada")[0], 404)
        self.assertEqual(self.request("POST", "/nada", {"X-Run-Token": TOKEN})[0], 404)


if __name__ == "__main__":
    unittest.main()


class BackoffServerTests(unittest.TestCase):
    """429/418 da Binance: /run recusado até o backoff acabar."""

    def setUp(self):
        self.now = [1_767_000_000.0]
        self.scan_calls = 0

        def banned_scan():
            self.scan_calls += 1
            raise server.bot.BinanceError(
                "limite", code=-1003, status=418,
                retry_after_seconds=900,
                banned_until="2025-12-25T23:50:00+00:00")

        self.runner = server.ScanRunner(scan_fn=banned_scan,
                                        clock=lambda: self.now[0])
        handler = server.make_handler(self.runner, token_getter=lambda: TOKEN)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def request(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = json.loads(resp.read().decode() or "{}")
        conn.close()
        return resp.status, body

    def wait_backoff(self):
        for _ in range(100):
            _, status = self.request("GET", "/status")
            if status["state"] == "backoff":
                return status
            time.sleep(0.05)
        self.fail("backoff não entrou")

    def test_418_sets_backoff_and_blocks_new_scans(self):
        code, _ = self.request("POST", "/run", {"X-Run-Token": TOKEN})
        self.assertEqual(code, 202)
        status = self.wait_backoff()
        self.assertEqual(status["last_result"]["outcome"], "binance_http_418")
        self.assertEqual(status["last_result"]["retry_after_seconds"], 900)
        self.assertEqual(status["last_result"]["banned_until"],
                         "2025-12-25T23:50:00+00:00")
        self.assertEqual(status["retry_after_seconds"], 900)
        self.assertIsNotNone(status["backoff_until"])
        self.assertNotIn(TOKEN, json.dumps(status))

        # Novo /run durante o backoff: recusado sem chamar o scan.
        code, body = self.request("POST", "/run", {"X-Run-Token": TOKEN})
        self.assertEqual(code, 429)
        self.assertEqual(body["error"], "binance_backoff")
        self.assertEqual(body["retry_after_seconds"], 900)
        self.assertEqual(self.scan_calls, 1)

        # Depois do prazo, volta a aceitar.
        self.now[0] += 901
        _, status = self.request("GET", "/status")
        self.assertEqual(status["state"], "idle")
        self.assertIsNone(status["retry_after_seconds"])
        code, _ = self.request("POST", "/run", {"X-Run-Token": TOKEN})
        self.assertEqual(code, 202)
        self.wait_backoff()
        self.assertEqual(self.scan_calls, 2)
