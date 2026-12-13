#!/usr/bin/env python3
"""OpenMV 相机运行器：启动固件、执行脚本并可选保存一帧 PNG。"""

import argparse
import glob
import io
import os
import struct
import sys
import time

try:
    import serial
except ImportError:  # pragma: no cover - openmv 依赖通常会安装 pyserial
    serial = None


USBDBG_CMD = 0x30
USBDBG_FW_VERSION = 0x80
USBDBG_FRAME_SIZE = 0x81
USBDBG_FRAME_DUMP = 0x82
USBDBG_ARCH_STR = 0x83
USBDBG_SCRIPT_EXEC = 0x05
USBDBG_SCRIPT_STOP = 0x06
USBDBG_SCRIPT_RUNNING = 0x87
USBDBG_FB_ENABLE = 0x0D
USBDBG_TX_BUF_LEN = 0x8E
USBDBG_TX_BUF = 0x8F


def build_parser():
    parser = argparse.ArgumentParser(
        description="在 OpenMV 上执行脚本；可通过 --save-frame 抓取当前画面。"
    )
    parser.add_argument(
        "--port",
        default=None,
        help="串口设备，例如 /dev/ttyACM0；默认自动选择第一个 /dev/ttyACM*",
    )
    parser.add_argument("--script", required=True, help="要上传并执行的 .py 脚本")
    parser.add_argument(
        "--save-frame",
        metavar="OUT.png",
        help="抓取一帧并保存为 PNG（使用 Pillow，按 RGB 像素数据还原）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="与相机握手/读帧的串口超时秒数（默认 5.0）",
    )
    parser.add_argument(
        "--max-wait",
        type=float,
        default=10.0,
        help="等待画面或串口输出的最长时间秒数（默认 10.0）",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="run 模式下持续运行秒数，超时后自动停止脚本（默认 0 表示一直运行直到 Ctrl-C）",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="抓帧前等待秒数（用于跳过脚本初始化/skip_frames 阶段，默认 0.0）",
    )
    parser.add_argument(
        "--protocol",
        choices=("auto", "v1", "v2"),
        default="auto",
        help="通信协议版本：auto 自动探测（先 V1 后 V2）、v1（固件 v4.x）、v2（固件 v5.0+）",
    )
    return parser


def resolve_port(port):
    if port:
        return port
    candidates = sorted(glob.glob("/dev/ttyACM*"))
    if candidates:
        return candidates[0]
    return "/dev/ttyACM0"


def connection_hints(reason):
    print("", file=sys.stderr)
    print("排查建议：", file=sys.stderr)
    print("  1. 检查 USB 数据线是否正常连接，设备灯是否亮起。", file=sys.stderr)
    print("  2. 容器启动时只透传了当时的设备节点；插拔 USB 后", file=sys.stderr)
    print("     请重新执行 ./scripts/omv.sh <子命令> 以透传新的 /dev 节点。", file=sys.stderr)
    print("  3. 若固件版本低于 v5.0.0，请改用 ./scripts/omv.sh repl 交互调试，", file=sys.stderr)
    print("     或升级到 v5+ 固件以使用 Protocol V2 抓帧接口。", file=sys.stderr)
    if reason:
        print("  原始错误: {}".format(reason), file=sys.stderr)


def looks_like_protocol_error(exc):
    text = str(exc).lower()
    keywords = (
        "protocol",
        "v2",
        "v1",
        "handshake",
        "timeout",
        "timed out",
        "gesture",
        "main",
        "sync",
    )
    return any(word in text for word in keywords)


def main():
    args = build_parser().parse_args()
    port = resolve_port(args.port)

    if not os.path.isfile(args.script):
        print("错误: 找不到脚本文件: {}".format(args.script), file=sys.stderr)
        return 2

    with open(args.script, "r", encoding="utf-8") as f:
        script_source = f.read()

    print("OpenMV runner")
    print("  port  : {}".format(port))
    print("  script: {}".format(args.script))
    if args.save_frame:
        print("  save  : {}".format(args.save_frame))
    print(
        "  protocol: {} | timeout: {}s | max-wait: {}s".format(
            args.protocol, args.timeout, args.max_wait
        )
    )

    if not os.path.exists(port):
        print("错误: 串口设备不存在: {}".format(port), file=sys.stderr)
        connection_hints(None)
        return 2

    # /dev 节点存在但没有读写权限时，容器里通常以普通用户运行。
    if not os.access(port, os.R_OK | os.W_OK):
        print("错误: 没有读写串口设备的权限: {}".format(port), file=sys.stderr)
        connection_hints(None)
        return 2

    if args.protocol in ("auto", "v1"):
        v1_rc = try_run_v1(port, script_source, args)
        if v1_rc is not None:
            return v1_rc
        if args.protocol == "v1":
            print("错误: 未检测到 OpenMV Protocol V1 握手响应。", file=sys.stderr)
            connection_hints("Protocol V1 握手失败")
            return 1

    return run_v2(port, script_source, args)


