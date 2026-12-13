#!/usr/bin/env python3
"""OpenMV H7 Plus (OPENMV4P) DFU 刷写与恢复工具（兼容 v5+ 多分区 DFU 与 0483:df11 引导恢复）。"""

import argparse
import os
import struct
import subprocess
import sys
import tempfile
import time
import zipfile

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import omv_run

try:
    import serial
except ImportError:
    serial = None


OPENMV_DFU_VIDPID = "37c5:924a"
OPENMV_RUNTIME_VIDPID = "37c5:124a"
STM32_DFU_VIDPID = "0483:df11"
LEGACY_RUNTIME_VIDPID = "1209:abd1"

BUSY_KEYWORDS = (
    "LIBUSB_ERROR_BUSY",
    "Cannot claim interface",
    "Cannot open DFU device",
    "No DFU capable USB device",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="使用 dfu-util 刷写 OpenMV H7 Plus 固件、ROMFS 或恢复 Bootloader。"
    )
    parser.add_argument(
        "target",
        help="固件目录（如 firmware/v5.0.1）、官方固件包 .zip，或单个 .bin/.img/.dfu 文件",
    )
    parser.add_argument("--port", default=None, help="运行态串口路径（用于自动切入 DFU，默认 auto）")
    parser.add_argument("--erase-fs", action="store_true", help="擦除 QSPI FAT 内部盘头（跨代升级必需，清空板载 U 盘）")
    parser.add_argument("--romfs", default=None, help="显式指定 romfs0.img 路径")
    parser.add_argument("--no-romfs", action="store_true", help="只刷 firmware.bin，不刷新 /rom (romfs0.img)")
    parser.add_argument(
        "--bootloader-recovery",
        action="store_true",
        help="通过 STM32 原生 ROM DFU (0483:df11) 写入 bootloader.bin 至 0x08000000",
    )
    parser.add_argument("--wait", type=float, default=20.0, help="等待 DFU/运行态设备出现的超时时间（默认 20s）")
    parser.add_argument("--dry-run", action="store_true", help="仅解析刷写计划并打印命令，不实际写入硬件")
    return parser


def parse_args(argv=None):
    parser = build_parser()
    args, unknown = parser.parse_known_args(argv)
    args.dfu_args = [a for a in unknown if a != "--"]
    return args


def _lsusb_text() -> str:
    proc = subprocess.run(["lsusb"], capture_output=True, text=True, check=False)
    return (proc.stdout or "").lower()


def _extract_bundle_dir(zip_path: str, tmp_dir: str, board: str = "OPENMV4P") -> str:
    with zipfile.ZipFile(zip_path, "r") as zf:
        members = zf.namelist()
        prefix = f"{board}/"
        board_members = [m for m in members if m.startswith(prefix) and not m.endswith("/")]
        targets = board_members if board_members else [m for m in members if not m.endswith("/")]
        for member in targets:
            out_name = os.path.basename(member)
            if not out_name:
                continue
            dest = os.path.join(tmp_dir, out_name)
            with zf.open(member) as src, open(dest, "wb") as dst:
                dst.write(src.read())
    return tmp_dir


