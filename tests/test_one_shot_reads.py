"""Offline checks of the sessions that read their box with `inbox` now and then, without a listener."""
import http.server
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import mmbox


def closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


ME = SimpleNamespace(id="box", sign=SimpleNamespace(sign=lambda m: b"x"))


class DownService(unittest.TestCase):
    def setUp(self):
        self.naps = []
        for p in (patch.object(mmbox.time, "sleep", side_effect=self.naps.append), patch.object(mmbox, "_PROXIED", False)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(mmbox.QUICK_READS.__setitem__, 0, False)
        self.asked = []
        real = mmbox.http_request
        p = patch.object(mmbox, "http_request", side_effect=lambda *a, **k: (self.asked.append(a[0]), real(*a, **k))[1])
        p.start()
        self.addCleanup(p.stop)

    def test_inbox_asks_a_refusing_service_twice_for_all_its_boxes(self):
        mmbox.QUICK_READS[0] = True
        gw = mmbox.Gateway(f"http://127.0.0.1:{closed_port()}")
        seen = [gw.list(ME, soft=True), gw.list(ME, soft=True), gw.chan_read(ME), gw.health()]
        self.assertTrue(all(r["_error"] == 0 and "refused" in r["error"].lower() for r in seen), seen)
        self.assertEqual((len(self.asked), self.naps), (2, [1]))

    def test_a_listener_keeps_its_three_tries_each_time(self):
        gw = mmbox.Gateway(f"http://127.0.0.1:{closed_port()}")
        gw.list(ME, soft=True)
        gw.list(ME, soft=True)
        self.assertEqual((len(self.asked), self.naps), (6, [1, 3, 1, 3]))

    def test_what_consumes_or_sends_keeps_its_tries(self):
        mmbox.QUICK_READS[0] = True
        gw = mmbox.Gateway(f"http://127.0.0.1:{closed_port()}")
        gw.list(ME, soft=True)
        self.asked.clear()
        gw.done(ME, ["e"])
        gw.send(ME, "peer", {})
        self.assertEqual(len(self.asked), 6)

    def test_a_service_that_comes_back_is_asked_again(self):
        mmbox.QUICK_READS[0] = True
        port = closed_port()
        gw = mmbox.Gateway(f"http://127.0.0.1:{port}")
        gw.list(ME, soft=True)

        class Yes(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", "14")
                self.end_headers()
                self.wfile.write(b'{"entries":[]}')

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), Yes)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.assertIn("_error", gw.list(ME, soft=True))
        gw._down = (time.monotonic() - mmbox.QUICK_DOWN_S - 1, gw._down[1])
        self.assertEqual(gw.list(ME, soft=True), {"entries": []})


class ReadsItself(unittest.TestCase):
    def test_two_recent_reads_only(self):
        now, busy = time.time(), mmbox.RELAY_BUSY_S
        for reads, want in ((None, False), ([now], False), ([now - busy - 5, now], False), ([now - 120, now], True),
                            ([now - busy - 60, now - busy - 5], False)):
            self.assertEqual(mmbox.reads_itself({"inbox_reads": reads}), want, reads)

    def test_note_keeps_the_last_two(self):
        st = {}
        local = SimpleNamespace(update=lambda name, f: f(st))
        for _ in range(4):
            mmbox.note_read(local)
        self.assertEqual(len(st["inbox_reads"]), 2)
        self.assertTrue(mmbox.reads_itself(st))


if __name__ == "__main__":
    unittest.main()
