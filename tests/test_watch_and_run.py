#!/usr/bin/env python3
"""验证 Protocol V2 宿主脚本（omv_run / omv_watch / omv_flash）的离线逻辑与关键契约。"""

from types import SimpleNamespace
import os
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

import mail_alert  # noqa: E402
import omv_flash  # noqa: E402
import omv_run  # noqa: E402
import omv_watch  # noqa: E402


class _FakeCamera:
    """模拟 openmv 2.0.0 Camera 状态机，确认必须先 connect() 才可操控设备。"""

    def __init__(self, port, timeout=5.0):
        self.port = port
        self.timeout = timeout
        self.connected = False
        self.calls = []
        self.verinfo = {
            "protocol_version": (1, 0, 2),
            "bootloader_version": (1, 0, 3),
            "firmware_version": (5, 0, 1),
        }
        self._stdout_chunks = [
            b"watch_alert.py ready (320x240, detector=AI)\n",
            b'OMV_ALERT {"type": "person", "faces": 1, "persons": 1, "motions": 0, "area": 0, "detector": "ml", "frame": 2, "fps": 6.2}\n',
        ]
        self._frames = [
            {"width": 16, "height": 12, "data": bytes([40, 180, 90] * (16 * 12))},
            {"width": 16, "height": 12, "data": bytes([200, 60, 60] * (16 * 12))},
            {"width": 16, "height": 12, "data": bytes([200, 60, 60] * (16 * 12))},
        ]

    def _require_conn(self):
        if not self.connected:
            raise RuntimeError("Not connected")

    def connect(self):
        self.connected = True
        self.calls.append("connect")

    def disconnect(self):
        self.connected = False
        self.calls.append("disconnect")

    def stop(self):
        self._require_conn()
        self.calls.append("stop")

    def exec(self, script):
        self._require_conn()
        self.calls.append(("exec", len(script)))

    def streaming(self, enable):
        self._require_conn()
        self.calls.append(("streaming", enable))

    def read_stdout(self):
        self._require_conn()
        if self._stdout_chunks:
            return self._stdout_chunks.pop(0)
        return None

    def read_frame(self):
        self._require_conn()
        if self._frames:
            return self._frames.pop(0)
        return {"width": 16, "height": 12, "data": bytes([200, 60, 60] * (16 * 12))}


class WatchAndRunV2Tests(unittest.TestCase):
    def test_run_v2_calls_connect_and_saves_frame(self):
        created = []

        def fake_camera_ctor(port, timeout=5.0):
            cam = _FakeCamera(port, timeout=timeout)
            created.append(cam)
            return cam

        fake_openmv = SimpleNamespace(Camera=fake_camera_ctor)
        with tempfile.TemporaryDirectory() as tmp:
            out_png = os.path.join(tmp, "frame.png")
            args = SimpleNamespace(
                timeout=3.0,
                save_frame=out_png,
                delay=0.0,
                max_wait=1.0,
                duration=0.0,
            )
            with mock.patch.dict(sys.modules, {"openmv": fake_openmv}):
                rc = omv_run.run_v2("/dev/ttyACM0", "print('ok')", args)

            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(out_png))
            self.assertEqual(created[0].calls[0], "connect")
            self.assertIn(("streaming", True), created[0].calls)
            self.assertEqual(created[0].calls[-1], "disconnect")

    def test_watch_v2_parses_alert_saves_image_and_sends_mail(self):
        created = []

        def fake_camera_ctor(port, timeout=5.0):
            cam = _FakeCamera(port, timeout=timeout)
            created.append(cam)
            return cam

        fake_openmv = SimpleNamespace(Camera=fake_camera_ctor)
        sent_calls = []

        def fake_send_mail(cfg, alert_type, details, image_path=None, subject_prefix=""):
            sent_calls.append((cfg.receiver_email, alert_type, details["persons"], image_path))
            return True

        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(
                timeout=3.0,
                cooldown=60.0,
                save_dir=tmp,
                duration=0.3,
                dry_run=False,
                test_email=False,
            )
            cfg = mail_alert.MailConfig(
                smtp_server="smtp.example.com",
                smtp_port=465,
                sender_email="bot@example.com",
                auth_code="secret",
                receiver_email="user@example.com",
                source_path=".env",
            )
            with (
                mock.patch.dict(sys.modules, {"openmv": fake_openmv}),
                mock.patch.object(mail_alert, "send_alert_email", side_effect=fake_send_mail),
            ):
                rc = omv_watch._watch_v2("/dev/ttyACM0", "print('watch')", args, cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(created[0].calls[0], "connect")
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0][1], "person")
            self.assertEqual(sent_calls[0][2], 1)
            self.assertTrue(os.path.isfile(sent_calls[0][3]))

    def test_watch_cooldown_skips_repeat_email(self):
        cfg = None
        args = SimpleNamespace(cooldown=60.0, save_dir="alerts", dry_run=True)
        now = 1000.0
        with mock.patch("omv_watch.time.time", return_value=now):
            last = omv_watch._handle_alert({"type": "motion"}, None, args, cfg, 980.0)
        self.assertEqual(last, 980.0)

    def test_flash_plan_for_v5_dir_zip_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            fw_dir = os.path.join(tmp, "v5")
            os.makedirs(fw_dir)
            for name in ("firmware.bin", "romfs0.img", "bootloader.bin"):
                with open(os.path.join(fw_dir, name), "wb") as f:
                    f.write(b"1234")

            zip_path = os.path.join(tmp, "firmware_v5.0.1.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("OPENMV4P/firmware.bin", b"fw")
                zf.writestr("OPENMV4P/romfs0.img", b"rom")

            with tempfile.TemporaryDirectory() as work_tmp:
                args_dir = omv_flash.parse_args([fw_dir, "--erase-fs"])
                plan = omv_flash.resolve_flash_plan(args_dir, work_tmp)
                self.assertEqual(plan["mode"], "openmv_dfu")
                self.assertEqual([s["args"][3] for s in plan["steps"]], ["3", "2", "4"])

            with tempfile.TemporaryDirectory() as work_tmp:
                args_zip = omv_flash.parse_args([zip_path])
                plan_zip = omv_flash.resolve_flash_plan(args_zip, work_tmp)
                self.assertEqual(plan_zip["mode"], "openmv_dfu")
                self.assertEqual([s["args"][3] for s in plan_zip["steps"]], ["2", "4"])

            with tempfile.TemporaryDirectory() as work_tmp:
                args_bl = omv_flash.parse_args(
                    [os.path.join(fw_dir, "bootloader.bin"), "--bootloader-recovery"]
                )
                plan_bl = omv_flash.resolve_flash_plan(args_bl, work_tmp)
                self.assertEqual(plan_bl["mode"], "bootloader_recovery")
                self.assertEqual(plan_bl["vidpid"], "0483:df11")
                self.assertIn("0x08000000", plan_bl["steps"][0]["args"])


if __name__ == "__main__":
    unittest.main()