def resolve_flash_plan(args, tmp_dir: str) -> dict:
    target = os.path.abspath(args.target)
    if not os.path.exists(target):
        raise FileNotFoundError(f"找不到刷写目标: {args.target}")

    work_dir = target
    if os.path.isfile(target) and target.lower().endswith(".zip"):
        work_dir = _extract_bundle_dir(target, tmp_dir)

    extra_args = [a for a in args.dfu_args if a != "--"]

    if args.bootloader_recovery:
        bl_path = os.path.join(work_dir, "bootloader.bin") if os.path.isdir(work_dir) else target
        if not os.path.isfile(bl_path):
            raise FileNotFoundError(f"找不到 bootloader.bin: {bl_path}")
        return {
            "mode": "bootloader_recovery",
            "vidpid": STM32_DFU_VIDPID,
            "steps": [
                {
                    "label": "刷写 Bootloader (0x08000000)",
                    "args": ["-d", f",{STM32_DFU_VIDPID}", "-a", "0", "-s", "0x08000000", "-D", bl_path],
                    "allow_reset_rc": False,
                }
            ],
        }

    if os.path.isdir(work_dir):
        fw_path = os.path.join(work_dir, "firmware.bin")
        if not os.path.isfile(fw_path):
            raise FileNotFoundError(f"固件目录缺少 firmware.bin: {work_dir}")
        romfs_path = args.romfs or os.path.join(work_dir, "romfs0.img")
        use_romfs = (not args.no_romfs) and os.path.isfile(romfs_path)
        steps = []
        if args.erase_fs:
            erase_path = os.path.join(tmp_dir, "erase_4k.bin")
            with open(erase_path, "wb") as f:
                f.write(b"\x00" * 4096)
            steps.append(
                {
                    "label": "擦除 QSPI FAT 盘头 (-a 3)",
                    "args": ["-d", f",{OPENMV_DFU_VIDPID}", "-a", "3", "-D", erase_path],
                    "allow_reset_rc": False,
                }
            )
        fw_args = ["-d", f",{OPENMV_DFU_VIDPID}", "-a", "2"]
        if not use_romfs:
            fw_args.append("--reset")
        fw_args.extend(["-D", fw_path])
        steps.append(
            {
                "label": "刷写主固件 firmware.bin (-a 2)",
                "args": fw_args,
                "allow_reset_rc": not use_romfs,
            }
        )
        if use_romfs:
            steps.append(
                {
                    "label": "刷写 ROMFS AI 模型分区 romfs0.img (-a 4 --reset)",
                    "args": ["-d", f",{OPENMV_DFU_VIDPID}", "-a", "4", "--reset", "-D", romfs_path],
                    "allow_reset_rc": True,
                }
            )
        return {"mode": "openmv_dfu", "vidpid": OPENMV_DFU_VIDPID, "steps": steps}

    # 单文件模式
    fname = os.path.basename(target).lower()
    if fname == "bootloader.bin" and not extra_args:
        raise ValueError("刷写 bootloader.bin 必须加 --bootloader-recovery 并短接 BOOT+3.3V 进入 0483:df11。")

    if not extra_args:
        if fname.endswith(".img"):
            return {
                "mode": "openmv_dfu",
                "vidpid": OPENMV_DFU_VIDPID,
                "steps": [
                    {
                        "label": f"刷写 ROMFS {fname} (-a 4 --reset)",
                        "args": ["-d", f",{OPENMV_DFU_VIDPID}", "-a", "4", "--reset", "-D", target],
                        "allow_reset_rc": True,
                    }
                ],
            }
        if fname == "firmware.bin":
            return {
                "mode": "openmv_dfu",
                "vidpid": OPENMV_DFU_VIDPID,
                "steps": [
                    {
                        "label": "刷写 firmware.bin (-a 2 --reset)",
                        "args": ["-d", f",{OPENMV_DFU_VIDPID}", "-a", "2", "--reset", "-D", target],
                        "allow_reset_rc": True,
                    }
                ],
            }

    return {
        "mode": "raw",
        "vidpid": None,
        "steps": [
            {
                "label": f"dfu-util 刷写 {os.path.basename(target)}",
                "args": (extra_args if any(a == "-a" or a.startswith("-a") for a in extra_args) else ["-a", "0", *extra_args]) + ["-D", target],
                "allow_reset_rc": "--reset" in extra_args or any(":leave" in a for a in extra_args),
            }
        ],
    }


