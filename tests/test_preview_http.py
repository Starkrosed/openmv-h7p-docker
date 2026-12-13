#!/usr/bin/env python3
"""验证 omv_preview 的 HTTP/MJPEG 实时图传接口与帧状态同步逻辑（无需真实硬件）。"""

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
        self.server = omv_preview.PreviewHTTPServer(
            ("127.0.0.1", 0), omv_preview.make_handler(self.state)
        )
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
            self.assertIn("visibilitychange", html)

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

    def test_mjpeg_frame_terminated_without_waiting_for_next_frame(self):
        # 浏览器要等到“下一个分隔符”才会渲染当前帧：服务端必须在发完每帧后立即补发分隔符，
        # 否则画面会固定多滞后一整帧。这里只推送一帧，验证客户端不等第二帧就能拿到完整帧。
        jpg = _make_jpeg_bytes((10, 20, 30))
        self.state.update_frame(jpg, 64, 48)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/stream.mjpg", timeout=3) as resp:
            collected = b""
            deadline = time.time() + 2.0
            while collected.count(b"--frame\r\n") < 2 and time.time() < deadline:
                collected += resp.read1(65536)
        self.assertTrue(collected.startswith(b"--frame\r\n"))
        self.assertEqual(collected.count(b"--frame\r\n"), 2)
        part = collected.split(b"--frame\r\n")[1]
        headers, body = part.split(b"\r\n\r\n", 1)
        self.assertIn(b"Content-Length: %d" % len(jpg), headers)
        self.assertEqual(body, jpg + b"\r\n")

    def test_v2_jpeg_passthrough_and_raw_encode(self):
        import struct

        jpg = _make_jpeg_bytes((90, 80, 70))
        hdr = struct.pack("<IIIII", 64, 48, omv_preview.PIXFORMAT_JPEG, len(jpg), 20)
        self.assertEqual(omv_preview._v2_frame_to_jpeg(hdr + jpg, 85), (64, 48, jpg))

        gray = bytes(range(64)) * 48  # 64x48 GRAYSCALE
        hdr = struct.pack("<IIIII", 64, 48, 0x08020001, 1, 20)
        w, h, out = omv_preview._v2_frame_to_jpeg(hdr + gray, 85)
        self.assertEqual((w, h), (64, 48))
        self.assertEqual(Image.open(io.BytesIO(out)).size, (64, 48))

    def test_v2_event_driven_grab(self):
        import struct

        frames = [_make_jpeg_bytes((200, 0, 0)), _make_jpeg_bytes((0, 200, 0))]
        state = self.state

        class FakeCamera:
            """模拟板端：只有推送过帧事件后锁才会成功，并统计无效的锁请求次数。"""

            def __init__(self):
                self.frame_event = False
                self.pending = None
                self.polls = 0
                self.poll_events()  # 启动时板端已推送第一帧事件
                self.polls = 0
                self.locks = 0
                self.failed_locks = 0
                self.stdout_reads = 0

            def poll_events(self):
                self.polls += 1
                if self.pending is None and frames:
                    data = frames.pop(0)
                    self.pending = struct.pack("<IIIII", 64, 48, omv_preview.PIXFORMAT_JPEG, len(data), 20) + data
                    self.frame_event = True
                elif self.pending is None and not frames and state.frame_seq >= 2:
                    state.stop_event.set()

            def _channel_lock(self, _sid):
                self.locks += 1
                if self.pending is None:
                    self.failed_locks += 1
                    return False
                return True

            def _channel_size(self, _sid):
                return len(self.pending)

            def _channel_read(self, _sid, offset, length):
                return self.pending[offset:offset + length]

            def _channel_unlock(self, _sid):
                self.pending = None

            def read_stdout(self):
                self.stdout_reads += 1
                return "hello from board\n" if self.stdout_reads == 1 else None

        class Args:
            quality = 85

        cam = FakeCamera()
        worker = threading.Thread(target=omv_preview._stream_v2_fast, args=(cam, 1, Args, state), daemon=True)
        worker.start()
        worker.join(timeout=3.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(state.frame_seq, 2)
        self.assertIn("hello from board", state.snapshot_status()["logs"])
        # 完全由事件驱动：不应出现“没有新帧却发锁请求”的无效往返
        self.assertEqual(cam.failed_locks, 0)
        self.assertEqual(cam.locks, 2)
        self.assertEqual(state.latest_jpeg[:2], b"\xff\xd8")

    def test_prepare_script_source_injects_only_supported_scripts(self):
        plain = "import time\nprint('hi')\n"
        self.assertEqual(omv_preview.prepare_script_source(plain, quality=60), plain)

        configurable = 'q = int(globals().get("OMV_STREAM_QUALITY", 75))\n'
        injected = omv_preview.prepare_script_source(configurable, quality=60, full_ai=False)
        self.assertTrue(injected.startswith("OMV_STREAM_QUALITY = 60\nOMV_PREVIEW_FAST = True\n"))
        injected_full = omv_preview.prepare_script_source(configurable, quality=120, full_ai=True)
        self.assertIn("OMV_STREAM_QUALITY = 95\n", injected_full)
        self.assertIn("OMV_PREVIEW_FAST = False\n", injected_full)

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
