"""Use only disposable addresses, sockets and files."""

import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from endpoint import LOOPBACK, bind_panel, instance_id


class PanelAddressTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.address = Path(directory.name) / "profile" / "panel-address.txt"

    def test_restart_preserves_port_and_private_path(self):
        with socket.socket() as first:
            host, path, owner = bind_panel(first, self.address)
            self.assertTrue(owner)
            self.assertEqual(first.getsockname()[0], LOOPBACK)
            self.assertEqual(self.address.read_text().strip(), f"http://{host}{path}")
            if os.name == "posix":
                self.assertEqual(self.address.stat().st_mode & 0o777, 0o600)
        with socket.socket() as second:
            self.assertEqual(bind_panel(second, self.address), (host, path, True))

    def test_unknown_listener_never_receives_private_path(self):
        seen = []
        with socket.socket() as sock:
            host, path, _ = bind_panel(sock, self.address)
            port = sock.getsockname()[1]

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                seen.append(self.path)
                self.send_response(204)
                self.send_header("X-Portfolio-Instance", self.server.identity)
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer((LOOPBACK, port), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                server.identity = "other"
                with socket.socket() as candidate, self.assertRaisesRegex(SystemExit, "被占用"):
                    bind_panel(candidate, self.address)
                server.identity = instance_id(path)
                with socket.socket() as candidate:
                    self.assertEqual(bind_panel(candidate, self.address), (host, path, False))
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(seen, ["/", "/"])
        self.assertEqual(self.address.read_text().strip(), f"http://{host}{path}")

    def test_invalid_file_is_not_overwritten(self):
        self.address.parent.mkdir()
        self.address.write_text("http://example.invalid/")
        with socket.socket() as sock, self.assertRaisesRegex(SystemExit, "无效"):
            bind_panel(sock, self.address)
        self.assertEqual(self.address.read_text(), "http://example.invalid/")