def _v1_read_exact(ser, size):
    data = bytearray()
    deadline = time.time() + max(0.5, ser.timeout or 0.5)
    while len(data) < size and time.time() < deadline:
        chunk = ser.read(size - len(data))
        if chunk:
            data.extend(chunk)
        else:
            break
    return bytes(data)


def _v1_cmd(ser, cmd, length=0):
    ser.write(struct.pack("<BBI", USBDBG_CMD, cmd, length))
    ser.flush()


def _v1_fw_version(ser):
    ser.reset_input_buffer()
    _v1_cmd(ser, USBDBG_FW_VERSION, 12)
    raw = _v1_read_exact(ser, 12)
    if len(raw) != 12:
        return None
    major, minor, patch = struct.unpack("<III", raw)
    if major > 20 or minor > 99 or patch > 999:
        return None
    return major, minor, patch


def _v1_arch_str(ser):
    _v1_cmd(ser, USBDBG_ARCH_STR, 64)
    raw = _v1_read_exact(ser, 64)
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()


def _v1_stop(ser):
    _v1_cmd(ser, USBDBG_SCRIPT_STOP, 0)


def _v1_enable_fb(ser, enabled):
    _v1_cmd(ser, USBDBG_FB_ENABLE, 4)
    ser.write(struct.pack("<I", 1 if enabled else 0))
    ser.flush()


def _v1_exec(ser, script_source):
    payload = script_source.encode("utf-8")
    _v1_cmd(ser, USBDBG_SCRIPT_EXEC, len(payload))
    ser.write(payload)
    ser.flush()


def _v1_drain_stdout(ser):
    _v1_cmd(ser, USBDBG_TX_BUF_LEN, 4)
    raw_len = _v1_read_exact(ser, 4)
    if len(raw_len) != 4:
        return ""
    (length,) = struct.unpack("<I", raw_len)
    if length == 0 or length > 65536:
        return ""
    _v1_cmd(ser, USBDBG_TX_BUF, length)
    return _v1_read_exact(ser, length).decode("utf-8", errors="replace")


def _v1_fb_dump_raw(ser):
    _v1_cmd(ser, USBDBG_FRAME_SIZE, 12)
    hdr = _v1_read_exact(ser, 12)
    if len(hdr) != 12:
        return None
    width, height, bpp = struct.unpack("<III", hdr)
    if width <= 0 or height <= 0 or bpp <= 0:
        return None

    num_bytes = bpp if bpp > 2 else width * height * bpp
    _v1_cmd(ser, USBDBG_FRAME_DUMP, num_bytes)
    buf = _v1_read_exact(ser, num_bytes)
    if len(buf) != num_bytes:
        return None
    return width, height, bpp, buf


def _v1_raw_to_pil(width, height, bpp, buf):
    import numpy as np
    from PIL import Image

    if bpp == 1:
        y = np.frombuffer(buf, dtype=np.uint8)
        rgb = np.stack((y, y, y), axis=-1).reshape((height, width, 3))
        return Image.fromarray(rgb, mode="RGB")
    if bpp == 2:
        arr = np.frombuffer(buf, dtype=">u2")
        r = (((arr & 0xF800) >> 11) * 255.0 / 31.0).astype(np.uint8)
        g = (((arr & 0x07E0) >> 5) * 255.0 / 63.0).astype(np.uint8)
        b = ((arr & 0x001F) * 255.0 / 31.0).astype(np.uint8)
        rgb = np.stack((r, g, b), axis=-1).reshape((height, width, 3))
        return Image.fromarray(rgb, mode="RGB")

    # bpp > 2 表示板端传回了压缩的 JPEG 数据流，直接由 Pillow 解码
    return Image.open(io.BytesIO(buf)).convert("RGB")


def _v1_fb_dump(ser):
    raw = _v1_fb_dump_raw(ser)
    if raw is None:
        return None
    return _v1_raw_to_pil(*raw)


def _v1_fb_dump_jpeg(ser, quality=85):
    """直接读取板端帧缓冲并输出 JPEG 字节；若板端已压缩为 JPEG 则零开销透传。"""
    raw = _v1_fb_dump_raw(ser)
    if raw is None:
        return None
    width, height, bpp, buf = raw
    if bpp > 2:
        return width, height, buf
    img = _v1_raw_to_pil(width, height, bpp, buf)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=quality)
    return width, height, out.getvalue()


