"""Shared test fixtures: a mock Basalt endpoint.

Lives in its own module because more than one test file needs it, and a test must not import
a fixture from ANOTHER test module. When it did, `tests/test_routing_guards.py` imported
`_start_mock_basalt` from `tests/test_orchestrate.py`, so the reviewer could not run the routing
guards without the whole cross-layer suite — and a slice that shipped one without the other could
not import at all. A fixture shared by several modules belongs in a helper.
"""
from __future__ import annotations

import http.server
import json
import socketserver
import threading


class _MockBasaltHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = json.dumps({"data": [{"id": "qwen4-35b-a3b-256k"}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: object) -> None:
        return


def start_mock_basalt() -> tuple[socketserver.TCPServer, threading.Thread, str]:
    """Serve a minimal Basalt `/v1/models` on a free port. Returns (server, thread, url)."""
    srv = socketserver.TCPServer(("127.0.0.1", 0), _MockBasaltHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t, f"http://127.0.0.1:{port}/v1/models"
