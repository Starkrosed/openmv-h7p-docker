#!/usr/bin/env python3
"""OpenMV 实时图传预览服务：支持浏览器 MJPEG 视频流（默认）与可选 pygame 桌面弹窗。"""

import argparse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import select
import signal
import socket
import struct
import sys
import threading
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import omv_run

try:
    import serial
except ImportError:
    serial = None


INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>OpenMV 实时图传预览</title>
<style>
  :root { color-scheme: dark; }
  body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: #0f1117; color: #e6edf3; }
  .wrap { max-width: 960px; margin: 0 auto; padding: 16px; }
  .head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }
  .title { font-size: 18px; font-weight: 600; }
  .meta { font-size: 13px; color: #9aa4b2; display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
  .badge { background: #1f2937; border: 1px solid #30363d; padding: 3px 8px; border-radius: 6px; }
  .btn { background: #238636; color: #fff; text-decoration: none; padding: 5px 10px; border-radius: 6px; font-size: 13px; }
  .stage { background: #000; border: 1px solid #30363d; border-radius: 8px; overflow: hidden; display: flex; justify-content: center; align-items: center; min-height: 280px; }
  .stage img { width: 100%; max-width: 720px; height: auto; image-rendering: pixelated; display: block; }
  .logs { margin-top: 12px; background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 10px; font-family: ui-monospace, monospace; font-size: 12px; max-height: 200px; overflow-y: auto; white-space: pre-wrap; color: #c9d1d9; }
</style>
</head>
<body>
<div class="wrap">
  <div class="head">
    <div class="title">OpenMV 实时图传视角</div>
    <div class="meta">
      <span class="badge" id="status">连接中...</span>
      <span class="badge" id="fps">FPS: -</span>
      <span class="badge" id="res">分辨率: -</span>
      <a class="btn" href="/snapshot.jpg" download="openmv_snapshot.jpg">下载当前帧</a>
    </div>
  </div>
  <div class="stage">
    <img id="feed" src="/stream.mjpg" alt="OpenMV Live Feed" />
  </div>
  <div class="logs" id="logs">等待板端串口输出...</div>
</div>
<script>
const feed = document.getElementById('feed');
function reloadStream() {
  feed.src = '/stream.mjpg?t=' + Date.now();
}
// 标签页从后台切回前台时重连视频流，丢弃后台期间内核 TCP 缓冲区可能积压的旧帧
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) reloadStream();
});
feed.addEventListener('error', () => {
  setTimeout(() => { if (!document.hidden) reloadStream(); }, 1000);
});

async function pollStatus() {
  try {
    const r = await fetch('/status.json', { cache: 'no-store' });
    const d = await r.json();
    document.getElementById('status').textContent = d.connected
      ? `${d.protocol} (${d.firmware}) · ${d.script}`
      : '等待连接 / 已断开';
    document.getElementById('fps').textContent = `图传 ${d.fps.toFixed(1)} FPS · 取帧 ${Math.round(d.transfer_ms || 0)} ms (#${d.frame_seq})`;
    document.getElementById('res').textContent = d.width ? `${d.width}x${d.height}` : '-';
    if (d.logs && d.logs.length) {
      const box = document.getElementById('logs');
      box.textContent = d.logs.join('\\n');
      box.scrollTop = box.scrollHeight;
    }
  } catch (e) {}
}
setInterval(pollStatus, 800);
pollStatus();
</script>
</body>
</html>
"""


MJPEG_BOUNDARY = "frame"

# stream 通道像素格式（与 openmv.image 保持一致）
PIXFORMAT_JPEG = 0x06060000

# 串口日志读取间隔：日志对实时性不敏感，每次读取却要占用 1~2 次协议往返
STDOUT_POLL_INTERVAL = 0.3
# 没有新帧时的最大空闲等待（真实串口下由 select 提前唤醒）
IDLE_POLL_SLEEP = 0.005
# V2：未收到过帧事件时的轮询周期；已收到事件后仅做兜底轮询（防止漏事件卡住）
V2_FALLBACK_POLL_NO_EVENTS = 0.02
V2_FALLBACK_POLL_WITH_EVENTS = 1.0


def prepare_script_source(script_source: str, quality: int = 75, full_ai: bool = False) -> str:
    """对支持运行时参数注入的板端脚本，注入硬件 JPEG 质量与实时预览快速调度开关。"""
    if "OMV_STREAM_QUALITY" not in script_source and "OMV_PREVIEW_FAST" not in script_source:
        return script_source
    q = max(10, min(95, int(quality)))
    fast = "False" if full_ai else "True"
    header = f"OMV_STREAM_QUALITY = {q}\nOMV_PREVIEW_FAST = {fast}\n"
    return header + script_source


def _wait_serial_readable(camera, timeout: float):
    """等待串口底层 fd 可读以亚毫秒级响应板端帧事件；测试桩无真实 fd 时自动回退为 sleep。"""
    ser = getattr(camera, "_serial", None)
    if ser is not None and hasattr(ser, "fileno"):
        try:
            select.select([ser], [], [], timeout)
            return
        except (OSError, ValueError, io.UnsupportedOperation):
            pass
    time.sleep(timeout)


def mjpeg_part(jpeg_bytes: bytes) -> bytes:
    """组装一帧 multipart 数据：头 + JPEG + 结尾分隔符，一次 write 发出。"""
    header = (
        "Content-Type: image/jpeg\r\n"
        f"Content-Length: {len(jpeg_bytes)}\r\n\r\n"
    ).encode("ascii")
    return b"".join((header, jpeg_bytes, f"\r\n--{MJPEG_BOUNDARY}\r\n".encode("ascii")))


class PreviewState:
    """线程安全的实时帧缓冲、FPS 统计与串口日志状态。"""

    def __init__(self, script_name: str):
        self.cond = threading.Condition()
        self.stop_event = threading.Event()
        self.script_name = script_name
        self.connected = False
        self.protocol = ""
        self.firmware = ""
        self.width = 0
        self.height = 0
        self.latest_jpeg = None
        self.frame_seq = 0
        self.fps = 0.0
        self.transfer_ms = 0.0
        self._timestamps = deque(maxlen=15)
        self._logs = deque(maxlen=40)
        self._stdout_buf = ""

    def set_connection(self, connected: bool, protocol: str = "", firmware: str = ""):
        with self.cond:
            self.connected = connected
            if protocol:
                self.protocol = protocol
            if firmware:
                self.firmware = firmware
            self.cond.notify_all()

    def update_frame(self, jpeg_bytes: bytes, width: int, height: int, transfer_ms: float = 0.0):
        now = time.monotonic()
        with self.cond:
            self.latest_jpeg = jpeg_bytes
            self.width = width
            self.height = height
            self.frame_seq += 1
            if transfer_ms > 0:
                # 指数平滑，便于在页面上观察 USB 取帧耗时
                self.transfer_ms = transfer_ms if self.transfer_ms <= 0 else (
                    0.8 * self.transfer_ms + 0.2 * transfer_ms
                )
            self._timestamps.append(now)
            if len(self._timestamps) >= 2:
                span = self._timestamps[-1] - self._timestamps[0]
                if span > 0:
                    self.fps = (len(self._timestamps) - 1) / span
            self.cond.notify_all()

    def append_stdout(self, chunk: str):
        if not chunk:
            return
        with self.cond:
            self._stdout_buf += chunk.replace("\r\n", "\n")
            while "\n" in self._stdout_buf:
                line, self._stdout_buf = self._stdout_buf.split("\n", 1)
                line = line.strip()
                if line:
                    self._logs.append(line)
                    print(line, flush=True)

    def snapshot_status(self) -> dict:
        with self.cond:
            return {
                "connected": self.connected,
                "protocol": self.protocol,
                "firmware": self.firmware,
                "script": self.script_name,
                "width": self.width,
                "height": self.height,
                "frame_seq": self.frame_seq,
                "fps": round(self.fps, 2),
                "transfer_ms": round(self.transfer_ms, 1),
                "logs": list(self._logs),
            }


def make_handler(state: PreviewState):
    class PreviewHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 - 屏蔽常规 HTTP 访问刷屏
            return

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                body = INDEX_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/status.json":
                body = json.dumps(state.snapshot_status(), ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/snapshot.jpg":
                with state.cond:
                    data = state.latest_jpeg
                if not data:
                    self.send_error(503, "Frame not ready yet")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/stream.mjpg":
                # 关闭 Nagle：每帧一次性发送，避免小包被内核攒批 / 与延迟 ACK 叠加产生几十毫秒卡顿
                try:
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                self.send_response(200)
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={MJPEG_BOUNDARY}")
                self.end_headers()

                last_seq = 0
                try:
                    # 先发首个分隔符；之后每帧末尾紧跟下一个分隔符。
                    # 浏览器只有收到“下一个分隔符”才认为当前帧结束并开始渲染，
                    # 若等下一帧到来才发分隔符，画面会固定多滞后一整帧（低帧率时可达数百毫秒）。
                    self.wfile.write(f"--{MJPEG_BOUNDARY}\r\n".encode("ascii"))
                    self.wfile.flush()
                    while not state.stop_event.is_set():
                        with state.cond:
                            if state.frame_seq == last_seq:
                                state.cond.wait(timeout=0.5)
                            if state.stop_event.is_set():
                                break
                            if state.frame_seq == last_seq or not state.latest_jpeg:
                                continue
                            frame = state.latest_jpeg
                            last_seq = state.frame_seq

                        self.wfile.write(mjpeg_part(frame))
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                return

            self.send_error(404, "Not Found")

    return PreviewHandler


def _stream_v1(port: str, script_source: str, args, state: PreviewState) -> bool:
    if serial is None:
        return False

    ser = serial.Serial(port, baudrate=921600, timeout=min(args.timeout, 1.0))
    try:
        ser.dtr = True
        ser.rts = False
        time.sleep(0.05)

        fw = omv_run._v1_fw_version(ser)
        if fw is None:
            ser.write(b"\x04")
            ser.flush()
            time.sleep(0.8)
            fw = omv_run._v1_fw_version(ser)
        if fw is None:
            return False

        arch = omv_run._v1_arch_str(ser)
        fw_str = f"v{fw[0]}.{fw[1]}.{fw[2]}"
        print(f"已连接 OpenMV Protocol V1: {fw_str} ({arch})", flush=True)
        state.set_connection(True, protocol="Protocol V1", firmware=fw_str)

        omv_run._v1_stop(ser)
        time.sleep(0.15)
        omv_run._v1_drain_stdout(ser)
        omv_run._v1_enable_fb(ser, True)
        omv_run._v1_exec(ser, script_source)

        next_stdout = 0.0
        while not state.stop_event.is_set():
            now = time.monotonic()
            # 串口日志不影响画面，按间隔节流读取，把往返次数留给图像帧
            if now >= next_stdout:
                text = omv_run._v1_drain_stdout(ser)
                if text:
                    state.append_stdout(text)
                next_stdout = now + STDOUT_POLL_INTERVAL

            t0 = time.perf_counter()
            frame = omv_run._v1_fb_dump_jpeg(ser, quality=args.quality)
            if frame is not None:
                width, height, jpeg_bytes = frame
                state.update_frame(jpeg_bytes, width, height,
                                   transfer_ms=(time.perf_counter() - t0) * 1000.0)
            else:
                time.sleep(IDLE_POLL_SLEEP)
        return True
    finally:
        state.set_connection(False)
        try:
            omv_run._v1_stop(ser)
        except Exception:  # noqa: BLE001
            pass
        try:
            ser.close()
        except Exception:  # noqa: BLE001
            pass


def _v2_frame_to_jpeg(data, quality: int):
    """解析 stream 通道原始数据（20 字节头 + 像素），返回 (w, h, jpeg_bytes) 或 None。

    板端已经是 JPEG 时直接透传；只有 GRAY/RGB565 原始帧才在主机侧编码。
    """
    if len(data) < 20:
        return None
    width, height, pixformat, _depth, offset = struct.unpack_from("<IIIII", data, 0)
    raw = bytes(data[offset:])
    if width <= 0 or height <= 0 or not raw:
        return None
    if pixformat == PIXFORMAT_JPEG:
        return width, height, raw

    from openmv import image as omv_image
    from PIL import Image

    rgb, _fmt = omv_image.convert_to_rgb888(raw, width, height, pixformat)
    if rgb is None or len(rgb) != width * height * 3:
        return None
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), bytes(rgb)).save(buf, format="JPEG", quality=quality)
    return width, height, buf.getvalue()


def _v2_grab_jpeg(camera, stream_id: int, quality: int):
    """锁定 stream 通道并读出最新一帧。

    相比 openmv.Camera.read_frame()：不再把板端 JPEG 解码成 RGB888 再重新编码，
    主机侧只做一次拷贝。通道未就绪（没有新帧）时返回 None。
    """
    from openmv.exceptions import ResyncException

    # 先清事件标志再发锁请求：请求/读取期间若板端又产生新帧，回调会重新置位
    camera.frame_event = False
    try:
        if not camera._channel_lock(stream_id):
            return None
        try:
            size = camera._channel_size(stream_id)
            if size <= 20:
                return None
            data = camera._channel_read(stream_id, 0, size)
        finally:
            camera._channel_unlock(stream_id)
    except ResyncException:
        # 传输层已自动重同步（固件侧会释放锁），丢弃本帧即可
        return None
    return _v2_frame_to_jpeg(data, quality)


def _v2_read_stdout(camera, state: PreviewState):
    text = camera.read_stdout()
    if text:
        state.append_stdout(
            text.decode("utf-8", errors="replace") if isinstance(text, bytes) else str(text)
        )


def _stream_v2(port: str, script_source: str, args, state: PreviewState):
    import openmv

    with openmv.Camera(port, timeout=args.timeout) as camera:
        try:
            camera.stop()
        except Exception:  # noqa: BLE001
            pass
        camera.exec(script_source)
        camera.streaming(True)
        ver = getattr(camera, "verinfo", {}) or {}
        fw_ver = ver.get("firmware_version")
        fw_str = f"v{fw_ver[0]}.{fw_ver[1]}.{fw_ver[2]}" if fw_ver else "v5+"
        print(f"已连接 OpenMV Protocol V2: {port} ({fw_str})", flush=True)
        state.set_connection(True, protocol="Protocol V2", firmware=fw_str)

        stream_id = camera.get_channel(name="stream")
        fast_path = stream_id is not None and all(
            hasattr(camera, name)
            for name in ("_channel_lock", "_channel_size", "_channel_read", "_channel_unlock", "poll_events")
        )

        try:
            if fast_path:
                _stream_v2_fast(camera, stream_id, args, state)
            else:
                _stream_v2_compat(camera, args, state)
        finally:
            state.set_connection(False)
            try:
                camera.stop()
            except Exception:  # noqa: BLE001
                pass


def _stream_v2_fast(camera, stream_id: int, args, state: PreviewState):
    """事件驱动取帧：板端每产生一帧会主动推送 stream 事件，收到后立即拉取。

    板端跑重负载脚本（如 watch_alert.py 的 3 个 AI 模型）时，每条协议命令都可能
    被推理阻塞几十到几百毫秒。盲目轮询会让“新帧已就绪”时主机还卡在一条无用的
    轮询/日志请求上，因此这里只在收到事件时取帧，并在刚取完帧（离下一帧最远）时
    顺便读串口日志。
    """
    seen_event = False
    last_try = 0.0
    next_stdout = 0.0

    while not state.stop_event.is_set():
        now = time.monotonic()
        if camera.frame_event:
            seen_event = True
        # 若固件不推送事件则退化为快速轮询；已确认有事件时只做低频兜底轮询
        fallback = V2_FALLBACK_POLL_WITH_EVENTS if seen_event else V2_FALLBACK_POLL_NO_EVENTS

        if camera.frame_event or now - last_try >= fallback:
            last_try = now
            t0 = time.perf_counter()
            frame = _v2_grab_jpeg(camera, stream_id, args.quality)
            if frame is not None:
                width, height, jpeg_bytes = frame
                state.update_frame(jpeg_bytes, width, height,
                                   transfer_ms=(time.perf_counter() - t0) * 1000.0)
                if time.monotonic() >= next_stdout:
                    _v2_read_stdout(camera, state)
                    next_stdout = time.monotonic() + STDOUT_POLL_INTERVAL
                continue

        # 长时间没有帧（脚本未出图/已退出）时仍要定期读日志
        if now >= next_stdout + STDOUT_POLL_INTERVAL:
            _v2_read_stdout(camera, state)
            next_stdout = time.monotonic() + STDOUT_POLL_INTERVAL
            continue

        camera.poll_events()
        if not camera.frame_event:
            _wait_serial_readable(camera, IDLE_POLL_SLEEP)


def _stream_v2_compat(camera, args, state: PreviewState):
    """兼容路径：openmv 包内部接口变化时退回公开 API。"""
    from PIL import Image

    next_stdout = 0.0
    while not state.stop_event.is_set():
        now = time.monotonic()
        if now >= next_stdout:
            _v2_read_stdout(camera, state)
            next_stdout = now + STDOUT_POLL_INTERVAL
        t0 = time.perf_counter()
        frame = camera.read_frame()
        if frame:
            w = int(frame.get("width", 0))
            h = int(frame.get("height", 0))
            data = frame.get("data")
            if w > 0 and h > 0 and data:
                img = Image.frombytes("RGB", (w, h), bytes(data))
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=args.quality)
                state.update_frame(buf.getvalue(), w, h,
                                   transfer_ms=(time.perf_counter() - t0) * 1000.0)
        else:
            time.sleep(IDLE_POLL_SLEEP)


def _run_pygame_viewer(state: PreviewState, scale: int):
    import pygame
    from PIL import Image

    pygame.init()
    pygame.display.set_caption(f"OpenMV Live Preview - {state.script_name}")
    screen = None
    last_seq = 0

    try:
        while not state.stop_event.is_set():
            for event in pygame.event.get():
                if event.type == pygame.QUIT or (
                    event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE
                ):
                    state.stop_event.set()
                    return

            with state.cond:
                if state.frame_seq == last_seq:
                    state.cond.wait(timeout=0.05)
                if state.frame_seq == last_seq or not state.latest_jpeg:
                    continue
                jpeg_bytes = state.latest_jpeg
                last_seq = state.frame_seq

            img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
            if screen is None:
                screen = pygame.display.set_mode((img.width * scale, img.height * scale))
            surf = pygame.image.fromstring(img.tobytes(), img.size, "RGB")
            if scale != 1:
                surf = pygame.transform.scale(surf, (img.width * scale, img.height * scale))
            screen.blit(surf, (0, 0))
            pygame.display.flip()
    finally:
        pygame.quit()


class PreviewHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_parser():
    parser = argparse.ArgumentParser(
        description="启动 OpenMV 实时图传预览（默认提供浏览器 MJPEG 视频流，可选 pygame 弹窗）。"
    )
    parser.add_argument("--port", default=None, help="串口设备（默认自动探测 /dev/ttyACM*）")
    parser.add_argument("--script", default="watch_alert.py", help="在板子上运行的脚本（默认 watch_alert.py）")
    parser.add_argument("--http-host", default="0.0.0.0", help="HTTP 监听地址（默认 0.0.0.0）")
    parser.add_argument("--http-port", type=int, default=8088, help="HTTP 预览端口（默认 8088）")
    parser.add_argument(
        "--quality",
        type=int,
        default=75,
        help="图传 JPEG 质量 10-95（默认 75，越小单帧 USB 传输越快）",
    )
    parser.add_argument(
        "--full-ai",
        action="store_true",
        help="运行 watch_alert.py 时启用高耗时 YoloLC 全身框模型（默认在预览模式下跳过以避免约 0.5s 卡顿）",
    )
    parser.add_argument("--timeout", type=float, default=5.0, help="串口超时秒数（默认 5.0）")
    parser.add_argument("--protocol", choices=("auto", "v1", "v2"), default="auto", help="通信协议版本")
    parser.add_argument("--pygame", action="store_true", help="改用 pygame 窗口显示实时画面（需配合 --gui）")
    parser.add_argument("--scale", type=int, default=2, help="pygame 窗口放大倍数（默认 2）")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    port = omv_run.resolve_port(args.port)

    if not os.path.isfile(args.script):
        print(f"错误: 找不到脚本文件: {args.script}", file=sys.stderr)
        return 2
    if not os.path.exists(port):
        print(f"错误: 串口设备不存在: {port}", file=sys.stderr)
        omv_run.connection_hints(None)
        return 2

    with open(args.script, "r", encoding="utf-8") as f:
        script_source = prepare_script_source(
            f.read(), quality=args.quality, full_ai=args.full_ai
        )

    state = PreviewState(script_name=args.script)

    def _request_stop(_signum, _frame):
        state.stop_event.set()
        with state.cond:
            state.cond.notify_all()

    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)

    worker_error = []

    def camera_worker():
        try:
            if args.protocol in ("auto", "v1"):
                if _stream_v1(port, script_source, args, state):
                    return
                if args.protocol == "v1":
                    raise RuntimeError("未检测到 OpenMV Protocol V1 握手响应")
            _stream_v2(port, script_source, args, state)
        except Exception as exc:  # noqa: BLE001
            worker_error.append(exc)
            state.stop_event.set()
            with state.cond:
                state.cond.notify_all()

    worker = threading.Thread(target=camera_worker, daemon=True)
    worker.start()

    if args.pygame:
        try:
            _run_pygame_viewer(state, max(1, args.scale))
        finally:
            state.stop_event.set()
            worker.join(timeout=3.0)
    else:
        server = PreviewHTTPServer((args.http_host, args.http_port), make_handler(state))
        server.timeout = 0.5
        print(f"实时图传预览已启动: http://127.0.0.1:{args.http_port}", flush=True)
        print("按 Ctrl-C 或执行 ./scripts/omv.sh stop 停止预览。", flush=True)
        try:
            while not state.stop_event.is_set():
                server.handle_request()
        finally:
            state.stop_event.set()
            with state.cond:
                state.cond.notify_all()
            server.server_close()
            worker.join(timeout=3.0)

    if worker_error:
        print(f"错误: 预览异常退出: {worker_error[0]}", file=sys.stderr)
        omv_run.connection_hints(worker_error[0])
        return 1

    print("预览已停止。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