def _match_workspace_owner(path):
    """在容器以 root 写出文件时，尽量将属主对齐所在目录，避免宿主机留下 root 属主文件。"""
    if os.geteuid() != 0:
        return
    try:
        parent = os.path.dirname(os.path.abspath(path)) or "."
        st = os.stat(parent)
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


def try_run_v1(port, script_source, args):
    if serial is None:
        return None

    try:
        ser = serial.Serial(port, baudrate=921600, timeout=min(args.timeout, 1.0))
    except Exception as exc:  # noqa: BLE001
        print("错误: 无法打开串口 {}: {}".format(port, exc), file=sys.stderr)
        connection_hints(exc)
        return 1

    try:
        ser.dtr = True
        ser.rts = False
        time.sleep(0.05)

        fw = _v1_fw_version(ser)
        if fw is None:
            # 若板子当前停留在 MicroPython REPL（例如刚退出 mpremote），发 Ctrl-D 退出 REPL 再试一次。
            ser.write(b"\x04")
            ser.flush()
            time.sleep(0.8)
            fw = _v1_fw_version(ser)
        if fw is None:
            return None

        arch = _v1_arch_str(ser)
        print("已连接 OpenMV Protocol V1: v{}.{}.{} ({})".format(*fw, arch))

        _v1_stop(ser)
        time.sleep(0.15)
        _v1_drain_stdout(ser)
        _v1_enable_fb(ser, bool(args.save_frame))
        _v1_exec(ser, script_source)

        if args.save_frame:
            if args.delay > 0:
                delay_until = time.time() + args.delay
                while time.time() < delay_until:
                    text = _v1_drain_stdout(ser)
                    if text:
                        sys.stdout.write(text)
                        sys.stdout.flush()
                    # 丢弃预热阶段图像帧，避免拿到 skip_frames 期间未标注的旧帧
                    _v1_fb_dump(ser)
                    time.sleep(0.05)

            # 先丢弃 2 帧缓冲旧帧（例如 skip_frames 期间留下的未标注画面），再保存最新帧
            skipped = 0
            deadline = time.time() + max(0.5, args.max_wait)
            while time.time() < deadline:
                text = _v1_drain_stdout(ser)
                if text:
                    sys.stdout.write(text)
                    sys.stdout.flush()
                img = _v1_fb_dump(ser)
                if img is not None:
                    if skipped < 2:
                        skipped += 1
                        time.sleep(0.06)
                        continue
                    img.save(args.save_frame)
                    _match_workspace_owner(args.save_frame)
                    print("已保存图像: {} ({}x{})".format(args.save_frame, img.width, img.height))
                    return 0
                time.sleep(0.05)
            print("错误: 在 {:.1f}s 内没有收到图像帧".format(args.max_wait), file=sys.stderr)
            connection_hints("Protocol V1 未捕获到图像帧")
            return 1

        print("脚本已在相机上开始运行；按 Ctrl-C 停止。")
        started = time.time()
        idle_since = started
        while True:
            text = _v1_drain_stdout(ser)
            if text:
                sys.stdout.write(text)
                sys.stdout.flush()
                idle_since = time.time()
            elif time.time() - idle_since > args.max_wait:
                print("提示: 长时间没有新的串口输出，已结束读取。")
                break
            if args.duration > 0 and time.time() - started >= args.duration:
                print("已达到运行时长 {:.1f}s，停止脚本。".format(args.duration))
                break
            time.sleep(0.05)
        return 0
    except KeyboardInterrupt:
        print("\n已停止。")
        return 0
    finally:
        try:
            _v1_stop(ser)
        except Exception:  # noqa: BLE001
            pass
        try:
            ser.close()
        except Exception:  # noqa: BLE001
            pass


