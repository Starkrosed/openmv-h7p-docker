#!/usr/bin/env python3
"""OpenMV 监控告警宿主机守护程序：运行板端检测脚本，命中有人/移动目标时抓图并发送邮件。"""

import argparse
from datetime import datetime
import json
import os
import signal
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import mail_alert
import omv_run

try:
    import serial
except ImportError:
    serial = None


ALERT_PREFIX = "OMV_ALERT "


def build_parser():
    parser = argparse.ArgumentParser(
        description="持续监控 OpenMV 串口告警事件，并在冷却时间满足后抓取画面发送 Email 提醒。"
    )
    parser.add_argument("--port", default=None, help="串口设备（默认自动探测 /dev/ttyACM*）")
    parser.add_argument("--script", default="watch_alert.py", help="板端检测脚本路径（默认 watch_alert.py）")
    parser.add_argument("--cooldown", type=float, default=60.0, help="两次邮件通知之间的最小间隔秒数（默认 60s）")
    parser.add_argument("--save-dir", default="alerts", help="保存抓拍告警图片的目录（默认 alerts）")
    parser.add_argument("--env-file", default=None, help="覆盖邮件配置 .env 路径（默认读取 .env 或 OMV_MAIL_ENV）")
    parser.add_argument("--to", default=None, help="指定收件邮箱（默认使用 PRIMARY_RECEIVER）")
    parser.add_argument("--timeout", type=float, default=5.0, help="串口超时秒数（默认 5.0s）")
    parser.add_argument("--duration", type=float, default=0.0, help="监控持续秒数（0 表示持续运行直到 Ctrl-C）")
    parser.add_argument("--dry-run", action="store_true", help="只抓图和打印告警日志，不实际发送邮件")
    parser.add_argument("--test-email", action="store_true", help="连通相机抓一帧并发送一封测试告警邮件后退出")
    return parser


def _ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)
    omv_run._match_workspace_owner(path)


def _save_snapshot(img, save_dir: str, tag: str) -> str:
    _ensure_dir(save_dir)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = os.path.join(save_dir, f"{tag}_{ts}.png")
    img.save(out_path)
    omv_run._match_workspace_owner(out_path)
    return out_path


def _parse_alert_line(line: str):
    if not line.startswith(ALERT_PREFIX):
        return None
    raw_json = line[len(ALERT_PREFIX) :].strip()
    try:
        return json.loads(raw_json)
    except json.JSONDecodeError:
        return {"type": "motion", "raw": raw_json}


def _handle_alert(payload: dict, img, args, mail_cfg, last_sent_at: float) -> float:
    now = time.time()
    alert_type = str(payload.get("type", "motion"))
    since_last = now - last_sent_at
    if last_sent_at > 0 and since_last < args.cooldown:
        remain = max(0.0, args.cooldown - since_last)
        print(f"[cooldown] 触发 {alert_type}，距上次发信不足 {args.cooldown:.0f}s（剩余 {remain:.1f}s），本次跳过发信")
        return last_sent_at

    snap_path = None
    if img is not None:
        snap_path = _save_snapshot(img, args.save_dir, f"alert_{alert_type.replace('+', '_')}")
        print(f"[capture] 已保存告警截图: {snap_path}")

    if args.dry_run:
        print(f"[dry-run] 模拟发送告警邮件 ({alert_type}): {payload}")
        return now

    try:
        mail_alert.send_alert_email(
            mail_cfg,
            alert_type=alert_type,
            details=payload,
            image_path=snap_path,
        )
        print(f"[email] 已发送告警邮件至 {mail_cfg.receiver_email}（类型: {alert_type}）")
        return now
    except Exception as exc:  # noqa: BLE001
        print(f"[email-error] 发送邮件失败: {exc}", file=sys.stderr)
        return last_sent_at


