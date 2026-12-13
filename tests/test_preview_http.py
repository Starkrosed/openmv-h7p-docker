#!/usr/bin/env python3
"""验证 omv_preview 的 HTTP/MJPEG 实时图传接口与帧状态同步逻辑（无需真实硬件）。"""

from http.server import ThreadingHTTPServer
import io
import json
import os
import sys
import threading
import time
import unittest
import urllib.request

from PIL import Image

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

import omv_preview  # noqa: E402
import omv_run  # noqa: E402


def _make_jpeg_bytes(color=(30, 180, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color=color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class PreviewServerTests(unittest.TestCase):
    def setUp(self):
        self.state = omv_preview.PreviewState(script_name="watch_alert.py")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), omv_preview.make_handler(self.state))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.state.stop_event.set()
        with self.state.cond:
            self.state.cond.notify_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def test_html_status_snapshot_and_mjpeg_stream(self):
        # 1. 首页 HTML
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode("utf-8")
            self.assertIn("/stream.mjpg", html)
            self.assertIn("/status.json", html)

        # 2. 注入两帧并验证 /status.json 与 /snapshot.jpg
        self.state.set_connection(True, protocol="Protocol V1", firmware="v4.4.3")
        self.state.append_stdout("watch_alert.py ready (320x240)\n")
        jpg1 = _make_jpeg_bytes((200, 30, 30))
        jpg2 = _make_jpeg_bytes((30, 200, 30))
        self.state.update_frame(jpg1, 64, 48)
        time.sleep(0.02)
        self.state.update_frame(jpg2, 64, 48)

        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/status.json", timeout=3) as resp:
            status = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(status["connected"])
            self.assertEqual(status["protocol"], "Protocol V1")
            self.assertEqual(status["frame_seq"], 2)
            self.assertEqual((status["width"], status["height"]), (64, 48))
            self.assertGreater(status["fps"], 0.0)
            self.assertIn("watch_alert.py ready (320x240)", status["logs"])

        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/snapshot.jpg", timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            data = resp.read()
            self.assertEqual(data[:2], b"\xff\xd8")
            self.assertEqual(data, jpg2)

        # 3. 消费 MJPEG 流并验证收到新推送的帧
        def push_next():
            time.sleep(0.05)
            self.state.update_frame(_make_jpeg_bytes((30, 30, 200)), 64, 48)

        pusher = threading.Thread(target=push_next, daemon=True)
        pusher.start()

        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/stream.mjpg", timeout=3) as resp:
            self.assertIn("multipart/x-mixed-replace", resp.headers.get("Content-Type", ""))
            collected = b""
            for _ in range(10):
                chunk = resp.read1(4096)
                collected += chunk
                if collected.count(b"--frame") >= 2:
                    break
            self.assertGreaterEqual(collected.count(b"--frame"), 2)
            self.assertIn(b"Content-Type: image/jpeg", collected)
        pusher.join(timeout=1.0)

    def test_v1_jpeg_passthrough_helper(self):
        # 当板端已回传 JPEG (bpp > 2) 时应零解码直接返回原字节
        import struct

        jpg = _make_jpeg_bytes((12, 34, 56))
        hdr = struct.pack("<III", 64, 48, len(jpg))

        class FakeSerial:
            timeout = 1.0
            def __init__(self):
                self._buf = hdr + jpg
                self._pos = 0
            def write(self, _data):
                pass
            def flush(self):
                pass
            def read(self, n):
                out = self._buf[self._pos : self._pos + n]
                self._pos += len(out)
                return out

        res = omv_run._v1_fb_dump_jpeg(FakeSerial())
        self.assertEqual(res, (64, 48, jpg))


if __name__ == "__main__":
    unittest.main()