def run_v2(port, script_source, args):
    try:
        import openmv
    except ImportError as exc:
        print("错误: 缺少 openmv Python 包: {}".format(exc), file=sys.stderr)
        return 2

    camera = None
    try:
        try:
            camera = openmv.Camera(port, timeout=args.timeout)
        except TypeError:
            # 老版本 openmv.Camera 可能没有 timeout 参数。
            camera = openmv.Camera(port)
        if hasattr(camera, "connect"):
            camera.connect()
        ver = getattr(camera, "verinfo", {}) or {}
        fw_ver = ver.get("firmware_version")
        bl_ver = ver.get("bootloader_version")
        if fw_ver:
            fw_str = "v{}.{}.{}".format(*fw_ver)
            bl_str = "v{}.{}.{}".format(*bl_ver) if bl_ver else "unknown"
            print("已连接 OpenMV Protocol V2: {} (Bootloader {})".format(fw_str, bl_str))
    except Exception as exc:  # noqa: BLE001 - 需要把底层错误转成可操作提示
        print("错误: 无法打开相机 ({})".format(exc), file=sys.stderr)
        connection_hints(exc)
        return 1

    try:
        try:
            camera.stop()
        except Exception:  # noqa: BLE001 - 尚未运行时 stop 可能失败
            pass

        try:
            camera.exec(script_source)
        except Exception as exc:  # noqa: BLE001
            print("错误: 执行脚本失败: {}".format(exc), file=sys.stderr)
            connection_hints(exc)
            return 1

        if args.save_frame:
            try:
                camera.streaming(True)
            except Exception as exc:  # noqa: BLE001
                print("错误: 打开视频流失败: {}".format(exc), file=sys.stderr)
                if looks_like_protocol_error(exc):
                    connection_hints(exc)
                return 1
            if args.delay > 0:
                delay_until = time.time() + args.delay
                while time.time() < delay_until:
                    if line := camera.read_stdout():
                        sys.stdout.write(line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line))
                        sys.stdout.flush()
                    camera.read_frame()
                    time.sleep(0.05)
            # 先尝试跳过最多 1 帧缓冲旧帧；若超出剩余等待时间则保留已拿到的最新有效帧
            frame = wait_for_frame(camera, args.max_wait)
            if frame:
                fresher = wait_for_frame(camera, min(0.8, max(0.2, args.max_wait / 4.0)))
                if fresher:
                    frame = fresher
            if not frame:
                print(
                    "错误: 在 {:.1f}s 内没有收到图像帧".format(args.max_wait),
                    file=sys.stderr,
                )
                connection_hints("没有收到图像帧，可能是固件未切换到视频流")
                return 1

            width = int(frame.get("width", 0))
            height = int(frame.get("height", 0))
            data = frame.get("data")
            if width <= 0 or height <= 0 or not data:
                print("错误: 收到的帧数据不完整: {}".format(frame.keys()), file=sys.stderr)
                return 1

            expected = width * height * 3
            if len(data) != expected:
                print(
                    "警告: 帧数据长度 {} 与 RGB {}x{} 的期望值 {} 不一致；仍按 RGB 试图保存".format(
                        len(data), width, height, expected
                    ),
                    file=sys.stderr,
                )

            from PIL import Image

            image = Image.frombytes(
                "RGB", (width, height), bytes(data)
            )
            image.save(args.save_frame)
            _match_workspace_owner(args.save_frame)
            print("已保存图像: {}".format(args.save_frame))
            return 0

        print("脚本已在相机上开始运行；按 Ctrl-C 停止。")
        started = time.time()
        idle_since = started
        while True:
            try:
                line = camera.read_stdout()
            except Exception as exc:  # noqa: BLE001
                print("串口已关闭: {}".format(exc), file=sys.stderr)
                return 0 if not looks_like_protocol_error(exc) else 1

            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="replace")
            if line:
                sys.stdout.write(str(line))
                sys.stdout.flush()
                idle_since = time.time()
            elif time.time() - idle_since > args.max_wait:
                print("提示: 长时间没有新的串口输出，按 Ctrl-C 仍可继续观察。")
                break
            if args.duration > 0 and time.time() - started >= args.duration:
                print("已达到运行时长 {:.1f}s，停止脚本。".format(args.duration))
                break

    except KeyboardInterrupt:
        print("\n已停止。")
        return 0
    finally:
        if camera is not None:
            try:
                camera.stop()
            except Exception:  # noqa: BLE001
                pass
            if hasattr(camera, "disconnect"):
                try:
                    camera.disconnect()
                except Exception:  # noqa: BLE001
                    pass


def wait_for_frame(camera, max_wait):
    deadline = time.time() + max(0.1, max_wait)
    idle_since = time.time()
    while time.time() < deadline:
        try:
            line = camera.read_stdout()
        except Exception as exc:  # noqa: BLE001
            print("读取串口输出时出错: {}".format(exc), file=sys.stderr)
            line = None
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        if line:
            sys.stdout.write(str(line))
            sys.stdout.flush()
            idle_since = time.time()

        try:
            frame = camera.read_frame()
        except Exception as exc:  # noqa: BLE001
            print("读取图像帧时出错: {}".format(exc), file=sys.stderr)
            break
        if frame:
            return frame

        if time.time() - idle_since > max_wait * 2:
            break

    return None


if __name__ == "__main__":
    sys.exit(main())
