"""Portable launcher unit tests and local HTTP checks against the native engine."""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sys
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "trapdoor"))
import desktop
from serve import SEARCH_SLOTS, board_session, stop_on_disconnect


class DesktopTests(unittest.TestCase):
    def test_location_is_relative_to_launcher(self):
        base = Path("Chess Club – Löwe")
        self.assertEqual(desktop.packaged_engine(base / "Trapdoor Chess.exe", True),
                         base / "_internal/B95.exe")
        self.assertEqual(desktop.packaged_engine(base / "Trapdoor Chess.exe", True, True),
                         base / "_internal/B95-avx2.exe")
        self.assertEqual(desktop.packaged_engine(base / "Contents/MacOS/Trapdoor Chess", False),
                         base / "Contents/Helpers/B95")

    def test_preoccupied_port(self):
        with desktop.listen(0) as first, desktop.listen(first.server_port) as second:
            self.assertNotEqual(first.server_port, second.server_port)
            self.assertEqual(second.server_address[0], "127.0.0.1")

    def test_unexpected_bind_error(self):
        with patch.object(desktop, "LocalServer", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                desktop.listen(0)

    def test_disconnect_stops_silent_search(self):
        engine, stopped = Mock(), Event()
        engine.send.side_effect = lambda command: stopped.set()
        client, server = socket.socketpair()
        with client, server, stop_on_disconnect(server, engine):
            self.assertFalse(stopped.wait(0.3))
            client.close()
            self.assertTrue(stopped.wait(3))
        engine.send.assert_called_once_with("quit")

    def test_infinite_search(self):
        server = desktop.listen(0)
        with board_session(server, os.getenv("ENGINE", desktop.BINARY)):
            thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                # Reserve one slot, then confirm the other is freed by closing
                # the stream without waiting for another depth update.
                with SEARCH_SLOTS:
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                    try:
                        connection.request("POST", "/analyse", json.dumps(dict(
                            seconds="infinite", mode="study", lines=3)), {"Content-Type": "application/json"})
                        with connection.getresponse() as stream:
                            first, second = (json.loads(stream.readline()) for _ in range(2))
                            self.assertEqual(len(first["lines"]), 3)
                            self.assertGreater(second["nodes"], first["nodes"])
                            self.assertIsNone(second["best"])
                            self.assertFalse(SEARCH_SLOTS.acquire(blocking=False))
                    finally:
                        connection.close()
                    self.assertTrue(SEARCH_SLOTS.acquire(timeout=5))
                    SEARCH_SLOTS.release()
            finally:
                server.shutdown()
                thread.join()

    def test_session(self):
        server = desktop.listen(0)
        with board_session(server, os.getenv("ENGINE", desktop.BINARY), identity={"edition": "B95"}) as url:
            self.assertEqual(url, f"http://127.0.0.1:{server.server_port}/")
            thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()

            def request(data, origin=url.rstrip("/"), path="/position"):
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                try:
                    connection.request("POST", path, json.dumps(data),
                                       {"Origin": origin, "Content-Type": "application/json"})
                    response = connection.getresponse()
                    body = response.read()
                    return response.status, [json.loads(line) for line in body.splitlines()] if response.status == 200 else []
                finally:
                    connection.close()

            try:
                self.assertEqual(request({}, origin="https://example.org")[0], 403)
                self.assertEqual(request({}, path="/session")[0], 403)
                self.assertIn("error", request({"moves": ["e2e5"]})[1][0])
                state = request({"moves": ["d4"]})[1][0]
                self.assertEqual(state["champion"]["edition"], "B95")
                self.assertEqual(state["moves"], ["d2d4"])
                self.assertEqual(state["left"], 23)
                for mode in (None, "w", "b", "watch"):
                    data = dict(seconds="infinite", lines=1, mode=mode)
                    self.assertIn("error", request(data, path="/analyse")[1][0])
                result = request({"moves": ["d4"], "seconds": 1, "lines": 3}, path="/analyse")[1][-1]
                self.assertIn(result["best"], state["legal"])
                self.assertEqual(len(result["lines"]), 3)
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main(verbosity=2)
