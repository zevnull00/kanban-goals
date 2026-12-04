from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("php"), "PHP CLI is not installed")
class PhpStorageIntegrationTests(unittest.TestCase):
    """Run the real API against a throwaway directory and synthetic records only."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kanban-agent-sandbox-")
        self.root = Path(self.temp.name)
        self.app = self.root / "site"
        (self.app / "kanban-private").mkdir(parents=True)
        repo_root = Path(__file__).resolve().parents[1]
        shutil.copy2(repo_root / "api.php", self.app / "api.php")

        password = "sandbox-only-password"
        password_hash = subprocess.check_output(
            ["php", "-r", f"echo password_hash('{password}', PASSWORD_DEFAULT);"],
            text=True,
        ).strip()
        (self.app / "kanban-private" / "config.php").write_text(
            "<?php define('KANBAN_PASSWORD_HASH', '" + password_hash + "');",
            encoding="utf-8",
        )

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}/api.php"
        self.server = subprocess.Popen(
            ["php", "-S", f"127.0.0.1:{self.port}", "-t", str(self.app)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.session_cookie = None
        self._wait_for_server()

        session = self.post({"action": "session"})
        self.assertFalse(session["authenticated"])
        login = self.post({"action": "login", "password": password}, capture_cookie=True)
        self.assertTrue(login["authenticated"])
        self.assertIsNotNone(self.session_cookie)

    def tearDown(self):
        if getattr(self, "server", None) is not None:
            self.server.terminate()
            try:
                self.server.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait(timeout=3)
        self.temp.cleanup()

    def _wait_for_server(self):
        for _ in range(60):
            if self.server.poll() is not None:
                self.fail("PHP sandbox server exited unexpectedly")
            try:
                self.post({"action": "session"})
                return
            except Exception:
                time.sleep(0.1)
        self.fail("PHP sandbox server did not start")

    def post(self, payload, capture_cookie=False):
        headers = {
            "Content-Type": "application/json",
            "X-Forwarded-Proto": "https",
        }
        if self.session_cookie:
            headers["Cookie"] = self.session_cookie
        req = urllib.request.Request(
            self.base_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            if capture_cookie:
                cookie = response.headers.get("Set-Cookie", "")
                match = re.search(r"(kanban_session=[^;]+)", cookie)
                if match:
                    self.session_cookie = match.group(1)
            return json.loads(response.read().decode("utf-8"))

    def test_old_client_omitting_new_collection_cannot_erase_server_data(self):
        original_list = [
            {"id": "shop-1", "text": "Milk", "done": False, "createdAt": "2026-01-01T00:00:00Z"},
            {"id": "shop-2", "text": "Bread", "done": True, "createdAt": "2026-01-01T00:00:00Z"},
        ]
        baseline = {
            "schemaVersion": 4,
            "cards": [{"id": "card-1", "title": "Synthetic goal"}],
            "weekly": [],
            "directionTasks": [],
            "projects": [],
            "deadlines": [],
            "customNotes": [],
            "shoppingList": original_list,
            "futureField": {"preserve": "unknown"},
        }
        self.post({"action": "initialize", "data": baseline})

        # This payload simulates a browser tab opened before shoppingList existed.
        stale_client_payload = {
            "schemaVersion": 4,
            "cards": baseline["cards"],
            "weekly": [],
            "directionTasks": [],
            "projects": [],
            "deadlines": [],
            "customNotes": [],
        }
        self.post({"action": "save", "data": stale_client_payload})
        loaded = self.post({"action": "load"})["data"]

        self.assertEqual(loaded["shoppingList"], original_list)
        self.assertEqual(loaded["futureField"], {"preserve": "unknown"})
        self.assertEqual(loaded["cards"], baseline["cards"])

    def test_explicit_empty_list_is_still_an_intentional_clear(self):
        baseline = {
            "schemaVersion": 4,
            "cards": [],
            "weekly": [],
            "directionTasks": [],
            "projects": [],
            "deadlines": [],
            "customNotes": [],
            "shoppingList": [{"id": "shop-1", "text": "Milk", "done": False}],
        }
        self.post({"action": "initialize", "data": baseline})
        explicit_clear = {
            "schemaVersion": 4,
            "cards": [],
            "weekly": [],
            "directionTasks": [],
            "projects": [],
            "deadlines": [],
            "customNotes": [],
            "shoppingList": [],
        }
        self.post({"action": "save", "data": explicit_clear})
        loaded = self.post({"action": "load"})["data"]
        self.assertEqual(loaded["shoppingList"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
