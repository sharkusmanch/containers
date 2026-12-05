"""Integration tests with real D-Bus, GNOME Keyring, and Claude Unlimited."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import ProxyHandler, Request, build_opener


class KeyringRuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cu-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.password = self.root / "keyring-password"
        self.password.write_bytes(b"first-disposable-unlock-value")
        self.http = build_opener(ProxyHandler({}))

    def start(self):
        process = subprocess.Popen(
            [sys.executable, __file__, "serve", str(self.data), str(self.root), str(self.password)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process):
        if process.poll() is None:
            process.terminate()
        try:
            output, _ = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)
            raise
        return output

    def wait_for_ready(self, process):
        # The ARM image test boots D-Bus, the keyring and Python under QEMU.
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail(f"Runtime exited before readiness: {self.stop(process).decode()}")
            try:
                with self.http.open("http://127.0.0.1:4317/health", timeout=2) as result:
                    if json.load(result)["status"] == "ok":
                        return
            except OSError:
                time.sleep(0.1)
        self.fail(f"Claude Unlimited did not become ready: {self.stop(process).decode()}")

    def secret_tool(self, *args):
        buses = list(self.root.glob("claude-unlimited-*/bus"))
        self.assertEqual(len(buses), 1)
        env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={buses[0]}"}
        return subprocess.run(
            ["secret-tool", *args], capture_output=True, env=env, timeout=5
        )

    def enrol_disposable_profile(self, base_url=None):
        with self.http.open("http://127.0.0.1:4317/", timeout=2) as response:
            html = response.read().decode()
        csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
        self.assertIsNotNone(csrf)

        request = Request(
            "http://127.0.0.1:4317/api/profiles",
            data=json.dumps({
                "name": "Disposable API-key profile",
                "kind": "api",
                "auth_mode": "api_key",
                "automatic": True,
                "credential": "fixture-api-key",
                **({"base_url": base_url} if base_url else {}),
            }).encode(),
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf[1]},
        )
        with self.http.open(request, timeout=3) as response:
            return json.load(response)["profile"]["id"]

    def test_first_boot_and_restart_preserve_the_api_profile_in_the_keyring(self):
        first = self.start()
        self.wait_for_ready(first)
        readiness = Path(__file__).with_name("readiness")
        probe = subprocess.run([readiness], capture_output=True, timeout=3)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(json.loads(probe.stdout)["status"], "ok")
        removed_probe = self.secret_tool(
            "lookup", "service", "org.claude-unlimited.container", "account", "startup-probe"
        )
        self.assertEqual(removed_probe.returncode, 1, removed_probe.stderr)
        self.assertEqual(removed_probe.stdout, b"")
        account = self.enrol_disposable_profile()
        output = self.stop(first)
        self.assertNotIn(b"fixture-api-key", output)
        self.assertNotIn(b"CSRF token for this run", output)
        config = self.data / ".claude-unlimited" / "config.json"
        self.assertNotIn(b"fixture-api-key", config.read_bytes())

        second = self.start()
        self.wait_for_ready(second)
        result = self.secret_tool("lookup", "service", "claude-unlimited.oauth", "account", account)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), b"fixture-api-key")

    def test_anthropic_beta_query_reaches_upstream(self):
        seen = []

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                seen.append(self.path)
                body = b'{"input_tokens":1}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(upstream.shutdown)
        self.wait_for_ready(self.start())
        self.enrol_disposable_profile(f"http://127.0.0.1:{upstream.server_port}")
        with self.http.open("http://127.0.0.1:4317/api/placeholder-token", timeout=2) as response:
            bearer = json.load(response)["token"]
        request = Request("http://127.0.0.1:4317/v1/messages/count_tokens?beta=true",
                          data=b'{"model":"claude-haiku-4-5","messages":[]}',
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"})
        with self.http.open(request, timeout=5) as response:
            self.assertEqual(json.load(response), {"input_tokens": 1})
        self.assertEqual(seen, ["/v1/messages/count_tokens?beta=true"])

    def test_missing_keyring_is_not_recreated_on_an_initialized_volume(self):
        first = self.start()
        self.wait_for_ready(first)
        self.enrol_disposable_profile()
        self.stop(first)
        keyring = self.data / ".local" / "share" / "keyrings" / "login.keyring"
        keyring.unlink()
        rejected = self.start()
        output, _ = rejected.communicate(timeout=15)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b"Persistent login keyring is missing", output)
        self.assertFalse(keyring.exists())

    def test_wrong_password_exits_without_replacing_the_existing_keyring(self):
        first = self.start()
        self.wait_for_ready(first)
        account = self.enrol_disposable_profile()
        self.stop(first)
        self.password.write_bytes(b"wrong-disposable-unlock-value")
        rejected = self.start()
        output, _ = rejected.communicate(timeout=15)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b"keyring", output.lower())
        self.assertNotIn(b"wrong-disposable-unlock-value", output)
        with self.assertRaises(OSError):
            self.http.open("http://127.0.0.1:4317/health", timeout=1)

        self.password.write_bytes(b"first-disposable-unlock-value")
        recovered = self.start()
        self.wait_for_ready(recovered)
        result = self.secret_tool("lookup", "service", "claude-unlimited.oauth", "account", account)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), b"fixture-api-key")


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "serve":
        from entrypoint import run

        sys.exit(run(*map(Path, sys.argv[2:])))
    unittest.main()