def _trigger_openmv_bootloader(port: str | None) -> bool:
    usb = _lsusb_text()
    resolved = omv_run.resolve_port(port)
    if not os.path.exists(resolved):
        return False

    if OPENMV_RUNTIME_VIDPID in usb:
        try:
            import openmv

            cam = openmv.Camera(resolved, timeout=3.0)
            cam.connect()
            try:
                cam.boot()
            finally:
                cam.disconnect()
            print(f"已通过 Protocol V2 (Camera.boot) 触发重启进入 {OPENMV_DFU_VIDPID}", flush=True)
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"Protocol V2 触发 boot() 失败: {exc}", file=sys.stderr)

    if LEGACY_RUNTIME_VIDPID in usb and serial is not None:
        try:
            with serial.Serial(resolved, 921600, timeout=1.0) as ser:
                ser.write(struct.pack("<BBI", 0x30, 0x0C, 0))
                ser.flush()
            print("已发送 V1 SYS_RESET，等待设备落入 DFU...", flush=True)
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"V1 复位触发失败: {exc}", file=sys.stderr)

    return False


def _wait_for_usb(vidpid: str, timeout: float) -> bool:
    deadline = time.time() + max(0.5, timeout)
    while time.time() < deadline:
        if vidpid in _lsusb_text():
            return True
        time.sleep(0.1)
    return False


def _run_dfu_step(step: dict) -> None:
    cmd = ["dfu-util", *step["args"]]
    print(f"==> {step['label']}", flush=True)
    print("    " + " ".join(cmd), flush=True)

    for attempt in range(1, 15):
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        low = out.lower()
        done = ("download done" in low) or ("file downloaded successfully" in low)
        if done and (proc.returncode == 0 or step.get("allow_reset_rc")):
            print(out.strip(), flush=True)
            return
        busy = ("copying data" not in low) and any(k in out for k in BUSY_KEYWORDS)
        if busy and attempt < 14:
            time.sleep(0.2)
            continue
        print(out.strip(), file=sys.stderr, flush=True)
        raise RuntimeError(f"dfu-util 失败 (rc={proc.returncode}): {step['label']}")


def main() -> int:
    args = parse_args()
    with tempfile.TemporaryDirectory(prefix="omv-flash-") as tmp_dir:
        try:
            plan = resolve_flash_plan(args, tmp_dir)
        except Exception as exc:  # noqa: BLE001
            print(f"错误: {exc}", file=sys.stderr)
            return 2

        if args.dry_run:
            print(f"模式: {plan['mode']} (目标 VID:PID={plan['vidpid'] or 'auto'})")
            for idx, step in enumerate(plan["steps"], 1):
                print(f"  [{idx}] {step['label']}: dfu-util {' '.join(step['args'])}")
            return 0

        target_vidpid = plan["vidpid"]
        if target_vidpid == OPENMV_DFU_VIDPID and OPENMV_DFU_VIDPID not in _lsusb_text():
            _trigger_openmv_bootloader(args.port)
            if not _wait_for_usb(OPENMV_DFU_VIDPID, args.wait):
                print(f"错误: 等待 DFU 设备 {OPENMV_DFU_VIDPID} 超时。", file=sys.stderr)
                return 1
        elif target_vidpid == STM32_DFU_VIDPID and STM32_DFU_VIDPID not in _lsusb_text():
            print(f"等待 STM32 ROM DFU ({STM32_DFU_VIDPID}) 连接...", flush=True)
            if not _wait_for_usb(STM32_DFU_VIDPID, args.wait):
                print(f"错误: 未检测到 {STM32_DFU_VIDPID}，请断电后短接 BOOT 与 3.3V 再重插。", file=sys.stderr)
                return 1

        try:
            for step in plan["steps"]:
                _run_dfu_step(step)
        except Exception as exc:  # noqa: BLE001
            print(f"错误: {exc}", file=sys.stderr)
            return 1

        if plan["mode"] == "openmv_dfu" and any(s.get("allow_reset_rc") for s in plan["steps"]):
            print("等待固件重启进入 OpenMV 运行态...", flush=True)
            if _wait_for_usb(OPENMV_RUNTIME_VIDPID, max(10.0, args.wait)):
                print(f"已重新枚举运行态设备 ({OPENMV_RUNTIME_VIDPID})。", flush=True)
            elif _wait_for_usb(LEGACY_RUNTIME_VIDPID, 3.0):
                print(f"已重新枚举运行态设备 ({LEGACY_RUNTIME_VIDPID})。", flush=True)

        print("刷写流程全部完成。", flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())