def _watch_v1(port: str, script_source: str, args, mail_cfg) -> int:
    if serial is None:
        return 2

    ser = serial.Serial(port, baudrate=921600, timeout=min(args.timeout, 1.0))
    latest_img = None
    last_sent_at = 0.0
    stdout_buf = ""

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
            return -1

        arch = omv_run._v1_arch_str(ser)
        print("已连接 OpenMV Protocol V1: v{}.{}.{} ({})".format(*fw, arch))

        omv_run._v1_stop(ser)
        time.sleep(0.15)
        omv_run._v1_drain_stdout(ser)
        omv_run._v1_enable_fb(ser, True)
        omv_run._v1_exec(ser, script_source)

        started = time.time()
        last_fb_poll = 0.0

        while True:
            chunk = omv_run._v1_drain_stdout(ser)
            if chunk:
                stdout_buf += chunk.replace("\r\n", "\n")
                while "\n" in stdout_buf:
                    line, stdout_buf = stdout_buf.split("\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    print(line, flush=True)
                    payload = _parse_alert_line(line)
                    if payload is not None:
                        # 先消费可能刚由 snapshot() 写入的上一帧，再等待 ~80ms 抓取带框的当前告警帧
                        _ = omv_run._v1_fb_dump(ser)
                        time.sleep(0.08)
                        fresh = omv_run._v1_fb_dump(ser)
                        if fresh is not None:
                            latest_img = fresh
                        last_sent_at = _handle_alert(payload, latest_img, args, mail_cfg, last_sent_at)

            now = time.time()
            # 定期消费 JPEG_FB，保证板端帧缓冲不会长期锁在旧帧上
            if now - last_fb_poll >= 0.15:
                polled = omv_run._v1_fb_dump(ser)
                if polled is not None:
                    latest_img = polled
                last_fb_poll = now

            if args.test_email and now - started >= 2.2 and latest_img is not None:
                snap_path = _save_snapshot(latest_img, args.save_dir, "test_alert")
                print(f"[test-email] 已抓拍测试图: {snap_path}")
                if not args.dry_run:
                    mail_alert.send_alert_email(
                        mail_cfg,
                        alert_type="test",
                        details={"faces": 0, "motions": 0, "area": 0, "frame": "test", "fps": "-"},
                        image_path=snap_path,
                        subject_prefix="[测试] ",
                    )
                    print(f"[test-email] 测试邮件已成功发送至 {mail_cfg.receiver_email}")
                return 0

            if args.duration > 0 and now - started >= args.duration:
                print(f"监控运行满 {args.duration:.1f}s，正常退出。")
                return 0

            time.sleep(0.05)
    except KeyboardInterrupt:
        print("\n已停止监控。")
        return 0
    finally:
        try:
            omv_run._v1_stop(ser)
        except Exception:  # noqa: BLE001
            pass
        try:
            ser.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    def _handle_sigterm(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _handle_sigterm)

    args = build_parser().parse_args()
    port = omv_run.resolve_port(args.port)

    if not os.path.isfile(args.script):
        print(f"错误: 找不到检测脚本: {args.script}", file=sys.stderr)
        return 2
    if not os.path.exists(port):
        print(f"错误: 串口设备不存在: {port}", file=sys.stderr)
        omv_run.connection_hints(None)
        return 2

    mail_cfg = None
    if not args.dry_run:
        try:
            mail_cfg = mail_alert.load_mail_config(env_file=args.env_file, to_override=args.to)
            print(
                f"已加载邮件配置（来源: {mail_cfg.source_path}，"
                f"SMTP={mail_cfg.smtp_server}:{mail_cfg.smtp_port}，收件人={mail_cfg.receiver_email}）"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"错误: 邮件配置加载失败: {exc}", file=sys.stderr)
            return 2

    with open(args.script, "r", encoding="utf-8") as f:
        script_source = f.read()

    rc = _watch_v1(port, script_source, args, mail_cfg)
    if rc != -1:
        return rc

    print("错误: 未检测到 OpenMV Protocol V1 设备。", file=sys.stderr)
    omv_run.connection_hints("当前 watch 守护脚本使用 Protocol V1 握手")
    return 1


if __name__ == "__main__":
    sys.exit(main())
