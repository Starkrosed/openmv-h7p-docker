# OpenMV H7 Plus 容器化开发环境

在宿主机上构建一个独立的 Debian + OpenMV Python 工具容器环境，通过 USB 直接与 OpenMV
H7 Plus R3 通信，无需在宿主机安装全局 Python 包、驱动或 OpenMV IDE。

## 镜像构建

```bash
./scripts/omv.sh build
```

镜像基于 `python:3.11-slim-bookworm`，预装 `openmv`、`mpremote`、`pyusb`、`Pillow` 以及
`dfu-util`、`libusb` 等 USB 工具。构建缓存由 Docker 层缓存管理。

## USB 插拔检测

容器启动时会自动透传当前系统上存在的 `/dev/ttyACM*` 与 `/dev/ttyUSB*`，并放行 USB 设备
类 cgroup（166/189），因此 `openmv.Camera` 与 `mpremote` 可以直接访问相机。

- 新插入的 USB 设备不会自动进入**已经运行**的容器；请执行 `./scripts/omv.sh detect`（或
  重新执行对应命令）让 Docker 把当前节点重新挂载进去。
- `detect` 会打印 `lsusb`、`/dev/ttyACM* /dev/ttyUSB*`、`mpremote connect list` 与
  `dfu-util -l` 的结果。若确实没有设备，它会给出友好提示并以 0 退出。
- 需要调试底层 USB（例如特殊复位时序）时，可使用 `OMV_PRIVILEGED=1` 获得 `--privileged`。

```bash
./scripts/omv.sh detect
```

## 常用命令

```bash
# 在相机上执行示例并通过串口打印心跳
./scripts/omv.sh run examples/cam_smoke.py

# 运行脚本并把第一帧画面保存为 PNG
./scripts/omv.sh capture examples/cam_smoke.py capture.png

# 交互式 Python REPL
./scripts/omv.sh repl
# 或指定端口
./scripts/omv.sh repl /dev/ttyACM0

# 启动有人/移动物体监控并在触发时发邮件提醒（需先按 .env.example 配置 .env）
cp .env.example .env
./scripts/omv.sh watch
# 前台停止直接按 Ctrl-C；若在后台运行，可查看状态或优雅停止：
./scripts/omv.sh status
./scripts/omv.sh stop
# 发送一封带现场截图的测试邮件验证连通性
./scripts/omv.sh watch --test-email
# 仅本地抓图测试，不发送邮件
./scripts/omv.sh watch --dry-run --duration 10

# 运行画面叠加测试 Demo（十字准星、ROI 亮度统计、FPS）
./scripts/omv.sh run test.py --duration 5
./scripts/omv.sh capture test.py test_capture.png --delay 2.0

# 浏览器实时 MJPEG 图传预览（在浏览器打开 http://127.0.0.1:8088）
./scripts/omv.sh preview                  # 默认运行 watch_alert.py
./scripts/omv.sh preview test.py          # 也可预览指定脚本，按 Ctrl-C 或 ./scripts/omv.sh stop 停止

# 烧录固件（支持 v5+ 多分区 DFU、官方 .zip 与 Bootloader 恢复）
./scripts/omv.sh flash firmware/v5.0.1 --erase-fs
./scripts/omv.sh flash firmware/v5.0.1/bootloader.bin --bootloader-recovery --dry-run
```

`run` 会转发 `examples/cam_smoke.py`。需要更多参数时，`omv_run.py` 支持
`--port`、`--save-frame`、`--timeout`、`--max-wait`：

```bash
./scripts/omv.sh run examples/cam_smoke.py --port /dev/ttyACM0 --timeout 8
```

## 固件兼容性与 v5.0.1 AI 能力

- **当前验证固件**：已在 **OpenMV Cam H7 Plus (`OPENMV4P`) `v5.0.1`（Bootloader `v1.0.3` DFU `37C5:924A`，运行时 USB `37C5:124A`，Protocol V2）** 与旧版 `v4.4.3`（Protocol V1 `1209:abd1`）完成适配验证。
- **自动双协议支持**：`scripts/omv_run.py`、`scripts/omv_watch.py` 与 `scripts/omv_preview.py` 均默认 `--protocol auto`，同时兼容 Protocol V1（v4.x）与 Protocol V2（v5.0+，`openmv.Camera`）。
- **板端 AI 与视觉报警（`watch_alert.py`）**：
  - 在 `v5.0+` 上优先加载 `/rom/` 内置 TFLite 模型（`fomo_face_detection.tflite` 人脸检测、`person_detect.tflite` 人形分类、`yolo_lc_192.tflite` 人形框定位），并结合背景帧差移动检测与 `csi.CSI` 驱动；
  - 在 `v4.x` 上自动回退到 `sensor` + 内置 Haar 正脸级联 + 帧差检测。
- **跨代刷写与恢复（`scripts/omv_flash.py`）**：`./scripts/omv.sh flash <firmware_dir|zip>` 支持在运行时自动切入 DFU 并依次刷写可选擦除（`-a 3`）、主固件（`-a 2`）和 `/rom` 模型镜像（`-a 4`）；若需从低于 `v4.7.0` 的旧 Bootloader 跨代升级或变砖救援，短接 `BOOT` 与 `3.3V` 进入 STM32 ROM DFU（`0483:df11`）后使用 `--bootloader-recovery` 先写入新版 `bootloader.bin`。

## 常见排查

| 现象 | 建议 |
| --- | --- |
| 找不到 `/dev/ttyACM*` | 检查 USB 数据线，重新执行命令；打印 `lsusb` 确认设备已被识别 |
| 权限不足 | 容器默认以 root 运行可绕过宿主机串口组限制；必要时也可加 `OMV_PRIVILEGED=1` |
| Protocol V2 超时 | 提示见 `omv_run.py` 输出；优先用 `repl`，或确认固件版本 |
| 长时间无帧 | 先用 `run` 观察串口心跳，再尝试 `capture`，可调大 `--max-wait` |
